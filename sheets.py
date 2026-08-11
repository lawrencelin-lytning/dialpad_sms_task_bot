import os
from datetime import date, datetime, tzinfo
from pathlib import Path
from tempfile import NamedTemporaryFile

import gspread
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from gspread.http_client import BackOffHTTPClient
from gspread.utils import ValueInputOption

from config import TaskSettings

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
]

LEGACY_HEADERS = ["Date Added", "Task", "Category", "Due Date", "Priority", "Raw Message"]
PREVIOUS_HEADERS = [*LEGACY_HEADERS, "Source", "External Message ID"]
PRE_MESSAGE_FROM_HEADERS = [
    "Date Added",
    "Task",
    "Due",
    "Priority",
    "Assigned To",
    "Raw Message",
    "External Message ID",
]
HEADERS = [
    "Date Added",
    "Task",
    "Due",
    "Priority",
    "Assigned To",
    "Message From",
    "Raw Message",
    "External Message ID",
]


class WorksheetSchemaError(RuntimeError):
    """Raised when the target worksheet does not have the expected columns."""


class GoogleAuthorizationError(RuntimeError):
    """Raised when the stored Google user authorization cannot be used."""


def save_authorized_user_credentials(credentials: Credentials, path: Path) -> None:
    """Store OAuth credentials atomically with owner-only permissions."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(credentials.to_json())
        os.replace(temporary_path, path)
        path.chmod(0o600)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _credentials(settings: TaskSettings) -> Credentials:
    token_file = settings.google_oauth_token_file
    if not token_file.is_file():
        raise GoogleAuthorizationError("Google authorization is missing; run authorize_google.py")

    try:
        credentials = Credentials.from_authorized_user_file(str(token_file), scopes=SCOPES)
    except (OSError, ValueError) as exc:
        raise GoogleAuthorizationError(
            "Google authorization is unreadable; run authorize_google.py again"
        ) from exc

    if credentials.expired:
        if not credentials.refresh_token:
            raise GoogleAuthorizationError(
                "Google authorization cannot be refreshed; run authorize_google.py again"
            )
        try:
            credentials.refresh(Request())
        except GoogleAuthError as exc:
            raise GoogleAuthorizationError(
                "Google authorization refresh failed; run authorize_google.py again"
            ) from exc
        save_authorized_user_credentials(credentials, token_file)

    if not credentials.valid:
        raise GoogleAuthorizationError(
            "Google authorization is invalid; run authorize_google.py again"
        )
    return credentials


def _client(settings: TaskSettings) -> gspread.Client:
    credentials = _credentials(settings)
    return gspread.authorize(credentials, http_client=BackOffHTTPClient)


def _worksheet(settings: TaskSettings) -> gspread.Worksheet:
    spreadsheet = _client(settings).open_by_key(settings.google_sheet_id)
    return spreadsheet.sheet1


def _is_completely_empty(values: list[list[str]]) -> bool:
    return not values or all(not row for row in values)


def _format_date(value: date) -> str:
    return f"{value.strftime('%B')} {value.day}, {value.year}"


def _format_datetime(value: datetime, timezone: tzinfo) -> str:
    value = value.replace(tzinfo=timezone) if value.tzinfo is None else value.astimezone(timezone)
    time_text = value.strftime("%I:%M %p").lstrip("0")
    return f"{_format_date(value.date())} at {time_text}"


def format_due(value: date | datetime | None, timezone: tzinfo) -> str:
    """Format a parsed due value for both the worksheet and user confirmations."""

    if value is None:
        return ""
    if isinstance(value, datetime):
        return _format_datetime(value, timezone)
    return _format_date(value)


def _format_legacy_value(value: str, timezone: tzinfo) -> str:
    """Convert a stored ISO date/datetime while preserving other legacy text."""

    value = value.strip()
    if not value:
        return ""

    try:
        if len(value) == 10:
            return _format_date(date.fromisoformat(value))
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return _format_datetime(parsed, timezone)


def _cell(row: list[str], index: int) -> str:
    return row[index] if index < len(row) else ""


def _namespace_legacy_external_id(source: str, external_id: str) -> str:
    source = source.strip()
    external_id = external_id.strip()
    if not source or not external_id:
        return external_id
    prefix = f"{source}:"
    return external_id if external_id.startswith(prefix) else f"{prefix}{external_id}"


def _migrate_rows(
    values: list[list[str]],
    *,
    timezone: tzinfo,
    has_external_id: bool,
    default_assignee: str,
) -> list[list[str]]:
    migrated = [HEADERS]
    for row in values[1:]:
        if not any(cell.strip() for cell in row):
            migrated.append([""] * 8)
            continue
        migrated.append(
            [
                _format_legacy_value(_cell(row, 0), timezone),
                _cell(row, 1),
                _format_legacy_value(_cell(row, 3), timezone),
                _cell(row, 4),
                default_assignee,
                "",
                _cell(row, 5),
                (
                    _namespace_legacy_external_id(_cell(row, 6), _cell(row, 7))
                    if has_external_id
                    else ""
                ),
            ]
        )
    return migrated


def _add_message_from_column(values: list[list[str]]) -> list[list[str]]:
    migrated = [HEADERS]
    for row in values[1:]:
        if not any(cell.strip() for cell in row):
            migrated.append([""] * len(HEADERS))
            continue
        migrated.append(
            [
                _cell(row, 0),
                _cell(row, 1),
                _cell(row, 2),
                _cell(row, 3),
                _cell(row, 4),
                "",
                _cell(row, 5),
                _cell(row, 6),
            ]
        )
    return migrated


def inspect_worksheet(settings: TaskSettings) -> str:
    """Return the worksheet schema state without changing the worksheet."""
    worksheet = _worksheet(settings)
    values = worksheet.get_all_values()

    if _is_completely_empty(values):
        return "empty"
    if values[0] == HEADERS:
        return "ready"
    if values[0] in (PRE_MESSAGE_FROM_HEADERS, PREVIOUS_HEADERS, LEGACY_HEADERS):
        return "legacy"

    raise WorksheetSchemaError(
        f"Worksheet row 1 does not match the expected headers: {', '.join(HEADERS)}"
    )


def ensure_worksheet(settings: TaskSettings) -> gspread.Worksheet:
    """Initialize a completely empty worksheet or validate its existing schema."""
    worksheet = _worksheet(settings)
    values = worksheet.get_all_values()

    if _is_completely_empty(values):
        worksheet.update(
            values=[HEADERS],
            range_name="A1:H1",
            value_input_option=ValueInputOption.raw,
        )
        return worksheet
    if values[0] == HEADERS:
        return worksheet
    if values[0] in (PRE_MESSAGE_FROM_HEADERS, PREVIOUS_HEADERS, LEGACY_HEADERS):
        if values[0] == PRE_MESSAGE_FROM_HEADERS:
            migrated = _add_message_from_column(values)
        else:
            migrated = _migrate_rows(
                values,
                timezone=settings.timezone,
                has_external_id=values[0] == PREVIOUS_HEADERS,
                default_assignee=settings.default_assignee,
            )
        worksheet.update(
            values=migrated,
            range_name=f"A1:H{len(migrated)}",
            value_input_option=ValueInputOption.raw,
        )
        return worksheet

    raise WorksheetSchemaError(
        f"Worksheet row 1 does not match the expected headers: {', '.join(HEADERS)}"
    )


def add_task(
    settings: TaskSettings,
    *,
    task: str,
    due: date | datetime | None,
    priority: str,
    raw_message: str,
    assigned_to: str = "",
    message_from: str = "",
    external_message_id: str = "",
    added_at: datetime | None = None,
) -> None:
    worksheet = ensure_worksheet(settings)
    timezone: tzinfo = settings.timezone

    if added_at is None:
        added_at = datetime.now(timezone)
    elif added_at.tzinfo is None:
        added_at = added_at.replace(tzinfo=timezone)
    else:
        added_at = added_at.astimezone(timezone)

    worksheet.append_row(
        [
            _format_datetime(added_at, timezone),
            task,
            format_due(due, timezone),
            priority,
            assigned_to.strip() or settings.default_assignee,
            message_from.strip(),
            raw_message,
            external_message_id,
        ],
        value_input_option=ValueInputOption.raw,
    )


def add_task_once(
    settings: TaskSettings,
    *,
    task: str,
    due: date | datetime | None,
    priority: str,
    raw_message: str,
    assigned_to: str = "",
    message_from: str = "",
    external_message_id: str,
    added_at: datetime | None = None,
) -> bool:
    """Append one task unless its caller-namespaced external ID already exists."""

    external_message_id = external_message_id.strip()
    if not external_message_id:
        raise ValueError("external_message_id is required for idempotent writes")

    worksheet = ensure_worksheet(settings)
    existing_rows = worksheet.get("H2:H")
    existing_ids = {row[0] for row in existing_rows if row and row[0]}
    if external_message_id in existing_ids:
        return False

    timezone: tzinfo = settings.timezone
    if added_at is None:
        added_at = datetime.now(timezone)
    elif added_at.tzinfo is None:
        added_at = added_at.replace(tzinfo=timezone)
    else:
        added_at = added_at.astimezone(timezone)

    worksheet.append_row(
        [
            _format_datetime(added_at, timezone),
            task,
            format_due(due, timezone),
            priority,
            assigned_to.strip() or settings.default_assignee,
            message_from.strip(),
            raw_message,
            external_message_id,
        ],
        value_input_option=ValueInputOption.raw,
    )
    return True
