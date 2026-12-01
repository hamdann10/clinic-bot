from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_enquiry
import booking_engine
import express_booking
import google_services
import session_store
import ux_copy
from config import get_settings

PHONE = "919876543210"
settings = get_settings()


def _send(
    engine, text: str, *, mid: str = "wamid.express.1", phone: str = PHONE
):
    return engine.process_incoming_message(
        user_phone=phone,
        profile_name="Test User",
        message_id=mid,
        message_text=text,
    )


def _services():
    return [
        {
            "service_id": "svc_general",
            "service_name": "General Consultation",
            "duration_mins": 30,
            "fee": 500.0,
            "description": "30 mins",
        },
        {
            "service_id": "svc_hair",
            "service_name": "Hair Transplant Consultation",
            "duration_mins": 45,
            "fee": 1000.0,
            "description": "45 mins",
        },
    ]


def _stub_services(engine):
    engine.gws.get_clinic_services = lambda: _services()
    engine.gws.get_active_booking_for_user = lambda **k: None


def _offer(
    *,
    service_id: str = "svc_general",
    service_name: str = "General Consultation",
    day=None,
    start: time = time(10, 0),
) -> express_booking.ExpressOffer:
    return express_booking.ExpressOffer(
        service_id=service_id,
        service_name=service_name,
        day=day or datetime.now(settings.tz).date(),
        window_open=time(9, 0),
        window_close=time(19, 0),
        earliest_start=start,
        slot_button_id="slot_0",
    )


def _patch_find(monkeypatch, offer):
    monkeypatch.setattr(
        express_booking, "find_earliest_offer", AsyncMock(return_value=offer)
    )


def _stub_booking(engine, monkeypatch, created):
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt-1"
    engine.gws.get_booking_by_id = lambda *a, **k: None
    engine.gws.mark_booking_cancelled = lambda *a, **k: None
    engine.gws.cancel_calendar_event = lambda *a, **k: None

    def create_booking(**kwargs):
        created.update(kwargs)
        return {"booking_id": "BK-EXP1"}

    engine.gws.create_booking_record = create_booking
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    monkeypatch.setattr(
        ai_enquiry, "_spawn", lambda coro: coro.close()
    )
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)


def _all_text(engine) -> str:
    parts = []
    for call in engine.wa.send_text.await_args_list:
        if len(call.args) > 1:
            parts.append(str(call.args[1]))
    for call in engine.wa.send_ai_buttons.await_args_list:
        if len(call.args) > 1:
            parts.append(str(call.args[1]))
    for call in engine.wa.send_interactive_buttons.await_args_list:
        kwargs = call.kwargs
        parts.append(str(kwargs.get("body_text", "")))
        parts.append(str(kwargs.get("header_text", "")))
    return "\n".join(parts)


