from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import nudge
import scheduler
import session_store
from scheduler import ClinicReminderScheduler, NudgeStats, run_nudge_pass


BASE = datetime(2026, 1, 1, 12, 0, 0)


def _record(phone: str, *, minutes_old: int, language: str = "en") -> None:
    session_store.record_enquiry_activity(
        phone,
        "Test User",
        language,
        "Wants a consultation.",
        now=BASE - timedelta(minutes=minutes_old),
    )


@pytest.fixture
def sleep_spy(monkeypatch):
    sleeper = AsyncMock()
    monkeypatch.setattr(scheduler.asyncio, "sleep", sleeper)
    return sleeper


@pytest.fixture
def roi_engine(mock_gs, mock_wa):
    eng = ClinicReminderScheduler.__new__(ClinicReminderScheduler)
    eng.gws = mock_gs
    eng.wa = mock_wa
    eng.sessions = MagicMock(name="sessions")
    return eng


async def test_due_nudge_is_sent_and_marked_once(tmp_session_db, monkeypatch, sleep_spy):
    _record("919876543210", minutes_old=16)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    stats = await run_nudge_pass(now=BASE)

    assert stats == NudgeStats(due=1, sent=1, failed=0)
    send.assert_awaited_once()
    assert session_store.get_due_enquiry_nudges(now=BASE) == []
    assert (await run_nudge_pass(now=BASE)).sent == 0


async def test_failed_send_stays_due_and_is_retried(tmp_session_db, monkeypatch, sleep_spy):
    _record("919876543210", minutes_old=16)
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(nudge, "send_nudge", send)

    first = await run_nudge_pass(now=BASE)
    assert first.failed == 1
    assert first.sent == 0
    assert len(session_store.get_due_enquiry_nudges(now=BASE)) == 1

    second = await run_nudge_pass(now=BASE + timedelta(minutes=1))
    assert second.sent == 1


async def test_candidate_exception_is_isolated(tmp_session_db, monkeypatch, sleep_spy):
    _record("919876543210", minutes_old=20)
    _record("919876543211", minutes_old=16)
    send = AsyncMock(side_effect=[RuntimeError("boom"), True])
    monkeypatch.setattr(nudge, "send_nudge", send)

    stats = await run_nudge_pass(now=BASE)

    assert stats.due == 2
    assert stats.sent == 1
    assert stats.failed == 1
    assert send.await_count == 2


async def test_ineligible_rows_are_never_sent(tmp_session_db, monkeypatch, sleep_spy):
    _record("919876543210", minutes_old=16)
    session_store.suppress_nudge("919876543210")
    _record("919876543211", minutes_old=14)
    _record("919876543212", minutes_old=23 * 60 + 1)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    stats = await run_nudge_pass(now=BASE)

    assert stats.due == 0
    assert stats.sent == 0
    send.assert_not_awaited()


async def test_at_most_twenty_are_sent_per_pass(tmp_session_db, monkeypatch, sleep_spy):
    for index in range(25):
        _record(f"91987654{index:04d}", minutes_old=20)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    first = await run_nudge_pass(now=BASE)
    second = await run_nudge_pass(now=BASE + timedelta(minutes=1))

    assert first.due == 20
    assert first.sent == 20
    assert second.due == 5
    assert second.sent == 5


async def test_disabled_nudge_pass_does_not_fetch_due_rows(
    roi_engine, monkeypatch
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", False)
    due_spy = MagicMock()
    monkeypatch.setattr(session_store, "get_due_enquiry_nudges", due_spy)
    roi_engine.gws.get_bookings_due_for_24h_reminder.return_value = []
    roi_engine.gws.get_bookings_due_for_2h_reminder.return_value = []
    roi_engine.gws.get_due_followups.return_value = []
    roi_engine.gws.sync_followup_dropdowns_from_bookings.return_value = None
    monkeypatch.setattr(roi_engine, "_should_run_sunday_digest", lambda: False)

    await roi_engine.run_cycle()

    due_spy.assert_not_called()
    roi_engine.gws.get_bookings_due_for_24h_reminder.assert_called_once()


async def test_configured_delay_is_passed_through(tmp_session_db, monkeypatch, sleep_spy):
    monkeypatch.setattr(scheduler.settings, "nudge_delay_minutes", 30)
    _record("919876543210", minutes_old=20)
    _record("919876543211", minutes_old=31)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    stats = await run_nudge_pass(now=BASE)

    assert stats.due == 1
    assert stats.sent == 1
    send.assert_awaited_once()
    assert send.await_args.args[0].phone == "919876543211"


async def test_run_cycle_swallows_nudge_pass_exception(
    roi_engine, monkeypatch, caplog
):
    monkeypatch.setattr(scheduler.settings, "nudge_enabled", True)
    monkeypatch.setattr(
        scheduler,
        "run_nudge_pass",
        AsyncMock(side_effect=RuntimeError("nudge broken")),
    )
    roi_engine.gws.get_bookings_due_for_24h_reminder.return_value = []
    roi_engine.gws.get_bookings_due_for_2h_reminder.return_value = []
    roi_engine.gws.get_due_followups.return_value = []
    roi_engine.gws.sync_followup_dropdowns_from_bookings.return_value = None
    monkeypatch.setattr(roi_engine, "_should_run_sunday_digest", lambda: False)

    with caplog.at_level(logging.ERROR, logger="scheduler"):
        result = await roi_engine.run_cycle()

    assert result["reminders_sent"] == 0
    assert "nudge_pass_failed" in caplog.text


async def test_reentrancy_guard_returns_zero_stats_without_sending(
    tmp_session_db, monkeypatch, sleep_spy
):
    _record("919876543210", minutes_old=16)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    assert scheduler._NUDGE_GUARD.acquire(blocking=False)
    try:
        stats = await run_nudge_pass(now=BASE)
    finally:
        scheduler._NUDGE_GUARD.release()

    assert stats == NudgeStats()
    send.assert_not_awaited()


async def test_guard_is_released_after_exception(tmp_session_db, monkeypatch, sleep_spy):
    monkeypatch.setattr(
        session_store,
        "get_due_enquiry_nudges",
        MagicMock(side_effect=RuntimeError("db down")),
    )

    with pytest.raises(RuntimeError):
        await run_nudge_pass(now=BASE)

    assert not scheduler._NUDGE_GUARD.locked()


async def test_no_candidates_returns_zero_stats(tmp_session_db, monkeypatch, sleep_spy):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send)

    stats = await run_nudge_pass(now=BASE)

    assert stats == NudgeStats()
    send.assert_not_awaited()
