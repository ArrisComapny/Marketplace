import os
import sys
import gspread
import logging
import datetime
import pandas as pd

from psycopg2.extras import execute_values
from sqlalchemy import create_engine, text
from oauth2client.service_account import ServiceAccountCredentials

from config import DB_URL

# TCP keepalive: сеть между серверами рвёт "молчащие" соединения во время
# долгих запросов (БД пишет "connection to client lost", клиент получает
# "server closed the connection unexpectedly" или виснет навечно)
KEEPALIVE_ARGS = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 5,
}

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s')
logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

SCOPE = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
PATH_JSON = os.path.join(PROJECT_ROOT, 'templates', 'service-account-432709-1178152e9e49.json')

SPREADSHEET_NAME = 'Расчет себестоимости'
SHEET_NAME = 'Себесы'

COSTS_SPREADSHEET_NAME = 'Косты'

HEADER_COLOR = {"red": 0.2, "green": 0.4, "blue": 0.6}
FIRST_BAND_COLOR = {"red": 0.9, "green": 0.95, "blue": 0.95}
SECOND_BAND_COLOR = {"red": 0.98, "green": 0.98, "blue": 1.0}

column = ['date', 'vendor_code', 'cost']


def parse_date(value: str) -> datetime.date | None:
    """Парсит дату заголовка колонки ('01.12.26' или '01.12.2026')."""
    value = value.strip()
    for fmt in ('%d.%m.%y', '%d.%m.%Y'):
        try:
            return datetime.datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def get_values() -> list:
    """Читает лист 'Себесы': колонка A — артикул, строка 1 — даты недель, ячейки — себес."""
    logger.info('Подключаюсь к Google Таблице')
    creds = ServiceAccountCredentials.from_json_keyfile_name(PATH_JSON, SCOPE)
    client = gspread.authorize(creds)
    spreadsheet = client.open(SPREADSHEET_NAME)

    try:
        worksheet = spreadsheet.worksheet(SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        logger.error(f'Лист {SHEET_NAME} не найден в таблице {SPREADSHEET_NAME}')
        return []

    logger.info(f'Считываю лист {SHEET_NAME}')
    data = worksheet.get_all_values()

    if not data:
        logger.error(f'Лист {SHEET_NAME} пуст')
        return []

    dates = {}
    for col_idx, header in enumerate(data[0][1:], start=1):
        if not header.strip():
            continue
        date = parse_date(header)
        if date is None:
            logger.warning(f'Колонка {col_idx + 1} с заголовком {header!r} не похожа на дату, пропускаю')
            continue
        dates[col_idx] = date

    if not dates:
        logger.error('Не найдено ни одной колонки с датой')
        return []

    logger.info(f'Найдено колонок с датами: {len(dates)}, строк с артикулами: {len(data) - 1}')

    entry = []

    for row in data[1:]:
        vendor_code = row[0].lower().strip()
        if not vendor_code:
            continue
        for col_idx, date in dates.items():
            try:
                raw = row[col_idx].strip() if col_idx < len(row) else ''
                if not raw:
                    continue
                cost = round(float(raw.replace('\xa0', '').replace(' ', '').replace(',', '.')), 2)
                entry.append([date, vendor_code, cost])
            except Exception as e:
                logger.error(f'Ошибка получения данных строки {row[0]} за {date}: {str(e)}')

    logger.info(f'Подготовлено записей: {len(entry)}')

    return [dict(zip(column, row)) for row in entry]


def insert_new_vendor_codes(engine) -> None:
    """Добавляет в ip_vendor_code новые артикулы с МП (group='new'), как делал cost_price_old."""
    sql = text("""
        INSERT INTO public.ip_vendor_code
            (vendor_code, "group")
        SELECT
            lower(vc.vendor_code), 'new'
        FROM vendor_code vc
        WHERE vc.vendor_code NOT LIKE '%---%'
        ON CONFLICT (vendor_code) DO NOTHING
        RETURNING vendor_code
    """)

    with engine.begin() as conn:
        logger.info('Вставляю новые артикулы в ip_vendor_code')
        new_codes = [row[0] for row in conn.execute(sql)]

    if new_codes:
        logger.info(f'Добавлено новых артикулов: {len(new_codes)}: {", ".join(new_codes)}')
    else:
        logger.info('Новых артикулов нет')


def cost_price():
    values = get_values()

    logger.info('Подключаюсь к БД')
    engine = create_engine(DB_URL, connect_args=KEEPALIVE_ARGS)

    insert_new_vendor_codes(engine)

    if values:
        sql = """
            INSERT INTO public.cost_price2
                (date, vendor_code, cost)
            VALUES %s
            ON CONFLICT (date, vendor_code) DO UPDATE
            SET cost = EXCLUDED.cost
        """

        rows = [(v['date'], v['vendor_code'], v['cost']) for v in values]

        with engine.begin() as conn:
            logger.info(f'Вставляю {len(rows)} записей в cost_price2')
            execute_values(conn.connection.cursor(), sql, rows, page_size=1000)
    else:
        logger.error('Данные по себестоимости отсутствуют, пишу только REFRESH')

    with engine.begin() as conn:
        logger.info('Обновляю материализованное представление cost_price2_view_mat')
        conn.exec_driver_sql('REFRESH MATERIALIZED VIEW public.cost_price2_view_mat')

    logger.info('Запись успешно завершена')


def write_google_costs(sheet_name: str, query: str, spreadsheet_name: str = COSTS_SPREADSHEET_NAME):
    """Выгружает себесы из БД в лист Google-таблицы: Дата, Артикул, Кост."""
    engine = create_engine(DB_URL, connect_args=KEEPALIVE_ARGS)

    headers = ['Дата', 'Артикул', 'Кост']

    try:
        logger.info(f'Считываю данные с БД для листа {sheet_name}')
        df = pd.read_sql(query, engine)
        df['date'] = pd.to_datetime(df['date']).dt.strftime('%d.%m.%Y')
        data_to_insert = df.values.tolist()

        if not data_to_insert:
            logger.error(f'Нет данных для листа {sheet_name}')
            return

        logger.info(f'Подключаюсь к Google Таблице {spreadsheet_name}')
        creds = ServiceAccountCredentials.from_json_keyfile_name(PATH_JSON, SCOPE)
        client = gspread.authorize(creds)
        spreadsheet = client.open(spreadsheet_name)

        try:
            worksheet = spreadsheet.worksheet(sheet_name)
        except gspread.exceptions.WorksheetNotFound:
            logger.info(f'Создаю лист {sheet_name}')
            worksheet = spreadsheet.add_worksheet(title=sheet_name, rows=100, cols=len(headers) + 1)

        logger.info('Очищаю от старых данных')
        worksheet.clear()
        # сбрасываем заморозку строк: resize не может сделать лист меньше замороженной области
        spreadsheet.batch_update({"requests": [
            {"updateSheetProperties": {"properties": {"sheetId": worksheet.id,
                                                      "gridProperties": {"frozenRowCount": 0}},
                                       "fields": "gridProperties.frozenRowCount"}},
        ]})
        # resize вместо insert_rows: лист всегда ровно по размеру данных и не разрастается
        worksheet.resize(rows=len(data_to_insert) + 1, cols=len(headers))
        logger.info(f'Записываю {len(data_to_insert)} строк в лист {sheet_name}')
        worksheet.update(values=[headers] + data_to_insert, range_name='A1',
                         value_input_option='USER_ENTERED')

        logger.info('Применяю стили')
        # addBanding падает, если полосатая разметка уже есть (clear() её не убирает) — сносим старую
        meta = spreadsheet.fetch_sheet_metadata({'fields': 'sheets(properties.sheetId,bandedRanges.bandedRangeId)'})
        old_bandings = [
            {"deleteBanding": {"bandedRangeId": br['bandedRangeId']}}
            for sheet in meta.get('sheets', [])
            if sheet['properties']['sheetId'] == worksheet.id
            for br in sheet.get('bandedRanges', [])
        ]
        all_requests = old_bandings + [
            {"repeatCell": {"range": {"sheetId": worksheet.id,
                                      "startRowIndex": 0,
                                      "endRowIndex": 1,
                                      "endColumnIndex": len(headers)},
                            "cell": {"userEnteredFormat": {"horizontalAlignment": "CENTER",
                                                           "verticalAlignment": "MIDDLE",
                                                           "wrapStrategy": "WRAP"}},
                            "fields": "userEnteredFormat(horizontalAlignment,verticalAlignment, "
                                      "wrapStrategy)"}},
            {"repeatCell": {"range": {"sheetId": worksheet.id,
                                      "startRowIndex": 1,
                                      "endRowIndex": len(data_to_insert) + 1,
                                      "startColumnIndex": 0,
                                      "endColumnIndex": 1},
                            "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE",
                                                                            "pattern": "dd.mm.yyyy"}}},
                            "fields": "userEnteredFormat.numberFormat"}},
            {"repeatCell": {"range": {"sheetId": worksheet.id,
                                      "startRowIndex": 1,
                                      "endRowIndex": len(data_to_insert) + 1,
                                      "startColumnIndex": 1,
                                      "endColumnIndex": 2},
                            "cell": {"userEnteredFormat": {"numberFormat": {"type": "TEXT",
                                                                            "pattern": "@"}}},
                            "fields": "userEnteredFormat.numberFormat"}},
            {"repeatCell": {"range": {"sheetId": worksheet.id,
                                      "startRowIndex": 1,
                                      "endRowIndex": len(data_to_insert) + 1,
                                      "startColumnIndex": 2,
                                      "endColumnIndex": 3},
                            "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER",
                                                                            "pattern": "#,##0"}}},
                            "fields": "userEnteredFormat.numberFormat"}},
            {"addBanding": {"bandedRange": {"range": {"sheetId": worksheet.id,
                                                      "startRowIndex": 0,
                                                      "endRowIndex": len(data_to_insert) + 1,
                                                      "startColumnIndex": 0,
                                                      "endColumnIndex": len(headers)},
                                            "rowProperties": {"headerColor": HEADER_COLOR,
                                                              "firstBandColor": FIRST_BAND_COLOR,
                                                              "secondBandColor": SECOND_BAND_COLOR}}}},
            {"updateDimensionProperties": {"range": {"sheetId": worksheet.id,
                                                     "dimension": "COLUMNS",
                                                     "startIndex": 1,
                                                     "endIndex": 2},
                                           "properties": {"pixelSize": 300},
                                           "fields": "pixelSize"}},
            {"setBasicFilter": {"filter": {"range": {"sheetId": worksheet.id,
                                                     "startRowIndex": 0,
                                                     "endRowIndex": len(data_to_insert) + 1,
                                                     "startColumnIndex": 0,
                                                     "endColumnIndex": len(headers)}}}},
        ]
        spreadsheet.batch_update({"requests": all_requests})
        logger.info(f'Лист {sheet_name} успешно записан')
    except Exception as e:
        logger.error(f'Ошибка при записи листа {sheet_name}: {e}')
        raise


