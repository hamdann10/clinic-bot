from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import ai_enquiry
import google_services
import session_store
import whatsapp_client

PHONE = "919876543210"


def _reply(**overrides):
    data = {
        "reply_text": "We can help with that.",
        "language": "en",
        "intent": "enquiry",
        "concern_summary": "Wants treatment information.",
        "suggested_service_id": None,
        "handoff_human": False,
    }
    data.update(overrides)
    return data


def _patch_common(monkeypatch, reply):
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(google_services, "get_clinic_kb", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(session_store, "record_enquiry_activity", MagicMock())
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_dispatch_express_book", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "call_groq", AsyncMock(return_value=reply))


@pytest.mark.parametrize(
    "reply_kwargs, expected_ids",
    [
        ({"handoff_human": True}, ["ai_human", "express_book"]),
        ({"intent": "human_handoff", "handoff_human": True}, ["ai_human", "express_book"]),
        ({"intent": "ready_to_book"}, ["express_book"]),
        ({"intent": "out_of_scope"}, ["ai_services", "express_book"]),
        ({"intent": "enquiry"}, ["express_book", "ai_services"]),
        (
            {"intent": "enquiry", "suggested_service_id": "svc_general"},
            ["express_book"],
        ),
    ],
)
def test_choose_buttons_exact_table(reply_kwargs, expected_ids):
    reply = ai_enquiry.AIReply.model_validate(_reply(**reply_kwargs))
    buttons = ai_enquiry.choose_buttons(reply)

    assert [b["id"] for b in buttons] == expected_ids
    assert all(b["title"] != "Talk to Reception" for b in buttons)


def test_human_button_title_is_request_callback():
    assert ai_enquiry.BUTTON_TITLES[ai_enquiry.BTN_HUMAN] == "Request Callback"
    assert len(ai_enquiry.BUTTON_TITLES[ai_enquiry.BTN_HUMAN]) == 16


async def test_routine_enquiry_without_treatment_sends_two_buttons(monkeypatch):
    _patch_common(monkeypatch, ai_enquiry.AIReply.model_validate(_reply()))

    result = await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="hello", message_id="wamid.qe.1", client=None
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert [b["title"] for b in args[2]] == ["Book Consultation", "See Treatments"]


async def test_routine_enquiry_with_treatment_sends_only_book(monkeypatch):
    _patch_common(
        monkeypatch,
        ai_enquiry.AIReply.model_validate(_reply(suggested_service_id="svc_general")),
    )

    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="hello", message_id="wamid.qe.2", client=None
    )
    await ai_enquiry.drain_background_tasks()

    args = whatsapp_client.send_ai_buttons.await_args.args
    assert [b["id"] for b in args[2]] == ["express_book"]


async def test_handoff_lead_and_alert(monkeypatch):
    _patch_common(
        monkeypatch,
        ai_enquiry.AIReply.model_validate(
            _reply(intent="human_handoff", handoff_human=True)
        ),
    )

    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="human please", message_id="wamid.qe.3", client=None
    )
    await ai_enquiry.drain_background_tasks()

    assert google_services.upsert_lead.await_args.args[5] == "Callback Requested"
    ai_enquiry._alert_reception.assert_awaited_once()
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert [b["title"] for b in args[2]] == ["Request Callback", "Book Consultation"]


async def test_alert_deduped_within_600_seconds(monkeypatch, mock_wa):
    clock = [1000.0]
    monkeypatch.setattr(ai_enquiry.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ai_enquiry.settings, "reception_alert_phone", "919000000000")
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", MagicMock(return_value=mock_wa)
    )

    await ai_enquiry._alert_reception(PHONE, "Test User", "Concern")
    await ai_enquiry._alert_reception(PHONE, "Test User", "Concern")
    assert mock_wa.send_text.await_count == 1

    clock[0] += 601.0
    await ai_enquiry._alert_reception(PHONE, "Test User", "Concern")
    assert mock_wa.send_text.await_count == 2


async def test_ai_human_tap_always_acks_but_dedupes_alert(monkeypatch, mock_wa):
    clock = [2000.0]
    monkeypatch.setattr(ai_enquiry.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ai_enquiry.settings, "reception_alert_phone", "919000000000")
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", MagicMock(return_value=mock_wa)
    )

    await ai_enquiry._alert_reception(PHONE, "Test User", "First")
    await ai_enquiry.handle_ai_human_button(PHONE, "Test User")
    await ai_enquiry.drain_background_tasks()

    assert mock_wa.send_text.await_count == 2
    mock_wa.send_text.assert_any_await(PHONE, ai_enquiry.HANDOFF_ACK_TEXT)

    clock[0] += 601.0
    await ai_enquiry.handle_ai_human_button(PHONE, "Test User")
    await ai_enquiry.drain_background_tasks()
    assert mock_wa.send_text.await_count == 4


async def test_rate_limit_bubble_then_false(monkeypatch):
    reply = ai_enquiry.AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)
    monkeypatch.setattr(ai_enquiry.settings, "ai_max_calls_per_phone_per_hour", 1)

    first = await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="one", message_id="wamid.rl.1", client=None
    )
    second = await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="two", message_id="wamid.rl.2", client=None
    )
    third = await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="three", message_id="wamid.rl.3", client=None
    )
    await ai_enquiry.drain_background_tasks()

    assert first is True
    assert second is True
    assert third is False
    assert ai_enquiry.call_groq.await_count == 1
    assert whatsapp_client.send_ai_buttons.await_count == 2
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert args[1] == ai_enquiry.RATE_LIMIT_TEXT
    assert [b["title"] for b in args[2]] == ["Request Callback", "Book Consultation"]
    session_store.suppress_nudge.assert_called()


async def test_rate_limit_bubble_can_repeat_after_an_hour(monkeypatch):
    reply = ai_enquiry.AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)
    monkeypatch.setattr(ai_enquiry.settings, "ai_max_calls_per_phone_per_hour", 1)

    clock = [3000.0]
    monkeypatch.setattr(ai_enquiry.time, "monotonic", lambda: clock[0])

    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="one", message_id="wamid.rl.4", client=None
    )
    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="two", message_id="wamid.rl.5", client=None
    )
    assert whatsapp_client.send_ai_buttons.await_count == 2

    clock[0] += 3601.0
    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="three", message_id="wamid.rl.6", client=None
    )
    await ai_enquiry.handle_free_text(
        phone=PHONE, whatsapp_name="Test User", text="four", message_id="wamid.rl.7", client=None
    )
    assert whatsapp_client.send_ai_buttons.await_count == 4


def test_reset_ai_state_clears_dedupe_and_limit_state():
    ai_enquiry._SEEN_IDS["x"] = None
    ai_enquiry._RATE_BUCKETS["p"] = MagicMock()
    ai_enquiry._WINDOW_BUCKETS["p"] = MagicMock()
    ai_enquiry._alert_recent["p"] = 1.0
    ai_enquiry._rl_notified["p"] = 1.0

    ai_enquiry._reset_ai_state()

    assert not ai_enquiry._SEEN_IDS
    assert not ai_enquiry._RATE_BUCKETS
    assert not ai_enquiry._WINDOW_BUCKETS
    assert not ai_enquiry._alert_recent
    assert not ai_enquiry._rl_notified
