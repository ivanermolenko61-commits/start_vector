"""Расчёт витрины стоимости остатков для управленческой финмодели."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import text

from src_oop.core.database import Database
from src_oop.core.my_gspread import GoogleTabs
from src_oop.jobs.fbs_stocks.config import UNIT_FBO_SPREADSHEET_ID
from src_oop.jobs.fin_reports_analyze.queries import query_card_client_prices

logger = logging.getLogger(__name__)
STOCK_COST_SPREADSHEET_ID = "1Cqr7pb0RKglLgQAc00o8bj5jiL14G1qOD_dSAWrpD2Y"
STOCK_COST_SHEET_TITLE = "Стоимость остатков"

# Эти названия задают порядок выходных колонок и проверку шапки финмодели.
STOCK_COST_BASE_COLUMNS = [
    "Товар",
    "Наименование",
    "Закупочная цена",
    "Цена для клиента",
    "Остатки на складе ВВТ Вектор",
    "Свободный остаток",
    "Стоимость остатков без НДС",
    "за ед. без НДС",
    "Стоимость физ остатков ФБС по закупочной стоимости",
    "Стоимость физ остатков ФБС по цене для клиента",
    "Остатки на ВБ (все склады)",
    "Стоимость остатков на складах ФБО",
    "Остатки на ВБ (в пути до клиента)",
    "Стоимость В пути К клиенту",
    "Остатки на ВБ (в пути от клиента)",
    "Стоимость В пути ОТ клиента",
]
STOCK_COST_COLUMNS = STOCK_COST_BASE_COLUMNS + [
    "Стоимость свободного остатка по цене для клиента",
    "Стоимость остатков ФБО по цене для клиента",
    "Стоимость в пути к клиенту по цене для клиента",
    "Стоимость в пути от клиента по цене для клиента",
]
IN_TRANSIT_COLUMNS = [
    "Товар в пути до склада ВВТ, кол-во",
    "Товар в пути до склада ВВТ Вектор по цене поставщика",
    "Товар в пути до склада ВВТ Вектор по себестоимости",
    "Товар в пути до склада ВВТ Вектор по цене для клиента",
]
PUBLISHED_STOCK_COST_COLUMNS = STOCK_COST_COLUMNS + IN_TRANSIT_COLUMNS


@dataclass(slots=True)
class InTransitCosts:
    """Хранит количество и три стоимости товара в пути до ВВТ по одному wild."""

    quantity: float = 0.0
    supplier_price: float = 0.0
    purchase_cost: float = 0.0
    client_price: float = 0.0


def _cell(rows: Sequence[Sequence[object]], index: int, column: int = 0) -> object:
    """Возвращает пустое значение для отсутствующей ячейки исходного диапазона.

    Это сохраняет выравнивание строк UNIT при чтении отдельных колонок,
    где Google Sheets может не вернуть хвостовые пустые ячейки.
    """

    if index >= len(rows) or column >= len(rows[index]):
        return ""
    return rows[index][column]


def _number(value: object, *, sheet: str, cell: str, article: str = "") -> Decimal:
    """Приводит число из Google Sheets к Decimal для расчёта стоимости.

    Пустые ячейки считаются нулём, как при умножении и SUMIFS в исходных
    формулах. Некорректное непустое число прерывает публикацию витрины,
    чтобы финансовые суммы не были молча занижены. В ошибке указываются лист,
    ячейка и артикул, но не содержимое ячейки: оно может быть чувствительным.
    """

    if value is None or value == "":
        return Decimal(0)
    normalized = str(value).replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return Decimal(normalized)
    except InvalidOperation as error:
        article_context = f", артикул={article!r}" if article else ""
        raise ValueError(
            "Некорректное числовое значение в источнике остатков: "
            f"лист={sheet!r}, ячейка={cell!r}{article_context}, "
            f"тип={type(value).__name__}."
        ) from error


def fetch_card_client_prices(wilds: set[str]) -> dict[str, float]:
    """Возвращает среднюю цену клиента из карточек WB для каждого wild.

    Бизнес-правило: скидка `card_data.discount` задана в процентах, поэтому
    цена карточки равна `price × (1 − discount / 100)`. В среднее включаются
    только положительные цены с процентом скидки от 0 до 99. Несколько
    `nm_id` одного wild усредняются после скидки; отсутствие подходящих
    карточек оставляет wild без цены для резервного расчёта товара в пути.
    Запрос ограничен переданными wild и не читает лишние карточки.
    """

    if not wilds:
        return {}
    prices = Database.read_sql_to_dataframe(
        text(query_card_client_prices),
        params={"wilds": sorted(wilds)},
    )
    result = {
        str(row.local_vendor_code).strip(): float(row.client_price)
        for row in prices.itertuples(index=False)
    }
    logger.info(
        "Получены цены клиента из card_data для витрины остатков | "
        "requested_wilds=%s | priced_wilds=%s",
        len(wilds),
        len(result),
    )
    return result


def build_stock_cost_view(
    main_ranges: Sequence[Sequence[Sequence[object]]],
    price_rows: Sequence[Sequence[object]],
    sopost_rows: Sequence[Sequence[object]],
    fbo_rows: Sequence[Sequence[object]],
    client_price_by_wild: dict[str, float],
) -> pd.DataFrame:
    """Воспроизводит расчёт WMS остатки!P:AE и дополняет стоимостью по цене клиента.

    Порядок товаров и первое совпадение по основным полям берутся из
    `MAIN (tested)`; клиентская цена берётся из уже усреднённых цен `card_data`
    после процентной скидки. Если цена БД отсутствует или не положительна,
    берётся средняя числовая цена по этому wild из колонки M `MAIN (tested)`.
    Нечисловые ячейки M пропускаются, а при отсутствии обеих цен берётся ноль.
    Нечисловая закупочная цена в H первой строки товара также заменяется на
    ноль без подстановки цены из дубля; количество и другие поля сохраняются.
    Цена без НДС ищется сначала по последнему совпадению в `Лист111` E5:F,
    затем G:H, затем по первому совпадению в `Сопост` E:F. Значение цены
    разбирается только после совпадения артикула, как в XLOOKUP: текстовые
    поля других строк не являются ошибкой. Остатки ФБО и количества в пути
    берутся из первого совпадения листа «Остатки ФБО».
    Новые стоимости свободного остатка, ФБО и товара в пути считаются как
    соответствующее количество, умноженное на среднюю цену для клиента.
    """

    if len(main_ranges) != 5:
        raise ValueError("Для расчёта стоимости остатков нужны пять диапазонов MAIN.")
    articles, names_and_prices, customer_prices, fbs_stocks, free_stocks = main_ranges

    no_vat_primary: dict[str, tuple[object, int]] = {}
    no_vat_receipts: dict[str, tuple[object, int]] = {}
    for index, row in enumerate(price_rows, start=5):
        primary_code = str(_cell([row], 0, 0)).strip()
        receipts_code = str(_cell([row], 0, 2)).strip()
        if primary_code:
            no_vat_primary[primary_code] = (_cell([row], 0, 1), index)
        if receipts_code:
            no_vat_receipts[receipts_code] = (_cell([row], 0, 3), index)

    no_vat_sopost: dict[str, tuple[object, int]] = {}
    for index, row in enumerate(sopost_rows, start=2):
        code = str(_cell([row], 0)).strip()
        if code and code not in no_vat_sopost:
            no_vat_sopost[code] = (_cell([row], 0, 1), index)

    fbo_by_article: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    for index, row in enumerate(fbo_rows, start=2):
        code = str(_cell([row], 0)).strip()
        if code and code not in fbo_by_article:
            fbo_by_article[code] = (
                _number(_cell([row], 0, 2), sheet="Остатки ФБО", cell=f"C{index}", article=code),
                _number(_cell([row], 0, 3), sheet="Остатки ФБО", cell=f"D{index}", article=code),
                _number(_cell([row], 0, 4), sheet="Остатки ФБО", cell=f"E{index}", article=code),
            )

    customer_totals: dict[str, Decimal] = {}
    customer_counts: dict[str, int] = {}
    invalid_customer_price_count = 0
    invalid_customer_price_cells: list[str] = []
    for index, article_row in enumerate(articles):
        code = str(_cell([article_row], 0)).strip()
        raw_price = _cell(customer_prices, index)
        if not code or raw_price in ("", None):
            continue
        cell = f"M{index + 2}"
        try:
            price = _number(raw_price, sheet="MAIN (tested)", cell=cell, article=code)
        except ValueError:
            invalid_customer_price_count += 1
            if len(invalid_customer_price_cells) < 10:
                invalid_customer_price_cells.append(cell)
            continue
        customer_totals[code] = customer_totals.get(code, Decimal(0)) + price
        customer_counts[code] = customer_counts.get(code, 0) + 1
    if invalid_customer_price_count:
        logger.warning(
            "При резервном расчёте цены клиента пропущены нечисловые ячейки "
            "MAIN (tested), колонка M; расчёт продолжается | count=%s | cells=%s",
            invalid_customer_price_count,
            ", ".join(invalid_customer_price_cells),
        )

    output: list[list[object]] = []
    seen: set[str] = set()
    main_price_fallback_wilds: set[str] = set()
    invalid_purchase_price_count = 0
    invalid_purchase_price_cells: list[str] = []
    for index, article_row in enumerate(articles):
        code = str(_cell([article_row], 0)).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        purchase_cell = f"H{index + 2}"
        try:
            purchase_price = _number(
                _cell(names_and_prices, index, 1),
                sheet="MAIN (tested)", cell=purchase_cell, article=code,
            )
        except ValueError:
            purchase_price = Decimal(0)
            invalid_purchase_price_count += 1
            if len(invalid_purchase_price_cells) < 10:
                invalid_purchase_price_cells.append(purchase_cell)
        database_price = Decimal(str(client_price_by_wild.get(code, 0)))
        customer_price = (
            database_price
            if database_price > 0
            else customer_totals.get(code, Decimal(0))
            / customer_counts.get(code, 1)
        )
        if database_price <= 0 and customer_price > 0:
            main_price_fallback_wilds.add(code)
        physical = _number(
            _cell(fbs_stocks, index),
            sheet="MAIN (tested)", cell=f"AX{index + 2}", article=code,
        )
        free = _number(
            _cell(free_stocks, index),
            sheet="MAIN (tested)", cell=f"AY{index + 2}", article=code,
        )
        no_vat_price = Decimal(0)
        for price_map, sheet, column in (
            (no_vat_primary, "Лист111", "F"),
            (no_vat_receipts, "Лист111", "H"),
            (no_vat_sopost, "Сопост", "F"),
        ):
            match = price_map.get(code)
            if match is None:
                continue
            raw_price, source_row = match
            no_vat_price = _number(
                raw_price, sheet=sheet, cell=f"{column}{source_row}", article=code
            )
            if no_vat_price:
                break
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
            float(free * customer_price),
            float(fbo * customer_price),
            float(to_client * customer_price),
            float(from_client * customer_price),
        ])
    if invalid_purchase_price_count:
        logger.warning(
            "При расчёте закупочной цены пропущены нечисловые ячейки "
            "MAIN (tested), колонка H: всего=%s, первые_ячейки=%s. "
            "Для этих товаров цена и зависящие от неё стоимости равны нулю; "
            "расчёт витрины продолжается.",
            invalid_purchase_price_count,
            ", ".join(invalid_purchase_price_cells),
        )
    if main_price_fallback_wilds:
        logger.info(
            "Для товаров без положительной цены в card_data применена цена "
            "из MAIN (tested), колонка M | wild_count=%s",
            len(main_price_fallback_wilds),
        )
    return pd.DataFrame(output, columns=STOCK_COST_COLUMNS)


def _read_source_range(
    source: GoogleTabs,
    sheet_title: str,
    range_name: str,
) -> list[list[object]]:
    """Читает диапазон UNIT с повторами временных ошибок Google Sheets.

    Для расчёта стоимости остатков каждый справочник нужен целиком; при
    кратковременном обрыве связи повторяется только чтение одного диапазона,
    а не уже выполненные чтения и не запись итоговой витрины.
    """

    worksheet = source.execute_with_retry(
        f"открытие листа {sheet_title} для стоимости остатков",
        source.table.worksheet,
        sheet_title,
    )
    return source.execute_with_retry(
        f"чтение {sheet_title}!{range_name} для стоимости остатков",
        worksheet.get,
        range_name,
        value_render_option="UNFORMATTED_VALUE",
        pad_values=True,
    )


def calculate_stock_cost_view() -> pd.DataFrame | None:
    """Рассчитывает стоимость остатков UNIT без записи в финансовую таблицу.

    Читает исходные диапазоны `MAIN (tested)`, `Лист111`, `Сопост` и
    «Остатки ФБО» с retry. Цену клиента по wild берёт из `card_data`, а при
    нулевой или отсутствующей цене БД — из колонки M `MAIN (tested)`.
    Снимок ФБО должен быть обновлён сегодня по времени
    Москвы, иначе финансовая задача пропускает публикацию до следующего
    запуска, не смешивая свежие FBS со старыми ФБО. Возвращает данные для
    объединения с товаром в пути до ВВТ или None при устаревшем снимке.
    """

    source = GoogleTabs(
        table_title="UNIT 2.0 (tested)",
        sheet_title="MAIN (tested)",
        spreadsheet_id=UNIT_FBO_SPREADSHEET_ID,
    )
    fbo_worksheet = source.execute_with_retry(
        "открытие листа Остатки ФБО для проверки даты снимка",
        source.table.worksheet,
        "Остатки ФБО",
    )
    fbo_update_rows = source.execute_with_retry(
        "чтение времени снимка Остатки ФБО для финмодели",
        fbo_worksheet.get,
        "F1:F2",
        value_render_option="FORMATTED_VALUE",
    )
    if (
        not fbo_update_rows
        or not fbo_update_rows[0]
        or fbo_update_rows[0][0] != "updated_at"
    ):
        raise ValueError("На листе «Остатки ФБО» нет времени обновления в F1.")
    updated_at = _cell(fbo_update_rows, 1)
    try:
        snapshot_day = date.fromisoformat(str(updated_at).strip().split()[0])
    except ValueError as error:
        raise ValueError(
            "На листе «Остатки ФБО» некорректное время обновления в F2."
        ) from error
    if snapshot_day != datetime.now(ZoneInfo("Europe/Moscow")).date():
        logger.warning(
            "Снимок «Остатки ФБО» ещё не обновлён сегодня: расчёт стоимости "
            "пропущен, лист «Стоимость остатков» не изменён."
        )
        return None
    main_ranges = source.execute_with_retry(
        "чтение колонок MAIN для стоимости остатков",
        source.sheet_title.batch_get,
        ["C2:C", "G2:H", "M2:M", "AX2:AX", "AY2:AY"],
        value_render_option="UNFORMATTED_VALUE",
    )
    wilds = {
        str(_cell([row], 0)).strip()
        for row in main_ranges[0]
        if str(_cell([row], 0)).strip()
    }
    client_price_by_wild = fetch_card_client_prices(wilds)
    price_rows = _read_source_range(source, "Лист111", "E5:H")
    sopost_rows = _read_source_range(source, "Сопост", "E2:F")
    fbo_rows = _read_source_range(source, "Остатки ФБО", "A2:E")
    dataframe = build_stock_cost_view(
        main_ranges,
        price_rows,
        sopost_rows,
        fbo_rows,
        client_price_by_wild,
    )
    if dataframe.empty:
        raise ValueError("Витрина стоимости остатков пуста: целевой лист не изменён.")
    return dataframe


def add_in_transit_costs(
    dataframe: pd.DataFrame,
    costs_by_wild: dict[str, InTransitCosts],
) -> pd.DataFrame:
    """Добавляет к витрине поартикульную стоимость товара в пути до ВВТ.

    Суммы по цене поставщика, себестоимости и цене клиента сохраняются для
    каждого wild отдельно, чтобы «Фин отчет управл» мог суммировать нужные
    колонки формулами. Товары из заказов, отсутствующие в UNIT, добавляются
    отдельными строками с нулевыми остальными остатками: их стоимость не
    должна теряться в итогах.
    """

    existing_wilds = set(dataframe["Товар"].astype(str))
    missing_wilds = sorted(set(costs_by_wild) - existing_wilds)
    if missing_wilds:
        missing_rows = pd.DataFrame(
            0.0,
            index=range(len(missing_wilds)),
            columns=STOCK_COST_COLUMNS,
        )
        missing_rows["Товар"] = missing_wilds
        missing_rows["Наименование"] = ""
        dataframe = pd.concat([dataframe, missing_rows], ignore_index=True)
    for column in IN_TRANSIT_COLUMNS:
        dataframe[column] = 0.0
    for index, wild in enumerate(dataframe["Товар"]):
        costs = costs_by_wild.get(str(wild))
        if costs is None:
            continue
        dataframe.loc[index, IN_TRANSIT_COLUMNS] = [
            costs.quantity,
            costs.supplier_price,
            costs.purchase_cost,
            costs.client_price,
        ]
    return dataframe[PUBLISHED_STOCK_COST_COLUMNS]


def publish_stock_cost_view(dataframe: pd.DataFrame) -> None:
    """Полностью обновляет лист «Стоимость остатков» в управленческой финмодели.

    При переходе допускает прежние 16 и 20 бизнес-колонок, новые показатели
    товара в пути записывает правее остальных и перед служебным `updated_at`.
    Четыре количественных поля используют названия статей финмодели.
    Если расчёт не получился, пустой лист не публикуется. Разрешена только
    точная известная шапка, чтобы не стереть чужие данные или формулы.
    """

    if dataframe.empty:
        raise ValueError("Витрина стоимости остатков пуста: целевой лист не изменён.")
    if dataframe.columns.tolist() != PUBLISHED_STOCK_COST_COLUMNS:
        raise ValueError("Витрина стоимости остатков имеет неожиданный набор полей.")

    target = GoogleTabs(
        table_title="Модель фин отчетов",
        sheet_title=STOCK_COST_SHEET_TITLE,
        spreadsheet_id=STOCK_COST_SPREADSHEET_ID,
    )
    headers = target.execute_with_retry(
        "чтение заголовков листа Стоимость остатков",
        target.sheet_title.row_values,
        1,
    )
    allowed_headers = (
        STOCK_COST_BASE_COLUMNS,
        STOCK_COST_BASE_COLUMNS + ["updated_at"],
        STOCK_COST_COLUMNS,
        STOCK_COST_COLUMNS + ["updated_at"],
        PUBLISHED_STOCK_COST_COLUMNS,
        PUBLISHED_STOCK_COST_COLUMNS + ["updated_at"],
    )
    if headers and headers not in allowed_headers:
        raise ValueError("Лист 'Стоимость остатков' не обновлён: заголовки не совпадают с витриной.")
    required_rows = len(dataframe.index) + 1
    if target.sheet_title.row_count < required_rows:
        target.execute_with_retry(
            "расширение листа Стоимость остатков для полной витрины",
            target.sheet_title.resize,
            rows=required_rows,
        )
    target.set_df_to_google(dataframe)
    logger.info("Витрина стоимости остатков обновлена: товаров=%s.", len(dataframe.index))
