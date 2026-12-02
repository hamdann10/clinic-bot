from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import scheduler
from scheduler import ClinicReminderScheduler, _normalize_metrics


@pytest.fixture
def roi_engine(mock_gs, mock_wa):
    eng = ClinicReminderScheduler.__new__(ClinicReminderScheduler)
    eng.gws = mock_gs
    eng.wa = mock_wa
    eng.sessions = MagicMock(name="sessions")
    return eng


def test_normalize_metrics_keeps_confirmed_bookings_key():
    assert _normalize_metrics({"confirmed_bookings": 7}) == {"confirmed_bookings": 7}


def test_normalize_metrics_accepts_legacy_total_confirmed_key():
    assert _normalize_metrics({"total_confirmed": 7}) == {"confirmed_bookings": 7}


def test_normalize_metrics_prefers_confirmed_bookings_when_both_present():
    result = _normalize_metrics({"confirmed_bookings": 2, "total_confirmed": 9})

    assert result["confirmed_bookings"] == 2
    assert "total_confirmed" not in result


def test_normalize_metrics_defaults_to_zero_when_no_key_is_present():
    assert _normalize_metrics({}) == {"confirmed_bookings": 0}
    assert _normalize_metrics({"waitlist_recovered": 3}) == {
        "waitlist_recovered": 3,
        "confirmed_bookings": 0,
    }


def test_normalize_metrics_non_numeric_value_becomes_zero_with_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="scheduler"):
        result = _normalize_metrics({"confirmed_bookings": "abc"})

    assert result["confirmed_bookings"] == 0
    assert "non-numeric" in caplog.text.lower()


def test_normalize_metrics_does_not_mutate_input_and_never_returns_legacy_key():
    raw = {"total_confirmed": 5}

    result = _normalize_metrics(raw)

    assert result["confirmed_bookings"] == 5
    assert "total_confirmed" not in result
    assert "confirmed_bookings" not in raw
    assert raw.get("total_confirmed") == 5


async def test_weekly_roi_digest_reads_normalized_confirmed_bookings(
    roi_engine, mock_gs, mock_wa, monkeypatch
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 7,
        "waitlist_recovered_count": 0,
        "followups_sent": 0,
        "reviews_sent": 0,
        "recovered_value_inr": 0,
        "total_booked_value_inr": 0,
    }
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")

    digest = await roi_engine.send_weekly_roi_digest()

    assert digest["confirmed_bookings"] == 7
    roi_engine.wa.send_text.assert_awaited_once()
    sent_text = roi_engine.wa.send_text.await_args.args[1]
    assert "7" in sent_text


async def test_weekly_roi_digest_omits_money_recovered_line(
    roi_engine, mock_gs, mock_wa, monkeypatch
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 3,
        "waitlist_recovered_count": 1,
        "followups_sent": 2,
        "reviews_sent": 4,
        "recovered_value_inr": 5000,
        "total_booked_value_inr": 9000,
    }
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")

    await roi_engine.send_weekly_roi_digest()

    sent_text = roi_engine.wa.send_text.await_args.args[1]
    assert "Est. Waitlist Revenue Saved" not in sent_text
    assert "recovered_value_inr" not in sent_text
    assert "Total Pipeline Booked" in sent_text
