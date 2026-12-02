import json
import logging
import math
from datetime import date
from itertools import zip_longest
from pathlib import Path

import gspread
from gspread_dataframe import set_with_dataframe
from gspread.utils import rowcol_to_a1
from sqlalchemy import text

from src_oop.core.database import Database
from src_oop.core.my_gspread import GoogleTabs
from src_oop.jobs.fin_reports_analyze.repository import FinReportsAnalyze
from src_oop.jobs.fin_reports_analyze.stock_cost_view import (
    InTransitCosts,
    add_in_transit_costs,
    calculate_stock_cost_view,
    fetch_card_client_prices,
    publish_stock_cost_view,
)
from src_oop.jobs.fin_reports_analyze.transfer_external_model import (
    transfer_external_fin_model,
)
from src_oop.storage.google_sheets.google_sheets import fin_rep_analyze

from src_oop.jobs.fin_reports_analyze.queries import (
    query_cash_flow_writeoffs,
    query_deductions_by_month,
    query_in_transit_purchase_prices,
    query_latest_wb_stock_snapshot_date,
    query_monthly_report,
    query_stock_analyze,
)

logger = logging.getLogger(__name__)
def _get_google_service_account_email() -> str:
    """Возвращает адрес сервисного аккаунта для инструкции по доступу к отчёту.

    Бизнес-сценарий: если Google Sheets запрещает открыть финансовую витрину,
    оператору нужно добавить именно аккаунт из локальных учётных данных job.
    Читается и возвращается только безопасное поле `client_email`; приватный
    ключ и другие чувствительные данные не выводятся.
    """
    credentials_path = Path(__file__).resolve().parents[3] / "creds" / "creds.json"
    try:
        with credentials_path.open(encoding="utf-8") as credentials_file:
            credentials = json.load(credentials_file)
    except (OSError, json.JSONDecodeError):
        logger.warning(
            "Не удалось определить сервисный аккаунт из creds/creds.json; "
            "проверьте локальные учётные данные Google Sheets."
        )
        return "из файла creds/creds.json"

    if not isinstance(credentials, dict):
        return "из файла creds/creds.json"
    return credentials.get("client_email") or "из файла creds/creds.json"


def _open_financial_report_sheet(
    table_title: str,
    sheet_title: str,
    spreadsheet_id: str,
    required_access: str,
) -> GoogleTabs:
    """Открывает лист отчёта и объясняет, как исправить отказ Google 403.

    Бизнес-сценарий: финансовая выгрузка читает остатки из UNIT и записывает
    суммы в финмодель. При отсутствии доступа оператору нужны документ,
    сервисный аккаунт и требуемая роль, чтобы исправить доступ без поиска
    причины в traceback.
    """
    try:
        return GoogleTabs(
            table_title=table_title,
            sheet_title=sheet_title,
            spreadsheet_id=spreadsheet_id,
        )
    except PermissionError as error:
        google_error = error.__cause__
        response = getattr(google_error, "response", None)
        if getattr(response, "status_code", None) != 403:
            raise

        spreadsheet_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
        access_message = (
            f"Нет доступа к Google Таблице «{table_title}», лист «{sheet_title}». "
            f"Добавьте сервисный аккаунт {_get_google_service_account_email()} "
            f"в таблицу {spreadsheet_url} с правами {required_access}."
        )
        logger.error(access_message)
        raise PermissionError(access_message) from None


def _read_table_rows_by_headers(
    worksheet: gspread.Worksheet,
    required_headers: tuple[str, ...],
) -> list[dict[str, object]]:
    """Читает столбцы таблицы по заголовкам без жёсткой привязки к колонкам.

    Бизнес-сценарий: листы поставок и справочники могут менять расположение
    полей и число строк. Заголовки берутся из последней закреплённой строки,
    а на листах без закрепления — из первой строки. Данные читаются только
    по нужным столбцам до текущей границы листа.
    """
    header_row = worksheet.frozen_row_count or 1

    header_values = worksheet.row_values(header_row)
    header_columns = {
        str(value).strip(): column_number
        for column_number, value in enumerate(header_values, start=1)
        if str(value).strip() in required_headers
    }
    missing_headers = set(required_headers) - header_columns.keys()
    if missing_headers:
        raise ValueError(
            f"На листе «{worksheet.title}» не найдены обязательные поля: "
            f"{', '.join(sorted(missing_headers))}."
        )

    first_data_row = header_row + 1
    if first_data_row > worksheet.row_count:
        return []

    ranges = [
        f"{rowcol_to_a1(first_data_row, header_columns[header])}:"
        f"{rowcol_to_a1(worksheet.row_count, header_columns[header])}"
        for header in required_headers
    ]
    column_data = worksheet.batch_get(
        ranges,
        value_render_option="UNFORMATTED_VALUE",
    )
    columns = [
        [row[0] if row else None for row in values]
        for values in column_data
    ]
    return [
        dict(zip(required_headers, row, strict=False))
        for row in zip_longest(*columns, fillvalue=None)
    ]


