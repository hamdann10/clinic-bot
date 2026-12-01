from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import ai_enquiry
import google_services
import session_store
import whatsapp_client
from ai_enquiry import (
    AIBadResponse,
    AIRateLimited,
    AIReply,
    AITimeout,
    AI_REPLY_JSON_SCHEMA,
    build_groq_payload,
    build_system_prompt,
    call_groq,
    choose_buttons,
    format_kb_for_prompt,
    handle_free_text,
)
from google_services import KBEntry


PHONE = "919876543210"


@pytest.fixture(autouse=True)
def block_network():
    """Use httpx.MockTransport in this module; no real network is permitted."""
    yield


@pytest.fixture(autouse=True)
def _reset_ai_state():
    ai_enquiry._reset_state_for_tests()
    yield
    ai_enquiry._reset_state_for_tests()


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


def _ok(content):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": json.dumps(content)}}]},
    )


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _enable(monkeypatch):
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")


def _patch_common(monkeypatch, reply):
    _enable(monkeypatch)
    monkeypatch.setattr(
        google_services, "get_clinic_kb", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(
        whatsapp_client, "send_ai_buttons", AsyncMock(return_value={})
    )
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_dispatch_express_book", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "call_groq", AsyncMock(return_value=reply))


def test_schema_is_strict_and_has_no_max_length():
    schema = AI_REPLY_JSON_SCHEMA

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert "maxLength" not in json.dumps(schema)


async def test_payload_contains_groq_strict_contract(monkeypatch):
    monkeypatch.setattr(ai_enquiry.settings, "groq_model", "openai/gpt-oss-120b")
    monkeypatch.setattr(ai_enquiry.settings, "groq_reasoning_effort", "low")
    monkeypatch.setattr(ai_enquiry.settings, "groq_max_completion_tokens", 1024)

    payload = build_groq_payload(
        "system",
        [{"role": "user", "content": "old"}],
        "new",
        strict=True,
    )

    assert payload["model"] == "openai/gpt-oss-120b"
    assert payload["reasoning_effort"] == "low"
    assert payload["include_reasoning"] is False
    assert payload["max_completion_tokens"] == 1024
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["name"] == "clinic_enquiry_reply"
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert payload["response_format"]["json_schema"]["schema"] is AI_REPLY_JSON_SCHEMA


async def test_payload_message_order_and_user_truncation(monkeypatch):
    monkeypatch.setattr(ai_enquiry.settings, "groq_strict_schema", False)

    payload = build_groq_payload(
        "system",
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "second"},
        ],
        "x" * 600,
        strict=False,
    )

    messages = payload["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == "first"
    assert messages[2]["content"] == "second"
    assert len(messages[3]["content"]) == 500
    assert payload["response_format"]["json_schema"]["strict"] is False


async def test_valid_response_parses_to_ai_reply():
    async def handler(request):
        return _ok(_reply())

    async with _client(handler) as client:
        reply = await call_groq(client, "secret", {}, 1.0)

    assert isinstance(reply, AIReply)
    assert reply.intent == "enquiry"


async def test_reply_text_and_concern_summary_are_truncated():
    reply = AIReply.model_validate(
        _reply(
            reply_text="word " * 250,
            concern_summary="c" * 200,
        )
    )

    assert len(reply.reply_text) <= 900
    assert len(reply.concern_summary) == 120


async def test_invalid_intent_raises_bad_response():
    async def handler(request):
        return _ok(_reply(intent="diagnose"))

    async with _client(handler) as client:
        with pytest.raises(AIBadResponse):
            await call_groq(client, "secret", {}, 1.0)


async def test_non_json_content_raises_bad_response():
    async def handler(request):
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "not-json"}}]}
        )

    async with _client(handler) as client:
        with pytest.raises(AIBadResponse):
            await call_groq(client, "secret", {}, 1.0)


async def test_missing_choices_raises_bad_response():
    async def handler(request):
        return httpx.Response(200, json={"id": "x"})

    async with _client(handler) as client:
        with pytest.raises(AIBadResponse):
            await call_groq(client, "secret", {}, 1.0)


async def test_http_429_raises_rate_limited():
    async def handler(request):
        return httpx.Response(429, json={"error": "rate"})

    async with _client(handler) as client:
        with pytest.raises(AIRateLimited):
            await call_groq(client, "secret", {}, 1.0)


