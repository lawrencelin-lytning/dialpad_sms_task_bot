from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import llm
import task_service
from config import TaskSettings


@pytest.fixture
def settings():
    return TaskSettings(
        groq_api_key="groq-key",
        google_oauth_token_file=Path("credentials/authorized-user.json"),
        google_sheet_id="spreadsheet-id",
        timezone=ZoneInfo("America/Toronto"),
        groq_model="chosen-model",
        default_assignee="Casey",
    )


@pytest.fixture
def source_message():
    return task_service.SourceMessage(
        channel="dialpad",
        external_id="message-123",
        sender_id="+14165550123",
        text="File the report by Friday, urgent",
        sender_name="Alex",
    )


@pytest.mark.parametrize(
    ("was_added", "expected_outcome"),
    [
        (True, task_service.TaskOutcome.ADDED),
        (False, task_service.TaskOutcome.DUPLICATE),
    ],
)
def test_process_task_parses_and_idempotently_writes(
    settings, source_message, was_added, expected_outcome
):
    parsed = llm.ParsedTask(
        task="File the report",
        due_at=datetime(2026, 7, 17, 15, 0, tzinfo=settings.timezone),
        priority="High",
        assignee="Sarah",
    )

    with (
        patch.object(task_service.llm, "parse_message", return_value=parsed) as parse,
        patch.object(
            task_service.sheets,
            "add_task_once",
            return_value=was_added,
            create=True,
        ) as add,
    ):
        result = task_service.process_task(settings, source_message)

    parse.assert_called_once_with(
        source_message.text,
        api_key="groq-key",
        timezone=settings.timezone,
        model="chosen-model",
        default_assignee="Casey",
    )
    add.assert_called_once_with(
        settings,
        task="File the report",
        due=parsed.due_at,
        priority="High",
        assigned_to="Sarah",
        message_from="Alex",
        raw_message=source_message.text,
        external_message_id="dialpad:message-123",
    )
    assert result == task_service.TaskResult(outcome=expected_outcome, task=parsed)


def test_process_task_does_not_write_when_parsing_fails(settings, source_message):
    with (
        patch.object(
            task_service.llm,
            "parse_message",
            side_effect=llm.TaskParseError("invalid task"),
        ),
        patch.object(task_service.sheets, "add_task_once", create=True) as add,
        pytest.raises(llm.TaskParseError, match="invalid task"),
    ):
        task_service.process_task(settings, source_message)

    add.assert_not_called()


@pytest.mark.parametrize(
    "source_message",
    [
        task_service.SourceMessage("", "message-123", "sender", "Task"),
        task_service.SourceMessage("dialpad", "", "sender", "Task"),
    ],
)
def test_process_task_requires_stable_channel_identity(settings, source_message):
    parsed = llm.ParsedTask(
        task="Task",
        due_at=None,
        priority="Medium",
        assignee="Casey",
    )

    with (
        patch.object(task_service.llm, "parse_message", return_value=parsed),
        patch.object(task_service.sheets, "add_task_once") as add,
        pytest.raises(ValueError, match="channel and external_id"),
    ):
        task_service.process_task(settings, source_message)

    add.assert_not_called()
