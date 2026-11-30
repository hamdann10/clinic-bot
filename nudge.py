from __future__ import annotations

import logging
import re
from typing import Dict, List, Tuple

import ai_enquiry
import google_services
import session_store
import whatsapp_client
from config import get_settings
from session_store import NudgeCandidate

logger = logging.getLogger(__name__)
settings = get_settings()

NUDGE_BTN_BOOK = "nudge_book"
NUDGE_BTN_CALLBACK = "nudge_callback"
NUDGE_BTN_LATER = "nudge_later"
NUDGE_BUTTONS: List[Dict[str, str]] = [
    {"id": NUDGE_BTN_BOOK, "title": "Book Consultation"},
    {"id": NUDGE_BTN_CALLBACK, "title": "Request Callback"},
    {"id": NUDGE_BTN_LATER, "title": "Not Now"},
]

_FIRST_NAME_PATTERN = re.compile(r"^[A-Za-z\u0d00-\u0d7f][A-Za-z\u0d00-\u0d7f.'-]{0,19}$")

_NUDGE_TEMPLATES = {
    "en": (
        "Hi{n}! 👋 Just checking in on your enquiry. Would you like to book a "
        "consultation with our doctor?{fee} Tap below and I'll set it up, or ask "
        "me anything else."
    ),
    "manglish": (
        "Hi{n}! 👋 Ningalude enquiry kandirunnu. Doctor-ne kananulla consultation "
        "book cheyyano?{fee} Thazhe tap cheyyuka, allenkil ethenkilum samshayam "
        "undenkil chodichottoo."
    ),
    "ml": (
        "നമസ്കാരം{n}! 👋 നിങ്ങളുടെ enquiry ഞങ്ങൾ കണ്ടു. ഡോക്ടറെ കാണാൻ ഒരു "
        "consultation ബുക്ക് ചെയ്യണോ?{fee} താഴെ tap ചെയ്യൂ, അല്ലെങ്കിൽ എന്ത് "
        "സംശയവും ചോദിക്കാം."
    ),
}

_FEE_TEMPLATES = {
    "en": " The consultation fee is {fee_label}.",
    "manglish": " Consultation fee {fee_label} aanu.",
    "ml": " Consultation fee {fee_label} ആണ്.",
}

_LATER_TEXT = {
    "en": "No worries! 😊 Message anytime if you have questions.",
    "manglish": "Kuzhappamilla! 😊 Ethenkilum samshayam undenkil eppozhum message ayakkoo.",
    "ml": "കുഴപ്പമില്ല! 😊 എന്തെങ്കിലും സംശയം ഉണ്ടെങ്കിൽ എപ്പോൾ വേണമെങ്കിലും മെസ്സേജ് ചെയ്യൂ.",
}

_CALLBACK_ACK_TEXT = {
    "en": "Thank you! 🙏 Our reception team will call you shortly.",
    "manglish": "Thank you! 🙏 Reception team ningale udane vilikkum.",
    "ml": "നന്ദി! 🙏 ഞങ്ങളുടെ reception team ഉടൻ നിങ്ങളെ വിളിക്കും.",
}


def _mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone))
    return "******" + digits[-4:]


def first_name(whatsapp_name: str) -> str:
    parts = str(whatsapp_name or "").split()
    token = parts[0] if parts else ""
    if token and _FIRST_NAME_PATTERN.fullmatch(token):
        return token
    return ""


def _language(language: str) -> str:
    return language if language in _NUDGE_TEMPLATES else "en"


def build_nudge_body(language: str, whatsapp_name: str, fee_label: str) -> str:
    lang = _language(language)
    name = first_name(whatsapp_name)
    greeting_name = f" {name}" if name else ""
    clean_fee = str(fee_label or "").strip()
    fee = _FEE_TEMPLATES[lang].format(fee_label=clean_fee) if clean_fee else ""
    body = _NUDGE_TEMPLATES[lang].format(n=greeting_name, fee=fee)
    return re.sub(r" {2,}", " ", body)


def build_nudge_message(
    candidate: NudgeCandidate, fee_label: str
) -> Tuple[str, List[Dict[str, str]]]:
    body = build_nudge_body(candidate.language, candidate.whatsapp_name, fee_label)
    return body, [dict(button) for button in NUDGE_BUTTONS]


async def send_nudge(candidate: NudgeCandidate) -> bool:
    try:
        body, buttons = build_nudge_message(candidate, settings.consultation_fee_label)
        await whatsapp_client.send_ai_buttons(candidate.phone, body, buttons)
        return True
    except Exception:
        logger.warning(
            "nudge_send_failed phone=%s",
            _mask_phone(candidate.phone),
            exc_info=True,
        )
        return False


def callback_ack_text(language: str) -> str:
    return _CALLBACK_ACK_TEXT[_language(language)]


def later_text(language: str) -> str:
    return _LATER_TEXT[_language(language)]


async def handle_nudge_callback(phone: str, whatsapp_name: str) -> None:
    try:
        language = session_store.get_enquiry_language(phone)
    except Exception:
        logger.warning("nudge_callback_language_failed", exc_info=True)
        language = "en"

    try:
        session_store.suppress_nudge(phone)
    except Exception:
        logger.warning("nudge_callback_suppress_failed", exc_info=True)

    try:
        ai_enquiry._spawn(
            google_services.upsert_lead(
                phone,
                whatsapp_name,
                status="Callback Requested",
            )
        )
    except Exception:
        logger.warning("nudge_callback_lead_failed", exc_info=True)

    try:
        await ai_enquiry._alert_reception(
            phone,
            whatsapp_name,
            "Requested callback via follow-up nudge",
        )
    except Exception:
        logger.warning("nudge_callback_alert_failed", exc_info=True)

    try:
        await whatsapp_client.WhatsAppClient().send_text(
            phone,
            callback_ack_text(language),
        )
    except Exception:
        logger.warning("nudge_callback_ack_failed", exc_info=True)


async def handle_nudge_later(phone: str) -> None:
    try:
        session_store.suppress_nudge(phone)
    except Exception:
        logger.warning("nudge_later_suppress_failed", exc_info=True)

    try:
        language = session_store.get_enquiry_language(phone)
        await whatsapp_client.WhatsAppClient().send_text(phone, later_text(language))
    except Exception:
        logger.warning("nudge_later_send_failed", exc_info=True)
