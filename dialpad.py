"""Secure Dialpad SMS webhook validation and outbound messaging."""

from __future__ import annotations

import re
from typing import Any, Literal

import httpx
import jwt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

DEFAULT_BASE_URL = "https://dialpad.com/api/v2"
DEFAULT_TIMEOUT = 10.0
MAX_WEBHOOK_BYTES = 64 * 1024

_COMPACT_JWT_PATTERN = re.compile(
    r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$",
    flags=re.ASCII,
)
_E164_PATTERN = re.compile(r"^\+[1-9][0-9]{7,14}$", flags=re.ASCII)
_E164_FORMATTING = str.maketrans("", "", " ()-.")


class DialpadError(RuntimeError):
    """Base class for sanitized Dialpad adapter errors."""


class DialpadEventError(DialpadError):
    """Base class for rejected Dialpad SMS events."""


class InvalidSMSEventError(DialpadEventError):
    """Raised when an SMS event is malformed or has an invalid signature."""


class InvalidSMSSignatureError(InvalidSMSEventError):
    """Raised when the webhook envelope or JWT signature cannot be verified."""


class InvalidSMSPayloadError(InvalidSMSEventError):
    """Raised after verification when required event fields fail validation."""

    def __init__(self, fields: tuple[str, ...] = ()) -> None:
        super().__init__("Dialpad SMS event has invalid or missing fields")
        self.fields = fields


class NonInboundSMSEventError(DialpadEventError):
    """Raised when an otherwise signed event is not inbound."""


class UnsupportedMMSEventError(DialpadEventError):
    """Raised when an inbound event contains unsupported MMS content."""


class DialpadSendError(DialpadError):
    """Base class for failures while sending an SMS."""


class DialpadRateLimitError(DialpadSendError):
    """Raised when Dialpad rejects a send because of rate limiting."""


class DialpadAPIError(DialpadSendError):
    """Raised when Dialpad definitively rejects a send request."""


class DialpadDeliveryUnknownError(DialpadSendError):
    """Raised when the request may have been accepted and must not be blindly retried."""


def normalize_e164(value: str) -> str:
    """Remove common display formatting and validate an E.164 phone number."""

    if not isinstance(value, str):
        raise ValueError("phone number must be a string")
    normalized = value.strip().translate(_E164_FORMATTING)
    if not _E164_PATTERN.fullmatch(normalized):
        raise ValueError("phone number must be in E.164 format")
    return normalized


class DialpadSMSTarget(BaseModel):
    """Internal Dialpad recipient of an inbound SMS."""

    model_config = ConfigDict(extra="ignore", strict=True)

    id: int


class InboundSMSEvent(BaseModel):
    """Verified inbound text-message fields consumed by the task workflow."""

    model_config = ConfigDict(extra="ignore", strict=True)

    id: int
    direction: Literal["inbound"]
    from_number: str
    target: DialpadSMSTarget
    text: str = Field(min_length=1)
    mms: Literal[False]
    to_number: list[str] = Field(min_length=1)

    @field_validator("from_number", mode="before")
    @classmethod
    def normalize_sender(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("phone number must be a string")
        return normalize_e164(value)

    @field_validator("to_number", mode="before")
    @classmethod
    def normalize_recipients(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        return [normalize_e164(item) for item in value]

    @field_validator("text")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value

    @field_validator("mms", mode="before")
    @classmethod
    def require_boolean_mms_flag(cls, value: object) -> object:
        if type(value) is not bool:
            raise ValueError("mms must be a boolean")
        return value


def verify_sms_event(raw_body: bytes, secret: str) -> InboundSMSEvent:
    """Verify a raw HS256 JWT webhook body and return a strict inbound SMS event.

    The body must contain only the compact JWT. Exceptions deliberately omit the
    payload, phone numbers, signing secret, and underlying library error details.
    """

    if type(raw_body) is not bytes:  # Reject bytearray/memoryview and text wrappers.
        raise InvalidSMSSignatureError("Dialpad SMS event body must be raw bytes")
    if not isinstance(secret, str) or not secret:
        raise InvalidSMSSignatureError("Dialpad webhook secret is not configured")
    if not raw_body or len(raw_body) > MAX_WEBHOOK_BYTES:
        raise InvalidSMSSignatureError("Dialpad SMS event body has an invalid size")

    try:
        token = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidSMSSignatureError("Dialpad SMS event body is not valid UTF-8") from None

    if token != token.strip() or not _COMPACT_JWT_PATTERN.fullmatch(token):
        raise InvalidSMSSignatureError("Dialpad SMS event body is not a compact JWT")

    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise InvalidSMSSignatureError("Dialpad SMS event signature or token is invalid") from None

    if not isinstance(payload, dict):
        raise InvalidSMSPayloadError(("payload",))
    if "direction" in payload and payload["direction"] != "inbound":
        raise NonInboundSMSEventError("Dialpad SMS event is not inbound")
    if payload.get("mms") is True:
        raise UnsupportedMMSEventError("Dialpad MMS events are not supported")

    try:
        return InboundSMSEvent.model_validate(payload, strict=True)
    except ValidationError as exc:
        fields = tuple(
            sorted(
                {
                    ".".join(str(part) for part in error["loc"] if not isinstance(part, int))
                    for error in exc.errors(
                        include_url=False,
                        include_context=False,
                        include_input=False,
                    )
                }
            )
        )
        raise InvalidSMSPayloadError(fields) from None
    except (TypeError, ValueError):
        raise InvalidSMSPayloadError() from None


class DialpadClient:
    """Small synchronous client for one-recipient Dialpad SMS sends."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("Dialpad API key must not be empty")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("Dialpad base URL must not be empty")

        self._client = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            timeout=timeout,
            transport=transport,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )

    def send_sms(self, from_number: str, to_number: str, text: str) -> dict[str, Any]:
        """Send one SMS, returning Dialpad's JSON response object.

        ``DialpadDeliveryUnknownError`` means callers should reconcile before
        retrying because the POST may already have created a message.
        """

        normalized_from = normalize_e164(from_number)
        normalized_to = normalize_e164(to_number)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("SMS text must not be empty")

        payload = {
            "from_number": normalized_from,
            "infer_country_code": False,
            "text": text,
            "to_numbers": [normalized_to],
        }
        try:
            response = self._client.post("sms", json=payload)
        except httpx.RequestError:
            raise DialpadDeliveryUnknownError(
                "Dialpad SMS delivery is unknown after a transport failure"
            ) from None

        if response.status_code == 429:
            raise DialpadRateLimitError("Dialpad SMS rate limit exceeded")
        if response.status_code >= 500:
            raise DialpadDeliveryUnknownError(
                "Dialpad SMS delivery is unknown after a server failure"
            )
        if not 200 <= response.status_code < 300:
            raise DialpadAPIError(f"Dialpad rejected the SMS request (HTTP {response.status_code})")

        try:
            result = response.json()
        except ValueError:
            raise DialpadDeliveryUnknownError(
                "Dialpad accepted the SMS request but returned an unusable response"
            ) from None
        if not isinstance(result, dict):
            raise DialpadDeliveryUnknownError(
                "Dialpad accepted the SMS request but returned an unusable response"
            )
        return result

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> DialpadClient:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
