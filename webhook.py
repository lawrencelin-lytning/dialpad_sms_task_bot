"""Dialpad SMS webhook and durable single-process task worker."""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

import admin_commands
import llm
import sheets
import task_service
from config import (
    ConfigError,
    DialpadSettings,
    TaskSettings,
    load_dialpad_settings,
    load_task_settings,
)
from dialpad import (
    MAX_WEBHOOK_BYTES,
    DialpadAPIError,
    DialpadClient,
    DialpadDeliveryUnknownError,
    DialpadRateLimitError,
    InvalidSMSEventError,
    InvalidSMSPayloadError,
    InvalidSMSSignatureError,
    NonInboundSMSEventError,
    UnsupportedMMSEventError,
    verify_sms_event,
)
from state import SmsEvent, SmsEventStore

logger = logging.getLogger(__name__)
webhook_logger = logging.getLogger("uvicorn.error")

MAX_PROCESSING_ATTEMPTS = 3
RATE_LIMIT_RETRY_SECONDS = 60.0
WORKER_POLL_SECONDS = 1.0
INVALID_WHITELIST_COMMAND_REPLY = "Use: add +14165550123 to whitelist as Name"
UNAUTHORIZED_ADMIN_REPLY = "You are not authorized to change the whitelist."


class SmsSender(Protocol):
    """The outbound operation used by the worker."""

    def send_sms(self, from_number: str, to_number: str, text: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class WorkerDependencies:
    """Dependencies shared by the HTTP adapter and its one worker."""

    settings: TaskSettings
    dialpad_settings: DialpadSettings
    store: SmsEventStore
    client: SmsSender


class _RequestTooLargeError(ValueError):
    """Raised after reading at most one byte beyond the webhook body limit."""


async def _read_limited_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            # A malformed Content-Length is handled by the ASGI server. If it reaches
            # the app, enforce the actual streamed size below.
            pass
        else:
            if declared_size > MAX_WEBHOOK_BYTES:
                raise _RequestTooLargeError

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_WEBHOOK_BYTES:
            raise _RequestTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


def _success_reply(
    result: task_service.TaskResult,
    settings: TaskSettings,
    *,
    message_from: str,
) -> str:
    if result.outcome is task_service.TaskOutcome.DUPLICATE:
        return f"That message was already added.\nMessage from: {message_from}"

    task = result.task
    due_text = sheets.format_due(task.due_at, settings.timezone)
    due = f" (due {due_text})" if due_text else ""
    return (
        f"Added: {task.task}\n"
        f"Message from: {message_from}\n"
        f"Assigned to: {task.assignee} | Priority: {task.priority}{due}"
    )


def _retry_or_stop(
    dependencies: WorkerDependencies,
    event: SmsEvent,
    *,
    delay: float,
    now: float | None,
) -> None:
    if event.attempts >= MAX_PROCESSING_ATTEMPTS:
        dependencies.store.mark_dead(event.event_id, now=now)
        return
    dependencies.store.mark_retry(event.event_id, delay=delay, now=now)


def _admin_command_reply(
    dependencies: WorkerDependencies,
    event: SmsEvent,
    *,
    now: float | None,
) -> str | None:
    """Apply one authorized command, or return ``None`` for an ordinary task."""

    try:
        command = admin_commands.parse_admin_command(event.text)
    except admin_commands.InvalidAdminCommandError:
        if event.sender_number not in dependencies.dialpad_settings.admin_phone_numbers:
            return UNAUTHORIZED_ADMIN_REPLY
        return INVALID_WHITELIST_COMMAND_REPLY

    if command is None:
        return None
    if event.sender_number not in dependencies.dialpad_settings.admin_phone_numbers:
        return UNAUTHORIZED_ADMIN_REPLY

    added = dependencies.store.add_authorized_sender(
        command.phone_number,
        command.display_name,
        added_by=event.sender_number,
        now=now,
    )
    suffix = command.phone_number[-4:]
    if added:
        return f"Added {command.display_name} ending in {suffix} to the whitelist."

    existing_name = dependencies.store.sender_name(command.phone_number) or command.display_name
    return f"{existing_name} ending in {suffix} is already on the whitelist."


def _send_persisted_reply(
    dependencies: WorkerDependencies,
    event: SmsEvent,
    *,
    now: float | None,
) -> None:
    reply_text = event.reply_text
    if reply_text is None:
        raise RuntimeError("A sheet-written SMS event must have a persisted reply")

    try:
        dependencies.client.send_sms(
            dependencies.dialpad_settings.bot_number,
            event.sender_number,
            reply_text,
        )
    except DialpadRateLimitError:
        _retry_or_stop(
            dependencies,
            event,
            delay=RATE_LIMIT_RETRY_SECONDS,
            now=now,
        )
    except (DialpadAPIError, DialpadDeliveryUnknownError, ValueError):
        # A delivery-unknown request may already have created the SMS. Stopping is
        # safer than a blind retry that could send the user duplicate confirmations.
        dependencies.store.mark_dead(event.event_id, now=now)
    else:
        dependencies.store.mark_complete(event.event_id, now=now)


def process_one(
    dependencies: WorkerDependencies,
    *,
    now: float | None = None,
) -> bool:
    """Process or resume one event, returning whether work was available.

    This function is synchronous and deterministic when ``now`` is supplied. It is
    intentionally public so state transitions can be tested without a live server.
    """

    waiting_reply = dependencies.store.next_sheet_written()
    if waiting_reply is not None:
        _send_persisted_reply(dependencies, waiting_reply, now=now)
        return True

    event = dependencies.store.claim_next(now=now)
    if event is None:
        return False

    # A rate-limited reply is reclaimed in ``processing`` with its text intact.
    # Move it back through the durable send checkpoint without rerunning the model.
    if event.reply_text is not None:
        dependencies.store.mark_sheet_written(event.event_id, event.reply_text, now=now)
        persisted = dependencies.store.get(event.event_id)
        assert persisted is not None
        _send_persisted_reply(dependencies, persisted, now=now)
        return True

    try:
        reply_text = _admin_command_reply(dependencies, event, now=now)
        if reply_text is None:
            message_from = dependencies.store.sender_name(event.sender_number)
            if message_from is None:
                message_from = dependencies.dialpad_settings.contact_name(event.sender_number)
            source_message = task_service.SourceMessage(
                channel="dialpad",
                external_id=event.event_id,
                sender_id=event.sender_number,
                text=event.text,
                sender_name=message_from,
            )
            result = task_service.process_task(dependencies.settings, source_message)
            reply_text = _success_reply(
                result,
                dependencies.settings,
                message_from=message_from,
            )
    except llm.TaskParseError:
        reply_text = "I couldn't turn that into a task. Try one clear action per message."
    except Exception:
        delay = float(2 ** (event.attempts - 1))
        _retry_or_stop(dependencies, event, delay=delay, now=now)
        return True
    dependencies.store.mark_sheet_written(event.event_id, reply_text, now=now)
    persisted = dependencies.store.get(event.event_id)
    assert persisted is not None
    _send_persisted_reply(dependencies, persisted, now=now)
    return True


def _worker_loop(
    dependencies: WorkerDependencies,
    stop_event: threading.Event,
    *,
    poll_seconds: float = WORKER_POLL_SECONDS,
) -> None:
    while not stop_event.is_set():
        try:
            did_work = process_one(dependencies)
        except Exception:
            # Never log the event content, phone numbers, webhook token, or API key.
            logger.exception("Dialpad worker iteration failed")
            did_work = False
        if not did_work:
            stop_event.wait(poll_seconds)


def create_app(
    settings: TaskSettings,
    dialpad_settings: DialpadSettings,
    store: SmsEventStore,
    client: SmsSender,
    *,
    start_worker: bool = True,
) -> FastAPI:
    """Build the Dialpad webhook app around explicit, testable dependencies."""

    store.sync_configured_senders(
        dialpad_settings.allowed_phone_numbers,
        dialpad_settings.contact_names,
    )
    dependencies = WorkerDependencies(settings, dialpad_settings, store, client)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        store.recover_processing()
        stop_event = threading.Event()
        worker: threading.Thread | None = None
        if start_worker:
            worker = threading.Thread(
                target=_worker_loop,
                args=(dependencies, stop_event),
                name="dialpad_task_worker",
                daemon=True,
            )
            worker.start()
        try:
            yield
        finally:
            stop_event.set()
            if worker is not None:
                worker.join(timeout=5.0)

    app = FastAPI(lifespan=lifespan)
    app.state.dependencies = dependencies

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/dialpad/sms")
    async def dialpad_sms(request: Request) -> Response:
        try:
            raw_body = await _read_limited_body(request)
        except _RequestTooLargeError:
            webhook_logger.warning("Dialpad webhook rejected: request too large")
            return JSONResponse({"detail": "Request body too large"}, status_code=413)

        try:
            event = verify_sms_event(raw_body, dialpad_settings.webhook_secret)
        except NonInboundSMSEventError:
            webhook_logger.info("Dialpad webhook ignored: non-inbound event")
            return Response(status_code=204)
        except UnsupportedMMSEventError:
            webhook_logger.info("Dialpad webhook ignored: MMS event")
            return Response(status_code=204)
        except InvalidSMSPayloadError as exc:
            fields = ", ".join(exc.fields) if exc.fields else "unknown fields"
            webhook_logger.warning("Dialpad webhook rejected: invalid payload fields (%s)", fields)
            return JSONResponse({"detail": "Invalid webhook event"}, status_code=401)
        except InvalidSMSSignatureError:
            webhook_logger.warning("Dialpad webhook rejected: invalid signature or JWT envelope")
            return JSONResponse({"detail": "Invalid webhook event"}, status_code=401)
        except InvalidSMSEventError:
            webhook_logger.warning("Dialpad webhook rejected: invalid event")
            return JSONResponse({"detail": "Invalid webhook event"}, status_code=401)

        if event.target.id != dialpad_settings.target_id:
            webhook_logger.info("Dialpad webhook ignored: target ID mismatch")
            return Response(status_code=204)
        if dialpad_settings.bot_number not in event.to_number:
            webhook_logger.info("Dialpad webhook ignored: recipient number mismatch")
            return Response(status_code=204)
        if not store.is_sender_authorized(event.from_number):
            webhook_logger.info("Dialpad webhook ignored: sender not allowed")
            return Response(status_code=204)

        inserted = store.enqueue(
            str(event.id),
            event.from_number,
            dialpad_settings.bot_number,
            event.text,
        )
        disposition = "enqueued" if inserted else "duplicate"
        webhook_logger.info("Dialpad webhook %s (event ID %s)", disposition, event.id)
        return Response(status_code=204)

    return app


def main() -> None:
    try:
        settings = load_task_settings()
        dialpad_settings = load_dialpad_settings()
    except ConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(2) from exc

    try:
        sheets.ensure_worksheet(settings)
    except Exception as exc:
        logger.error("Google Sheet startup check failed (%s)", type(exc).__name__)
        raise SystemExit(1) from exc

    store = SmsEventStore(dialpad_settings.state_file)
    with DialpadClient(
        api_key=dialpad_settings.api_key,
        base_url=dialpad_settings.api_base_url,
    ) as client:
        app = create_app(settings, dialpad_settings, store, client)
        uvicorn.run(app, host="127.0.0.1", port=8000, workers=1, access_log=False)


if __name__ == "__main__":
    main()
