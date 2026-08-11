"""Read-only connectivity diagnostics for the Dialpad task bot."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from groq import Groq

import sheets
from config import (
    ConfigError,
    DialpadSettings,
    TaskSettings,
    load_dialpad_settings,
    load_task_settings,
)

TASK_CONFIG_FIELD_NAMES = (
    "GROQ_API_KEY",
    "GOOGLE_OAUTH_TOKEN_FILE",
    "GOOGLE_SHEET_ID",
    "TIMEZONE",
    "GROQ_MODEL",
)
DIALPAD_CONFIG_FIELD_NAMES = (
    "DIALPAD_API_KEY",
    "DIALPAD_WEBHOOK_SECRET",
    "DIALPAD_BOT_NUMBER",
    "DIALPAD_TARGET_ID",
    "ALLOWED_PHONE_NUMBERS",
    "DIALPAD_ADMIN_PHONE_NUMBERS",
    "DIALPAD_CONTACTS",
    "DIALPAD_STATE_FILE",
    "DIALPAD_API_BASE_URL",
)


@dataclass(frozen=True)
class CheckResult:
    """The safe, user-facing outcome of one diagnostic check."""

    name: str
    passed: bool
    detail: str

    def render(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return f"{status} {self.name}: {self.detail}"


TaskSettingsLoader = Callable[[], TaskSettings]
DialpadSettingsLoader = Callable[[], DialpadSettings]
GroqFactory = Callable[..., Any]
WorksheetInspector = Callable[[TaskSettings], str]


def _configuration_failure(
    check_name: str,
    exc: Exception,
    field_names: tuple[str, ...],
) -> CheckResult:
    """Describe a configuration failure without echoing configuration values."""

    if isinstance(exc, ConfigError):
        mentioned_fields = [name for name in field_names if name in str(exc)]
        detail = (
            "invalid settings: " + ", ".join(mentioned_fields)
            if mentioned_fields
            else "settings are invalid"
        )
    else:
        detail = f"validation failed ({type(exc).__name__})"
    return CheckResult(check_name, False, detail)


def check_task_configuration(
    loader: TaskSettingsLoader | None = None,
) -> tuple[CheckResult, TaskSettings | None]:
    """Validate task-processing settings without exposing their values."""

    if loader is None:
        loader = load_task_settings

    try:
        settings = loader()
    except Exception as exc:
        return (
            _configuration_failure(
                "Task configuration",
                exc,
                TASK_CONFIG_FIELD_NAMES,
            ),
            None,
        )

    return CheckResult("Task configuration", True, "settings are valid"), settings


def check_dialpad_configuration(
    loader: DialpadSettingsLoader | None = None,
) -> tuple[CheckResult, DialpadSettings | None]:
    """Validate Dialpad webhook settings without making an API request."""

    if loader is None:
        loader = load_dialpad_settings

    try:
        settings = loader()
    except Exception as exc:
        return (
            _configuration_failure(
                "Dialpad configuration",
                exc,
                DIALPAD_CONFIG_FIELD_NAMES,
            ),
            None,
        )

    return CheckResult("Dialpad configuration", True, "settings are valid"), settings


def check_groq(
    settings: TaskSettings,
    client_factory: GroqFactory | None = None,
) -> CheckResult:
    """Verify Groq authentication and availability of the configured model."""

    if client_factory is None:
        client_factory = Groq

    client: Any | None = None
    try:
        client = client_factory(
            api_key=settings.groq_api_key,
            timeout=15.0,
            max_retries=1,
        )
        response = client.models.list()
        model_ids = {
            model_id
            for model in response.data
            if (model_id := getattr(model, "id", None)) is not None
        }
    except Exception as exc:
        return CheckResult(
            "Groq",
            False,
            f"model listing failed ({type(exc).__name__})",
        )
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            with suppress(Exception):
                close()

    if settings.groq_model not in model_ids:
        return CheckResult("Groq", False, "configured model is unavailable")

    return CheckResult("Groq", True, "configured model is available")


def check_sheets(
    settings: TaskSettings,
    inspector: WorksheetInspector | None = None,
) -> CheckResult:
    """Inspect worksheet state without initializing headers or writing cells."""

    if inspector is None:
        inspector = sheets.inspect_worksheet

    try:
        state = inspector(settings)
    except sheets.WorksheetSchemaError:
        return CheckResult("Sheets", False, "header schema mismatch")
    except Exception as exc:
        return CheckResult(
            "Sheets",
            False,
            f"inspection failed ({type(exc).__name__})",
        )

    if state == "ready":
        return CheckResult("Sheets", True, "worksheet headers are ready")
    if state == "empty":
        return CheckResult("Sheets", True, "worksheet is empty")
    if state == "legacy":
        return CheckResult("Sheets", True, "legacy headers will be upgraded on startup")
    return CheckResult("Sheets", False, "inspection returned an unknown state")


async def run_diagnostics(
    *,
    task_loader: TaskSettingsLoader | None = None,
    dialpad_loader: DialpadSettingsLoader | None = None,
    groq_factory: GroqFactory | None = None,
    worksheet_inspector: WorksheetInspector | None = None,
) -> list[CheckResult]:
    """Validate all settings, then run read-only integration checks."""

    task_result, task_settings = check_task_configuration(task_loader)
    dialpad_result, dialpad_settings = check_dialpad_configuration(dialpad_loader)
    results = [task_result, dialpad_result]
    if task_settings is None or dialpad_settings is None:
        return results

    results.extend(
        [
            check_groq(task_settings, groq_factory),
            check_sheets(task_settings, worksheet_inspector),
        ]
    )
    return results


def main(
    runner: Callable[..., Coroutine[Any, Any, list[CheckResult]]] | None = None,
) -> int:
    """Print a concise report and return zero only when every check passes."""

    if runner is None:
        runner = run_diagnostics

    results: list[CheckResult] = asyncio.run(runner())
    for result in results:
        print(result.render())
    return 0 if results and all(result.passed for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
