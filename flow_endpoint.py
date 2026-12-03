"""WhatsApp Flow data-exchange endpoint logic for "Other Date & Time".

The endpoint is intentionally thin: this module owns signature checks,
decryption, availability lookup and response encryption. ``main.py`` only wires
the HTTP route, which keeps the deterministic booking router untouched.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional

from config import get_settings
from flow_crypto import (
    FlowDecryptionError,
    decrypt_flow_request,
    encrypt_flow_response,
)

settings = get_settings()

INCLUDE_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
FLOW_LOOKAHEAD_DAYS = 14
DEFAULT_SCREEN = "AVAILABILITY"
DEFAULT_SERVICE = "General Consultation"
DEFAULT_DURATION_MINS = 30
MAX_SLOTS = 20

_TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm)?$", re.IGNORECASE)


@dataclass(frozen=True)
class DecryptedFlowRequest:
    aes_key: bytes
    initial_vector: bytes
    payload: dict[str, Any]


def verify_flow_signature(
    raw_body: bytes,
    header_value: str,
    app_secret: str,
) -> bool:
    """Validates Meta's X-Hub-Signature-256 over the exact request bytes."""
    if not app_secret:
        return True

    header_value = str(header_value or "").strip()
    if not header_value.startswith("sha256="):
        return False

    provided = header_value.split("=", 1)[1].strip().lower()
    expected = hmac.new(
        str(app_secret).encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    try:
        return hmac.compare_digest(expected, provided)
    except TypeError:
        return False


def decrypt_request(
    raw_body: bytes,
    private_key: str = "",
) -> DecryptedFlowRequest:
    """Decrypts Meta's JSON envelope into a typed request object."""
    try:
        body = json.loads(raw_body)
    except Exception as exc:
        raise FlowDecryptionError("invalid_request_json") from exc

    if not isinstance(body, dict):
        raise FlowDecryptionError("invalid_request_body")

    try:
        aes_key, plaintext, iv = decrypt_flow_request(
            body["encrypted_flow_data"],
            body["encrypted_aes_key"],
            body["initial_vector"],
            private_key,
        )
    except KeyError as exc:
        raise FlowDecryptionError("missing_encryption_field") from exc

    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise FlowDecryptionError("invalid_flow_payload") from exc

    if not isinstance(payload, dict):
        raise FlowDecryptionError("invalid_flow_payload")

    return DecryptedFlowRequest(aes_key=aes_key, initial_vector=iv, payload=payload)


decrypt_request_body = decrypt_request


def parse_flow_date(value: Any) -> Optional[date]:
    """Parses the date formats Meta Flow pickers commonly submit."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    raw = str(value or "").strip()
    if not raw:
        return None

    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        pass

    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def parse_flow_time(value: Any) -> Optional[time]:
    """Parses HH:MM, HH:MM:SS, ISO datetimes and 12-hour clock strings."""
    if isinstance(value, datetime):
        return value.time().replace(second=0, microsecond=0)
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)

    raw = str(value or "").strip()
    if not raw:
        return None

    match = _TIME_RE.match(raw)
    if not match:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return parsed.time().replace(second=0, microsecond=0)

    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = (match.group(3) or "").lower()
    if minute > 59 or hour > 23:
        return None
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    return time(hour, minute)


def _flow_data(payload: dict[str, Any]) -> dict[str, Any]:
    nested = payload.get("data")
    if isinstance(nested, dict):
        return nested
    return payload


def _resolve_service(
    services: Any, requested: str
) -> tuple[str, int]:
    """Maps a service id or display name to ``(name, duration_mins)``."""
    raw = str(requested or "").strip()
    items = services if isinstance(services, list) else []

    for item in items:
        if not isinstance(item, dict):
            continue
        service_id = str(item.get("service_id", "")).strip()
        service_name = str(item.get("service_name", "")).strip()
        if raw and raw.lower() in (service_id.lower(), service_name.lower()):
            return (
                service_name or raw or DEFAULT_SERVICE,
                _coerce_int(item.get("duration_mins"), DEFAULT_DURATION_MINS),
            )

    if raw:
        return raw, DEFAULT_DURATION_MINS
    return DEFAULT_SERVICE, DEFAULT_DURATION_MINS


def _coerce_int(value: Any, fallback: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed > 0 else fallback


def _slot_label(slot: dict[str, Any]) -> str:
    title = str(slot.get("display_time", "") or "").strip()
    if title:
        return title
    start = str(slot.get("start_time", "") or "").strip()
    if start:
        return start
    return str(slot.get("start_iso", "") or "").strip()


def _slot_payloads(slots: Any) -> list[dict[str, str]]:
    if not isinstance(slots, list):
        return []

    payloads: list[dict[str, str]] = []
    for slot in slots[:MAX_SLOTS]:
        if not isinstance(slot, dict):
            continue
        slot_id = str(
            slot.get("start_time") or slot.get("start_iso") or slot.get("id") or ""
        ).strip()
        title = _slot_label(slot)
        if slot_id and title:
            payloads.append({"id": slot_id, "title": title})
    return payloads


def _availability_sync(engine: Any, data: dict[str, Any]) -> dict[str, Any]:
    today = datetime.now(settings.tz).date()
    max_day = today + timedelta(days=FLOW_LOOKAHEAD_DAYS - 1)

    try:
        services = engine._get_cached_services()
    except Exception:
        services = []

    service_name, duration_mins = _resolve_service(
        services,
        str(data.get("service") or data.get("service_id") or ""),
    )

    requested_date = parse_flow_date(
        data.get("date") or data.get("selected_date") or data.get("appointment_date")
    )
    selected_date = requested_date or today
    if selected_date < today:
        selected_date = today
    if selected_date > max_day:
        selected_date = max_day

    unavailable_dates: list[str] = []
    slots_by_day: dict[date, list[dict[str, str]]] = {}
    first_open_with_slots: Optional[date] = None

    day = today
    while day <= max_day:
        try:
            cfg = engine._get_cached_day_settings(day)
        except Exception:
            cfg = None

        if not isinstance(cfg, dict) or not cfg.get("is_open"):
            unavailable_dates.append(day.isoformat())
        else:
            try:
                slots = engine.compute_open_slots(day, duration_mins, MAX_SLOTS)
            except Exception:
                slots = []
            slot_payloads = _slot_payloads(slots)
            if not slot_payloads:
                unavailable_dates.append(day.isoformat())
            else:
                slots_by_day[day] = slot_payloads
                if first_open_with_slots is None:
                    first_open_with_slots = day
        day += timedelta(days=1)

    # INIT carries no date: open the picker on the first bookable day.
    if requested_date is None and first_open_with_slots is not None:
        selected_date = first_open_with_slots

    reschedule_ref_id = str(
        data.get("reschedule_ref_id")
        or data.get("reschedule_booking_id")
        or data.get("booking_id")
        or ""
    ).strip()

    return {
        "min_date": today.isoformat(),
        "max_date": max_day.isoformat(),
        "include_days": list(INCLUDE_DAYS),
        "unavailable_dates": unavailable_dates,
        "slots": slots_by_day.get(selected_date, []),
        "selected_date": selected_date.isoformat(),
        "service": service_name,
        "reschedule_ref_id": reschedule_ref_id,
    }


async def build_availability_payload(
    payload: dict[str, Any], engine: Any
) -> dict[str, Any]:
    """Builds the availability screen data for INIT / data_exchange."""
    data = _flow_data(payload)
    availability = await asyncio.to_thread(_availability_sync, engine, data)
    screen = str(payload.get("screen") or DEFAULT_SCREEN).strip() or DEFAULT_SCREEN
    return {"screen": screen, "data": availability}


async def build_flow_response(
    payload: dict[str, Any], engine: Any
) -> dict[str, Any]:
    """Returns the plaintext response object for any supported flow action."""
    action = str(payload.get("action") or "").strip().lower()
    if action == "ping":
        return {"data": {"status": "active"}}
    return await build_availability_payload(payload, engine)


async def handle_encrypted_request(
    raw_body: bytes,
    engine: Any,
    private_key: str = "",
) -> str:
    """Decrypts, handles, and re-encrypts one Meta Flow request."""
    request = decrypt_request(raw_body, private_key)
    response_payload = await build_flow_response(request.payload, engine)
    return encrypt_flow_response(
        request.aes_key,
        request.initial_vector,
        response_payload,
    )
