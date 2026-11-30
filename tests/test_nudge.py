from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_enquiry
import google_services
import nudge
import session_store
import whatsapp_client
from session_store import NudgeCandidate


PHONE = "919876543210"
NAME = "Anu Raj"


def _candidate(language: str = "en", name: str = NAME, phone: str = PHONE) -> NudgeCandidate:
    return NudgeCandidate(
        phone=phone,
        whatsapp_name=name,
        language=language,
        concern_summary="Wants a consultation.",
        last_enquiry_at="2026-01-01T11:44:00",
    )


def _fake_wa(send_text: AsyncMock | None = None) -> MagicMock:
    client = MagicMock()
    client.send_text = send_text or AsyncMock()
    return MagicMock(return_value=client)


def test_nudge_buttons_are_valid():
    assert len(nudge.NUDGE_BUTTONS) == 3
    assert [button["id"] for button in nudge.NUDGE_BUTTONS] == [
        "nudge_book",
        "nudge_callback",
        "nudge_later",
    ]
    assert all(len(button["title"]) <= 20 for button in nudge.NUDGE_BUTTONS)


def test_english_body_with_fee_is_exact():
    body = nudge.build_nudge_body("en", NAME, "₹300")

    assert body == (
        "Hi Anu! 👋 Just checking in on your enquiry. Would you like to book a "
        "consultation with our doctor? The consultation fee is ₹300. Tap below "
        "and I'll set it up, or ask me anything else."
    )
    assert "₹300" in body


def test_english_body_without_fee_has_no_fee_text_or_double_space():
    body = nudge.build_nudge_body("en", NAME, "")

    assert "fee" not in body.lower()
    assert "  " not in body
    assert body.startswith("Hi Anu! 👋 Just checking in")
    assert "doctor? Tap below" in body


def test_manglish_body_is_exact_with_and_without_fee():
    with_fee = nudge.build_nudge_body("manglish", NAME, "₹300")
    without_fee = nudge.build_nudge_body("manglish", NAME, "")

    assert with_fee == (
        "Hi Anu! 👋 Ningalude enquiry kandirunnu. Doctor-ne kananulla "
        "consultation book cheyyano? Consultation fee ₹300 aanu. Thazhe tap "
        "cheyyuka, allenkil ethenkilum samshayam undenkil chodichottoo."
    )
    assert without_fee == (
        "Hi Anu! 👋 Ningalude enquiry kandirunnu. Doctor-ne kananulla "
        "consultation book cheyyano? Thazhe tap cheyyuka, allenkil ethenkilum "
        "samshayam undenkil chodichottoo."
    )
    assert "  " not in without_fee


def test_malayalam_body_is_exact_with_and_without_fee():
    with_fee = nudge.build_nudge_body("ml", NAME, "₹300")
    without_fee = nudge.build_nudge_body("ml", NAME, "")

    assert with_fee == (
        "നമസ്കാരം Anu! 👋 നിങ്ങളുടെ enquiry ഞങ്ങൾ കണ്ടു. ഡോക്ടറെ കാണാൻ ഒരു "
        "consultation ബുക്ക് ചെയ്യണോ? Consultation fee ₹300 ആണ്. താഴെ tap "
        "ചെയ്യൂ, അല്ലെങ്കിൽ എന്ത് സംശയവും ചോദിക്കാം."
    )
    assert without_fee == (
        "നമസ്കാരം Anu! 👋 നിങ്ങളുടെ enquiry ഞങ്ങൾ കണ്ടു. ഡോക്ടറെ കാണാൻ ഒരു "
        "consultation ബുക്ക് ചെയ്യണോ? താഴെ tap ചെയ്യൂ, അല്ലെങ്കിൽ എന്ത് "
        "സംശയവും ചോദിക്കാം."
    )
    assert "  " not in without_fee


@pytest.mark.parametrize("language", ["en", "manglish", "ml"])
def test_every_body_is_short_and_has_one_intro(language: str):
    body = nudge.build_nudge_body(language, NAME, "₹300")

    assert len(body) <= 1024
    assert sum(body.count(prefix) for prefix in ("Hi", "നമസ്കാരം")) == 1


def test_unknown_language_falls_back_to_english():
    assert nudge.build_nudge_body("fr", NAME, "") == nudge.build_nudge_body("en", NAME, "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Anu Raj", "Anu"),
        ("🔥🔥", ""),
        ("A" * 25, ""),
        ("അനു", "അനു"),
        ("", ""),
    ],
)
def test_first_name_validation(raw: str, expected: str):
    assert nudge.first_name(raw) == expected


