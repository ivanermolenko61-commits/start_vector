"""Ежедневный снимок цен и плановых расходов Ozon для юнит экономики."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import aiohttp
from dotenv import load_dotenv
from sqlalchemy import BigInteger, Column, Date, MetaData, Numeric, String, Table, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, insert

from src_oop.core.database import Database

logger = logging.getLogger(__name__)

API_URL = "https://api-seller.ozon.ru/v5/product/info/prices"
TABLE_NAME = "ozon_unit_cost_snapshots"
# Поля API отражают разные услуги и диапазоны; их нельзя складывать в одну стоимость.
COMMISSION_FIELDS = (
    "sales_percent_fbo", "sales_percent_fbs",
    "fbo_deliv_to_customer_amount", "fbo_direct_flow_trans_min_amount",
    "fbo_direct_flow_trans_max_amount", "fbo_return_flow_amount",
    "fbs_deliv_to_customer_amount", "fbs_direct_flow_trans_min_amount",
    "fbs_direct_flow_trans_max_amount", "fbs_first_mile_min_amount",
    "fbs_first_mile_max_amount", "fbs_return_flow_amount",
)


@dataclass(frozen=True, slots=True)
class OzonAccount:
    """Хранит реквизиты кабинета для получения товарных тарифов Ozon."""

    name: str
    client_id: str
    api_key: str


def load_accounts() -> list[OzonAccount]:
    """Читает кабинеты Ozon из окружения без раскрытия ключей.

    Для одного кабинета юнит экономики используются существующие api_key и
    client_id; список OZON_ACCOUNTS_JSON позволяет загрузить несколько кабинетов.
    client_secret методу Seller API для чтения цен не нужен.
    """
    load_dotenv()
    raw = os.getenv("OZON_ACCOUNTS_JSON", "")
    if not raw:
        api_key = os.getenv("api_key", "").strip()
        client_id = os.getenv("client_id", "").strip()
        if api_key and client_id:
            return [OzonAccount("ozon", client_id, api_key)]
        raise ValueError("Нужны api_key и client_id либо список OZON_ACCOUNTS_JSON.")
    try:
        values = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Конфигурация кабинетов Ozon содержит неверный JSON.") from None
    if not isinstance(values, list) or not values:
        raise ValueError("Конфигурация Ozon должна содержать непустой список кабинетов.")
    accounts: list[OzonAccount] = []
    for value in values:
        if not isinstance(value, dict) or not all(
            isinstance(value.get(key), str) and value[key].strip()
            for key in ("name", "client_id", "api_key")
        ):
            raise ValueError("У каждого кабинета Ozon нужны name, client_id и api_key.")
        accounts.append(OzonAccount(*(value[key].strip() for key in ("name", "client_id", "api_key"))))
    if len({account.name for account in accounts}) != len(accounts):
        raise ValueError("Названия кабинетов Ozon должны быть уникальными.")
    return accounts


def optional_decimal(value: object) -> Decimal | None:
    """Преобразует денежное поле API без потери точности для расчёта юнит экономики."""
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def snapshot_table() -> Table:
    """Описывает дневную историю затрат Ozon с ключом товара внутри кабинета."""
    metadata = MetaData()
    columns = [
        Column("snapshot_date", Date, nullable=False),
        Column("account", String(255), nullable=False),
        Column("product_id", BigInteger, nullable=False),
        Column("offer_id", String),
        Column("currency", String(8)),
        Column("price", Numeric),
        Column("marketing_seller_price", Numeric),
        Column("marketing_price", Numeric),
        Column("acquiring", Numeric),
        Column("volume_weight", Numeric),
    ]
    columns.extend(Column(name, Numeric) for name in COMMISSION_FIELDS)
    columns.extend((Column("price_data", JSONB), Column("commissions_data", JSONB)))
    return Table(
        TABLE_NAME, metadata, *columns,
        UniqueConstraint("snapshot_date", "account", "product_id", name="uq_ozon_unit_cost_snapshots_keys"),
    )


def normalize_item(item: dict, account: str, snapshot_date: object) -> dict:
    """Готовит цену и отдельные расходы FBO/FBS для дневного снимка товара."""
    price = item.get("price") or {}
    commissions = item.get("commissions") or {}
    if not isinstance(price, dict) or not isinstance(commissions, dict):
        raise ValueError("Ozon вернул неверную структуру цены или комиссий товара.")
    product_id = item.get("product_id")
    if not isinstance(product_id, int) or product_id <= 0:
        raise ValueError("Ozon вернул товар без корректного product_id.")
    row = {
        "snapshot_date": snapshot_date, "account": account,
        "product_id": product_id, "offer_id": item.get("offer_id"),
        "currency": price.get("currency_code"),
        "price": optional_decimal(price.get("price")),
        "marketing_seller_price": optional_decimal(price.get("marketing_seller_price")),
        "marketing_price": optional_decimal(price.get("marketing_price")),
        "acquiring": optional_decimal(item.get("acquiring")),
        "volume_weight": optional_decimal(item.get("volume_weight")),
        "price_data": price, "commissions_data": commissions,
    }
    row.update({field: optional_decimal(commissions.get(field)) for field in COMMISSION_FIELDS})
    return row


async def fetch_account(session: aiohttp.ClientSession, account: OzonAccount) -> list[dict]:
    """Читает все страницы цен кабинета; при ошибке не допускает частичный снимок."""
    cursor = ""
    seen_cursors: set[str] = set()
    items: list[dict] = []
    headers = {"Client-Id": account.client_id, "Api-Key": account.api_key}
    while True:
        payload = {"cursor": cursor, "filter": {"visibility": "ALL"}, "limit": 1000}
        for attempt in range(5):
            try:
                async with session.post(API_URL, json=payload, headers=headers) as response:
                    if response.status == 429 or response.status >= 500:
                        retry_after = response.headers.get("Retry-After", "")
                        delay = min(int(retry_after), 60) if retry_after.isdigit() else min(2 ** attempt, 30)
                        logger.warning(
                            "Ozon временно недоступен для кабинета %s: HTTP %s; повтор запроса через %s с.",
                            account.name, response.status, delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    if response.status != 200:
                        raise RuntimeError(
                            f"Загрузка цен Ozon для кабинета {account.name} прервана: HTTP {response.status}."
                        )
                    data = await response.json()
                    break
            except (aiohttp.ClientError, TimeoutError) as error:
                logger.warning(
                    "Сбой запроса цен Ozon для кабинета %s: %s; попытка %s из 5.",
                    account.name, type(error).__name__, attempt + 1,
                )
                if attempt == 4:
                    raise RuntimeError(f"Загрузка цен Ozon для кабинета {account.name} прервана.") from None
                await asyncio.sleep(min(2 ** attempt, 30))
        else:
            raise RuntimeError(f"Загрузка цен Ozon для кабинета {account.name} прервана после повторов.")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError(f"Ozon вернул неверный формат списка товаров кабинета {account.name}.")
        items.extend(data["items"])
        next_cursor = data.get("cursor") or ""
        if not next_cursor:
            return items
        if next_cursor in seen_cursors:
            raise ValueError(f"Ozon повторил курсор страниц кабинета {account.name}.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def save_snapshot(rows: list[dict]) -> None:
    """Пакетно обновляет снимок, сохраняя историю предыдущих дней в PostgreSQL."""
    if not rows:
        return
    table = snapshot_table()
    engine = Database.get_engine()
    table.metadata.create_all(engine)
    with engine.begin() as connection:
        for start in range(0, len(rows), 300):
            batch = rows[start:start + 300]
            statement = insert(table).values(batch)
            updates = {
                column.name: statement.excluded[column.name]
                for column in table.columns
                if column.name not in ("snapshot_date", "account", "product_id")
            }
            connection.execute(statement.on_conflict_do_update(
                constraint="uq_ozon_unit_cost_snapshots_keys", set_=updates,
            ))


async def ozon_unit_costs_async() -> None:
    """Собирает цены и плановые расходы всех кабинетов Ozon для юнит экономики."""
    accounts = load_accounts()
    snapshot_date = datetime.now(ZoneInfo("Europe/Moscow")).date()
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for account in accounts:
            items = await fetch_account(session, account)
            rows = [normalize_item(item, account.name, snapshot_date) for item in items]
            save_snapshot(rows)
            logger.info(
                "Снимок цен и расходов Ozon сохранён для кабинета %s: товаров %s, дата %s.",
                account.name, len(rows), snapshot_date,
            )


def ozon_unit_costs_run() -> None:
    """Запускает ежедневный сбор затрат Ozon для будущей таблицы юнит экономики."""
    asyncio.run(ozon_unit_costs_async())
