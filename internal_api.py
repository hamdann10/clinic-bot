"""Single-Writer internal API for `clinic-voice-agent`.

The voice agent never touches Google Sheets or Google Calendar directly. It
calls these authenticated endpoints and `clinic-bot` performs every write, so
there is exactly one writer for Bookings, Callbacks and the calendar. That
keeps the existing booking flow, the 24h/2h reminder scheduler and the voice
agent from racing each other.

Every route requires the `X-Internal-Key` header:

* HTTP 503 when `INTERNAL_API_KEY` is blank (endpoint disabled), and
* HTTP 401 when the header is missing or does not match.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

import google_services
import whatsapp_client
from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

INTERNAL_KEY_HEADER = "X-Internal-Key"
BOOKING_CONFIRMATION_TEMPLATE = "dero_booking_confirmation"
BOOKING_UPDATED_TEMPLATE = "dero_booking_updated"

# A voice booking arrives while WhatsApp bookings may still be writing. The
# lock serialises check-slot-then-write inside this single process (the only
# writer), which closes the Calendar race window.
_WRITE_LOCK = threading.Lock()

_engine: Any = None


def set_engine(engine: Any) -> None:
    """Injects the live `ClinicBookingEngine` (called once from main.py)."""
    global _engine
    _engine = engine


def get_engine() -> Any:
    """Returns the live engine, lazily building one for standalone use."""
    global _engine
    if _engine is None:
        from booking_engine import ClinicBookingEngine

        _engine = ClinicBookingEngine()
    return _engine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def normalize_phone(phone: str) -> str:
    """Normalises to `91XXXXXXXXXX`.

    Strips spaces, `+`, `-`, `(`, `)`, any other non-digit and leading zeros;
    a bare 10-digit number gets the `91` country code.
    """
    digits = re.sub(r"\D", "", str(phone or ""))
    digits = digits.lstrip("0")
    if len(digits) == 10:
        return f"91{digits}"
    return digits


_TIME_FORMATS = ("%I:%M %p", "%I:%M%p", "%I %p", "%H:%M:%S", "%H:%M", "%H.%M")


def normalize_start_time(raw: str) -> str:
    """Accepts `"11:30 AM"`, `"11:30am"`, `"11:30"`, `"11.30"` -> `"11:30"`.

    `"11:30"` is clinic-bot's canonical stored format (24-hour, zero-padded).
    Raises `ValueError` for anything that is not a clock time.
    """
    text = str(raw or "").strip().upper()
    text = re.sub(r"([AP])\.?\s*M\.?", r"\1M", text)
    text = re.sub(r"\s+", " ", text)
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError("invalid_time")


def _coerce_hhmm(raw: Any) -> Optional[str]:
    """Best-effort 24h `HH:MM` from a sheet value; None when unparseable."""
    try:
        return normalize_start_time(str(raw or ""))
    except ValueError:
        return None


def _display_time(hhmm: str) -> str:
    try:
        return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")
    except (TypeError, ValueError):
        return hhmm


def _parse_date(raw: str) -> date:
    return date.fromisoformat(str(raw or "").strip())


def _day_settings(engine: Any, target: date) -> Optional[dict[str, Any]]:
    resolver = getattr(engine, "_get_cached_day_settings", None)
    if callable(resolver):
        try:
            return resolver(target)
        except Exception:
            logger.warning("internal_day_settings_failed", exc_info=True)
            return None
    try:
        return engine.gws.get_day_settings(target)
    except Exception:
        logger.warning("internal_gws_day_settings_failed", exc_info=True)
        return None


def _minutes(raw: Any, default: int) -> int:
    try:
        parts = str(raw).strip().split(":")
        return int(parts[0]) * 60 + (int(parts[1]) if len(parts) > 1 else 0)
    except (TypeError, ValueError):
        return default


def _is_after_hours(engine: Any, when: datetime) -> bool:
    """True when `when` falls outside the clinic's configured hours that day."""
    cfg = _day_settings(engine, when.date())
    if not cfg or not cfg.get("is_open"):
        return True
    open_mins = _minutes(cfg.get("open_time"), 9 * 60)
    close_mins = _minutes(cfg.get("close_time"), 18 * 60)
    now_mins = when.hour * 60 + when.minute
    return not (open_mins <= now_mins <= close_mins)


