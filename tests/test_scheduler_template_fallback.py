from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import booking_engine
import scheduler
import whatsapp_client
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
    sessions = MagicMock(name="sessions")
    sessions.purge_old_ai_history = MagicMock(return_value=0)
    sessions.get_weekly_missed_call_stats = MagicMock(return_value={})
    return scheduler.ClinicReminderScheduler(gws=mock_gs, wa=mock_wa, sessions=sessions)


def _prepare_24h(mock_gs, item):
    mock_gs.get_bookings_due_for_24h_reminder.return_value = [item]
    mock_gs.get_bookings_due_for_2h_reminder.return_value = []
    mock_gs.sync_followup_dropdowns_from_bookings.return_value = 0
    mock_gs.get_due_followups.return_value = []
    mock_gs.mark_reminder_sent = MagicMock()
    mock_gs.mark_2h_reminder_sent = MagicMock()


def _http_status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://graph.facebook.com/v21.0/123/messages")
    response = httpx.Response(
        400, json={"error": {"code": code, "message": "failed"}}, request=request
    )
    return httpx.HTTPStatusError("meta error", request=request, response=response)


def _expected_buttons(booking_id: str = "BK-ABC123") -> list[tuple[str, str]]:
    return [
        (f"rem_confirm_{booking_id}", "Confirm Visit"),
        (f"resched_start_{booking_id}", "Reschedule"),
        (f"cancel_ask_{booking_id}", "Cancel Booking"),
    ]


def test_fallback_button_ids_route_through_booking_engine():
    """Every fallback id must be extractable by the router's BUTTON_ID_PATTERN."""
    for button_id, _title in _expected_buttons():
        # Interactive replies arrive as "<title> (<id>)" from the webhook.
        match = booking_engine.BUTTON_ID_PATTERN.search(f"Tap ({button_id})")
        assert match is not None, button_id
        assert (match.group(1) or match.group(2)) == button_id


