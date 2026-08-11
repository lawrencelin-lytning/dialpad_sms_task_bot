"""Deterministic administrative SMS command parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass

from dialpad import normalize_e164

DEFAULT_CONTACT_NAME = "Unknown"
MAX_CONTACT_NAME_LENGTH = 80

_ADD_TO_WHITELIST = re.compile(
    r"^\s*add\s+(?P<number>\+[0-9(). -]+?)\s+to\s+(?:the\s+)?whitelist"
    r"(?:\s+as\s+(?P<name>[^\r\n]+?))?\s*[.!]?\s*$",
    flags=re.IGNORECASE,
)
_WHITELIST_ADD = re.compile(
    r"^\s*whitelist\s+add\s+(?P<number>\+[0-9(). -]+?)"
    r"(?:\s+as\s+(?P<name>[^\r\n]+?))?\s*[.!]?\s*$",
    flags=re.IGNORECASE,
)
_ADMIN_COMMAND_INTENT = re.compile(
    r"^\s*(?:add\b.*\bto\s+(?:the\s+)?whitelist\b|whitelist\s+add\b)",
    flags=re.IGNORECASE | re.DOTALL,
)


class InvalidAdminCommandError(ValueError):
    """Raised when a message has admin-command intent but invalid syntax."""


@dataclass(frozen=True)
class AddAuthorizedSenderCommand:
    """A validated request to authorize one SMS sender."""

    phone_number: str
    display_name: str


def parse_admin_command(text: str) -> AddAuthorizedSenderCommand | None:
    """Parse a supported command, returning ``None`` for an ordinary task message."""

    if not isinstance(text, str):
        return None

    match = _ADD_TO_WHITELIST.fullmatch(text) or _WHITELIST_ADD.fullmatch(text)
    if match is None:
        if _ADMIN_COMMAND_INTENT.match(text):
            raise InvalidAdminCommandError("Invalid whitelist command")
        return None

    try:
        phone_number = normalize_e164(match.group("number"))
    except ValueError:
        raise InvalidAdminCommandError("Invalid phone number") from None

    display_name = (match.group("name") or DEFAULT_CONTACT_NAME).strip()
    if (
        not display_name
        or len(display_name) > MAX_CONTACT_NAME_LENGTH
        or any(not character.isprintable() for character in display_name)
    ):
        raise InvalidAdminCommandError("Invalid contact name")

    return AddAuthorizedSenderCommand(phone_number, display_name)
