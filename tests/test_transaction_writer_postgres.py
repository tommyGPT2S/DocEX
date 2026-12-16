"""Opt-in dev proof using synthetic rows that are always rolled back.

Use an approved AWS secret reference and an existing DocEX tenant schema. No DDL,
customer-row updates, commits, role changes or persistent test data are required.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from uuid import uuid4

import pytest

from docex.db.transaction_writer import PostgresDocumentWriter


@pytest.fixture
def database():
    secret = os.environ.get('DOCEX_TEST_SECRET_NAME')
    schema = os.environ.get('DOCEX_TEST_TENANT_SCHEMA')
    profile = os.environ.get('DOCEX_TEST_AWS_PROFILE')
    region = os.environ.get('DOCEX_TEST_AWS_REGION')
    if not all((secret, schema, profile, region)):
        pytest.skip('Requires explicit development secret, tenant schema, AWS profile and region')
    if os.environ.get('DOCEX_TEST_ENVIRONMENT') != 'development':
        pytest.fail('PostgreSQL writer tests require an explicit development environment')
    import boto3
    import psycopg2
    client = boto3.Session(profile_name=profile, region_name=region).client('secretsmanager')
    payload = json.loads(client.get_secret_value(SecretId=secret)['SecretString'])
    options = {key: payload[key] for key in ('host', 'port', 'dbname', 'password')}
    options['user'] = payload['username']
    options['connect_timeout'] = 10
    options['sslmode'] = 'require'
    connection = psycopg2.connect(**options)
    observer = psycopg2.connect(**options)
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT has_schema_privilege(current_user,%s,%s)', (schema, 'CREATE'))
            assert cursor.fetchone() == (False,), 'Test requires a role without tenant CREATE'
        yield connection, observer, schema
    finally:
        connection.rollback()
        observer.rollback()
        connection.close()
        observer.close()


def _register(writer, suffix):
    now = datetime(2026, 12, 15)
    basket = 'bas_' + suffix
    document = 'doc_' + suffix
    writer.upsert_basket(basket_id=basket, name='docex-rollback-test-' + suffix,
                         description='Synthetic transaction test',
                         storage_config={'type': 'test'}, timestamp=now)
    writer.register_document(document_id=document, basket_id=basket, name='fixture.txt',
                             source='control_tower_s3_upload', path='synthetic/fixture.txt',
                             content_type='text/plain', size=4, checksum='a' * 64, timestamp=now)
    return basket, document


@pytest.mark.parametrize('dictionary_cursor', [False, True])
def test_no_create_registration_and_failed_replace_roll_back(database, dictionary_cursor):
    import psycopg2
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor
    connection, observer, schema = database
    suffix = uuid4().hex
    coordination = str(uuid4())
    factory = RealDictCursor if dictionary_cursor else None
    with connection.cursor(cursor_factory=factory) as cursor:
        writer = PostgresDocumentWriter(cursor, schema=schema)
        writer.require_schema()
        basket, document = _register(writer, suffix)
        PostgresDocumentWriter(cursor, schema='writer_test_' + suffix).register_tenant(
            tenant_id='writer_test_' + suffix, display_name='Synthetic rollback fixture',
            actor='test', timestamp=datetime(2026, 12, 15))
        writer.update_document(document, {'status': 'active', 'size': 5})
        writer.add_metadata(metadata_id='dmt_' + suffix, document_id=document,
                            key='process_instance_id', value='synthetic-case', metadata_type='control_tower')
        writer.add_metadata(metadata_id='checkpoint-' + suffix[:24], document_id=document,
                            key='process_instance_id', value='checkpoint', metadata_type='dd_checkpoint',
                            coordination_id=coordination)
        writer.update_metadata(document, 'process_instance_id', 'updated-case', metadata_type='control_tower')
        writer.add_event(event_id='explicit_' + suffix[:27], basket_id=basket, document_id=document,
                         event_type='document_linked', data={'synthetic': True},
                         source='control_tower', status='COMPLETED', timestamp=datetime(2026, 12, 15))
        writer.add_event(event_id='explicit_' + suffix[:27], basket_id=basket, document_id=document,
                         event_type='document_linked', data={'must_not_replace': True},
                         source='control_tower', status='COMPLETED', ignore_existing=True)
        writer.add_document_event(event_id='evt_' + suffix, document_id=document,
                                  event_type='document_linked', data={'synthetic': True},
                                  source='control_tower', status='COMPLETED')
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL('SELECT data FROM {}.doc_events WHERE id=%s').format(
            sql.Identifier(schema)), ('explicit_' + suffix[:27],))
        event_data = cursor.fetchone()[0]
        assert (json.loads(event_data) if isinstance(event_data, str) else event_data) == {'synthetic': True}
        cursor.execute(sql.SQL('SELECT source, content, raw_content FROM {}.document WHERE id=%s').format(
            sql.Identifier(schema)), (document,))
        assert cursor.fetchone() == ('control_tower_s3_upload', None, None)
        cursor.execute(sql.SQL('SELECT metadata_type,value,coordination_id::text FROM {}.document_metadata '
            'WHERE document_id=%s ORDER BY metadata_type').format(sql.Identifier(schema)), (document,))
        assert cursor.fetchall() == [('control_tower', 'updated-case', None),
                                     ('dd_checkpoint', 'checkpoint', coordination)]
    with observer.cursor() as cursor:
        cursor.execute(sql.SQL('SELECT count(*) FROM {}.document WHERE id=%s').format(
            sql.Identifier(schema)), (document,))
        assert cursor.fetchone() == (0,), 'Library must not commit the caller transaction'
    with pytest.raises(psycopg2.IntegrityError):
        with connection.cursor() as cursor:
            # DELETE succeeds, then INSERT violates the primary key of the other type.
            PostgresDocumentWriter(cursor, schema=schema).replace_metadata(
                metadata_id='checkpoint-' + suffix[:24], document_id=document,
                key='process_instance_id', value='must roll back', metadata_type='control_tower')
    connection.rollback()
    with observer.cursor() as cursor:
        cursor.execute('SELECT count(*) FROM docex_system.tenant_registry WHERE tenant_id=%s',
                       ('writer_test_' + suffix,))
        assert cursor.fetchone() == (0,)
        for table, key, value in [('document', 'id', document), ('docbasket', 'id', basket),
                                  ('document_metadata', 'document_id', document),
                                  ('doc_events', 'document_id', document)]:
            cursor.execute(sql.SQL('SELECT count(*) FROM {}.{} WHERE {}=%s').format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(key)), (value,))
            assert cursor.fetchone() == (0,)