async def test_24h_reminder_132001_falls_back_to_buttons(
    mock_gs, mock_wa, monkeypatch, caplog, tmp_path
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare_24h(mock_gs, item)
    mock_wa.send_template.side_effect = _http_status_error(132001)
    fallback = AsyncMock(return_value={})
    monkeypatch.setattr(scheduler.whatsapp_client, "send_buttons", fallback)
    sched = _scheduler(mock_gs, mock_wa)

    with caplog.at_level(logging.WARNING, logger="scheduler"):
        stats = await sched.run_cycle()

    assert stats["reminders_sent"] == 1
    fallback.assert_awaited_once()
    kwargs = fallback.await_args.kwargs
    assert kwargs["to_phone"] == PHONE
    assert kwargs["buttons"] == _expected_buttons("BK-ABC123")
    assert len(kwargs["buttons"]) <= 3
    body = kwargs["body_text"]
    assert "Test User" in body
    assert "General Consultation" in body
    assert len(body) <= 1024

    # The fallback counts as a successful send.
    mock_gs.mark_reminder_sent.assert_called_once_with(item["_row_idx"])

    assert "reminder_template_not_approved_using_buttons" in caplog.text
    assert "Traceback" not in caplog.text


async def test_2h_reminder_132001_falls_back_to_buttons(
    mock_gs, mock_wa, monkeypatch, caplog
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item(
        booking_id="DERO-AB12",
        start_iso=(datetime.now(settings.tz) + timedelta(hours=2)).isoformat(),
    )
    mock_gs.get_bookings_due_for_24h_reminder.return_value = []
    mock_gs.get_bookings_due_for_2h_reminder.return_value = [item]
    mock_gs.sync_followup_dropdowns_from_bookings.return_value = 0
    mock_gs.get_due_followups.return_value = []
    mock_gs.mark_reminder_sent = MagicMock()
    mock_gs.mark_2h_reminder_sent = MagicMock()
    mock_wa.send_template.side_effect = _http_status_error(
        whatsapp_client.TEMPLATE_NOT_APPROVED_ERROR_CODE
    )
    fallback = AsyncMock(return_value={})
    monkeypatch.setattr(scheduler.whatsapp_client, "send_buttons", fallback)
    sched = _scheduler(mock_gs, mock_wa)

    with caplog.at_level(logging.WARNING, logger="scheduler"):
        stats = await sched.run_cycle()

    assert stats["reminders_2h_sent"] == 1
    fallback.assert_awaited_once()
    kwargs = fallback.await_args.kwargs
    assert kwargs["buttons"] == _expected_buttons("DERO-AB12")
    assert "coming up today" in kwargs["body_text"]

    mock_gs.mark_2h_reminder_sent.assert_called_once_with(item["_row_idx"])
    mock_gs.mark_reminder_sent.assert_not_called()
    assert "Traceback" not in caplog.text


async def test_reminder_other_meta_error_does_not_fall_back(
    mock_gs, mock_wa, monkeypatch
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare_24h(mock_gs, item)
    mock_wa.send_template.side_effect = _http_status_error(131026)
    fallback = AsyncMock(return_value={})
    monkeypatch.setattr(scheduler.whatsapp_client, "send_buttons", fallback)
    sched = _scheduler(mock_gs, mock_wa)

    stats = await sched.run_cycle()

    assert stats["reminders_sent"] == 0
    fallback.assert_not_awaited()
    mock_gs.mark_reminder_sent.assert_not_called()


async def test_reminder_132001_fallback_failure_leaves_reminder_unsent(
    mock_gs, mock_wa, monkeypatch
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    item = _item()
    _prepare_24h(mock_gs, item)
    mock_wa.send_template.side_effect = _http_status_error(132001)
    fallback = AsyncMock(side_effect=RuntimeError("whatsapp down"))
    monkeypatch.setattr(scheduler.whatsapp_client, "send_buttons", fallback)
    sched = _scheduler(mock_gs, mock_wa)

    stats = await sched.run_cycle()

    assert stats["reminders_sent"] == 0
    fallback.assert_awaited_once()
    mock_gs.mark_reminder_sent.assert_not_called()


async def test_weekly_report_132001_falls_back_to_plain_text(
    mock_gs, mock_wa, monkeypatch, caplog, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 4,
        "after_hours_booked_count": 1,
        "voice_ai_calls_attended": 6,
        "waitlist_recovered_count": 2,
        "followups_sent": 3,
        "reviews_sent": 5,
    }
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", PHONE)
    monkeypatch.setattr(scheduler.settings, "CLINIC_NAME", "Dero Skin Clinic")
    state_file = tmp_path / ".last_roi_digest_date"
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", state_file)
    mock_wa.send_template.side_effect = _http_status_error(
        whatsapp_client.TEMPLATE_NOT_APPROVED_ERROR_CODE
    )
    sched = _scheduler(mock_gs, mock_wa)

    with caplog.at_level(logging.WARNING, logger="scheduler"):
        result = await sched.send_weekly_roi_digest()

    assert result["status"] == "sent"
    mock_wa.send_template.assert_awaited_once()
    mock_wa.send_text.assert_awaited_once()

    to_phone, text = mock_wa.send_text.await_args.args
    assert to_phone == PHONE
    assert "📊 *Weekly Clinic Report*" in text
    assert "Dero Skin Clinic • Week ending" in text
    assert "📅 *Appointments Booked:* 4 (1 after-hours)" in text
    assert "📞 *Voice AI Calls Attended:* 6" in text
    assert "⚡ *Cancelled Slots Refilled:* 2" in text
    assert "🩺 *Follow-Ups Sent:* 3" in text
    assert "⭐ *Google Review Links Sent:* 5" in text
    assert text.rstrip().endswith("_24/7 AI Front Desk_")
    assert "Total Pipeline Booked" not in text

    assert state_file.exists()
    assert "weekly_report_template_not_approved_using_text" in caplog.text
    assert "Traceback" not in caplog.text


async def test_weekly_report_other_meta_error_still_raises(
    mock_gs, mock_wa, monkeypatch, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {"confirmed_bookings": 1}
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", PHONE)
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")
    mock_wa.send_template.side_effect = _http_status_error(131000)
    sched = _scheduler(mock_gs, mock_wa)

    with pytest.raises(httpx.HTTPStatusError):
        await sched.send_weekly_roi_digest()

    mock_wa.send_text.assert_not_awaited()
