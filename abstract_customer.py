import json
import logging
from collections import Counter, defaultdict
from typing import Optional, Dict

from sqlalchemy import column, func, null, select, text, update, values
from sqlalchemy.dialects.postgresql import JSONB, insert

from amocrm import Customer, Lead
from models import AbstractCustomer, db, AbcCustomerEntities

logger = logging.getLogger(__name__)


def update_jsonb_field(entity_id: int,
                       attribute: AbcCustomerEntities,
                       index: int, new_value: Dict,
                       table_name='abstract_customer'):
    """Обновление jsonb поля в указанной таблице.
    :param table_name: Название таблицы (должно быть прописано).
    :param entity_id: ид абстрактного покупателя.
    :param attribute: Поле таблицы, которое надо обновить в формате Enum.
    :param index: Индекс изменения - цифра если массив, массив строк если словарь. Цифра должна быть точной.
    :param new_value: Новые данные для изменения
    """
    if table_name != 'abstract_customer':
        raise Exception("Неизвестная таблица")
    query = text(f"""
        UPDATE {table_name}
        SET {attribute.value} = jsonb_set({attribute.value}, :path, :value)
        WHERE id = :entity_id
    """)
    db.session.execute(query, {'path': f'{{{index}}}', 'value': json.dumps(new_value), 'entity_id': entity_id})


def dict_compare_merge(l_dict1, l_dict2):
    d = defaultdict(dict)
    for i in l_dict1 + l_dict2:
        d[i['general']['id']].update(i)

    return list(d.values())


def get_customer_json(customer: Customer) -> dict:
    return {
        'general': {
            'id': customer.id,
            'login': customer.get_field('Логин'),
            'billing_type': customer.get_field('Вид оплаты'),
            'is_robot': bool(customer.get_field('Робот')),
            'is_nds': bool(customer.get_field('Оплата с НДС')),
            'system': customer.get_field('Система'),
            'host': customer.get_field('Хост'),
            'name': customer.name,
        },
        'api_value': customer.as_dict()
    }


def get_lead_json(lead: Lead) -> dict:
    return {
        'general': {
            'id': lead.id,
            'login': lead.get_field('Логин'),
            'name': lead.name,
        },
        'api_value': lead.as_dict()
    }


def get_abccustomer_by_lead_login(lead_login: str) -> Optional[AbstractCustomer]:
    customers = db.session.query(AbstractCustomer).filter(
        AbstractCustomer.amo_leads.op('@>')([{'general': {'login': lead_login}}])).all()

    if len(customers) > 1:
        logger.warning(f"Lead {lead_login} has more than one abccustomer")
        return None
    if not customers:
        return None

    return customers[0]


def get_abccustomer_by_amocustomer_login(customer_login: str) -> Optional[AbstractCustomer]:
    customers = db.session.query(AbstractCustomer).filter(
        AbstractCustomer.amo_customers.op('@>')([{'general': {'login': customer_login}}])).all()

    if len(customers) > 1:
        logger.warning(f"Customer {customer_login} has more than one abccustomer")
        return None
    if not customers:
        return None

    return customers[0]


def create_or_update_customer(abstract_customer: Optional[AbstractCustomer], amo_customer: Customer):
    if abstract_customer is None:
        new_abstract_customer = AbstractCustomer(
            amo_customers=[get_customer_json(amo_customer)],
        )
        db.session.add(new_abstract_customer)
        return new_abstract_customer

    abc_amo_customers = abstract_customer.amo_customers
    if not abc_amo_customers:
        # Не было покупателей
        abstract_customer.amo_customers = [get_customer_json(amo_customer)]
        return abstract_customer

    index = [idx for idx, c in enumerate(abstract_customer.amo_customers) if c['general']['id'] == amo_customer.id]
    if not index:
        index = len(abstract_customer.amo_customers) + 1
    else:
        index = index[0]

    update_jsonb_field(entity_id=abstract_customer.id,
                       attribute=AbcCustomerEntities.AmoCustomer,
                       index=index,
                       new_value=get_customer_json(amo_customer))
    return abstract_customer


def create_or_update_lead(abc_customer: Optional[AbstractCustomer], amo_lead: Lead) -> AbstractCustomer:
    if abc_customer is None:
        new_abstract_customer = AbstractCustomer(
            amo_leads=[get_lead_json(amo_lead)])
        db.session.add(new_abstract_customer)
        db.session.commit()
        return new_abstract_customer

    if not abc_customer.amo_leads:
        abc_customer.amo_leads = [get_lead_json(amo_lead)]
        db.session.commit()
        return abc_customer

    index = [idx for idx, c in enumerate(abc_customer.amo_leads) if c['general']['id'] == amo_lead.id]
    if not index:
        index = len(abc_customer.amo_leads) + 1
    else:
        index = index[0]

    update_jsonb_field(entity_id=abc_customer.id,
                       attribute=AbcCustomerEntities.AmoLead,
                       index=index,
                       new_value=get_lead_json(amo_lead))
    db.session.commit()
    return abc_customer


