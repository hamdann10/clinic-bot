from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import ai_enquiry
import google_services
import session_store
import whatsapp_client

PHONE = "919876543210"
BOOKING = {
    "booking_id": "BK-123",
    "appointment_date": "2026-12-03",
    "start_iso": "2026-12-03T10:00:00+05:30",
    "service": "General Consultation",
}


def _reply(**overrides) -> ai_enquiry.AIReply:
    data = {
        "reply_text": "Sure, I can help with that.",
        "language": "en",
        "intent": "cancel_booking",
        "concern_summary": "Wants to change the appointment.",
        "suggested_service_id": None,
        "handoff_human": False,
    }
    data.update(overrides)
    return ai_enquiry.AIReply.model_validate(data)


class _FakeRouter:
    def __init__(self, booking):
        self.gws = MagicMock()
        self.gws.get_active_booking_for_user = MagicMock(return_value=booking)
        self._handle_ask_cancel_confirmation = AsyncMock()
        self._handle_start_reschedule = AsyncMock()


def _patch(monkeypatch, reply: ai_enquiry.AIReply) -> None:
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(google_services, "get_clinic_kb", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_enquiry, "call_groq", AsyncMock(return_value=reply))


async def _run() -> bool:
    return await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="innu varan pattilla",
        message_id="wamid.intent.1",
        client=None,
    )


async def test_ai_cancel_booking_routes_to_cancel_handler(monkeypatch):
    router = _FakeRouter(BOOKING)
    ai_enquiry._ACTIVE_ROUTER = router
    _patch(monkeypatch, _reply(intent="cancel_booking"))

    result = await _run()

    assert result is True
    router._handle_ask_cancel_confirmation.assert_awaited_once_with(
        PHONE, "Test User", "BK-123"
    )
    router._handle_start_reschedule.assert_not_awaited()
    whatsapp_client.send_ai_buttons.assert_not_awaited()
    google_services.upsert_lead.assert_not_awaited()


async def test_ai_reschedule_booking_routes_to_reschedule_handler(monkeypatch):
    router = _FakeRouter(BOOKING)
    ai_enquiry._ACTIVE_ROUTER = router
    _patch(monkeypatch, _reply(intent="reschedule_booking"))

    result = await _run()

    assert result is True
    router._handle_start_reschedule.assert_awaited_once_with(
        PHONE, "Test User", "BK-123"
    )
    router._handle_ask_cancel_confirmation.assert_not_awaited()
    whatsapp_client.send_ai_buttons.assert_not_awaited()


async def test_ai_cancel_without_active_booking_sends_normal_reply(monkeypatch):
    router = _FakeRouter(None)
    ai_enquiry._ACTIVE_ROUTER = router
    _patch(monkeypatch, _reply(intent="cancel_booking"))

    result = await _run()

    assert result is True
    router._handle_ask_cancel_confirmation.assert_not_awaited()
    whatsapp_client.send_ai_buttons.assert_awaited_once()