def _parse_finite_number(value: object) -> float | None:
    """Преобразует значение источника в число для финансового расчёта.

    Бизнес-правило: пустые, ошибочные и бесконечные значения цены считаются
    отсутствующими, чтобы такие товары можно было исключить из обеих сумм.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        parsed_value = float(value)
    except (TypeError, ValueError):
        return None
    return parsed_value if math.isfinite(parsed_value) else None


def _get_wms_stock_totals(
    worksheet: gspread.Worksheet,
) -> tuple[float, float, float]:
    """Читает количество и две стоимости остатков склада ВВТ из WMS.

    Бизнес-правило: на листе «WMS остатки» физические остатки и их стоимости
    определяются по заголовкам, а значения берутся из строки SUBTOTAL над ними.
    Все три итога учитывают одинаковый фильтр листа; фиксированные адреса
    колонок и длина списка товаров не используются. Пустой или некорректный итог прерывает
    обновление финансовой витрины.
    """
    header_row = worksheet.frozen_row_count
    if header_row < 2:
        raise ValueError(
            "На листе «WMS остатки» не удалось определить заголовки "
            "и предшествующую им строку итогов."
        )
    required_headers = (
        "Физ Остаток",
        "Стоимость физ остатков ФБС по закупочной стоимости",
        "Стоимость физ остатков ФБС по цене для клиента",
    )
    header_values = worksheet.row_values(header_row)
    header_columns = {
        str(value).strip(): column_number
        for column_number, value in enumerate(header_values, start=1)
        if str(value).strip() in required_headers
    }
    missing_headers = set(required_headers) - header_columns.keys()
    if missing_headers:
        raise ValueError(
            "На листе «WMS остатки» не найдены поля: "
            f"{', '.join(sorted(missing_headers))}."
        )
    total_cells = [
        rowcol_to_a1(header_row - 1, header_columns[header])
        for header in required_headers
    ]
    raw_totals = worksheet.batch_get(
        total_cells,
        value_render_option="UNFORMATTED_VALUE",
    )
    totals: list[float] = []
    for header, values in zip(required_headers, raw_totals, strict=True):
        value = values[0][0] if values and values[0] else None
        total = _parse_finite_number(value)
        if total is None:
            raise ValueError(
                f"На листе «WMS остатки» нет числового итога для «{header}»."
            )
        totals.append(total)
    logger.info(
        "Получены количество и стоимости остатков ВВТ из WMS | cells=%s",
        ",".join(total_cells),
    )
    return totals[0], totals[1], totals[2]


def _get_wms_client_prices_by_wild(
    worksheet: gspread.Worksheet,
    required_wilds: set[str],
) -> dict[str, float | None]:
    """Сопоставляет wild из остатков WB с клиентской ценой за единицу в WMS.

    Бизнес-сценарий: когда в ценовом снимке WB нет положительной цены,
    финансовый отчёт берёт цену за штуку из поля «Цена для клиента» листа
    «WMS остатки». Сопоставление выполняется по коду товара `wild`, а не по
    общей стоимости запасов ВВТ.
    """
    rows = _read_table_rows_by_headers(
        worksheet,
        ("Товар", "Цена для клиента"),
    )
    price_by_wild: dict[str, float | None] = {}
    for row in rows:
        wild = str(row.get("Товар") or "").strip()
        if not wild or wild not in required_wilds:
            continue

        price = _parse_finite_number(row.get("Цена для клиента"))
        if wild in price_by_wild and price_by_wild[wild] != price:
            raise ValueError(
                f"На листе «WMS остатки» найдено несколько разных "
                f"клиентских цен для {wild}."
            )
        price_by_wild[wild] = price
    return price_by_wild


def _get_order_goods_totals(
    unit_spreadsheet: gspread.Spreadsheet,
    statuses: set[str],
    scenario_name: str,
    snapshot_date: date,
    main_client_price_by_wild: dict[str, float] | None = None,
) -> dict[str, InTransitCosts]:
    """Считает по каждому wild количество и три стоимости товара в пути.

    Бизнес-правила: включаются только строки листа заказов с указанными
    статусами. Цена поставщика считается по «Сумма заказа, RMB»,
    умноженной на «Курс юаня», кроме ZILOL FAYZ INVEST, где сумма уже указана
    в рублях. Себестоимость равна количеству по `wild`, умноженному на среднюю
    `purchase_price` из PostgreSQL `cost_price` на дату снимка WB. Если цена
    отсутствует или не положительна, берётся «Стоимость в закупке (руб.)»
    из «Сопост»; без обеих цен вклад равен нулю с предупреждением.
    Для резервной оценки цены клиента берётся закупочная цена из «Сопост»;
    если её нет, используется построчная плановая цена, чтобы сохранить
    разные цены одного `wild`. Цена клиента берётся из `card_data` как
    средняя по карточкам одного wild после процентной скидки. Если она
    отсутствует или не положительна, берётся цена из MAIN (tested),
    переданная из расчёта остатков. При отсутствии обеих цен применяется
    закупочная цена × 2. Строки без цены для такой оценки
    исключаются только из суммы по цене клиента.
    """
    order_spreadsheet_id = "1fXiijP8vMYv8vEFN1BnnTcqioCT_P2t1tgogi_ATh_8"
    order_worksheet = _open_financial_report_sheet(
        table_title="Расчет поставки Китай_по обороту",
        sheet_title="Заказы белые ТЕСТ",
        spreadsheet_id=order_spreadsheet_id,
        required_access="читателя",
    ).sheet_title
    order_rows = _read_table_rows_by_headers(
        order_worksheet,
        (
            "wild",
            "Статус",
            "Кол-во к заказу",
            "Себестоимость 1 шт. в руб ПЛАН",
            "Поставщик",
            "Сумма заказа, RMB",
            "Курс юаня",
        ),
    )
    first_data_row = order_worksheet.frozen_row_count + 1
    order_lines_by_wild: dict[str, list[tuple[float, float | None, int]]] = {}
    costs_by_wild: dict[str, InTransitCosts] = {}
    matching_order_row_count = 0
    supplier_price_total = 0.0
    normalized_statuses = {status.strip().casefold() for status in statuses}
    for row_offset, row in enumerate(order_rows):
        status = str(row.get("Статус") or "").strip().casefold()
        if status not in normalized_statuses:
            continue

        matching_order_row_count += 1
        wild = str(row.get("wild") or "").strip()
        quantity = _parse_finite_number(row.get("Кол-во к заказу"))
        source_row = first_data_row + row_offset
        if not wild:
            raise ValueError(
                f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                f"для сценария «{scenario_name}» указан статус без wild."
            )
        if quantity is None or quantity < 0:
            raise ValueError(
                f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                f"для {wild} указано некорректное количество к заказу "
                f"в сценарии «{scenario_name}»."
            )
        planned_purchase_cost = _parse_finite_number(
            row.get("Себестоимость 1 шт. в руб ПЛАН")
        )
        supplier = str(row.get("Поставщик") or "").strip().casefold()
        order_amount = _parse_finite_number(row.get("Сумма заказа, RMB"))
        if order_amount is None:
            raise ValueError(
                f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                f"для {wild} не указана «Сумма заказа, RMB» "
                f"в сценарии «{scenario_name}»."
            )
        costs = costs_by_wild.setdefault(wild, InTransitCosts())
        costs.quantity += quantity
        if supplier.startswith("zilol"):
            # Для ZILOL сумма заказа уже указана в рублях.
            supplier_price = order_amount
        else:
            currency_rate = _parse_finite_number(row.get("Курс юаня"))
            if currency_rate is None or currency_rate <= 0:
                raise ValueError(
                    f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                    f"для {wild} не указан положительный курс юаня "
                    f"в сценарии «{scenario_name}»."
                )
            supplier_price = order_amount * currency_rate
        costs.supplier_price += supplier_price
        supplier_price_total += supplier_price
        order_lines_by_wild.setdefault(wild, []).append(
            (quantity, planned_purchase_cost, source_row)
        )

    if not matching_order_row_count:
        raise ValueError(
            f"На листе «Заказы белые ТЕСТ» не найдено строк для сценария "
            f"«{scenario_name}» со статусами: {', '.join(sorted(statuses))}."
        )

    client_price_by_wild = fetch_card_client_prices(set(order_lines_by_wild))
    main_price_fallback_wilds: set[str] = set()
    if main_client_price_by_wild:
        for wild in order_lines_by_wild:
            if client_price_by_wild.get(wild, 0) <= 0:
                fallback_price = main_client_price_by_wild.get(wild, 0)
                if fallback_price > 0:
                    client_price_by_wild[wild] = fallback_price
                    main_price_fallback_wilds.add(wild)
    if main_price_fallback_wilds:
        logger.info(
            "Для товара в пути без положительной цены в card_data применена "
            "цена из MAIN (tested), колонка M | wild_count=%s",
            len(main_price_fallback_wilds),
        )

    purchase_prices = Database.read_sql_to_dataframe(
        text(query_in_transit_purchase_prices),
        params={
            "snapshot_date": snapshot_date,
            "wilds": list(order_lines_by_wild),
        },
    )
    purchase_price_by_wild = {
        str(row.local_vendor_code).strip(): _parse_finite_number(
            row.average_purchase_price
        )
        for row in purchase_prices.itertuples(index=False)
    }
    match_rows = _read_table_rows_by_headers(
        unit_spreadsheet.worksheet("Сопост"),
        ("wild", "Стоимость в закупке (руб.)"),
    )

    def build_price_map(
        rows: list[dict[str, object]],
        wild_header: str,
        price_header: str,
        source_name: str,
        required_wilds: set[str],
    ) -> dict[str, float | None]:
        """Строит однозначное сопоставление артикула и цены из справочника.

        В сценарии поставок помощник защищает финансовую сумму от случайного
        выбора одной из противоречащих друг другу строк с одинаковым wild.
        """
        price_by_wild: dict[str, float | None] = {}
        for source_row in rows:
            wild = str(source_row.get(wild_header) or "").strip()
            if not wild or wild not in required_wilds:
                continue
            price = _parse_finite_number(source_row.get(price_header))
            if wild in price_by_wild and price_by_wild[wild] != price:
                raise ValueError(
                    f"В источнике «{source_name}» найдено несколько разных "
                    f"значений цены для {wild}."
                )
            price_by_wild[wild] = price
        return price_by_wild

    purchase_cost_by_wild = build_price_map(
        match_rows,
        wild_header="wild",
        price_header="Стоимость в закупке (руб.)",
        source_name="Сопост",
        required_wilds=set(order_lines_by_wild),
    )
    purchase_cost_total = 0.0
    sopost_fallback_wilds: set[str] = set()
    missing_purchase_price_wilds: set[str] = set()
    for wild, order_lines in order_lines_by_wild.items():
        purchase_price = purchase_price_by_wild.get(wild)
        if purchase_price is None or purchase_price <= 0:
            purchase_price = purchase_cost_by_wild.get(wild)
            if purchase_price is not None and purchase_price > 0:
                sopost_fallback_wilds.add(wild)
        if purchase_price is None or purchase_price <= 0:
            purchase_price = 0.0
            if any(quantity for quantity, _, _ in order_lines):
                missing_purchase_price_wilds.add(wild)
        wild_purchase_cost = sum(
            quantity * purchase_price for quantity, _, _ in order_lines
        )
        costs_by_wild[wild].purchase_cost += wild_purchase_cost
        purchase_cost_total += wild_purchase_cost
    if sopost_fallback_wilds:
        logger.info(
            "Для товара в пути без положительной цены в cost_price "
            "использована закупочная стоимость из «Сопост»; расчёт "
            "продолжается | wild_count=%s | wild=%s",
            len(sopost_fallback_wilds),
            ", ".join(sorted(sopost_fallback_wilds)),
        )
    if missing_purchase_price_wilds:
        logger.warning(
            "Для части товара в пути нет положительной себестоимости ни в "
            "cost_price, ни в «Сопост»; эти wild учтены с нулевой "
            "себестоимостью, расчёт продолжается | wild_count=%s | wild=%s",
            len(missing_purchase_price_wilds),
            ", ".join(sorted(missing_purchase_price_wilds)),
        )
    client_price_total = 0.0
    excluded_wilds: list[str] = []
    excluded_order_lines: list[str] = []
    fallback_purchase_cost_wilds: list[str] = []
    estimated_client_price_wilds: list[str] = []
    included_wild_count = 0
    for wild, order_lines in order_lines_by_wild.items():
        purchase_cost = purchase_cost_by_wild.get(wild)
        client_price = client_price_by_wild.get(wild)

        if purchase_cost is not None and purchase_cost > 0:
            priced_order_lines = [
                (quantity, purchase_cost, source_row)
                for quantity, _, source_row in order_lines
            ]
            used_plan_cost = False
        else:
            used_plan_cost = True
            priced_order_lines = []
            for quantity, planned_cost, source_row in order_lines:
                if planned_cost is None or planned_cost <= 0:
                    excluded_order_lines.append(f"{wild} (строка {source_row})")
                    continue
                priced_order_lines.append((quantity, planned_cost, source_row))

        if not priced_order_lines:
            excluded_wilds.append(wild)
            continue
        if used_plan_cost:
            fallback_purchase_cost_wilds.append(wild)

        included_wild_count += 1
        for quantity, line_purchase_cost, _ in priced_order_lines:
            if client_price is None or client_price <= 0:
                line_client_price = line_purchase_cost * 2
                estimated_client_price_wilds.append(wild)
            else:
                line_client_price = client_price
            line_client_total = quantity * line_client_price
            costs_by_wild[wild].client_price += line_client_total
            client_price_total += line_client_total

    if not included_wild_count:
        raise ValueError(
            f"Не удалось рассчитать цену клиента для сценария «{scenario_name}»: "
            "нет положительной цены в card_data, MAIN (tested) и закупочной "
            "цены в «Сопост» "
            "или плане; публикация стоимости остатков прервана."
        )
    if excluded_wilds:
        logger.warning(
            "Товары сценария «%s» без закупочной стоимости в «Сопост» и "
            "плановых заказах исключены из суммы по цене клиента; суммы заказа "
            "по цене поставщика учтены, расчёт продолжается | "
            "wild_count=%s | wild=%s",
            scenario_name,
            len(excluded_wilds),
            ", ".join(sorted(excluded_wilds)),
        )
    if excluded_order_lines:
        logger.warning(
            "Строки сценария «%s» без закупочной стоимости в «Сопост» и "
            "плановых заказах исключены из суммы по цене клиента; суммы заказа "
            "по цене поставщика учтены, расчёт продолжается | "
            "line_count=%s | wild_rows=%s",
            scenario_name,
            len(excluded_order_lines),
            ", ".join(sorted(excluded_order_lines)),
        )
    if fallback_purchase_cost_wilds:
        logger.info(
            "Для оценки цены клиента в сценарии «%s» использована плановая "
            "закупочная стоимость из строк без цены в «Сопост» | "
            "wild_count=%s | wild=%s",
            scenario_name,
            len(fallback_purchase_cost_wilds),
            ", ".join(sorted(fallback_purchase_cost_wilds)),
        )
    if estimated_client_price_wilds:
        estimated_client_price_wilds = sorted(set(estimated_client_price_wilds))
        logger.warning(
            "Для товаров сценария «%s» без положительной цены клиента применена "
            "цена по правилу закупочная стоимость × 2; расчёт продолжается | "
            "wild_count=%s | wild=%s",
            scenario_name,
            len(estimated_client_price_wilds),
            ", ".join(sorted(estimated_client_price_wilds)),
        )

    logger.info(
        "Рассчитана стоимость %s | order_rows=%s | client_priced_wilds=%s | "
        "supplier_price=%.2f | purchase_cost=%.2f | client_price=%.2f",
        scenario_name,
        matching_order_row_count,
        included_wild_count,
        supplier_price_total,
        purchase_cost_total,
        client_price_total,
    )
    return costs_by_wild


def _get_supplier_debt_by_order_status(order_status: str) -> float:
    """Считает неоплаченную задолженность за товар по статусу заказа.

    Бизнес-правило: по заказам с заданным статусом суммируются только те части
    аванса, баланса 1 и баланса 2, статус оплаты которых не равен «оплачено».
    Сумма в RMB умножается на «Курс юаня», кроме поставщика ZILOL FAYZ INVEST,
    для которого исходная сумма переносится без валютного пересчёта.
    """
    order_spreadsheet_id = "1fXiijP8vMYv8vEFN1BnnTcqioCT_P2t1tgogi_ATh_8"
    worksheet = _open_financial_report_sheet(
        table_title="Расчет поставки Китай_по обороту",
        sheet_title="Заказы белые ТЕСТ",
        spreadsheet_id=order_spreadsheet_id,
        required_access="читателя",
    ).sheet_title
    payment_fields = (
        ("Оплата аванса", "Сумма аванса, RMB 🤖"),
        ("Оплата Баланса1", "Сумма баланса, RMB 🤖"),
        ("Оплата баланса", "Сумма баланса, RMB 2 🤖"),
    )
    required_headers = (
        "Статус",
        "Поставщик",
        "Курс юаня",
        *(header for pair in payment_fields for header in pair),
    )
    rows = _read_table_rows_by_headers(worksheet, required_headers)
    first_data_row = worksheet.frozen_row_count + 1
    matching_order_rows = 0
    unpaid_components = 0
    zilol_rows = 0
    converted_rows = 0
    debt_total = 0.0
    normalized_order_status = order_status.strip().casefold()

    for row_offset, row in enumerate(rows):
        if str(row.get("Статус") or "").strip().casefold() != normalized_order_status:
            continue

        matching_order_rows += 1
        unpaid_amount = 0.0
        for payment_status_header, amount_header in payment_fields:
            payment_status = str(row.get(payment_status_header) or "").strip().casefold()
            if payment_status == "оплачено":
                continue

            amount = _parse_finite_number(row.get(amount_header))
            if amount is None:
                source_row = first_data_row + row_offset
                raise ValueError(
                    f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                    f"со статусом «{order_status}» "
                    f"не указана сумма для неоплаченного поля «{amount_header}»."
                )
            unpaid_amount += amount
            unpaid_components += 1

        if unpaid_amount == 0:
            continue

        supplier = str(row.get("Поставщик") or "").strip().casefold()
        if supplier.startswith("zilol"):
            # Для ZILOL исходная сумма уже учитывается без пересчёта по курсу юаня.
            debt_total += unpaid_amount
            zilol_rows += 1
            continue

        currency_rate = _parse_finite_number(row.get("Курс юаня"))
        if currency_rate is None or currency_rate <= 0:
            source_row = first_data_row + row_offset
            raise ValueError(
                f"В строке {source_row} листа «Заказы белые ТЕСТ» "
                f"со статусом «{order_status}» "
                "не указан положительный курс юаня для неоплаченной задолженности."
            )
        debt_total += unpaid_amount * currency_rate
        converted_rows += 1

    logger.info(
        "Рассчитана задолженность за товар по статусу «%s» | order_rows=%s | "
        "unpaid_components=%s | zilol_rows_without_conversion=%s | "
        "converted_rows=%s",
        order_status,
        matching_order_rows,
        unpaid_components,
        zilol_rows,
        converted_rows,
    )
    return debt_total


def _get_payment_stage_totals(required_stages: set[str]) -> dict[str, float]:
    """Суммирует неоплаченные суммы по нужным этапам платёжного календаря.

    Бизнес-правило: для каждой статьи управленческого отчёта берутся строки
    листа «Аналитика_платежей» с точным названием этапа и суммируется поле
    «Не_оплачено» без повторного пересчёта заказов. Заголовки этого листа
    находятся в первой строке. Временные ошибки чтения Google Sheets
    повторяются; пустая или некорректная сумма нужного этапа прерывает расчёт.
    """
    payment_calendar_spreadsheet_id = "1lL9LSIBE5IxXIrx-R5aBu-DUib6wHuK2TU9fUpS9xOs"
    connection = _open_financial_report_sheet(
        table_title="Платежный календарь",
        sheet_title="Аналитика_платежей",
        spreadsheet_id=payment_calendar_spreadsheet_id,
        required_access="читателя",
    )
    worksheet = connection.sheet_title
    rows = connection.execute_with_retry(
        "чтение неоплаченных этапов платёжного календаря",
        _read_table_rows_by_headers,
        worksheet,
        ("Этап платежа", "Не_оплачено"),
    )
    stage_totals = {stage: 0.0 for stage in required_stages}
    stage_counts = {stage: 0 for stage in required_stages}

    for row_offset, row in enumerate(rows):
        stage = str(row.get("Этап платежа") or "").strip()
        if stage not in required_stages:
            continue

        unpaid_amount = _parse_finite_number(row.get("Не_оплачено"))
        if unpaid_amount is None:
            source_row = (worksheet.frozen_row_count or 1) + 1 + row_offset
            raise ValueError(
                f"В строке {source_row} листа «Аналитика_платежей» "
                f"для этапа «{stage}» не указана сумма поля «Не_оплачено»."
            )
        stage_totals[stage] += unpaid_amount
        stage_counts[stage] += 1

    missing_stages = required_stages - {
        stage for stage, count in stage_counts.items() if count
    }
    if missing_stages:
        raise ValueError(
            "На листе «Аналитика_платежей» не найдены этапы платежа: "
            f"{', '.join(sorted(missing_stages))}."
        )
    logger.info(
        "Рассчитаны неоплаченные суммы по этапам платёжного календаря | "
        "stage_count=%s | source_rows=%s",
        len(stage_totals),
        sum(stage_counts.values()),
    )
    return stage_totals


def update_weekly_profit_report():
    """Функция для вставки в таблицу Анализ_фин_отчетов_Вектор данных о еженедельных удержаниях"""
    # Создаем движок для подключения к БД
    engine = Database.get_engine()
    # Получаем датафрейм из БД
    df = FinReportsAnalyze(engine).get_weekly_profit_report()
    # Определяем таблицу и лист для вставки данных
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("weekly_rep")
    # Создаем соединение с гугл-таблицей
    google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
    # Вставляем данные в гугл-таблицу
    google_connect.set_df_to_google(df)
    print("Данные вставлены в гугл таблицу")

def update_outcomes_detalize(table_name: str = "Анализ_фин_отчетов_Вектор", sheet_name: str = "отчет_по_неделям"):
    """Функция для вставки в таблицу Анализ_фин_отчетов_Вектор данных о еженедельных удержаниях"""
    # Создаем движок для подключения к БД
    engine = Database.get_engine()
    # Получаем датафрейм из БД
    df = FinReportsAnalyze(engine).get_outcomes_detalize()
    
    # Определяем таблицу и лист для вставки данных
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("outcomes_detalize")

    try:
        # Создаем соединение с гугл-таблицей
        google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
        # Вставляем данные в гугл-таблицу
        google_connect.set_df_to_google(df)
        print("Данные вставлены в гугл таблицу")
    except gspread.exceptions.SpreadsheetNotFound:
        print(f"Не найдена таблица {table_name}")
    except gspread.exceptions.WorksheetNotFound as e:
        print(f"Не найден лист {sheet_name} в таблице {table_name}")
    except StopIteration:
        print(f"Не найден лист {sheet_name} в таблице {table_name}")
    except RuntimeError as e:
        print(f"Ошибка подключения: {e}") 

def update_fin_deductions_mv(table_name: str = "Анализ_фин_отчетов_Вектор", sheet_name: str = "отчет_по_неделям"):
    """Функция для вставки в таблицу Анализ_фин_отчетов_Вектор данных о еженедельных удержаниях"""
    # Создаем движок для подключения к БД
    engine = Database.get_engine()
    # Получаем датафрейм из БД
    df = FinReportsAnalyze(engine).get_fin_deductions_mv()

    
    # Определяем таблицу и лист для вставки данных
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("deducations_detalize")

    try:
        # Создаем соединение с гугл-таблицей
        google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
        # Вставляем данные в гугл-таблицу
        google_connect.set_df_to_google(df)
        print("Данные вставлены в гугл таблицу")
    except gspread.exceptions.SpreadsheetNotFound:
        print(f"Не найдена таблица {table_name}")
    except gspread.exceptions.WorksheetNotFound as e:
        print(f"Не найден лист {sheet_name} в таблице {table_name}")
    except StopIteration:
        print(f"Не найден лист {sheet_name} в таблице {table_name}")
    except RuntimeError as e:
        print(f"Ошибка подключения: {e}") 


def update_daily_fin_reports_deductions_agg() -> None:
    """Выгружает помесячную детализацию удержаний WB в управленческий финансовый отчёт.

    Job получает агрегированные удержания по их группе и месяцу из PostgreSQL,
    заменяет отсутствующие значения нулями и полностью обновляет предназначенный
    для этой детализации лист Google Sheets. Нули сохраняют корректность итогов
    и сводных формул в отчёте при неполных данных источника.
    """
    fin_rep = FinReportsAnalyze()
    dataframe = fin_rep.get_daily_fin_reports_deductions_agg().fillna(0)
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("export_daily_fin_reports_deductions_agg")

    logger.info(
        "Начата выгрузка помесячной детализации удержаний в Google Sheets | rows=%s",
        len(dataframe.index),
    )
    google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
    google_connect.set_df_to_google(dataframe)
    logger.info("Выгрузка помесячной детализации удержаний в Google Sheets завершена")


def update_deductions_by_month():
    """ Обновление данных о ежемесячных удержаниях в таблице Анализ_фин_отчетов_Вектор, лист отчет_по_месяцам"""
    analyze = FinReportsAnalyze()
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("deductions_by_month")
    analyze.set_processed_df_to_google(query_deductions_by_month, table_name=table_name, sheet_name=sheet_name)

def update_cash_flow_writeoffs():
    """ Выгрузка детализированных данных по затратам из 1С Анализ_фин_отчетов_Вектор, лист расходы_по_банку"""
    fin_rep = FinReportsAnalyze()
    df = fin_rep.get_update_cash_flow_writeoffs()
    table_name = fin_rep_analyze.get("title")
    sheet_name: str = fin_rep_analyze.get("query_cash_flow_writeoffs")
    # Создаем соединение с гугл-таблицей
    google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
    # Вставляем данные в гугл-таблицу
    google_connect.set_df_to_google(df)

def update_monthly_report():
    fin_rep = FinReportsAnalyze()
    df = fin_rep.get_monthly_profit_report()
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("monthly_rep")
    # Создаем соединение с гугл-таблицей
    google_connect = GoogleTabs(table_title=table_name, sheet_title=sheet_name)
    # Вставляем данные в гугл-таблицу
    google_connect.set_df_to_google(df)


def update_fin_reports_art_analyze() -> int:
    """Обновляет PostgreSQL-витрину и выгружает её в таблицу финансового анализа.

    Сначала создаёт или пересчитывает `public.fin_reports_art_analyze` с учётом
    поздних корректировок отчётов WB, затем полностью обновляет вкладку
    «по_отчетно» в Google-таблице по её стабильному идентификатору.
    """
    analyze = FinReportsAnalyze()
    refreshed_rows = analyze.refresh_fin_reports_art_analyze()
    dataframe = analyze.get_fin_reports_art_analyze()
    google_connect = GoogleTabs(
        table_title=fin_rep_analyze.get("title"),
        sheet_title=fin_rep_analyze.get("art_report_sheet"),
        spreadsheet_id=fin_rep_analyze.get("art_report_spreadsheet_id"),
    )
    google_connect.set_df_to_google(dataframe)
    logger.info(
        "Витрина фин. отчётов выгружена в Google Sheets | sheet=%s | rows=%s",
        fin_rep_analyze.get("art_report_sheet"),
        len(dataframe),
    )
    return refreshed_rows

def update_stock_analyze():
    analyze = FinReportsAnalyze()
    table_name = fin_rep_analyze.get("title")
    sheet_name = fin_rep_analyze.get("stock_analyze")
    analyze.set_processed_df_to_google(query_stock_analyze, table_name=table_name, sheet_name=sheet_name)


def update_wb_fin_model_report() -> None:
    """Обновляет стоимость остатков и публикует внешнюю финансовую модель.

    Бизнес-сценарий: по актуальным листам UNIT формирует поартикульную
    витрину FBS и ФБО, затем читает заказы «в пути» до ВВТ. Цена поставщика
    пересчитывается в рубли, кроме ZILOL FAYZ INVEST; себестоимость берётся
    из `cost_price` на дату последнего снимка WB, а при отсутствии цены —
    из «Сопост». Клиентская цена берётся из `card_data` после процентной
    скидки, при её отсутствии — из MAIN (tested), затем из резервных
    закупочных цен.
    Все величины записываются в лист «Стоимость остатков» одним обновлением.
    Лист «Фин отчет управл» задача напрямую не изменяет: его суммы
    подтягиваются формулами. После успешной записи оба листа переносятся
    во внешнюю таблицу с правилами сохранения значений и формул по статьям.
    При ошибке расчёта или записи перенос не запускается.
    """

    stock_view = calculate_stock_cost_view()
    if stock_view is None:
        return
    snapshot_rows = Database.read_sql_to_dataframe(
        query_latest_wb_stock_snapshot_date
    )
    if snapshot_rows.empty or snapshot_rows["snapshot_date"].isna().all():
        raise ValueError("Не найдена дата снимка WB для себестоимости товара в пути.")
    snapshot_date = snapshot_rows["snapshot_date"].iloc[0]

    unit_spreadsheet_id = "1bvZLSNb-CdWzuyBScL6C6x2fw--U1F8BD9PY4krElc4"
    unit_connection = _open_financial_report_sheet(
        table_title="UNIT 2.0 (tested)",
        sheet_title="Сопост",
        spreadsheet_id=unit_spreadsheet_id,
        required_access="читателя",
    )
    main_client_price_by_wild: dict[str, float] = {}
    for wild, price in stock_view[["Товар", "Цена для клиента"]].itertuples(
        index=False, name=None
    ):
        parsed_price = _parse_finite_number(price)
        if parsed_price is not None and parsed_price > 0:
            main_client_price_by_wild[str(wild).strip()] = parsed_price
    costs_by_wild = _get_order_goods_totals(
        unit_connection.table,
        statuses={"в пути"},
        scenario_name="товара в пути до склада ВВТ",
        snapshot_date=snapshot_date,
        main_client_price_by_wild=main_client_price_by_wild,
    )
    stock_view = add_in_transit_costs(stock_view, costs_by_wild)
    publish_stock_cost_view(stock_view)
    logger.info(
        "Обновлена витрина стоимости остатков для финмодели | "
        "snapshot=%s | stock_rows=%s | in_transit_wilds=%s",
        snapshot_date,
        len(stock_view.index),
        len(costs_by_wild),
    )
    transfer_external_fin_model()

# python -m src_oop.jobs.fin_reports_analyze.run
# if __name__ == "__main__":
#     update_stock_analyze()
