import logging

from sqlalchemy import text

from abstract_customer import load_sync
from amocrm import COMPANIES, CONTACTS, Customer, Lead, amocrm_get
from models import db

logger = logging.getLogger(__name__)


def collect_leads_customers(is_full=True, *, customers=None, leads=None, batch_size=1000):
    """
    Сопоставляет CRM-сущности в памяти и сохраняет удачный проход одной транзакцией
    Необязательные итераторы дают ту же точку входа без живого клиента CRM
    Явно пустой итератор считается корректной завершённой выгрузкой, а не отсутствием источника
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError('batch_size must be a positive integer')
    session = db.session
    try:
        # Выстраивает синхронизации в очередь и защищает снимок от других writer'ов
        # Обычные SELECT этой блокировкой таблицы не блокируются
        session.execute(text('LOCK TABLE abstract_customer IN SHARE ROW EXCLUSIVE MODE'))
        sync = load_sync(session)

        if customers is None:
            customers = amocrm_get(Customer, _with=f'{COMPANIES},{CONTACTS}')
        for customer in customers:
            if not is_full and customer.status_id == 111349:
                continue
            sync.save_customer(customer)
        logger.info('Collected customers; full=%s', is_full)

        if leads is None:
            leads = amocrm_get(Lead, _with=f'{COMPANIES},{CONTACTS}')
        for lead in leads:
            if not is_full and lead.status_id == 143:
                continue
            sync.save_lead(lead)
        logger.info('Collected leads; full=%s', is_full)

        if is_full:
            sync.cleanup()
        sync.persist(session, batch_size=batch_size)
        session.commit()
    except BaseException:
        # Interrupts must release the lock and roll back preceding SQL batches too.
        session.rollback()
        logger.exception('Synchronization interrupted; all changes rolled back')
        raise