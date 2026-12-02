from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import ai_enquiry
import booking_engine
import ux_copy

PHONE = "919876543210"


async def _send(engine, text: str, *, name: str = "Test User", mid: str = "wamid.qr.1"):
    await engine.process_incoming_message(
        user_phone=PHONE,
        profile_name=name,
        message_id=mid,
        message_text=text,
    )


def _services():
    return [
        {
            "service_id": "svc_general",
            "service_name": "General Consultation",
            "duration_mins": 30,
            "description": "Doctor checkup",
        }
    ]


async def test_turn_one_greeting_is_two_buttons_and_exact_body(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "hi", name="Hamdan N")

    engine.wa.send_ai_buttons.assert_awaited_once()
    args = engine.wa.send_ai_buttons.await_args.args
    assert args[1] == (
        "Hi Hamdan! 👋 Welcome to our clinic. Ask me anything about treatments or "
        "pricing, or tap below:"
    )
    assert args[2] == [
        {"id": "express_book", "title": "Book Consultation"},
        {"id": "ai_services", "title": "See Treatments"},
    ]


async def test_turn_one_greeting_without_name(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "hi", name="😀")

    assert engine.wa.send_ai_buttons.await_args.args[1].startswith("Hi there!")


async def test_default_fallback_uses_same_greeting(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "something unrelated", name="Hamdan N")

    assert engine.wa.send_ai_buttons.await_args.args[2] == ux_copy.greeting_buttons()


async def test_greeting_send_failure_falls_back_to_plain_text(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None
    engine.wa.send_ai_buttons.side_effect = RuntimeError("send failed")

    await _send(engine, "hi", name="Hamdan N")

    engine.wa.send_text.assert_awaited_once()
    assert "Which day would you like to book" in engine.wa.send_text.await_args.args[1]


async def test_services_list_has_no_footer(engine):
    engine._services_cache = (0.0, _services())
    engine.gws.get_active_booking_for_user.return_value = None

    await engine._send_service_list(PHONE, "Test User")

    kwargs = engine.wa.send_interactive_list.await_args.kwargs
    assert "footer_text" not in kwargs or kwargs.get("footer_text") is None


async def test_date_list_has_no_footer(engine):
    engine._get_next_open_dates = lambda count=7: [
        {"id": "date_2026-12-03", "title": "Thu, 03 Dec", "description": "Open"}
    ]

    await engine._send_more_dates_list(PHONE, "Test User", {"pending_service": "General Consultation"})

    kwargs = engine.wa.send_interactive_list.await_args.kwargs
    assert "footer_text" not in kwargs or kwargs.get("footer_text") is None


def _slot_session():
    return {
        "pending_date": "2026-12-03",
        "pending_service": "General Consultation",
        "offered_slots": [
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
    }


async def test_time_list_has_no_footer(engine):
    await engine._send_slot_list_for_day(PHONE, "Test User", _slot_session())

    kwargs = engine.wa.send_interactive_list.await_args.kwargs
    assert "footer_text" not in kwargs or kwargs.get("footer_text") is None


async def test_no_slots_waitlist_prompt_has_no_footer(engine, monkeypatch):
    engine.compute_open_slots = lambda **kwargs: []
    session = {
        "pending_service": "General Consultation",
        "pending_duration_mins": 30,
        "reschedule_booking_id": "",
    }

    await engine._handle_date_selected(PHONE, "Test User", "2026-12-03")
    # _handle_date_selected reads the live session; seed it and retry if needed.
    if engine.wa.send_interactive_buttons.await_count == 0:
        engine.sessions.update_session(PHONE, **session)
        await engine._handle_date_selected(PHONE, "Test User", "2026-12-03")

    kwargs = engine.wa.send_interactive_buttons.await_args.kwargs
    assert "footer_text" not in kwargs or kwargs.get("footer_text") is None


async def test_emergency_has_one_request_callback_and_priority(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=True))

    await _send(engine, "severe bleeding")

    engine.wa.send_ai_buttons.assert_awaited_once()
    ai_enquiry.handle_free_text.assert_not_awaited()
    args = engine.wa.send_ai_buttons.await_args.args
    assert "Urgent Medical Alert" in args[1]
    assert args[2] == [{"id": "ai_human", "title": "Request Callback"}]


async def test_emergency_button_failure_falls_back(engine):
    engine.wa.send_ai_buttons.side_effect = RuntimeError("send failed")

    await _send(engine, "severe bleeding")

    engine.wa.send_text.assert_awaited_once()
    assert "Urgent Medical Alert" in engine.wa.send_text.await_args.args[1]


async def test_no_talk_to_reception_anywhere(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "hi")
    engine._services_cache = (0.0, _services())
    await engine._send_service_list(PHONE, "Test User")
    engine._get_next_open_dates = lambda count=7: [
        {"id": "date_x", "title": "Thu", "description": ""}
    ]
    await engine._send_more_dates_list(PHONE, "Test User", {"pending_service": "General Consultation"})
    await engine._send_slot_list_for_day(PHONE, "Test User", _slot_session())

    payloads = list(engine.wa.send_ai_buttons.await_args_list) + list(
        engine.wa.send_interactive_buttons.await_args_list
    ) + list(engine.wa.send_interactive_list.await_args_list)
    assert payloads
    for call in payloads:
        assert "Talk to Reception" not in str(call)


async def test_greeting_with_active_booking_sends_summary_and_two_buttons(engine, monkeypatch):
    ai = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", ai)
    monkeypatch.setattr(
        booking_engine, "_format_pretty_date", lambda _value: "Thu, 03 Dec"
    )
    engine.gws.get_active_booking_for_user.return_value = {
        "booking_id": "BK-123",
        "appointment_date": "2026-12-03",
        "start_iso": "2026-12-03T10:00:00+05:30",
        "service": "General Consultation",
    }

    await _send(engine, "hi", name="Hamdan N")

    ai.assert_not_awaited()
    engine.wa.send_ai_buttons.assert_not_awaited()
    kwargs = engine.wa.send_interactive_buttons.await_args.kwargs
    assert kwargs["body_text"] == (
        "Hi Hamdan! 👋 You're booked for *General Consultation* on "
        "*Thu, 03 Dec* at *10:00 AM* (_Ref: BK-123_). How can I help you today?"
    )
    assert kwargs["buttons"] == [
        ("resched_start_BK-123", "Reschedule"),
        ("cancel_ask_BK-123", "Cancel"),
    ]


@pytest.mark.parametrize(
    "phrase",
    [
        "cancel",
        "cancle",
        "cancel the appointment",
        "cancel my booking",
        "cancel visit",
    ],
)
async def test_typed_cancel_phrases_route_to_cancel_handler(
    engine, monkeypatch, phrase
):
    cancel = AsyncMock()
    ai = AsyncMock(return_value=True)
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", cancel)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", ai)
    engine.gws.get_active_booking_for_user.return_value = {"booking_id": "BK-OLD"}

    await _send(engine, phrase)

    cancel.assert_awaited_once()
    assert cancel.await_args.kwargs["booking_id"] == "BK-OLD"
    ai.assert_not_awaited()


