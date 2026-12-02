"""Точки входа job учета дизайнерской выработки."""

from __future__ import annotations

import asyncio
from datetime import date

from src_oop.jobs.yandex_designer_output.config import get_config
from src_oop.jobs.yandex_designer_output.service import DesignerOutputService


def yandex_designer_output_run(
    days: int = 10,
    start_date: date | None = None,
    end_date: date | None = None,
) -> None:
    """Запускает пересчет выработки дизайнеров за выбранный период.

    Бизнес-сценарий: при обычном запуске создает папки на завтра и пересчитывает
    последние `days` календарных дней; при заданных границах восстанавливает
    только указанный диапазон. Результат обновляется без дублирования.
    """

    asyncio.run(
        DesignerOutputService(get_config()).run(
            days=days,
            start_date=start_date,
            end_date=end_date,
        )
    )
