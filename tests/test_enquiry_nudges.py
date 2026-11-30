from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest

import session_store
from session_store import LocalSessionStore


PHONE = "919876543210"
OTHER_PHONE = "919000000001"


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime) -> str:
    return _to_naive_utc(value).strftime("%Y-%m-%dT%H:%M:%S")


def _fetch_rows(db_path, phone: Optional[str] = None) -> list:
    store = LocalSessionStore(db_path)
    with store._connect() as conn:
        if phone is None:
            rows = conn.execute("SELECT * FROM enquiry_nudges ORDER BY phone").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM enquiry_nudges WHERE phone = ?", (phone,)
            ).fetchall()
    return [{k: row[k] for k in row.keys()} for row in rows]


def test_nudge_constants_are_exported():
    assert session_store.NUDGE_DEFAULT_DELAY_MINUTES == 15
    assert session_store.NUDGE_MAX_AGE_HOURS == 23
    assert tuple(session_store.NUDGE_LANGUAGES) == ("en", "ml", "manglish")
    assert session_store.NUDGE_EPOCH_SENTINEL == "1970-01-01T00:00:00"


def test_init_creates_enquiry_nudges_table_and_index_idempotently(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)
    store._init_db()
    store._init_db()

    with store._connect() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='enquiry_nudges'"
        ).fetchall()
        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_enquiry_nudges_due'"
        ).fetchall()

    assert len(tables) == 1
    assert len(indexes) == 1


def test_upgrade_from_legacy_schema_keeps_existing_rows(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)
    with store._connect() as conn:
        conn.execute("DROP TABLE enquiry_nudges")
        conn.execute("DELETE FROM ai_history")
        conn.execute(
            "INSERT INTO ai_history (phone, role, content, created_at) VALUES (?, ?, ?, ?)",
            (PHONE, "user", "old-chat", "2026-11-28T09:00:00"),
        )
        conn.commit()
    store._init_db()

    with store._connect() as conn:
        history = conn.execute(
            "SELECT content FROM ai_history WHERE phone = ?", (PHONE,)
        ).fetchall()
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='enquiry_nudges'"
        ).fetchall()

    assert len(history) == 1
    assert history[0]["content"] == "old-chat"
    assert len(tables) == 1


def test_record_creates_pending_enquiry_row(tmp_session_db):
    now = datetime(2026, 11, 28, 9, 45, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu Raj", "en", "hair transplant cost", now=now)

    rows = _fetch_rows(tmp_session_db, PHONE)
    assert len(rows) == 1
    row = rows[0]
    assert row["phone"] == PHONE
    assert row["whatsapp_name"] == "Anu Raj"
    assert row["language"] == "en"
    assert row["concern_summary"] == "hair transplant cost"
    assert row["last_enquiry_at"] == "2026-11-28T09:45:00"
    assert row["nudge_sent_at"] is None
    assert row["suppressed"] == 0


def test_second_record_refreshes_enquiry_and_keeps_single_row(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu Raj", "en", "first concern", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    session_store.record_enquiry_activity(PHONE, "Anu Raj", "en", "second concern", now=datetime(2026, 11, 28, 11, 0, 0, tzinfo=timezone.utc))

    rows = _fetch_rows(tmp_session_db, PHONE)
    assert len(rows) == 1
    assert rows[0]["last_enquiry_at"] == "2026-11-28T11:00:00"
    assert rows[0]["concern_summary"] == "second concern"


def test_empty_name_and_concern_do_not_overwrite_stored_values(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu Raj", "en", "kept concern", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    session_store.record_enquiry_activity(PHONE, "", "en", "", now=datetime(2026, 11, 28, 11, 0, 0, tzinfo=timezone.utc))

    row = _fetch_rows(tmp_session_db, PHONE)[0]
    assert row["whatsapp_name"] == "Anu Raj"
    assert row["concern_summary"] == "kept concern"
    assert row["last_enquiry_at"] == "2026-11-28T11:00:00"


def test_language_is_overwritten_on_new_enquiry(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c1", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    session_store.record_enquiry_activity(PHONE, "Anu", "ml", "c2", now=datetime(2026, 11, 28, 11, 0, 0, tzinfo=timezone.utc))

    assert _fetch_rows(tmp_session_db, PHONE)[0]["language"] == "ml"


def test_mark_nudge_sent_then_new_record_resets_sent_flag(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    assert session_store.mark_nudge_sent(PHONE, now=datetime(2026, 11, 28, 9, 40, 0, tzinfo=timezone.utc)) is True
    assert session_store.mark_nudge_sent(PHONE, now=datetime(2026, 11, 28, 9, 41, 0, tzinfo=timezone.utc)) is False

    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c2", now=datetime(2026, 11, 28, 11, 0, 0, tzinfo=timezone.utc))
    row = _fetch_rows(tmp_session_db, PHONE)[0]
    assert row["nudge_sent_at"] is None
    assert row["last_enquiry_at"] == "2026-11-28T11:00:00"


def test_record_never_clears_suppression(tmp_session_db):
    session_store.suppress_nudge(PHONE)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))

    row = _fetch_rows(tmp_session_db, PHONE)[0]
    assert row["suppressed"] == 1


def test_invalid_language_raises_and_writes_nothing(tmp_session_db):
    with pytest.raises(ValueError, match="invalid_language"):
        session_store.record_enquiry_activity(PHONE, "Anu", "fr", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))

    assert _fetch_rows(tmp_session_db, PHONE) == []


def test_phone_digits_are_normalized_and_empty_phone_rejected(tmp_session_db):
    session_store.record_enquiry_activity("+91 98765-43210", "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    assert _fetch_rows(tmp_session_db, PHONE) != []

    with pytest.raises(ValueError, match="invalid_phone"):
        session_store.record_enquiry_activity("", "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))


def test_suppress_nudge_sets_existing_row_and_inserts_missing(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    session_store.suppress_nudge(PHONE)
    rows = _fetch_rows(tmp_session_db, PHONE)
    assert rows[0]["suppressed"] == 1

    session_store.suppress_nudge(OTHER_PHONE)
    others = [r for r in _fetch_rows(tmp_session_db) if r["phone"] == OTHER_PHONE]
    assert len(others) == 1
    assert others[0]["suppressed"] == 1
    assert others[0]["last_enquiry_at"] == "1970-01-01T00:00:00"
    assert others[0]["nudge_sent_at"] is None


def test_suppress_nudge_is_idempotent(tmp_session_db):
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc))
    session_store.suppress_nudge(PHONE)
    session_store.suppress_nudge(PHONE)

    rows = _fetch_rows(tmp_session_db, PHONE)
    assert len(rows) == 1
    assert rows[0]["suppressed"] == 1


def test_get_due_returns_enquiry_exactly_at_delay_boundary(tmp_session_db):
    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 45, 0, tzinfo=timezone.utc))
    due = session_store.get_due_enquiry_nudges(now=now)
    assert [c.phone for c in due] == [PHONE]


def test_get_due_excludes_enquiry_just_before_delay_boundary(tmp_session_db):
    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 45, 1, tzinfo=timezone.utc))
    assert session_store.get_due_enquiry_nudges(now=now) == []


