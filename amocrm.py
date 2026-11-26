import inspect
import time
from functools import lru_cache
from typing import Type, Any, Iterator

import requests

TRANSACTIONS = "transactions"
TASKS = "tasks"
CUSTOMERS = "customers"
COMPANIES = "companies"
CONTACTS = "contacts"
CUSTOM_FIELDS = "custom_fields"
LEADS = "leads"
TAGS = "tags"
PIPELINES = "pipelines"
STATUSES = "statuses"
NOTES = "notes"
EVENTS = "events"


class AmoCrmRepeatError(Exception):
    """Надо ещё раз запрос кинуть"""


class AmoCrmNoConten(Exception):
    """
    amocrm error not found
    """


class AmoCrmSearchError(Exception):
    """
    amocrm error when search
    """


class AmoCrmError(Exception):
    errors = {
        "301": 'Moved permanently',
        "400": 'Bad request',
        "401": 'Unauthorized',
        "403": 'Forbidden',
        "404": 'Not found',
        "500": 'Internal server error',
        "502": 'Bad gateway',
        "503": 'Service unavailable',
        "429": 'Requests Per Second Exceeded'
    }

    def __init__(self, msg=None, error_code=None):
        self.error_code = error_code
        self.error_description = self.errors.get(str(error_code), f'Undescribed error: {error_code}')
        self.msg = f"{msg or 'AmoCRM error'}, {self.error_description}"
        super().__init__(self.msg)


class AmoCrmCompaniesMoreThanOne(Exception):
    """
    amocrm error when found companies > 1
    """

