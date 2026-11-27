import unittest
from types import SimpleNamespace
from unittest.mock import patch

from abstract_customer import CustomerSync, get_customer_json, get_lead_json
from amocrm import AmoCrmError, Customer, Lead, amocrm_get


def customer(crm_id, login='user', name='Customer', contacts=(), companies=(), status=1, extra=None):
    raw = {
        'id': crm_id, 'name': name, 'status_id': status,
        'custom_fields_values': {'Логин': {'value': login}},
        '_embedded': {'contacts': list(contacts), 'companies': list(companies)},
    }
    raw.update(extra or {})
    return Customer.get_schema().load(raw)


def lead(crm_id, login='user', name='Lead', contacts=(), companies=(), status=1, extra=None):
    raw = {
        'id': crm_id, 'name': name, 'status_id': status,
        'custom_fields_values': {'Логин': {'value': login}},
        '_embedded': {'contacts': list(contacts), 'companies': list(companies)},
    }
    raw.update(extra or {})
    return Lead.get_schema().load(raw)


def nested(crm_id, name='Contact', **details):
    raw = {'id': crm_id, 'name': name, **details}
    return {'general': dict(raw), 'api_value': dict(raw)}


def stored(record_id, customers=(), leads=(), contacts=(), companies=(), methods=None):
    return {
        'id': record_id,
        'amo_customers': [get_customer_json(item) for item in customers],
        'amo_leads': [get_lead_json(item) for item in leads],
        'amo_contacts': list(contacts), 'amo_companies': list(companies),
        'send_methods': methods,
    }


