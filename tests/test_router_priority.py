from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import booking_engine


async def _send(engine, text: str, *, phone: str = "919876543210", mid: str = "wamid.router.1"):
    await engine.process_incoming_message(
        user_phone=phone,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


# ---------------------------------------------------------------------------
# Emergency priority
# ---------------------------------------------------------------------------


async def test_emergency_keyword_sends_alert(engine):
    await _send(engine, "I have severe bleeding")

    engine.wa.send_ai_buttons.assert_awaited_once()
    assert "Urgent Medical Alert" in engine.wa.send_ai_buttons.await_args.args[1]
    buttons = engine.wa.send_ai_buttons.await_args.args[2]
    assert buttons == [{"id": "ai_human", "title": "Request Callback"}]


async def test_emergency_takes_priority_over_button_id(engine, monkeypatch):
    button_handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_confirm_slot", button_handler)

    await _send(engine, "emergency (express_book)")

    engine.wa.send_ai_buttons.assert_awaited_once()
    button_handler.assert_not_awaited()


async def test_emergency_button_send_failure_falls_back_to_text(engine):
    engine.wa.send_ai_buttons.side_effect = RuntimeError("send failed")

    await _send(engine, "severe swelling and chest pain")

    engine.wa.send_text.assert_awaited_once()
    assert "Urgent Medical Alert" in engine.wa.send_text.await_args.args[1]


async def test_emergency_does_not_write_google_sheets(engine):
    await _send(engine, "severe swelling and chest pain")

    engine.gws.create_booking_record.assert_not_called()
    engine.gws.add_to_waitlist.assert_not_called()
    engine.gws.create_followup_record.assert_not_called()


# ---------------------------------------------------------------------------
# Doctor commands
# ---------------------------------------------------------------------------


async def test_doctor_followup_command_runs_for_doctor(engine, doctor_phone):
    engine.gws.create_followup_record.return_value = {
        "followup_id": "FU-TEST",
        "user_phone": "919847012345",
    }

    await _send(
        engine,
        "#FU 9847012345 14d Root Canal",
        phone=doctor_phone,
    )

    engine.gws.create_followup_record.assert_called_once()
    kwargs = engine.gws.create_followup_record.call_args.kwargs
    assert kwargs["user_phone"] == "9847012345"
    assert kwargs["interval_days"] == 14
    assert kwargs["service"] == "Root Canal"
    engine.wa.send_text.assert_awaited_once()


async def test_doctor_command_rejected_for_non_doctor(engine, doctor_phone):
    await _send(
        engine,
        "#FU 9847012345 14d Root Canal",
        phone="919000000000",
    )

    engine.gws.create_followup_record.assert_not_called()
    engine.wa.send_text.assert_awaited_once()
    assert "Unauthorized" in engine.wa.send_text.await_args.args[1]


async def test_doctor_off_command_parses_time_range(engine, doctor_phone):
    await _send(
        engine,
        "#DOC_OFF tomorrow 14:00-18:00",
        phone=doctor_phone,
    )

    engine.gws.create_calendar_event.assert_called_once()
    kwargs = engine.gws.create_calendar_event.call_args.kwargs
    assert kwargs["booking_id"] == "DOC-OFF"
    assert kwargs["service"] == "DOCTOR OFF"
    assert "T14:00:00" in kwargs["start_iso"]
    assert "T18:00:00" in kwargs["end_iso"]


# ---------------------------------------------------------------------------
# Interactive button/list id routing
# ---------------------------------------------------------------------------


async def test_express_book_routes_to_express_booking(engine, monkeypatch):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(engine, "_start_express_booking", handler)

    await _send(engine, "Book Consultation (express_book)")

    handler.assert_awaited_once_with("919876543210", "Test User")


async def test_service_button_routes_to_service_handler(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_service_selected", handler)

    await _send(engine, "General Consultation (svc_general)")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "svc_general"


async def test_date_button_routes_to_date_handler(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_date_selected", handler)

    await _send(engine, "Mon, 01 Dec 2026 (date_2026-12-01)")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "2026-12-01"


async def test_slot_button_routes_to_confirm_slot(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_confirm_slot", handler)

    await _send(engine, "9:30 AM (slot_2)")

    handler.assert_awaited_once()
    assert handler.await_args.kwargs["slot_idx"] == 2


async def test_cancel_button_routes_to_cancel_confirmation(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", handler)

    await _send(engine, "Cancel Visit (cancel_ask_BK-ABC123)")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "BK-ABC123"


# ---------------------------------------------------------------------------
# Default fallback
# ---------------------------------------------------------------------------


async def test_unrecognised_text_uses_default_greeting(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", handler)

    await _send(engine, "hello there")

    handler.assert_awaited_once()
    assert handler.await_args.args[0] == "919876543210"
