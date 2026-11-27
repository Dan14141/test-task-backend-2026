import os
import unittest
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from flask import Flask
from sqlalchemy import create_engine, event, insert, null, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import CreateSchema, DropSchema

from amocrm import Customer, Lead
from main import collect_leads_customers
from models import AbstractCustomer, db
from tests.test_sync import customer, lead, nested, stored


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'Set TEST_DATABASE_URL to run PostgreSQL tests')
class PostgresSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = 'sync_test_' + uuid.uuid4().hex
        cls.admin_engine = create_engine(os.environ['TEST_DATABASE_URL'])
        cls.addClassCleanup(cls.admin_engine.dispose)
        with cls.admin_engine.begin() as connection:
            connection.execute(CreateSchema(cls.schema))
        cls.addClassCleanup(cls.drop_schema)
        cls.app = Flask(__name__)
        cls.app.config.update(
            SQLALCHEMY_DATABASE_URI=os.environ['TEST_DATABASE_URL'],
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            SQLALCHEMY_ENGINE_OPTIONS={
                'connect_args': {'options': '-csearch_path=' + cls.schema},
            },
        )
        db.init_app(cls.app)
        cls.context = cls.app.app_context()
        cls.context.push()
        cls.addClassCleanup(cls.context.pop)
        cls.addClassCleanup(db.engine.dispose)
        cls.addClassCleanup(db.session.remove)
        db.create_all()

    @classmethod
    def drop_schema(cls):
        with cls.admin_engine.begin() as connection:
            connection.execute(DropSchema(cls.schema, cascade=True, if_exists=True))

    def setUp(self):
        db.session.execute(AbstractCustomer.__table__.delete())
        db.session.commit()

    def tearDown(self):
        db.session.remove()

    def seed(self, **kwargs):
        row = stored(None, **kwargs)
        payload = {name: null() if value is None else value for name, value in row.items() if name != 'id'}
        record_id = db.session.scalar(
            insert(AbstractCustomer.__table__).values(payload).returning(AbstractCustomer.id)
        )
        db.session.commit()
        return record_id

    @staticmethod
    def rows():
        result = db.session.execute(select(AbstractCustomer.__table__).order_by(AbstractCustomer.id))
        return [dict(row) for row in result.mappings()]

    @contextmanager
    def sql(self):
        statements = []
        commits = []

        def before_cursor(connection, cursor, statement, parameters, context, executemany):
            statements.append((statement, executemany))

        def committed(connection):
            commits.append(True)

        engine = db.engine
        event.listen(engine, 'before_cursor_execute', before_cursor)
        event.listen(engine, 'commit', committed)
        try:
            yield statements, commits
        finally:
            event.remove(engine, 'before_cursor_execute', before_cursor)
            event.remove(engine, 'commit', committed)

    @staticmethod
    def commands(statements, prefix):
        return [(sql, many) for sql, many in statements if sql.lstrip().upper().startswith(prefix)]

    def test_full_pass_merges_and_keeps_seen_nested_entities(self):
        winner = self.seed(
            leads=[lead(10, 'old')], contacts=[nested(90, phone='123')],
            methods=[{'type': 'mail', 'value': 'a@test', 'desc': 'winner'}],
        )
        self.seed(
            customers=[customer(1, 'joined')],
            methods=[{'type': 'sms', 'value': '123'}],
        )
        self.seed(leads=[lead(99, 'absent')])
        collect_leads_customers(
            customers=[customer(1, 'joined', contacts=[{'id': 90}], companies=[{'id': 80}])],
            leads=[lead(10, 'joined', name='Latest')],
        )
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], winner)
        self.assertEqual(rows[0]['amo_customers'][0]['general']['id'], 1)
        self.assertEqual(rows[0]['amo_leads'][0]['general']['name'], 'Latest')
        self.assertEqual(rows[0]['amo_contacts'][0]['general']['phone'], '123')
        self.assertEqual(rows[0]['amo_companies'][0]['general']['id'], 80)
        self.assertEqual(len(rows[0]['send_methods']), 2)

    def test_partial_merge_transfers_unseen_entities_and_preserves_status_filters(self):
        winner = self.seed(leads=[lead(10, 'old')])
        self.seed(customers=[customer(1, 'joined')], leads=[lead(11, 'untouched')])
        unrelated = self.seed(customers=[customer(2, 'keep', name='Original')])
        collect_leads_customers(
            is_full=False,
            customers=[customer(2, 'keep', name='Ignored', status=111349)],
            leads=[lead(10, 'joined'), lead(12, status=143)],
        )
        rows = {row['id']: row for row in self.rows()}
        self.assertEqual(set(rows), {winner, unrelated})
        self.assertEqual({item['general']['id'] for item in rows[winner]['amo_leads']}, {10, 11})
        self.assertEqual(rows[winner]['amo_customers'][0]['general']['id'], 1)
        self.assertEqual(rows[unrelated]['amo_customers'][0]['general']['name'], 'Original')

    def test_empty_completed_export_is_allowed_to_delete_old_data(self):
        self.seed(customers=[customer(1)])
        collect_leads_customers(customers=[], leads=[])
        self.assertEqual(self.rows(), [])

    def test_failure_in_crm_iterator_preserves_database(self):
        self.seed(customers=[customer(1, name='Original')])
        before = self.rows()

        def interrupted():
            yield customer(1, name='Changed')
            raise RuntimeError('CRM stream interrupted')

        with self.sql() as (statements, commits), self.assertLogs('main', level='ERROR'):
            with self.assertRaisesRegex(RuntimeError, 'CRM stream interrupted'):
                collect_leads_customers(customers=interrupted(), leads=[])
        self.assertEqual(commits, [])
        for command in ('INSERT', 'UPDATE', 'DELETE'):
            self.assertEqual(self.commands(statements, command), [])
        self.assertEqual(self.rows(), before)

    def test_entity_processing_failure_does_not_start_cleanup(self):
        self.seed(customers=[customer(1, name='Original')])
        before = self.rows()
        with self.sql() as (statements, commits), self.assertLogs('main', level='ERROR'):
            with self.assertRaisesRegex(ValueError, 'positive integer id'):
                collect_leads_customers(
                    customers=[customer(1, name='Changed')], leads=[lead(None)],
                )
        self.assertEqual(commits, [])
        self.assertEqual(self.commands(statements, 'DELETE'), [])
        self.assertEqual(self.rows(), before)

    def test_keyboard_interrupt_releases_transaction(self):
        self.seed(leads=[lead(10)])
        before = self.rows()

        def interrupted():
            yield lead(10, name='Changed')
            raise KeyboardInterrupt()

        with self.assertLogs('main', level='ERROR'), self.assertRaises(KeyboardInterrupt):
            collect_leads_customers(customers=[], leads=interrupted())
        self.assertIsNone(db.session().get_transaction())
        self.assertEqual(self.rows(), before)

    def test_postgres_error_after_first_insert_batch_rolls_back_everything(self):
        self.seed(customers=[customer(1)])
        before = self.rows()
        with self.sql() as (statements, commits), self.assertLogs('main', level='ERROR'):
            with self.assertRaises(DBAPIError):
                collect_leads_customers(
                    customers=[], batch_size=1,
                    leads=[lead(10, login=None), lead(11, login=None, extra={'blob': '\x00'})],
                )
        self.assertEqual(len(self.commands(statements, 'INSERT')), 2)
        self.assertEqual(commits, [])
        self.assertEqual(self.rows(), before)

    def test_error_at_final_delete_rolls_back_prior_insert_and_update(self):
        self.seed(customers=[customer(1, name='Original')])
        self.seed(leads=[lead(99)])
        before = self.rows()

        def fail_delete(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith('DELETE'):
                raise RuntimeError('Final delete failed')

        engine = db.engine
        event.listen(engine, 'before_cursor_execute', fail_delete)
        try:
            with self.sql() as (statements, commits), self.assertLogs('main', level='ERROR'):
                with self.assertRaisesRegex(RuntimeError, 'Final delete failed'):
                    collect_leads_customers(
                        customers=[customer(1, name='Changed'), customer(2, 'new')], leads=[],
                    )
        finally:
            event.remove(engine, 'before_cursor_execute', fail_delete)
        self.assertEqual(len(self.commands(statements, 'INSERT')), 1)
        self.assertEqual(len(self.commands(statements, 'UPDATE')), 1)
        self.assertEqual(commits, [])
        self.assertEqual(self.rows(), before)

    def test_inserts_and_updates_are_real_batches_with_one_commit(self):
        incoming = [customer(number, login=f'user-{number}') for number in range(1, 13)]
        with self.sql() as (statements, commits):
            collect_leads_customers(customers=incoming, leads=[], batch_size=5)
        inserts = self.commands(statements, 'INSERT')
        self.assertEqual(len(inserts), 3)
        self.assertTrue(all(not many for sql, many in inserts))
        self.assertEqual(len(self.commands(statements, 'SELECT ABSTRACT_CUSTOMER.')), 1)
        self.assertEqual(len(commits), 1)

        changed = [customer(number, login=f'user-{number}', name='Changed') for number in range(1, 13)]
        with self.sql() as (statements, commits):
            collect_leads_customers(customers=changed, leads=[], batch_size=5)
        updates = self.commands(statements, 'UPDATE')
        self.assertEqual(len(updates), 3)
        self.assertTrue(all('FROM (VALUES' in sql and not many for sql, many in updates))
        self.assertEqual(len(self.commands(statements, 'SELECT ABSTRACT_CUSTOMER.')), 1)
        self.assertEqual(len(commits), 1)
        self.assertEqual(len(self.rows()), 12)

    def test_many_leads_in_one_aggregate_are_written_once_and_repeat_is_unchanged(self):
        buyers = [customer(1)]
        deals = [lead(number) for number in range(10, 50)]
        with self.sql() as (statements, commits):
            collect_leads_customers(customers=buyers, leads=deals, batch_size=2)
        self.assertEqual(len(self.commands(statements, 'INSERT')), 1)
        self.assertEqual(len(commits), 1)
        before = self.rows()
        self.assertEqual(len(before), 1)
        self.assertEqual(len(before[0]['amo_leads']), 40)

        with self.sql() as (statements, commits):
            collect_leads_customers(customers=buyers, leads=deals, batch_size=2)
        for command in ('INSERT', 'UPDATE', 'DELETE'):
            self.assertEqual(self.commands(statements, command), [])
        self.assertEqual(self.rows(), before)

    def test_byte_limit_splits_large_payloads_even_with_large_row_limit(self):
        deals = [lead(number, login=None, extra={'blob': 'x' * 2048}) for number in range(10, 13)]
        with patch('abstract_customer.MAX_BATCH_BYTES', 1024), self.sql() as (statements, commits):
            collect_leads_customers(customers=[], leads=deals, batch_size=1000)
        self.assertEqual(len(self.commands(statements, 'INSERT')), 3)
        self.assertEqual(len(self.rows()), 3)

    def test_default_entry_point_still_uses_existing_crm_getter(self):
        def getter(entity_cls, **kwargs):
            return iter([customer(1)] if entity_cls is Customer else [lead(10)])

        with patch('main.amocrm_get', side_effect=getter) as reader:
            collect_leads_customers(is_full=True)
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(len(self.rows()), 1)

    def test_jsonb_search_indices_null_fields_and_creation_time_are_preserved(self):
        collect_leads_customers(customers=[customer(1, 'Exact', name='Full customer name')], leads=[])
        first = self.rows()[0]
        table = AbstractCustomer.__table__
        self.assertEqual(db.session.scalar(select(table.c.id).where(
            table.c.amo_customers.contains([{'general': {'login': 'Exact'}}]),
        )), first['id'])
        self.assertIsNone(db.session.scalar(select(table.c.id).where(
            table.c.amo_customers.contains([{'general': {'login': 'exact'}}]),
        )))
        self.assertEqual(db.session.scalar(select(table.c.id).where(
            table.c.amo_customers.contains([{'general': {'name': 'Full customer name'}}]),
        )), first['id'])
        self.assertEqual(db.session.scalar(select(table.c.id).where(table.c.amo_contacts.is_(None))), first['id'])
        definitions = list(db.session.scalars(text(
            'SELECT indexdef FROM pg_indexes WHERE schemaname = :schema'
        ), {'schema': self.schema}))
        self.assertEqual(sum('USING gin' in definition and 'jsonb_path_ops' in definition for definition in definitions), 2)

        collect_leads_customers(customers=[customer(1, 'Exact', name='Changed')], leads=[])
        updated = self.rows()[0]
        self.assertEqual(updated['created_at'], first['created_at'])
        self.assertIsNotNone(updated['updated_at'])
        self.assertEqual(db.session.scalar(select(table.c.id).where(table.c.amo_contacts.is_(None))), first['id'])

    def test_invalid_pagination_preserves_database(self):
        from amocrm import AmoCrmError
        from tests.test_sync import CrmInputTest

        self.seed(leads=[lead(10, name='Original')])
        self.seed(leads=[lead(11)])
        before = self.rows()
        first = CrmInputTest.response({
            '_embedded': {'leads': [{'id': 10, 'name': 'Changed'}]},
            '_links': {'next': {'href': 'https://crm.test/page2'}},
        })
        broken = CrmInputTest.response({'_embedded': {'leads': []}, '_links': []})
        with patch('amocrm.requests.get', side_effect=[first, broken]), patch('amocrm.time.sleep'):
            with self.assertLogs('main', level='ERROR'):
                with self.assertRaisesRegex(AmoCrmError, 'Invalid CRM pagination links'):
                    collect_leads_customers(customers=[])
        self.assertEqual(self.rows(), before)

if __name__ == '__main__':
    unittest.main()