def _service_duration(gws: Any, service: str) -> int:
    """Duration in minutes for a service name/id; 0 = use the day default."""
    key = str(service or "").strip().lower()
    if not key:
        return 0
    try:
        services = gws.get_clinic_services() or []
    except Exception:
        logger.warning("internal_services_failed", exc_info=True)
        return 0
    for svc in services:
        if key in (
            str(svc.get("service_id", "")).strip().lower(),
            str(svc.get("service_name", "")).strip().lower(),
        ):
            try:
                return int(svc.get("duration_mins") or 0)
            except (TypeError, ValueError):
                return 0
    return 0


def _canonical_service(gws: Any, service: str) -> str:
    """Maps a spoken service/id to the Services tab's exact name."""
    key = str(service or "").strip().lower()
    if key:
        try:
            for svc in gws.get_clinic_services() or []:
                if key in (
                    str(svc.get("service_id", "")).strip().lower(),
                    str(svc.get("service_name", "")).strip().lower(),
                ):
                    return str(svc.get("service_name", "")).strip()
        except Exception:
            logger.warning("internal_services_failed", exc_info=True)
    return str(service or "").strip() or "General Consultation"


def _slot_payload(slot: dict[str, Any], fallback_date: date) -> dict[str, Any]:
    start_time = str(slot.get("start_time", "")).strip()
    return {
        "date": str(slot.get("date") or fallback_date.isoformat()),
        "start_time": start_time,
        "end_time": str(slot.get("end_time", "")).strip(),
        "display_time": str(slot.get("display_time") or _display_time(start_time)),
        "start_iso": str(slot.get("start_iso", "")).strip(),
        "end_iso": str(slot.get("end_iso", "")).strip(),
    }


def _available_slots(
    engine: Any, target: date, duration_mins: int, limit: int = 200
) -> list[dict[str, Any]]:
    return engine.compute_open_slots(target, duration_mins or None, limit)


def _find_slot(
    engine: Any, target: date, service: str, hhmm: str
) -> Optional[dict[str, Any]]:
    duration = _service_duration(engine.gws, service)
    for slot in _available_slots(engine, target, duration):
        if str(slot.get("start_time", "")).strip() == hhmm:
            return _slot_payload(slot, target)
    return None


def _suggest_slots(
    engine: Any, start_date: date, service: str, limit: int = 3, max_days: int = 8
) -> list[dict[str, Any]]:
    duration = _service_duration(engine.gws, service)
    suggestions: list[dict[str, Any]] = []
    for offset in range(max_days):
        day = start_date + timedelta(days=offset)
        cfg = _day_settings(engine, day)
        if not cfg or not cfg.get("is_open"):
            continue
        try:
            slots = _available_slots(engine, day, duration, 10)
        except Exception:
            logger.warning("internal_suggest_slots_failed", exc_info=True)
            continue
        for slot in slots:
            suggestions.append(_slot_payload(slot, day))
            if len(suggestions) >= limit:
                return suggestions
    return suggestions


def _lookup_active_booking(
    gws: Any, phone: str, booking_id: str
) -> Optional[dict[str, Any]]:
    finder = getattr(gws, "find_active_booking", None)
    if callable(finder):
        return finder(booking_id=booking_id, user_phone=phone)
    booking = gws.get_booking_by_id(booking_id)
    if not booking:
        return None
    row_phone = re.sub(r"\D", "", str(booking.get("user_phone", "")))
    return booking if row_phone == phone else None


def _generate_booking_id(gws: Any) -> str:
    """`DERO-XXXX`, retried so it never collides with an existing booking."""
    for _ in range(8):
        candidate = f"DERO-{uuid.uuid4().hex[:4].upper()}"
        exists = getattr(gws, "booking_id_exists", None)
        if not callable(exists):
            return candidate
        try:
            if not exists(candidate):
                return candidate
        except Exception:
            logger.warning("internal_booking_id_check_failed", exc_info=True)
            return candidate
    return f"DERO-{uuid.uuid4().hex[:4].upper()}"


