from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import jwt
import pytest
from fastapi.testclient import TestClient

import llm
import task_service
import webhook
from config import DialpadSettings, TaskSettings
from dialpad import (
    MAX_WEBHOOK_BYTES,
    DialpadAPIError,
    DialpadDeliveryUnknownError,
    DialpadRateLimitError,
)
from state import SmsEventStore

WEBHOOK_SECRET = "dialpad-webhook-secret-at-least-32-characters"
BOT_NUMBER = "+14165550100"
SENDER_NUMBER = "+14165550200"


class RecordingClient:
    def __init__(self, outcomes: list[Exception | dict[str, Any]] | None = None) -> None:
        self.outcomes = list(outcomes or [{}])
        self.calls: list[tuple[str, str, str]] = []

    def send_sms(self, from_number: str, to_number: str, text: str) -> dict[str, Any]:
        self.calls.append((from_number, to_number, text))
        outcome = self.outcomes.pop(0) if self.outcomes else {}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def settings() -> TaskSettings:
    return TaskSettings(
        groq_api_key="groq-key",
        google_oauth_token_file=Path("credentials/authorized-user.json"),
        google_sheet_id="spreadsheet-id",
        timezone=ZoneInfo("America/Toronto"),
        groq_model="chosen-model",
        default_assignee="Casey",
    )


@pytest.fixture
def dialpad_settings(tmp_path) -> DialpadSettings:
    return DialpadSettings(
        api_key="dialpad-key",
        webhook_secret=WEBHOOK_SECRET,
        bot_number=BOT_NUMBER,
        target_id=321,
        allowed_phone_numbers=frozenset({SENDER_NUMBER}),
        admin_phone_numbers=frozenset({SENDER_NUMBER}),
        state_file=tmp_path / "events.sqlite3",
        api_base_url="https://dialpad.example/api/v2",
        contact_names={SENDER_NUMBER: "Alex"},
    )


@pytest.fixture
def store(dialpad_settings) -> SmsEventStore:
    return SmsEventStore(dialpad_settings.state_file)


def payload(**overrides: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": 9001,
        "direction": "inbound",
        "from_number": SENDER_NUMBER,
        "target": {"id": 321, "phone_number": BOT_NUMBER},
        "text": "File the report by Friday, urgent",
        "mms": False,
        "to_number": [BOT_NUMBER],
    }
    result.update(overrides)
    return result


def sign(event_payload: dict[str, Any], secret: str = WEBHOOK_SECRET) -> bytes:
    return jwt.encode(event_payload, secret, algorithm="HS256").encode()


def dependencies(settings, dialpad_settings, store, client=None) -> webhook.WorkerDependencies:
    return webhook.WorkerDependencies(
        settings,
        dialpad_settings,
        store,
        client or RecordingClient(),
    )


def test_health_and_valid_webhook_enqueue_once(settings, dialpad_settings, store):
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        first = client.post("/webhooks/dialpad/sms", content=sign(payload()))
        duplicate = client.post("/webhooks/dialpad/sms", content=sign(payload()))

    assert first.status_code == 204
    assert first.content == b""
    assert duplicate.status_code == 204
    event = store.get("9001")
    assert event is not None
    assert event.status == "pending"
    assert event.sender_number == SENDER_NUMBER
    assert event.target_number == BOT_NUMBER
    assert event.text == "File the report by Friday, urgent"


@pytest.mark.parametrize(
    "body",
    [b"not-a-jwt", sign(payload(), "a-different-webhook-secret-that-is-long-enough")],
)
def test_invalid_or_malformed_webhook_is_unauthorized(body, settings, dialpad_settings, store):
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app) as client:
        response = client.post("/webhooks/dialpad/sms", content=body)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid webhook event"}
    assert store.get("9001") is None


def test_oversized_webhook_is_rejected_before_verification(settings, dialpad_settings, store):
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app) as client:
        response = client.post(
            "/webhooks/dialpad/sms",
            content=b"x" * (MAX_WEBHOOK_BYTES + 1),
        )

    assert response.status_code == 413
    assert store.get("9001") is None


@pytest.mark.parametrize(
    "event_payload",
    [
        payload(direction="outbound"),
        payload(mms=True),
    ],
)
def test_signed_outbound_or_mms_event_is_acknowledged_and_ignored(
    event_payload, settings, dialpad_settings, store
):
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app) as client:
        response = client.post("/webhooks/dialpad/sms", content=sign(event_payload))

    assert response.status_code == 204
    assert store.get("9001") is None


