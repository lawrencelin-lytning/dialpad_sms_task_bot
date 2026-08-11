"""Durable inbox and sender-authorization state for Dialpad SMS events.

The store persists normalized task messages and the authorized sender directory.
Raw webhook JWTs, webhook secrets, and Dialpad API credentials must never be passed
to or stored by this module.

SQLite transactions make enqueueing and claiming atomic across threads. The worker
model is intentionally limited to one application process and one reply sender.
Call :meth:`SmsEventStore.recover_processing` once at startup to recover work left
in ``processing`` by a crashed worker; no processing lease is maintained at runtime.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dialpad import normalize_e164

EventStatus = Literal[
    "pending",
    "processing",
    "sheet_written",
    "retry",
    "complete",
    "dead",
]


class InvalidEventTransitionError(RuntimeError):
    """Raised when an event is not in a state accepted by an operation."""


@dataclass(frozen=True)
class SmsEvent:
    """A normalized inbound SMS event and its processing state."""

    event_id: str
    sender_number: str
    target_number: str
    text: str
    status: EventStatus
    attempts: int
    next_attempt_at: float | None
    reply_text: str | None
    created_at: float
    updated_at: float


class SmsEventStore:
    """SQLite-backed inbox for a single application process and worker."""

    _CLAIMABLE_STATUSES = ("pending", "retry")

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(self.path) == ":memory:":
            raise ValueError("SmsEventStore requires a file-backed SQLite database")
        self.path.parent.mkdir(parents=True, exist_ok=True)

        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sms_events (
                    event_id TEXT PRIMARY KEY,
                    sender_number TEXT NOT NULL,
                    target_number TEXT NOT NULL,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN (
                            'pending',
                            'processing',
                            'sheet_written',
                            'retry',
                            'complete',
                            'dead'
                        )
                    ),
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    next_attempt_at REAL,
                    reply_text TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS sms_events_claimable
                ON sms_events (status, next_attempt_at, created_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS authorized_senders (
                    phone_number TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    source TEXT NOT NULL CHECK (source IN ('configured', 'sms')),
                    added_by TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

        # The normalized message text is still private user data.
        with suppress(OSError):
            self.path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def sync_configured_senders(
        self,
        phone_numbers: frozenset[str],
        contact_names: Mapping[str, str],
        *,
        now: float | None = None,
    ) -> None:
        """Replace configured senders while preserving senders added by SMS."""

        timestamp = time.time() if now is None else now
        configured = [
            (
                self._require_normalized_phone_number(phone_number),
                self._require_display_name(contact_names.get(phone_number, "Unknown")),
                timestamp,
                timestamp,
            )
            for phone_number in sorted(phone_numbers)
        ]

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM authorized_senders WHERE source = 'configured'")
            connection.executemany(
                """
                INSERT INTO authorized_senders (
                    phone_number,
                    display_name,
                    source,
                    added_by,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, 'configured', NULL, ?, ?)
                ON CONFLICT(phone_number) DO UPDATE SET
                    display_name = excluded.display_name,
                    source = 'configured',
                    added_by = NULL,
                    updated_at = excluded.updated_at
                """,
                configured,
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def add_authorized_sender(
        self,
        phone_number: str,
        display_name: str,
        *,
        added_by: str,
        now: float | None = None,
    ) -> bool:
        """Persist a sender added by an administrator, returning false if already present."""

        normalized_number = self._require_normalized_phone_number(phone_number)
        normalized_admin = self._require_normalized_phone_number(added_by)
        normalized_name = self._require_display_name(display_name)
        timestamp = time.time() if now is None else now
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT INTO authorized_senders (
                    phone_number,
                    display_name,
                    source,
                    added_by,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, 'sms', ?, ?, ?)
                ON CONFLICT(phone_number) DO NOTHING
                """,
                (
                    normalized_number,
                    normalized_name,
                    normalized_admin,
                    timestamp,
                    timestamp,
                ),
            )
            return cursor.rowcount == 1

    def is_sender_authorized(self, phone_number: str) -> bool:
        """Return whether a normalized number may submit a task."""

        try:
            normalized_number = self._require_normalized_phone_number(phone_number)
        except ValueError:
            return False
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM authorized_senders WHERE phone_number = ?",
                (normalized_number,),
            ).fetchone()
        return row is not None

    def sender_name(self, phone_number: str) -> str | None:
        """Return an authorized sender's display name without logging the number."""

        try:
            normalized_number = self._require_normalized_phone_number(phone_number)
        except ValueError:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT display_name FROM authorized_senders WHERE phone_number = ?",
                (normalized_number,),
            ).fetchone()
        return None if row is None else str(row["display_name"])

    @staticmethod
    def _require_normalized_phone_number(phone_number: str) -> str:
        normalized = normalize_e164(phone_number)
        if normalized != phone_number:
            raise ValueError("phone number must already be normalized to E.164")
        return normalized

    @staticmethod
    def _require_display_name(display_name: str) -> str:
        normalized = display_name.strip()
        if (
            not normalized
            or len(normalized) > 80
            or any(not character.isprintable() for character in normalized)
        ):
            raise ValueError("display name is invalid")
        return normalized

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> SmsEvent:
        return SmsEvent(
            event_id=row["event_id"],
            sender_number=row["sender_number"],
            target_number=row["target_number"],
            text=row["text"],
            status=row["status"],
            attempts=row["attempts"],
            next_attempt_at=row["next_attempt_at"],
            reply_text=row["reply_text"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def enqueue(
        self,
        event_id: str,
        sender_number: str,
        target_number: str,
        text: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Insert a normalized event once, returning ``True`` only for the first insert."""

        timestamp = time.time() if now is None else now
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT INTO sms_events (
                    event_id,
                    sender_number,
                    target_number,
                    text,
                    status,
                    attempts,
                    next_attempt_at,
                    reply_text,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, 'pending', 0, ?, NULL, ?, ?)
                ON CONFLICT(event_id) DO NOTHING
                """,
                (
                    event_id,
                    sender_number,
                    target_number,
                    text,
                    timestamp,
                    timestamp,
                    timestamp,
                ),
            )
            return cursor.rowcount == 1

    def claim_next(self, *, now: float | None = None) -> SmsEvent | None:
        """Atomically claim the oldest due pending/retry event for processing."""

        timestamp = time.time() if now is None else now
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT *
                FROM sms_events
                WHERE status IN ('pending', 'retry')
                  AND next_attempt_at <= ?
                ORDER BY created_at ASC, event_id ASC
                LIMIT 1
                """,
                (timestamp,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None

            event_id = row["event_id"]
            cursor = connection.execute(
                """
                UPDATE sms_events
                SET status = 'processing',
                    attempts = attempts + 1,
                    next_attempt_at = NULL,
                    updated_at = ?
                WHERE event_id = ? AND status IN ('pending', 'retry')
                """,
                (timestamp, event_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Event claim lost despite an immediate transaction")

            claimed = connection.execute(
                "SELECT * FROM sms_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            assert claimed is not None
            connection.commit()
            return self._row_to_event(claimed)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def recover_processing(self, *, now: float | None = None) -> int:
        """Make work interrupted by a process restart immediately claimable again.

        This must be called during single-worker startup, before normal claims begin.
        The worker is responsible for reconciling the source event ID with the Sheet
        before appending so recovery cannot duplicate an already-written task.
        """

        timestamp = time.time() if now is None else now
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE sms_events
                SET status = 'retry',
                    next_attempt_at = ?,
                    updated_at = ?
                WHERE status = 'processing'
                """,
                (timestamp, timestamp),
            )
            return cursor.rowcount

    def next_sheet_written(self) -> SmsEvent | None:
        """Return the oldest task awaiting its reply from the single reply sender."""

        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT *
                FROM sms_events
                WHERE status = 'sheet_written'
                ORDER BY created_at ASC, event_id ASC
                LIMIT 1
                """
            ).fetchone()
        return None if row is None else self._row_to_event(row)

    def mark_sheet_written(
        self,
        event_id: str,
        reply_text: str,
        *,
        now: float | None = None,
    ) -> None:
        """Record a successful Sheet write and the confirmation to send."""

        self._transition(
            event_id,
            from_statuses=("processing",),
            to_status="sheet_written",
            now=now,
            reply_text=reply_text,
        )

    def mark_complete(self, event_id: str, *, now: float | None = None) -> None:
        """Mark an event complete after its reply has been sent."""

        self._transition(
            event_id,
            from_statuses=("sheet_written",),
            to_status="complete",
            now=now,
        )

    def mark_retry(
        self,
        event_id: str,
        delay: float,
        *,
        now: float | None = None,
    ) -> None:
        """Schedule another attempt after ``delay`` seconds."""

        if delay < 0:
            raise ValueError("Retry delay cannot be negative")
        timestamp = time.time() if now is None else now
        self._transition(
            event_id,
            from_statuses=("processing", "sheet_written"),
            to_status="retry",
            now=timestamp,
            next_attempt_at=timestamp + delay,
        )

    def mark_dead(self, event_id: str, *, now: float | None = None) -> None:
        """Stop retrying an event that cannot be processed successfully."""

        self._transition(
            event_id,
            from_statuses=("processing", "sheet_written", "retry"),
            to_status="dead",
            now=now,
        )

    def get(self, event_id: str) -> SmsEvent | None:
        """Return the current event state, or ``None`` when it is unknown."""

        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM sms_events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return None if row is None else self._row_to_event(row)

    def _transition(
        self,
        event_id: str,
        *,
        from_statuses: tuple[EventStatus, ...],
        to_status: EventStatus,
        now: float | None,
        next_attempt_at: float | None = None,
        reply_text: str | None = None,
    ) -> None:
        timestamp = time.time() if now is None else now
        placeholders = ", ".join("?" for _ in from_statuses)
        assignments = ["status = ?", "next_attempt_at = ?", "updated_at = ?"]
        parameters: list[object] = [to_status, next_attempt_at, timestamp]
        if reply_text is not None:
            assignments.append("reply_text = ?")
            parameters.append(reply_text)
        parameters.extend((event_id, *from_statuses))

        with closing(self._connect()) as connection:
            cursor = connection.execute(
                f"""
                UPDATE sms_events
                SET {", ".join(assignments)}
                WHERE event_id = ? AND status IN ({placeholders})
                """,  # noqa: S608 - placeholders are generated internally, not user input.
                parameters,
            )
            if cursor.rowcount == 1:
                return

            row = connection.execute(
                "SELECT status FROM sms_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is None:
                raise KeyError(event_id)
            expected = ", ".join(from_statuses)
            raise InvalidEventTransitionError(
                f"Event {event_id!r} is {row['status']!r}; expected one of: {expected}"
            )
