"""Расчёт витрины стоимости остатков UNIT для финансового анализа."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

import pandas as pd

from src_oop.core.my_gspread import GoogleTabs
from src_oop.jobs.fbs_stocks.config import (
    STOCK_COST_SHEET_TITLE,
    STOCK_COST_SPREADSHEET_ID,
    UNIT_FBO_SPREADSHEET_ID,
)

logger = logging.getLogger(__name__)

# Порядок и подписи повторяют исходную витрину WMS остатки!P2:AE2.
STOCK_COST_COLUMNS = [
    "Товар",
    "Наименование",
    "Закупочная цена",
    "Цена для клиента",
    "Физ Остаток",
    "Свободный остаток",
    "Стоимость остатков без НДС",
    "за ед. без НДС",
    "Стоимость физ остатков ФБС по закупочной стоимости",
    "Стоимость физ остатков ФБС по цене для клиента",
    "Остаток на всех складах ФБО",
    "Стоимость остатков на складах ФБО",
    "В пути к клиенту",
    "Стоимость В пути К клиенту",
    "В пути от клиента",
    "Стоимость В пути ОТ клиента",
]


def _cell(rows: Sequence[Sequence[object]], index: int, column: int = 0) -> object:
    """Возвращает пустое значение для отсутствующей ячейки исходного диапазона.

    Это сохраняет выравнивание строк UNIT при чтении отдельных колонок,
    где Google Sheets может не вернуть хвостовые пустые ячейки.
    """

    if index >= len(rows) or column >= len(rows[index]):
        return ""
    return rows[index][column]


def _number(value: object) -> Decimal:
    """Приводит число из Google Sheets к Decimal для расчёта стоимости.

    Пустые ячейки считаются нулём, как при умножении и SUMIFS в исходных
    формулах. Некорректное непустое число прерывает публикацию витрины,
    чтобы финансовые суммы не были молча занижены.
    """

    if value is None or value == "":
        return Decimal(0)
    normalized = str(value).replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return Decimal(normalized)
    except InvalidOperation as error:
        raise ValueError(f"Некорректное числовое значение в источнике остатков: {value!r}") from error


def build_stock_cost_view(
    main_ranges: Sequence[Sequence[Sequence[object]]],
    price_rows: Sequence[Sequence[object]],
    sopost_rows: Sequence[Sequence[object]],
    fbo_rows: Sequence[Sequence[object]],
) -> pd.DataFrame:
    """Воспроизводит расчёт WMS остатки!P:AE без формул Google Sheets.

    Порядок товаров и первое совпадение по основным полям берутся из
    `MAIN (tested)`; клиентская цена усредняется по всем строкам товара.
    Цена без НДС ищется сначала по последнему совпадению в `Лист111` E:F,
    затем G:H, затем по первому совпадению в `Сопост` E:F. Остатки ФБО и
    количества в пути берутся из первого совпадения листа «Остатки ФБО».
    """

    if len(main_ranges) != 5:
        raise ValueError("Для расчёта стоимости остатков нужны пять диапазонов MAIN.")
    articles, names_and_prices, customer_prices, fbs_stocks = (
        main_ranges[0], main_ranges[1], main_ranges[2], main_ranges[3]
    )
    free_stocks = main_ranges[4]

    no_vat_primary: dict[str, Decimal] = {}
    no_vat_receipts: dict[str, Decimal] = {}
    for row in price_rows:
        primary_code = str(_cell([row], 0, 0)).strip()
        receipts_code = str(_cell([row], 0, 2)).strip()
        if primary_code:
            no_vat_primary[primary_code] = _number(_cell([row], 0, 1))
        if receipts_code:
            no_vat_receipts[receipts_code] = _number(_cell([row], 0, 3))

    no_vat_sopost: dict[str, Decimal] = {}
    for row in sopost_rows:
        code = str(_cell([row], 0)).strip()
        if code and code not in no_vat_sopost:
            no_vat_sopost[code] = _number(_cell([row], 0, 1))

    fbo_by_article: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    for row in fbo_rows:
        code = str(_cell([row], 0)).strip()
        if code and code not in fbo_by_article:
            fbo_by_article[code] = (
                _number(_cell([row], 0, 2)),
                _number(_cell([row], 0, 3)),
                _number(_cell([row], 0, 4)),
            )

    customer_totals: dict[str, Decimal] = {}
    customer_counts: dict[str, int] = {}
    for index, article_row in enumerate(articles):
        code = str(_cell([article_row], 0)).strip()
        raw_price = _cell(customer_prices, index)
        if code and raw_price not in ("", None):
            customer_totals[code] = customer_totals.get(code, Decimal(0)) + _number(raw_price)
            customer_counts[code] = customer_counts.get(code, 0) + 1

    output: list[list[object]] = []
    seen: set[str] = set()
    for index, article_row in enumerate(articles):
        code = str(_cell([article_row], 0)).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        purchase_price = _number(_cell(names_and_prices, index, 1))
        customer_price = customer_totals.get(code, Decimal(0)) / customer_counts.get(code, 1)
        physical = _number(_cell(fbs_stocks, index))
        free = _number(_cell(free_stocks, index))
        no_vat_price = no_vat_primary.get(code, Decimal(0))
        if not no_vat_price:
            no_vat_price = no_vat_receipts.get(code, Decimal(0))
        if not no_vat_price:
            no_vat_price = no_vat_sopost.get(code, Decimal(0))
        fbo, to_client, from_client = fbo_by_article.get(
            code, (Decimal(0), Decimal(0), Decimal(0))
        )
        output.append([
            code,
            _cell(names_and_prices, index),
            float(purchase_price),
            float(customer_price),
            float(physical),
            float(free),
            float(no_vat_price * physical),
            float(no_vat_price),
            float(purchase_price * physical),
            float(customer_price * physical),
            float(fbo),
            float(fbo * purchase_price),
            float(to_client),
            float(to_client * purchase_price),
            float(from_client),
            float(from_client * purchase_price),
        ])
    return pd.DataFrame(output, columns=STOCK_COST_COLUMNS)


def update_stock_cost_view() -> None:
    """Публикует рассчитанную на бэке витрину в «Стоимость остатков» с A1.

    Читает только нужные диапазоны четырёх листов UNIT, а не готовые
    формулы `WMS остатки`. После расчёта заменяет целевой лист целиком,
    убирая устаревшие строки. Пустой результат не перезаписывает лист.
    """

    source = GoogleTabs(
        table_title="UNIT 2.0 (tested)",
        sheet_title="MAIN (tested)",
        spreadsheet_id=UNIT_FBO_SPREADSHEET_ID,
    )
    main_ranges = source.sheet_title.batch_get(
        ["C2:C", "G2:H", "M2:M", "AX2:AX", "AY2:AY"],
        value_render_option="UNFORMATTED_VALUE",
    )
    price_rows = source.table.worksheet("Лист111").get(
        "E2:H", value_render_option="UNFORMATTED_VALUE"
    )
    sopost_rows = source.table.worksheet("Сопост").get(
        "E2:F", value_render_option="UNFORMATTED_VALUE"
    )
    fbo_rows = source.table.worksheet("Остатки ФБО").get(
        "A2:E", value_render_option="UNFORMATTED_VALUE"
    )
    dataframe = build_stock_cost_view(main_ranges, price_rows, sopost_rows, fbo_rows)
    if dataframe.empty:
        logger.warning("Витрина стоимости остатков пуста: целевой лист не изменён.")
        return

    target = GoogleTabs(
        table_title="Анализ_фин_отчетов_Вектор",
        sheet_title=STOCK_COST_SHEET_TITLE,
        spreadsheet_id=STOCK_COST_SPREADSHEET_ID,
    )
    headers = target.sheet_title.row_values(1)
    if headers and headers not in (STOCK_COST_COLUMNS, STOCK_COST_COLUMNS + ["updated_at"]):
        raise ValueError("Лист 'Стоимость остатков' не обновлён: заголовки не совпадают с витриной.")
    target.set_df_to_google(dataframe)
    logger.info("Витрина стоимости остатков обновлена: товаров=%s.", len(dataframe.index))
