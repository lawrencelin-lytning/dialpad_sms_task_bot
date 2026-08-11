from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest
from gspread.http_client import BackOffHTTPClient
from gspread.utils import ValueInputOption

import sheets


@pytest.fixture
def settings(tmp_path):
    token_file = tmp_path / "authorized-user.json"
    token_file.write_text("{}", encoding="utf-8")
    return SimpleNamespace(
        google_oauth_token_file=token_file,
        google_sheet_id="sheet-id",
        timezone=ZoneInfo("America/Toronto"),
        default_assignee="Casey",
    )


def test_client_uses_authorized_user_credentials_and_backoff(settings):
    credentials = object()
    client = Mock()

    with (
        patch.object(sheets, "_credentials", return_value=credentials) as load_credentials,
        patch.object(sheets.gspread, "authorize", return_value=client) as authorize,
    ):
        assert sheets._client(settings) is client

    load_credentials.assert_called_once_with(settings)
    authorize.assert_called_once_with(credentials, http_client=BackOffHTTPClient)


def test_credentials_loads_valid_authorized_user_file(settings):
    credentials = SimpleNamespace(expired=False, valid=True)

    with patch.object(
        sheets.Credentials,
        "from_authorized_user_file",
        return_value=credentials,
    ) as from_file:
        assert sheets._credentials(settings) is credentials

    from_file.assert_called_once_with(
        str(settings.google_oauth_token_file),
        scopes=sheets.SCOPES,
    )


def test_credentials_refreshes_and_securely_saves_expired_token(settings):
    credentials = Mock(expired=True, refresh_token="refresh-token")
    credentials.valid = True

    with (
        patch.object(
            sheets.Credentials,
            "from_authorized_user_file",
            return_value=credentials,
        ),
        patch.object(sheets, "Request", return_value="request") as request_factory,
        patch.object(sheets, "save_authorized_user_credentials") as save,
    ):
        assert sheets._credentials(settings) is credentials

    request_factory.assert_called_once_with()
    credentials.refresh.assert_called_once_with("request")
    save.assert_called_once_with(credentials, settings.google_oauth_token_file)


def test_credentials_rejects_missing_token(settings):
    settings.google_oauth_token_file.unlink()

    with pytest.raises(sheets.GoogleAuthorizationError, match="authorize_google.py"):
        sheets._credentials(settings)


def test_credentials_rejects_expired_token_without_refresh_token(settings):
    credentials = SimpleNamespace(expired=True, refresh_token=None, valid=False)

    with (
        patch.object(
            sheets.Credentials,
            "from_authorized_user_file",
            return_value=credentials,
        ),
        pytest.raises(sheets.GoogleAuthorizationError, match="cannot be refreshed"),
    ):
        sheets._credentials(settings)


def test_save_authorized_user_credentials_is_owner_only(tmp_path):
    token_file = tmp_path / "credentials" / "authorized-user.json"
    credentials = Mock()
    credentials.to_json.return_value = '{"token":"secret"}'

    sheets.save_authorized_user_credentials(credentials, token_file)

    assert token_file.read_text(encoding="utf-8") == '{"token":"secret"}'
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert not Path(f"{token_file}.tmp").exists()
    assert not list(token_file.parent.glob(f".{token_file.name}.*"))


def test_worksheet_opens_strictly_by_key(settings):
    worksheet = Mock()
    spreadsheet = Mock(sheet1=worksheet)
    client = Mock()
    client.open_by_key.return_value = spreadsheet

    with patch.object(sheets, "_client", return_value=client):
        assert sheets._worksheet(settings) is worksheet

    client.open_by_key.assert_called_once_with(settings.google_sheet_id)
    client.open.assert_not_called()


