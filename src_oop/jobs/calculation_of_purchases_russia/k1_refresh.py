"""Принимает защищённый запрос K1 и обновляет только виртуальные остатки."""

import logging
import os
import time
from datetime import datetime, timedelta, timezone

import gspread
import pandas as pd
from google.auth.exceptions import TransportError
from gspread.exceptions import APIError
from requests.exceptions import ConnectionError, Timeout

from src_oop.core.google_sheets_credentials import DEFAULT_GOOGLE_SHEETS_CREDENTIALS

LOG = logging.getLogger(__name__)
DEST_TAB = "Расчет закупки"
UNIT_TAB = "MAIN (tested)"
STOCK_HEADER = "Кол-во товара по виртуальным остаткам"
PENALTY_HEADER = "Штраф (по основанию брак, невыполненный заказ и подмена)"
PROTECTION = "Локальное обновление K"
SUCCESS_NOTE_PREFIX = "Последний успешный запуск: "
K1 = {
    "sheetId": 0,
    "startRowIndex": 0,
    "endRowIndex": 1,
    "startColumnIndex": 10,
    "endColumnIndex": 11,
}


def enabled():
    """Разрешает серверному обработчику принимать ручные запросы K1."""
    return os.environ.get("START_VECTOR_K1_ENABLED") == "1"


def check_destination(sheet):
    """Не допускает запись по одному только названию в копию закупочной таблицы."""
    dest = os.environ.get("START_VECTOR_K1_DEST_ID")
    if not dest or sheet.spreadsheet.id != dest or sheet.id != 0 or sheet.title != DEST_TAB:
        raise ValueError("Не подтверждена оригинальная вкладка расчёта закупки")


def cell_request(first, cells, field):
    """Ограничивает каждую запись выбранными строками столбца K и одним полем."""
    return {
        "updateCells": {
            "range": {**K1, "startRowIndex": first, "endRowIndex": first + len(cells)},
            "rows": [{"values": [cell]} for cell in cells],
            "fields": field,
        }
    }


def grid(sheet, start, end, *, protection=False):
    """Читает только K и проверяет фактические границы ответа Sheets."""
    fields = "data(startRow,startColumn,rowData(values(userEnteredValue,dataValidation,note)) )"
    fields = fields.replace(" ", "")
    if protection:
        fields += ",protectedRanges(range,description,warningOnly,requestingUserCanEdit,editors)"
    data = sheet.spreadsheet.fetch_sheet_metadata(
        params={
            "ranges": f"'{DEST_TAB}'!K{start}:K{end}",
            "fields": f"sheets(properties(sheetId,title),{fields})",
        }
    )
    tabs = data["sheets"]
    if len(tabs) != 1 or tabs[0]["properties"] != {"sheetId": 0, "title": DEST_TAB}:
        raise ValueError("API вернул не ту вкладку")
    tab = tabs[0]
    (block,) = tab["data"]
    if block.get("startColumn") != 10 or block.get("startRow", 0) != start - 1:
        raise ValueError("API вернул не тот диапазон K")
    rows = block.get("rowData", [])
    cells = [
        ((rows[i].get("values") or [{}])[0] if i < len(rows) else {})
        for i in range(end - start + 1)
    ]
    return tab, cells


def button_state(sheet):
    """Принимает только буквальное значение защищённой галочки, не формулу."""
    check_destination(sheet)
    tab, (cell,) = grid(sheet, 1, 1, protection=True)
    rule = cell.get("dataValidation", {})
    cond = rule.get("condition", {})
    value = cell.get("userEnteredValue", {})
    expected = {
        x.strip().lower()
        for x in os.environ.get("START_VECTOR_K1_EDITORS", "").split(",")
        if x.strip()
    }
    protected = any(
        {"sheetId": 0, **p.get("range", {})} == K1
        and p.get("description") == PROTECTION
        and p.get("requestingUserCanEdit") is True
        and not p.get("warningOnly")
        and bool(expected)
        and {x.lower() for x in p.get("editors", {}).get("users", [])} == expected
        and not p.get("editors", {}).get("groups")
        and not p.get("editors", {}).get("domainUsersCanEdit")
        for p in tab.get("protectedRanges", [])
    )
    if (
        not protected
        or rule.get("strict") is not True
        or cond.get("type") != "BOOLEAN"
        or cond.get("values")
        or set(value) != {"boolValue"}
        or type(value["boolValue"]) is not bool
    ):
        raise ValueError("Запуск остановлен: защита или тип галочки K1 не подтверждены")
    return value["boolValue"], cell.get("note", "")


