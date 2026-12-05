import asyncio
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime , timedelta
from pathlib import Path
from typing import Any, Optional

import nudge
import session_store
import ux_copy
from config import get_settings
from google_services import GoogleWorkspaceClient
from session_store import LocalSessionStore
from whatsapp_client import WhatsAppClient

logger = logging.getLogger(__name__)
settings = get_settings()

ROI_STATE_FILE = Path(__file__).parent / ".last_roi_digest_date"

NUDGE_MAX_PER_CYCLE = 20
NUDGE_SEND_GAP_S = 0.3
_NUDGE_GUARD = threading.Lock()


@dataclass
class NudgeStats:
    due: int = 0
    sent: int = 0
    failed: int = 0


def _mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone))
    return "******" + digits[-4:]


def _as_int(raw: Any, *, default: int = 0) -> int:
    """Best-effort int coercion so digest formatting never raises on bad sheet data."""
    try:
        if isinstance(raw, bool):
            raise TypeError
        return int(float(raw))
    except (TypeError, ValueError):
        logger.warning("Non-numeric ROI metric value: %r", raw)
        return default


def build_reminder_buttons(booking_id: str) -> list[dict[str, str]]:
    """Builds the 24h reminder's three reply buttons, reusing existing action ids."""
    buttons = [
        {
            "id": f"rem_confirm_{booking_id}",
            "title": ux_copy.TITLE_CONFIRM_VISIT,
        },
        {
            "id": f"resched_start_{booking_id}",
            "title": ux_copy.TITLE_RESCHEDULE,
        },
        {
            "id": f"cancel_{booking_id}",
            "title": ux_copy.TITLE_CANCEL,
        },
    ]
    ux_copy.assert_reply_buttons(buttons)
    return buttons


async def run_nudge_pass(now: Optional[datetime] = None) -> NudgeStats:
    """Sends at most one nudge per due enquiry, isolating per-lead failures."""
    if not _NUDGE_GUARD.acquire(blocking=False):
        return NudgeStats()

    stats = NudgeStats()
    try:
        candidates = session_store.get_due_enquiry_nudges(
            settings.nudge_delay_minutes,
            now=now,
            limit=NUDGE_MAX_PER_CYCLE,
        )
        stats.due = len(candidates)

        for candidate in candidates:
            try:
                sent = await nudge.send_nudge(candidate)
                if sent:
                    session_store.mark_nudge_sent(candidate.phone)
                    stats.sent += 1
                else:
                    logger.warning(
                        "nudge_send_failed phone=%s",
                        _mask_phone(candidate.phone),
                    )
                    stats.failed += 1
            except Exception:
                logger.warning(
                    "nudge_candidate_failed phone=%s",
                    _mask_phone(candidate.phone),
                    exc_info=True,
                )
                stats.failed += 1

            await asyncio.sleep(NUDGE_SEND_GAP_S)

        logger.info(
            "nudge_pass due=%d sent=%d failed=%d",
            stats.due,
            stats.sent,
            stats.failed,
        )
        return stats
    finally:
        _NUDGE_GUARD.release()


def _normalize_metrics(raw: Any) -> dict[str, Any]:
    """Returns a copy with the canonical ``confirmed_bookings`` metric key.

    Accepts either the current ``confirmed_bookings`` key or the legacy
    ``total_confirmed`` key, so old and new metric producers both work.
    """
    result: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}

    if "confirmed_bookings" in result:
        raw_value = result.get("confirmed_bookings")
    elif "total_confirmed" in result:
        raw_value = result.get("total_confirmed")
    else:
        raw_value = 0

    try:
        if isinstance(raw_value, bool):
            raise TypeError
        confirmed = int(raw_value)
    except (TypeError, ValueError):
        logger.warning("Non-numeric confirmed bookings metric: %r", raw_value)
        confirmed = 0

    result["confirmed_bookings"] = confirmed
    result.pop("total_confirmed", None)
    return result


