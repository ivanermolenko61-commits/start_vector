"""Публикация рассчитанной финансовой модели во внешней Google Таблице."""

import logging
from typing import Any

from gspread.utils import ValueRenderOption, rowcol_to_a1

from src_oop.core.my_gspread import GoogleTabs

logger = logging.getLogger(__name__)

SOURCE_ID = "1Cqr7pb0RKglLgQAc00o8bj5jiL14G1qOD_dSAWrpD2Y"
TARGET_ID = "1ttoeICzU3GTEy8O4bf68iznLnh9CsZ3O9ZZwoNcx-oc"
SHEET_NAMES = ("Фин отчет управл", "Финансовая модель")
# Только эти статьи сохраняют формулы в колонке «по цене продаж» внешнего отчёта.
SALES_FORMULA_ARTICLES = frozenset({
    "Задолженность перед поставщиками за прибывший товар*",
    "Задолженность перед поставщиками за товар в пути*",
    "Таможенные платежи КРЕДО",
    "Международная перевозка",
    "Российская доставка",
    "Брокерское оформление",
    "Брокерское оформление КРЕДО",
    "Страхование груза",
    "Наличная задолженность",
    "Кредит Основной долг",
    "Займ основной долг",
    "Лизинг",
    "Факторинг основной долг",
    "Овердрафт",
})
# Эти статьи фиксируются значениями до столбца «среднемесячное 2026» включительно.
FINANCIAL_VALUE_ARTICLES = frozenset({
    "вб продвижение",
    "вб возмещение расходов поверенного",
    "джем подписка",
    "вб доставка",
    "вб эквайринг",
    "штраф вб",
    "вознаграждение wb",
    "прочие расходы wb",
    "себестоимость консолидации",
    "фот",
    "взносы нс",
    "подбор персонала",
    "аренда офиса и склада",
    "доставка",
    "расходы склад",
    "материалы и утилизация",
    "расходы офис",
    "коммунальнын",
    "услуги связи",
    "расходы на рекламу",
    "перенос карточек вб",
    "сертификация",
    "услуги по импорту",
    "страхование (кроме авто)",
    "аренда серверов",
    "интернет сервисы, по",
    "малоценное оборудование",
    "аренда и обслуживание транспорта",
    "страховка авто",
    "паркинг",
    "прочие затраты",
    "прочие расходы",
    "прочие услуги и сборы",
    "услуги банка",
    "курсовые разницы",
    "отклонения от курса",
    "покупка и продажа валюты",
    "кредиты, %",
})


