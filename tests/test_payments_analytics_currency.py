from io import BytesIO
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src_oop.jobs.calculation_of_purchases_china import run, ved_balance_analytics as ved


def test_conversion_preserves_existing_columns():
    """Проверяет адреса прежних полей и рублёвые суммы для Китая и логистики."""
    frame = pd.DataFrame({
        "Этап платежа": ["Аванс", "Баланс 1", "Простой", "Страхование груза"],
        "Поставщик": ["Завод", "ZILOL", "Перевозчик", "Страховщик"],
        "Дата_платеж_календарь": [""] * 4, "Дата_план": [""] * 4,
        "Сумма_оплаты": [10] * 4, "Оплачено": [3] * 4, "Не_оплачено": [7] * 4,
        "_currency": ["", "", "EUR", ""],
    })
    with patch.object(ved, "load_cbr_rates", return_value={"CNY": 12, "EUR": 90, "USD": 80}) as rates:
        result = ved.VedBalanceAnalyticsService.prepare_dataframe_for_upload(frame)
    rates.assert_called_once_with()
    for amount, expected in zip(frame.columns[4:7], ([120, 10, 900, ""], [36, 3, 270, ""], [84, 7, 630, ""])):
        position = result.columns.get_loc(amount)
        assert result.columns[position + 1:position + 3].tolist() == ["валюта", "сумма в рублях"]
        assert result.iloc[:, position + 2].tolist() == expected
    assert result.columns[-2:].tolist() == ["updated_at", "Валюта из логистики"]


def test_ruble_logistics_uses_original_amounts():
    stages = ["Российская доставка", "Брокерское оформление", "Таможенные платежи КРЕДО",
              "Брокерское оформление КРЕДО", "Агентское вознаграждение КРЕДО",
              "Хранение", "Услуги по КТС"]
    frame = pd.DataFrame({"Этап платежа": stages, "Поставщик": "", "_currency": "",
                          "Дата_платеж_календарь": "", "Дата_план": "",
                          "Сумма_оплаты": 10.25, "Оплачено": 0, "Не_оплачено": 10.25})
    with patch.object(ved, "load_cbr_rates") as rates:
        result = ved.VedBalanceAnalyticsService.prepare_dataframe_for_upload(frame)
    rates.assert_not_called()
    for amount in ("Сумма_оплаты", "Оплачено", "Не_оплачено"):
        position = result.columns.get_loc(amount)
        assert result.iloc[:, position + 1].eq("рубли").all()
        assert result.iloc[:, position + 2].eq(frame[amount]).all()
    assert result["Валюта из логистики"].eq("").all()


def test_single_destination():
    """Проверяет единственную запись и расширение сетки только целевого листа."""
    frame = pd.DataFrame([[1] * 33])
    service = MagicMock()
    service.prepare_dataframe_for_upload.return_value = frame
    with patch.object(run, "_build_combined_balance_with_ved", return_value=(frame, service)), patch.object(run, "GoogleTabs") as target:
        target.return_value.sheet_title.col_count = 26
        run.update_payments_analyze_with_ved()
    target.assert_called_once_with(table_title="Платежный календарь", sheet_title="Аналитика_платежей",
                                   spreadsheet_id="1lL9LSIBE5IxXIrx-R5aBu-DUib6wHuK2TU9fUpS9xOs")
    target.return_value.sheet_title.add_cols.assert_called_once_with(7)
    target.return_value.set_df_to_google.assert_called_once_with(frame)
    service.upload_to_sheet.assert_not_called()


def test_incomplete_bulletin():
    """Прерывает расчёт при неполном ответе ЦБ до подключения к листу выгрузки."""
    with patch.object(ved, "urlopen", return_value=BytesIO(b"<ValCurs/>")), pytest.raises(ValueError):
        ved.load_cbr_rates()


