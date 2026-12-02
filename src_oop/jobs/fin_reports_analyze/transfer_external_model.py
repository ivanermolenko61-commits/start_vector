"""Публикация рассчитанной финансовой модели во внешней Google Таблице."""

import logging
from typing import Any

from gspread.utils import ValueRenderOption, rowcol_to_a1

from src_oop.core.my_gspread import GoogleTabs

logger = logging.getLogger(__name__)

SOURCE_ID = "1Cqr7pb0RKglLgQAc00o8bj5jiL14G1qOD_dSAWrpD2Y"
TARGET_ID = "1ttoeICzU3GTEy8O4bf68iznLnh9CsZ3O9ZZwoNcx-oc"
SHEET_NAMES = ("Фин отчет управл", "Финансовая модель")


def _copy_effective_formats(
    source: Any, target: Any, source_sheet: Any, copied_sheet_id: int
) -> None:
    """Сохраняет вид исходного отчёта, включая форматы из настроек документа.

    При копировании листа в другой документ Google может заменить форматы,
    унаследованные от документа: даты тогда показываются числами. Явно
    закрепляем эффективные форматы исходных ячеек на новой вкладке.
    """
    rows = source_sheet.row_count
    columns = source_sheet.col_count
    metadata = source.fetch_sheet_metadata(
        params={
            "ranges": [f"'{source_sheet.title}'!A1:{rowcol_to_a1(rows, columns)}"],
            "includeGridData": True,
            "fields": "sheets(data(rowData(values(effectiveFormat))))",
        }
    )
    row_data = metadata["sheets"][0].get("data", [{}])[0].get("rowData", [])
    for batch_start in range(0, len(row_data), 15):
        requests: list[dict[str, Any]] = []
        for row_index in range(batch_start, min(batch_start + 15, len(row_data))):
            cells = row_data[row_index].get("values", [])
            column_index = 0
            while column_index < len(cells):
                while column_index < len(cells) and not cells[column_index].get(
                    "effectiveFormat"
                ):
                    column_index += 1
                start_column = column_index
                formats = []
                while column_index < len(cells) and cells[column_index].get(
                    "effectiveFormat"
                ):
                    formats.append(
                        {"userEnteredFormat": cells[column_index]["effectiveFormat"]}
                    )
                    column_index += 1
                if formats:
                    requests.append(
                        {
                            "updateCells": {
                                "range": {
                                    "sheetId": copied_sheet_id,
                                    "startRowIndex": row_index,
                                    "endRowIndex": row_index + 1,
                                    "startColumnIndex": start_column,
                                    "endColumnIndex": column_index,
                                },
                                "rows": [{"values": formats}],
                                "fields": "userEnteredFormat",
                            }
                        }
                    )
        if requests:
            target.batch_update({"requests": requests})


def _prepare_sheet(source: Any, target: Any, name: str) -> int:
    """Создаёт оформленную копию листа с зафиксированными значениями.

    Финансовые формулы ссылаются на вкладки, которых нет во внешней модели.
    Поэтому в копию записываются вычисленные значения исходного листа без
    повторного расчёта формул в целевом документе.
    """
    source_sheet = source.worksheet(name)
    values = source_sheet.get(
        f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
        value_render_option=ValueRenderOption.unformatted,
    )
    if not values or not any(cell != "" for row in values for cell in row):
        raise ValueError(f"Исходный лист «{name}» пуст; перенос прерван.")
    copied_id = source_sheet.copy_to(target.id)["sheetId"]
    copied_sheet = target.get_worksheet_by_id(copied_id)
    copied_sheet.clear()
    copied_sheet.update(range_name="A1", values=values, raw=True)
    _copy_effective_formats(source, target, source_sheet, copied_id)
    actual = copied_sheet.get(
        f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
        value_render_option=ValueRenderOption.unformatted,
    )
    if actual != values:
        raise ValueError(f"Значения листа «{name}» не совпали после переноса.")
    logger.info("Подготовлена внешняя копия листа «%s» | ячеек=%s", name, sum(
        cell != "" for row in values for cell in row
    ))
    return copied_id


def transfer_external_fin_model() -> None:
    """Публикует два листа финансовой модели с их значениями и оформлением.

    Сценарий читает текущие рассчитанные значения «Фин отчет управл» и
    «Финансовая модель», создаёт оформленные копии во внешней таблице,
    проверяет значения и лишь затем атомарно заменяет целевые листы.
    Исходные листы не изменяются; при ошибке подготовки старые целевые
    листы остаются доступны. Для доступа нужен сервисный аккаунт проекта.
    """
    source = GoogleTabs(
        table_title="Модель фин отчетов",
        sheet_title=SHEET_NAMES[0],
        spreadsheet_id=SOURCE_ID,
    ).table
    target = GoogleTabs(
        table_title="Внешняя модель фин отчетов",
        sheet_title=SHEET_NAMES[0],
        spreadsheet_id=TARGET_ID,
    ).table
    previous = {name: target.worksheet(name).id for name in SHEET_NAMES}
    copies = {name: _prepare_sheet(source, target, name) for name in SHEET_NAMES}
    requests = [{"deleteSheet": {"sheetId": previous[name]}} for name in SHEET_NAMES]
    requests.extend(
        {
            "updateSheetProperties": {
                "properties": {"sheetId": copies[name], "title": name},
                "fields": "title",
            }
        }
        for name in SHEET_NAMES
    )
    target.batch_update({"requests": requests})
    logger.info("Во внешней финансовой модели обновлены листы: %s", ", ".join(SHEET_NAMES))