async def test_http_500_raises_bad_response_without_key():
    async def handler(request):
        return httpx.Response(500, text="server error")

    async with _client(handler) as client:
        with pytest.raises(AIBadResponse) as exc_info:
            await call_groq(client, "super-secret-key", {}, 1.0)

    assert "super-secret-key" not in str(exc_info.value)


async def test_read_timeout_raises_ai_timeout():
    async def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    async with _client(handler) as client:
        with pytest.raises(AITimeout):
            await call_groq(client, "secret", {}, 1.0)


async def test_hung_transport_hits_wall_clock_timeout():
    async def handler(request):
        await asyncio.sleep(0.5)
        return _ok(_reply())

    async with _client(handler) as client:
        with pytest.raises(AITimeout):
            await call_groq(client, "secret", {}, 0.1)


async def test_banned_phrase_raises_bad_response():
    async def handler(request):
        return _ok(_reply(reply_text="100% guaranteed result"))

    async with _client(handler) as client:
        with pytest.raises(AIBadResponse, match="banned_phrase"):
            await call_groq(client, "secret", {}, 1.0)


async def test_authorization_header_uses_bearer_key():
    seen = {}

    async def handler(request):
        seen["authorization"] = request.headers.get("authorization")
        return _ok(_reply())

    async with _client(handler) as client:
        await call_groq(client, "abc123", {}, 1.0)

    assert seen["authorization"] == "Bearer abc123"


def test_choose_buttons_exact_mapping():
    handoff = AIReply.model_validate(_reply(handoff_human=True))
    ready = AIReply.model_validate(_reply(intent="ready_to_book"))
    out_of_scope = AIReply.model_validate(_reply(intent="out_of_scope"))
    enquiry = AIReply.model_validate(_reply(intent="enquiry"))

    assert [b["id"] for b in choose_buttons(handoff)] == [
        "ai_human",
        "express_book",
    ]
    assert [b["id"] for b in choose_buttons(ready)] == ["express_book"]
    assert [b["id"] for b in choose_buttons(out_of_scope)] == [
        "ai_services",
        "express_book",
    ]
    assert [b["id"] for b in choose_buttons(enquiry)] == [
        "express_book",
        "ai_services",
    ]
    assert all(len(b["title"]) <= 20 for b in choose_buttons(enquiry))


def test_format_kb_handles_empty_and_max_chars():
    assert format_kb_for_prompt([]) == "(no clinic knowledge base entries)"

    entries = [
        KBEntry("Hair", "Transplant", "FUE details", "Rs 1", "2 days"),
        KBEntry("Dental", "Implant", "Single tooth", "Rs 2", "1 day"),
    ]
    text = format_kb_for_prompt(entries, max_chars=80)

    assert "Hair" in text
    assert "Dental" not in text


def test_build_system_prompt_injects_kb_and_service_ids():
    prompt = build_system_prompt("KB-LINE", ["svc_general", "svc_hair"])

    assert "KB-LINE" in prompt
    assert "svc_general, svc_hair" in prompt
    assert "Never diagnose" in prompt


async def test_handle_free_text_enquiry_sends_one_bubble_and_writes_history(monkeypatch):
    reply = AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)

    result = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hair transplant cost entha?",
        message_id="wamid.ai.1",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    whatsapp_client.send_ai_buttons.assert_awaited_once()
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert args[0] == PHONE
    assert args[1] == reply.reply_text
    assert [b["id"] for b in args[2]] == [
        "express_book",
        "ai_services",
    ]
    assert session_store.append_ai_turn.call_count == 2
    google_services.upsert_lead.assert_awaited_once()
    assert google_services.upsert_lead.await_args.args[5] == "New Enquiry"


async def test_handle_free_text_ready_to_book_dispatches_express_book(monkeypatch):
    reply = AIReply.model_validate(_reply(intent="ready_to_book"))
    _patch_common(monkeypatch, reply)

    result = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="I want to book a consultation",
        message_id="wamid.ai.2",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    whatsapp_client.send_ai_buttons.assert_not_awaited()
    ai_enquiry._dispatch_express_book.assert_awaited_once_with(PHONE, "Test User")
    assert session_store.append_ai_turn.call_count == 2


