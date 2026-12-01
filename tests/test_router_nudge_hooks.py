from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import ai_enquiry
import booking_engine
import google_services
import nudge
import scheduler
import session_store
import whatsapp_client


PHONE = "919876543210"


@pytest.fixture(autouse=True)
def block_network():
    """MockTransport is used below; this overrides the global hard block."""
    yield


@pytest.fixture(autouse=True)
def _reset_ai_state():
    ai_enquiry._reset_state_for_tests()
    yield
    ai_enquiry._reset_state_for_tests()


def _reply(**overrides):
    data = {
        "reply_text": "We can help with that.",
        "language": "en",
        "intent": "enquiry",
        "concern_summary": "Wants treatment information.",
        "suggested_service_id": None,
        "handoff_human": False,
    }
    data.update(overrides)
    return data


def _groq_transport(content):
    def handler(request):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(content)}}]},
        )

    return httpx.MockTransport(handler)


def _ai_client(content) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_groq_transport(content))


def _patch_ai_dependencies(monkeypatch, *, send=None, alert=None):
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(google_services, "get_clinic_kb", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(
        whatsapp_client,
        "send_ai_buttons",
        send or AsyncMock(return_value={}),
    )
    monkeypatch.setattr(ai_enquiry, "_alert_reception", alert or AsyncMock())


def _fake_wa_client(send_text: AsyncMock | None = None) -> MagicMock:
    client = MagicMock()
    client.send_text = send_text or AsyncMock()
    return MagicMock(return_value=client)


def _row(db_path, phone: str = PHONE):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT language, concern_summary, suppressed, nudge_sent_at "
            "FROM enquiry_nudges WHERE phone = ?",
            (phone,),
        ).fetchone()
    finally:
        conn.close()


async def _send(engine, text: str, *, phone: str = PHONE, mid: str = "wamid.nudge.1"):
    await engine.process_incoming_message(
        user_phone=phone,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


async def test_enquiry_turn_records_nudge_row(monkeypatch, tmp_session_db):
    _patch_ai_dependencies(monkeypatch)
    client = _ai_client(_reply(language="ml", concern_summary="Hair fall enquiry."))

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hair transplant cost entha?",
        message_id="wamid.record.1",
        client=client,
    )

    assert result is True
    row = _row(tmp_session_db)
    assert row is not None
    assert row[0] == "ml"
    assert row[1] == "Hair fall enquiry."
    assert row[2] == 0
    assert row[3] is None


async def test_out_of_scope_turn_creates_no_row(monkeypatch, tmp_session_db):
    _patch_ai_dependencies(monkeypatch)
    client = _ai_client(_reply(intent="out_of_scope"))

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="what is the weather?",
        message_id="wamid.record.2",
        client=client,
    )

    assert result is True
    assert _row(tmp_session_db) is None


async def test_failed_bubble_send_creates_no_row(monkeypatch, tmp_session_db):
    _patch_ai_dependencies(
        monkeypatch, send=AsyncMock(side_effect=RuntimeError("meta down"))
    )
    client = _ai_client(_reply())

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hair transplant cost entha?",
        message_id="wamid.record.3",
        client=client,
    )

    assert result is False
    assert _row(tmp_session_db) is None


async def test_ready_to_book_suppresses_nudge(monkeypatch, tmp_session_db):
    _patch_ai_dependencies(monkeypatch)
    monkeypatch.setattr(ai_enquiry, "_dispatch_express_book", AsyncMock())
    client = _ai_client(_reply(intent="ready_to_book"))

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="I want to book now",
        message_id="wamid.record.4",
        client=client,
    )

    assert result is True
    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_handoff_suppresses_even_when_bubble_send_fails(
    monkeypatch, tmp_session_db
):
    _patch_ai_dependencies(
        monkeypatch, send=AsyncMock(side_effect=RuntimeError("meta down"))
    )
    client = _ai_client(_reply(handoff_human=True))

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="I need to speak to a human",
        message_id="wamid.record.5",
        client=client,
    )

    assert result is False
    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_ai_human_button_suppresses_nudge(monkeypatch, tmp_session_db):
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    def fake_spawn(coro):
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", _fake_wa_client())

    await ai_enquiry.handle_ai_human_button(PHONE, "Test User")

    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_booking_completion_suppresses_nudge(monkeypatch, tmp_session_db):
    engine = booking_engine.ClinicBookingEngine.__new__(
        booking_engine.ClinicBookingEngine
    )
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
    engine.gws = MagicMock()
    engine.gws.is_slot_available.return_value = True
    engine.gws.create_calendar_event.return_value = "event-test"
    engine.gws.create_booking_record.return_value = {"booking_id": "BK-TEST"}
    engine.wa = MagicMock()
    engine.wa.send_text = AsyncMock()
    engine.wa.send_interactive_buttons = AsyncMock()
    engine.sessions = session_store.LocalSessionStore(tmp_session_db)
    engine._settings_cache = {}
    engine._services_cache = (0.0, [])
    engine._claim_lock = asyncio.Lock()
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())

    await engine._handle_confirm_slot(PHONE, "Test User", session, slot_idx=0)
    await ai_enquiry.drain_background_tasks()

    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_failing_suppress_does_not_break_booking(monkeypatch, tmp_session_db):
    engine = booking_engine.ClinicBookingEngine.__new__(
        booking_engine.ClinicBookingEngine
    )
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
    engine.gws = MagicMock()
    engine.gws.is_slot_available.return_value = True
    engine.gws.create_calendar_event.return_value = "event-test"
    engine.gws.create_booking_record.return_value = {"booking_id": "BK-TEST"}
    engine.wa = MagicMock()
    engine.wa.send_text = AsyncMock()
    engine.wa.send_interactive_buttons = AsyncMock()
    engine.sessions = session_store.LocalSessionStore(tmp_session_db)
    engine._settings_cache = {}
    engine._services_cache = (0.0, [])
    engine._claim_lock = asyncio.Lock()
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    monkeypatch.setattr(
        session_store,
        "suppress_nudge",
        MagicMock(side_effect=RuntimeError("db down")),
    )

    await engine._handle_confirm_slot(PHONE, "Test User", session, slot_idx=0)
    await ai_enquiry.drain_background_tasks()

    engine.wa.send_text.assert_awaited_once()