def test_no_usable_name_has_no_stray_space_before_exclamation():
    body = nudge.build_nudge_body("en", "🔥🔥", "")

    assert body.startswith("Hi! 👋")
    assert "Hi !" not in body


async def test_send_nudge_calls_send_ai_buttons_once(monkeypatch):
    sent = AsyncMock(return_value=None)
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", sent)
    monkeypatch.setattr(nudge.settings, "consultation_fee_label", "₹300")

    result = await nudge.send_nudge(_candidate())

    assert result is True
    sent.assert_awaited_once()
    args = sent.await_args.args
    assert args[0] == PHONE
    assert args[1] == nudge.build_nudge_body("en", NAME, "₹300")
    assert args[2] == nudge.NUDGE_BUTTONS


async def test_send_nudge_returns_false_when_send_fails(monkeypatch):
    sent = AsyncMock(side_effect=RuntimeError("meta down"))
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", sent)

    assert await nudge.send_nudge(_candidate()) is False


@pytest.mark.parametrize("language", ["en", "manglish", "ml"])
async def test_handle_nudge_later_suppresses_and_sends_localized_text(
    monkeypatch, language: str
):
    suppress = MagicMock()
    monkeypatch.setattr(session_store, "suppress_nudge", suppress)
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value=language))
    send_text = AsyncMock()
    fake_client = MagicMock()
    fake_client.send_text = send_text
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_later(PHONE)

    suppress.assert_called_once_with(PHONE)
    send_text.assert_awaited_once_with(PHONE, nudge.later_text(language))


async def test_handle_nudge_callback_suppresses_leads_alerts_and_acks(monkeypatch):
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value="ml"))
    suppress = MagicMock()
    monkeypatch.setattr(session_store, "suppress_nudge", suppress)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)
    scheduled = []

    def fake_spawn(coro):
        scheduled.append(coro)
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    alert = AsyncMock()
    monkeypatch.setattr(ai_enquiry, "_alert_reception", alert)
    send_text = AsyncMock()
    fake_client = MagicMock()
    fake_client.send_text = send_text
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_callback(PHONE, NAME)

    suppress.assert_called_once_with(PHONE)
    upsert.assert_called_once_with(PHONE, NAME, status="Callback Requested")
    alert.assert_awaited_once()
    assert "follow-up nudge" in alert.await_args.args[2]
    send_text.assert_awaited_once_with(PHONE, nudge.callback_ack_text("ml"))


async def test_failing_lead_upsert_still_alerts_and_acks(monkeypatch):
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value="en"))
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    def exploding_spawn(coro):
        coro.close()
        raise RuntimeError("spawn failed")

    monkeypatch.setattr(ai_enquiry, "_spawn", exploding_spawn)
    alert = AsyncMock()
    monkeypatch.setattr(ai_enquiry, "_alert_reception", alert)
    send_text = AsyncMock()
    fake_client = MagicMock()
    fake_client.send_text = send_text
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_callback(PHONE, NAME)

    alert.assert_awaited_once()
    send_text.assert_awaited_once_with(PHONE, nudge.callback_ack_text("en"))


async def test_failing_alert_still_sends_ack(monkeypatch):
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value="en"))
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    def fake_spawn(coro):
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    monkeypatch.setattr(
        ai_enquiry,
        "_alert_reception",
        AsyncMock(side_effect=RuntimeError("alert failed")),
    )
    send_text = AsyncMock()
    fake_client = MagicMock()
    fake_client.send_text = send_text
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_callback(PHONE, NAME)

    send_text.assert_awaited_once_with(PHONE, nudge.callback_ack_text("en"))


async def test_failing_ack_send_does_not_raise(monkeypatch):
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value="en"))
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    def fake_spawn(coro):
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    fake_client = MagicMock()
    fake_client.send_text = AsyncMock(side_effect=RuntimeError("ack failed"))
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_callback(PHONE, NAME)


async def test_blank_reception_alert_phone_skips_alert_but_sends_ack(monkeypatch):
    monkeypatch.setattr(session_store, "get_enquiry_language", MagicMock(return_value="en"))
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    def fake_spawn(coro):
        coro.close()

    monkeypatch.setattr(ai_enquiry, "_spawn", fake_spawn)
    monkeypatch.setattr(ai_enquiry.settings, "reception_alert_phone", "")
    send_text = AsyncMock()
    fake_client = MagicMock()
    fake_client.send_text = send_text
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", MagicMock(return_value=fake_client))

    await nudge.handle_nudge_callback(PHONE, NAME)

    send_text.assert_awaited_once_with(PHONE, nudge.callback_ack_text("en"))