def test_inspect_worksheet_reports_empty(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = []

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "empty"


def test_google_blank_row_representation_is_treated_as_empty(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [[]]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "empty"
        assert sheets.ensure_worksheet(settings) is worksheet

    worksheet.update.assert_called_once_with(
        values=[sheets.HEADERS],
        range_name="A1:H1",
        value_input_option=ValueInputOption.raw,
    )


def test_ensure_worksheet_initializes_only_empty_sheet(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = []

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.ensure_worksheet(settings) is worksheet

    worksheet.update.assert_called_once_with(
        values=[sheets.HEADERS],
        range_name="A1:H1",
        value_input_option=ValueInputOption.raw,
    )


def test_conflicting_header_is_rejected_without_overwrite(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [["Old", "Columns"]]

    with (
        patch.object(sheets, "_worksheet", return_value=worksheet),
        pytest.raises(sheets.WorksheetSchemaError, match="row 1"),
    ):
        sheets.ensure_worksheet(settings)

    worksheet.update.assert_not_called()


def test_inspect_worksheet_rejects_blank_header_with_existing_data(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [[], ["existing data"]]

    with (
        patch.object(sheets, "_worksheet", return_value=worksheet),
        pytest.raises(sheets.WorksheetSchemaError, match="row 1"),
    ):
        sheets.inspect_worksheet(settings)


def test_ready_header_is_validated_without_overwrite(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [sheets.HEADERS, ["existing row"]]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "ready"
        assert sheets.ensure_worksheet(settings) is worksheet

    worksheet.update.assert_not_called()


def test_previous_eight_column_schema_is_reported_and_migrated_safely(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [
        sheets.PREVIOUS_HEADERS,
        [
            "2026-07-15T12:30:45-04:00",
            "Existing task",
            "Work",
            "2026-07-17",
            "High",
            "original request",
            "dialpad",
            "chat:message",
        ],
    ]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "legacy"
        assert sheets.ensure_worksheet(settings) is worksheet

    worksheet.update.assert_called_once_with(
        values=[
            sheets.HEADERS,
            [
                "July 15, 2026 at 12:30 PM",
                "Existing task",
                "July 17, 2026",
                "High",
                "Casey",
                "",
                "original request",
                "dialpad:chat:message",
            ],
        ],
        range_name="A1:H2",
        value_input_option=ValueInputOption.raw,
    )


def test_legacy_six_column_schema_migrates_rows_without_external_ids(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [
        sheets.LEGACY_HEADERS,
        [
            "2026-07-15T16:30:45Z",
            "Existing task",
            "Work",
            "sometime next week",
            "Medium",
            "original request",
        ],
    ]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "legacy"
        assert sheets.ensure_worksheet(settings) is worksheet

    worksheet.update.assert_called_once_with(
        values=[
            sheets.HEADERS,
            [
                "July 15, 2026 at 12:30 PM",
                "Existing task",
                "sometime next week",
                "Medium",
                "Casey",
                "",
                "original request",
                "",
            ],
        ],
        range_name="A1:H2",
        value_input_option=ValueInputOption.raw,
    )


def test_previous_schema_migration_does_not_double_prefix_external_id(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [
        sheets.PREVIOUS_HEADERS,
        ["2026-07-15", "Task", "Work", "", "Low", "task", "dialpad", "dialpad:1"],
    ]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        sheets.ensure_worksheet(settings)

    assert worksheet.update.call_args.kwargs["values"][1][7] == "dialpad:1"


def test_seven_column_schema_adds_blank_message_from_without_shifting_data(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [
        sheets.PRE_MESSAGE_FROM_HEADERS,
        [
            "August 3, 2026 at 2:55 PM",
            "Existing task",
            "August 3, 2026 at 7:00 PM",
            "Medium",
            "Casey",
            "original request",
            "dialpad:123",
        ],
    ]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        assert sheets.inspect_worksheet(settings) == "legacy"
        sheets.ensure_worksheet(settings)

    worksheet.update.assert_called_once_with(
        values=[
            sheets.HEADERS,
            [
                "August 3, 2026 at 2:55 PM",
                "Existing task",
                "August 3, 2026 at 7:00 PM",
                "Medium",
                "Casey",
                "",
                "original request",
                "dialpad:123",
            ],
        ],
        range_name="A1:H2",
        value_input_option=ValueInputOption.raw,
    )


def test_migration_does_not_turn_internal_blank_rows_into_tasks(settings):
    worksheet = Mock()
    worksheet.get_all_values.return_value = [
        sheets.PREVIOUS_HEADERS,
        [],
        ["2026-07-15", "Task", "Work", "", "Low", "task", "dialpad", "1"],
    ]

    with patch.object(sheets, "_worksheet", return_value=worksheet):
        sheets.ensure_worksheet(settings)

    assert worksheet.update.call_args.kwargs["values"][1] == [""] * 8


def test_format_due_uses_human_readable_date_and_local_datetime(settings):
    assert sheets.format_due(None, settings.timezone) == ""
    assert sheets.format_due(date(2026, 8, 3), settings.timezone) == "August 3, 2026"
    assert (
        sheets.format_due(
            datetime(2026, 8, 3, 18, 30, tzinfo=UTC),
            settings.timezone,
        )
        == "August 3, 2026 at 2:30 PM"
    )


def test_add_task_appends_eight_raw_values_with_sender_name_and_human_dates(settings):
    worksheet = Mock()
    added_at = datetime(2026, 7, 15, 16, 30, 45, tzinfo=UTC)

    with patch.object(sheets, "ensure_worksheet", return_value=worksheet):
        sheets.add_task(
            settings,
            task="=SUM(A1:A2)",
            due=date(2026, 7, 17),
            priority="High",
            raw_message="+formula-like message",
            assigned_to="Alice",
            message_from="Alex",
            external_message_id="chat:message",
            added_at=added_at,
        )

    worksheet.append_row.assert_called_once_with(
        [
            "July 15, 2026 at 12:30 PM",
            "=SUM(A1:A2)",
            "July 17, 2026",
            "High",
            "Alice",
            "Alex",
            "+formula-like message",
            "chat:message",
        ],
        value_input_option=ValueInputOption.raw,
    )


def test_add_task_uses_configured_default_for_blank_assignee(settings):
    worksheet = Mock()

    with patch.object(sheets, "ensure_worksheet", return_value=worksheet):
        sheets.add_task(
            settings,
            task="Buy milk",
            due=None,
            priority="Medium",
            raw_message="buy milk",
            assigned_to="  ",
        )

    assert worksheet.append_row.call_args.args[0][4] == "Casey"


def test_add_task_once_appends_only_new_external_event(settings):
    worksheet = Mock()
    worksheet.get.return_value = [["dialpad:old"], ["dialpad:same-id"]]
    added_at = datetime(2026, 7, 15, 16, 30, 45, tzinfo=UTC)

    with patch.object(sheets, "ensure_worksheet", return_value=worksheet):
        appended = sheets.add_task_once(
            settings,
            task="Buy milk",
            due=datetime(2026, 7, 15, 19, 30, 45, tzinfo=UTC),
            priority="Medium",
            raw_message="buy milk",
            external_message_id="dialpad:new-id",
            added_at=added_at,
        )

    assert appended is True
    worksheet.get.assert_called_once_with("H2:H")
    worksheet.append_row.assert_called_once_with(
        [
            "July 15, 2026 at 12:30 PM",
            "Buy milk",
            "July 15, 2026 at 3:30 PM",
            "Medium",
            "Casey",
            "",
            "buy milk",
            "dialpad:new-id",
        ],
        value_input_option=ValueInputOption.raw,
    )


def test_add_task_once_rejects_duplicate_without_append(settings):
    worksheet = Mock()
    worksheet.get.return_value = [["dialpad:event-123"]]

    with patch.object(sheets, "ensure_worksheet", return_value=worksheet):
        appended = sheets.add_task_once(
            settings,
            task="Buy milk",
            due=None,
            priority="Medium",
            raw_message="buy milk",
            external_message_id="dialpad:event-123",
        )

    assert appended is False
    worksheet.append_row.assert_not_called()


def test_add_task_once_requires_namespaced_external_id(settings):
    with pytest.raises(ValueError, match="required"):
        sheets.add_task_once(
            settings,
            task="Buy milk",
            due=None,
            priority="Medium",
            raw_message="buy milk",
            external_message_id="  ",
        )
