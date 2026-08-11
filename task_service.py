"""Provider-neutral task processing shared by messaging channels."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import llm
import sheets
from config import TaskSettings


class TaskOutcome(StrEnum):
    """The durable result of processing one source message."""

    ADDED = "added"
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class SourceMessage:
    """A channel message with a provider-stable identity."""

    channel: str
    external_id: str
    sender_id: str
    text: str
    sender_name: str = ""


@dataclass(frozen=True)
class TaskResult:
    """A validated task and whether it was newly persisted."""

    outcome: TaskOutcome
    task: llm.ParsedTask


def process_task(settings: TaskSettings, message: SourceMessage) -> TaskResult:
    """Parse and idempotently persist one authorized source message.

    Channel adapters remain responsible for sender authorization and user-facing
    responses. Parsing and persistence errors intentionally propagate so each adapter
    can apply its own retry and response policy.
    """

    parsed = llm.parse_message(
        message.text,
        api_key=settings.groq_api_key,
        timezone=settings.timezone,
        model=settings.groq_model,
        default_assignee=settings.default_assignee,
    )
    channel = message.channel.strip()
    external_id = message.external_id.strip()
    if not channel or not external_id:
        raise ValueError("channel and external_id are required")

    added = sheets.add_task_once(
        settings,
        task=parsed.task,
        due=parsed.due_at,
        priority=parsed.priority,
        assigned_to=parsed.assignee,
        message_from=message.sender_name,
        raw_message=message.text,
        external_message_id=f"{channel}:{external_id}",
    )
    outcome = TaskOutcome.ADDED if added else TaskOutcome.DUPLICATE
    return TaskResult(outcome=outcome, task=parsed)
