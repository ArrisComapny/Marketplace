import asyncio
import logging

import nest_asyncio

from datetime import datetime, date

from sqlalchemy.exc import OperationalError

from wb_sdk.errors import ClientError
from wb_sdk.wb_api import WBApi
from database import WBDbConnection
from data_classes import DataWBStock, DataWBStockFBS

nest_asyncio.apply()

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s')
logger = logging.getLogger(__name__)


async def load_cards_maps(api_user: WBApi) -> tuple[dict, dict]:
    """
        Строит справочник из карточек товара:
            nmID  -> (vendorCode, subjectName)
            chrtID -> techSize
        Нужен, т.к. новый метод остатков отдаёт только nmId/chrtId без метаданных.
    """
    nm_map, chrt_map = {}, {}
    updated_at, nm_id, limit = None, None, 100
    while True:
        answer = await api_user.get_cards_list(updated_at=updated_at, nm_id=nm_id, limit=limit)
        if not answer or not answer.cards:
            break
        for card in answer.cards:
            nm_map[card.nmID] = (card.vendorCode, card.subjectName)
            for size in card.sizes:
                if size.chrtID is not None:
                    chrt_map[size.chrtID] = size.techSize
        if len(answer.cards) < limit:
            break
        updated_at, nm_id = answer.cursor.updatedAt, answer.cursor.nmID
    return nm_map, chrt_map


# Явные переименования складов: имя нового метода -> каноническое (как в wb_orders
# и справочнике wb_region_warehouse). Пополняется по мере проверки.
WAREHOUSE_RENAME = {
    "Новосемейкино": "Самара (Новосемейкино)",
    "Склад СПБ Шушары Московское": "СПБ Шушары",
    # С 22.12.2026 метод отдаёт «Склад WB» вместо прежнего «Склад WB РФ»
    "Склад WB": "Склад WB РФ",
}


def normalize_warehouse(name: str) -> str:
    """
        Приводит имя склада из нового метода к каноническому (совпадающему с
        wb_orders и справочником wb_region_warehouse):
          1) явные переименования по WAREHOUSE_RENAME;
          2) снятие суффикса ' WB' (напр. 'Сарапул WB' -> 'Сарапул').
    """
    if not name:
        return name
    name = WAREHOUSE_RENAME.get(name, name)
    return name.removesuffix(' WB').rstrip()


async def get_stocks(db_conn: WBDbConnection, client_id: str, api_key: str) -> None:
    """
        Получает остатки на складах WB для кабинета через метод
        analytics/v1/stocks-report/wb-warehouses (замена устаревшего supplier/stocks).
        Метаданные (vendor_code/subject/size) подтягиваются из карточек товара.

        Args:
            db_conn (WBDbConnection): Объект соединения с базой данных.
            client_id (str): ID кабинета.
            api_key (str): API KEY кабинета.
    """
    list_stocks = []
    # (nmId, chrtId, склад) -> [остаток, в пути к клиенту, в пути от клиента]
    totals: dict[tuple, list[int]] = {}

    # Инициализация API-клиента WB
    api_user = WBApi(api_key=api_key)

    # 1) Справочник карточек: nmID -> (vendor_code, subject), chrtID -> размер
    nm_map, chrt_map = await load_cards_maps(api_user)
    # доп. источник: глобальный справочник карточек из БД (фолбэк vendor_code по sku)
    card_map = db_conn.get_wb_card_vendor_map()

    # 2) Остатки постранично (лимит нового метода: 1 запрос / 20 сек на аккаунт)
    offset, limit = 0, 1000
    while True:
        answer = await api_user.get_stocks_report_wb_warehouses(limit=limit, offset=offset)
        items = answer.data.items if (answer and answer.data) else []
        if not items:
            break

        for item in items:
            if item.quantity or item.inWayToClient or item.inWayFromClient:
                warehouse = normalize_warehouse(item.warehouseName)   # 'Сарапул WB' -> 'Сарапул'
                # Метод отдаёт несколько строк одного товара с одинаковым именем
                # склада (обезличенные склады, напр. «Склад WB») — суммируем их,
                # а не пропускаем как дубли.
                tot = totals.setdefault((item.nmId, item.chrtId, warehouse), [0, 0, 0])
                tot[0] += item.quantity or 0
                tot[1] += item.inWayToClient or 0
                tot[2] += item.inWayFromClient or 0

        if len(items) < limit:
            break
        offset += limit
        await asyncio.sleep(20)   # держим лимит 1 запрос / 20 сек

    for (nm, chrt, warehouse), (qty, to_client, from_client) in totals.items():
        vendor_code, subject = nm_map.get(nm, ('', ''))
        if not vendor_code:                                          # фолбэк: карточки кабинета из БД
            vendor_code = card_map.get(str(nm), '')
        list_stocks.append(DataWBStock(date=datetime.today().date(),
                                       client_id=client_id,
                                       sku=str(nm),
                                       vendor_code=vendor_code or '',
                                       size=chrt_map.get(chrt) or '',
                                       category='',
                                       subject=subject or '',
                                       warehouse=warehouse,
                                       quantity_warehouse=qty,
                                       quantity_to_client=to_client,
                                       quantity_from_client=from_client))

    logger.info(f"Количсетво строк: {len(list_stocks)}")
    db_conn.add_wb_stock_entry(list_stocks=list_stocks)

