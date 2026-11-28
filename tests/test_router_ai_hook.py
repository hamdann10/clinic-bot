from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import ai_enquiry
import booking_engine
import google_services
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


async def _send(engine, text: str, *, phone: str = PHONE, mid: str = "wamid.router.ai.1"):
    await engine.process_incoming_message(
        user_phone=phone,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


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


async def test_router_enquiry_uses_one_ai_bubble_and_history(engine, monkeypatch):
    transport = _groq_transport(_reply())
    real_client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(
        booking_engine.httpx, "AsyncClient", lambda **kwargs: real_client
    )
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(
        google_services, "get_clinic_kb", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(
        whatsapp_client, "send_ai_buttons", AsyncMock(return_value={})
    )
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())

    await _send(engine, "hair transplant cost entha?", mid="wamid.router.ai.2")
    await ai_enquiry.drain_background_tasks()

    whatsapp_client.send_ai_buttons.assert_awaited_once()
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert [button["id"] for button in args[2]] == [
        "express_book",
        "ai_services",
        "ai_human",
    ]
    assert session_store.append_ai_turn.call_count == 2
    google_services.upsert_lead.assert_awaited_once()


async def test_router_falls_back_to_default_greeting_on_ai_false(engine, monkeypatch):
    handler = AsyncMock(return_value=False)
    monkeypatch.setattr(booking_engine.ai_enquiry, "handle_free_text", handler)
    greeting = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", greeting)

    await _send(engine, "hello there", mid="wamid.router.ai.3")

    handler.assert_awaited_once()
    greeting.assert_awaited_once_with(PHONE, "Test User")


async def test_router_returns_after_ai_true(engine, monkeypatch):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(booking_engine.ai_enquiry, "handle_free_text", handler)
    greeting = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", greeting)

    await _send(engine, "hello there", mid="wamid.router.ai.4")

    handler.assert_awaited_once()
    greeting.assert_not_awaited()


@pytest.mark.parametrize("case", ["emergency", "doctor", "active_state", "button"])
async def test_priority_regression_never_calls_ai(engine, monkeypatch, doctor_phone, case):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(booking_engine.ai_enquiry, "handle_free_text", handler)

    if case == "emergency":
        await _send(engine, "I have severe bleeding", mid="wamid.priority.1")
    elif case == "doctor":
        doctor_handler = AsyncMock()
        monkeypatch.setattr(engine, "_handle_doctor_followup_command", doctor_handler)
        await _send(
            engine,
            "#FU 9847012345 14d Root Canal",
            phone=doctor_phone,
            mid="wamid.priority.2",
        )
    elif case == "active_state":
        engine.sessions.update_session(PHONE, state="AWAITING_SLOT_CHOICE")
        slot_handler = AsyncMock()
        monkeypatch.setattr(engine, "_handle_confirm_slot", slot_handler)
        await _send(engine, "1", mid="wamid.priority.3")
    else:
        slot_handler = AsyncMock()
        monkeypatch.setattr(engine, "_handle_confirm_slot", slot_handler)
        await _send(engine, "Book (express_book)", mid="wamid.priority.4")

    handler.assert_not_awaited()


async def test_ai_services_button_routes_to_services_menu(engine, monkeypatch):
    services = AsyncMock()
    monkeypatch.setattr(engine, "_send_service_list", services)

    await _send(engine, "See Treatments (ai_services)", mid="wamid.ai.services")

    services.assert_awaited_once_with(PHONE, "Test User")


async def test_ai_human_button_routes_to_handoff(engine, monkeypatch):
    handoff = AsyncMock()
    monkeypatch.setattr(booking_engine.ai_enquiry, "handle_ai_human_button", handoff)

    await _send(engine, "Talk to Reception (ai_human)", mid="wamid.ai.human")

    handoff.assert_awaited_once_with(PHONE, "Test User")


async def test_booking_completion_marks_lead_booked(engine, monkeypatch):
    phone = PHONE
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
    mark_booked = AsyncMock()
    monkeypatch.setattr(google_services, "mark_lead_booked", mark_booked)

    await engine._handle_confirm_slot(phone, "Test User", session, slot_idx=0)
    await ai_enquiry.drain_background_tasks()

    mark_booked.assert_awaited_once_with(phone)


async def test_failing_mark_lead_booked_does_not_break_booking(engine, monkeypatch):
    phone = PHONE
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
    monkeypatch.setattr(
        google_services, "mark_lead_booked", AsyncMock(side_effect=RuntimeError("sheet down"))
    )

    await engine._handle_confirm_slot(phone, "Test User", session, slot_idx=0)
    await ai_enquiry.drain_background_tasks()

    engine.wa.send_interactive_buttons.assert_awaited_once()


async def test_ai_disabled_skips_http_and_uses_default_greeting(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry.settings, "ai_enquiry_enabled", False)
    greeting = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", greeting)
    http_calls = AsyncMock()
    monkeypatch.setattr(ai_enquiry, "call_groq", http_calls)

    await _send(engine, "hello there", mid="wamid.ai.disabled")

    http_calls.assert_not_awaited()
    greeting.assert_awaited_once()


async def test_blank_groq_key_skips_http_and_uses_default_greeting(engine, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(ai_enquiry.settings, "ai_enquiry_enabled", True)
    monkeypatch.setattr(ai_enquiry.settings, "groq_api_key", SecretStr(""))
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "")
    greeting = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", greeting)
    http_calls = AsyncMock()
    monkeypatch.setattr(ai_enquiry, "call_groq", http_calls)

    await _send(engine, "hello there", mid="wamid.ai.nokey")

    http_calls.assert_not_awaited()
    greeting.assert_awaited_once()