CRM_FIELDS = ('amo_customers', 'amo_leads', 'amo_contacts', 'amo_companies')
SEARCH_FIELDS = CRM_FIELDS[:2]
JSON_FIELDS = CRM_FIELDS + ('send_methods',)
MAX_BATCH_BYTES = 8 * 1024 * 1024


def _document_id(document):
    if not isinstance(document, dict) or not isinstance(document.get('general'), dict):
        raise ValueError('A CRM document must contain a general dictionary')
    general = document['general']
    entity_id = general.get('id')
    if isinstance(entity_id, bool) or not isinstance(entity_id, int) or entity_id <= 0:
        raise ValueError('A CRM entity must have a positive integer id')
    for field in ('login', 'name'):
        if general.get(field) is not None and not isinstance(general[field], str):
            raise ValueError(f'{field} must be a string or null')
    return entity_id


def _nested_document(raw):
    if not isinstance(raw, dict):
        raise ValueError('An embedded CRM entity must be a dictionary')
    if 'general' in raw:
        document = raw
    else:
        general = {name: raw[name] for name in ('id', 'name', 'phone', 'inn') if name in raw}
        document = {'general': general, 'api_value': dict(raw)}
    _document_id(document)
    return document


def _merge_nested(previous, fresh):
    """An id-only reference must not erase a stored contact/company profile."""
    if previous is None:
        return fresh
    return {
        **previous,
        **fresh,
        'general': {**previous['general'], **fresh['general']},
        'api_value': {**(previous.get('api_value') or {}), **(fresh.get('api_value') or {})},
    }


def _batches(rows, size):
    batch = []
    byte_count = 0
    for row in rows:
        row_bytes = len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode('utf-8'))
        if batch and (len(batch) >= size or byte_count + row_bytes > MAX_BATCH_BYTES):
            yield batch
            batch = []
            byte_count = 0
        batch.append(row)
        byte_count += row_bytes
    if batch:
        yield batch


class CustomerSync:
    """
    Снимок БД на один проход: сопоставление и очистка до любых SQL-записей.
    Ключи кэша не зависят от ID в БД; документы хранятся словарями по CRM ID,
    поэтому добавление многих сделок в один агрегат не пересобирает массив
    """

    def __init__(self, rows=()):
        self.records = {}
        self.by_id = {field: {} for field in SEARCH_FIELDS}
        self.by_login = {field: defaultdict(Counter) for field in SEARCH_FIELDS}
        self.seen = {}
        self.changed = set()
        self.deleted = set()
        self._next_key = 1
        for row in rows:
            self._new_record(dict(row))

    def _new_record(self, row=None):
        key = self._next_key
        self._next_key += 1
        raw = row if row is not None else {}
        record = {'id': raw.get('id'), 'send_methods': raw.get('send_methods'), '_empty': {}}
        for field in CRM_FIELDS:
            items = raw.get(field)
            if items is not None and not isinstance(items, list):
                raise ValueError(f'{field} must be an array or null')
            record[field] = {_document_id(item): item for item in items or []}
            record['_empty'][field] = None if items is None else []
        self.records[key] = record
        for field in SEARCH_FIELDS:
            for document in record[field].values():
                self._index(key, field, document)
        if row is None:
            self.changed.add(key)
        return key


    def _index(self, key, field, document):
        entity_id = _document_id(document)
        previous_key = self.by_id[field].get(entity_id)
        if previous_key is not None and previous_key != key:
            raise ValueError(f'Duplicate CRM id {entity_id} in different {field} aggregates')
        self.by_id[field][entity_id] = key
        login = document['general'].get('login')
        if login:
            self.by_login[field][login][key] += 1

    def _unindex(self, key, field, document):
        self.by_id[field].pop(document['general']['id'], None)
        login = document['general'].get('login')
        if login:
            counts = self.by_login[field][login]
            counts[key] -= 1
            if counts[key] == 0:
                del counts[key]
            if not counts:
                del self.by_login[field][login]

    def _unique_login(self, field, login):
        matches = self.by_login[field].get(login, {})
        if len(matches) == 1:
            return next(iter(matches))
        if len(matches) > 1:
            logger.warning('Ambiguous login %r in %s', login, field)
        return None


    def _put(self, key, field, document):
        entity_id = _document_id(document)
        record = self.records[key]
        previous = record[field].get(entity_id)
        if previous == document:
            return
        if field in SEARCH_FIELDS:
            if previous is not None:
                self._unindex(key, field, previous)
            self._index(key, field, document)
        record[field][entity_id] = document
        record['_empty'][field] = []
        self.changed.add(key)

    def _mark_seen(self, key, field, entity_id):
        if key not in self.seen:
            self.seen[key] = {name: set() for name in CRM_FIELDS}
        self.seen[key][field].add(entity_id)

    def _collect_links(self, key, entity):
        for field, attribute in (('amo_contacts', 'contacts'), ('amo_companies', 'companies')):
            for raw in getattr(entity, attribute, None) or []:
                document = _nested_document(raw)
                entity_id = _document_id(document)
                merged = _merge_nested(self.records[key][field].get(entity_id), document)
                self._put(key, field, merged)
                self._mark_seen(key, field, entity_id)