def _template_date(target: date) -> str:
    return target.strftime("%a, %d %b %Y")


def _booking_notes(extra: str) -> str:
    extra = str(extra or "").strip()
    return f"Source: voice | {extra}" if extra else "Source: voice"


def _record_voice_event(
    engine: Any,
    *,
    phone: str,
    outcome: str,
    booking_id: str = "",
    notes: str = "",
) -> None:
    """Appends a Weekly Clinic Report event; metrics never block the booking."""
    try:
        engine.gws.record_voice_call(
            user_phone=phone,
            outcome=outcome,
            booking_id=booking_id,
            after_hours=_is_after_hours(engine, datetime.now(settings.tz)),
            notes=notes,
        )
    except Exception:
        logger.warning("internal_voice_metrics_failed", exc_info=True)


def _booking_fallback_body(
    *,
    header: str,
    patient_name: str,
    booking_id: str,
    service: str,
    target: date,
    display_time: str,
) -> str:
    """Free-form confirmation copy used while a Utility template is unapproved."""
    return (
        f"✅ *{header}*\n\n"
        f"Hi {patient_name}, your *{service}* appointment is set for "
        f"*{_template_date(target)} at {display_time}*.\n\n"
        f"🧾 Ref: {booking_id}\n\n"
        "Need to change it? Use the buttons below."
    )


async def _send_booking_fallback_buttons(
    *,
    header: str,
    phone: str,
    patient_name: str,
    booking_id: str,
    service: str,
    target: date,
    display_time: str,
) -> None:
    """Sends the in-window free-form confirmation with reschedule/cancel buttons.

    The button ids reuse the existing router actions, so no new booking flow is
    introduced: `resched_start_<id>` opens the reschedule day picker and
    `cancel_ask_<id>` opens the two-step safe-cancel prompt.
    """
    try:
        await whatsapp_client.send_buttons(
            to_phone=phone,
            body_text=_booking_fallback_body(
                header=header,
                patient_name=patient_name,
                booking_id=booking_id,
                service=service,
                target=target,
                display_time=display_time,
            ),
            buttons=[
                (f"resched_start_{booking_id}", "Reschedule"),
                (f"cancel_ask_{booking_id}", "Cancel Booking"),
            ],
        )
    except Exception:
        logger.warning(
            "internal_booking_fallback_failed booking_id=%s",
            booking_id,
            exc_info=True,
        )


async def _send_booking_template(
    *,
    template_name: str,
    fallback_header: str,
    phone: str,
    patient_name: str,
    booking_id: str,
    service: str,
    target: date,
    display_time: str,
) -> None:
    """Utility template send that never fails the already-committed write.

    `131026` (recipient not on WhatsApp) is swallowed by
    `whatsapp_client.send_template`. Meta `132001` (template not yet approved)
    falls back to a free-form interactive message inside the caller's 24h
    service window; every other Meta/transport error is logged so Calendar and
    Sheets stay the source of truth.
    """
    try:
        await whatsapp_client.send_template(
            to_phone=phone,
            template_name=template_name,
            body_params=[
                patient_name,
                booking_id,
                service,
                _template_date(target),
                display_time,
            ],
            language_code="en",
        )
    except Exception as exc:
        if (
            whatsapp_client.meta_error_code(exc)
            == whatsapp_client.TEMPLATE_NOT_APPROVED_ERROR_CODE
        ):
            logger.warning(
                "internal_template_not_approved_falling_back template=%s booking_id=%s",
                template_name,
                booking_id,
            )
            await _send_booking_fallback_buttons(
                header=fallback_header,
                phone=phone,
                patient_name=patient_name,
                booking_id=booking_id,
                service=service,
                target=target,
                display_time=display_time,
            )
            return
        logger.warning(
            "internal_booking_template_failed template=%s booking_id=%s",
            template_name,
            booking_id,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


async def require_internal_key(request: Request) -> None:
    configured = str(getattr(settings, "INTERNAL_API_KEY", "") or "")
    if not configured:
        logger.warning("internal_api_disabled")
        raise HTTPException(status_code=503, detail="internal_api_disabled")

    provided = request.headers.get(INTERNAL_KEY_HEADER, "")
    if not provided:
        raise HTTPException(status_code=401, detail="missing_internal_key")
    try:
        valid = hmac.compare_digest(provided, configured)
    except TypeError:
        valid = False
    if not valid:
        raise HTTPException(status_code=401, detail="invalid_internal_key")


router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    dependencies=[Depends(require_internal_key)],
)


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class VoiceBookingBody(BaseModel):
    booked: bool = True
    phone: str = ""
    patient_name: str = ""
    service: str = ""
    date: str = ""
    start_time: str = ""
    notes: str = ""