def test_get_due_respects_23h_age_window(tmp_session_db):
    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 27, 11, 1, 0, tzinfo=timezone.utc))
    assert [c.phone for c in session_store.get_due_enquiry_nudges(now=now)] == [PHONE]

    session_store.record_enquiry_activity(OTHER_PHONE, "B", "en", "c", now=datetime(2026, 11, 27, 11, 0, 0, tzinfo=timezone.utc))
    assert OTHER_PHONE not in [c.phone for c in session_store.get_due_enquiry_nudges(now=now)]


def test_get_due_excludes_suppressed_sent_and_sentinel_rows(tmp_session_db):
    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=datetime(2026, 11, 28, 9, 30, 0, tzinfo=timezone.utc))
    session_store.mark_nudge_sent(PHONE, now=now)

    session_store.record_enquiry_activity(OTHER_PHONE, "B", "en", "c", now=datetime(2026, 11, 28, 9, 20, 0, tzinfo=timezone.utc))
    session_store.suppress_nudge(OTHER_PHONE)

    session_store.suppress_nudge("919000000009")

    assert session_store.get_due_enquiry_nudges(now=now) == []


def test_get_due_orders_ascending_and_honours_limit(tmp_session_db):
    base = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=base - timedelta(minutes=30))
    session_store.record_enquiry_activity(OTHER_PHONE, "B", "en", "c", now=base - timedelta(minutes=20))
    session_store.record_enquiry_activity("919000000009", "C", "en", "c", now=base - timedelta(minutes=15))

    due = session_store.get_due_enquiry_nudges(now=base, limit=2)
    assert [c.phone for c in due] == [PHONE, OTHER_PHONE]

    all_due = session_store.get_due_enquiry_nudges(now=base)
    assert len(all_due) == 3


def test_get_due_invalid_window_raises(tmp_session_db):
    now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="invalid_window"):
        session_store.get_due_enquiry_nudges(delay_minutes=0, now=now)
    with pytest.raises(ValueError, match="invalid_window"):
        session_store.get_due_enquiry_nudges(max_age_hours=0, now=now)


def test_mark_nudge_sent_is_at_most_once(tmp_session_db):
    now = datetime(2026, 11, 28, 9, 40, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=now)

    assert session_store.mark_nudge_sent(PHONE, now=now) is True
    assert session_store.mark_nudge_sent(PHONE, now=now) is False
    assert session_store.mark_nudge_sent("919000000099", now=now) is False

    session_store.suppress_nudge(OTHER_PHONE)
    assert session_store.mark_nudge_sent(OTHER_PHONE, now=now) is False


def test_get_enquiry_language_returns_stored_or_default(tmp_session_db):
    now = datetime(2026, 11, 28, 9, 0, 0, tzinfo=timezone.utc)
    session_store.record_enquiry_activity(PHONE, "Anu", "en", "c", now=now)
    assert session_store.get_enquiry_language(PHONE) == "en"

    session_store.record_enquiry_activity(OTHER_PHONE, "B", "ml", "c", now=now)
    assert session_store.get_enquiry_language(OTHER_PHONE) == "ml"

    assert session_store.get_enquiry_language("919000000777") == "en"