class ClinicReminderScheduler:
    def __init__(
        self,
        gws: GoogleWorkspaceClient,
        wa: WhatsAppClient,
        sessions: LocalSessionStore | None = None,
    ) -> None:
        self.gws = gws
        self.wa = wa
        self.sessions = sessions or LocalSessionStore()
        self._running = False

    async def send_weekly_roi_digest(self) -> dict[str, Any]:
        """Generates and sends the Weekly ROI Digest to DOCTOR_PHONE."""
        if not settings.DOCTOR_PHONE:
            logger.warning("DOCTOR_PHONE not configured; skipping ROI digest.")
            return {"status": "skipped", "reason": "DOCTOR_PHONE_missing"}

        gws_stats = await asyncio.to_thread(self.gws.get_weekly_roi_metrics, 7)
        gws_stats = _normalize_metrics(gws_stats)
        call_stats = self.sessions.get_weekly_missed_call_stats(7)
        if not isinstance(call_stats, dict):
            call_stats = {}

        now_ist = datetime.now(settings.tz)
        week_label = now_ist.strftime("%d %b %Y")

        booked = _as_int(gws_stats.get("confirmed_bookings", 0))
        after_hours = _as_int(gws_stats.get("after_hours_booked_count", 0))
        voice_ai_calls = _as_int(gws_stats.get("voice_ai_calls_attended", 0))
        slots_refilled = _as_int(gws_stats.get("waitlist_recovered_count", 0))
        followups_sent_metric = _as_int(gws_stats.get("followups_sent", 0))
        review_links_sent = _as_int(gws_stats.get("reviews_sent", 0))

        booked_str = (
            f"{booked} ({after_hours} after-hours)" if after_hours > 0 else f"{booked}"
        )

        digest_text = (
            f"📊 *Weekly Clinic Report*\n"
            f"_{settings.CLINIC_NAME} • Week ending {week_label}_\n\n"
            f"📅 *Appointments Booked:* {booked_str}\n"
            f"📞 *Voice AI Calls Attended:* {voice_ai_calls}\n"
            f"⚡ *Cancelled Slots Refilled:* {slots_refilled}\n"
            f"🩺 *Follow-Ups Sent:* {followups_sent_metric}\n"
            f"⭐ *Google Review Links Sent:* {review_links_sent}\n\n"
            "_24/7 AI Front Desk_"
        )

        await self.wa.send_text(settings.DOCTOR_PHONE.strip(), digest_text)
        ROI_STATE_FILE.write_text(now_ist.date().isoformat(), encoding="utf-8")
        logger.info("Weekly ROI Digest sent to %s", settings.DOCTOR_PHONE)
        return {"status": "sent", **gws_stats, **call_stats}

    def _should_run_sunday_digest(self) -> bool:
        """Returns True on Sundays between 20:00 and 20:59 IST if not already sent today."""
        now_ist = datetime.now(settings.tz)
        if now_ist.weekday() != 6 or now_ist.hour != 20:
            return False
        today_iso = now_ist.date().isoformat()
        if ROI_STATE_FILE.exists() and ROI_STATE_FILE.read_text(encoding="utf-8").strip() == today_iso:
            return False
        return True

    async def run_cycle(self) -> dict[str, int]:
        """Executes one full sweep of 24h reminders, 2h reminders, follow-ups, and Sunday ROI check."""
        reminders_sent = 0
        reminders_2h_sent = 0
        followups_sent = 0

        # 1A. Process 24-hour appointment confirmation reminders
        due_reminders = await asyncio.to_thread(self.gws.get_bookings_due_for_24h_reminder)
        for item in due_reminders:
            try:
                start_dt = datetime.fromisoformat(item["start_iso"]).astimezone(settings.tz)
                today_date = datetime.now(settings.tz).date()
                pretty_date = start_dt.strftime("%a, %d %b")
                pretty_time = start_dt.strftime("%I:%M %p").lstrip("0")
                bid = item["booking_id"]

                if start_dt.date() == today_date:
                    when_phrase = f"today (*{pretty_date}*)"
                elif start_dt.date() == today_date + timedelta(days=1):
                    when_phrase = f"tomorrow (*{pretty_date}*)"
                else:
                    when_phrase = f"on *{pretty_date}*"

                if settings.USE_WHATSAPP_TEMPLATES:
                    await self.wa.send_template(
                        to_phone=item["user_phone"],
                        template_name=settings.TEMPLATE_REMINDER_24H,
                        body_params=[item["patient_name"], item["service"], pretty_date, pretty_time],
                        button_payloads=[f"rem_confirm_{bid}", f"resched_start_{bid}", f"cancel_ask_{bid}"],
                    )
                else:
                    reminder_body = (
                        f"Hi {item['patient_name']}, reminder for your *{item['service']}* "
                        f"appointment {when_phrase} at *{pretty_time}*.\n\n"
                        "Please confirm or update your visit below:"
                    )
                    try:
                        if len(reminder_body) > 1024:
                            raise ValueError("reminder_body_too_long")
                        await self.wa.send_ai_buttons(
                            item["user_phone"],
                            reminder_body,
                            build_reminder_buttons(bid),
                        )
                    except Exception:
                        logger.warning(
                            "24h reminder interactive send failed; using plain text",
                            exc_info=True,
                        )
                        await self.wa.send_text(item["user_phone"], reminder_body)

                await asyncio.to_thread(self.gws.mark_reminder_sent, item["_row_idx"])
                reminders_sent += 1
            except Exception as exc:
                logger.exception("Failed sending 24h reminder for %s: %s", item.get("booking_id"), exc)

        # 1B. Process 2-hour pre-visit logistics reminders
        due_2h = await asyncio.to_thread(self.gws.get_bookings_due_for_2h_reminder)
        for item in due_2h:
            try:
                start_dt = datetime.fromisoformat(item["start_iso"]).astimezone(settings.tz)
                pretty_time = start_dt.strftime("%I:%M %p").lstrip("0")
                bid = item["booking_id"]

                await self.wa.send_interactive_buttons(
                    to_phone=item["user_phone"],
                    header_text="🕒 Visit in 2 Hours",
                    body_text=(
                        f"Hi {item['patient_name']}, your *{item['service']}* visit is coming up today at *{pretty_time}*.\n\n"
                        f"📍 *Clinic Location:* {settings.CLINIC_MAPS_URL}\n\n"
                        "Please try to arrive 10 minutes early. Running late or need to change?"
                    ),
                    buttons=[
                        (f"resched_start_{bid}", "Reschedule"),
                        (f"cancel_ask_{bid}", "Cancel Visit"),
                    ],
                )

                await asyncio.to_thread(self.gws.mark_2h_reminder_sent, item["_row_idx"])
                reminders_2h_sent += 1
            except Exception as exc:
                logger.exception("Failed sending 2h reminder for %s: %s", item.get("booking_id"), exc)

        # 2. Sync any new 7D/14D/30D dropdown selections from Bookings -> FollowUps
        await asyncio.to_thread(self.gws.sync_followup_dropdowns_from_bookings)

        # 3. Send due 7/14/30-day post-consultation check-ins
        due_followups = await asyncio.to_thread(self.gws.get_due_followups)
        for fu in due_followups:
            try:
                fid = fu["followup_id"]
                if settings.USE_WHATSAPP_TEMPLATES:
                    await self.wa.send_template(
                        to_phone=fu["user_phone"],
                        template_name=settings.TEMPLATE_FOLLOWUP_CHECKIN,
                        body_params=[fu["patient_name"], fu["service"]],
                        button_payloads=[f"fu_good_{fid}", f"fu_book_{fid}"],
                    )
                else:
                    await self.wa.send_interactive_buttons(
                        to_phone=fu["user_phone"],
                        header_text="🩺 Post-Visit Check-In",
                        body_text=(
                            f"Hi {fu['patient_name']}, it's been {fu['interval_days']} days since your "
                            f"*{fu['service']}* visit. How are you feeling now?"
                        ),
                        buttons=[
                            (f"fu_good_{fid}", "Feeling Great!"),
                            (f"fu_book_{fid}", "Book Follow-Up"),
                        ],
                        footer_text="Clinic Care Team",
                    )

                await asyncio.to_thread(
                    self.gws.update_followup_status, fid, status="SENT"
                )
                followups_sent += 1
            except Exception as exc:
                logger.exception("Failed sending follow-up %s: %s", fu.get("followup_id"), exc)

        # 3B. Enforce the 30-day AI conversation retention window
        try:
            purged = await asyncio.to_thread(self.sessions.purge_old_ai_history, 30)
            if isinstance(purged, int) and purged > 0:
                logger.info("ai_history_purged rows=%d", purged)
        except Exception:
            logger.warning("ai_history_purge_failed", exc_info=True)

        # 4. Sunday 8:00 PM IST Automated ROI Digest
        if self._should_run_sunday_digest():
            try:
                await self.send_weekly_roi_digest()
            except Exception as exc:
                logger.exception("Failed sending Sunday ROI digest: %s", exc)

        if reminders_sent or reminders_2h_sent or followups_sent:
            logger.info(
                "Scheduler cycle complete: reminders_24h=%d, reminders_2h=%d, followups=%d",
                reminders_sent,
                reminders_2h_sent,
                followups_sent,
            )

        if settings.nudge_enabled:
            try:
                await run_nudge_pass()
            except Exception:
                logger.exception("nudge_pass_failed")

        return {
            "reminders_sent": reminders_sent,
            "reminders_2h_sent": reminders_2h_sent,
            "followups_sent": followups_sent,
        }

    async def start_loop(self) -> None:
        self._running = True
        logger.info(
            "Reminder & Follow-Up scheduler started (interval=%ds).",
            settings.SCHEDULER_INTERVAL_SECONDS,
        )
        while self._running:
            try:
                await self.run_cycle()
            except Exception as exc:
                logger.exception("Scheduler loop error: %s", exc)
            await asyncio.sleep(settings.SCHEDULER_INTERVAL_SECONDS)

    def stop(self) -> None:
        self._running = False