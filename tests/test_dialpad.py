import json
from copy import deepcopy

import httpx
import jwt
import pytest

import dialpad

SECRET = "test-webhook-secret-that-is-not-used-in-production-and-is-long-enough-for-tests"
API_KEY = "test-api-key-that-must-never-appear-in-errors"
FROM_NUMBER = "+14155550100"
TO_NUMBER = "+14155550199"


def valid_payload():
    return {
        "id": 5747322335264456,
        "created_date": 1582853674998,
        "direction": "inbound",
        "target": {
            "phone_number": "+1 (415) 555-0100",
            "type": "user",
            "id": 5908860123456789,
            "name": "Task Bot",
        },
        "contact": {"phone_number": TO_NUMBER, "name": "Sender"},
        "to_number": ["+1 415-555-0100"],
        "from_number": "+1.415.555.0199",
        "sender_id": None,
        "mms": False,
        "text": "Buy milk tomorrow",
    }


def encode(payload=None, *, secret=SECRET, algorithm="HS256") -> bytes:
    return jwt.encode(payload or valid_payload(), secret, algorithm=algorithm).encode()


def test_verify_sms_event_verifies_signature_and_normalizes_required_fields():
    event = dialpad.verify_sms_event(encode(), SECRET)

    assert event == dialpad.InboundSMSEvent(
        id=5747322335264456,
        direction="inbound",
        from_number=TO_NUMBER,
        target=dialpad.DialpadSMSTarget(
            id=5908860123456789,
        ),
        text="Buy milk tomorrow",
        mms=False,
        to_number=[FROM_NUMBER],
    )


@pytest.mark.parametrize(
    "raw_body",
    [
        b"",
        b"\xff\xfe",
        b'{"jwt":"not-raw"}',
        b"a.b",
        b" a.b.c",
        b"a.b.c\n",
    ],
)
def test_verify_sms_event_rejects_non_raw_compact_utf8_jwt(raw_body):
    with pytest.raises(dialpad.InvalidSMSEventError):
        dialpad.verify_sms_event(raw_body, SECRET)


def test_verify_sms_event_requires_bytes_exactly():
    with pytest.raises(dialpad.InvalidSMSEventError, match="raw bytes"):
        dialpad.verify_sms_event(bytearray(encode()), SECRET)  # type: ignore[arg-type]


@pytest.mark.parametrize("secret", ["", None])
def test_verify_sms_event_rejects_missing_secret_without_exposing_payload(secret):
    raw_body = encode()

    with pytest.raises(dialpad.InvalidSMSEventError) as caught:
        dialpad.verify_sms_event(raw_body, secret)

    message = str(caught.value)
    assert SECRET not in message
    assert TO_NUMBER not in message
    assert raw_body.decode() not in message


def test_verify_sms_event_rejects_wrong_secret_without_chained_library_error():
    with pytest.raises(dialpad.InvalidSMSEventError) as caught:
        dialpad.verify_sms_event(encode(), "wrong-secret-that-is-long-enough-for-hmac-sha256-tests")

    assert caught.value.__cause__ is None
    assert SECRET not in str(caught.value)
    assert "wrong-secret" not in str(caught.value)


def test_verify_sms_event_pins_hs256():
    with pytest.raises(dialpad.InvalidSMSEventError, match="signature or token"):
        dialpad.verify_sms_event(encode(algorithm="HS512"), SECRET)


@pytest.mark.parametrize(
    "path",
    [
        ("id",),
        ("direction",),
        ("from_number",),
        ("target", "id"),
        ("text",),
        ("mms",),
        ("to_number",),
    ],
)
def test_verify_sms_event_requires_every_workflow_field(path):
    payload = deepcopy(valid_payload())
    parent = payload
    for segment in path[:-1]:
        parent = parent[segment]
    del parent[path[-1]]

    with pytest.raises(dialpad.InvalidSMSPayloadError, match="invalid or missing fields") as caught:
        dialpad.verify_sms_event(encode(payload), SECRET)

    expected_field = ".".join(path)
    assert expected_field in caught.value.fields


@pytest.mark.parametrize("phone_number", [None, "", [], 123])
def test_verify_sms_event_ignores_office_target_phone_metadata(phone_number):
    event_payload = valid_payload()
    event_payload["target"]["phone_number"] = phone_number

    event = dialpad.verify_sms_event(encode(event_payload), SECRET)

    assert event.target.id == 5908860123456789


def test_verify_sms_event_explicitly_rejects_outbound_events():
    payload = valid_payload()
    payload["direction"] = "outbound"

    with pytest.raises(dialpad.NonInboundSMSEventError, match="not inbound"):
        dialpad.verify_sms_event(encode(payload), SECRET)


