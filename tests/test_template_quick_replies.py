from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import booking_engine
import google_services

PHONE = "919876543210"


def _booking(booking_id: str = "BK-ABC123") -> dict:
    return {
        "booking_id": booking_id,
        "patient_name": "Test User",
        "appointment_date": "2026-12-12",
        "start_time": "10:00",
        "end_time": "10:30",
        "start_iso": "2026-12-12T10:00:00+05:30",
        "end_iso": "2026-12-12T10:30:00+05:30",
        "service": "General Consultation",
        "calendar_event_id": "evt-1",
        "_row_idx": 4,
    }


async def _send(engine, text: str, *, mid: str = "wamid.tpl.1") -> None:
    await engine.process_incoming_message(
        user_phone=PHONE,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Confirm Visit",
        "Confirm Visit (rem_confirm_BK-ABC123)",
        "Confirm Visit (confirm_visit)",
        "confirm visit",
    ],
)
async def test_confirm_visit_template_tap_confirms_the_active_booking(
    engine, monkeypatch, text
):
    engine.gws.get_active_booking_for_user = MagicMock(return_value=_booking())
    store = AsyncMock(return_value="confirmed")
    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", store)

    await _send(engine, text)

    store.assert_awaited_once_with("BK-ABC123")
    engine.wa.send_text.assert_awaited_once_with(
        PHONE, booking_engine.VISIT_CONFIRM_OK_TEXT
    )


async def test_confirm_visit_template_tap_supports_dero_rows(engine, monkeypatch):
    engine.gws.get_active_booking_for_user = MagicMock(
        return_value=_booking("DERO-AB12")
    )
    engine.gws.get_booking_by_id = MagicMock(return_value=_booking("DERO-AB12"))
    store = AsyncMock(return_value="confirmed")
    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", store)

    await _send(engine, "Confirm Visit")

    store.assert_awaited_once_with("DERO-AB12")
    engine.wa.send_text.assert_awaited_once_with(
        PHONE, booking_engine.VISIT_CONFIRM_OK_TEXT
    )


async def test_confirm_visit_without_active_booking_replies_inactive(engine):
    engine.gws.get_active_booking_for_user = MagicMock(return_value=None)

    await _send(engine, "Confirm Visit")

    engine.wa.send_text.assert_awaited_once_with(
        PHONE, booking_engine.VISIT_CONFIRM_INACTIVE_TEXT
    )


@pytest.mark.parametrize("booking_id", ["BK-ABC123", "DERO-AB12"])
async def test_reschedule_template_tap_uses_the_existing_flow(
    engine, monkeypatch, booking_id
):
    engine.gws.get_active_booking_for_user = MagicMock(return_value=_booking(booking_id))
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_start_reschedule", handler)

    await _send(engine, "Reschedule")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == booking_id


@pytest.mark.parametrize("booking_id", ["BK-ABC123", "DERO-AB12"])
async def test_cancel_booking_template_tap_uses_the_existing_flow(
    engine, monkeypatch, booking_id
):
    engine.gws.get_active_booking_for_user = MagicMock(return_value=_booking(booking_id))
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", handler)

    await _send(engine, "Cancel Booking")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == booking_id


async def test_cancel_booking_tap_shows_the_existing_confirmation_prompt(
    engine, monkeypatch
):
    engine.gws.get_active_booking_for_user = MagicMock(
        return_value=_booking("DERO-AB12")
    )
    engine.gws.get_booking_by_id = MagicMock(return_value=_booking("DERO-AB12"))
    monkeypatch.setattr(
        booking_engine, "_format_pretty_date", lambda _value: "Sat, 12 Dec"
    )

    await _send(engine, "Cancel Booking")

    kwargs = engine.wa.send_interactive_buttons.await_args.kwargs
    assert kwargs["to_phone"] == PHONE
    assert kwargs["buttons"] == [
        ("resched_start_DERO-AB12", "Reschedule Instead"),
        ("cancel_confirm_DERO-AB12", "Yes, Cancel It"),
    ]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Confirm Visit", "confirm"),
        ("  confirm   visit  ", "confirm"),
        ("Confirm Visit (rem_confirm_BK-ABC123)", "confirm"),
        ("Reschedule", "reschedule"),
        ("Reschedule (x)", "reschedule"),
        ("Cancel Booking", "cancel"),
        ("cancel booking (cancel_ask_DERO-AB12)", "cancel"),
        ("Cancel", ""),
        ("Hello", ""),
        ("", ""),
    ],
)
def test_template_button_label_mapping(text, expected):
    assert booking_engine._template_button_action(text) == expected
