from concurrent.futures import ThreadPoolExecutor

import pytest

from state import InvalidEventTransitionError, SmsEventStore


def enqueue_sample(store: SmsEventStore, event_id: str = "event-1", *, now: float = 10) -> bool:
    return store.enqueue(
        event_id,
        "+14165550100",
        "+14165550200",
        "Buy milk tomorrow",
        now=now,
    )


def test_configured_and_sms_authorized_senders_persist_and_resolve_names(tmp_path):
    path = tmp_path / "events.sqlite3"
    store = SmsEventStore(path)
    store.sync_configured_senders(
        frozenset({"+14165550100"}),
        {"+14165550100": "Alex"},
        now=10,
    )

    assert store.is_sender_authorized("+14165550100")
    assert store.sender_name("+14165550100") == "Alex"
    assert store.add_authorized_sender(
        "+14165550200",
        "Jane",
        added_by="+14165550100",
        now=11,
    )

    restarted = SmsEventStore(path)
    restarted.sync_configured_senders(
        frozenset({"+14165550100"}),
        {"+14165550100": "Alex"},
        now=20,
    )

    assert restarted.is_sender_authorized("+14165550200")
    assert restarted.sender_name("+14165550200") == "Jane"
    assert not restarted.add_authorized_sender(
        "+14165550200",
        "Replacement",
        added_by="+14165550100",
        now=21,
    )
    assert restarted.sender_name("+14165550200") == "Jane"


