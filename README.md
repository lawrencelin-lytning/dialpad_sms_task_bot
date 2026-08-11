# Dialpad SMS Task Bot

Turn an authorized inbound Dialpad SMS into a structured Google Sheets task. The
service uses Groq to extract the task, due date or time, priority, and assignee,
writes the result once, and replies to the sender through Dialpad.

## What it does

- Accepts signed Dialpad SMS webhook events at `POST /webhooks/dialpad/sms`
- Rejects invalid signatures and ignores unapproved senders, recipients, and targets
- Lets designated SMS administrators add authorized senders without a restart
- Maps allowlisted phone numbers to names for the `Message From` column
- Uses `DEFAULT_ASSIGNEE` when a task does not name an assignee
- Resolves relative dates using a configured IANA timezone
- Writes raw values so spreadsheet formulas cannot be injected through task text
- Uses SQLite for durable queuing, retries, recovery, and webhook idempotency
- Sends one confirmation SMS after a successful Sheet write
- Exposes `GET /healthz` for a process-level health check

The first Google Sheets tab uses these columns:

```text
Date Added | Task | Due | Priority | Assigned To | Message From | Raw Message | External Message ID
```

An empty tab is initialized automatically. Supported older schemas are migrated in
place; an unrelated header row causes startup to fail instead of being overwritten.

## Requirements

- Python 3.11 or newer
- A Dialpad API key with the permissions required for SMS and message content
- An SMS-capable Dialpad number and its numeric target ID
- A public HTTPS endpoint for live inbound webhooks
- A Groq API key
- A Google account, Google Sheets API access, and a Desktop OAuth client

## Local setup

Create the environment and install development dependencies:

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env
mkdir -p credentials state
chmod 700 credentials state
chmod 600 .env
```

Complete `.env` using E.164 phone numbers:

```dotenv
GROQ_API_KEY=replace-me
GOOGLE_OAUTH_CLIENT_FILE=credentials/oauth_client.json
GOOGLE_OAUTH_TOKEN_FILE=credentials/authorized_user.json
GOOGLE_SHEET_ID=replace-me
TIMEZONE=America/Toronto
GROQ_MODEL=llama-3.3-70b-versatile
DEFAULT_ASSIGNEE=Unassigned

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

When `DIALPAD_CONTACTS` is present, it must name every number in
`ALLOWED_PHONE_NUMBERS`. Every `DIALPAD_ADMIN_PHONE_NUMBERS` entry must also be in
that initial allowlist. Administrator numbers stay in the private `.env`; never put
real phone numbers in `.env.example` or source control.

An administrator can authorize another sender immediately with either form:

```text
add +14165550123 to whitelist
add +14165550123 to whitelist as Jane Smith
```

The command is parsed locally before Groq or Google Sheets. A command from any other
allowlisted sender is denied and is not recorded as a task. Dynamically authorized
senders persist in `DIALPAD_STATE_FILE` across restarts.

Generate a separate webhook secret with:

```bash
openssl rand -hex 32
```

Download the Google Desktop OAuth client to `credentials/oauth_client.json`, then
authorize the Google user once:

```bash
.venv/bin/python authorize_google.py
chmod 600 credentials/authorized_user.json
```

The OAuth client is used only for authorization. The running service uses the
generated authorized-user token, which must remain writable so refreshed credentials
can be saved atomically.

## Verify and run

Run the read-only configuration and integration checks:

```bash
.venv/bin/python doctor.py
```

This validates the task and Dialpad settings, checks the configured Groq model, and
inspects the Sheet without sending an SMS or modifying the worksheet.

Run the mocked test suite and static checks:

```bash
.venv/bin/python -m pytest
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m mypy .
```

Start the webhook locally:

```bash
.venv/bin/python webhook.py
curl http://127.0.0.1:8000/healthz
```

The process intentionally binds only to `127.0.0.1:8000`. Live Dialpad delivery
requires a reverse proxy or tunnel that terminates HTTPS and preserves the signed raw
request body. See [DIALPAD.md](DIALPAD.md) for webhook activation and behavior.

## Production layout

The supported server layout is:

```text
/opt/dialpad_task_bot/
├── current/
├── venv/
└── shared/
    ├── .env
    ├── authorized_user.json
    └── state/
        └── dialpad.sqlite3
```

Use these absolute production values:

```dotenv
GOOGLE_OAUTH_TOKEN_FILE=/opt/dialpad_task_bot/shared/authorized_user.json
DIALPAD_STATE_FILE=/opt/dialpad_task_bot/shared/state/dialpad.sqlite3
```

Install only production dependencies into the server venv:

```bash
python3.11 -m venv /opt/dialpad_task_bot/venv
/opt/dialpad_task_bot/venv/bin/python -m pip install \
  -r /opt/dialpad_task_bot/current/requirements.txt
```

Create `/etc/systemd/system/dialpad_task_bot.service`:

```ini
[Unit]
Description=Dialpad Task Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=dialpad_task_bot
Group=dialpad_task_bot
WorkingDirectory=/opt/dialpad_task_bot/current
EnvironmentFile=/opt/dialpad_task_bot/shared/.env
ExecStart=/opt/dialpad_task_bot/venv/bin/python /opt/dialpad_task_bot/current/webhook.py
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Start and inspect it with:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dialpad_task_bot.service
sudo systemctl status dialpad_task_bot.service --no-pager -l
curl http://127.0.0.1:8000/healthz
```

If the port refuses connections, inspect:

```bash
sudo journalctl -u dialpad_task_bot.service -n 100 --no-pager
```

The service validates Google Sheets before opening port 8000, so invalid settings,
credentials, permissions, Sheet access, or headers can appear as connection refused.

Run exactly one application process. The durable worker is designed for one process
using one SQLite database.

## Data and secrets

Never commit `.env`, Google OAuth JSON, API keys, webhook secrets, or SQLite state.
The state database contains sender phone numbers and message text. Keep `shared/`
persistent, owner-only, and writable by the service account.