async def test_nudge_book_suppresses_and_runs_express_book_path(
    engine, monkeypatch, tmp_session_db
):
    confirm = AsyncMock()
    monkeypatch.setattr(engine, "_handle_confirm_slot", confirm)

    await _send(engine, "Book Consultation (nudge_book)", mid="wamid.nudge.book")

    confirm.assert_awaited_once()
    assert confirm.await_args.args[:2] == (PHONE, "Test User")
    assert confirm.await_args.kwargs["slot_idx"] == 0
    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_nudge_callback_upserts_lead_alerts_and_acks(
    engine, monkeypatch, tmp_session_db
):
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    def fake_spawn(coro):
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    alert = AsyncMock()
    monkeypatch.setattr(ai_enquiry, "_alert_reception", alert)
    send_text = AsyncMock()
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", _fake_wa_client(send_text)
    )

    await _send(engine, "Request Callback (nudge_callback)", mid="wamid.nudge.call")

    upsert.assert_called_once_with(PHONE, "Test User", status="Callback Requested")
    alert.assert_awaited_once()
    assert "follow-up nudge" in alert.await_args.args[2]
    send_text.assert_awaited_once_with(PHONE, nudge.callback_ack_text("en"))
    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


async def test_nudge_later_sends_warm_reply_and_suppresses(
    engine, monkeypatch, tmp_session_db
):
    confirm = AsyncMock()
    monkeypatch.setattr(engine, "_handle_confirm_slot", confirm)
    send_text = AsyncMock()
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", _fake_wa_client(send_text)
    )

    await _send(engine, "Not Now (nudge_later)", mid="wamid.nudge.later")

    send_text.assert_awaited_once_with(PHONE, nudge.later_text("en"))
    confirm.assert_not_awaited()
    row = _row(tmp_session_db)
    assert row is not None
    assert row[2] == 1


@pytest.mark.parametrize(
    "button_id",
    [
        "nudge_book",
        "nudge_callback",
        "nudge_later",
        "express_book",
        "ai_services",
        "ai_human",
    ],
)
def test_button_pattern_matches_new_and_existing_ids(button_id: str):
    assert booking_engine.BUTTON_ID_PATTERN.match(button_id)


async def test_nudge_hook_failure_does_not_block_ai_reply(monkeypatch):
    send = AsyncMock(return_value={})
    _patch_ai_dependencies(monkeypatch, send=send)
    monkeypatch.setattr(
        session_store,
        "record_enquiry_activity",
        MagicMock(side_effect=RuntimeError("db down")),
    )
    client = _ai_client(_reply())

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hair transplant cost entha?",
        message_id="wamid.record.6",
        client=client,
    )

    assert result is True
    send.assert_awaited_once()


async def test_full_lifecycle_is_sticky(monkeypatch, tmp_session_db):
    base = datetime(2026, 1, 1, 12, 0, 0)
    session_store.record_enquiry_activity(
        PHONE,
        "Test User",
        "en",
        "Wants a consultation.",
        now=base - timedelta(minutes=16),
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)
    monkeypatch.setattr(scheduler.asyncio, "sleep", AsyncMock())

    first = await scheduler.run_nudge_pass(now=base)
    assert first.sent == 1

    send_text = AsyncMock()
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", _fake_wa_client(send_text)
    )
    await nudge.handle_nudge_later(PHONE)
    send_text.assert_awaited_once_with(PHONE, nudge.later_text("en"))

    later = await scheduler.run_nudge_pass(now=base + timedelta(hours=1))
    assert later.due == 0

    session_store.record_enquiry_activity(
        PHONE,
        "Test User",
        "en",
        "New enquiry.",
        now=base + timedelta(hours=2),
    )
    revived = await scheduler.run_nudge_pass(now=base + timedelta(hours=3))
    assert revived.due == 0
    assert send.await_count == 1


@pytest.mark.parametrize("case", ["emergency", "doctor", "active_state", "button"])
async def test_priority_regression_never_calls_ai(
    engine, monkeypatch, doctor_phone, case
):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", handler)

    if case == "emergency":
        await _send(engine, "I have severe bleeding", mid="wamid.priority.n1")
    elif case == "doctor":
        monkeypatch.setattr(engine, "_handle_doctor_followup_command", AsyncMock())
        await _send(
            engine,
            "#FU 9847012345 14d Root Canal",
            phone=doctor_phone,
            mid="wamid.priority.n2",
        )
    elif case == "active_state":
        engine.sessions.update_session(PHONE, state="AWAITING_SLOT_CHOICE")
        monkeypatch.setattr(engine, "_handle_confirm_slot", AsyncMock())
        await _send(engine, "1", mid="wamid.priority.n3")
    else:
        monkeypatch.setattr(engine, "_handle_confirm_slot", AsyncMock())
        await _send(engine, "Book (express_book)", mid="wamid.priority.n4")

    handler.assert_not_awaited()
