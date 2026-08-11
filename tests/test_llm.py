from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

import llm


def tool_response(arguments: str, *, name: str = "record_task") -> SimpleNamespace:
    call = SimpleNamespace(
        function=SimpleNamespace(name=name, arguments=arguments),
    )
    message = SimpleNamespace(tool_calls=[call])
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def client_returning(*responses):
    client = Mock()
    client.chat.completions.create.side_effect = responses
    return client


def test_parse_message_returns_validated_task_and_uses_model_timezone_prompt():
    client = client_returning(
        tool_response(
            '{"task":"  Email Sarah  ","due_at":"2026-07-17",'
            '"priority":"High","assignee":" Sarah "}'
        )
    )
    timezone = ZoneInfo("America/Toronto")

    with patch.object(llm, "datetime", wraps=datetime) as mocked_datetime:
        mocked_datetime.now.return_value = datetime(2026, 7, 15, 9, 30)
        parsed = llm.parse_message(
            "  Email Sarah the report by Friday  ",
            api_key="unused-key",
            timezone=timezone,
            model="chosen-model",
            default_assignee="Casey",
            client=client,
        )

    assert parsed == llm.ParsedTask(
        task="Email Sarah",
        due_at=date(2026, 7, 17),
        priority="High",
        assignee="Sarah",
    )
    create = client.chat.completions.create
    create.assert_called_once()
    request = create.call_args.kwargs
    assert request["model"] == "chosen-model"
    assert request["temperature"] == 0
    assert request["tools"] == [llm.EXTRACT_TOOL]
    assert request["tool_choice"] == {
        "type": "function",
        "function": {"name": "record_task"},
    }
    assert request["messages"][1] == {
        "role": "user",
        "content": "Email Sarah the report by Friday",
    }
    system_prompt = request["messages"][0]["content"]
    assert "current local date and time is 2026-07-15T09:30:00" in system_prompt
    assert "timezone America/Toronto" in system_prompt
    assert "If any person's name is listed anywhere" in system_prompt
    assert "Only when no person's name is listed, set assignee to Casey" in system_prompt


def test_parse_message_preserves_relative_deadline_time_in_configured_timezone():
    client = client_returning(
        tool_response(
            '{"task":"Check the deployment","due_at":"2026-08-03T15:30:00-04:00",'
            '"priority":"Medium","assignee":"Casey"}'
        )
    )
    timezone = ZoneInfo("America/Toronto")

    with patch.object(llm, "datetime", wraps=datetime) as mocked_datetime:
        mocked_datetime.now.return_value = datetime(
            2026,
            8,
            3,
            12,
            30,
            tzinfo=timezone,
        )
        parsed = llm.parse_message(
            "Check the deployment in three hours",
            api_key="unused-key",
            timezone=timezone,
            client=client,
        )

    assert parsed.due_at == datetime(2026, 8, 3, 15, 30, tzinfo=timezone)
    assert parsed.assignee == "Casey"
    system_prompt = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert "2026-08-03T12:30:00-04:00" in system_prompt
    assert "Resolve relative deadlines" in system_prompt


@pytest.mark.parametrize("relative_phrase", ["in 3 hours", "in three hours"])
def test_parse_message_locally_fills_explicit_relative_hours_when_model_omits_due_at(
    relative_phrase,
):
    client = client_returning(
        tool_response(
            '{"task":"Check the deployment","due_at":"","priority":"Medium","assignee":"Casey"}'
        )
    )
    timezone = ZoneInfo("America/Toronto")

    with patch.object(llm, "datetime", wraps=datetime) as mocked_datetime:
        mocked_datetime.now.return_value = datetime(
            2026,
            8,
            3,
            12,
            30,
            tzinfo=timezone,
        )
        parsed = llm.parse_message(
            f"Check the deployment {relative_phrase}",
            api_key="unused-key",
            timezone=timezone,
            client=client,
        )

    assert parsed.due_at == datetime(2026, 8, 3, 15, 30, tzinfo=timezone)


def test_parse_message_retries_invalid_json_then_succeeds():
    client = client_returning(
        tool_response("not-json"),
        tool_response('{"task":"Buy milk","due_at":"","priority":"Medium","assignee":"Casey"}'),
    )

    parsed = llm.parse_message(
        "Buy milk",
        api_key="unused-key",
        timezone=ZoneInfo("UTC"),
        client=client,
    )

    assert parsed.task == "Buy milk"
    assert parsed.due_at is None
    assert parsed.assignee == "Casey"
    assert client.chat.completions.create.call_count == 2


def test_parse_message_raises_after_two_invalid_schema_responses():
    client = client_returning(
        tool_response(
            '{"task":"Buy milk","due_at":"2026-07-15","priority":"Urgent","assignee":"Casey"}'
        ),
        tool_response('{"task":"","due_at":"not-a-date","priority":"Low","assignee":"Casey"}'),
    )

    with pytest.raises(llm.TaskParseError, match="invalid task fields"):
        llm.parse_message(
            "Buy milk",
            api_key="unused-key",
            timezone=ZoneInfo("UTC"),
            client=client,
        )

    assert client.chat.completions.create.call_count == 2


def test_parse_message_rejects_timed_deadline_without_timezone():
    response = tool_response(
        '{"task":"Call Sam","due_at":"2026-08-03T15:30:00","priority":"Medium","assignee":"Sam"}'
    )
    client = client_returning(response, response)

    with pytest.raises(llm.TaskParseError, match="invalid task fields"):
        llm.parse_message(
            "Call Sam in three hours",
            api_key="unused-key",
            timezone=ZoneInfo("America/Toronto"),
            client=client,
        )


def test_extract_task_rejects_removed_category_field():
    response = tool_response(
        '{"task":"Buy milk","category":"Shopping","due_at":"","priority":"Low","assignee":"Casey"}'
    )

    with pytest.raises(llm.TaskParseError, match="invalid task fields"):
        llm._extract_task(response)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("   ", "cannot be empty"),
        ("x" * (llm.MAX_MESSAGE_LENGTH + 1), "too long"),
    ],
)
def test_parse_message_rejects_blank_or_too_long_input_before_api_call(text, error):
    client = Mock()

    with pytest.raises(llm.TaskParseError, match=error):
        llm.parse_message(
            text,
            api_key="unused-key",
            timezone=ZoneInfo("UTC"),
            client=client,
        )

    client.chat.completions.create.assert_not_called()


def test_extract_task_rejects_missing_record_task_call():
    response = tool_response("{}", name="some_other_tool")

    with pytest.raises(llm.TaskParseError, match="did not return"):
        llm._extract_task(response)
