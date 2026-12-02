from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import booking_engine
import google_services
import scheduler
from config import get_settings

PHONE = "919876543210"
settings = get_settings()


def _item(**overrides):
    start = datetime.now(settings.tz) + timedelta(hours=20)
    item = {
        "booking_id": "BK-ABC123",
        "user_phone": PHONE,
        "patient_name": "Test User",
        "service": "General Consultation",
        "start_iso": start.isoformat(),
        "_row_idx": 5,
    }
    item.update(overrides)
    return item


def _scheduler(mock_gs, mock_wa):
    sessions = MagicMock()
    sessions.purge_old_ai_history = MagicMock(return_value=0)
    return scheduler.ClinicReminderScheduler(gws=mock_gs, wa=mock_wa, sessions=sessions)


def _prepare(mock_gs, item):
    mock_gs.get_bookings_due_for_24h_reminder.return_value = [item]
    mock_gs.get_bookings_due_for_2h_reminder.return_value = []
    mock_gs.sync_followup_dropdowns_from_bookings.return_value = 0
    mock_gs.get_due_followups.return_value = []
    mock_gs.mark_reminder_sent = MagicMock()


def _expected_body(item):
    start_dt = datetime.fromisoformat(item["start_iso"]).astimezone(settings.tz)
    today_date = datetime.now(settings.tz).date()
    pretty_date = start_dt.strftime("%a, %d %b")
    pretty_time = start_dt.strftime("%I:%M %p").lstrip("0")
    if start_dt.date() == today_date:
        when_phrase = f"today (*{pretty_date}*)"
    elif start_dt.date() == today_date + timedelta(days=1):
        when_phrase = f"tomorrow (*{pretty_date}*)"
    else:
        when_phrase = f"on *{pretty_date}*"
    return (
        f"Hi {item['patient_name']}, reminder for your *{item['service']}* "
        f"appointment {when_phrase} at *{pretty_time}*.\n\n"
        "Please confirm or update your visit below:"
    )