def test_ved_without_retired_logistics_columns():
    """Выгрузка ВЭД проходит после удаления полей из рабочего отчёта."""
    retired_columns = {
        "ДАТА ОПЛАТЫ Междун дост",
        "ДАТА ОПЛАТЫ план Рос дост",
        "ДАТА ОПЛАТЫ за таможенное оформление",
        "ДАТА ОПЛАТЫ Хранение",
        "ДАТА ОПЛАТЫ план Простой",
        "РАСХОДЫ ЗА ОТВЕТ ПО КТС, РУБ.",
        "ДАТА ОПЛАТЫ план Услуги",
        "дата план для платежного календаря услуги",
        "Заявка в 1С Услуги",
        "Статус оплаты ТО Услуги",
        "РАСХОДЫ ЗА СВЕРХНОРМАТИВНОЕ ИСПОЛЬЗОВАНИЕ КОНТЕЙНЕРА,РУБ.",
        "НОМЕР ИНВОЙСА ЗА СВЕРХНОРМАТИВНОЕ ИСПОЛЬЗОВАНИЕ КОНТЕЙНЕРА",
    }
    source_columns = set(ved.LOGISTICS_VED_REQUIRED_COLUMNS)
    for config in ved.VED_PAYMENT_CONFIGS:
        source_columns.update(config["columns"].values())
    assert source_columns.isdisjoint(retired_columns)
    headers = sorted((source_columns - {ved.VED_RUSSIAN_DELIVERY_PLAN_COLUMN}) | {"ORDER_LINE_ID"})
    source_values = dict.fromkeys(headers, "")
    source_values.update({
        "ORDER_LINE_ID": "OL-1",
        "РАСХОДЫ ЗА МЕЖДУНАРОДНУЮ ТРАНСПОРТИРОВКУ, USD": "125",
        "РАСХОДЫ ПО ДОСТАВКЕ ДО СКЛАДА, РУБ.": "1 000,00",
        "РАСХОДЫ ЗА ТАМОЖЕННОЕ ОФОРМЛЕНИЕ, РУБ.": "150",
        "РАСХОДЫ ХРАНЕНИЕ ГРУЗА, РУБ.": "250",
        "РАСХОДЫ на ПРОСТОЙ, USD": "350",
        "дата план для платежного календаря рос дост": "15.04.2026",
        "Статус оплаты доставки до склада": "оплачено",
    })

    service = ved.VedBalanceAnalyticsService()
    source_rows = [[], [], [], headers, [source_values[name] for name in headers]]
    with patch.object(ved, "GoogleTabs") as connector:
        connector.return_value.sheet_title.get_all_values.return_value = source_rows
        archive = connector.return_value.table.worksheet.return_value
        archive.get_all_values.return_value = [
            ["ORDER_LINE_ID", "Дата_план"],
            ["OL-1", "12.04.2026"],
            ["OL-no-date"],
        ]
        result = service.run().set_index("Номер этапа платежа")

    assert result.index.tolist() == [4, 5, 6, 7, 8]
    assert result["Сумма_оплаты"].tolist() == [125, 1000, 150, 250, 350]
    assert result.at[5, "Дата_план"] == "12.04.2026"
    assert result.drop(index=5)["Дата_план"].isna().all()
    assert result.at[5, "Дата_платеж_календарь"] == "15.04.2026"
    assert result.at[5, "Оплачено"] == 1000
    assert result.at[5, "Не_оплачено"] == 0


def test_repeated_delivery_order_id_is_rejected():
    service = ved.VedBalanceAnalyticsService()
    with patch.object(ved, "GoogleTabs") as connector:
        archive = connector.return_value.table.worksheet.return_value
        archive.get_all_values.return_value = [
            ["ORDER_LINE_ID", "Дата_план"],
            ["OL-1", "12.04.2026"],
            ["OL-1", "15.04.2026"],
        ]
        with pytest.raises(ValueError, match="повторный ORDER_LINE_ID"):
            service.load_russian_delivery_plan_dates()
