"""Проверки серверного запуска K1 без подключения к рабочим таблицам."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src_oop.jobs.calculation_of_purchases_russia import k1_refresh as k1


@pytest.fixture
def fixture_sheets(monkeypatch):
    """Имитирует оригинал, дубли UNIT и пустую строку в середине назначения."""
    monkeypatch.setenv("START_VECTOR_K1_DEST_ID", "dest-example")
    monkeypatch.setenv("START_VECTOR_K1_EDITORS", "owner@example.test,bot@example.test")
    target = Mock(id=0, title=k1.DEST_TAB, row_count=6)
    target.spreadsheet.id = "dest-example"
    target.get.side_effect = lambda cells, **_: {
        "A2:K2": [["wild"] + [""] * 8 + [k1.PENALTY_HEADER, k1.STOCK_HEADER]],
        "A3:A6": [["a"], [], ["a"], ["missing"]],
    }[cells]
    source = Mock(row_count=4)
    source.get.side_effect = lambda cells, **_: {
        "1:1": [["wild", "ФБС"]],
        "A2:A4": [["a"], ["a"], ["b"]],
        "B2:B4": [["2"], ["5"], [""]],
    }[cells]
    return target, source


def test_manual_plan_keeps_row_order_and_only_touches_changed_k(monkeypatch, fixture_sheets):
    """Повторы суммируются, пустая строка и уже актуальный остаток не меняются."""
    target, source = fixture_sheets
    cells = [
        {"userEnteredValue": {"numberValue": 6}},
        {},
        {"userEnteredValue": {"numberValue": 7}},
        {},
    ]
    monkeypatch.setattr(k1, "grid", lambda *a, **_: ({}, cells))
    _, before, expected, reqs = k1.plan(target, source)
    assert before[0] == {"numberValue": 6}
    assert expected == [{"numberValue": 7}, {}, {"numberValue": 7}, {}]
    assert reqs == [
        k1.cell_request(2, [{"userEnteredValue": {"numberValue": 7}}], "userEnteredValue")
    ]
    assert reqs[0]["updateCells"]["range"]["startColumnIndex"] == 10
    assert reqs[0]["updateCells"]["range"]["endColumnIndex"] == 11


@pytest.mark.parametrize(
    "index,cell",
    [
        (0, {"userEnteredValue": {"formulaValue": "=1"}}),
        (0, {"dataValidation": {"strict": True}}),
        (3, {"userEnteredValue": {"numberValue": 10}}),
    ],
)
def test_manual_stops_if_a_write_would_erase_unconfirmed_data(
    monkeypatch,
    fixture_sheets,
    index,
    cell,
):
    """Не перезаписывает формулы, особые правила или несопоставленные данные."""
    target, source = fixture_sheets
    cells = [{} for _ in range(4)]
    cells[index] = cell
    monkeypatch.setattr(k1, "grid", lambda *a, **_: ({}, cells))
    with pytest.raises(ValueError):
        k1.plan(target, source)
    target.spreadsheet.batch_update.assert_not_called()


def test_stale_snapshot_disallows_write(monkeypatch, fixture_sheets):
    """Останавливает запись при изменении исходных данных между двумя чтениями."""
    target, source = fixture_sheets
    monkeypatch.setattr(
        k1,
        "plan",
        Mock(
            side_effect=[
                (["a"], [{}], [{"numberValue": 1}], ["request"]),
                (["b"], [{}], [{"numberValue": 2}], ["request"]),
            ]
        ),
    )
    with pytest.raises(ValueError):
        k1.refresh(target, source)
    target.spreadsheet.batch_update.assert_not_called()


@pytest.mark.parametrize("result", [0, 3])
def test_checkbox_records_success_including_no_changes(monkeypatch, fixture_sheets, result):
    """Снимает галочку и ставит отметку после любой подтверждённой ручной сверки."""
    target, source = fixture_sheets
    monkeypatch.setattr(k1, "button_state", lambda *a: (True, "приём"))
    monkeypatch.setattr(k1, "refresh", Mock(return_value=result))
    mark = Mock()
    monkeypatch.setattr(k1, "record_success", mark)
    assert k1.poll(target, lambda: source) == result
    target.spreadsheet.batch_update.assert_called_once_with(
        {
            "requests": [
                k1.cell_request(
                    0, [{"userEnteredValue": {"boolValue": False}}], "userEnteredValue"
                ),
            ]
        }
    )
    mark.assert_called_once_with(target, "вручную")


def test_failed_manual_refresh_does_not_change_success_stamp(monkeypatch, fixture_sheets):
    """Ошибка не меняет время последнего успешного запуска."""
    target, source = fixture_sheets
    monkeypatch.setattr(k1, "button_state", lambda *a: (True, "прошлый"))
    monkeypatch.setattr(k1, "refresh", Mock(side_effect=RuntimeError))
    mark = Mock()
    monkeypatch.setattr(k1, "record_success", mark)
    with pytest.raises(RuntimeError):
        k1.poll(target, lambda: source)
    mark.assert_not_called()


@pytest.mark.parametrize("overrides", [{"warningOnly": True}, {"editors": {"groups": ["all"]}}])
def test_checkbox_rejects_weakened_protection(monkeypatch, fixture_sheets, overrides):
    """Слабая защита останавливает запуск до любых изменений."""
    target, _ = fixture_sheets
    protect = {
        "range": k1.K1,
        "description": k1.PROTECTION,
        "requestingUserCanEdit": True,
        "editors": {"users": ["owner@example.test", "bot@example.test"]},
    }
    protect.update(overrides)
    cell = {
        "dataValidation": {"condition": {"type": "BOOLEAN"}, "strict": True},
        "userEnteredValue": {"boolValue": True},
    }
    monkeypatch.setattr(k1, "grid", lambda *a, **_: ({"protectedRanges": [protect]}, [cell]))
    with pytest.raises(ValueError):
        k1.poll(target, Mock())
    target.spreadsheet.batch_update.assert_not_called()


def test_disabled_and_hourly_hook(monkeypatch, fixture_sheets):
    """Без включения ничего не публикуется, ошибка примечания не ломает часовую выгрузку."""
    target, _ = fixture_sheets
    mark = Mock(side_effect=RuntimeError)
    monkeypatch.setattr(k1, "record_success", mark)
    monkeypatch.delenv("START_VECTOR_K1_ENABLED", raising=False)
    assert k1.main() == 0
    k1.record_hourly_success(target)
    mark.assert_not_called()
    monkeypatch.setenv("START_VECTOR_K1_ENABLED", "1")
    k1.record_hourly_success(target)
    mark.assert_called_once_with(target, "почасовой")


def test_hourly_calls_note_only_after_original_write():
    """Почасовой сценарий сохраняет исходный блок записи J:K до вызова отметки."""
    module = ast.parse(
        (Path(k1.__file__).parent / "calculation_of_purchases_russia.py").read_text()
    )
    cls = next(node for node in module.body if isinstance(node, ast.ClassDef))
    fn = next(
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == "update_penalties_and_virtual_stock"
    )
    fn.returns = None
    env = {
        "rowcol_to_a1": Mock(return_value="J3"),
        "penalties_column_name": "Штраф",
        "logger": Mock(),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<hourly>", "exec"), env)
    sheet = Mock()
    sheet.find.return_value = SimpleNamespace(row=2, col=10)
    fake = Mock()
    fake.google_connect_to_calculate_sheet.sheet_title = sheet
    fake.build_penalties_and_virtual_stock_update.return_value.values.tolist.return_value = [[2, 7]]
    fake_note = Mock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(k1, "record_hourly_success", fake_note)
        sheet.update.side_effect = RuntimeError
        with pytest.raises(RuntimeError):
            env[fn.name](fake)
        fake_note.assert_not_called()
        sheet.update.side_effect = None
        env[fn.name](fake)
    sheet.update.assert_called_with("J3", [[2, 7]], value_input_option="USER_ENTERED")
    fake_note.assert_called_once_with(sheet)


def test_complete_button_flow_with_no_value_changes(monkeypatch, fixture_sheets):
    """Проверяет полный сценарий: сброс галочки, сверка K, отметка только в note."""
    target, source = fixture_sheets
    fake_cell = {
        "dataValidation": {"condition": {"type": "BOOLEAN"}, "strict": True},
        "userEnteredValue": {"boolValue": True},
    }
    protection = {
        "range": {k: v for k, v in k1.K1.items() if k != "sheetId"},
        "description": k1.PROTECTION,
        "editors": {"users": ["owner@example.test", "bot@example.test"]},
        "requestingUserCanEdit": True,
    }
    unchanged = [
        {"userEnteredValue": {"numberValue": 7}},
        {},
        {"userEnteredValue": {"numberValue": 7}},
        {},
    ]

    def read_metadata(*, params):
        """Возвращает только запрошенный диапазон, как ответ Google."""
        start = 1 if params["ranges"].endswith("K1:K1") else 3
        assert params["fields"].count("(") == params["fields"].count(")")
        cells = [fake_cell] if start == 1 else unchanged
        return {
            "sheets": [
                {
                    "properties": {"sheetId": 0, "title": k1.DEST_TAB},
                    "data": [
                        {
                            "startRow": start - 1,
                            "startColumn": 10,
                            "rowData": [{"values": [dict(c)]} for c in cells],
                        }
                    ],
                    "protectedRanges": [protection],
                }
            ]
        }

    def write_metadata(body):
        """Применяет только поля, заявленные в маске записи K1."""
        (request,) = body["requests"]
        data = request["updateCells"]
        assert data["range"] == k1.K1
        cell = data["rows"][0]["values"][0]
        assert list(cell) == [data["fields"]]
        fake_cell.update(cell)

    target.spreadsheet.fetch_sheet_metadata.side_effect = read_metadata
    target.spreadsheet.batch_update.side_effect = write_metadata
    assert k1.poll(target, lambda: source) == 0
    assert fake_cell["userEnteredValue"] == {"boolValue": False}
    assert fake_cell["note"].startswith("Последний успешный запуск: ")
    assert fake_cell["note"].endswith("МСК (вручную)")
    assert target.spreadsheet.batch_update.call_count == 2
    assert k1.poll(target, lambda: pytest.fail("Повтор без галочки")) is None
