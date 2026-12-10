from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import scheduler
from google_services import GoogleWorkspaceClient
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
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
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
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    digest = await roi_engine.send_weekly_roi_digest()

    assert digest["confirmed_bookings"] == 7
    mock_wa.send_template.assert_awaited_once()
    kwargs = mock_wa.send_template.await_args.kwargs
    assert kwargs["to_phone"] == "919876543210"
    assert kwargs["template_name"] == "dero_weekly_clinic_report"
    assert kwargs["language_code"] == "en"
    assert kwargs["body_params"][2] == "7"


async def test_weekly_roi_digest_sends_seven_single_line_params(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 3,
        "waitlist_recovered_count": 1,
        "followups_sent": 2,
        "reviews_sent": 4,
    }
    roi_engine.sessions.get_weekly_missed_call_stats.return_value = {}
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    await roi_engine.send_weekly_roi_digest()

    params = mock_wa.send_template.await_args.kwargs["body_params"]
    assert len(params) == 7
    assert all(isinstance(param, str) for param in params)
    assert all("\n" not in param for param in params)
    assert params[2:7] == ["3", "0", "1", "2", "4"]


async def test_weekly_roi_digest_omits_money_recovered_line(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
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
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    await roi_engine.send_weekly_roi_digest()

    sent_payload = " ".join(mock_wa.send_template.await_args.kwargs["body_params"])
    assert "Est. Waitlist Revenue Saved" not in sent_payload
    assert "recovered_value_inr" not in sent_payload
    assert "Total Pipeline Booked" not in sent_payload
    assert "₹" not in sent_payload


@pytest.mark.parametrize(
    "gws_stats",
    [
        pytest.param({}, id="empty"),
        pytest.param(
            {"confirmed_bookings": 4},
            id="missing_waitlist_and_money_keys",
        ),
        pytest.param(
            {"waitlist_recovered_count": 2, "followups_sent": 1},
            id="missing_confirmed_and_review_keys",
        ),
    ],
)
async def test_weekly_roi_digest_handles_missing_gws_stats_keys(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path, gws_stats
):
    """A partial/empty metrics dict must never raise KeyError or a 500."""
    mock_gs.get_weekly_roi_metrics.return_value = gws_stats
    roi_engine.sessions.get_weekly_missed_call_stats.return_value = {
        "unique_callers": 0,
        "total_calls": 0,
    }
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    digest = await roi_engine.send_weekly_roi_digest()

    assert digest["status"] == "sent"
    params = mock_wa.send_template.await_args.kwargs["body_params"]
    assert len(params) == 7
    assert params[2] == str(gws_stats.get("confirmed_bookings", 0))
    assert all("\n" not in param for param in params)


async def test_weekly_roi_digest_includes_after_hours_and_clinic_name(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 5,
        "after_hours_booked_count": 2,
        "waitlist_recovered_count": 1,
        "followups_sent": 3,
        "reviews_sent": 4,
    }
    roi_engine.sessions.get_weekly_missed_call_stats.return_value = {}
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")
    monkeypatch.setattr(scheduler.settings, "CLINIC_NAME", "Dero Skin Clinic")
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    await roi_engine.send_weekly_roi_digest()

    params = mock_wa.send_template.await_args.kwargs["body_params"]
    assert params[0] == "Dero Skin Clinic"
    now_ist = datetime.now(scheduler.settings.tz)
    assert params[1] == now_ist.strftime("%d %b %Y")
    assert params[2:] == ["5 (2 after-hours)", "0", "1", "3", "4"]


async def test_weekly_roi_digest_omits_after_hours_suffix_when_zero(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": 5,
        "after_hours_booked_count": 0,
    }
    roi_engine.sessions.get_weekly_missed_call_stats.return_value = {}
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    await roi_engine.send_weekly_roi_digest()

    params = mock_wa.send_template.await_args.kwargs["body_params"]
    assert params[2] == "5"
    assert "after-hours" not in " ".join(params)


async def test_weekly_roi_digest_survives_non_numeric_metric_values(
    roi_engine, mock_gs, mock_wa, monkeypatch, tmp_path
):
    mock_gs.get_weekly_roi_metrics.return_value = {
        "confirmed_bookings": "n/a",
        "after_hours_booked_count": None,
        "waitlist_recovered_count": "2",
        "followups_sent": 0,
        "reviews_sent": 0,
        "total_booked_value_inr": "n/a",
    }
    roi_engine.sessions.get_weekly_missed_call_stats.return_value = {
        "unique_callers": 3,
        "total_calls": 5,
    }
    monkeypatch.setattr(scheduler.settings, "DOCTOR_PHONE", "919876543210")
    monkeypatch.setattr(scheduler, "ROI_STATE_FILE", tmp_path / ".last_roi_digest_date")

    await roi_engine.send_weekly_roi_digest()

    params = mock_wa.send_template.await_args.kwargs["body_params"]
    assert params[2] == "0"
    assert params[4] == "2"


def test_get_weekly_roi_metrics_returns_numeric_defaults_when_sheets_fail():
    """The producer must always emit every digest key, even if sheets blow up."""
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    gws.get_clinic_services = MagicMock(return_value=[])
    gws._worksheet = MagicMock(side_effect=RuntimeError("sheet unavailable"))

    stats = gws.get_weekly_roi_metrics(7)

    for key in (
        "confirmed_bookings",
        "waitlist_recovered_count",
        "followups_sent",
        "reviews_sent",
        "total_booked_value_inr",
    ):
        assert stats[key] == 0


def test_get_weekly_roi_metrics_returns_defaults_for_empty_sheets():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    gws.get_clinic_services = MagicMock(return_value=[])
    empty_ws = MagicMock(name="worksheet")
    empty_ws.get_all_records.return_value = []
    gws._worksheet = MagicMock(return_value=empty_ws)

    stats = gws.get_weekly_roi_metrics(7)

    assert stats["confirmed_bookings"] == 0
    assert stats["waitlist_recovered_count"] == 0
    assert stats["followups_sent"] == 0
    assert stats["reviews_sent"] == 0
    assert stats["total_booked_value_inr"] == 0
