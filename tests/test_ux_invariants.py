from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import ai_enquiry
import booking_engine
import nudge
import ux_copy

PHONE = "919876543210"
FOOTER_MARKERS = ("Need help?", "98470 00000")


async def _send(engine, text: str, *, name: str = "Test User", mid: str = "wamid.inv.1"):
    await engine.process_incoming_message(
        user_phone=PHONE,
        profile_name=name,
        message_id=mid,
        message_text=text,
    )


def _payloads(engine):
    return {
        "buttons": list(engine.wa.send_ai_buttons.await_args_list)
        + list(engine.wa.send_interactive_buttons.await_args_list),
        "lists": list(engine.wa.send_interactive_list.await_args_list),
        "texts": list(engine.wa.send_text.await_args_list),
    }


async def _drive_flows(engine, monkeypatch):
    monkeypatch.setattr(ai_enquiry, "handle_free_text", AsyncMock(return_value=False))
    engine.gws.get_active_booking_for_user.return_value = None

    await _send(engine, "hi", name="Hamdan N")
    engine._services_cache = (
        0.0,
        [
            {
                "service_id": "svc_general",
                "service_name": "General Consultation",
                "duration_mins": 30,
                "description": "Doctor checkup",
            }
        ],
    )
    await engine._send_service_list(PHONE, "Test User")
    engine._get_next_open_dates = lambda count=7: [
        {"id": "date_2026-12-03", "title": "Thu, 03 Dec", "description": "Open"}
    ]
    await engine._send_more_dates_list(PHONE, "Test User", {"pending_service": "General Consultation"})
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
    engine.compute_open_slots = lambda **kwargs: []
    await engine._handle_date_selected(PHONE, "Test User", "2026-12-03")
    await _send(engine, "severe bleeding", mid="wamid.inv.2")


async def test_reply_button_titles_and_bodies(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    for call in data["buttons"]:
        kwargs = call.kwargs
        args = call.args
        body = kwargs.get("body_text", args[1] if len(args) > 1 else "")
        buttons = kwargs.get("buttons", args[2] if len(args) > 2 else [])
        assert len(str(body)) <= 1024
        normalised = [
            {"id": b[0], "title": b[1]} if isinstance(b, tuple) else b for b in buttons
        ]
        assert 1 <= len(normalised) <= 3
        assert len({b["id"] for b in normalised}) == len(normalised)
        assert all(0 < len(b["title"]) <= 20 for b in normalised)


async def test_list_row_titles_and_bodies(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    for call in data["lists"]:
        kwargs = call.kwargs
        args = call.args
        body = kwargs.get("body_text", args[1] if len(args) > 1 else "")
        assert len(str(body)) <= 1024
        sections = kwargs.get("sections", args[3] if len(args) > 3 else [])
        for section in sections:
            for row in section.get("rows", []):
                assert len(row["title"]) <= ux_copy.LIST_TITLE_MAX


async def test_no_list_repeats_one_description_on_all_rows(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    for call in data["lists"]:
        kwargs = call.kwargs
        args = call.args
        sections = kwargs.get("sections", args[3] if len(args) > 3 else [])
        for section in sections:
            rows = section.get("rows", [])
            descriptions = [row.get("description", "") for row in rows]
            if len(rows) > 1 and all(descriptions):
                assert len(set(descriptions)) > 1


async def test_no_talk_to_reception_in_driven_flows(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    assert "Talk to Reception" not in str(data)


async def test_footer_only_on_boarding_pass(engine, monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "+91 98470 00000")
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    for call in data["buttons"] + data["lists"] + data["texts"]:
        for marker in FOOTER_MARKERS:
            assert marker not in str(call)


async def test_no_slot_waitlist_prompt_was_driven(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    assert any("Day Fully Booked" in str(call) for call in data["buttons"])


async def test_request_callback_only_on_earned_surfaces(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    greeting = data["buttons"][0].args[2]
    assert all(b["title"] != "Request Callback" for b in greeting)

    for call in data["buttons"]:
        buttons = call.kwargs.get(
            "buttons", call.args[2] if len(call.args) > 2 else []
        )
        normalised = [
            {"id": b[0], "title": b[1]} if isinstance(b, tuple) else b
            for b in buttons
        ]
        if "Request Callback" in [b["title"] for b in normalised]:
            body = call.kwargs.get(
                "body_text", call.args[1] if len(call.args) > 1 else ""
            )
            assert "Urgent Medical Alert" in str(body)

    nudge_titles = [b["title"] for b in nudge.NUDGE_BUTTONS]
    assert "Request Callback" in nudge_titles


async def test_all_interactive_bodies_within_limit(engine, monkeypatch):
    await _drive_flows(engine, monkeypatch)
    data = _payloads(engine)

    for call in data["buttons"] + data["lists"]:
        kwargs = call.kwargs
        args = call.args
        body = kwargs.get("body_text", args[1] if len(args) > 1 else "")
        assert len(str(body)) <= 1024