async def test_reminder_is_one_interactive_message_with_three_buttons(
    mock_gs, mock_wa, monkeypatch
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare(mock_gs, item)
    sched = _scheduler(mock_gs, mock_wa)

    await sched.run_cycle()

    mock_wa.send_ai_buttons.assert_awaited_once()
    args = mock_wa.send_ai_buttons.await_args.args
    assert args[0] == PHONE
    assert args[1] == _expected_body(item)
    assert [b["title"] for b in args[2]] == ["Confirm Visit", "Reschedule", "Cancel"]
    assert all(len(b["title"]) <= 20 for b in args[2])
    mock_wa.send_interactive_buttons.assert_not_awaited()
    mock_gs.mark_reminder_sent.assert_called_once_with(item["_row_idx"])


async def test_reminder_button_ids(mock_gs, mock_wa, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare(mock_gs, item)
    sched = _scheduler(mock_gs, mock_wa)

    await sched.run_cycle()

    ids = [b["id"] for b in mock_wa.send_ai_buttons.await_args.args[2]]
    assert ids == [
        "rem_confirm_BK-ABC123",
        "resched_start_BK-ABC123",
        "cancel_BK-ABC123",
    ]


async def test_send_failure_falls_back_to_plain_text(mock_gs, mock_wa, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare(mock_gs, item)
    mock_wa.send_ai_buttons.side_effect = RuntimeError("send failed")
    sched = _scheduler(mock_gs, mock_wa)

    await sched.run_cycle()

    mock_wa.send_text.assert_awaited_once_with(PHONE, _expected_body(item))
    mock_gs.mark_reminder_sent.assert_called_once_with(item["_row_idx"])


async def test_long_body_falls_back_to_plain_text(mock_gs, mock_wa, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item(patient_name="N" * 1000, service="S" * 1000)
    _prepare(mock_gs, item)
    sched = _scheduler(mock_gs, mock_wa)

    await sched.run_cycle()

    mock_wa.send_ai_buttons.assert_not_awaited()
    mock_wa.send_text.assert_awaited_once()
    mock_gs.mark_reminder_sent.assert_called_once_with(item["_row_idx"])


async def test_reminder_dedupe_timing_is_unchanged(mock_gs, mock_wa, monkeypatch):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare(mock_gs, item)
    sched = _scheduler(mock_gs, mock_wa)

    await sched.run_cycle()
    mock_gs.get_bookings_due_for_24h_reminder.return_value = []
    await sched.run_cycle()

    mock_wa.send_ai_buttons.assert_awaited_once()
    mock_gs.mark_reminder_sent.assert_called_once()


async def _send(engine, text: str, *, mid: str = "wamid.rem.1"):
    await engine.process_incoming_message(
        user_phone=PHONE,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


@pytest.mark.parametrize("result", ["confirmed", "already_confirmed"])
async def test_confirm_visit_sends_warm_reply(engine, monkeypatch, result):
    store = AsyncMock(return_value=result)
    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", store)

    await _send(engine, "Confirm Visit (rem_confirm_BK-ABC123)")

    store.assert_awaited_once_with("BK-ABC123")
    engine.wa.send_text.assert_awaited_once_with(
        PHONE, "Thank you! Your visit is confirmed. We look forward to seeing you 😊"
    )


@pytest.mark.parametrize("result", ["inactive", "not_found"])
async def test_confirm_visit_inactive_reply(engine, monkeypatch, result):
    store = AsyncMock(return_value=result)
    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", store)

    await _send(engine, "Confirm Visit (rem_confirm_BK-ABC123)")

    engine.wa.send_text.assert_awaited_once_with(
        PHONE,
        "This booking is no longer active. Message us anytime if you'd like to book again.",
    )


async def test_confirm_visit_store_exception_falls_back(engine, monkeypatch):
    store = AsyncMock(side_effect=RuntimeError("sheet down"))
    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", store)

    await _send(engine, "Confirm Visit (rem_confirm_BK-ABC123)")

    engine.wa.send_text.assert_awaited_once_with(
        PHONE, "Thanks! We've noted it. See you soon 😊"
    )


async def test_reminder_reschedule_id_reaches_existing_handler(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_start_reschedule", handler)

    await _send(engine, "Reschedule Instead (resched_start_BK-ABC123)")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "BK-ABC123"


async def test_reminder_cancel_id_reaches_existing_handler(engine, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setattr(engine, "_handle_ask_cancel_confirmation", handler)

    await _send(engine, "Cancel (cancel_BK-ABC123)")

    handler.assert_awaited_once()
    assert handler.await_args.args[2] == "BK-ABC123"


async def test_reminder_cancel_chain_reaches_backfill(engine, monkeypatch):
    engine.gws.get_booking_by_id = lambda bid: {
        "booking_id": bid,
        "appointment_date": "2026-12-03",
        "start_iso": "2026-12-03T10:00:00+05:30",
        "service": "General Consultation",
    }
    monkeypatch.setattr(
        booking_engine, "_format_pretty_date", lambda _value: "Thu, 03 Dec"
    )
    backfill = AsyncMock()
    monkeypatch.setattr(engine, "_handle_cancel_and_backfill", backfill)

    await _send(engine, "Cancel (cancel_BK-ABC123)", mid="wamid.rem.cancel.1")

    prompt = engine.wa.send_interactive_buttons.await_args.kwargs
    assert prompt["body_text"] == (
        "Would you like to move your *General Consultation* visit "
        "(*Thu, 03 Dec at 10:00 AM*) to another time, or cancel it?"
    )
    assert prompt["buttons"] == [
        ("resched_start_BK-ABC123", "Reschedule Instead"),
        ("cancel_confirm_BK-ABC123", "Yes, Cancel It"),
    ]

    await _send(
        engine,
        "Yes, Cancel It (cancel_confirm_BK-ABC123)",
        mid="wamid.rem.cancel.2",
    )

    backfill.assert_awaited_once()


@pytest.mark.parametrize(
    "value",
    [
        "rem_confirm_BK123",
        "rem_confirm_BK-ABC123",
        "exp_other",
        "exp_treatment",
        "express_book",
        "svc_x",
        "date_x",
        "slot_x",
        "cancel_x",
        "ai_services",
        "ai_human",
        "nudge_book",
        "nudge_callback",
        "nudge_later",
    ],
)
def test_button_id_pattern_positives(value):
    assert booking_engine.BUTTON_ID_PATTERN.fullmatch(value)


@pytest.mark.parametrize(
    "value", ["rem_confirm_", "rem_confirm", "exp_otherx", "exp_", "nudge_"]
)
def test_button_id_pattern_negatives(value):
    assert not booking_engine.BUTTON_ID_PATTERN.fullmatch(value)