async def test_handle_free_text_handoff_alerts_and_uses_book_button(monkeypatch):
    reply = AIReply.model_validate(
        _reply(intent="human_handoff", handoff_human=True)
    )
    _patch_common(monkeypatch, reply)

    result = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="I am angry and my surgery site is swelling",
        message_id="wamid.ai.3",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    ai_enquiry._alert_reception.assert_awaited_once()
    args = whatsapp_client.send_ai_buttons.await_args.args
    assert [b["id"] for b in args[2]] == ["ai_human", "express_book"]
    assert google_services.upsert_lead.await_args.args[5] == "Callback Requested"


async def test_handle_free_text_unknown_service_id_becomes_none(monkeypatch):
    reply = AIReply.model_validate(_reply(suggested_service_id="svc_unknown"))
    _patch_common(monkeypatch, reply)

    await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="tell me about treatment",
        message_id="wamid.ai.4",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert google_services.upsert_lead.await_args.args[3] == ""


async def test_handle_free_text_rate_limit_skips_http(monkeypatch):
    reply = AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)
    monkeypatch.setattr(
        ai_enquiry.settings, "ai_max_calls_per_phone_per_hour", 2
    )

    for index in range(3):
        result = await handle_free_text(
            phone=PHONE,
            whatsapp_name="Test User",
            text=f"question {index}",
            message_id=f"wamid.rate.{index}",
            client=None,
        )

    await ai_enquiry.drain_background_tasks()

    assert result is True
    assert ai_enquiry.call_groq.await_count == 2
    assert whatsapp_client.send_ai_buttons.await_args.args[1] == ai_enquiry.RATE_LIMIT_TEXT


async def test_handle_free_text_duplicate_message_id_is_ignored(monkeypatch):
    reply = AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)

    first = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hello",
        message_id="wamid.dup",
        client=None,
    )
    second = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hello again",
        message_id="wamid.dup",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert first is True
    assert second is False
    assert ai_enquiry.call_groq.await_count == 1


async def test_handle_free_text_timeout_falls_back_without_side_effects(monkeypatch):
    reply = AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)
    ai_enquiry.call_groq.side_effect = AITimeout("timeout")

    result = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hello",
        message_id="wamid.timeout",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert result is False
    whatsapp_client.send_ai_buttons.assert_not_awaited()
    session_store.append_ai_turn.assert_not_called()
    google_services.upsert_lead.assert_not_awaited()


async def test_handle_free_text_send_failure_returns_false_without_history(monkeypatch):
    reply = AIReply.model_validate(_reply())
    _patch_common(monkeypatch, reply)
    whatsapp_client.send_ai_buttons.side_effect = RuntimeError("send failed")

    result = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hello",
        message_id="wamid.sendfail",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert result is False
    session_store.append_ai_turn.assert_not_called()


async def test_blank_reception_phone_skips_alert_without_error(monkeypatch):
    monkeypatch.setattr(ai_enquiry.settings, "reception_alert_phone", "")

    await ai_enquiry._alert_reception(PHONE, "Test User", "Concern")


async def test_handle_ai_human_button_schedules_lead_alert_and_ack(monkeypatch, mock_wa):
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(
        whatsapp_client, "WhatsAppClient", MagicMock(return_value=mock_wa)
    )

    await ai_enquiry.handle_ai_human_button(PHONE, "Test User")
    await ai_enquiry.drain_background_tasks()

    google_services.upsert_lead.assert_awaited_once()
    assert google_services.upsert_lead.await_args.kwargs["status"] == "Callback Requested"
    ai_enquiry._alert_reception.assert_awaited_once()
    mock_wa.send_text.assert_awaited_once_with(PHONE, ai_enquiry.HANDOFF_ACK_TEXT)


async def test_send_ai_buttons_validation_happens_before_post(monkeypatch):
    wa = whatsapp_client.WhatsAppClient()
    post = AsyncMock()
    monkeypatch.setattr(wa, "_post", post)

    with pytest.raises(ValueError):
        await wa.send_ai_buttons(PHONE, "body", [{"id": str(i), "title": "t"} for i in range(4)])
    with pytest.raises(ValueError):
        await wa.send_ai_buttons(PHONE, "body", [{"id": "x", "title": "x" * 21}])
    with pytest.raises(ValueError):
        await wa.send_ai_buttons(PHONE, "", [{"id": "x", "title": "t"}])

    post.assert_not_awaited()