def test_configured_sender_sync_revokes_only_removed_configured_numbers(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    store.sync_configured_senders(
        frozenset({"+14165550100", "+14165550200"}),
        {
            "+14165550100": "Alex",
            "+14165550200": "Casey",
        },
        now=10,
    )
    assert store.add_authorized_sender(
        "+14165550300",
        "Jane",
        added_by="+14165550100",
        now=11,
    )

    store.sync_configured_senders(
        frozenset({"+14165550100"}),
        {"+14165550100": "Alex"},
        now=20,
    )

    assert store.is_sender_authorized("+14165550100")
    assert not store.is_sender_authorized("+14165550200")
    assert store.is_sender_authorized("+14165550300")


@pytest.mark.parametrize(
    ("phone_number", "display_name", "added_by"),
    [
        ("4165550100", "Jane", "+14165550100"),
        ("+14165550100", "", "+14165550100"),
        ("+14165550100", "Jane", "4165550100"),
    ],
)
def test_add_authorized_sender_rejects_invalid_values(
    phone_number, display_name, added_by, tmp_path
):
    store = SmsEventStore(tmp_path / "events.sqlite3")

    with pytest.raises(ValueError):
        store.add_authorized_sender(
            phone_number,
            display_name,
            added_by=added_by,
        )


def test_sequential_duplicate_enqueue_preserves_first_event(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")

    assert enqueue_sample(store)
    assert not store.enqueue(
        "event-1",
        "+14165550999",
        "+14165550888",
        "Replacement text must not win",
        now=20,
    )

    event = store.get("event-1")
    assert event is not None
    assert event.sender_number == "+14165550100"
    assert event.target_number == "+14165550200"
    assert event.text == "Buy milk tomorrow"
    assert event.status == "pending"
    assert event.attempts == 0
    assert event.next_attempt_at == 10
    assert event.reply_text is None
    assert event.created_at == 10
    assert event.updated_at == 10


def test_concurrent_duplicate_enqueue_inserts_exactly_once(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _index: enqueue_sample(store), range(16)))

    assert results.count(True) == 1
    assert results.count(False) == 15
    assert store.get("event-1") is not None


def test_events_persist_across_store_restart(tmp_path):
    path = tmp_path / "events.sqlite3"
    first_store = SmsEventStore(path)
    assert enqueue_sample(first_store)

    restarted_store = SmsEventStore(path)
    event = restarted_store.get("event-1")

    assert event is not None
    assert event.text == "Buy milk tomorrow"
    assert restarted_store.claim_next(now=10) is not None


def test_claim_is_exclusive_across_concurrent_callers(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store)

    with ThreadPoolExecutor(max_workers=8) as executor:
        claimed = list(executor.map(lambda _index: store.claim_next(now=10), range(8)))

    claimed_events = [event for event in claimed if event is not None]
    assert len(claimed_events) == 1
    assert claimed_events[0].event_id == "event-1"
    assert claimed_events[0].status == "processing"
    assert claimed_events[0].attempts == 1
    assert store.claim_next(now=10) is None


def test_claims_oldest_due_event_first(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store, "later", now=20)
    assert enqueue_sample(store, "earlier", now=10)

    assert store.claim_next(now=20).event_id == "earlier"  # type: ignore[union-attr]
    assert store.claim_next(now=20).event_id == "later"  # type: ignore[union-attr]


def test_processing_events_are_recovered_after_restart(tmp_path):
    path = tmp_path / "events.sqlite3"
    first_store = SmsEventStore(path)
    assert enqueue_sample(first_store)
    claimed = first_store.claim_next(now=10)
    assert claimed is not None
    assert claimed.attempts == 1

    restarted_store = SmsEventStore(path)
    assert restarted_store.recover_processing(now=20) == 1
    assert restarted_store.recover_processing(now=21) == 0

    recovered = restarted_store.get("event-1")
    assert recovered is not None
    assert recovered.status == "retry"
    assert recovered.attempts == 1
    assert recovered.next_attempt_at == 20
    assert recovered.updated_at == 20

    claimed_again = restarted_store.claim_next(now=20)
    assert claimed_again is not None
    assert claimed_again.status == "processing"
    assert claimed_again.attempts == 2


def test_next_sheet_written_resumes_oldest_unsent_reply_after_restart(tmp_path):
    path = tmp_path / "events.sqlite3"
    store = SmsEventStore(path)
    assert enqueue_sample(store, "first", now=10)
    assert enqueue_sample(store, "second", now=20)

    first_claim = store.claim_next(now=20)
    assert first_claim is not None
    store.mark_sheet_written(first_claim.event_id, "First reply", now=30)
    second_claim = store.claim_next(now=20)
    assert second_claim is not None
    store.mark_sheet_written(second_claim.event_id, "Second reply", now=31)

    restarted_store = SmsEventStore(path)
    first_reply = restarted_store.next_sheet_written()
    assert first_reply is not None
    assert first_reply.event_id == "first"
    assert first_reply.reply_text == "First reply"

    restarted_store.mark_complete("first", now=32)
    second_reply = restarted_store.next_sheet_written()
    assert second_reply is not None
    assert second_reply.event_id == "second"
    assert second_reply.reply_text == "Second reply"

    restarted_store.mark_complete("second", now=33)
    assert restarted_store.next_sheet_written() is None


def test_sheet_written_then_complete_state_transition(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store)
    claimed = store.claim_next(now=10)
    assert claimed is not None

    store.mark_sheet_written("event-1", "Added: Buy milk", now=11)
    sheet_written = store.get("event-1")
    assert sheet_written is not None
    assert sheet_written.status == "sheet_written"
    assert sheet_written.reply_text == "Added: Buy milk"
    assert sheet_written.next_attempt_at is None
    assert sheet_written.updated_at == 11

    store.mark_complete("event-1", now=12)
    complete = store.get("event-1")
    assert complete is not None
    assert complete.status == "complete"
    assert complete.reply_text == "Added: Buy milk"
    assert complete.attempts == 1
    assert complete.updated_at == 12


def test_retry_waits_until_due_and_preserves_reply_state(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store)
    assert store.claim_next(now=10) is not None
    store.mark_sheet_written("event-1", "Added: Buy milk", now=11)

    store.mark_retry("event-1", delay=60, now=12)
    retry = store.get("event-1")
    assert retry is not None
    assert retry.status == "retry"
    assert retry.reply_text == "Added: Buy milk"
    assert retry.next_attempt_at == 72
    assert store.claim_next(now=71.999) is None

    claimed_again = store.claim_next(now=72)
    assert claimed_again is not None
    assert claimed_again.status == "processing"
    assert claimed_again.attempts == 2
    assert claimed_again.reply_text == "Added: Buy milk"
    assert claimed_again.next_attempt_at is None


@pytest.mark.parametrize("from_sheet_written", [False, True])
def test_mark_dead_stops_processing_and_retry(from_sheet_written, tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store)
    assert store.claim_next(now=10) is not None
    if from_sheet_written:
        store.mark_sheet_written("event-1", "Added: Buy milk", now=11)

    store.mark_dead("event-1", now=12)

    dead = store.get("event-1")
    assert dead is not None
    assert dead.status == "dead"
    assert dead.next_attempt_at is None
    assert store.claim_next(now=1000) is None


def test_invalid_transition_and_missing_event_raise(tmp_path):
    store = SmsEventStore(tmp_path / "events.sqlite3")
    assert enqueue_sample(store)

    with pytest.raises(InvalidEventTransitionError, match="expected one of: sheet_written"):
        store.mark_complete("event-1")
    with pytest.raises(KeyError, match="missing"):
        store.mark_dead("missing")
    with pytest.raises(ValueError, match="cannot be negative"):
        store.mark_retry("event-1", delay=-1)
