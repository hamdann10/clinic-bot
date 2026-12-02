from __future__ import annotations

import logging
import re
import time as pytime
from typing import Dict, Optional

import ai_enquiry
import google_services
import session_store
import whatsapp_client

logger = logging.getLogger(__name__)

MEDIA_TYPES = ("audio", "image", "video", "document")
MEDIA_REPLY_COOLDOWN_S = 60.0
MEDIA_NOTE_MAX = 120
MEDIA_CAPTION_MAX = 60

MEDIA_BUTTONS = [
    {"id": "ai_human", "title": "Request Callback"},
    {"id": "express_book", "title": "Book Consultation"},
]

_MEDIA_REPLY_LAST: Dict[str, float] = {}

_MEDIA_REPLIES = {
    "en": (
        "Thanks for sending that! 🙏 I can't review voice notes, photos or documents "
        "here in chat yet. Would you like our team to call you, or shall we book a "
        "consultation so the doctor can see you in person?"
    ),
    "manglish": (
        "Thanks for sending that! 🙏 Voice note, photo okke ivide chat-il nokkan ippol "
        "pattilla. Ningale team-ne vilikkan paranjal mathi, allenkil doctor-ne neril "
        "kananulla consultation book cheyyam."
    ),
    "ml": (
        "അയച്ചതിന് നന്ദി! 🙏 voice note, photo എന്നിവ ഇവിടെ chat-ൽ നോക്കാൻ ഇപ്പോൾ "
        "കഴിയില്ല. ഞങ്ങളുടെ team ഉടൻ വിളിക്കണോ, അല്ലെങ്കിൽ ഡോക്ടറെ നേരിൽ കാണാൻ "
        "consultation ബുക്ക് ചെയ്യാം."
    ),
}


def _mask(phone: str) -> str:
    return "******" + str(phone)[-4:]


def _clean_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    return digits or str(phone or "").strip()


def media_note(media_type: str, is_voice: bool, caption: str) -> str:
    """Builds a short, human-readable Lead note for a non-text message."""
    if media_type == "audio":
        base = "Sent voice note" if is_voice else "Sent audio"
    elif media_type == "image":
        base = "Sent photo"
    elif media_type == "video":
        base = "Sent video"
    elif media_type == "document":
        base = "Sent document"
    else:
        raise ValueError("invalid_media_type")

    clean_caption = str(caption or "").strip()
    if clean_caption:
        base = f'{base} - "{clean_caption[:MEDIA_CAPTION_MAX].strip()}"'
    return base[:MEDIA_NOTE_MAX]


def build_media_reply(language: str) -> str:
    return _MEDIA_REPLIES.get(str(language or "").strip().lower(), _MEDIA_REPLIES["en"])


def _reset_media_state() -> None:
    _MEDIA_REPLY_LAST.clear()


async def handle_media_message(
    *,
    phone: str,
    whatsapp_name: str,
    media_type: str,
    is_voice: bool,
    caption: str,
    message_id: Optional[str],
) -> bool:
    """Captures a media message as a Lead and sends one soft-handoff reply."""
    try:
        lang = session_store.get_enquiry_language(phone)
    except Exception:
        logger.warning("media_language_lookup_failed phone=%s", _mask(phone), exc_info=True)
        lang = "en"

    try:
        note = media_note(media_type, is_voice, caption)
    except ValueError:
        logger.warning("media_note_invalid_type phone=%s", _mask(phone))
        return True

    try:
        ai_enquiry._spawn(
            google_services.upsert_lead(
                phone,
                whatsapp_name,
                note,
                "",
                lang,
                "New Enquiry",
                concern_mode="append",
            )
        )
    except Exception:
        logger.warning("media_lead_upsert_failed phone=%s", _mask(phone), exc_info=True)

    try:
        session_store.record_enquiry_activity(phone, whatsapp_name, lang, note)
    except Exception:
        logger.warning("media_activity_record_failed phone=%s", _mask(phone), exc_info=True)

    key = _clean_phone(phone)
    now = pytime.monotonic()
    last = _MEDIA_REPLY_LAST.get(key)
    if last is not None and (now - last) < MEDIA_REPLY_COOLDOWN_S:
        return True
    _MEDIA_REPLY_LAST[key] = now

    try:
        await whatsapp_client.send_ai_buttons(phone, build_media_reply(lang), MEDIA_BUTTONS)
    except Exception:
        logger.warning("media_reply_send_failed phone=%s", _mask(phone), exc_info=True)

    return True
