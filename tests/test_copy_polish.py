from __future__ import annotations

from datetime import datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_enquiry
import booking_engine
import google_services
import nudge
import session_store
import ux_copy
import whatsapp_client
from config import get_settings

PHONE = "919876543210"
settings = get_settings()


def _send(engine, text: str, *, name: str = "Test User", mid: str = "wamid.copy.1"):
    return engine.process_incoming_message(
        user_phone=PHONE,
        profile_name=name,
        message_id=mid,
        message_text=text,
    )


def _services(*names):
    return [
        {
            "service_id": f"svc_{index}",
            "service_name": name,
            "duration_mins": 30,
            "fee": 500.0,
            "description": f"Description {index}",
        }
        for index, name in enumerate(names)
    ]


def _rows(engine):
    call = engine.wa.send_interactive_list.await_args
    return call.kwargs["sections"][0]["rows"]


def _set_services(engine, *names):
    engine._get_cached_services = lambda: _services(*names)


async def test_greeting_uses_first_name_only(engine):
    engine.gws.get_active_booking_for_user = lambda **k: None
    await _send(engine, "hi", name="Hamdan N")

    body = engine.wa.send_ai_buttons.await_args.args[1]
    assert body.startswith("Hi Hamdan!")
    assert "Hamdan N" not in body


async def test_active_booking_greeting_uses_first_name(engine):
    engine.gws.get_active_booking_for_user = lambda **k: {
        "booking_id": "BK-1",
        "appointment_date": "2026-12-03",
        "start_iso": "2026-12-03T10:00:00+05:30",
        "service": "General Consultation",
    }

    await _send(engine, "hi", name="Hamdan N")

    kwargs = engine.wa.send_interactive_buttons.await_args.kwargs
    assert kwargs["body_text"].startswith("Hi Hamdan!")
    assert "Hamdan N" not in kwargs["body_text"]
    assert [title for _, title in kwargs["buttons"]] == ["Reschedule", "Cancel"]


async def test_emoji_only_name_greets_without_name(engine):
    engine.gws.get_active_booking_for_user = lambda **k: None
    await _send(engine, "hi", name="😀")

    body = engine.wa.send_ai_buttons.await_args.args[1]
    assert body.startswith("Hi there!")


async def test_service_list_uses_first_name_in_body(engine):
    _set_services(engine, "General Consultation")

    await engine._send_service_list(PHONE, "Hamdan N")

    body = engine.wa.send_interactive_list.await_args.kwargs["body_text"]
    assert "Hamdan?" in body
    assert "Hamdan N" not in body


async def test_booking_stores_full_name_and_greets_first_name(engine, monkeypatch):
    today = datetime.now(settings.tz).date()
    engine.sessions.update_session(
        PHONE,
        state="AWAITING_SLOT_CHOICE",
        pending_service="General Consultation",
        offered_slots=[
            {
                "date": today.isoformat(),
                "start_time": "10:00",
                "end_time": "10:30",
                "display_time": "10:00 AM",
                "start_iso": datetime.combine(today, time(10, 0), tzinfo=settings.tz).isoformat(),
                "end_iso": datetime.combine(today, time(10, 30), tzinfo=settings.tz).isoformat(),
                "period": "MORNING",
            }
        ],
    )
    created = {}
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt"
    engine.gws.get_booking_by_id = lambda *a, **k: None

    def create_booking(**kwargs):
        created.update(kwargs)
        return {"booking_id": "BK-NAME1"}

    engine.gws.create_booking_record = create_booking
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_spawn", lambda coro: coro.close())
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)

    await engine._handle_confirm_slot(
        PHONE, "Hamdan N", engine.sessions.get_session(PHONE), slot_idx=0
    )

    assert created["patient_name"] == "Hamdan N"
    card = engine.wa.send_text.await_args.args[1]
    assert "See you soon, *Hamdan*!" in card
    assert "Hamdan N" not in card


