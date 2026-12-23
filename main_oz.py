import asyncio
import logging

import nest_asyncio

from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import OperationalError

from database import OzDbConnection
from ozon_sdk.ozon_api import OzonApi
from ozon_sdk.entities import FinanceAccrual, FinanceAccrualMoney
from data_classes import DataOperation
from ozon_sdk.errors import ClientError

nest_asyncio.apply()

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s')
logger = logging.getLogger(__name__)

# Лимит accrual/postings — до 200 отправлений за запрос
POSTINGS_CHUNK = 200
# Тип начисления «Вознаграждение за продажу» в справочнике /v1/finance/accrual/types
SALE_COMMISSION_TYPE_ID = 69


def _f(money: FinanceAccrualMoney | None) -> float:
    return round(float(money.amount), 2) if money and money.amount is not None else 0.0


async def get_accruals(api_user: OzonApi, date: str) -> list[FinanceAccrual]:
    """Все начисления кабинета за день (пагинация по last_id)."""
    accruals, last_id = [], ''
    while True:
        answer = await api_user.get_finance_accrual_by_day(date=date, last_id=last_id)
        accruals.extend(answer.accruals)
        if not answer.accruals or not answer.last_id:
            break
        last_id = answer.last_id
    return accruals


async def get_posting_details(api_user: OzonApi, posting_numbers: list[str]) -> dict:
    """Детали из accrual/postings (в by-day их нет или они уже за вычетом скидок Ozon):
    {(posting_number, sku, accrual_date): {'quantity', 'commission', 'seller_price'}}.

    commission — строка type 69 «Вознаграждение за продажу»: полная комиссия
    по прайс-листу ДО вычета бонусов/скидок Ozon (при возврате приходит плюсом).
    seller_price — цена за единицу из той же строки.
    Ключ включает дату, потому что по одному отправлению продажа и возврат
    приходят отдельными начислениями в разные дни.
    """
    details = {}
    posting_numbers = sorted(set(posting_numbers))
    for start in range(0, len(posting_numbers), POSTINGS_CHUNK):
        answer = await api_user.get_finance_accrual_postings(posting_numbers=posting_numbers[start:start + POSTINGS_CHUNK])
        for posting in answer.posting_accruals:
            for line in posting.accruals:
                key = (posting.posting_number, str(line.sku), line.accrual_date)
                detail = details.setdefault(key, {'quantity': None, 'sale': None, 'return': None})
                if line.type_id == SALE_COMMISSION_TYPE_ID:
                    # продажа и возврат могут прийти одним днём: у продажи комиссия
                    # удерживается (минус), у возврата — возвращается (плюс); не смешиваем
                    side = 'return' if _f(line.accrued) > 0 else 'sale'
                    bucket = detail[side] or {'commission': 0.0, 'seller_price': None, 'quantity': None}
                    bucket['commission'] = round(bucket['commission'] + _f(line.accrued), 2)
                    if line.seller_price is not None:
                        bucket['seller_price'] = _f(line.seller_price)
                    if line.quantity:
                        bucket['quantity'] = line.quantity
                    detail[side] = bucket
                elif detail['quantity'] is None and line.quantity:
                    detail['quantity'] = line.quantity
    return details


