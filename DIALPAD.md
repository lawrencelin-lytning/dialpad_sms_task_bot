# Dialpad integration

## Request flow

1. Dialpad sends a compact HS256 JWT to `POST /webhooks/dialpad/sms`.
2. The service verifies the JWT with `DIALPAD_WEBHOOK_SECRET` before reading event
   fields.
3. It accepts only inbound, non-MMS events matching `DIALPAD_TARGET_ID`,
   `DIALPAD_BOT_NUMBER`, and the persistent authorized-sender directory.
4. The event is stored idempotently in `DIALPAD_STATE_FILE`; valid duplicates return
   success without creating another task.
5. One worker parses the task with Groq and writes it once to Google Sheets.
6. The worker persists the reply text and sends a confirmation from
   `DIALPAD_BOT_NUMBER` to the original sender.

Rejected or ignored webhook requests never reach Groq or Google Sheets. Logs avoid
message contents, phone numbers, API keys, and webhook secrets.

## Dialpad configuration

The Dialpad account must supply:

- an API key permitted to send SMS and receive the required message content;
- an SMS-capable number assigned to the intended user, office, or user group;
- the numeric target ID associated with that number; and
- a target-scoped inbound SMS event subscription pointing at the public webhook.

Use the official Dialpad documentation for the account's current API-key, webhook,
subscription, SMS, and A2P requirements:

- [Authentication](https://developers.dialpad.com/docs/authentication-basics)
- [Create a webhook](https://developers.dialpad.com/reference/webhookscreate)
- [Create an SMS event subscription](https://developers.dialpad.com/reference/webhook_sms_event_subscriptioncreate)
- [SMS events](https://developers.dialpad.com/docs/sms-events)
- [Send an SMS](https://developers.dialpad.com/reference/smssend)

Configure the service with:

```dotenv
DIALPAD_API_KEY=replace-me
DIALPAD_WEBHOOK_SECRET=replace-with-at-least-32-random-characters
DIALPAD_BOT_NUMBER=+14165550100
DIALPAD_TARGET_ID=123456789
ALLOWED_PHONE_NUMBERS=+14165550101,+14165550102
DIALPAD_ADMIN_PHONE_NUMBERS=+14165550101
DIALPAD_CONTACTS=+14165550101:Example One,+14165550102:Example Two
DIALPAD_STATE_FILE=state/dialpad.sqlite3
DIALPAD_API_BASE_URL=https://dialpad.com/api/v2
```

Requirements enforced at startup:

- `DIALPAD_WEBHOOK_SECRET` is at least 32 characters.
- Phone numbers use E.164 format.
- `DIALPAD_TARGET_ID` is a positive integer.
- At least one sender is allowlisted.
- At least one SMS administrator is configured, and every administrator is in the
  initial sender allowlist.
- If `DIALPAD_CONTACTS` is supplied, every allowlisted sender has exactly one name
  and no unapproved number is mapped.
- `DIALPAD_API_BASE_URL` uses HTTPS.

The webhook secret is not the API key. Generate and store it independently:

```bash
openssl rand -hex 32
```

## Administrative SMS commands

Numbers in `DIALPAD_ADMIN_PHONE_NUMBERS` can authorize a new sender without editing
`.env` or restarting the process:

```text
add +14165550123 to whitelist
add +14165550123 to whitelist as Jane Smith
whitelist add +14165550123 as Jane Smith
```

The first command stores the contact as `Unknown`; the named forms populate the
`Message From` value used for future tasks. Commands are matched deterministically
before task parsing and never reach Groq or Google Sheets.

Only administrator numbers configured in the private `.env` can make this change.
SMS commands cannot create another administrator. An attempted command from a normal
allowlisted sender receives a denial and does not create a task. Malformed phone
numbers receive a usage response, and adding an existing number is idempotent.

Initial senders from `.env` and senders added by SMS are synchronized into the same
SQLite file. Removing an initial sender from `.env` revokes that configured sender on
the next startup; SMS-added senders remain until a removal feature is implemented.

## Public endpoints

Example public routes:

```text
POST https://tasks.example.com/webhooks/dialpad/sms
GET  https://tasks.example.com/healthz
```

The reverse proxy maps those routes to:

```text
POST http://127.0.0.1:8000/webhooks/dialpad/sms
GET  http://127.0.0.1:8000/healthz
```

The webhook registration and SMS subscription must use the same webhook secret as
the service and must be scoped to the intended target. Do not create duplicate active
subscriptions for the same target and callback.

## Delivery and recovery behavior

SQLite records queued, processing, Sheet-written, retry, complete, and dead states.
On startup, interrupted processing is recovered. Sheet writes use a Dialpad-qualified
external message ID, so webhook redelivery and most process-recovery paths do not add
duplicate rows.

Processing failures retry at most three times. A definite Dialpad rate limit is
retried later. Ambiguous outbound delivery failures are moved to the dead state
instead of blindly resending, because Dialpad may already have accepted the message.
A crash after an accepted reply but before completion is recorded can still result in
a duplicate confirmation after restart; the Sheet row remains idempotent.

Use one application process and one Uvicorn worker. Multiple processes must not share
this SQLite worker database.

## Testing

The automated suite uses generated JWT fixtures and mocked Dialpad, Groq, and Google
clients. It does not need live credentials or network access:

```bash
.venv/bin/python -m pytest
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m mypy .
```

For a live smoke test:

1. Confirm `curl http://127.0.0.1:8000/healthz` returns `{"status":"ok"}`.
2. Confirm the public health route returns the same response.
3. Send one unique task from an allowlisted number.
4. Verify exactly one Sheet row with the correct `Message From` name.
5. Verify exactly one confirmation SMS.
6. Send from a number outside the allowlist and verify no task is created.
7. Redeliver the original event or repeat its event ID and verify no duplicate row.

`/healthz` proves only that the HTTP process is running. It does not call Dialpad,
Groq, or Google and does not inspect worker progress.
