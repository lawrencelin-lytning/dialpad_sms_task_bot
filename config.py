"""Application configuration loading and validation."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
DEFAULT_ASSIGNEE = "Unassigned"
DEFAULT_DIALPAD_API_BASE_URL = "https://dialpad.com/api/v2"
DEFAULT_DIALPAD_STATE_FILE = "state/dialpad.sqlite3"
E164_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")


class ConfigError(ValueError):
    """Raised when one or more application settings are invalid."""


@dataclass(frozen=True, kw_only=True)
class TaskSettings:
    """Settings for parsing tasks and writing them to Google Sheets."""

    groq_api_key: str
    google_oauth_token_file: Path
    google_sheet_id: str
    timezone: ZoneInfo
    groq_model: str = DEFAULT_GROQ_MODEL
    default_assignee: str = DEFAULT_ASSIGNEE


@dataclass(frozen=True)
class DialpadSettings:
    api_key: str
    webhook_secret: str
    bot_number: str
    target_id: int
    allowed_phone_numbers: frozenset[str]
    admin_phone_numbers: frozenset[str]
    state_file: Path
    api_base_url: str = DEFAULT_DIALPAD_API_BASE_URL
    contact_names: Mapping[str, str] = field(default_factory=dict)

    def contact_name(self, phone_number: str) -> str:
        """Return a configured sender name without exposing the phone number."""

        return self.contact_names.get(phone_number, "Unknown")


def load_task_settings(
    env: Mapping[str, str] | None = None,
    *,
    require_oauth_token: bool = True,
) -> TaskSettings:
    """Load task parsing and Google Sheets settings."""

    if env is None:
        load_dotenv(PROJECT_ROOT / ".env")
        env = os.environ

    errors: list[str] = []

    def required(name: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            errors.append(f"{name} is required")
        return value

    groq_api_key = required("GROQ_API_KEY")
    oauth_token_value = required("GOOGLE_OAUTH_TOKEN_FILE")
    google_sheet_id = required("GOOGLE_SHEET_ID")

    oauth_token_path = _resolve_path(oauth_token_value)
    if oauth_token_value and require_oauth_token and not oauth_token_path.is_file():
        errors.append(
            "GOOGLE_OAUTH_TOKEN_FILE must point to an existing authorized-user file "
            f"(resolved to {oauth_token_path}); run authorize_google.py"
        )

    timezone_value = required("TIMEZONE")
    timezone: ZoneInfo | None = None
    if timezone_value:
        try:
            timezone = ZoneInfo(timezone_value)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"TIMEZONE must be a valid IANA timezone (got {timezone_value!r})")

    groq_model = env.get("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip()
    if not groq_model:
        groq_model = DEFAULT_GROQ_MODEL

    default_assignee = env.get("DEFAULT_ASSIGNEE", DEFAULT_ASSIGNEE).strip()
    if not default_assignee:
        default_assignee = DEFAULT_ASSIGNEE
    if len(default_assignee) > 80 or any(
        not character.isprintable() for character in default_assignee
    ):
        errors.append("DEFAULT_ASSIGNEE must be at most 80 printable characters")

    if errors:
        details = "\n".join(f"- {error}" for error in errors)
        raise ConfigError(f"Invalid configuration:\n{details}")

    assert timezone is not None
    return TaskSettings(
        groq_api_key=groq_api_key,
        google_oauth_token_file=oauth_token_path,
        google_sheet_id=google_sheet_id,
        timezone=timezone,
        groq_model=groq_model,
        default_assignee=default_assignee,
    )


@dataclass(frozen=True)
class GoogleOAuthPaths:
    """OAuth files needed by the one-time Google authorization command."""

    client_file: Path
    token_file: Path


def load_google_oauth_paths(
    env: Mapping[str, str] | None = None,
    *,
    require_token: bool = False,
) -> GoogleOAuthPaths:
    """Load Google OAuth paths before the rest of application setup is complete."""

    if env is None:
        load_dotenv(PROJECT_ROOT / ".env")
        env = os.environ

    errors: list[str] = []
    client_value = env.get("GOOGLE_OAUTH_CLIENT_FILE", "").strip()
    token_value = env.get("GOOGLE_OAUTH_TOKEN_FILE", "").strip()
    if not client_value:
        errors.append("GOOGLE_OAUTH_CLIENT_FILE is required")
    if not token_value:
        errors.append("GOOGLE_OAUTH_TOKEN_FILE is required")

    client_path = _resolve_path(client_value)
    token_path = _resolve_path(token_value)
    if client_value and not client_path.is_file():
        errors.append(
            f"GOOGLE_OAUTH_CLIENT_FILE must point to an existing file (resolved to {client_path})"
        )
    if token_value and require_token and not token_path.is_file():
        errors.append(
            "GOOGLE_OAUTH_TOKEN_FILE must point to an existing authorized-user file "
            f"(resolved to {token_path}); run authorize_google.py"
        )

    if errors:
        details = "\n".join(f"- {error}" for error in errors)
        raise ConfigError(f"Invalid configuration:\n{details}")

    return GoogleOAuthPaths(client_file=client_path, token_file=token_path)


def load_dialpad_settings(env: Mapping[str, str] | None = None) -> DialpadSettings:
    """Load fail-closed Dialpad SMS webhook and sender authorization settings."""

    if env is None:
        load_dotenv(PROJECT_ROOT / ".env")
        env = os.environ

    errors: list[str] = []

    def required(name: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            errors.append(f"{name} is required")
        return value

    api_key = required("DIALPAD_API_KEY")
    webhook_secret = required("DIALPAD_WEBHOOK_SECRET")
    if webhook_secret and len(webhook_secret) < 32:
        errors.append("DIALPAD_WEBHOOK_SECRET must be at least 32 characters")

    bot_number = required("DIALPAD_BOT_NUMBER")
    if bot_number and not E164_PATTERN.fullmatch(bot_number):
        errors.append("DIALPAD_BOT_NUMBER must be an E.164 phone number")

    target_id_value = required("DIALPAD_TARGET_ID")
    target_id = 0
    if target_id_value:
        try:
            target_id = int(target_id_value)
        except ValueError:
            errors.append("DIALPAD_TARGET_ID must be a positive integer")
        else:
            if target_id <= 0:
                errors.append("DIALPAD_TARGET_ID must be a positive integer")

    allowlist_value = required("ALLOWED_PHONE_NUMBERS")
    allowed_phone_numbers: frozenset[str] = frozenset()
    if allowlist_value:
        phone_numbers = [part.strip() for part in allowlist_value.split(",")]
        if any(not E164_PATTERN.fullmatch(number) for number in phone_numbers):
            errors.append(
                "ALLOWED_PHONE_NUMBERS must be a nonempty comma-separated list "
                "of E.164 phone numbers"
            )
        else:
            allowed_phone_numbers = frozenset(phone_numbers)

    admin_value = required("DIALPAD_ADMIN_PHONE_NUMBERS")
    admin_phone_numbers: frozenset[str] = frozenset()
    if admin_value:
        admin_numbers = [part.strip() for part in admin_value.split(",")]
        if any(not E164_PATTERN.fullmatch(number) for number in admin_numbers):
            errors.append(
                "DIALPAD_ADMIN_PHONE_NUMBERS must be a nonempty comma-separated list "
                "of E.164 phone numbers"
            )
        else:
            admin_phone_numbers = frozenset(admin_numbers)
            if not admin_phone_numbers.issubset(allowed_phone_numbers):
                errors.append("Every Dialpad administrator must also be allowlisted")

    contacts_value = env.get("DIALPAD_CONTACTS", "").strip()
    contact_names: dict[str, str] = {}
    if contacts_value:
        for entry in contacts_value.split(","):
            number, separator, name = entry.strip().partition(":")
            number = number.strip()
            name = name.strip()
            if not separator or not E164_PATTERN.fullmatch(number) or not name:
                errors.append(
                    "DIALPAD_CONTACTS must contain comma-separated E.164:number-name pairs "
                    "formatted as +14165550100:Name"
                )
                break
            if number in contact_names:
                errors.append("DIALPAD_CONTACTS must not contain duplicate phone numbers")
                break
            contact_names[number] = name

        unapproved_contacts = set(contact_names) - set(allowed_phone_numbers)
        unnamed_allowed_numbers = set(allowed_phone_numbers) - set(contact_names)
        if unapproved_contacts:
            errors.append("Every DIALPAD_CONTACTS number must also be allowlisted")
        if unnamed_allowed_numbers:
            errors.append("DIALPAD_CONTACTS must name every allowlisted phone number")

    state_value = env.get("DIALPAD_STATE_FILE", DEFAULT_DIALPAD_STATE_FILE).strip()
    state_file = _resolve_path(state_value or DEFAULT_DIALPAD_STATE_FILE)

    api_base_url = env.get("DIALPAD_API_BASE_URL", DEFAULT_DIALPAD_API_BASE_URL).strip()
    api_base_url = api_base_url.rstrip("/")
    if not api_base_url.startswith("https://"):
        errors.append("DIALPAD_API_BASE_URL must use HTTPS")

    if errors:
        details = "\n".join(f"- {error}" for error in errors)
        raise ConfigError(f"Invalid configuration:\n{details}")

    return DialpadSettings(
        api_key=api_key,
        webhook_secret=webhook_secret,
        bot_number=bot_number,
        target_id=target_id,
        allowed_phone_numbers=allowed_phone_numbers,
        admin_phone_numbers=admin_phone_numbers,
        state_file=state_file,
        api_base_url=api_base_url,
        contact_names=contact_names,
    )


def _resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()
