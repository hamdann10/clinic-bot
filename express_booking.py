from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

import session_store
import ux_copy
from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

EXPRESS_LOOKAHEAD_DAYS = 14
GENERAL_CONSULT_ID = "svc_general"
GENERAL_CONSULT_NAME = "General Consultation"
DEFAULT_SERVICE_MINS = 30

_ACTIVE_ROUTER: Any = None


def _resolve_router() -> Any:
    router = _ACTIVE_ROUTER
    if router is not None:
        return router

    try:
        import booking_engine

        router = getattr(booking_engine, "engine", None)
    except Exception:
        router = None
    if router is not None:
        return router

    import sys

    main_module = sys.modules.get("main")
    return getattr(main_module, "engine", None) if main_module else None


def _reset_express_state() -> None:
    global _ACTIVE_ROUTER
    _ACTIVE_ROUTER = None


@dataclass(frozen=True)
class ExpressOffer:
    service_id: str
    service_name: str
    day: date
    window_open: time
    window_close: time
    earliest_start: time
    slot_button_id: str


def _parse_clock(value: str, fallback: str) -> time:
    try:
        return time.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return time.fromisoformat(fallback)


def _window_bounds(cfg: Dict[str, Any]) -> Tuple[time, time]:
    windows = cfg.get("windows")
    opens: List[time] = []
    closes: List[time] = []
    if isinstance(windows, list):
        for window in windows:
            if not isinstance(window, dict):
                continue
            if window.get("open_time") and window.get("close_time"):
                opens.append(_parse_clock(window["open_time"], "09:00"))
                closes.append(_parse_clock(window["close_time"], "18:00"))

    if opens and closes:
        return min(opens), max(closes)

    return (
        _parse_clock(cfg.get("open_time"), "09:00"),
        _parse_clock(cfg.get("close_time"), "18:00"),
    )


