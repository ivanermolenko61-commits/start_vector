"""Проверки серверного запуска K1 без подключения к рабочим таблицам."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import gspread
import pytest
from requests.exceptions import Timeout

from src_oop.core.my_gspread import GoogleTabs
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
    with pytest.raises(RuntimeError):
        k1.poll(target, lambda: source)
    target.spreadsheet.batch_update.assert_called_once_with(
        {
            "requests": [
                k1.cell_request(0, [{"userEnteredValue": {"boolValue": False}}], "userEnteredValue")
            ]
        }
    )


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


def test_hourly_hook_is_independent_of_manual_and_preserves_success(
    monkeypatch, fixture_sheets, caplog
):
    """Часовая отметка доступна при выключенной ручной кнопке, а её ошибка видна в журнале."""
    target, _ = fixture_sheets
    mark = Mock(side_effect=RuntimeError)
    monkeypatch.setattr(k1, "record_success", mark)
    monkeypatch.delenv("START_VECTOR_K1_ENABLED", raising=False)
    assert k1.main() == 0
    k1.record_hourly_success(target)
    mark.assert_called_once_with(target, "почасовой")
    assert "Остатки выгружены, отметка K1 не подтверждена" in caplog.text
    mark.reset_mock()
    monkeypatch.delenv("START_VECTOR_K1_DEST_ID")
    k1.record_hourly_success(target)
    mark.assert_not_called()


@pytest.mark.parametrize("account_matches", [True, False])
def test_manual_uses_hourly_credentials(monkeypatch, fixture_sheets, account_matches):
    """Оба режима выбирают штатный ключ, а ручной вход сверяет аккаунт до открытия таблиц."""
    target, source = fixture_sheets
    gc = Mock()
    gc.http_client.auth.service_account_email = "bot@example.test"
    gc.open.return_value.worksheet.return_value = target
    dest_book = Mock()
    dest_book.get_worksheet_by_id.return_value = target
    unit_book = Mock()
    unit_book.worksheet.return_value = source
    gc.open_by_key.side_effect = {"dest-example": dest_book, "unit-example": unit_book}.__getitem__
    authenticate = Mock(return_value=gc)
    monkeypatch.setattr(gspread, "service_account", authenticate)
    hourly = GoogleTabs("Закупки", k1.DEST_TAB)
    authenticate.assert_called_once_with(filename=hourly.creds_file)
    assert hourly.creds_file == Path(k1.__file__).resolve().parents[3] / "creds" / "creds.json"
    authenticate.reset_mock()
    monkeypatch.setenv("START_VECTOR_K1_ENABLED", "1")
    monkeypatch.setenv("START_VECTOR_K1_UNIT_ID", "unit-example")
    monkeypatch.setenv("START_VECTOR_K1_CREDENTIALS", "obsolete-key.json")
    monkeypatch.setenv(
        "START_VECTOR_K1_ACCOUNT", "bot@example.test" if account_matches else "other@example.test"
    )
    refresh = Mock(return_value=0)
    monkeypatch.setattr(k1, "refresh", refresh)
    monkeypatch.setattr(k1, "button_state", Mock(return_value=(True, "")))
    mark = Mock()
    monkeypatch.setattr(k1, "record_success", mark)
    assert k1.main() == (0 if account_matches else 1)
    authenticate.assert_called_once_with(
        filename=hourly.creds_file, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    if account_matches:
        dest_book.get_worksheet_by_id.assert_called_once_with(0)
        unit_book.worksheet.assert_called_once_with(k1.UNIT_TAB)
        refresh.assert_called_once_with(target, source)
        mark.assert_called_once_with(target, "вручную")
    else:
        gc.open_by_key.assert_not_called()
        mark.assert_not_called()


def test_google_tabs_keeps_explicit_credentials_for_other_jobs(monkeypatch, fixture_sheets):
    """Общий клиент сохраняет отдельный путь к ключу для задач с явным выбором аккаунта."""
    target, _ = fixture_sheets
    authenticate = Mock()
    authenticate.return_value.open.return_value.worksheet.return_value = target
    monkeypatch.setattr(gspread, "service_account", authenticate)
    GoogleTabs("Другая выгрузка", "Отчёт", creds_file="other-job-key.json")
    authenticate.assert_called_once_with(filename=Path("other-job-key.json"))


def test_hourly_calls_note_only_after_original_write():
    """Почасовой сценарий сохраняет исходный блок записи J:K до вызова отметки."""
    module = ast.parse(
        (Path(k1.__file__).parent / "calculation_of_purchases_russia.py").read_text(
            encoding="utf-8"
        )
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


@pytest.mark.parametrize("changed", [0, 1])
def test_complete_button_flow_then_hourly_note(monkeypatch, fixture_sheets, changed):
    """Проверяет K3+, сброс галочки и последовательные отметки обоих способов выгрузки."""
    target, source = fixture_sheets
    monkeypatch.delenv("START_VECTOR_K1_ENABLED", raising=False)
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
    stock_cells = [
        {"userEnteredValue": {"numberValue": 7 - changed}},
        {},
        {"userEnteredValue": {"numberValue": 7}},
        {},
    ]

    def read_metadata(*, params):
        """Возвращает только запрошенный диапазон, как ответ Google."""
        start = 1 if params["ranges"].endswith("K1:K1") else 3
        assert params["fields"].count("(") == params["fields"].count(")")
        cells = [fake_cell] if start == 1 else stock_cells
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
        """Применяет только заявленные поля из разрешённых диапазонов K1 и K3."""
        (request,) = body["requests"]
        data = request["updateCells"]
        cell = data["rows"][0]["values"][0]
        assert list(cell) == [data["fields"]]
        if data["range"] == k1.K1:
            fake_cell.update(cell)
        else:
            assert data["range"] == {**k1.K1, "startRowIndex": 2, "endRowIndex": 3}
            assert data["fields"] == "userEnteredValue"
            stock_cells[0].update(cell)

    target.spreadsheet.fetch_sheet_metadata.side_effect = read_metadata
    target.spreadsheet.batch_update.side_effect = write_metadata
    assert k1.poll(target, lambda: source) == changed
    assert stock_cells[0]["userEnteredValue"] == {"numberValue": 7}
    assert fake_cell["userEnteredValue"] == {"boolValue": False}
    assert fake_cell["note"].startswith("Последний успешный запуск: ")
    assert fake_cell["note"].endswith("МСК (вручную)")
    assert target.spreadsheet.batch_update.call_count == 2 + changed
    assert k1.poll(target, lambda: pytest.fail("Повтор без галочки")) is None
    k1.record_hourly_success(target)
    assert fake_cell["userEnteredValue"] == {"boolValue": False}
    assert fake_cell["note"].endswith("МСК (почасовой)")
    assert target.spreadsheet.batch_update.call_count == 3 + changed


def test_note_read_timeout_confirms_existing_write_without_rewriting(monkeypatch, fixture_sheets):
    """Тайм-аут после записи повторяет проверку с той же отметкой и сохраняет значение K1."""
    target, _ = fixture_sheets
    note = ""
    read_count = 0

    def button_state(sheet):
        """Имитирует один потерянный ответ при чтении только что записанной отметки."""
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            raise Timeout
        return False, note

    def batch_update(body):
        """Имитирует уже завершившуюся запись примечания до ошибки чтения."""
        nonlocal note
        (request,) = body["requests"]
        note = request["updateCells"]["rows"][0]["values"][0]["note"]

    monkeypatch.setattr(k1, "button_state", button_state)
    delay = Mock()
    monkeypatch.setattr(k1.time, "sleep", delay)
    target.spreadsheet.batch_update.side_effect = batch_update
    k1.record_success(target, "почасовой")
    delay.assert_called_once_with(1)
    assert read_count == 3
    target.spreadsheet.batch_update.assert_called_once()
    assert note.endswith("МСК (почасовой)")


@pytest.mark.parametrize("status", [429, 403])
def test_manual_retries_note_only_on_transient_api_error(monkeypatch, fixture_sheets, status):
    """Квотный сбой повторяет только примечание, а запрет доступа оставляет прежнюю отметку."""
    target, source = fixture_sheets
    note = "прошлый запуск"
    response = Mock(status_code=status)
    response.json.return_value = {"error": {"code": status, "message": "Тестовая ошибка"}}
    error = gspread.exceptions.APIError(response)
    delay = Mock()
    refresh = Mock(return_value=1)

    def button_state(sheet):
        """Возвращает текущие данные K1 из имитации защищённого листа."""
        return True, note

    def batch_update(body):
        """Первый запрос примечания отклоняется без записи."""
        nonlocal note
        (request,) = body["requests"]
        row = request["updateCells"]
        if row["fields"] == "note":
            if target.spreadsheet.batch_update.call_count == 2:
                raise error
            note = row["rows"][0]["values"][0]["note"]

    monkeypatch.setattr(k1, "button_state", button_state)
    monkeypatch.setattr(k1, "refresh", refresh)
    monkeypatch.setattr(k1.time, "sleep", delay)
    target.spreadsheet.batch_update.side_effect = batch_update
    if status == 429:
        assert k1.poll(target, lambda: source) == 1
        assert note.endswith("МСК (вручную)")
        delay.assert_called_once_with(1)
        assert target.spreadsheet.batch_update.call_count == 3
    else:
        with pytest.raises(gspread.exceptions.APIError):
            k1.poll(target, lambda: source)
        assert note == "прошлый запуск"
        delay.assert_not_called()
        assert target.spreadsheet.batch_update.call_count == 2
    refresh.assert_called_once_with(target, source)