@pytest.mark.parametrize(
    "event_payload",
    [
        payload(from_number="+14165550999"),
        payload(target={"id": 999, "phone_number": BOT_NUMBER}),
        payload(to_number=["+14165550999"]),
    ],
)
def test_unapproved_sender_or_target_is_acknowledged_without_work(
    event_payload, settings, dialpad_settings, store
):
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app) as client:
        response = client.post("/webhooks/dialpad/sms", content=sign(event_payload))

    assert response.status_code == 204
    assert store.get("9001") is None


def test_app_startup_recovers_interrupted_processing(settings, dialpad_settings, store):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Task", now=10)
    assert store.claim_next(now=10) is not None
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        RecordingClient(),
        start_worker=False,
    )

    with TestClient(app):
        recovered = store.get("9001")

    assert recovered is not None
    assert recovered.status == "retry"


@pytest.mark.parametrize(
    ("outcome", "expected_reply"),
    [
        (
            task_service.TaskOutcome.ADDED,
            "Added: File the report\n"
            "Message from: Alex\n"
            "Assigned to: Sarah | Priority: High (due July 17, 2026)",
        ),
        (
            task_service.TaskOutcome.DUPLICATE,
            "That message was already added.\nMessage from: Alex",
        ),
    ],
)
def test_process_one_persists_task_reply_then_completes(
    outcome, expected_reply, settings, dialpad_settings, store
):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Task", now=10)
    parsed = llm.ParsedTask(
        task="File the report",
        due_at=date(2026, 7, 17),
        priority="High",
        assignee="Sarah",
    )
    client = RecordingClient()
    deps = dependencies(settings, dialpad_settings, store, client)

    with patch.object(
        webhook.task_service,
        "process_task",
        return_value=task_service.TaskResult(outcome=outcome, task=parsed),
    ) as process:
        assert webhook.process_one(deps, now=10)

    process.assert_called_once_with(
        settings,
        task_service.SourceMessage(
            channel="dialpad",
            external_id="9001",
            sender_id=SENDER_NUMBER,
            text="Task",
            sender_name="Alex",
        ),
    )
    event = store.get("9001")
    assert event is not None
    assert event.status == "complete"
    assert event.reply_text == expected_reply
    assert client.calls == [(BOT_NUMBER, SENDER_NUMBER, expected_reply)]
    assert not webhook.process_one(deps, now=10)


def test_admin_command_authorizes_named_sender_immediately_without_task_write(
    settings, dialpad_settings, store
):
    new_sender = "+14165550300"
    sms_client = RecordingClient()
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        sms_client,
        start_worker=False,
    )

    with TestClient(app) as http_client:
        response = http_client.post(
            "/webhooks/dialpad/sms",
            content=sign(
                payload(
                    id=9001,
                    text=f"add {new_sender} to whitelist as Jane Smith",
                )
            ),
        )

    assert response.status_code == 204
    with patch.object(webhook.task_service, "process_task") as process:
        assert webhook.process_one(app.state.dependencies)

    process.assert_not_called()
    assert store.is_sender_authorized(new_sender)
    assert store.sender_name(new_sender) == "Jane Smith"
    command_event = store.get("9001")
    assert command_event is not None
    assert command_event.status == "complete"
    assert command_event.reply_text == "Added Jane Smith ending in 0300 to the whitelist."

    with TestClient(app) as http_client:
        response = http_client.post(
            "/webhooks/dialpad/sms",
            content=sign(
                payload(
                    id=9002,
                    from_number=new_sender,
                    text="File the report by Friday",
                )
            ),
        )

    assert response.status_code == 204
    parsed = llm.ParsedTask(
        task="File the report",
        due_at=None,
        priority="Medium",
        assignee="Casey",
    )
    with patch.object(
        webhook.task_service,
        "process_task",
        return_value=task_service.TaskResult(task_service.TaskOutcome.ADDED, parsed),
    ) as process:
        assert webhook.process_one(app.state.dependencies)

    process.assert_called_once_with(
        settings,
        task_service.SourceMessage(
            channel="dialpad",
            external_id="9002",
            sender_id=new_sender,
            text="File the report by Friday",
            sender_name="Jane Smith",
        ),
    )


