"""Transaction ownership and record contracts for externally stored documents."""
from datetime import datetime

import pytest

from docex.db.transaction_writer import MissingDocumentSchema, PostgresDocumentWriter


class Cursor:
    def __init__(self):
        self.calls = []
        self.row = ('app', True, True, True, True, True, True, True)
        self.rowcount = 1

    def execute(self, sql, params=()):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.row


@pytest.mark.parametrize('schema', ['', ' ', 'public; DROP TABLE document', 'a.b', '"tenant"', 'x' * 64, None])
def test_rejects_unsafe_schema_before_executing(schema):
    cursor = Cursor()
    with pytest.raises(ValueError, match='schema identifier'):
        PostgresDocumentWriter(cursor, schema=schema)
    assert cursor.calls == []


def test_existing_schema_check_uses_only_select():
    cursor = Cursor()
    PostgresDocumentWriter(cursor, schema='tenant_Test').require_schema()
    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert sql.startswith('SELECT')
    assert 'CREATE' not in sql
    assert 'tenant_Test' in params
    assert '"tenant_Test".document' in params


def test_missing_schema_fails_without_trying_ddl_or_writing():
    cursor = Cursor()
    cursor.row = ('app', True, True, True, True, False, True, True)
    with pytest.raises(MissingDocumentSchema, match='tenant_Test.*document'):
        PostgresDocumentWriter(cursor, schema='tenant_Test').require_schema()
    assert len(cursor.calls) == 1


def test_invalid_probe_result_does_not_fall_back_to_creation():
    cursor = Cursor()
    cursor.row = None
    with pytest.raises(MissingDocumentSchema, match='Could not verify'):
        PostgresDocumentWriter(cursor, schema='tenant_Test').require_schema()
    assert len(cursor.calls) == 1


def test_registration_preserves_identity_source_and_null_content():
    cursor = Cursor()
    now = datetime(2026, 12, 15)
    PostgresDocumentWriter(cursor, schema='tenant_Test').register_document(
        document_id='doc_existing_format', basket_id='bas_existing_format', name='report.pdf',
        source='control_tower_s3_upload', path='folder/report.pdf', content_type='application/pdf',
        size=12, checksum='c' * 64, timestamp=now)
    sql, params = cursor.calls[0]
    assert 'NULL,NULL' in sql
    assert params == ('doc_existing_format', 'bas_existing_format', 'report.pdf',
                      'control_tower_s3_upload', 'folder/report.pdf', 'application/pdf',
                      'file', 12, 'c' * 64, 'active', now, now)


def test_metadata_replacement_preserves_text_type_and_coordination():
    cursor = Cursor()
    writer = PostgresDocumentWriter(cursor, schema='tenant_Test')
    writer.replace_metadata(metadata_id='stored-id', document_id='doc-id', key='chunk',
                            value='{"result":1}', metadata_type='dd_checkpoint',
                            coordination_id='11111111-1111-1111-1111-111111111111')
    assert cursor.calls[0][1] == ('doc-id', 'chunk', 'dd_checkpoint')
    assert cursor.calls[1][1][:6] == ('stored-id', 'doc-id', 'chunk', '{"result":1}',
                                    'dd_checkpoint', '11111111-1111-1111-1111-111111111111')
    assert all('COMMIT' not in sql and 'ROLLBACK' not in sql for sql, _ in cursor.calls)


def test_metadata_update_cannot_overwrite_another_metadata_type():
    cursor = Cursor()
    PostgresDocumentWriter(cursor, schema='tenant_Test').update_metadata(
        'doc-id', 'shared-key', 'new-value', metadata_type='control_tower')
    sql, params = cursor.calls[0]
    assert 'metadata_type=%s' in sql
    assert params[-1] == 'control_tower'
    assert 'coordination_id=' not in sql


@pytest.mark.parametrize('fields', [{}, {'id': 'another'}, {'basket_id': 'another'}, {'name; DELETE': 'x'}])
def test_update_rejects_identity_or_sql_changes(fields):
    cursor = Cursor()
    with pytest.raises(ValueError, match='Unsupported'):
        PostgresDocumentWriter(cursor, schema='tenant_Test').update_document('doc', fields)
    assert cursor.calls == []


def test_database_failures_propagate_without_hidden_transaction_actions():
    class Failure(Cursor):
        def execute(self, sql, params=()):
            super().execute(sql, params)
            raise RuntimeError('injected database failure')
    cursor = Failure()
    with pytest.raises(RuntimeError, match='injected'):
        PostgresDocumentWriter(cursor, schema='tenant_Test').replace_metadata(
            metadata_id='id', document_id='doc', key='key', value='value', metadata_type='custom')
    assert len(cursor.calls) == 1


def test_event_uses_the_registered_document_basket():
    cursor = Cursor()
    count = PostgresDocumentWriter(cursor, schema='tenant_Test').add_document_event(
        event_id='event', document_id='doc', event_type='category_assigned',
        data={'category': 'test'}, source='fde', status='COMPLETED')
    sql, params = cursor.calls[0]
    assert count == 1
    assert 'SELECT %s,basket_id,id' in sql
    assert params == ('event', 'category_assigned', '{"category": "test"}', 'fde', 'COMPLETED', 'doc')


def test_schema_probe_supports_dictionary_rows_in_any_order():
    cursor = Cursor()
    cursor.row = dict(reversed(list(dict(
        role_name='app', registry_schema_present=True, tenant_schema_present=True,
        registry_present=True, basket_present=True, document_present=True,
        metadata_present=True, events_present=True).items())))
    writer = PostgresDocumentWriter(cursor, schema='tenant_Test')
    writer.require_schema()
    sql = cursor.calls[0][0]
    for name in cursor.row:
        assert f'AS {name}' in sql
    cursor.row['document_present'] = False
    with pytest.raises(MissingDocumentSchema, match='tenant_Test.*document'):
        writer.require_schema()


def test_autocommit_cursor_is_rejected_before_writing():
    from types import SimpleNamespace
    cursor = Cursor()
    cursor.connection = SimpleNamespace(autocommit=True)
    with pytest.raises(ValueError, match='caller-owned transaction'):
        PostgresDocumentWriter(cursor, schema='tenant_Test')
    assert not cursor.calls


def test_idempotent_event_insert_is_explicit_and_keeps_same_payload():
    cursor = Cursor()
    writer = PostgresDocumentWriter(cursor, schema='tenant_Test')
    values = dict(event_id='event', basket_id='basket', document_id='doc',
                  event_type='publication_reused', data={'run_id': 'run'},
                  source='qtr_ic', status='COMPLETED')
    writer.add_event(**values)
    writer.add_event(**values, ignore_existing=True)
    assert 'ON CONFLICT' not in cursor.calls[0][0]
    assert cursor.calls[1][0].endswith('ON CONFLICT (id) DO NOTHING')
    assert cursor.calls[0][1] == cursor.calls[1][1]


def test_nonfinite_event_data_fails_before_a_database_write():
    cursor = Cursor()
    with pytest.raises(ValueError):
        PostgresDocumentWriter(cursor, schema='tenant_Test').add_event(
            event_id='event', basket_id='basket', document_id='doc',
            event_type='manual_edit', data={'value': float('nan')}, source='qtr_ic', status='COMPLETED')
    assert cursor.calls == []