class SyncRulesTest(unittest.TestCase):
    def test_customer_without_login_is_skipped(self):
        sync = CustomerSync()
        for login in (None, ''):
            self.assertIsNone(sync.save_customer(customer(1, login)))
        self.assertEqual(sync.records, {})

    def test_skipped_customer_is_not_seen_during_full_cleanup(self):
        sync = CustomerSync([stored(7, customers=[customer(1)])])
        sync.save_customer(customer(1, login=None))
        sync.cleanup()
        self.assertEqual(sync.records, {})
        self.assertEqual(sync.deleted, {7})

    def test_customer_id_has_priority_over_changed_login(self):
        sync = CustomerSync([
            stored(7, customers=[customer(1, 'old')]),
            stored(8, leads=[lead(2, 'new')]),
        ])
        key = sync.save_customer(customer(1, 'new', name='Updated'))
        self.assertEqual(sync.records[key]['id'], 7)
        self.assertEqual(sync.records[key]['amo_customers'][1]['general']['name'], 'Updated')

    def test_customer_uses_login_among_saved_leads(self):
        sync = CustomerSync([stored(7, leads=[lead(10, 'same'), lead(11, 'same')])])
        key = sync.save_customer(customer(1, 'same'))
        self.assertEqual(sync.records[key]['id'], 7)

    def test_customer_does_not_use_ambiguous_lead_login(self):
        sync = CustomerSync([stored(7, leads=[lead(10)]), stored(8, leads=[lead(11)])])
        with self.assertLogs('abstract_customer', level='WARNING'):
            key = sync.save_customer(customer(1))
        self.assertIsNone(sync.records[key]['id'])
        self.assertEqual(len(sync.records), 3)

    def test_customer_does_not_match_another_customer_by_login(self):
        sync = CustomerSync([stored(7, customers=[customer(1)])])
        key = sync.save_customer(customer(2))
        self.assertIsNone(sync.records[key]['id'])
        self.assertEqual(len(sync.records), 2)

    def test_login_is_compared_exactly(self):
        sync = CustomerSync([stored(7, leads=[lead(10, 'User')])])
        for number, login in enumerate(('user', ' User '), 1):
            key = sync.save_customer(customer(number, login))
            self.assertIsNone(sync.records[key]['id'])
            self.assertEqual(sync.records[key]['amo_customers'][number]['general']['login'], login)

    def test_new_customer_and_lead_share_one_new_aggregate(self):
        sync = CustomerSync()
        key = sync.save_customer(customer(1))
        self.assertEqual(sync.save_lead(lead(10)), key)
        self.assertEqual(len(sync.records), 1)
        self.assertIsNone(sync.records[key]['id'])

    def test_unmatched_leads_without_login_get_distinct_aggregates(self):
        sync = CustomerSync()
        first = sync.save_lead(lead(10, login=None))
        second = sync.save_lead(lead(11, login=None))
        self.assertNotEqual(first, second)
        self.assertEqual(len(sync.records), 2)

    def test_repeated_lead_updates_the_same_pending_aggregate(self):
        sync = CustomerSync()
        key = sync.save_lead(lead(10, login=None))
        self.assertEqual(sync.save_lead(lead(10, login=None, name='Latest')), key)
        self.assertEqual(len(sync.records), 1)
        self.assertEqual(sync.records[key]['amo_leads'][10]['general']['name'], 'Latest')

    def test_existing_lead_ignores_ambiguous_customer_login(self):
        sync = CustomerSync([
            stored(7, leads=[lead(10, 'old')]),
            stored(8, customers=[customer(1)]),
            stored(9, customers=[customer(2)]),
        ])
        with self.assertLogs('abstract_customer', level='WARNING'):
            key = sync.save_lead(lead(10))
        self.assertEqual(sync.records[key]['id'], 7)
        self.assertEqual(len(sync.records), 3)

    def test_unmatched_lead_ignores_ambiguous_customer_login(self):
        sync = CustomerSync([
            stored(8, customers=[customer(1)]), stored(9, customers=[customer(2)]),
        ])
        with self.assertLogs('abstract_customer', level='WARNING'):
            key = sync.save_lead(lead(10))
        self.assertIsNone(sync.records[key]['id'])

    def test_changing_one_login_keeps_other_entities_of_the_same_owner(self):
        sync = CustomerSync([stored(7, customers=[customer(1, 'old'), customer(2, 'old')])])
        sync.save_customer(customer(1, 'new'))
        key = sync.save_lead(lead(10, 'old'))
        self.assertEqual(sync.records[key]['id'], 7)

    def test_merge_keeps_lead_owner_fresh_data_seen_ids_and_local_methods(self):
        sync = CustomerSync([
            stored(7, leads=[lead(10, 'old')], contacts=[nested(90, phone='123')], methods=[
                {'type': 'mail', 'value': 'a@test', 'desc': 'winner'},
            ]),
            stored(8, customers=[customer(1, 'joined')], methods=[
                {'type': 'mail', 'value': 'a@test', 'desc': 'loser'},
                {'type': 'sms', 'value': '123'},
            ]),
        ])
        sync.save_customer(customer(1, 'joined', contacts=[{'id': 90}]))
        key = sync.save_lead(lead(10, 'joined', name='Latest'))
        sync.cleanup()
        record = sync.records[key]
        self.assertEqual(record['id'], 7)
        self.assertEqual(sync.deleted, {8})
        self.assertEqual(set(record['amo_customers']), {1})
        self.assertEqual(record['amo_leads'][10]['general']['name'], 'Latest')
        self.assertEqual(record['amo_contacts'][90]['general']['phone'], '123')
        self.assertEqual(record['send_methods'], [
            {'type': 'mail', 'value': 'a@test', 'desc': 'winner'},
            {'type': 'sms', 'value': '123'},
        ])

    def test_merge_rebinds_indices_for_the_next_lead_and_merges_seen_sets(self):
        sync = CustomerSync([
            stored(7, leads=[lead(10, 'first')]),
            stored(8, customers=[customer(1, 'first')], leads=[lead(11, 'second')]),
            stored(9, customers=[customer(2, 'second')]),
        ])
        sync.save_customer(customer(1, 'first'))
        sync.save_customer(customer(2, 'second'))
        first = sync.save_lead(lead(10, 'first'))
        self.assertEqual(sync.save_lead(lead(11, 'second')), first)
        sync.cleanup()
        self.assertEqual(len(sync.records), 1)
        self.assertEqual(sync.records[first]['id'], 7)
        self.assertEqual(set(sync.records[first]['amo_customers']), {1, 2})
        self.assertEqual(set(sync.records[first]['amo_leads']), {10, 11})
        self.assertEqual(sync.deleted, {8, 9})

    def test_seen_ids_accumulate_instead_of_resetting(self):
        sync = CustomerSync()
        key = sync.save_customer(customer(1))
        sync.save_lead(lead(10))
        sync.save_lead(lead(11))
        sync.cleanup()
        self.assertEqual(set(sync.records[key]['amo_leads']), {10, 11})

    def test_full_cleanup_checks_each_item_and_handles_none_names(self):
        sync = CustomerSync([stored(
            7, customers=[customer(1)],
            leads=[lead(10), lead(11), lead(12)],
            contacts=[nested(90), nested(91), nested(92)],
            companies=[nested(80), nested(81), nested(82)],
        )])
        key = sync.save_customer(customer(
            1, contacts=[{'id': 90}, {'id': 92, 'name': 'УДАЛИТЬ контакт'}],
            companies=[{'id': 80}, {'id': 82, 'name': 'Удалить компанию'}],
        ))
        sync.save_lead(lead(10, name=None))
        sync.save_lead(lead(12, name='Нужно УдАлИтЬ'))
        sync.cleanup()
        record = sync.records[key]
        self.assertEqual(set(record['amo_leads']), {10})
        self.assertIsNone(record['amo_leads'][10]['general']['name'])
        self.assertEqual(set(record['amo_contacts']), {90})
        self.assertEqual(set(record['amo_companies']), {80})

    def test_id_only_links_preserve_contact_and_company_details(self):
        sync = CustomerSync([stored(
            7, customers=[customer(1)], contacts=[nested(90, phone='123')],
            companies=[nested(80, name='Company', inn='456')],
        )])
        key = sync.save_customer(customer(1, contacts=[{'id': 90}], companies=[{'id': 80}]))
        sync.cleanup()
        self.assertEqual(sync.records[key]['amo_contacts'][90]['general']['phone'], '123')
        self.assertEqual(sync.records[key]['amo_companies'][80]['general']['inn'], '456')

    def test_lead_links_are_stored_and_seen(self):
        sync = CustomerSync()
        key = sync.save_lead(lead(10, contacts=[{'id': 90}], companies=[{'id': 80}]))
        sync.cleanup()
        self.assertEqual(set(sync.records[key]['amo_contacts']), {90})
        self.assertEqual(set(sync.records[key]['amo_companies']), {80})

    def test_successful_empty_export_removes_old_aggregates(self):
        sync = CustomerSync([stored(7, customers=[customer(1)]), stored(8, leads=[lead(10)])])
        sync.cleanup()
        self.assertEqual(sync.records, {})
        self.assertEqual(sync.deleted, {7, 8})

    def test_unchanged_documents_do_not_become_pending_updates(self):
        first_customer, first_lead = customer(1), lead(10)
        sync = CustomerSync([stored(7, customers=[first_customer], leads=[first_lead])])
        sync.save_customer(customer(1))
        sync.save_lead(lead(10))
        sync.cleanup()
        self.assertEqual(sync.changed, set())
        self.assertEqual(sync.deleted, set())

    def test_corrupt_snapshot_with_duplicate_crm_ids_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate CRM id'):
            CustomerSync([stored(7, leads=[lead(10)]), stored(8, leads=[lead(10)])])