async def add_oz_main_entry(db_conn: OzDbConnection, client_id: str, api_key: str, date_now: datetime) -> None:
    """
        Добавление записей в таблицу `oz_main_table` за указанную дату.
        Источник — начисления finance/accrual/by-day (замена отключённого finance/transaction/list):
        строка создаётся по каждому начислению продажи/возврата товара, суммы берутся из него же.

        Args:
            db_conn (OzDbConnection): Объект соединения с базой данных.
            client_id (str): ID кабинета.
            api_key (str): API KEY кабинета.
            date_now (datetime): Дата начислений.
    """

    accrual_date = date_now.date()
    logger.info(f"За период с <{date_now}> до <{date_now + timedelta(days=1) - timedelta(microseconds=1)}>")

    list_operation = []
    dict_sku = db_conn.get_oz_sku_vendor_code(client_id=client_id)

    # Инициализация API-клиента Ozon
    api_user = OzonApi(client_id=client_id, api_key=api_key)

    accruals = await get_accruals(api_user, date=accrual_date.isoformat())

    # Продажи и возвраты — начисления категории POSTING с блоком commission у товара
    sales = []
    for accrual in accruals:
        if accrual.accrued_category != 'POSTING' or not accrual.posting:
            continue
        for product in accrual.posting.products:
            if product.commission:
                sales.append((accrual, product))

    details = await get_posting_details(api_user, [accrual.unit_number for accrual, _ in sales])

    for accrual, product in sales:
        posting_number = accrual.unit_number
        delivery_schema = (accrual.posting.delivery_schema or '').upper()   # Fbo -> FBO
        sku = str(product.sku)

        sale_amount = _f(product.commission.sale_amount)      # реализовано на сумму (деньги покупателя + соинвест)
        comm_net = _f(product.commission.commission)          # итоговая комиссия (уже за вычетом скидок Ozon)
        bonus_points = _f(product.commission.bonus)           # начислено баллов за скидки
        coinvestment = _f(product.commission.coinvestment)    # соинвест (программа партнёров)

        # Отмена/возврат приходит отдельным начислением с отрицательной суммой продажи
        type_of_transaction = 'delivered' if sale_amount >= 0 else 'cancelled'

        detail = details.get((posting_number, sku, (accrual.date or accrual_date.isoformat())[:10]), {})
        bucket = detail.get('sale' if type_of_transaction == 'delivered' else 'return') or {}
        # Полная комиссия по прайс-листу, до вычета бонусов (type 69; при возврате — плюсом)
        commission = bucket.get('commission') or 0.0
        # Итоговая цена продажи за единицу: в ней уже сидят и комиссия, и бонусы;
        # выплата за товар = sale + commission (bonus справочный, второй раз не прибавлять)
        seller_price = bucket.get('seller_price') or _f(product.commission.seller_price)
        if not seller_price:
            # вывод из by-day: реализовано + бонусы + итоговая комиссия − полная комиссия
            seller_price = round(sale_amount + bonus_points + comm_net - commission, 2)

        quantity = bucket.get('quantity') or detail.get('quantity') or 1

        sale = seller_price if type_of_transaction == 'delivered' else -abs(seller_price)
        # Бонусы = вся компенсация Ozon (баллы за скидки + соинвест + скидка за счёт
        # комиссии) = цена продажи минус живые деньги покупателя
        bonus = round(sale * quantity - (sale_amount - coinvestment), 2)
        # sale и bonus — за единицу товара, commission — общая (так исторически заполнена таблица)
        if quantity > 1:
            bonus = round(bonus / quantity, 2)
        if type_of_transaction == 'cancelled':
            quantity = -quantity

        # Артикул продавца: справочник карточек; для уценённых SKU — основной SKU
        if sku not in dict_sku:
            answer_info = await api_user.get_product_info_discounted(discounted_skus=[sku])
            for info in answer_info.items:
                if sku == str(info.discounted_sku):
                    sku = str(info.sku)
        vendor_code = dict_sku.get(sku)
        if not vendor_code:
            if delivery_schema == 'FBO':
                answer_fb = await api_user.get_posting_fbo(posting_number=posting_number, analytics_data=True,
                                                           financial_data=True, translit=True)
            elif delivery_schema in ['FBS', 'RFBS']:
                answer_fb = await api_user.get_posting_fbs(posting_number=posting_number, analytics_data=True,
                                                           financial_data=True, translit=True)
            else:
                answer_fb = None
            if answer_fb:
                for fb_product in answer_fb.result.products:
                    if str(fb_product.sku) == str(product.sku):
                        vendor_code = fb_product.offer_id
            if not vendor_code:
                logger.warning(f'Не найден артикул для sku {sku} ({posting_number})')
                continue

        # Добавление операции в список
        list_operation.append(DataOperation(client_id=client_id,
                                            accrual_date=accrual_date,
                                            type_of_transaction=type_of_transaction,
                                            vendor_code=vendor_code,
                                            delivery_schema=delivery_schema,
                                            posting_number=posting_number,
                                            sku=sku,
                                            sale=sale,
                                            quantities=quantity,
                                            commission=commission,
                                            bonus=bonus))

    logger.info(f"Количество записей операций: {len(list_operation)}")
    db_conn.add_oz_operation(list_operations=list_operation)


async def main_func_oz(retries: int = 6) -> None:
    try:
        db_conn = OzDbConnection()
        db_conn.start_db()

        clients = db_conn.get_clients(marketplace="Ozon")

        date_now = datetime.now(tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

        for client in clients:
            try:
                logger.info(f"Добавление в базу данных компании '{client.name_company}'")
                await add_oz_main_entry(db_conn=db_conn,
                                        client_id=client.client_id,
                                        api_key=client.api_key,
                                        date_now=date_now - timedelta(days=1))
            except ClientError as e:
                logger.error(f'{e}')
    except OperationalError:
        logger.error(f'Не доступна база данных. Осталось попыток подключения: {retries - 1}')
        if retries > 0:
            await asyncio.sleep(10)
            await main_func_oz(retries=retries - 1)
    except Exception as e:
        logger.error(f'{e}')

if __name__ == "__main__":
    loop = asyncio.get_event_loop()
    loop.run_until_complete(main_func_oz())
    loop.stop()
