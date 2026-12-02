from __future__ import annotations

import logging

from src_oop.jobs.sales_plan.monthly_v2 import (
    freeze_december_v2_snapshot,
    freeze_november_v2_snapshot,
)
from src_oop.jobs.sales_plan.repository import (
    SalesPlanAccountingCategoryRepository,
    SalesPlanManagerReferenceRepository,
    SalesPlanReportRepository,
    SalesWildStatusDailyRepository,
)

logger = logging.getLogger(__name__)


def freeze_sales_plan_v2_december_2026() -> None:
    """Разово фиксирует остаток на 01.12.2026 и декабрьский план v2.0 в БД.

    Повторный запуск оставляет сохранённый срез неизменным, чтобы месячный
    план не менялся вслед за текущими остатками или плановой ценой.
    """

    count = freeze_december_v2_snapshot()
    logger.info("Фиксация декабрьского плана v2.0 завершена | rows=%s", count)


def freeze_sales_plan_v2_november_2026() -> None:
    """Фиксирует разовый срез 01.11.2026 для сравнения нового плана продаж.

    Сохраняет остаток из MAIN (tested), ноябрьский план в штуках и цену в БД.
    При повторном запуске ранее зафиксированные значения не меняются.
    """

    count = freeze_november_v2_snapshot()
    logger.info("Фиксация ноябрьского плана v2.0 завершена | rows=%s", count)


def sync_sales_plan_manager_reference_to_db() -> None:
    """Сохраняет ежедневный снимок справочника `Категория-Менеджер` в PostgreSQL.

    Бизнес-сценарий:
    функция запускает первый слой для будущего плана продаж. Она не считает
    сам план, а фиксирует в БД актуальное состояние предметов, менеджеров и
    `wild` из ПУ, чтобы затем можно было строить расчеты и исторические итоги
    по управленческому справочнику.
    """

    repository = SalesPlanManagerReferenceRepository()
    result = repository.sync_snapshot()
    logger.info(
        "Загрузка справочника категорий и менеджеров завершена | snapshot_date=%s | source_rows=%s | rows_after_cleanup=%s | duplicate_rows=%s | written_rows=%s",
        result.snapshot_date,
        result.source_rows,
        result.rows_after_cleanup,
        result.duplicate_rows,
        result.written_rows,
    )


def sync_sales_plan_accounting_category_reference_to_db() -> None:
    """Синхронизирует текущий справочник учетной категории по `wild` в PostgreSQL.

    Бизнес-сценарий:
    функция поддерживает отдельный бизнес-слой для плана продаж, где каждый
    `wild` должен быть связан только с одной учетной категорией. Таблица
    обновляется по вкладке `Поквартально` без исторического накопления и
    сохраняет `created_at` для первого появления товара в справочнике.
    """

    repository = SalesPlanAccountingCategoryRepository()
    result = repository.sync_reference()
    logger.info(
        "Загрузка справочника учетной категории завершена | source_rows=%s | rows_after_cleanup=%s | inserted_rows=%s | updated_rows=%s | deleted_rows=%s",
        result.source_rows,
        result.rows_after_cleanup,
        result.inserted_rows,
        result.updated_rows,
        result.deleted_rows,
    )


def sync_sales_wild_status_daily_to_db() -> None:
    """Сохраняет ежедневный snapshot активности `wild` в PostgreSQL.

    Бизнес-сценарий:
    функция запускает накопление дневных статусов для будущего правила
    обнуления плана продаж. Источником служит `Поквартально`, а итоговая
    таблица хранит по каждому `wild` признак `is_active` на конкретную дату.
    """

    repository = SalesWildStatusDailyRepository()
    result = repository.sync_snapshot()
    logger.info(
        "Загрузка дневного snapshot статусов wild завершена | snapshot_date=%s | source_rows=%s | rows_after_cleanup=%s | duplicate_rows=%s | written_rows=%s",
        result.snapshot_date,
        result.source_rows,
        result.rows_after_cleanup,
        result.duplicate_rows,
        result.written_rows,
    )


def sales_plan_run() -> None:
    """Строит и публикует актуальную витрину плана продаж в Google Sheets.

    Бизнес-сценарий:
    функция запускает завершающий этап контура плана продаж. На текущую
    московскую дату она объединяет месячный план, факт заказов и накопленные
    дни наличия по `wild`, затем обновляет вкладку `План продаж v2.0` без
    изменения ее итоговых формул и документации.
    """

    repository = SalesPlanReportRepository()
    result = repository.sync_report()
    logger.info(
        "Выгрузка плана продаж завершена | report_date=%s | written_rows=%s",
        result.report_date,
        result.written_rows,
    )