@pytest.mark.parametrize(
    "phrase",
    ["reschedule", "change my appointment", "move my booking"],
)
async def test_typed_reschedule_phrases_route_to_reschedule_handler(
    engine, monkeypatch, phrase
):
    reschedule = AsyncMock()
    ai = AsyncMock(return_value=True)
    monkeypatch.setattr(engine, "_handle_start_reschedule", reschedule)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", ai)
    engine.gws.get_active_booking_for_user.return_value = {"booking_id": "BK-OLD"}

    await _send(engine, phrase)

    reschedule.assert_awaited_once()
    assert reschedule.await_args.args[2] == "BK-OLD"
    ai.assert_not_awaited()


async def test_update_intent_routes_booked_patient_to_reschedule(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_start_reschedule", handler)
    engine.gws.get_active_booking_for_user = lambda **k: {"booking_id": "BK-OLD"}

    await _send(engine, "please change my appointment")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "BK-OLD"


async def test_update_intent_for_unbooked_patient_reaches_ai(engine, monkeypatch):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", handler)
    engine.gws.get_active_booking_for_user = lambda **k: None

    await _send(engine, "please change my appointment")

    handler.assert_awaited_once()


async def test_typed_cancel_beats_update_intent_and_ai(engine, monkeypatch):
    cancel = AsyncMock()
    reschedule = AsyncMock()
    ai = AsyncMock(return_value=True)
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", cancel)
    monkeypatch.setattr(engine, "_handle_start_reschedule", reschedule)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", ai)
    engine.gws.get_active_booking_for_user = lambda **k: {"booking_id": "BK-OLD"}

    await _send(engine, "cancel appointment")

    cancel.assert_awaited_once()
    reschedule.assert_not_awaited()
    ai.assert_not_awaited()


async def test_button_and_body_invariants(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "hi", name="Hamdan N")
    await _send(engine, "severe bleeding", mid="wamid.qr.2")

    for call in engine.wa.send_ai_buttons.await_args_list:
        body = call.args[1]
        buttons = call.args[2]
        assert len(body) <= 1024
        assert 1 <= len(buttons) <= 3
        assert len({b["id"] for b in buttons}) == len(buttons)
        assert all(0 < len(b["title"]) <= 20 for b in buttons)
