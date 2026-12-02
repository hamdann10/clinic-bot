from __future__ import annotations

import re
import urllib.parse
from datetime import date, time, timedelta
from typing import Dict, List

from config import get_settings

settings = get_settings()

DEFAULT_CLINIC_NAME = "our clinic"
BTN_TITLE_MAX = 20
LIST_TITLE_MAX = 24
LIST_DESC_MAX = 72

TITLE_BOOK = "Book Consultation"
TITLE_SERVICES = "See Treatments"
TITLE_CALLBACK = "Request Callback"
TITLE_CONFIRM_VISIT = "Confirm Visit"
TITLE_RESCHEDULE = "Reschedule"
TITLE_CANCEL = "Cancel"
TITLE_OTHER_DT = "Other Date & Time"
TITLE_CHANGE_TREATMENT = "Change Treatment"
ID_EXPRESS_BOOK = "express_book"
ID_SERVICES = "ai_services"
ID_CALLBACK = "ai_human"
ID_EXP_OTHER = "exp_other"
ID_EXP_TREATMENT = "exp_treatment"
ID_REM_CONFIRM_PREFIX = "rem_confirm_"

FOOTER_LINE = "Plans change? Just message us here anytime to update your visit."
BOOKING_CONFIRMED_HEADER = "✅ *BOOKING CONFIRMED*"

_FIRST_NAME_PATTERN = re.compile(
    r"^[A-Za-z\u0d00-\u0d7f][A-Za-z\u0d00-\u0d7f.'-]{0,19}$"
)

UPDATE_INTENT_RE = re.compile(
    r"\b(re-?schedul\w*|postpone\w*|prepone\w*)\b"
    r"|\b(change|shift|move|update)\s+(my\s+|the\s+)?(appointment|booking|visit|date|time|slot)\b"
    r"|\b(maattanam|mattanam|maattam|maatti|maattu)\b"
    r"|മാറ്റ",
    re.IGNORECASE,
)

CANCEL_INTENT_RE = re.compile(
    r"\b(cancel|cancle|canel|cansel|cancell)\w*\b"
    r"|\b(call\s*off|drop)\s+(my\s+|the\s+)?(appointment|booking|visit)\b",
    re.IGNORECASE,
)

GREETING_RE = re.compile(
    r"^(hi+|hello+|hey+|hai+|helo|hlo|vanakkam|namaskaram|namaste)[\s!.?]*$",
    re.IGNORECASE,
)


def first_name(whatsapp_name: str) -> str:
    """Returns the first usable name token, or "" when none is safe to show."""
    parts = str(whatsapp_name or "").split()
    token = parts[0] if parts else ""
    if token and _FIRST_NAME_PATTERN.fullmatch(token):
        return token
    return ""


def clinic_name() -> str:
    return str(getattr(settings, "clinic_display_name", "") or "").strip() or DEFAULT_CLINIC_NAME


def helpline_footer() -> str:
    helpline = str(getattr(settings, "clinic_helpline", "") or "").strip()
    return f"Need help? Call {helpline}" if helpline else ""


def maps_link() -> str:
    maps_url = str(getattr(settings, "clinic_maps_url", "") or "").strip()
    if maps_url:
        return maps_url
    display_name = str(getattr(settings, "clinic_display_name", "") or "").strip()
    if display_name:
        return (
            "https://www.google.com/maps/search/?api=1&query="
            + urllib.parse.quote_plus(display_name)
        )
    return ""


def truncate_title(text: str, limit: int = LIST_TITLE_MAX) -> str:
    """Collapses whitespace and cuts on a word boundary, never mid-word if avoidable."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    cut = clean[:limit]
    last_space = cut.rfind(" ")
    if last_space > 0:
        return clean[:last_space].rstrip()
    return clean[: max(0, limit - 1)].rstrip() + "…"


def row_description_for(full_name: str, title: str, existing: str = "") -> str:
    if title != full_name:
        return str(full_name or "")[:LIST_DESC_MAX]
    return str(existing or "")[:LIST_DESC_MAX]


def format_clock(t: time) -> str:
    hour = t.hour % 12 or 12
    meridiem = "AM" if t.hour < 12 else "PM"
    return f"{hour}:{t.minute:02d} {meridiem}"


def day_label_short(d: date, today: date) -> str:
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tom"
    if 2 <= (d - today).days <= 6:
        return d.strftime("%a")
    return f"{d.day} {d.strftime('%b')}"


def day_label_long(d: date, today: date) -> str:
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tomorrow"
    return f"{d.strftime('%a')}, {d.day} {d.strftime('%b')}"


def book_button_title(d: date, start: time, today: date) -> str:
    clock = format_clock(start)
    delta = (d - today).days
    if delta == 0:
        title = f"Book {clock}"
    elif delta == 1:
        title = f"Book Tom {clock}"
    elif 2 <= delta <= 6:
        title = f"Book {d.strftime('%a')} {clock}"
    else:
        title = f"Book {d.day} {d.strftime('%b')} {clock}"
    return title if len(title) <= BTN_TITLE_MAX else "Book Earliest"


def build_greeting_body(whatsapp_name: str) -> str:
    first = first_name(whatsapp_name)
    greeting = f"Hi {first}!" if first else "Hi there!"
    return (
        f"{greeting} 👋 Welcome to {clinic_name()}. Ask me anything about "
        "treatments or pricing, or tap below:"
    )


def build_cancel_prompt_body(service: str, pretty_date: str, display_time: str) -> str:
    return (
        f"Would you like to move your *{service}* visit "
        f"(*{pretty_date} at {display_time}*) to another time, or cancel it?"
    )


def greeting_buttons() -> List[Dict[str, str]]:
    return [
        {"id": ID_EXPRESS_BOOK, "title": TITLE_BOOK},
        {"id": ID_SERVICES, "title": TITLE_SERVICES},
    ]


def assert_reply_buttons(buttons: List[Dict[str, str]]) -> None:
    if not isinstance(buttons, list) or not 1 <= len(buttons) <= 3:
        raise ValueError("invalid_buttons")
    seen_ids = set()
    for button in buttons:
        button_id = str(button.get("id", ""))
        title = str(button.get("title", ""))
        if not button_id:
            raise ValueError("invalid_button_id")
        if not title or len(title) > BTN_TITLE_MAX:
            raise ValueError("invalid_button_title")
        if button_id in seen_ids:
            raise ValueError("duplicate_button_id")
        seen_ids.add(button_id)


def matches_update_intent(text: str) -> bool:
    return bool(UPDATE_INTENT_RE.search(str(text or "")))


def matches_cancel_intent(text: str) -> bool:
    return bool(CANCEL_INTENT_RE.search(str(text or "")))


def is_greeting(text: str) -> bool:
    return bool(GREETING_RE.match(str(text or "").strip()))