def test_verify_sms_event_explicitly_rejects_mms_events():
    payload = valid_payload()
    payload["mms"] = True
    payload["text"] = "https://example.invalid/media"

    with pytest.raises(dialpad.UnsupportedMMSEventError, match="not supported"):
        dialpad.verify_sms_event(encode(payload), SECRET)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("from_number",), "14155550199"),
        (("from_number",), "+0123"),
        (("to_number",), []),
        (("to_number",), ["+14155550100", "not-a-number"]),
        (("id",), "5747322335264456"),
        (("target", "id"), "5908860123456789"),
        (("mms",), 0),
        (("text",), "   "),
    ],
)
def test_verify_sms_event_rejects_invalid_or_non_strict_fields(path, value):
    payload = deepcopy(valid_payload())
    parent = payload
    for segment in path[:-1]:
        parent = parent[segment]
    parent[path[-1]] = value

    with pytest.raises(dialpad.InvalidSMSEventError, match="invalid or missing fields"):
        dialpad.verify_sms_event(encode(payload), SECRET)


def test_verify_sms_event_rejects_oversized_body_before_decoding():
    with pytest.raises(dialpad.InvalidSMSEventError, match="invalid size"):
        dialpad.verify_sms_event(b"a" * (dialpad.MAX_WEBHOOK_BYTES + 1), SECRET)


def test_send_sms_posts_one_normalized_recipient_with_bearer_auth():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 123, "message_status": "pending"})

    client = dialpad.DialpadClient(
        API_KEY,
        base_url="https://dialpad.example/api/v2/",
        timeout=3.5,
        transport=httpx.MockTransport(handler),
    )
    try:
        result = client.send_sms(
            "+1 (415) 555-0100",
            "+1 415-555-0199",
            "Task added.",
        )
    finally:
        client.close()

    assert result == {"id": 123, "message_status": "pending"}
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.url == httpx.URL("https://dialpad.example/api/v2/sms")
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Accept"] == "application/json"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "from_number": FROM_NUMBER,
        "infer_country_code": False,
        "text": "Task added.",
        "to_numbers": [TO_NUMBER],
    }


@pytest.mark.parametrize(
    ("from_number", "to_number", "text"),
    [
        ("14155550100", TO_NUMBER, "Task added."),
        (FROM_NUMBER, "not-a-number", "Task added."),
        (FROM_NUMBER, TO_NUMBER, ""),
        (FROM_NUMBER, TO_NUMBER, "   "),
        (FROM_NUMBER, TO_NUMBER, None),
    ],
)
def test_send_sms_validates_inputs_before_making_a_request(from_number, to_number, text):
    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"unexpected request: {request.method}")

    with (
        dialpad.DialpadClient(
            API_KEY,
            transport=httpx.MockTransport(unexpected_request),
        ) as client,
        pytest.raises(ValueError),
    ):
        client.send_sms(from_number, to_number, text)


def response_client(status_code, *, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status_code, json={"error": "sensitive upstream body"})
        return httpx.Response(status_code, content=body)

    return dialpad.DialpadClient(API_KEY, transport=httpx.MockTransport(handler))


def test_send_sms_distinguishes_rate_limit_without_leaking_response_or_credentials():
    with response_client(429) as client, pytest.raises(dialpad.DialpadRateLimitError) as caught:
        client.send_sms(FROM_NUMBER, TO_NUMBER, "Task added.")

    message = str(caught.value)
    assert "rate limit" in message
    assert API_KEY not in message
    assert FROM_NUMBER not in message
    assert TO_NUMBER not in message
    assert "sensitive upstream body" not in message


@pytest.mark.parametrize("status_code", [400, 401, 403, 422])
def test_send_sms_reports_definitive_api_rejections_by_status_only(status_code):
    with response_client(status_code) as client, pytest.raises(dialpad.DialpadAPIError) as caught:
        client.send_sms(FROM_NUMBER, TO_NUMBER, "Task added.")

    assert f"HTTP {status_code}" in str(caught.value)
    assert "sensitive upstream body" not in str(caught.value)


@pytest.mark.parametrize("status_code", [500, 502, 503])
def test_send_sms_treats_server_failures_as_delivery_unknown(status_code):
    with (
        response_client(status_code) as client,
        pytest.raises(dialpad.DialpadDeliveryUnknownError, match="server failure"),
    ):
        client.send_sms(FROM_NUMBER, TO_NUMBER, "Task added.")


def test_send_sms_treats_transport_failure_as_delivery_unknown_and_sanitizes_it():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout containing +14155550199", request=request)

    with (
        dialpad.DialpadClient(
            API_KEY,
            transport=httpx.MockTransport(handler),
        ) as client,
        pytest.raises(dialpad.DialpadDeliveryUnknownError) as caught,
    ):
        client.send_sms(FROM_NUMBER, TO_NUMBER, "Task added.")

    assert caught.value.__cause__ is None
    assert API_KEY not in str(caught.value)
    assert FROM_NUMBER not in str(caught.value)
    assert TO_NUMBER not in str(caught.value)


@pytest.mark.parametrize("body", [b"not-json", b"[]", b"null"])
def test_send_sms_treats_unusable_success_response_as_delivery_unknown(body):
    with (
        response_client(200, body=body) as client,
        pytest.raises(dialpad.DialpadDeliveryUnknownError, match="unusable response"),
    ):
        client.send_sms(FROM_NUMBER, TO_NUMBER, "Task added.")


@pytest.mark.parametrize("api_key", ["", "   ", None])
def test_client_rejects_missing_api_key(api_key):
    with pytest.raises(ValueError, match="API key"):
        dialpad.DialpadClient(api_key)
