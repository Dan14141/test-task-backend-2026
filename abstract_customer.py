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