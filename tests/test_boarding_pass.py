from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import booking_engine
import google_services
import session_store
import ux_copy

PHONE = "919876543210"


async def _send(engine, text: str, *, mid: str = "wamid.bp.1"):
    await engine.process_incoming_message(
        user_phone=PHONE,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


def _seed_slot_session(engine, *, service: str = "General Consultation"):
    engine.sessions.update_session(
        PHONE,
        state="AWAITING_SLOT_CHOICE",
        pending_service=service,
        pending_duration_mins=30,
        pending_date="2026-12-03",
        offered_slots=[
            {
                "date": "2026-12-03",
                "start_time": "10:00",
                "end_time": "10:30",
                "display_time": "10:00 AM",
                "start_iso": "2026-12-03T10:00:00+05:30",
                "end_iso": "2026-12-03T10:30:00+05:30",
                "period": "MORNING",
            }
        ],
    )


def _patch_booking(engine, monkeypatch, *, booking_id: str = "BK-NEW123"):
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt-1"
    engine.gws.create_booking_record = lambda **k: {"booking_id": booking_id}
    engine.gws.get_booking_by_id = lambda *a, **k: None
    engine.gws.mark_booking_cancelled = lambda *a, **k: None
    engine.gws.cancel_calendar_event = lambda *a, **k: None


async def _book(engine, monkeypatch, *, service: str = "General Consultation"):
    _patch_booking(engine, monkeypatch)
    _seed_slot_session(engine, service=service)
    await engine._handle_confirm_slot(
        PHONE, "Test User", engine.sessions.get_session(PHONE), slot_idx=0
    )


def _card(engine) -> str:
    assert engine.wa.send_text.await_count == 1
    return engine.wa.send_text.await_args.args[1]


async def test_fresh_booking_confirmation_is_plain_text(engine, monkeypatch):
    await _book(engine, monkeypatch)

    engine.wa.send_interactive_buttons.assert_not_awaited()
    engine.wa.send_ai_buttons.assert_not_awaited()
    assert engine.wa.send_text.await_count == 1


async def test_card_opens_with_booking_confirmed_header(engine, monkeypatch):
    await _book(engine, monkeypatch)
    card = _card(engine)

    lines = card.splitlines()
    assert lines[0] == "✅ *BOOKING CONFIRMED*"
    assert lines[1] == "See you soon, *Test*!"


async def test_card_keeps_booking_facts(engine, monkeypatch):
    await _book(engine, monkeypatch, service="Hair Transplant Consultation")
    card = _card(engine)

    assert "Hair Transplant Consultation" in card
    assert "10:00 AM" in card
    assert "03 Dec" in card or "3 Dec" in card
    assert "BK-NEW123" in card


async def test_card_ends_with_update_footer(engine, monkeypatch):
    await _book(engine, monkeypatch)
    card = _card(engine)

    assert card.splitlines()[-1] == ux_copy.FOOTER_LINE


async def test_card_contains_no_cancel_prompt(engine, monkeypatch):
    await _book(engine, monkeypatch)
    card = _card(engine)

    assert "cancel" not in card.lower()


async def test_helpline_footer_present_once_when_configured(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "+91 98470 00000")
    await _book(engine, monkeypatch)
    card = _card(engine)

    assert card.count("Need help? Call +91 98470 00000") == 1
    assert card.splitlines()[-3] == "Need help? Call +91 98470 00000"
    assert card.splitlines()[-2] == ""
    assert card.splitlines()[-1] == ux_copy.FOOTER_LINE


async def test_helpline_footer_absent_when_blank(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "")
    await _book(engine, monkeypatch)
    card = _card(engine)

    assert "Need help?" not in card


async def test_maps_line_only_when_configured(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "")
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    await _book(engine, monkeypatch)
    assert "Clinic Location" not in _card(engine)

    engine.wa.send_text.reset_mock()
    engine.sessions.reset_session(PHONE)
    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "https://maps.example/clinic")
    await _book(engine, monkeypatch)
    assert "https://maps.example/clinic" in _card(engine)


async def test_waitlist_recovery_uses_same_card(engine, monkeypatch):
    _patch_booking(engine, monkeypatch, booking_id="BK-WAIT123")
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    engine.sessions.update_session(
        PHONE,
        state="AWAITING_WAITLIST_CLAIM",
        pending_service="General Consultation",
        offered_slots=[
            {
                "date": "2026-12-04",
                "start_time": "11:00",
                "end_time": "11:30",
                "display_time": "11:00 AM",
                "start_iso": "2026-12-04T11:00:00+05:30",
                "end_iso": "2026-12-04T11:30:00+05:30",
                "service": "General Consultation",
                "waitlist_row_idx": None,
            }
        ],
    )

    await engine._handle_claim_waitlist(
        PHONE, "Test User", engine.sessions.get_session(PHONE)
    )

    assert engine.wa.send_text.await_count == 1
    card = engine.wa.send_text.await_args.args[1]
    assert card.splitlines()[-1] == ux_copy.FOOTER_LINE
    assert "cancel" not in card.lower()


@pytest.mark.parametrize("text", ["cancel", "CANCEL", "  cancel appointment  "])
async def test_typed_cancel_still_reaches_cancel_handler(engine, monkeypatch, text):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", handler)
    engine.gws.get_active_booking_for_user = lambda **k: {"booking_id": "BK-OLD"}

    await _send(engine, text)

    handler.assert_awaited_once()


@pytest.mark.parametrize(
    "text", ["reschedule", "please change my appointment", "postpone my visit"]
)
async def test_update_intent_reaches_reschedule_handler_for_booked_patient(
    engine, monkeypatch, text
):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_start_reschedule", handler)
    engine.gws.get_active_booking_for_user = lambda **k: {"booking_id": "BK-OLD"}

    await _send(engine, text, mid=f"wamid.bp.{text[:5]}")

    handler.assert_awaited_once()