async def test_fresh_express_book_sends_express_screen_without_stale_copy(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    _patch_find(monkeypatch, _offer())

    await _send(engine, "Book Consultation (express_book)")

    assert engine.wa.send_ai_buttons.await_count == 1
    body = engine.wa.send_ai_buttons.await_args.args[1]
    buttons = engine.wa.send_ai_buttons.await_args.args[2]
    assert "slot list refreshed" not in body.lower()
    assert [b["title"] for b in buttons] == [
        "Book 10:00 AM",
        "Other Date & Time",
        "Change Treatment",
    ]
    assert [b["id"] for b in buttons] == ["slot_0", "exp_other", "exp_treatment"]
    session = engine.sessions.get_session(PHONE)
    assert session["state"] == "AWAITING_SLOT_CHOICE"
    assert session["offered_slots"][0]["display_time"] == "10:00 AM"


async def test_nudge_book_also_opens_express_screen(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    _patch_find(monkeypatch, _offer())

    await _send(engine, "Book Consultation (nudge_book)", mid="wamid.express.nudge")

    engine.wa.send_ai_buttons.assert_awaited_once()
    assert "Earliest slot" in engine.wa.send_ai_buttons.await_args.args[1]


async def test_ai_ready_to_book_opens_express_screen(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    _patch_find(monkeypatch, _offer())
    ai_enquiry._ACTIVE_ROUTER = engine

    await ai_enquiry._dispatch_express_book(PHONE, "Test User")

    engine.wa.send_ai_buttons.assert_awaited_once()
    body = engine.wa.send_ai_buttons.await_args.args[1]
    assert "Earliest slot" in body


def _stub_dates(engine, monkeypatch):
    _stub_services(engine)
    monkeypatch.setattr(
        engine,
        "_get_next_open_dates",
        lambda count=7: [
            {
                "id": "date_2026-12-03",
                "date_iso": "2026-12-03",
                "title": "Thu, 03 Dec 2026",
                "description": "Open 09:00 - 19:00",
            }
        ],
    )


async def test_stale_slot_tap_still_sends_stale_message(
    engine, monkeypatch, tmp_session_db
):
    _stub_dates(engine, monkeypatch)
    engine.sessions.reset_session(PHONE)

    await _send(engine, "9:30 AM (slot_2)", mid="wamid.express.stale")

    assert "slot list refreshed" in _all_text(engine).lower()


async def test_stale_date_tap_still_sends_stale_message(
    engine, monkeypatch, tmp_session_db
):
    _stub_dates(engine, monkeypatch)

    await _send(engine, "Bad date (date_nope)", mid="wamid.express.staledate")

    assert "slot list refreshed" in _all_text(engine).lower()


async def test_express_book_button_books_the_express_service(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    _patch_find(
        monkeypatch,
        _offer(
            service_id="svc_hair",
            service_name="Hair Transplant Consultation",
            start=time(10, 0),
        ),
    )
    session_store.set_treatment_context(
        PHONE, "svc_hair", "Hair Transplant Consultation"
    )

    await _send(engine, "Book Consultation (express_book)")

    created = {}
    _stub_booking(engine, monkeypatch, created)
    await _send(engine, "Book 10:00 AM (slot_0)", mid="wamid.express.book")

    assert created["service"] == "Hair Transplant Consultation"
    assert "slot list refreshed" not in _all_text(engine).lower()
    assert "BK-EXP1" in engine.wa.send_text.await_args.args[1]


async def test_express_screen_uses_treatment_context(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    captured = {}

    async def fake_find(phone, service_id, service_name, *, now=None):
        captured["id"] = service_id
        captured["name"] = service_name
        return _offer(service_id=service_id, service_name=service_name)

    monkeypatch.setattr(express_booking, "find_earliest_offer", fake_find)
    session_store.set_treatment_context(
        PHONE, "svc_hair", "Hair Transplant Consultation"
    )

    await _send(engine, "Book Consultation (express_book)")

    assert captured == {
        "id": "svc_hair",
        "name": "Hair Transplant Consultation",
    }
    assert "Hair Transplant Consultation" in engine.wa.send_ai_buttons.await_args.args[1]


async def test_express_screen_defaults_to_general_consultation(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    _patch_find(monkeypatch, _offer())

    await _send(engine, "Book Consultation (express_book)")

    assert "General Consultation" in engine.wa.send_ai_buttons.await_args.args[1]


async def test_express_screen_ignores_context_older_than_48h(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    captured = {}

    async def fake_find(phone, service_id, service_name, *, now=None):
        captured["name"] = service_name
        return _offer(service_id=service_id, service_name=service_name)

    monkeypatch.setattr(express_booking, "find_earliest_offer", fake_find)
    session_store.set_treatment_context(
        PHONE,
        "svc_hair",
        "Hair Transplant Consultation",
        now=datetime.now(timezone.utc) - timedelta(hours=49),
    )

    await _send(engine, "Book Consultation (express_book)")

    assert captured["name"] == "General Consultation"


async def test_service_selection_stores_treatment_context(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    monkeypatch.setattr(
        engine,
        "_get_next_open_dates",
        lambda count=7: [
            {
                "id": "date_2026-12-03",
                "date_iso": "2026-12-03",
                "title": "Thu, 03 Dec 2026",
                "description": "Open 09:00 - 19:00",
            }
        ],
    )

    await _send(engine, "Hair Transplant Consultation (svc_hair)")

    ctx = session_store.get_treatment_context(PHONE)
    assert ctx is not None
    assert ctx.service_id == "svc_hair"
    assert ctx.service_name == "Hair Transplant Consultation"


async def test_completed_booking_clears_treatment_context(
    engine, monkeypatch, tmp_session_db
):
    session_store.set_treatment_context(
        PHONE, "svc_hair", "Hair Transplant Consultation"
    )
    today = datetime.now(settings.tz).date()
    engine.sessions.update_session(
        PHONE,
        state="AWAITING_SLOT_CHOICE",
        pending_service="Hair Transplant Consultation",
        pending_duration_mins=45,
        offered_slots=[
            {
                "date": today.isoformat(),
                "start_time": "10:00",
                "end_time": "10:45",
                "display_time": "10:00 AM",
                "start_iso": datetime.combine(today, time(10, 0), tzinfo=settings.tz).isoformat(),
                "end_iso": datetime.combine(today, time(10, 45), tzinfo=settings.tz).isoformat(),
                "period": "MORNING",
            }
        ],
    )
    created = {}
    _stub_booking(engine, monkeypatch, created)

    await engine._handle_confirm_slot(
        PHONE, "Test User", engine.sessions.get_session(PHONE), slot_idx=0
    )

    assert created["service"] == "Hair Transplant Consultation"
    assert session_store.get_treatment_context(PHONE) is None


async def test_failing_context_write_never_breaks_service_selection(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    monkeypatch.setattr(
        session_store,
        "set_treatment_context",
        MagicMock(side_effect=RuntimeError("db down")),
    )
    monkeypatch.setattr(
        engine,
        "_get_next_open_dates",
        lambda count=7: [],
    )

    await _send(engine, "Hair Transplant Consultation (svc_hair)")

    engine.wa.send_interactive_buttons.assert_awaited()


async def test_failing_context_clear_never_breaks_booking(
    engine, monkeypatch, tmp_session_db
):
    today = datetime.now(settings.tz).date()
    engine.sessions.update_session(
        PHONE,
        state="AWAITING_SLOT_CHOICE",
        pending_service="General Consultation",
        offered_slots=[
            {
                "date": today.isoformat(),
                "start_time": "11:00",
                "end_time": "11:30",
                "display_time": "11:00 AM",
                "start_iso": datetime.combine(today, time(11, 0), tzinfo=settings.tz).isoformat(),
                "end_iso": datetime.combine(today, time(11, 30), tzinfo=settings.tz).isoformat(),
                "period": "MORNING",
            }
        ],
    )
    created = {}
    _stub_booking(engine, monkeypatch, created)
    monkeypatch.setattr(
        session_store,
        "clear_treatment_context",
        MagicMock(side_effect=RuntimeError("db down")),
    )

    await engine._handle_confirm_slot(
        PHONE, "Test User", engine.sessions.get_session(PHONE), slot_idx=0
    )

    assert "BK-EXP1" in engine.wa.send_text.await_args.args[1]


async def test_exp_other_calls_the_seam_exactly_once(engine, monkeypatch):
    seam = AsyncMock()
    monkeypatch.setattr(express_booking, "open_other_date_time", seam)

    await _send(engine, "Other Date & Time (exp_other)")

    seam.assert_awaited_once_with(PHONE, "Test User")


async def test_exp_treatment_opens_services_menu(engine, monkeypatch):
    services = AsyncMock()
    monkeypatch.setattr(engine, "_send_service_list", services)

    await _send(engine, "Change Treatment (exp_treatment)")

    services.assert_awaited_once_with(PHONE, "Test User")


async def test_no_offer_uses_existing_date_flow_not_stale_copy(
    engine, monkeypatch, tmp_session_db
):
    _stub_services(engine)
    monkeypatch.setattr(
        express_booking, "find_earliest_offer", AsyncMock(return_value=None)
    )
    greeting = AsyncMock()
    monkeypatch.setattr(engine, "_send_day_first_greeting", greeting)

    await _send(engine, "Book Consultation (express_book)")

    greeting.assert_awaited_once()
    assert greeting.await_args.kwargs["force_new_booking"] is True
    assert "slot list refreshed" not in _all_text(engine).lower()


@pytest.mark.parametrize(
    "value",
    [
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
        "rem_confirm_BK123",
    ],
)
def test_button_id_pattern_positives(value):
    assert booking_engine.BUTTON_ID_PATTERN.fullmatch(value)


@pytest.mark.parametrize(
    "value", ["rem_confirm_", "rem_confirm", "exp_otherx", "exp_", "nudge_"]
)
def test_button_id_pattern_negatives(value):
    assert not booking_engine.BUTTON_ID_PATTERN.fullmatch(value)


@pytest.mark.parametrize("case", ["emergency", "doctor", "active_state", "button"])
async def test_priority_paths_never_call_ai(
    engine, monkeypatch, doctor_phone, case
):
    handler = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", handler)

    if case == "emergency":
        await _send(engine, "I have severe bleeding", mid="wamid.exp.p1")
    elif case == "doctor":
        monkeypatch.setattr(engine, "_handle_doctor_followup_command", AsyncMock())
        await _send(
            engine,
            "#FU 9847012345 14d Root Canal",
            phone=doctor_phone,
            mid="wamid.exp.p2",
        )
    elif case == "active_state":
        engine.sessions.update_session(PHONE, state="AWAITING_SLOT_CHOICE")
        monkeypatch.setattr(engine, "_handle_confirm_slot", AsyncMock())
        await _send(engine, "1", mid="wamid.exp.p3")
    else:
        monkeypatch.setattr(engine, "_start_express_booking", AsyncMock())
        await _send(engine, "Book (express_book)", mid="wamid.exp.p4")

    handler.assert_not_awaited()