def _write_success_note(sheet, now, note):
    """Записывает примечание в защищённую K1 и подтверждает его, сохраняя более новую отметку."""
    _, current = button_state(sheet)
    if current == note:
        return
    if current.startswith(SUCCESS_NOTE_PREFIX):
        try:
            old = datetime.strptime(
                current[len(SUCCESS_NOTE_PREFIX) :].split(" МСК")[0], "%d.%m.%Y %H:%M:%S"
            )
        except ValueError:
            old = None
        if old is not None and old > now.replace(tzinfo=None):
            return
    sheet.spreadsheet.batch_update({"requests": [cell_request(0, [{"note": note}], "note")]})
    if button_state(sheet)[1] != note:
        raise ValueError("Отметка успеха K1 не подтвердилась при чтении")


def record_success(sheet, kind):
    """Ставит время подтверждённой выгрузки и повторяет только примечание при временной ошибке API.

    При повторе остаётся исходное время запуска и заново проверяется защита K1.
    """
    now = datetime.now(timezone(timedelta(hours=3))).replace(microsecond=0)
    note = f"{SUCCESS_NOTE_PREFIX}{now:%d.%m.%Y %H:%M:%S} МСК ({kind})"
    for attempt in range(1, 4):
        try:
            _write_success_note(sheet, now, note)
            return
        except (APIError, ConnectionError, Timeout, TransportError) as exc:
            # Квотные и серверные сбои временные. Ошибки доступа не повторяем.
            if attempt == 3 or (
                isinstance(exc, APIError)
                and exc.response.status_code not in (429, 500, 502, 503, 504)
            ):
                raise
            time.sleep(attempt)


def record_hourly_success(sheet):
    """Отмечает успешную часовую запись в настроенной K1 независимо от ручного обработчика."""
    if not os.environ.get("START_VECTOR_K1_DEST_ID"):
        return
    try:
        record_success(sheet, "почасовой")
    except Exception as exc:
        LOG.warning("Остатки выгружены, отметка K1 не подтверждена: %s", type(exc).__name__)


def column(headers, label):
    """Требует единственный заголовок, чтобы не смешать соседние показатели."""
    positions = [i + 1 for i, value in enumerate(headers) if value == label]
    if len(positions) != 1:
        raise ValueError("Нужный заголовок отсутствует или продублирован")
    return positions[0]


def col_name(i):
    """Переводит номер найденной колонки в координату Google Sheets."""
    from gspread.utils import rowcol_to_a1

    return rowcol_to_a1(1, i)[:-1]


def vector(sheet, name, first, last):
    """Читает колонку без сдвига строк на внутренних пропусках."""
    values = sheet.get(f"{name}{first}:{name}{last}", value_render_option="FORMATTED_VALUE")
    return [values[i][0] if i < len(values) and values[i] else "" for i in range(last - first + 1)]


def unit_stock(unit):
    """Повторяет штатное правило UNIT: ФБС суммируется по точному wild, пустое равно 0."""
    (headers,) = unit.get("1:1", value_render_option="FORMATTED_VALUE")
    w, q = (col_name(column(headers, name)) for name in ("wild", "ФБС"))
    df = pd.DataFrame(
        {
            "wild": vector(unit, w, 2, unit.row_count),
            "ФБС": vector(unit, q, 2, unit.row_count),
        }
    )
    df["ФБС"] = pd.to_numeric(df["ФБС"].replace("", 0), errors="coerce").fillna(0).astype(int)
    return {wild: int(qty) for wild, qty in df.groupby("wild")["ФБС"].sum().items() if wild != ""}