async def _call(maybe_fn: Any, *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(maybe_fn):
        return await maybe_fn(*args, **kwargs)
    return await asyncio.to_thread(maybe_fn, *args, **kwargs)


async def _get_services(router: Any) -> List[Dict[str, Any]]:
    try:
        services = await _call(router._get_cached_services)
        if isinstance(services, list):
            return [item for item in services if isinstance(item, dict)]
    except Exception:
        logger.warning("express_services_failed", exc_info=True)
    return []


def _service_duration(services: List[Dict[str, Any]], service_id: str) -> int:
    for item in services:
        if str(item.get("service_id", "")) == str(service_id):
            try:
                return int(item.get("duration_mins") or DEFAULT_SERVICE_MINS)
            except (TypeError, ValueError):
                return DEFAULT_SERVICE_MINS
    return DEFAULT_SERVICE_MINS


def _pick_service(
    phone: str, services: List[Dict[str, Any]]
) -> Tuple[str, str, int]:
    context = session_store.get_treatment_context(phone)
    if context is not None:
        for item in services:
            if str(item.get("service_id", "")) == context.service_id:
                return (
                    context.service_id,
                    str(item.get("service_name", "")).strip() or context.service_name,
                    _service_duration(services, context.service_id),
                )

    for item in services:
        if str(item.get("service_id", "")) == GENERAL_CONSULT_ID:
            return (
                GENERAL_CONSULT_ID,
                str(item.get("service_name", "")).strip() or GENERAL_CONSULT_NAME,
                _service_duration(services, GENERAL_CONSULT_ID),
            )

    return GENERAL_CONSULT_ID, GENERAL_CONSULT_NAME, DEFAULT_SERVICE_MINS


def _period_for(value: time) -> str:
    if value.hour < 12:
        return "MORNING"
    if value.hour < 16:
        return "AFTERNOON"
    return "EVENING"


async def find_earliest_offer(
    phone: str,
    service_id: str,
    service_name: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[ExpressOffer]:
    router = _resolve_router()
    if router is None:
        return None

    today = (now or datetime.now(settings.tz)).date()
    services = await _get_services(router)
    duration_mins = _service_duration(services, service_id)

    for offset in range(EXPRESS_LOOKAHEAD_DAYS + 1):
        day = today + timedelta(days=offset)
        try:
            cfg = await _call(router._get_cached_day_settings, day)
        except Exception:
            logger.warning("express_day_settings_failed", exc_info=True)
            return None
        if not isinstance(cfg, dict) or not cfg.get("is_open"):
            continue

        try:
            slots = await _call(
                router.compute_open_slots, day, duration_mins, 10
            )
        except Exception:
            logger.warning("express_availability_failed", exc_info=True)
            return None
        if not isinstance(slots, list) or not slots:
            continue

        earliest = min(slots, key=lambda slot: str(slot.get("start_time", "")))
        start_time = _parse_clock(earliest.get("start_time"), "09:00")
        window_open, window_close = _window_bounds(cfg)
        return ExpressOffer(
            service_id=service_id,
            service_name=service_name,
            day=day,
            window_open=window_open,
            window_close=window_close,
            earliest_start=start_time,
            slot_button_id="slot_0",
        )

    return None


def build_express_body(offer: ExpressOffer, today: date) -> str:
    return (
        f"{offer.service_name}\n"
        f"📅 {ux_copy.day_label_long(offer.day, today)}\n"
        f"🕒 Open {ux_copy.format_clock(offer.window_open)} – "
        f"{ux_copy.format_clock(offer.window_close)}\n"
        f"⚡ Earliest slot: {ux_copy.format_clock(offer.earliest_start)}\n\n"
        "Tap to book it, or choose another time."
    )


def build_express_buttons(
    offer: ExpressOffer, today: date
) -> List[Dict[str, str]]:
    buttons = [
        {
            "id": offer.slot_button_id,
            "title": ux_copy.book_button_title(
                offer.day, offer.earliest_start, today
            ),
        },
        {"id": ux_copy.ID_EXP_OTHER, "title": ux_copy.TITLE_OTHER_DT},
        {
            "id": ux_copy.ID_EXP_TREATMENT,
            "title": ux_copy.TITLE_CHANGE_TREATMENT,
        },
    ]
    ux_copy.assert_reply_buttons(buttons)
    return buttons


async def send_express_screen(phone: str, whatsapp_name: str) -> bool:
    router = _resolve_router()
    if router is None:
        return False

    services = await _get_services(router)
    service_id, service_name, duration_mins = _pick_service(phone, services)

    router.sessions.update_session(
        phone,
        pending_service=service_name,
        pending_duration_mins=duration_mins,
    )

    offer = await find_earliest_offer(phone, service_id, service_name)
    if offer is None:
        return False

    start_dt = datetime.combine(
        offer.day, offer.earliest_start, tzinfo=settings.tz
    )
    end_dt = start_dt + timedelta(minutes=duration_mins)
    slot = {
        "date": offer.day.isoformat(),
        "start_time": start_dt.strftime("%H:%M"),
        "end_time": end_dt.strftime("%H:%M"),
        "display_time": ux_copy.format_clock(offer.earliest_start),
        "start_iso": start_dt.isoformat(),
        "end_iso": end_dt.isoformat(),
        "period": _period_for(offer.earliest_start),
    }
    router.sessions.update_session(
        phone,
        state="AWAITING_SLOT_CHOICE",
        pending_date=offer.day.isoformat(),
        offered_slots=[slot],
    )

    today = datetime.now(settings.tz).date()
    await router.wa.send_ai_buttons(
        phone,
        build_express_body(offer, today),
        build_express_buttons(offer, today),
    )
    return True


async def open_other_date_time(phone: str, whatsapp_name: str) -> None:
    """Milestone 4 seam: opens the native WhatsApp Flow when configured.

    When ``WHATSAPP_FLOW_ID`` is blank the existing text date picker is used
    unchanged, so local development and older deployments keep working.
    """
    router = _resolve_router()
    if router is None:
        return

    session = router.sessions.get_session(phone)
    flow_id = str(getattr(settings, "WHATSAPP_FLOW_ID", "") or "").strip()
    if flow_id:
        service = session["pending_service"] or GENERAL_CONSULT_NAME
        reschedule_ref_id = str(session.get("reschedule_booking_id") or "").strip()
        try:
            await router.wa.send_flow(
                phone,
                flow_id=flow_id,
                body_text=f"Pick any open date and time for *{service}*.",
                screen="AVAILABILITY",
                data={
                    "service": service,
                    "date": "",
                    "reschedule_ref_id": reschedule_ref_id,
                },
                header_text="Other Date & Time",
                cta="Pick Slot",
                mode=str(getattr(settings, "WHATSAPP_FLOW_MODE", "") or ""),
            )
            return
        except Exception:
            logger.warning("flow_card_send_failed", exc_info=True)

    await router._send_more_dates_list(phone, whatsapp_name, session)
