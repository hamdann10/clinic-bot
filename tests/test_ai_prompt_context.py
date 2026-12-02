from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_enquiry
import google_services
import session_store
import ux_copy
import whatsapp_client
from ai_enquiry import AIReply, build_system_prompt

PHONE = "919876543210"
SERVICES = [
    {"service_id": "svc_hair", "service_name": "Hair Transplant"},
    {"service_id": "svc_general", "service_name": "General Consultation"},
]


def _reply(**overrides) -> AIReply:
    data = {
        "reply_text": "We can help with that.",
        "language": "en",
        "intent": "enquiry",
        "concern_summary": "Wants treatment information.",
        "suggested_service_id": None,
        "handoff_human": False,
    }
    data.update(overrides)
    return AIReply.model_validate(data)


def _patch(monkeypatch, reply: AIReply) -> None:
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(google_services, "get_clinic_kb", AsyncMock(return_value=[]))
    monkeypatch.setattr(ai_enquiry, "_get_services", AsyncMock(return_value=SERVICES))
    monkeypatch.setattr(
        ai_enquiry,
        "_get_service_ids",
        AsyncMock(return_value=[s["service_id"] for s in SERVICES]),
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(session_store, "record_enquiry_activity", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_dispatch_express_book", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "call_groq", AsyncMock(return_value=reply))


async def _run(monkeypatch, reply: AIReply) -> bool:
    _patch(monkeypatch, reply)
    return await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="I want to know about hair transplant",
        message_id="wamid.ctx.1",
        client=None,
    )


async def test_enquiry_with_service_stores_context(monkeypatch):
    store = MagicMock()
    monkeypatch.setattr(session_store, "set_treatment_context", store)

    result = await _run(monkeypatch, _reply(suggested_service_id="svc_hair"))

    assert result is True
    store.assert_called_once_with(PHONE, "svc_hair", "Hair Transplant")


async def test_none_service_leaves_context_untouched(monkeypatch):
    store = MagicMock()
    monkeypatch.setattr(session_store, "set_treatment_context", store)

    result = await _run(monkeypatch, _reply(suggested_service_id=None))

    assert result is True
    store.assert_not_called()


async def test_out_of_scope_never_stores(monkeypatch):
    store = MagicMock()
    monkeypatch.setattr(session_store, "set_treatment_context", store)

    result = await _run(
        monkeypatch,
        _reply(intent="out_of_scope", suggested_service_id="svc_hair"),
    )

    assert result is True
    store.assert_not_called()


async def test_ready_to_book_stores_before_dispatch(monkeypatch):
    order = []
    monkeypatch.setattr(
        session_store,
        "set_treatment_context",
        MagicMock(side_effect=lambda *a, **k: order.append("store")),
    )
    _patch(monkeypatch, _reply(intent="ready_to_book", suggested_service_id="svc_hair"))
    ai_enquiry._dispatch_express_book.side_effect = lambda *a, **k: order.append(
        "dispatch"
    )

    result = await ai_enquiry.handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="book me",
        message_id="wamid.ctx.2",
        client=None,
    )

    assert result is True
    assert order == ["store", "dispatch"]


async def test_context_store_failure_does_not_break_reply(monkeypatch):
    monkeypatch.setattr(
        session_store,
        "set_treatment_context",
        MagicMock(side_effect=RuntimeError("db down")),
    )

    result = await _run(monkeypatch, _reply(suggested_service_id="svc_hair"))

    assert result is True
    whatsapp_client.send_ai_buttons.assert_awaited_once()


def test_prompt_contains_comfort_first_and_four_examples():
    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert "COMFORT FIRST" in prompt
    assert prompt.count("User:") == 4
    assert prompt.count("hair transplant cheyyumbol pain undo?") == 1
    assert "How long is recovery after a chin filler?" in prompt


def test_prompt_examples_have_no_malayalam_script_or_repeated_particle():
    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert re.search(r"[\u0d00-\u0d7f]", prompt) is None
    assert "kondu kondu" not in prompt.lower()


def test_prompt_uses_configured_clinic_display_name(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "Bright Smile")

    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert "assistant of Bright Smile, a Kerala" in prompt


def test_prompt_falls_back_to_generic_clinic_name(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")

    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert "assistant of our clinic, a Kerala" in prompt


def test_prompt_forbids_inventing_consultation_fee():
    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert "Never invent or state a consultation fee" in prompt


def test_prompt_keeps_hard_rules_services_and_kb():
    prompt = build_system_prompt("KB-LINE", ["svc_general", "svc_hair"])

    assert "1. Use ONLY facts from the CLINIC KNOWLEDGE BASE." in prompt
    assert "9. Output ONLY the JSON object required by the schema." in prompt
    assert "SERVICE IDS: svc_general, svc_hair" in prompt
    assert "KB-LINE" in prompt


def test_prompt_includes_active_booking_context():
    prompt = build_system_prompt(
        "KB-LINE",
        ["svc_general"],
        active_booking={
            "service": "General Consultation",
            "date": "Thu, 03 Dec",
            "time": "10:00 AM",
            "ref": "BK-123",
        },
    )

    assert "ACTIVE BOOKING" in prompt
    assert "General Consultation on Thu, 03 Dec at 10:00 AM" in prompt
    assert "(Ref: BK-123)" in prompt


def test_prompt_forbids_reception_team_phrasing():
    prompt = build_system_prompt("KB-LINE", ["svc_general"])

    assert 'Never use the phrase "reception team"' in prompt
    assert 'say "our clinic team" instead' in prompt


def test_prompt_is_under_size_limit_with_6000_char_kb():
    # The KB block itself is capped at 6000 chars by format_kb_for_prompt, so
    # the full prompt (template + KB) must stay comfortably under 10.5k.
    prompt = build_system_prompt("K" * 6000, ["svc_general"])

    assert prompt.count("K" * 6000) == 1
    assert len(prompt) < 10500
