"""PostgreSQL writes in a transaction owned by the calling application.

This API never opens a connection, provisions objects, commits, rolls back or
closes the supplied cursor. Authorize the tenant before supplying its schema.
Upload durable bytes before registering their metadata-only document record.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any


class MissingDocumentSchema(RuntimeError):
    """An administrator must provision the requested objects before writes."""


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value):
        raise ValueError("Invalid PostgreSQL schema identifier")
    return value


def _schema_probe(cursor: Any, schema: str, registry_schema: str):
    registry_schema = _identifier(registry_schema)
    objects = [registry_schema, schema, f'"{registry_schema}".tenant_registry']
    objects.extend(f'"{schema}".{table}' for table in (
        "docbasket", "document", "document_metadata", "doc_events"))
    cursor.execute(
        "SELECT current_user AS role_name, "
        "EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s) AS registry_schema_present, "
        "EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s) AS tenant_schema_present, "
        "to_regclass(%s) IS NOT NULL AS registry_present, "
        "to_regclass(%s) IS NOT NULL AS basket_present, "
        "to_regclass(%s) IS NOT NULL AS document_present, "
        "to_regclass(%s) IS NOT NULL AS metadata_present, "
        "to_regclass(%s) IS NOT NULL AS events_present", tuple(objects))
    row = cursor.fetchone()
    columns = ("role_name", "registry_schema_present", "tenant_schema_present",
               "registry_present", "basket_present", "document_present",
               "metadata_present", "events_present")
    values = [row.get(key) for key in columns] if isinstance(row, Mapping) else list(row or ())
    return objects, values


class PostgresDocumentWriter:
    """Write DocEX records using a DB-API cursor and an explicit tenant schema.

    IDs, timestamps, metadata types, sources and event payloads belong to callers.
    Metadata values are already encoded text; this layer never double-encodes them.
    Autocommit cursors are unsupported. Caller transactions must serialize
    competing replacements of the same key.
    """

    def __init__(self, cursor: Any, *, schema: str):
        self.schema = _identifier(schema)
        if getattr(getattr(cursor, "connection", None), "autocommit", False):
            raise ValueError("DocEX writes require a caller-owned transaction, not autocommit")
        self.cursor = cursor

    def require_schema(self, *, registry_schema: str = "docex_system") -> None:
        """Check existing objects with SELECT only; never attempt runtime DDL."""
        objects, values = _schema_probe(self.cursor, self.schema, registry_schema)
        if len(values) != len(objects) + 1:
            raise MissingDocumentSchema("Could not verify DocEX objects; ask the database administrator")
        missing = [name for name, present in zip(objects, values[1:]) if not present]
        if missing:
            raise MissingDocumentSchema(
                f"DocEX objects missing or invisible to {values[0]}: {', '.join(missing)}. "
                "Ask the database administrator to provision them and grant USAGE/DML.")

    def register_tenant(self, *, tenant_id: str, display_name: str, actor: str,
                        timestamp: Any, registry_schema: str = "docex_system") -> None:
        registry_schema = _identifier(registry_schema)
        self.cursor.execute(
            f'INSERT INTO "{registry_schema}".tenant_registry '
            '(tenant_id, display_name, is_system, isolation_strategy, schema_name, '
            'database_path, created_at, created_by, last_updated_at, last_updated_by) '
            "VALUES (%s,%s,false,'schema',%s,NULL,%s,%s,%s,%s) "
            'ON CONFLICT (tenant_id) DO UPDATE SET display_name=EXCLUDED.display_name, '
            'schema_name=EXCLUDED.schema_name, last_updated_at=EXCLUDED.last_updated_at, '
            'last_updated_by=EXCLUDED.last_updated_by',
            (tenant_id, display_name, self.schema, timestamp, actor, timestamp, actor))

    def upsert_basket(self, *, basket_id: str, name: str, description: str,
                      storage_config: Mapping[str, Any], timestamp: Any) -> None:
        self.cursor.execute(
            f'INSERT INTO "{self.schema}".docbasket '
            '(id, name, description, storage_config, status, created_at, updated_at) '
            "VALUES (%s,%s,%s,%s::json,'active',%s,%s) "
            'ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, '
            'description=EXCLUDED.description, storage_config=EXCLUDED.storage_config, '
            'updated_at=EXCLUDED.updated_at',
            (basket_id, name, description, json.dumps(storage_config), timestamp, timestamp))

    def register_document(self, *, document_id: str, basket_id: str, name: str,
                          source: str, path: str, content_type: str, size: int,
                          checksum: str, timestamp: Any, document_type: str = "file",
                          status: str = "active") -> None:
        """Register external bytes. Both content columns are always SQL NULL."""
        self.cursor.execute(
            f'INSERT INTO "{self.schema}".document '
            '(id, basket_id, name, source, path, content_type, document_type, '
            'content, raw_content, size, checksum, status, processing_attempts, created_at, updated_at) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,NULL,NULL,%s,%s,%s,0,%s,%s)',
            (document_id, basket_id, name, source, path, content_type, document_type,
             size, checksum, status, timestamp, timestamp))

    def update_document(self, document_id: str, fields: Mapping[str, Any], *,
                        timestamp: Any = None, touch: bool = True) -> int:
        """Update named properties; IDs and basket membership cannot be changed."""
        allowed = {"name", "source", "path", "content_type", "document_type", "size",
                   "checksum", "status", "processing_attempts", "raw_content"}
        if not fields or set(fields) - allowed:
            raise ValueError("Unsupported document fields")
        assignments = [f'"{key}"=%s' for key in fields]
        params = list(fields.values())
        if touch:
            assignments.append('updated_at=COALESCE(%s,NOW())')
            params.append(timestamp)
        self.cursor.execute(
            f'UPDATE "{self.schema}".document SET {", ".join(assignments)} WHERE id=%s',
            (*params, document_id))
        return self.cursor.rowcount

    def add_metadata(self, *, metadata_id: str, document_id: str, key: str, value: str,
                     metadata_type: str, timestamp: Any = None,
                     coordination_id: str | None = None) -> None:
        self.cursor.execute(
            f'INSERT INTO "{self.schema}".document_metadata '
            '(id, document_id, key, value, metadata_type, coordination_id, created_at, updated_at) '
            'VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s,NOW()),COALESCE(%s,NOW()))',
            (metadata_id, document_id, key, value, metadata_type, coordination_id, timestamp, timestamp))

    def delete_metadata(self, document_id: str, key: str, *, metadata_type: str) -> int:
        self.cursor.execute(
            f'DELETE FROM "{self.schema}".document_metadata '
            'WHERE document_id=%s AND key=%s AND metadata_type=%s',
            (document_id, key, metadata_type))
        return self.cursor.rowcount

    def replace_metadata(self, *, metadata_id: str, document_id: str, key: str,
                         value: str, metadata_type: str, timestamp: Any = None,
                         coordination_id: str | None = None) -> None:
        """Replace exactly one metadata type; the caller owns concurrency locks."""
        self.delete_metadata(document_id, key, metadata_type=metadata_type)
        self.add_metadata(metadata_id=metadata_id, document_id=document_id, key=key,
                          value=value, metadata_type=metadata_type, timestamp=timestamp,
                          coordination_id=coordination_id)

    def update_metadata(self, document_id: str, key: str, value: str, *,
                        metadata_type: str, timestamp: Any = None) -> int:
        """Update existing metadata without changing IDs, type or coordination."""
        self.cursor.execute(
            f'UPDATE "{self.schema}".document_metadata '
            'SET value=%s, updated_at=COALESCE(%s,NOW()) '
            'WHERE document_id=%s AND key=%s AND metadata_type=%s',
            (value, timestamp, document_id, key, metadata_type))
        return self.cursor.rowcount

    def add_event(self, *, event_id: str, basket_id: str, document_id: str,
                  event_type: str, data: Any, source: str, status: str,
                  timestamp: Any = None, error_message: str | None = None,
                  ignore_existing: bool = False) -> None:
        self.cursor.execute(
            f'INSERT INTO "{self.schema}".doc_events '
            '(id, basket_id, document_id, event_type, event_timestamp, data, source, '
            'status, error_message, created_at, updated_at) '
            'VALUES (%s,%s,%s,%s,COALESCE(%s,NOW()),%s::json,%s,%s,%s, '
            'COALESCE(%s,NOW()),COALESCE(%s,NOW()))'
            + (' ON CONFLICT (id) DO NOTHING' if ignore_existing else ''),
            (event_id, basket_id, document_id, event_type, timestamp, json.dumps(data, allow_nan=False),
             source, status, error_message, timestamp, timestamp))

    def add_document_event(self, *, event_id: str, document_id: str, event_type: str,
                           data: Any, source: str, status: str) -> int:
        """Use the existing document's basket; do not invent a missing document."""
        self.cursor.execute(
            f'INSERT INTO "{self.schema}".doc_events '
            '(id,basket_id,document_id,event_type,event_timestamp,data,source,status,created_at,updated_at) '
            'SELECT %s,basket_id,id,%s,NOW(),%s::json,%s,%s,NOW(),NOW() '
            f'FROM "{self.schema}".document WHERE id=%s',
            (event_id, event_type, json.dumps(data, allow_nan=False), source, status, document_id))
        return self.cursor.rowcount