class VoiceCancelBody(BaseModel):
    phone: str = ""
    booking_id: str = ""
    reason: str = ""


class VoiceRescheduleBody(BaseModel):
    phone: str = ""
    booking_id: str = ""
    new_date: str = ""
    new_start_time: str = ""


class VoiceCallbackBody(BaseModel):
    phone: str = ""
    patient_name: str = ""
    reason: str = ""
    preferred_time: str = ""


# ---------------------------------------------------------------------------
# Availability + read-only bookings
# ---------------------------------------------------------------------------


@router.get("/availability")
async def get_availability(
    date: str = Query(default=""),
    service: Optional[str] = Query(default=None),
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    try:
        target = _parse_date(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_date")

    def _payload() -> dict[str, Any]:
        cfg = _day_settings(engine, target)
        clinic_open = bool(cfg and cfg.get("is_open"))
        slots: list[dict[str, Any]] = []
        if clinic_open:
            duration = _service_duration(engine.gws, service or "")
            try:
                slots = [
                    _slot_payload(slot, target)
                    for slot in _available_slots(engine, target, duration)
                ]
            except Exception:
                logger.warning("internal_availability_failed", exc_info=True)
                slots = []
        return {
            "ok": True,
            "date": target.isoformat(),
            "service": service or "",
            "slots": slots,
            "clinic_open": clinic_open,
        }

    return await asyncio.to_thread(_payload)


@router.get("/bookings")
async def list_bookings(
    phone: str = Query(default=""),
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    normalized = normalize_phone(phone)
    if not normalized:
        raise HTTPException(status_code=400, detail="invalid_phone")

    def _bookings() -> list[dict[str, Any]]:
        lister = getattr(engine.gws, "list_upcoming_bookings", None)
        if callable(lister):
            return lister(normalized)
        booking = engine.gws.get_active_booking_for_user(normalized)
        if not booking:
            return []
        return [
            {
                "booking_id": str(booking.get("booking_id", "")).strip(),
                "patient_name": str(booking.get("patient_name", "")).strip(),
                "service": str(booking.get("service", "")).strip(),
                "appointment_date": str(booking.get("appointment_date", "")).strip(),
                "start_time": str(booking.get("start_time", "")).strip(),
                "end_time": str(booking.get("end_time", "")).strip(),
                "status": str(booking.get("status", "")).strip(),
            }
        ]

    bookings = await asyncio.to_thread(_bookings)
    for row in bookings:
        # Sheets may return a time cell as "11:30:00" or "11:30 AM"; the API
        # contract is always the canonical 24-hour "HH:MM".
        row["start_time"] = _coerce_hhmm(row.get("start_time")) or row.get("start_time", "")
        row["end_time"] = _coerce_hhmm(row.get("end_time")) or row.get("end_time", "")
    return {"ok": True, "bookings": bookings}


# ---------------------------------------------------------------------------
# Voice booking (booked=True) / call log only (booked=False)
# ---------------------------------------------------------------------------


@router.post("/voice-booking")
async def create_voice_booking(
    payload: VoiceBookingBody,
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    phone = normalize_phone(payload.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="invalid_phone")

    if not payload.booked:
        await asyncio.to_thread(
            _record_voice_event,
            engine,
            phone=phone,
            outcome=google_services.VOICE_OUTCOME_ATTENDED,
            notes=payload.notes,
        )
        return {"ok": True, "recorded": True}

    try:
        target = _parse_date(payload.date)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_date")
    try:
        hhmm = normalize_start_time(payload.start_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_time")

    result = await asyncio.to_thread(
        _create_voice_booking_sync, engine, payload, phone, target, hhmm
    )
    if not result.get("ok"):
        return result

    await _send_booking_template(
        template_name=BOOKING_CONFIRMATION_TEMPLATE,
        fallback_header="Booking Confirmed",
        phone=phone,
        patient_name=result["patient_name"],
        booking_id=result["booking_id"],
        service=result["service"],
        target=target,
        display_time=result["display_time"],
    )
    return {
        "ok": True,
        "booking_id": result["booking_id"],
        "calendar_event_id": result["calendar_event_id"],
        "date": result["date"],
        "start_time": result["start_time"],
        "end_time": result["end_time"],
    }


def _create_voice_booking_sync(
    engine: Any,
    payload: VoiceBookingBody,
    phone: str,
    target: date,
    hhmm: str,
) -> dict[str, Any]:
    gws = engine.gws
    service = _canonical_service(gws, payload.service)
    patient_name = str(payload.patient_name or "").strip() or "Patient"

    with _WRITE_LOCK:
        slot = _find_slot(engine, target, service, hhmm)
        if not slot or not gws.is_slot_available(slot["start_iso"], slot["end_iso"]):
            return {
                "ok": False,
                "error": "slot_unavailable",
                "suggested_slots": _suggest_slots(engine, target, service),
            }

        booking_id = _generate_booking_id(gws)
        event_id = gws.create_calendar_event(
            patient_name=patient_name,
            user_phone=phone,
            service=service,
            start_iso=slot["start_iso"],
            end_iso=slot["end_iso"],
            booking_id=booking_id,
        )
        gws.create_voice_booking_record(
            booking_id=booking_id,
            user_phone=phone,
            patient_name=patient_name,
            service=service,
            appointment_date=target.isoformat(),
            start_time=slot["start_time"],
            end_time=slot["end_time"],
            start_iso=slot["start_iso"],
            end_iso=slot["end_iso"],
            calendar_event_id=event_id,
            notes=_booking_notes(payload.notes),
        )

    _record_voice_event(
        engine,
        phone=phone,
        outcome=google_services.VOICE_OUTCOME_BOOKED,
        booking_id=booking_id,
    )

    return {
        "ok": True,
        "booking_id": booking_id,
        "calendar_event_id": event_id,
        "patient_name": patient_name,
        "service": service,
        "date": target.isoformat(),
        "start_time": slot["start_time"],
        "end_time": slot["end_time"],
        "display_time": slot["display_time"],
    }


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


@router.post("/voice-cancel")
async def cancel_voice_booking(
    payload: VoiceCancelBody,
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    phone = normalize_phone(payload.phone)
    booking_id = str(payload.booking_id or "").strip().upper()
    if not phone:
        raise HTTPException(status_code=400, detail="invalid_phone")
    if not booking_id:
        raise HTTPException(status_code=400, detail="invalid_booking_id")

    result = await asyncio.to_thread(
        _cancel_voice_booking_sync, engine, phone, booking_id, payload.reason
    )
    return result


def _cancel_voice_booking_sync(
    engine: Any, phone: str, booking_id: str, reason: str
) -> dict[str, Any]:
    gws = engine.gws
    with _WRITE_LOCK:
        booking = _lookup_active_booking(gws, phone, booking_id)
        if not booking:
            return {"ok": False, "error": "not_found"}

        gws.cancel_calendar_event(str(booking.get("calendar_event_id", "")).strip())

        fields: dict[str, Any] = {"status": google_services.CANCELLED_STATUS}
        reason = str(reason or "").strip()
        if reason:
            existing_notes = str(booking.get("notes", "") or "").strip()
            fields["notes"] = (
                f"{existing_notes} | Cancel reason: {reason}"
                if existing_notes
                else f"Cancel reason: {reason}"
            )
        gws.update_booking_row(int(booking["_row_idx"]), fields)

    return {
        "ok": True,
        "booking_id": booking_id,
        "status": google_services.CANCELLED_STATUS,
    }


# ---------------------------------------------------------------------------
# Reschedule
# ---------------------------------------------------------------------------


@router.post("/voice-reschedule")
async def reschedule_voice_booking(
    payload: VoiceRescheduleBody,
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    phone = normalize_phone(payload.phone)
    booking_id = str(payload.booking_id or "").strip().upper()
    if not phone:
        raise HTTPException(status_code=400, detail="invalid_phone")
    if not booking_id:
        raise HTTPException(status_code=400, detail="invalid_booking_id")
    try:
        new_date = _parse_date(payload.new_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_date")
    try:
        hhmm = normalize_start_time(payload.new_start_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_time")

    result = await asyncio.to_thread(
        _reschedule_voice_booking_sync,
        engine,
        phone,
        booking_id,
        new_date,
        hhmm,
    )
    if not result.get("ok"):
        return result

    await _send_booking_template(
        template_name=BOOKING_UPDATED_TEMPLATE,
        fallback_header="Appointment Updated",
        phone=phone,
        patient_name=result["patient_name"],
        booking_id=booking_id,
        service=result["service"],
        target=new_date,
        display_time=result["display_time"],
    )
    return {
        "ok": True,
        "booking_id": booking_id,
        "new_date": result["new_date"],
        "new_start_time": result["new_start_time"],
        "new_end_time": result["new_end_time"],
    }


def _reschedule_voice_booking_sync(
    engine: Any,
    phone: str,
    booking_id: str,
    new_date: date,
    hhmm: str,
) -> dict[str, Any]:
    gws = engine.gws
    with _WRITE_LOCK:
        booking = _lookup_active_booking(gws, phone, booking_id)
        if not booking:
            return {"ok": False, "error": "not_found"}

        service = str(booking.get("service", "") or "").strip()
        same_slot = (
            str(booking.get("appointment_date", "")).strip() == new_date.isoformat()
            and _coerce_hhmm(booking.get("start_time", "")) == hhmm
        )

        if same_slot:
            slot = {
                "start_time": hhmm,
                "end_time": _coerce_hhmm(booking.get("end_time", "")) or "",
                "display_time": _display_time(hhmm),
                "start_iso": str(booking.get("start_iso", "")).strip(),
                "end_iso": str(booking.get("end_iso", "")).strip(),
            }
        else:
            slot = _find_slot(engine, new_date, service, hhmm)
            if not slot or not gws.is_slot_available(slot["start_iso"], slot["end_iso"]):
                return {
                    "ok": False,
                    "error": "slot_unavailable",
                    "suggested_slots": _suggest_slots(engine, new_date, service),
                }

        update_event = getattr(gws, "reschedule_calendar_event", None)
        if callable(update_event):
            update_event(
                str(booking.get("calendar_event_id", "")).strip(),
                slot["start_iso"],
                slot["end_iso"],
            )

        gws.update_booking_row(
            int(booking["_row_idx"]),
            {
                "appointment_date": new_date.isoformat(),
                "start_time": slot["start_time"],
                "end_time": slot["end_time"],
                "start_iso": slot["start_iso"],
                "end_iso": slot["end_iso"],
                "reminder_sent": "FALSE",
                "reminder_2h_sent": "FALSE",
                "patient_confirmed": "FALSE",
                "reminder_confirmed_at": "",
            },
        )

    return {
        "ok": True,
        "patient_name": str(booking.get("patient_name", "") or "").strip() or "Patient",
        "service": service or "General Consultation",
        "new_date": new_date.isoformat(),
        "new_start_time": slot["start_time"],
        "new_end_time": slot["end_time"],
        "display_time": slot["display_time"],
    }


# ---------------------------------------------------------------------------
# Callback request
# ---------------------------------------------------------------------------


@router.post("/voice-callback")
async def create_voice_callback(
    payload: VoiceCallbackBody,
    engine: Any = Depends(get_engine),
) -> dict[str, Any]:
    phone = normalize_phone(payload.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="invalid_phone")

    await asyncio.to_thread(
        engine.gws.append_callback,
        user_phone=phone,
        patient_name=payload.patient_name,
        reason=payload.reason,
        preferred_time=payload.preferred_time,
    )
    return {"ok": True}