def _financial_formula_batches(
    formulas: list[list[Any]], values: list[list[Any]]
) -> tuple[list[dict[str, Any]], dict[tuple[int, int], str]]:
    """Фиксирует прошлые периоды выбранных статей и сохраняет формулы прогноза.

    Статья определяется по колонке A без учёта регистра и лишних пробелов.
    Одинаковые названия в разных разделах, например «Прочие расходы»,
    фиксируются значениями в каждом вхождении до заголовка
    «среднемесячное 2026» включительно. У выбранных статей правее этого
    заголовка, как и у всех остальных строк, переносятся исходные формулы.
    Граница ищется по заголовку, чтобы сдвиг столбцов не менял бизнес-правило.
    """
    cutoff_columns = {
        column_index
        for row in values
        for column_index, cell in enumerate(row)
        if isinstance(cell, str)
        and " ".join(cell.split()).casefold() == "среднемесячное 2026"
    }
    if len(cutoff_columns) != 1:
        raise ValueError(
            "В финансовой модели не найден единственный заголовок «среднемесячное 2026»."
        )
    cutoff_column = cutoff_columns.pop()
    batches: list[dict[str, Any]] = []
    expected: dict[tuple[int, int], str] = {}
    found_articles: set[str] = set()
    for row_index, formula_row in enumerate(formulas):
        value_row = values[row_index] if row_index < len(values) else []
        label = value_row[0] if value_row else ""
        normalized_label = " ".join(label.split()).casefold() if isinstance(label, str) else ""
        selected_article = normalized_label in FINANCIAL_VALUE_ARTICLES
        if selected_article:
            found_articles.add(normalized_label)
        column_index = 0
        while column_index < len(formula_row):
            formula = formula_row[column_index]
            if (
                selected_article and column_index <= cutoff_column
            ) or not isinstance(formula, str) or not formula.startswith("="):
                column_index += 1
                continue
            start_column = column_index
            run = []
            while column_index < len(formula_row):
                formula = formula_row[column_index]
                if not isinstance(formula, str) or not formula.startswith("="):
                    break
                run.append(formula)
                expected[(row_index, column_index)] = formula
                column_index += 1
            batches.append({
                "range": (
                    f"{rowcol_to_a1(row_index + 1, start_column + 1)}:"
                    f"{rowcol_to_a1(row_index + 1, column_index)}"
                ),
                "values": [run],
            })
    missing_articles = FINANCIAL_VALUE_ARTICLES - found_articles
    if missing_articles:
        raise ValueError(
            "В финансовой модели не найдены статьи для фиксации значений: "
            + ", ".join(sorted(missing_articles))
        )
    return batches, expected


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
    """Готовит оформленную копию листа с нужным сочетанием значений и формул.

    В управленческом отчёте формулы остаются только у выбранных статей
    колонки «по цене продаж». В финансовой модели перечисленные статьи
    фиксируются значениями до «среднемесячное 2026» включительно;
    правее этой границы и у остальных строк сохраняются формулы.
    При пропаже любой указанной статьи перенос прерывается до подмены листов.
    """
    source_sheet = source.worksheet(name)
    values = source_sheet.get(
        f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
        value_render_option=ValueRenderOption.unformatted,
    )
    if not values or not any(cell != "" for row in values for cell in row):
        raise ValueError(f"Исходный лист «{name}» пуст; перенос прерван.")
    sales_formulas: list[dict[str, Any]] = []
    financial_batches: list[dict[str, Any]] = []
    financial_expected: dict[tuple[int, int], str] = {}
    if name == "Фин отчет управл":
        header_columns = {
            column_index
            for row in values
            for column_index, cell in enumerate(row)
            if isinstance(cell, str) and cell.strip().casefold() == "по цене продаж"
        }
        if len(header_columns) != 1:
            raise ValueError(
                "На листе «Фин отчет управл» не найден единственный заголовок «по цене продаж»."
            )
        sales_column = header_columns.pop()
        formulas = source_sheet.get(
            f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
            value_render_option=ValueRenderOption.formula,
        )
        found_articles: set[str] = set()
        for row_index, row in enumerate(values):
            row_articles = {
                " ".join(cell.split())
                for cell in row
                if isinstance(cell, str)
            } & SALES_FORMULA_ARTICLES
            for article in row_articles:
                if article in found_articles:
                    raise ValueError(f"Статья «{article}» повторяется в управленческом отчёте.")
                found_articles.add(article)
                formula_row = formulas[row_index] if row_index < len(formulas) else []
                formula = (
                    formula_row[sales_column]
                    if len(formula_row) > sales_column else None
                )
                if not isinstance(formula, str) or not formula.startswith("="):
                    raise ValueError(
                        f"У статьи «{article}» нет формулы в колонке «по цене продаж»."
                    )
                sales_formulas.append({
                    "range": rowcol_to_a1(row_index + 1, sales_column + 1),
                    "values": [[formula]],
                })
        missing_articles = SALES_FORMULA_ARTICLES - found_articles
        if missing_articles:
            raise ValueError(
                "В управленческом отчёте не найдены статьи для переноса формул: "
                + ", ".join(sorted(missing_articles))
            )
    elif name == "Финансовая модель":
        formulas = source_sheet.get(
            f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
            value_render_option=ValueRenderOption.formula,
        )
        financial_batches, financial_expected = _financial_formula_batches(
            formulas, values
        )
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
    if sales_formulas:
        sales_letter = rowcol_to_a1(1, sales_column + 1).removesuffix("1")
        expected_formulas = {
            int(cell["range"][len(sales_letter):]): cell["values"][0]
            for cell in sales_formulas
        }
        copied_sheet.batch_update(sales_formulas, raw=False)
        copied_formulas = copied_sheet.get(
            f"{sales_letter}1:{sales_letter}{source_sheet.row_count}",
            value_render_option=ValueRenderOption.formula,
            maintain_size=True,
        )
        for row_number, expected in expected_formulas.items():
            if copied_formulas[row_number - 1][:1] != expected:
                raise ValueError(
                    "Формулы колонки «по цене продаж» не совпали после переноса."
                )
    if financial_batches:
        for batch_start in range(0, len(financial_batches), 100):
            copied_sheet.batch_update(
                financial_batches[batch_start:batch_start + 100], raw=False
            )
        copied_formulas = copied_sheet.get(
            f"A1:{rowcol_to_a1(source_sheet.row_count, source_sheet.col_count)}",
            value_render_option=ValueRenderOption.formula,
        )
        for (row_index, column_index), formula in financial_expected.items():
            actual_row = copied_formulas[row_index] if row_index < len(copied_formulas) else []
            if column_index >= len(actual_row) or actual_row[column_index] != formula:
                raise ValueError(
                    "Формулы листа «Финансовая модель» не совпали после переноса."
                )
    logger.info("Подготовлена внешняя копия листа «%s» | ячеек=%s", name, sum(
        cell != "" for row in values for cell in row
    ))
    return copied_id


def transfer_external_fin_model() -> None:
    """Публикует два листа финансовой модели с их значениями и оформлением.

    Сценарий читает текущие рассчитанные значения «Фин отчет управл» и
    «Финансовая модель», сохраняет формулы выбранных статей в колонке
    «по цене продаж» первого листа и формулы остальных строк второго листа.
    Перечисленные статьи второго листа фиксируются значениями до
    «среднемесячное 2026» включительно. После
    проверки обе копии атомарно заменяют целевые листы.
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