async def add_wb_fbs_stock_entry(db_conn: WBDbConnection, client_id: str, api_key: str) -> None:
    """
        Получаем данные об остатках на складах FBS по указанному клиенту.

        Args:
            db_conn (WBDbConnection): Объект соединения с базой данных.
            client_id (str): ID кабинета.
            api_key (str): API KEY кабинета.
    """

    list_stocks = []

    # Инициализация API-клиента WB
    api_user = WBApi(api_key=api_key)

    # Справочник chrtID (ID размера) -> (баркод, артикул продавца) из карточек товара:
    # метод остатков принимает и возвращает chrtId, в базу пишем баркод
    chrt_info = {}
    updated_at, nm_id, limit = None, None, 100
    while True:
        answer_cards = await api_user.get_cards_list(updated_at=updated_at, nm_id=nm_id, limit=limit)
        if not answer_cards or not answer_cards.cards:
            break
        for card in answer_cards.cards:
            for size in card.sizes:
                if size.chrtID is None:
                    continue
                barcode = size.skus[0] if size.skus else None
                chrt_info[size.chrtID] = (barcode, card.vendorCode)
        if len(answer_cards.cards) < limit:
            break
        updated_at, nm_id = answer_cards.cursor.updatedAt, answer_cards.cursor.nmID

    if not chrt_info:
        logger.info("Карточки товара не найдены")
        return

    chrt_ids = list(chrt_info.keys())

    answer_warehouses = await api_user.get_fbs_warehouses()

    for warehouse in answer_warehouses.result:
        warehouse_id = str(warehouse.id_field)
        for start in range(0, len(chrt_ids), 1000):
            chunk = chrt_ids[start:start + 1000]
            answer = await api_user.get_fbs_stocks(warehouse_id=warehouse_id, chrt_ids=chunk)
            for stock in answer.stocks:
                barcode, vendor_code = chrt_info.get(stock.chrtId, ('', ''))
                if stock.amount:
                    list_stocks.append(DataWBStockFBS(client_id=client_id,
                                                      warehouse_id=warehouse_id,
                                                      date=date.today(),
                                                      barcode=barcode,
                                                      vendor_code=vendor_code,
                                                      count=stock.amount))

    logger.info(f"Количество записей: {len(list_stocks)}")
    db_conn.add_wb_fbs_stocks(list_stocks=list_stocks)

async def main_wb_stock(retries: int = 6) -> None:
    try:
        db_conn = WBDbConnection()

        db_conn.start_db()

        clients = db_conn.get_clients(marketplace="WB")

        for client in clients:
            try:
                logger.info(f'Сбор информации о остатках на складах {client.name_company}')
                await get_stocks(db_conn=db_conn,
                                 client_id=client.client_id,
                                 api_key=client.api_key)
            except ClientError as e:
                logger.error(f'{e}')
            try:
                logger.info(f"Обновляем информацию об остатках на складах FBS компании {client.name_company}")
                await add_wb_fbs_stock_entry(db_conn=db_conn,
                                             client_id=client.client_id,
                                             api_key=client.api_key)
            except ClientError as e:
                logger.error(f'{e}')
    except OperationalError:
        logger.error(f'Не доступна база данных. Осталось попыток подключения: {retries - 1}')
        if retries > 0:
            await asyncio.sleep(10)
            await main_wb_stock(retries=retries - 1)
    except Exception as e:
        logger.error(f'{e}')

if __name__ == "__main__":
    loop = asyncio.get_event_loop()
    loop.run_until_complete(main_wb_stock())
    loop.stop()
