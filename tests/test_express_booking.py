from __future__ import annotations

from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import express_booking
import session_store
import ux_copy
from config import get_settings
from session_store import LocalSessionStore

PHONE = "919876543210"
settings = get_settings()
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=settings.tz)
TODAY = NOW.date()
TOMORROW = date(2026, 12, 2)
WEDNESDAY = date(2026, 12, 9)


def _slot(day: date, start: str, mins: int = 30) -> dict:
    start_time = time.fromisoformat(start)
    start_dt = datetime.combine(day, start_time, tzinfo=settings.tz)
    end_dt = start_dt + timedelta(minutes=mins)
    return {
        "date": day.isoformat(),
        "start_time": start,
        "end_time": end_dt.strftime("%H:%M"),
        "display_time": ux_copy.format_clock(start_time),
        "start_iso": start_dt.isoformat(),
        "end_iso": end_dt.isoformat(),
        "period": "MORNING",
    }


def _day_cfg(open_time: str = "09:00", close_time: str = "19:00", **extra) -> dict:
    cfg = {
        "is_open": True,
        "open_time": open_time,
        "close_time": close_time,
        "slot_duration_mins": 30,
        "buffer_mins": 0,
        "break_start": "",
        "break_end": "",
    }
    cfg.update(extra)
    return cfg


class FakeRouter:
    def __init__(self, days, services, slots_by_day):
        self.days = days
        self.services = services
        self.slots_by_day = slots_by_day
        self.avail_calls = []
        self.date_picker_calls = []
        self.sessions = None
        self.wa = MagicMock()
        self.wa.send_ai_buttons = AsyncMock(return_value=None)

    def _get_cached_day_settings(self, target_date):
        return self.days.get(target_date)

    def _get_cached_services(self):
        return self.services

    def compute_open_slots(self, target_date, duration_override_mins=None, limit=10):
        self.avail_calls.append(target_date)
        return self.slots_by_day.get(target_date, [])

    async def _send_more_dates_list(self, phone, whatsapp_name, session):
        self.date_picker_calls.append((phone, whatsapp_name, session))


@pytest.fixture
def router(tmp_session_db):
    services = [
        {"service_id": "svc_general", "service_name": "General Consultation", "duration_mins": 30},
        {"service_id": "svc_hair", "service_name": "Hair Transplant Consultation", "duration_mins": 45},
    ]
    days = {
        TODAY: _day_cfg(),
        TOMORROW: _day_cfg("10:00", "18:00"),
    }
    slots = {
        TODAY: [_slot(TODAY, "10:00"), _slot(TODAY, "10:30")],
        TOMORROW: [_slot(TOMORROW, "10:00")],
    }
    fake = FakeRouter(days, services, slots)
    fake.sessions = LocalSessionStore(tmp_session_db)
    express_booking._ACTIVE_ROUTER = fake
    yield fake
    express_booking._reset_express_state()


async def test_today_offer_uses_earliest_slot(router):
    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer is not None
    assert offer.day == TODAY
    assert offer.earliest_start == time(10, 0)
    assert offer.window_open == time(9, 0)
    assert offer.window_close == time(19, 0)


async def test_fully_booked_today_moves_to_next_open_day(router):
    router.slots_by_day[TODAY] = []

    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer is not None
    assert offer.day == TOMORROW
    assert offer.earliest_start == time(10, 0)


async def test_closed_days_skip_without_availability_read(router):
    closed = date(2026, 12, 3)
    open_day = date(2026, 12, 4)
    router.days = {TODAY: {"is_open": False}, closed: {"is_open": False}, open_day: _day_cfg()}
    router.slots_by_day = {open_day: [_slot(open_day, "11:00")]}

    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer.day == open_day
    assert router.avail_calls == [open_day]


async def test_no_slots_within_horizon_returns_none(router):
    router.days = {
        TODAY.replace(day=1) + timedelta(days=offset): _day_cfg()
        for offset in range(20)
    }
    router.slots_by_day = {}

    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer is None
    assert len(router.avail_calls) <= 15


async def test_window_bounds_use_min_open_and_max_close(router):
    router.days[TODAY] = _day_cfg(
        windows=[
            {"open_time": "14:00", "close_time": "18:00"},
            {"open_time": "09:00", "close_time": "12:00"},
        ]
    )

    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer.window_open == time(9, 0)
    assert offer.window_close == time(18, 0)


async def test_service_duration_is_used_for_availability(router):
    seen = []
    original = router.compute_open_slots

    def spy(target_date, duration_override_mins=None, limit=10):
        seen.append(duration_override_mins)
        return original(target_date, duration_override_mins, limit)

    router.compute_open_slots = spy

    await express_booking.find_earliest_offer(
        PHONE, "svc_hair", "Hair Transplant Consultation", now=NOW
    )

    assert seen[0] == 45


async def test_slot_button_id_uses_existing_builder(router):
    offer = await express_booking.find_earliest_offer(
        PHONE, "svc_general", "General Consultation", now=NOW
    )

    assert offer.slot_button_id == "slot_0"