def test_non_admin_whitelist_command_is_denied_without_task_write(
    settings, dialpad_settings, store
):
    non_admin = "+14165550300"
    settings_with_non_admin = replace(
        dialpad_settings,
        allowed_phone_numbers=frozenset({SENDER_NUMBER, non_admin}),
        contact_names={SENDER_NUMBER: "Alex", non_admin: "Jane"},
    )
    sms_client = RecordingClient()
    app = webhook.create_app(
        settings,
        settings_with_non_admin,
        store,
        sms_client,
        start_worker=False,
    )

    with TestClient(app) as http_client:
        response = http_client.post(
            "/webhooks/dialpad/sms",
            content=sign(
                payload(
                    id=9003,
                    from_number=non_admin,
                    text="add +14165550400 to whitelist as Pat",
                )
            ),
        )

    assert response.status_code == 204
    with patch.object(webhook.task_service, "process_task") as process:
        assert webhook.process_one(app.state.dependencies)

    process.assert_not_called()
    assert not store.is_sender_authorized("+14165550400")
    event = store.get("9003")
    assert event is not None
    assert event.reply_text == webhook.UNAUTHORIZED_ADMIN_REPLY
    assert sms_client.calls == [(BOT_NUMBER, non_admin, webhook.UNAUTHORIZED_ADMIN_REPLY)]


def test_invalid_admin_command_returns_usage_without_task_write(settings, dialpad_settings, store):
    sms_client = RecordingClient()
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        sms_client,
        start_worker=False,
    )
    assert store.enqueue("9004", SENDER_NUMBER, BOT_NUMBER, "add 4165550100 to whitelist", now=10)

    with patch.object(webhook.task_service, "process_task") as process:
        assert webhook.process_one(app.state.dependencies, now=10)

    process.assert_not_called()
    event = store.get("9004")
    assert event is not None
    assert event.reply_text == webhook.INVALID_WHITELIST_COMMAND_REPLY
    assert sms_client.calls == [
        (BOT_NUMBER, SENDER_NUMBER, webhook.INVALID_WHITELIST_COMMAND_REPLY)
    ]


def test_admin_command_reports_already_allowlisted_without_changing_name(
    settings, dialpad_settings, store
):
    sms_client = RecordingClient()
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        sms_client,
        start_worker=False,
    )
    assert store.enqueue(
        "9005",
        SENDER_NUMBER,
        BOT_NUMBER,
        f"add {SENDER_NUMBER} to whitelist as Replacement",
        now=10,
    )

    with patch.object(webhook.task_service, "process_task") as process:
        assert webhook.process_one(app.state.dependencies, now=10)

    process.assert_not_called()
    assert store.sender_name(SENDER_NUMBER) == "Alex"
    event = store.get("9005")
    assert event is not None
    assert event.reply_text == "Alex ending in 0200 is already on the whitelist."


def test_rate_limited_admin_reply_does_not_repeat_whitelist_change(
    settings, dialpad_settings, store
):
    new_sender = "+14165550300"
    sms_client = RecordingClient([DialpadRateLimitError("rate limited"), {}])
    app = webhook.create_app(
        settings,
        dialpad_settings,
        store,
        sms_client,
        start_worker=False,
    )
    assert store.enqueue(
        "9006",
        SENDER_NUMBER,
        BOT_NUMBER,
        f"add {new_sender} to whitelist as Jane",
        now=10,
    )

    with patch.object(
        store,
        "add_authorized_sender",
        wraps=store.add_authorized_sender,
    ) as add_sender:
        assert webhook.process_one(app.state.dependencies, now=10)
        assert store.is_sender_authorized(new_sender)
        retry = store.get("9006")
        assert retry is not None
        assert retry.status == "retry"
        assert retry.next_attempt_at == 70

        assert webhook.process_one(app.state.dependencies, now=70)

    add_sender.assert_called_once()
    complete = store.get("9006")
    assert complete is not None
    assert complete.status == "complete"
    assert len(sms_client.calls) == 2