class CrmInputTest(unittest.TestCase):
    def test_schema_preserves_raw_json_and_normalizes_fields(self):
        raw = {
            'id': 1, 'name': 'Customer', 'extra_api_field': {'keep': True},
            'custom_fields_values': [
                {'field_name': 'Логин', 'field_id': 10, 'values': [{'value': 'Exact'}]},
                {'field_name': 'Робот', 'field_id': 11, 'values': [{'value': False}]},
                {'field_name': 'Оплата с НДС', 'field_id': 12, 'values': [{'value': False}]},
            ],
        }
        entity = Customer.get_schema().load(raw)
        self.assertEqual(entity.as_dict(), raw)
        self.assertEqual(entity.get_field('Логин'), 'Exact')
        general = get_customer_json(entity)['general']
        self.assertFalse(general['is_robot'])
        self.assertFalse(general['is_nds'])

    def test_null_custom_fields_are_safe(self):
        entity = Lead(id=1, custom_fields_values=None)
        self.assertIsNone(entity.get_field('Логин'))
        self.assertEqual(entity.as_dict()['id'], 1)

    def test_lead_reads_embedded_contacts_companies_and_tags(self):
        entity = Lead(id=1, _embedded={
            'contacts': [{'id': 90}], 'companies': [{'id': 80}], 'tags': [{'id': 70}],
        })
        self.assertEqual(entity.contacts, [{'id': 90}])
        self.assertEqual(entity.companies, [{'id': 80}])
        self.assertEqual(entity.tags, [{'id': 70}])

    @staticmethod
    def response(payload, status=200):
        return SimpleNamespace(
            status_code=status, json=lambda: payload,
            url='https://crm.test/leads', request=SimpleNamespace(method='GET'),
        )

    def test_last_full_page_without_next_link_completes(self):
        response = self.response({'_embedded': {'leads': [{'id': 1}, {'id': 2}]}})
        with patch('amocrm.requests.get', return_value=response) as request:
            self.assertEqual([item.id for item in amocrm_get(Lead, limit=2)], [1, 2])
        self.assertEqual(request.call_count, 1)

    def test_short_page_with_next_link_is_not_treated_as_complete(self):
        first = self.response({
            '_embedded': {'leads': [{'id': 1}]},
            '_links': {'next': {'href': 'https://crm.test/page2'}},
        })
        second = self.response({'_embedded': {'leads': [{'id': 2}]}})
        with patch('amocrm.requests.get', side_effect=[first, second]) as request, \
                patch('amocrm.time.sleep'):
            self.assertEqual([item.id for item in amocrm_get(Lead, limit=2)], [1, 2])
        self.assertEqual(request.call_count, 2)

    def test_error_on_next_page_is_not_an_empty_successful_export(self):
        first = self.response({
            '_embedded': {'leads': [{'id': 1}]},
            '_links': {'next': {'href': 'https://crm.test/page2'}},
        })
        with patch('amocrm.requests.get', side_effect=[first, self.response({}, status=500)]), \
                patch('amocrm.time.sleep'):
            with self.assertRaises(AmoCrmError):
                list(amocrm_get(Lead, limit=1))

    def test_malformed_next_link_raises_instead_of_truncating_export(self):
        response = self.response({'_embedded': {'leads': [{'id': 1}]}, '_links': {'next': {}}})
        with patch('amocrm.requests.get', return_value=response):
            with self.assertRaises(AmoCrmError):
                list(amocrm_get(Lead))

    def test_pagination_links_must_be_an_object_when_present(self):
        embedded = {'leads': [{'id': 10}]}
        for invalid in ([], None, False, 0, ''):
            with self.subTest(links=invalid):
                response = self.response({'_embedded': embedded, '_links': invalid})
                with patch('amocrm.requests.get', return_value=response):
                    with self.assertRaisesRegex(AmoCrmError, 'Invalid CRM pagination links'):
                        list(amocrm_get(Lead))

        last = self.response({'_embedded': embedded, '_links': {}})
        with patch('amocrm.requests.get', return_value=last):
            self.assertEqual([item.id for item in amocrm_get(Lead)], [10])

if __name__ == '__main__':
    unittest.main()