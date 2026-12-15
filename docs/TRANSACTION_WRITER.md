# Caller-owned PostgreSQL document writes

`docex.db.transaction_writer.PostgresDocumentWriter` is an additive low-level API
for applications that must commit DocEX records and application records together.
It uses the supplied DB-API cursor. It does not open a connection, initialize
DocEX configuration, issue DDL, commit, roll back, close the cursor or change the
search path. Autocommit connections are rejected.

The application must authorize the tenant and choose its explicit schema. Schema
identifier validation prevents SQL injection; it does not grant tenant access.
Use the same transaction for the application writes that must be atomic with
DocEX writes. Roll back the transaction if any operation fails. Keep long uploads
and external calls outside database write locks.

```python
from docex.db.transaction_writer import PostgresDocumentWriter

# cursor belongs to an application transaction, with autocommit disabled.
writer = PostgresDocumentWriter(cursor, schema=authorized_schema)
writer.require_schema()
# Upload and verify durable bytes before registration, preferably before this
# transaction starts. IDs and timestamps are supplied by the application.
writer.register_document(
    document_id=document_id, basket_id=basket_id, name=filename,
    source=source, path=storage_key, content_type=content_type,
    size=size, checksum=checksum, timestamp=timestamp,
)
writer.add_metadata(
    metadata_id=metadata_id, document_id=document_id, key=key,
    value=encoded_text, metadata_type=metadata_type,
)
# Application writes may use the same cursor. The outer caller commits.
```

`require_schema()` checks existing schemas and tables with SELECT only. Missing
or invisible objects raise `MissingDocumentSchema`; an administrator must
provision the tenant separately. Probe failures propagate. There is no attempt
to recover by creating tables. Both ordinary tuple cursors and dictionary cursors
are supported.

Registration is metadata-only: `content` and `raw_content` are SQL NULL. The API
does not verify object storage itself; the caller must supply a durable storage
reference. `update_document` is a generic existing-record operation and can also
support a library consumer's explicit raw-content update. Consumers with a
metadata-only contract must keep that field NULL.

Metadata values are pre-encoded text. Types and coordination IDs are explicit.
Replacement/deletion/update match both key and metadata type, so a checkpoint
cannot overwrite customer metadata with the same key. Replacement uses DELETE
and INSERT in the existing transaction. Callers must hold their existing source,
lease and concurrency locks. The API does not invent uniqueness constraints or
change checkpoint transaction boundaries. Update preserves metadata IDs and
coordination IDs; replacement uses the supplied identity and coordination ID.

Sources, event types, status values, timestamps and IDs are supplied, preserving
existing readers. Events can name a basket explicitly or select it from an
existing document. A document event for a missing document returns zero rows.
No fallback document or basket is created.

## Gap assessment

The existing DocumentService/MetadataService and repositories manage and commit
their own sessions. DocumentService.create_document does not accept the required
name/path fields, initializes RECEIVED status and does not publish the metadata
argument. Those APIs cannot replace an application's atomic multi-store write
without changing its transaction and record contracts.

TenantProvisioner already models explicit administration, but creating a Database
or using an ordinary service can initialize configuration/connections. The cursor
API avoids those runtime paths. Existing high-level APIs are unchanged.

## Verification status

Local unit tests cover schema validation, tuple/dictionary probes, missing schema,
metadata-only registration, metadata type/coordination preservation, allowed
updates, exception propagation and rejection of autocommit. These tests use a
recording cursor. They do not establish actual PostgreSQL privileges or rollback.
On 2026-12-15, both opt-in PostgreSQL tests passed against the approved Quarterra
**development** database, using its existing application role. The test explicitly
checked that CREATE permission on the tenant schema was absent. Tuple and RealDictCursor paths each
registered synthetic baskets/documents, updated scoped metadata, preserved a
coordination ID, wrote events and a synthetic registry entry, then forced an
integrity failure after metadata deletion. A second connection saw no uncommitted
document, and all synthetic records were absent after rollback. No CREATE, COMMIT,
role change or customer-row update occurred.

Run the test with explicit `DOCEX_TEST_ENVIRONMENT=development`,
`DOCEX_TEST_SECRET_NAME`, `DOCEX_TEST_TENANT_SCHEMA`, `DOCEX_TEST_AWS_PROFILE` and
`DOCEX_TEST_AWS_REGION`. Secrets are fetched in memory from AWS; do not supply or
log database passwords. Command: `python -m pytest
tests/test_transaction_writer_postgres.py -q -o addopts=''`.

Concurrent checkpoint writers, pack execution fences, and combined DocEX/Deal
Object rollback still need pack-level proof. Library version 2.9.11.dev0 is a local
unpublished development version. Existing high-level APIs and live applications
have not been upgraded.


A broader diagnostic run of `test_core_import_boundaries.py` and
`test_lazy_storage_read_paths.py` returned 3 passes, 2 failures and 4 setup errors.
The import-boundary tests found legacy llm/rag namespaces still importable in the
local source tree. The lazy-read fixtures require raw database environment
variables and could not initialize; approved secret references were not replaced
with those variables. Those files and runtime paths are unchanged by this API.
The full library suite is not verified. Clean installed-artifact checks remain
required to distinguish source-tree residue from packaged imports.

Clean package verification then passed: built 2.9.11.dev0 from tracked source plus
these new files in a temporary staging directory, installed it into a temporary
target, and ran copied tests outside the repository. 37 writer/record/lookup/import
boundary tests passed. The installed wheel also passed both real development
rollback tests. Import location and version were checked explicitly. Wheel SHA-256:
`057efda26fea18f122b2fcc6fc033aeb26e1ae991ea6bfb2ff724ee8bd50ed3d`.
The local llm/rag directories contain only old `__pycache__` files, which explained
the source-tree namespace failures; those unrelated files were preserved.
The lazy-storage tests still lack their required environment, and the full suite
is not claimed. This artifact is local only, not published or deployed.

The event API now accepts `ignore_existing=True` for insert-once audit identities;
the default still raises on duplicates. Event payloads reject nonfinite JSON.
The rebuilt local wheel has SHA-256
`32fb4a19252eb784ccae3634347afa1b3dd9e75669ab2673582f92fbf8b05f68`.
Its 23 writer tests and both real development rollback cases passed from an
installed target outside the source checkout. The database cases also retry an
event ID with a different payload and verify the original payload remains.
This supersedes the earlier wheel for the updated event API only; unrelated full
suite limits remain. No publication or deployment occurred.