def test_parse_error_sends_a_persisted_correction(settings, dialpad_settings, store):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Ambiguous", now=10)
    client = RecordingClient()
    deps = dependencies(settings, dialpad_settings, store, client)

    with patch.object(
        webhook.task_service,
        "process_task",
        side_effect=llm.TaskParseError("invalid"),
    ):
        assert webhook.process_one(deps, now=10)

    event = store.get("9001")
    assert event is not None
    assert event.status == "complete"
    assert event.reply_text == (
        "I couldn't turn that into a task. Try one clear action per message."
    )
    assert client.calls == [(BOT_NUMBER, SENDER_NUMBER, event.reply_text)]


def test_processing_errors_back_off_and_stop_after_three_attempts(
    settings, dialpad_settings, store
):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Task", now=10)
    deps = dependencies(settings, dialpad_settings, store)

    with patch.object(
        webhook.task_service,
        "process_task",
        side_effect=RuntimeError("temporary failure"),
    ) as process:
        assert webhook.process_one(deps, now=10)
        first_retry = store.get("9001")
        assert first_retry is not None
        assert first_retry.status == "retry"
        assert first_retry.next_attempt_at == 11

        assert webhook.process_one(deps, now=11)
        second_retry = store.get("9001")
        assert second_retry is not None
        assert second_retry.status == "retry"
        assert second_retry.next_attempt_at == 13

        assert webhook.process_one(deps, now=13)

    dead = store.get("9001")
    assert dead is not None
    assert dead.status == "dead"
    assert dead.attempts == 3
    assert process.call_count == 3


def test_rate_limit_retry_preserves_reply_and_does_not_repeat_task_work(
    settings, dialpad_settings, store
):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Task", now=10)
    parsed = llm.ParsedTask(
        task="File the report",
        due_at=None,
        priority="High",
        assignee="Casey",
    )
    client = RecordingClient([DialpadRateLimitError("rate limited"), {}])
    deps = dependencies(settings, dialpad_settings, store, client)

    with patch.object(
        webhook.task_service,
        "process_task",
        return_value=task_service.TaskResult(
            outcome=task_service.TaskOutcome.ADDED,
            task=parsed,
        ),
    ) as process:
        assert webhook.process_one(deps, now=10)
        retry = store.get("9001")
        assert retry is not None
        assert retry.status == "retry"
        assert retry.reply_text is not None
        assert retry.next_attempt_at == 70

        assert not webhook.process_one(deps, now=69)
        assert webhook.process_one(deps, now=70)

    complete = store.get("9001")
    assert complete is not None
    assert complete.status == "complete"
    assert complete.attempts == 2
    assert process.call_count == 1
    assert len(client.calls) == 2
    assert client.calls[0] == client.calls[1]


@pytest.mark.parametrize(
    "error",
    [
        DialpadAPIError("rejected"),
        DialpadDeliveryUnknownError("unknown"),
    ],
)
def test_non_retryable_or_delivery_unknown_send_is_marked_dead(
    error, settings, dialpad_settings, store
):
    assert store.enqueue("9001", SENDER_NUMBER, BOT_NUMBER, "Task", now=10)
    parsed = llm.ParsedTask(
        task="File the report",
        due_at=None,
        priority="High",
        assignee="Casey",
    )
    deps = dependencies(settings, dialpad_settings, store, RecordingClient([error]))

    with patch.object(
        webhook.task_service,
        "process_task",
        return_value=task_service.TaskResult(
            outcome=task_service.TaskOutcome.ADDED,
            task=parsed,
        ),
    ):
        assert webhook.process_one(deps, now=10)

    event = store.get("9001")
    assert event is not None
    assert event.status == "dead"
    assert event.reply_text is not None


def test_sheet_written_reply_resumes_before_new_task_work(settings, dialpad_settings, store):
    assert store.enqueue("first", SENDER_NUMBER, BOT_NUMBER, "First", now=10)
    assert store.enqueue("second", SENDER_NUMBER, BOT_NUMBER, "Second", now=11)
    assert store.claim_next(now=10) is not None
    store.mark_sheet_written("first", "Persisted reply", now=10)
    client = RecordingClient()
    deps = dependencies(settings, dialpad_settings, store, client)

    with patch.object(webhook.task_service, "process_task") as process:
        assert webhook.process_one(deps, now=11)

    process.assert_not_called()
    assert store.get("first").status == "complete"
    assert store.get("second").status == "pending"
    assert client.calls == [(BOT_NUMBER, SENDER_NUMBER, "Persisted reply")]
