from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import ai_enquiry
import google_services
import session_store
from session_store import LocalSessionStore


PHONE = "919876543210"
OTHER_PHONE = "919000000001"


def _store(db_path) -> LocalSessionStore:
    return LocalSessionStore(db_path)


def test_init_is_idempotent_and_creates_one_history_table(tmp_session_db):
    store = _store(tmp_session_db)

    store._init_db()
    store._init_db()

    with store._connect() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ai_history'"
        ).fetchall()
        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_ai_history_phone_id'"
        ).fetchall()

    assert len(tables) == 1
    assert len(indexes) == 1


def test_append_and_get_return_oldest_to_newest(tmp_session_db):
    store = _store(tmp_session_db)

    store.append_ai_turn(PHONE, "user", "hello")
    store.append_ai_turn(PHONE, "assistant", "hi there")

    assert store.get_ai_history(PHONE) == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]


def test_only_last_six_messages_are_kept(tmp_session_db):
    store = _store(tmp_session_db)

    for index in range(8):
        store.append_ai_turn(PHONE, "user", f"message-{index}")

    history = store.get_ai_history(PHONE)

    assert [item["content"] for item in history] == [
        "message-2",
        "message-3",
        "message-4",
        "message-5",
        "message-6",
        "message-7",
    ]


def test_six_message_cap_is_per_phone(tmp_session_db):
    store = _store(tmp_session_db)

    for index in range(8):
        store.append_ai_turn(PHONE, "user", f"a-{index}")
    store.append_ai_turn(OTHER_PHONE, "user", "b-0")
    store.append_ai_turn(OTHER_PHONE, "assistant", "b-1")

    assert len(store.get_ai_history(PHONE)) == 6
    assert store.get_ai_history(OTHER_PHONE) == [
        {"role": "user", "content": "b-0"},
        {"role": "assistant", "content": "b-1"},
    ]


def test_reset_clears_only_requested_phone(tmp_session_db):
    store = _store(tmp_session_db)

    store.append_ai_turn(PHONE, "user", "a")
    store.append_ai_turn(OTHER_PHONE, "user", "b")

    store.reset_ai_history(PHONE)

    assert store.get_ai_history(PHONE) == []
    assert store.get_ai_history(OTHER_PHONE) == [{"role": "user", "content": "b"}]


def test_content_is_truncated_and_empty_content_is_noop(tmp_session_db):
    store = _store(tmp_session_db)

    store.append_ai_turn(PHONE, "user", "x" * 600)
    store.append_ai_turn(PHONE, "assistant", "   ")

    history = store.get_ai_history(PHONE)

    assert len(history) == 1
    assert len(history[0]["content"]) == session_store.AI_HISTORY_MAX_CONTENT_CHARS
    assert history[0]["content"] == "x" * 500


def test_invalid_role_raises_and_writes_nothing(tmp_session_db):
    store = _store(tmp_session_db)

    with pytest.raises(ValueError, match="invalid_role"):
        store.append_ai_turn(PHONE, "system", "nope")

    assert store.get_ai_history(PHONE) == []


def test_wal_and_busy_timeout_are_enabled(tmp_session_db):
    store = _store(tmp_session_db)

    with store._connect() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]

    assert str(journal_mode).lower() == "wal"
    assert int(busy_timeout) == 5000


def test_existing_session_tables_are_unchanged(tmp_session_db):
    store = _store(tmp_session_db)

    with store._connect() as conn:
        session_columns = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        ]
        missed_call_columns = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(missed_calls)").fetchall()
        ]

    assert session_columns == [
        "user_phone",
        "patient_name",
        "state",
        "pending_date",
        "pending_time_pref",
        "pending_service",
        "pending_duration_mins",
        "reschedule_booking_id",
        "offered_slots_json",
        "last_message_id",
        "updated_at",
    ]
    assert missed_call_columns == [
        "caller_phone",
        "last_alert_at",
        "total_calls",
    ]


def test_module_level_history_api_uses_configured_db(tmp_session_db):
    session_store.append_ai_turn(PHONE, "user", "module-level")
    session_store.append_ai_turn(PHONE, "assistant", "reply")

    assert session_store.get_ai_history(PHONE) == [
        {"role": "user", "content": "module-level"},
        {"role": "assistant", "content": "reply"},
    ]

    session_store.reset_ai_history(PHONE)

    assert session_store.get_ai_history(PHONE) == []


async def test_booking_completion_clears_ai_history(engine, monkeypatch):
    phone = PHONE
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    engine.sessions.append_ai_turn(phone, "user", "I want to book")
    engine.sessions.append_ai_turn(phone, "assistant", "Sure, choose a slot")

    session = {
        "offered_slots": [
            {
                "date": "2026-12-01",
                "start_time": "09:00",
                "end_time": "09:30",
                "start_iso": "2026-12-01T09:00:00+05:30",
                "end_iso": "2026-12-01T09:30:00+05:30",
                "display_time": "9:00 AM",
            }
        ],
        "pending_service": "General Consultation",
        "reschedule_booking_id": "",
    }
    engine.gws.is_slot_available.return_value = True
    engine.gws.create_calendar_event.return_value = "event-test"
    engine.gws.create_booking_record.return_value = {"booking_id": "BK-TEST"}

    await engine._handle_confirm_slot(phone, "Test User", session, slot_idx=0)
    await ai_enquiry.drain_background_tasks()

    assert engine.sessions.get_ai_history(phone) == []
    engine.wa.send_interactive_buttons.assert_awaited_once()