def _offer(day: date, start: time = time(14, 0)) -> express_booking.ExpressOffer:
    return express_booking.ExpressOffer(
        service_id="svc_general",
        service_name="General Consultation",
        day=day,
        window_open=time(9, 0),
        window_close=time(19, 0),
        earliest_start=start,
        slot_button_id="slot_0",
    )


@pytest.mark.parametrize(
    "day,label",
    [
        (TODAY, "Today"),
        (TOMORROW, "Tomorrow"),
        (WEDNESDAY, "Wed, 9 Dec"),
    ],
)
def test_build_express_body_exact(day, label):
    offer = _offer(day)
    body = express_booking.build_express_body(offer, TODAY)

    assert body == (
        "General Consultation\n"
        f"📅 {label}\n"
        "🕒 Open 9:00 AM – 7:00 PM\n"
        "⚡ Earliest slot: 2:00 PM\n\n"
        "Tap to book it, or choose another time."
    )
    assert len(body) <= 1024


def test_build_express_buttons_exact_order_and_ids():
    offer = _offer(TODAY, time(14, 0))
    buttons = express_booking.build_express_buttons(offer, TODAY)

    assert [b["id"] for b in buttons] == ["slot_0", "exp_other", "exp_treatment"]
    assert [b["title"] for b in buttons] == [
        "Book 2:00 PM",
        "Other Date & Time",
        "Change Treatment",
    ]
    assert all(len(b["title"]) <= 20 for b in buttons)


@pytest.mark.parametrize(
    "day,start,today_arg,title",
    [
        (TODAY, time(14, 0), TODAY, "Book 2:00 PM"),
        (TOMORROW, time(10, 0), TODAY, "Book Tom 10:00 AM"),
        (WEDNESDAY, time(10, 0), date(2026, 12, 3), "Book Wed 10:00 AM"),
    ],
)
def test_book_button_titles(day, start, today_arg, title):
    buttons = express_booking.build_express_buttons(_offer(day, start), today_arg)

    assert buttons[0]["title"] == title


async def test_send_uses_active_treatment_context(router, monkeypatch):
    session_store.set_treatment_context(
        PHONE, "svc_hair", "Hair Transplant Consultation"
    )
    captured = {}

    async def fake_find(phone, service_id, service_name, *, now=None):
        captured["service_id"] = service_id
        captured["service_name"] = service_name
        return _offer(TODAY)

    monkeypatch.setattr(express_booking, "find_earliest_offer", fake_find)

    result = await express_booking.send_express_screen(PHONE, "Test User")

    assert result is True
    assert captured == {
        "service_id": "svc_hair",
        "service_name": "Hair Transplant Consultation",
    }
    session = router.sessions.get_session(PHONE)
    assert session["pending_service"] == "Hair Transplant Consultation"
    assert session["pending_duration_mins"] == 45


async def test_send_falls_back_when_context_service_is_inactive(router, monkeypatch):
    session_store.set_treatment_context(PHONE, "svc_removed", "Removed Treatment")
    captured = {}

    async def fake_find(phone, service_id, service_name, *, now=None):
        captured["service_id"] = service_id
        captured["service_name"] = service_name
        return _offer(TODAY)

    monkeypatch.setattr(express_booking, "find_earliest_offer", fake_find)

    await express_booking.send_express_screen(PHONE, "Test User")

    assert captured["service_id"] == "svc_general"
    assert captured["service_name"] == "General Consultation"


async def test_send_registers_slot_before_sending(router, monkeypatch):
    async def fake_find(phone, service_id, service_name, *, now=None):
        return _offer(TODAY, time(10, 0))

    monkeypatch.setattr(express_booking, "find_earliest_offer", fake_find)
    seen = {}

    async def capture(phone, body, buttons):
        session = router.sessions.get_session(phone)
        seen["state"] = session["state"]
        seen["slots"] = session["offered_slots"]

    router.wa.send_ai_buttons.side_effect = capture

    await express_booking.send_express_screen(PHONE, "Test User")

    assert seen["state"] == "AWAITING_SLOT_CHOICE"
    assert seen["slots"][0]["display_time"] == "10:00 AM"
    assert seen["slots"][0]["start_time"] == "10:00"


async def test_send_returns_false_and_sends_nothing_without_offer(router, monkeypatch):
    monkeypatch.setattr(
        express_booking, "find_earliest_offer", AsyncMock(return_value=None)
    )

    result = await express_booking.send_express_screen(PHONE, "Test User")

    assert result is False
    router.wa.send_ai_buttons.assert_not_awaited()


async def test_open_other_date_time_calls_existing_date_picker(router):
    router.sessions.update_session(PHONE, pending_service="Hair Transplant Consultation")

    await express_booking.open_other_date_time(PHONE, "Test User")

    assert len(router.date_picker_calls) == 1
    phone, name, session = router.date_picker_calls[0]
    assert phone == PHONE
    assert name == "Test User"
    assert session["pending_service"] == "Hair Transplant Consultation"


def test_open_other_date_time_docstring_mentions_milestone_4():
    assert "Milestone 4" in express_booking.open_other_date_time.__doc__