def write_google_sebes():
    """Выгружает дневные себесы в таблицу 'YandexAdv', лист 'Sebes' (Дата/Артикул/Кост)."""
    write_google_costs(
        sheet_name='Sebes',
        spreadsheet_name='YandexAdv',
        query="SELECT date, vendor_code, cost FROM cost_price2_view_mat "
              "WHERE date >= CURRENT_DATE - INTERVAL '90 days' "
              "ORDER BY date DESC, vendor_code",
    )


def write_google_accounting_cost():
    write_google_costs(
        sheet_name='Косты2',
        query="SELECT date, vendor_code, accounting_cost AS cost FROM cost_price2_view_mat "
              "WHERE date >= CURRENT_DATE - INTERVAL '90 days' "
              "ORDER BY date DESC, vendor_code",
    )


def write_google_real_cost():
    write_google_costs(
        sheet_name='Косты2 Реальные',
        query="SELECT date, vendor_code, cost FROM cost_price2_view_mat "
              "WHERE date >= CURRENT_DATE - INTERVAL '90 days' "
              "ORDER BY date DESC, vendor_code",
    )
    # статичный срез за 30 дней: его тянут IMPORTRANGE из других книг,
    # формульный FILTER в источнике они грузят нестабильно
    write_google_costs(
        sheet_name='Косты2 Реальные 30',
        query="SELECT date, vendor_code, cost FROM cost_price2_view_mat "
              "WHERE date >= CURRENT_DATE - INTERVAL '30 days' AND date < CURRENT_DATE "
              "ORDER BY date DESC, vendor_code",
    )


if __name__ == '__main__':
    failed = False
    for step in (cost_price, write_google_accounting_cost, write_google_real_cost, write_google_sebes):
        try:
            step()
        except Exception as e:
            logger.error(f'{step.__name__}: {e}')
            failed = True
    if failed:
        sys.exit(1)