def plan(sheet, unit):
    """Готовит запись только изменённых K3+, не удаляя данные без соответствия в UNIT."""
    check_destination(sheet)
    (headers,) = sheet.get("A2:K2", value_render_option="FORMATTED_VALUE")
    if column(headers, STOCK_HEADER) != 11 or column(headers, PENALTY_HEADER) != 10:
        raise ValueError("Столбцы расчёта закупки сместились")
    last = sheet.row_count
    articles = vector(sheet, col_name(column(headers[:10], "wild")), 3, last)
    stock = unit_stock(unit)
    if not any(stock.values()) or not any(a in stock for a in articles):
        raise ValueError("UNIT пуст или не совпадает с артикулами закупки")
    _, cells = grid(sheet, 3, last)
    before = [c.get("userEnteredValue", {}) for c in cells]
    expected = before.copy()
    changes = []
    for i, wild in enumerate(articles):
        if not wild:
            continue
        if wild not in stock:
            if before[i]:
                raise ValueError("В UNIT не найден артикул с заполненным остатком")
            continue
        value = {"numberValue": stock[wild]}
        if before[i] == value:
            continue
        if "formulaValue" in before[i] or cells[i].get("dataValidation"):
            raise ValueError("В изменяемом остатке обнаружена формула или проверка данных")
        expected[i] = value
        changes.append(cell_request(i + 2, [{"userEnteredValue": value}], "userEnteredValue"))
    return articles, before, expected, changes


def refresh(sheet, unit):
    """Сверяет два снимка перед записью и весь целевой диапазон после неё."""
    articles, before, expected, changes = plan(sheet, unit)
    again = plan(sheet, unit)
    if (articles, before, expected) != again[:3]:
        raise ValueError("Исходные данные изменились во время сверки")
    if changes:
        sheet.spreadsheet.batch_update({"requests": changes})
    if plan(sheet, unit)[:2] != (articles, expected):
        raise ValueError("Результат записи остатков не подтвердился")
    return len(changes)


def poll(sheet, load_unit):
    """Забирает одну галочку, делает одну сверку остатков и отмечает даже ноль изменений."""
    checked, _ = button_state(sheet)
    if not checked:
        return None
    sheet.spreadsheet.batch_update(
        {
            "requests": [
                cell_request(0, [{"userEnteredValue": {"boolValue": False}}], "userEnteredValue"),
            ]
        }
    )
    changed = refresh(sheet, load_unit())
    record_success(sheet, "вручную")
    return changed


def main():
    """Снимает защищённый запрос K1, сверяет UNIT и отмечает успех штатным аккаунтом выгрузки."""
    if not enabled():
        return 0

    try:
        dest, src = (os.environ[f"START_VECTOR_K1_{key}_ID"] for key in ("DEST", "UNIT"))
        if not dest or not src or dest == src:
            raise ValueError("Настройте разные идентификаторы источника и назначения")
        gc = gspread.service_account(
            filename=DEFAULT_GOOGLE_SHEETS_CREDENTIALS,
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )
        expected_account = os.environ.get("START_VECTOR_K1_ACCOUNT")
        if not expected_account or gc.http_client.auth.service_account_email != expected_account:
            raise ValueError("Не подтверждён сервисный аккаунт")
        gc.set_timeout(45)
        count = poll(
            gc.open_by_key(dest).get_worksheet_by_id(0),
            lambda: gc.open_by_key(src).worksheet(UNIT_TAB),
        )
        if count is not None:
            LOG.info("Остатки K проверены, обновлено ячеек: %s", count)
        return 0
    except Exception as exc:
        LOG.error("Серверный запуск K1 не подтверждён: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