def normalize_custom_fields(raw):
    """
    Нормализуем всё что приходит из API и с подготовленного
    словаря под один контракт - get_field
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {
            name: dict(value) if isinstance(value, dict) else {'value': value}
            for name, value in raw.items()
        }
    if not isinstance(raw, list):
        raise ValueError('custom_fields_values must be a list, dictionary or null')
    result = {}
    for field in raw:
        if not isinstance(field, dict) or not field.get('field_name'):
            raise ValueError('A custom field must contain field_name')
        values = field.get('values') or []
        if not isinstance(values, list) or (values and not isinstance(values[0], dict)):
            raise ValueError('Custom field values must be a list of dictionaries')
        result[field['field_name']] = {
            'id': field.get('field_id'),
            'value': values[0].get('value') if values else field.get('value'),
        }
    return result


@lru_cache(maxsize=None)
def _constructor_parameters(entity_cls):
    return inspect.signature(entity_cls).parameters


class _EntitySchema:
    """
    Минимальный считыватель для
    существующих классов сущностей, без нового API-клиента
    """

    def __init__(self, entity_cls, many):
        self.entity_cls = entity_cls
        self.many = many

    def load(self, data):
        if self.many:
            if not isinstance(data, list):
                raise ValueError('Expected a list of CRM entities')
            return [self._load_one(item) for item in data]
        return self._load_one(data)

    def _load_one(self, item):
        if not isinstance(item, dict):
            raise ValueError('A CRM entity must be a dictionary')
        arguments = {}
        for name, parameter in _constructor_parameters(self.entity_cls).items():
            if name in item:
                arguments[name] = item[name]
            elif parameter.default is inspect.Parameter.empty:
                arguments[name] = None
        entity = self.entity_cls(**arguments)
        entity._api_value = dict(item)
        return entity


class BaseEntity:
    """
    base class for entity
    """
    schema = None
    entity_name = None
    url = None
    custom_fields_values = None
    PATCH_FIELDS = None

    @classmethod
    def get_schema(cls, many=False):
        return _EntitySchema(cls, many)

    def as_dict(self):
        if hasattr(self, '_api_value'):
            return dict(self._api_value)
        return {
            name: getattr(self, name)
            for name in _constructor_parameters(type(self))
        }

    def __str__(self):
        return f"<{type(self).__name__}: {self.name}, {self.id}>"

    def __repr__(self):
        return str(self)

    def get_field(self, field_name):
        if not isinstance(self.custom_fields_values, dict):
            self.custom_fields_values = normalize_custom_fields(self.custom_fields_values)
        return (self.custom_fields_values.get(field_name) or {}).get('value')

    def set_field(self, field_name, field_value, field_id=None):
        if not isinstance(self.custom_fields_values, dict):
            self.custom_fields_values = normalize_custom_fields(self.custom_fields_values)
        custom_field = self.custom_fields_values.get(field_name)
        if custom_field is None:
            if field_id is None:
                raise KeyError(f"Not found custom field with key: {field_name}")
            self.custom_fields_values[field_name] = dict(id=field_id, value=field_value)
            return
        if custom_field.get('id'):
            custom_field['value'] = field_value
        elif field_id:
            custom_field['value'] = field_value
            custom_field['id'] = field_id
        else:
            raise ValueError(f"Custom field {field_name} without id")

    def get_url(self):
        return self.url


class Customer(BaseEntity):
    """
    class for amocrm customer
    """
    url = "api/v4/customers"
    entity_name = CUSTOMERS

    def __init__(self,
                 id,
                 name,
                 next_price,
                 next_date,
                 responsible_user_id,
                 status_id,
                 periodicity,
                 created_by,
                 updated_by,
                 created_at,
                 updated_at,
                 closest_task_at,
                 is_deleted,
                 ltv,
                 purchases_count,
                 average_check,
                 account_id,
                 custom_fields_values,
                 _embedded=None
                 ):
        self.id = id
        self.name = name
        self.next_price = next_price
        self.next_date = next_date
        self.responsible_user_id = responsible_user_id
        self.status_id = status_id
        self.periodicity = periodicity
        self.created_by = created_by
        self.updated_by = updated_by
        self.created_at = created_at
        self.updated_at = updated_at
        self.closest_task_at = closest_task_at
        self.is_deleted = is_deleted
        self.ltv = ltv
        self.purchases_count = purchases_count
        self.average_check = average_check
        self.account_id = account_id
        self.custom_fields_values = normalize_custom_fields(custom_fields_values)
        self._embedded = _embedded

        self.companies = []
        self.contacts = []
        self._new_next_date = None
        if not _embedded:
            return
        if _embedded.get(COMPANIES):
            self.companies = _embedded.get(COMPANIES)
        if _embedded.get(CONTACTS):
            self.contacts = _embedded.get(CONTACTS)


class Lead(BaseEntity):
    """
    class for amocrm lead
    """
    url = "api/v4/leads"
    entity_name = LEADS
    PATCH_FIELDS = ("custom_fields_values", "id")

    def __init__(self,
                 name=None,
                 id=None,
                 price=None,
                 responsible_user_id=None,
                 group_id=None,
                 status_id=None,
                 pipeline_id=None,
                 source_id=None,
                 created_by=None,
                 updated_by=None,
                 created_at=None,
                 updated_at=None,
                 closest_task_at=None,
                 is_deleted=None,
                 score=None,
                 account_id=None,
                 custom_fields_values=None,
                 _embedded=None
                 ):
        self.id = id
        self.name = name
        self.price = price
        self.responsible_user_id = responsible_user_id
        self.group_id = group_id
        self.status_id = status_id
        self.pipeline_id = pipeline_id
        self.source_id = source_id
        self.created_by = created_by
        self.updated_by = updated_by
        self.created_at = created_at
        self.updated_at = updated_at
        self.closest_task_at = closest_task_at
        self.is_deleted = is_deleted
        self.score = score
        self.account_id = account_id
        self.custom_fields_values = normalize_custom_fields(custom_fields_values)
        self._embedded = _embedded
        self.tags = []
        self.contacts = []
        self.companies = []
        if not _embedded:
            return
        self.contacts = _embedded.get(CONTACTS) or []
        self.companies = _embedded.get(COMPANIES) or []
        self.tags = _embedded.get(TAGS) or []


def amocrm_get(obj_cls: Type[BaseEntity],
               page: int = None,
               limit: int = 250,
               _filter: dict = None,
               _with: str = None,
               query: Any = None,
               custom_filter: dict = None) -> Iterator[BaseEntity]:
    params = {}
    if page:
        params['page'] = page
    if limit:
        params['limit'] = limit
    if _filter:
        for key, value in _filter.items():
            filter_key = f'filter[{key}]'
            if isinstance(value, list):
                filter_key = f'{filter_key}[]'
            params[filter_key] = value
    if _with:
        if isinstance(_with, list):
            params['with'] = ",".join(_with)
        else:
            params['with'] = _with
    if query:
        params[f'query'] = query

    headers = {}
    base_url = ""
    url = f"{base_url}{obj_cls.url}"
    entity_name = obj_cls.entity_name
    schema = obj_cls.get_schema(many=True)

    while True:
        response = None
        json_data = None
        try:
            for try_attempt in range(4):  # 0..3 — до 4 попыток на один запрос
                try:
                    response = requests.get(url, params=params, headers=headers, timeout=120)
                    json_data = response_handler(response)
                    break
                except AmoCrmRepeatError as e:
                    if try_attempt >= 3:
                        raise e
                    # повторить тот же запрос (тот же url, params), без нового get() с начала
                except AmoCrmNoConten:
                    raise
                except Exception as e:
                    raise AmoCrmError(f"[!] {response.status_code if response else '<No code!>'} |"
                                      f" Неожиданная AMOCRM ошибка {e} ") from e
        except AmoCrmNoConten:
            break
        if not isinstance(json_data, dict):
            raise AmoCrmError('Expected a JSON object from CRM')
        if json_data is not None:
            for entity in schema.load(json_data['_embedded'][entity_name]):
                skip_entity = False
                if custom_filter:
                    # if custom filter is not None then check custom field,
                    # if at least one not equal filter, set skip_entity value True and break checker
                    #
                    for key, value in custom_filter.items():
                        if entity.get_field(key) != value:
                            skip_entity = True
                            break
                # check if should pass entity
                if skip_entity:
                    pass
                else:
                    yield entity

            # condition to stop while loop
            if page:
                break
            links = json_data.get('_links') or {}
            if not isinstance(links, dict):
                raise AmoCrmError('Invalid CRM pagination links')
            next_link = links.get('next')
            if next_link is None:
                break
            if not isinstance(next_link, dict) or not next_link.get('href'):
                raise AmoCrmError('Invalid CRM next-page link')
            time.sleep(1)
            # reset url and params for page iteration
            url = next_link['href']
            params = {}


def response_handler(response):
    if response.status_code == 204:
        raise AmoCrmNoConten(f"no content for {response.url}, method: {response.request.method}")
    elif response.status_code == 429:
        time.sleep(2)
        raise AmoCrmRepeatError()
    elif response.status_code != 200:
        json_data = {}
        try:
            json_data = response.json()
        except Exception:
            pass
        raise AmoCrmError(error_code=response.status_code, msg=json_data)
    return response.json()