async def test_nudge_lead_keeps_full_whatsapp_name(engine, monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)
    monkeypatch.setattr(ai_enquiry, "_spawn", lambda coro: coro.close())
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)
    monkeypatch.setattr(session_store, "get_enquiry_language", lambda *a: "en")
    fake_client = MagicMock()
    fake_client.send_text = AsyncMock()
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client)
    )

    await nudge.handle_nudge_callback(PHONE, "Hamdan N")

    assert upsert.call_args.args[1] == "Hamdan N"


async def test_date_list_rows_have_no_description(engine, monkeypatch):
    monkeypatch.setattr(
        engine,
        "_get_next_open_dates",
        lambda count=7: [
            {"id": "date_2026-12-03", "title": "Thu, 03 Dec", "description": "Open"}
        ],
    )

    await engine._send_more_dates_list(
        PHONE, "Test User", {"pending_service": "General Consultation"}
    )

    for row in _rows(engine):
        assert "description" not in row


async def test_time_list_rows_have_no_description(engine):
    await engine._send_slot_list_for_day(
        PHONE,
        "Test User",
        {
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
        },
    )

    for row in _rows(engine):
        assert "description" not in row


async def test_no_list_repeats_one_description_on_every_row(engine, monkeypatch):
    _set_services(engine, "General Consultation", "Hair Transplant")
    await engine._send_service_list(PHONE, "Test User")
    service_sections = engine.wa.send_interactive_list.await_args.kwargs["sections"][0]["rows"]

    for rows in [service_sections]:
        descriptions = [row.get("description") for row in rows]
        if len(rows) > 1 and all(descriptions):
            assert len(set(descriptions)) > 1


async def test_treatment_title_truncates_on_word_boundary(engine):
    _set_services(engine, "Teeth whitening consultation")

    await engine._send_service_list(PHONE, "Test User")

    row = _rows(engine)[0]
    assert row["title"] == "Teeth whitening"
    assert len(row["title"]) <= 24
    assert not row["title"].endswith("consulta")
    assert row["description"] == "Teeth whitening consultation"


async def test_short_treatment_title_is_unchanged(engine):
    _set_services(engine, "Root Canal")

    await engine._send_service_list(PHONE, "Test User")

    row = _rows(engine)[0]
    assert row["title"] == "Root Canal"
    assert row["description"] == "Description 0"


async def test_single_long_word_title_uses_ellipsis(engine):
    _set_services(engine, "A" * 30)

    await engine._send_service_list(PHONE, "Test User")

    row = _rows(engine)[0]
    assert len(row["title"]) <= 24
    assert row["title"].endswith("…")
    assert row["description"] == "A" * 30


async def test_colliding_titles_are_kept_with_distinct_descriptions(engine):
    _set_services(
        engine,
        "Teeth whitening consultation",
        "Teeth whitening appointment",
    )

    await engine._send_service_list(PHONE, "Test User")

    rows = _rows(engine)
    assert [row["title"] for row in rows] == ["Teeth whitening", "Teeth whitening"]
    assert rows[0]["description"] != rows[1]["description"]


def test_no_fake_placeholders_in_source():
    for name in ("booking_engine.py", "google_services.py"):
        source = Path(name).read_text(encoding="utf-8")
        assert "+91-98470-00000" not in source
        assert "Your+Clinic+Name" not in source
        assert "Your Clinic Name" not in source


def test_blank_clinic_config_has_no_fake_placeholders(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "")
    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "")

    card = engine._boarding_pass_text(
        intro="See you soon!",
        pretty_date="Thu, 03 Dec",
        display_time="10:00 AM",
        service="General Consultation",
        booking_id="BK-1",
    )

    assert "Need help?" not in card
    assert "Clinic Location" not in card
    assert ux_copy.clinic_name() == "our clinic"


def test_configured_clinic_config_appears_in_boarding_pass(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "Bright Smile")
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "+91 98470 11111")
    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "https://maps.example/x")

    card = engine._boarding_pass_text(
        intro="See you soon!",
        pretty_date="Thu, 03 Dec",
        display_time="10:00 AM",
        service="General Consultation",
        booking_id="BK-1",
    )

    assert "Need help? Call +91 98470 11111" in card
    assert "https://maps.example/x" in card
    assert card.splitlines()[-1] == ux_copy.FOOTER_LINE
