from unittest.mock import Mock

import pandas as pd
import pytest

from src_oop.jobs.logistic_ved import reverse_run


def test_final_acceptance_matches_1c_order_and_keeps_other_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет сверку разных заказов в одной машине и сохранение прочих обновлений."""
    receipts = pd.DataFrame(
        {
            "truck_number": ["Трак 1"] * 5 + ["Трак 2", "Трак 3"],
            "transport_number": "ТС 1",
            "local_vendor_code": "wild1",
            "order_number_1c": [
                "ЗАК-001",
                "ЗАК-002",
                "ЗАК-003",
                "ЗАК-004",
                "ЗАК-004",
                "ЗАК-001",
                None,
            ],
            "quantity": [100, 200, 260, 400, 400, 500, 600],
        }
    )
    read_sql = Mock(return_value=receipts)
    monkeypatch.setattr(reverse_run.Database, "read_sql_to_dataframe", read_sql)
    monkeypatch.setattr(reverse_run, "GoogleTabs", Mock())
    updater = reverse_run.LogisticVedReverseUpdater()

    headers = [
        reverse_run.ORDER_LINE_ID_COLUMN,
        reverse_run.ORDER_NUMBER_1C_COLUMN,
        reverse_run.TRUCK_NUMBER_COLUMN,
        reverse_run.TRANSPORT_NUMBER_COLUMN,
        reverse_run.WILD_COLUMN,
        reverse_run.ORDER_QTY_COLUMN,
        reverse_run.STATUS_COLUMN,
    ]
    target_values = [[], [], [], headers]
    for line_id, order, truck, quantity in (
        ("line-1", " ЗАК-001 ", "Трак 1", "100"),
        ("line-2", "ЗАК-002", "Трак 1", "200"),
        ("line-3", "ЗАК-003", "Трак 1", "300"),
        ("line-4", "ЗАК-004", "Трак 1", "400"),
        ("line-5", "ЗАК-005", "Трак 2", "500"),
        ("line-6", "", "Трак 2", "500"),
        ("line-7", "ЗАК-007", "Трак 3", "600"),
    ):
        target_values.append([line_id, order, truck, "ТС 1", "wild1", quantity, "в пути"])
    target_rows = updater._build_target_rows_by_key(values=target_values, headers=headers)
    source_updates = [{"range": "J5", "values": [["прибыло"]]}]
    arrival_date_update = {"range": "K5", "values": [["30.11.2026"]]}

    updates = updater._append_final_acceptance_updates(
        updates=reverse_run.ReverseSyncUpdates(
            source_updates=source_updates, target_updates=[arrival_date_update]
        ),
        target_headers=headers,
        target_rows_by_key=target_rows,
    )

    read_sql.assert_called_once_with(reverse_run.SUPPLY_ACCEPTANCE_STATUS_QUERY)
    assert updates.source_updates == source_updates
    assert updates.target_updates == [
        arrival_date_update,
        {"range": "G5", "values": [["принят складом"]]},
        {"range": "G6", "values": [["принят складом"]]},
        {"range": "G7", "values": [["расхождения при приемке"]]},
    ]
