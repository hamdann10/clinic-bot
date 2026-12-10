import asyncio
import json
import logging
import threading
import time as pytime
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, List, Optional

import gspread
import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/calendar",
]

CLINIC_KB_TAB = "Clinic_KB"
CLINIC_KB_COLUMNS = ["category", "topic", "details", "price_range", "downtime", "active"]
LEADS_TAB = "Leads"
LEADS_COLUMNS = [
    "phone",
    "whatsapp_name",
    "concern_summary",
    "suggested_service",
    "language",
    "status",
    "last_active_at",
]
LEAD_STATUSES = ("New Enquiry", "Callback Requested", "Booked")
LEAD_STATUS_RANK = {"New Enquiry": 0, "Callback Requested": 1, "Booked": 2}

BOOKINGS_TAB = "Bookings"
BOOKING_CONFIRMED_COL = "reminder_confirmed_at"
BOOKING_PATIENT_CONFIRMED_COL = "patient_confirmed"

# Canonical weekly ROI digest metrics. Every key consumed by
# scheduler.send_weekly_roi_digest must be present with a numeric default so an
# empty or unreadable sheet can never raise a KeyError in the digest.
ROI_METRIC_DEFAULTS: dict[str, int] = {
    "confirmed_bookings": 0,
    "waitlist_recovered_count": 0,
    "followups_sent": 0,
    "reviews_sent": 0,
    "total_booked_value_inr": 0,
    "voice_ai_calls_attended": 0,
    "voice_bookings_count": 0,
    "after_hours_booked_count": 0,
}
BOOKINGS_ID_COL = "booking_id"
BOOKINGS_STATUS_COL = "status"
ACTIVE_STATUS = "CONFIRMED"
CANCELLED_STATUS = "CANCELLED"
ACTIVE_STATUSES = (ACTIVE_STATUS,)

# Exact Row 1 order the voice agent relies on when appending to Bookings.
VOICE_BOOKING_COLUMNS = [
    "booking_id",
    "created_at",
    "user_phone",
    "patient_name",
    "service",
    "appointment_date",
    "start_time",
    "end_time",
    "start_iso",
    "end_iso",
    "calendar_event_id",
    "status",
    "notes",
    "reminder_sent",
    "followup_plan",
    "reminder_2h_sent",
    "patient_confirmed",
    "reminder_confirmed_at",
]
# The live sheet names the reservation dropdown `follow_up_after`; accept both.
VOICE_BOOKING_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "followup_plan": ("follow_up_after",),
}

CALLBACKS_TAB = "Callbacks"
CALLBACKS_COLUMNS = [
    "callback_id",
    "created_at",
    "user_phone",
    "patient_name",
    "reason",
    "preferred_time",
    "source",
    "status",
]
CALLBACK_STATUS_PENDING = "PENDING"

VOICE_CALLS_TAB = "Voice_Calls"
VOICE_CALLS_COLUMNS = [
    "call_id",
    "created_at",
    "user_phone",
    "outcome",
    "booking_id",
    "after_hours",
    "notes",
]
VOICE_OUTCOME_ATTENDED = "ATTENDED"
VOICE_OUTCOME_BOOKED = "BOOKED"

GSPREAD_RETRY_TOTAL = 3
GSPREAD_RETRY_BACKOFF = 0.5
GSPREAD_RETRY_STATUSES = (429, 500, 502, 503, 504)
# POST is deliberately excluded so a retried write cannot duplicate Bookings/Waitlist rows.
GSPREAD_RETRY_METHODS = ("GET", "PUT")


def build_gspread_retry() -> Retry:
    """Builds the retry policy for transient Google Sheets transport failures."""
    return Retry(
        total=GSPREAD_RETRY_TOTAL,
        backoff_factor=GSPREAD_RETRY_BACKOFF,
        status_forcelist=list(GSPREAD_RETRY_STATUSES),
        allowed_methods=list(GSPREAD_RETRY_METHODS),
        raise_on_status=False,
        respect_retry_after_header=True,
    )


def _get_gspread_session(client: Any) -> Optional[requests.Session]:
    """Returns the requests session behind a gspread client, if available."""
    http_client = getattr(client, "http_client", None)
    if http_client is not None:
        session = getattr(http_client, "session", None)
        if isinstance(session, requests.Session):
            return session

    session = getattr(client, "session", None)
    if isinstance(session, requests.Session):
        return session
    return None


def _mount_retry_adapter(client: Any) -> Optional[requests.Session]:
    """Mounts one idempotent retry adapter on https:// and http://. Never raises."""
    session = _get_gspread_session(client)
    if session is None:
        logger.warning("gspread_retry_not_mounted")
        return None

    https_adapter = session.get_adapter("https://example.com")
    http_adapter = session.get_adapter("http://example.com")
    if getattr(https_adapter, "_clinic_retry", False) and getattr(
        http_adapter, "_clinic_retry", False
    ):
        return session

    adapter = HTTPAdapter(max_retries=build_gspread_retry())
    adapter._clinic_retry = True  # type: ignore[attr-defined]
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


@dataclass(frozen=True)
class KBEntry:
    category: str
    topic: str
    details: str
    price_range: str
    downtime: str


_LEADS_LOCK = threading.Lock()
_clinic_kb_cache: tuple[float, List[KBEntry]] = (0.0, [])
_kb_missing_tab_logged = False
CACHE_CLOCK = pytime.monotonic
_TAB_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TAB_CACHE_LOCK = threading.Lock()


def _cache_ttl() -> float:
    """Read-only tab cache lifetime in seconds."""
    try:
        ttl = float(getattr(settings, "SHEETS_CACHE_TTL_SECONDS", 300))
    except (TypeError, ValueError):
        ttl = 300.0
    return max(0.0, ttl)


def clear_cache() -> None:
    """Drops every cached Sheets read so the next call re-fetches."""
    global _clinic_kb_cache
    _clinic_kb_cache = (0.0, [])
    with _TAB_CACHE_LOCK:
        _TAB_CACHE.clear()


def _cache_now() -> float:
    pytime_obj = globals().get("pytime")
    if pytime_obj is not None and hasattr(pytime_obj, "monotonic"):
        try:
            return pytime_obj.monotonic()
        except Exception:
            pass
    for name in ("CACHE_CLOCK", "_cache_clock", "cache_clock"):
        clock = globals().get(name)
        if callable(clock):
            try:
                return clock()
            except Exception:
                pass
    return pytime.monotonic()


def _normalize_phone(raw_phone: str) -> str:
    digits = "".join(ch for ch in str(raw_phone).strip() if ch.isdigit())
    if digits.startswith("0") and len(digits) == 11:
        return f"91{digits[1:]}"
    if len(digits) == 10:
        return f"91{digits}"
    return digits


def _load_service_account_credentials() -> Credentials:
    """Loads service-account creds from env JSON first, then the legacy file path."""
    raw_json = str(
        getattr(settings, "GOOGLE_SERVICE_ACCOUNT_JSON", "") or ""
    ).strip()
    if raw_json:
        info = json.loads(raw_json)
        return Credentials.from_service_account_info(info, scopes=SCOPES)

    creds_path = (
        getattr(settings, "GOOGLE_SERVICE_ACCOUNT_FILE", None)
        or getattr(settings, "GOOGLE_CREDENTIALS_FILE", None)
        or "service_account.json"
    )
    return Credentials.from_service_account_file(creds_path, scopes=SCOPES)


class GoogleWorkspaceClient:
    """Handles all Google Sheets (CRM/DB) and Google Calendar (Source of Truth) operations."""

    def __init__(self) -> None:
        creds = _load_service_account_credentials()
        self.gc = gspread.authorize(creds)
        _mount_retry_adapter(self.gc)
        self.calendar = build("calendar", "v3", credentials=creds, cache_discovery=False)

        sheet_id = getattr(settings, "GOOGLE_SPREADSHEET_ID", None) or getattr(
            settings, "GOOGLE_SHEET_ID", None
        )
        sheet_name = getattr(settings, "GOOGLE_SHEET_NAME", "Clinic_Master_Database")
        self.spreadsheet = (
            self.gc.open_by_key(sheet_id) if sheet_id else self.gc.open(sheet_name)
        )

    def _worksheet(self, tab_name: str) -> gspread.Worksheet:
        return self.spreadsheet.worksheet(tab_name)

    def _cached_tab_records(self, tab_name: str) -> list[dict[str, Any]]:
        """Reads all rows of a read-only config tab, caching for SHEETS_CACHE_TTL_SECONDS."""
        cache_key = f"{tab_name}:records"
        now = _cache_now()
        with _TAB_CACHE_LOCK:
            cached = _TAB_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _cache_ttl():
            return cached[1]

        records = self._worksheet(tab_name).get_all_records()
        with _TAB_CACHE_LOCK:
            _TAB_CACHE[cache_key] = (now, records)
        return records

    def _ensure_column(self, ws: gspread.Worksheet, col_name: str) -> int:
        """Returns 1-based column index for `col_name`, appending it to row 1 if missing."""
        headers = ws.row_values(1)
        if col_name in headers:
            return headers.index(col_name) + 1
        new_col_idx = len(headers) + 1
        ws.update_cell(1, new_col_idx, col_name)
        return new_col_idx

    def _append_mapped_row(self, ws: gspread.Worksheet, data: dict[str, Any]) -> None:
        """Appends a row aligned strictly to the worksheet's existing header order."""
        headers = ws.row_values(1)
        row_values = [data.get(h, "") for h in headers]
        ws.append_row(row_values, value_input_option="USER_ENTERED")

    # =========================================================================
    # CALENDAR SETTINGS & SERVICES
    # =========================================================================

    def get_day_settings(self, target_date: date) -> Optional[dict[str, Any]]:
        """Reads working hours, break window, and slot duration for a weekday."""
        records = self._cached_tab_records("Calendar_Settings")
        target_day = target_date.strftime("%A").strip().lower()

        for row in records:
            day_val = str(row.get("day_of_week") or row.get("day") or "").strip().lower()
            if day_val == target_day:
                is_open_raw = str(row.get("is_open", "TRUE")).strip().upper()
                return {
                    "day_of_week": target_day,
                    "is_open": is_open_raw in ("TRUE", "YES", "1", "OPEN"),
                    "open_time": str(row.get("open_time", "09:00")).strip() or "09:00",
                    "close_time": str(row.get("close_time", "18:00")).strip() or "18:00",
                    "slot_duration_mins": int(row.get("slot_duration_mins") or 30),
                    "buffer_mins": int(row.get("buffer_mins") or 0),
                    "break_start": str(row.get("break_start", "")).strip(),
                    "break_end": str(row.get("break_end", "")).strip(),
                }
        return None

    def get_clinic_services(self) -> list[dict[str, Any]]:
        """Loads active services from the Services sheet."""
        records = self._cached_tab_records("Services")
        services: list[dict[str, Any]] = []

        for idx, row in enumerate(records, start=1):
            active_raw = str(row.get("active", "TRUE")).strip().upper()
            if active_raw not in ("TRUE", "YES", "1", ""):
                continue
            raw_id = str(row.get("service_id") or f"svc_{idx}").strip()
            if not raw_id.startswith("svc_"):
                raw_id = f"svc_{raw_id.lower()}"
            name = str(row.get("service_name", "General Consultation")).strip()
            duration = int(row.get("duration_mins") or 30)
            fee = row.get("fee") or row.get("price") or ""
            desc = str(row.get("description", "")).strip()
            if not desc:
                desc = f"{duration} mins" + (f" • ₹{fee}" if fee != "" else "")

            services.append(
                {
                    "service_id": raw_id,
                    "service_name": name,
                    "duration_mins": duration,
                    "fee": float(fee) if str(fee).replace(".", "", 1).isdigit() else 500.0,
                    "description": desc[:72],
                }
            )

        if not services:
            services.append(
                {
                    "service_id": "svc_general",
                    "service_name": "General Consultation",
                    "duration_mins": 30,
                    "fee": 500.0,
                    "description": "30 mins • Doctor Consultation",
                }
            )
        return services

    # =========================================================================
    # GOOGLE CALENDAR AVAILABILITY & EVENT MUTATIONS
    # =========================================================================

    def get_busy_intervals(self, target_date: date) -> list[tuple[datetime, datetime]]:
        """Fetches all busy intervals from Google Calendar for a given date."""
        day_start = datetime.combine(target_date, time.min, tzinfo=settings.tz).isoformat()
        day_end = datetime.combine(target_date, time.max, tzinfo=settings.tz).isoformat()

        resp = (
            self.calendar.events()
            .list(
                calendarId=settings.GOOGLE_CALENDAR_ID,
                timeMin=day_start,
                timeMax=day_end,
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )

        busy: list[tuple[datetime, datetime]] = []
        for ev in resp.get("items", []):
            if ev.get("status") == "cancelled" or ev.get("transparency") == "transparent":
                continue
            start_obj = ev.get("start", {})
            end_obj = ev.get("end", {})

            if "dateTime" in start_obj and "dateTime" in end_obj:
                s_dt = datetime.fromisoformat(start_obj["dateTime"]).astimezone(settings.tz)
                e_dt = datetime.fromisoformat(end_obj["dateTime"]).astimezone(settings.tz)
                busy.append((s_dt, e_dt))
            elif "date" in start_obj and "date" in end_obj:
                s_d = date.fromisoformat(start_obj["date"])
                e_d = date.fromisoformat(end_obj["date"])
                s_dt = datetime.combine(s_d, time.min, tzinfo=settings.tz)
                e_dt = datetime.combine(e_d, time.min, tzinfo=settings.tz)
                busy.append((s_dt, e_dt))

        return busy

    def is_slot_available(self, start_iso: str, end_iso: str) -> bool:
        """Real-time race check against Google Calendar before confirming a booking."""
        resp = (
            self.calendar.events()
            .list(
                calendarId=settings.GOOGLE_CALENDAR_ID,
                timeMin=start_iso,
                timeMax=end_iso,
                singleEvents=True,
            )
            .execute()
        )
        for ev in resp.get("items", []):
            if ev.get("status") != "cancelled" and ev.get("transparency") != "transparent":
                return False
        return True

    def create_calendar_event(
        self,
        *,
        patient_name: str,
        user_phone: str,
        service: str,
        start_iso: str,
        end_iso: str,
        booking_id: str = "CONFIRMED",
    ) -> str:
        summary = (
            f"[DOCTOR OFF] {patient_name}"
            if booking_id == "DOC-OFF"
            else f"[{booking_id}] {patient_name} — {service}"
        )
        event_body = {
            "summary": summary,
            "description": (
                f"Patient: {patient_name}\n"
                f"Phone: {user_phone}\n"
                f"Service: {service}\n"
                f"Ref: {booking_id}"
            ),
            "start": {"dateTime": start_iso, "timeZone": str(settings.tz)},
            "end": {"dateTime": end_iso, "timeZone": str(settings.tz)},
        }
        created = (
            self.calendar.events()
            .insert(calendarId=settings.GOOGLE_CALENDAR_ID, body=event_body)
            .execute()
        )
        return created["id"]

    def cancel_calendar_event(self, event_id: str) -> None:
        if not event_id:
            return
        try:
            self.calendar.events().delete(
                calendarId=settings.GOOGLE_CALENDAR_ID, eventId=event_id
            ).execute()
        except Exception as exc:
            logger.warning("Calendar event %s delete skipped/already removed: %s", event_id, exc)

    # =========================================================================
    # BOOKINGS CRUD & DUAL REMINDERS (24H + 2H)
    # =========================================================================

    def create_booking_record(
        self,
        *,
        user_phone: str,
        patient_name: str,
        service: str,
        appointment_date: str,
        start_time: str,
        end_time: str,
        start_iso: str,
        end_iso: str,
        calendar_event_id: str,
        notes: str = "",
    ) -> dict[str, Any]:
        ws = self._worksheet("Bookings")
        self._ensure_column(ws, "reminder_2h_sent")

        booking_id = f"BK-{uuid.uuid4().hex[:6].upper()}"
        now_iso = datetime.now(settings.tz).isoformat()
        clean_phone = _normalize_phone(user_phone)

        services = self.get_clinic_services()
        matched_svc = next(
            (s for s in services if s["service_name"].lower() == service.lower()), None
        )
        fee_val = matched_svc["fee"] if matched_svc else 500.0

        record = {
            "booking_id": booking_id,
            "created_at": now_iso,
            "user_phone": clean_phone,
            "patient_name": patient_name,
            "service": service,
            "appointment_date": appointment_date,
            "start_time": start_time,
            "end_time": end_time,
            "start_iso": start_iso,
            "end_iso": end_iso,
            "status": "CONFIRMED",
            "calendar_event_id": calendar_event_id,
            "reminder_sent": "FALSE",
            "reminder_2h_sent": "FALSE",
            "patient_confirmed": "FALSE",
            "follow_up_after": "",
            "fee": fee_val,
            "price": fee_val,
            "notes": notes,
        }
        self._append_mapped_row(ws, record)
        return record

    def get_active_booking_for_user(self, user_phone: str) -> Optional[dict[str, Any]]:
        """Returns the earliest upcoming CONFIRMED booking for a patient."""
        target_phone = _normalize_phone(user_phone)
        ws = self._worksheet("Bookings")
        records = ws.get_all_records()
        now_dt = datetime.now(settings.tz)

        upcoming: list[tuple[datetime, dict[str, Any]]] = []
        for idx, row in enumerate(records, start=2):
            row_phone = _normalize_phone(str(row.get("user_phone", "")))
            status = str(row.get("status", "")).strip().upper()
            start_iso = str(row.get("start_iso", "")).strip()

            if row_phone != target_phone or status != "CONFIRMED" or not start_iso:
                continue

            try:
                start_dt = datetime.fromisoformat(start_iso).astimezone(settings.tz)
            except ValueError:
                continue

            if start_dt >= now_dt - timedelta(minutes=30):
                row["_row_idx"] = idx
                upcoming.append((start_dt, row))

        if not upcoming:
            return None
        upcoming.sort(key=lambda pair: pair[0])
        return upcoming[0][1]

    def get_booking_by_id(self, booking_id: str) -> Optional[dict[str, Any]]:
        """Fetches a specific CONFIRMED booking row by booking_id."""
        target = booking_id.strip().upper()
        if not target:
            return None
        ws = self._worksheet("Bookings")
        records = ws.get_all_records()

        for idx, row in enumerate(records, start=2):
            bid = str(row.get("booking_id", "")).strip().upper()
            status = str(row.get("status", "")).strip().upper()
            if bid == target and status == "CONFIRMED":
                row["_row_idx"] = idx
                return row
        return None

    def mark_booking_cancelled(self, row_idx: int) -> None:
        ws = self._worksheet("Bookings")
        col_idx = self._ensure_column(ws, "status")
        ws.update_cell(row_idx, col_idx, "CANCELLED")

    def confirm_booking_attendance(self, booking_id: str) -> None:
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            return
        ws = self._worksheet("Bookings")
        col_idx = self._ensure_column(ws, "patient_confirmed")
        ws.update_cell(booking["_row_idx"], col_idx, "TRUE")

    def get_bookings_due_for_24h_reminder(self) -> list[dict[str, Any]]:
        """
        Finds CONFIRMED bookings 12h–25h away where reminder_sent is FALSE.
        Automatically skips short-notice bookings made < 12h before the visit.
        """
        ws = self._worksheet("Bookings")
        records = ws.get_all_records()
        now_dt = datetime.now(settings.tz)
        due: list[dict[str, Any]] = []

        for idx, row in enumerate(records, start=2):
            status = str(row.get("status", "")).strip().upper()
            rem_sent = str(row.get("reminder_sent", "")).strip().upper()
            start_iso = str(row.get("start_iso", "")).strip()
            created_iso = str(row.get("created_at", "")).strip()

            if status != "CONFIRMED" or rem_sent == "TRUE" or not start_iso:
                continue

            try:
                start_dt = datetime.fromisoformat(start_iso).astimezone(settings.tz)
            except ValueError:
                continue

            if created_iso:
                try:
                    created_dt = datetime.fromisoformat(created_iso).astimezone(settings.tz)
                    if (start_dt - created_dt).total_seconds() < 12 * 3600:
                        continue
                except ValueError:
                    pass

            hours_until = (start_dt - now_dt).total_seconds() / 3600.0
            if 12.0 <= hours_until <= 25.0:
                row["_row_idx"] = idx
                row["user_phone"] = _normalize_phone(str(row.get("user_phone", "")))
                due.append(row)

        return due

    def mark_reminder_sent(self, row_idx: int) -> None:
        ws = self._worksheet("Bookings")
        col_idx = self._ensure_column(ws, "reminder_sent")
        ws.update_cell(row_idx, col_idx, "TRUE")

    def get_bookings_due_for_2h_reminder(self) -> list[dict[str, Any]]:
        """
        Finds CONFIRMED bookings 30m–2h15m away where reminder_2h_sent is not TRUE.
        Skips bookings made < 2.5h before the slot so newly booked patients aren't double-pinged.
        """
        ws = self._worksheet("Bookings")
        self._ensure_column(ws, "reminder_2h_sent")
        records = ws.get_all_records()
        now_dt = datetime.now(settings.tz)
        due: list[dict[str, Any]] = []

        for idx, row in enumerate(records, start=2):
            status = str(row.get("status", "")).strip().upper()
            rem_2h_sent = str(row.get("reminder_2h_sent", "")).strip().upper()
            start_iso = str(row.get("start_iso", "")).strip()
            created_iso = str(row.get("created_at", "")).strip()

            if status != "CONFIRMED" or rem_2h_sent == "TRUE" or not start_iso:
                continue

            try:
                start_dt = datetime.fromisoformat(start_iso).astimezone(settings.tz)
            except ValueError:
                continue

            if created_iso:
                try:
                    created_dt = datetime.fromisoformat(created_iso).astimezone(settings.tz)
                    if (start_dt - created_dt).total_seconds() < 2.5 * 3600:
                        continue
                except ValueError:
                    pass

            hours_until = (start_dt - now_dt).total_seconds() / 3600.0
            if 0.5 <= hours_until <= 2.25:
                row["_row_idx"] = idx
                row["user_phone"] = _normalize_phone(str(row.get("user_phone", "")))
                due.append(row)

        return due

    def mark_2h_reminder_sent(self, row_idx: int) -> None:
        ws = self._worksheet("Bookings")
        col_idx = self._ensure_column(ws, "reminder_2h_sent")
        ws.update_cell(row_idx, col_idx, "TRUE")

    # =========================================================================
    # SINGLE-WRITER INTERNAL API (VOICE AGENT) WRITES
    # =========================================================================

    def ensure_tab(self, tab_name: str, columns: list[str]) -> gspread.Worksheet:
        """Returns the worksheet, creating the tab/headers when they don't exist.

        Existing tabs are never re-ordered or overwritten: only missing headers
        are appended to the right of Row 1.
        """
        try:
            ws = self._worksheet(tab_name)
        except gspread.WorksheetNotFound:
            ws = self.spreadsheet.add_worksheet(
                title=tab_name, rows=500, cols=max(len(columns), 8)
            )

        headers = list(ws.row_values(1) or [])
        if not headers:
            ws.append_row(list(columns), value_input_option="RAW")
            return ws

        for column in columns:
            if column not in headers:
                headers.append(column)
                self._ensure_column(ws, column)
        return ws

    def reschedule_calendar_event(
        self, event_id: str, start_iso: str, end_iso: str
    ) -> None:
        """Moves an existing calendar event; a stale/missing event never blocks."""
        if not event_id:
            return
        try:
            self.calendar.events().patch(
                calendarId=settings.GOOGLE_CALENDAR_ID,
                eventId=event_id,
                body={
                    "start": {"dateTime": start_iso, "timeZone": str(settings.tz)},
                    "end": {"dateTime": end_iso, "timeZone": str(settings.tz)},
                },
            ).execute()
        except Exception as exc:
            logger.warning(
                "Calendar event %s reschedule skipped/failed: %s", event_id, exc
            )

    def booking_id_exists(self, booking_id: str) -> bool:
        """True when the id already appears in Bookings, whatever the status."""
        target = str(booking_id or "").strip().upper()
        if not target:
            return False
        ws = self._worksheet("Bookings")
        return any(
            str(row.get("booking_id", "")).strip().upper() == target
            for row in ws.get_all_records()
        )

    def find_active_booking(
        self, *, booking_id: str, user_phone: str
    ) -> Optional[dict[str, Any]]:
        """Returns an ACTIVE (CONFIRMED) booking only when it belongs to the phone."""
        target_id = str(booking_id or "").strip().upper()
        if not target_id:
            return None
        target_phone = _safe_phone(user_phone)
        if not target_phone:
            return None

        ws = self._worksheet("Bookings")
        for idx, row in enumerate(ws.get_all_records(), start=2):
            if str(row.get("booking_id", "")).strip().upper() != target_id:
                continue
            if str(row.get("status", "")).strip().upper() != ACTIVE_STATUS:
                continue
            if _safe_phone(row.get("user_phone", "")) != target_phone:
                continue
            row["_row_idx"] = idx
            return row
        return None

    def list_upcoming_bookings(
        self, user_phone: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Every ACTIVE booking for a phone whose start is still in the IST future."""
        target_phone = _safe_phone(user_phone)
        if not target_phone:
            return []

        ws = self._worksheet("Bookings")
        now_dt = datetime.now(settings.tz)
        upcoming: list[tuple[datetime, dict[str, Any]]] = []

        for row in ws.get_all_records():
            if str(row.get("status", "")).strip().upper() != ACTIVE_STATUS:
                continue
            if _safe_phone(row.get("user_phone", "")) != target_phone:
                continue

            start_dt = _row_start_datetime(row)
            if start_dt is None or start_dt < now_dt:
                continue

            upcoming.append(
                (
                    start_dt,
                    {
                        "booking_id": str(row.get("booking_id", "")).strip(),
                        "patient_name": str(row.get("patient_name", "")).strip(),
                        "service": str(row.get("service", "")).strip(),
                        "appointment_date": str(row.get("appointment_date", "")).strip(),
                        "start_time": str(row.get("start_time", "")).strip(),
                        "end_time": str(row.get("end_time", "")).strip(),
                        "status": str(row.get("status", "")).strip(),
                    },
                )
            )

        upcoming.sort(key=lambda pair: pair[0])
        return [row for _, row in upcoming[:limit]]

    def update_booking_row(self, row_idx: int, fields: dict[str, Any]) -> None:
        """Writes only the given columns, found by header name (never by index)."""
        if not fields:
            return
        ws = self._worksheet("Bookings")
        for column, value in fields.items():
            col_idx = self._ensure_column(ws, column)
            ws.update_cell(int(row_idx), col_idx, value)

    def create_voice_booking_record(
        self,
        *,
        booking_id: str,
        user_phone: str,
        patient_name: str,
        service: str,
        appointment_date: str,
        start_time: str,
        end_time: str,
        start_iso: str,
        end_iso: str,
        calendar_event_id: str,
        notes: str = "",
    ) -> dict[str, Any]:
        """Appends a voice-agent booking, aligned to Bookings' exact Row 1 order."""
        ws = self._worksheet("Bookings")
        headers = list(ws.row_values(1) or [])
        for column in VOICE_BOOKING_COLUMNS:
            if column in headers:
                continue
            aliases = VOICE_BOOKING_COLUMN_ALIASES.get(column, ())
            if any(alias in headers for alias in aliases):
                continue
            headers.append(column)
            self._ensure_column(ws, column)

        try:
            matched = next(
                (
                    s
                    for s in self.get_clinic_services()
                    if str(s.get("service_name", "")).strip().lower()
                    == str(service).strip().lower()
                ),
                None,
            )
            fee_val = float(matched["fee"]) if matched else 500.0
        except Exception:
            fee_val = 500.0

        record = {
            "booking_id": booking_id,
            "created_at": datetime.now(settings.tz).isoformat(),
            "user_phone": _normalize_phone(user_phone),
            "patient_name": patient_name,
            "service": service,
            "appointment_date": appointment_date,
            "start_time": start_time,
            "end_time": end_time,
            "start_iso": start_iso,
            "end_iso": end_iso,
            "calendar_event_id": calendar_event_id,
            "status": ACTIVE_STATUS,
            "notes": notes,
            "reminder_sent": "FALSE",
            "followup_plan": "",
            "follow_up_after": "",
            "reminder_2h_sent": "FALSE",
            "patient_confirmed": "FALSE",
            "reminder_confirmed_at": "",
            "fee": fee_val,
            "price": fee_val,
        }
        self._append_mapped_row(ws, record)
        return record

    def append_callback(
        self,
        *,
        user_phone: str,
        patient_name: str = "",
        reason: str = "",
        preferred_time: str = "",
    ) -> dict[str, Any]:
        """Appends a reception callback request with an IST timestamp."""
        ws = self.ensure_tab(CALLBACKS_TAB, CALLBACKS_COLUMNS)
        record = {
            "callback_id": f"CB-{uuid.uuid4().hex[:6].upper()}",
            "created_at": datetime.now(settings.tz).isoformat(),
            "user_phone": _normalize_phone(user_phone),
            "patient_name": patient_name,
            "reason": reason,
            "preferred_time": preferred_time,
            "source": "voice",
            "status": CALLBACK_STATUS_PENDING,
        }
        self._append_mapped_row(ws, record)
        return record

    def record_voice_call(
        self,
        *,
        user_phone: str,
        outcome: str,
        booking_id: str = "",
        after_hours: bool = False,
        notes: str = "",
    ) -> dict[str, Any]:
        """Appends one voice-agent call event (source of Weekly Clinic Report counters)."""
        ws = self.ensure_tab(VOICE_CALLS_TAB, VOICE_CALLS_COLUMNS)
        record = {
            "call_id": f"VC-{uuid.uuid4().hex[:6].upper()}",
            "created_at": datetime.now(settings.tz).isoformat(),
            "user_phone": _normalize_phone(user_phone),
            "outcome": str(outcome).strip().upper(),
            "booking_id": booking_id,
            "after_hours": "TRUE" if after_hours else "FALSE",
            "notes": notes,
        }
        self._append_mapped_row(ws, record)
        return record

    # =========================================================================
    # PRIORITY WAITLIST MANAGEMENT
    # =========================================================================

    def add_to_waitlist(
        self,
        *,
        user_phone: str,
        patient_name: str,
        requested_date: str,
        time_preference: str = "ANY",
        service: str = "General Consultation",
        priority_score: int = 50,
    ) -> dict[str, Any]:
        ws = self._worksheet("Waitlist")
        waitlist_id = f"WL-{uuid.uuid4().hex[:6].upper()}"
        record = {
            "waitlist_id": waitlist_id,
            "created_at": datetime.now(settings.tz).isoformat(),
            "user_phone": _normalize_phone(user_phone),
            "patient_name": patient_name,
            "requested_date": requested_date,
            "time_preference": time_preference.upper(),
            "service": service,
            "priority_score": priority_score,
            "status": "WAITING",
            "offered_slot_json": "",
            "expires_at": "",
        }
        self._append_mapped_row(ws, record)
        return record

    def get_top_waitlist_candidates(
        self,
        *,
        target_date: str,
        slot_period: str,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        ws = self._worksheet("Waitlist")
        records = ws.get_all_records()
        matches: list[dict[str, Any]] = []

        try:
            target_d = date.fromisoformat(target_date.strip())
        except ValueError:
            return []

        for idx, row in enumerate(records, start=2):
            status = str(row.get("status", "")).strip().upper()
            req_date_raw = str(row.get("requested_date", "")).strip()
            pref = str(row.get("time_preference", "ANY")).strip().upper()

            if status != "WAITING" or not req_date_raw:
                continue

            parsed_req = None
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
                try:
                    parsed_req = datetime.strptime(req_date_raw, fmt).date()
                    break
                except ValueError:
                    continue

            if parsed_req != target_d:
                continue
            if pref not in ("ANY", "", slot_period.upper()):
                continue

            raw_prio = row.get("priority_score", 50)
            try:
                prio_val = int(float(str(raw_prio).strip()))
            except (ValueError, TypeError):
                prio_val = 50

            row["_row_idx"] = idx
            row["user_phone"] = _normalize_phone(str(row.get("user_phone", "")))
            row["_prio"] = prio_val
            matches.append(row)

        matches.sort(key=lambda r: (-r["_prio"], str(r.get("created_at", ""))))
        return matches[:limit]

    def update_waitlist_status(
        self,
        row_idx: int,
        *,
        status: str,
        offered_slot: Optional[dict[str, Any]] = None,
        expires_at: Optional[str] = None,
    ) -> None:
        ws = self._worksheet("Waitlist")
        headers = ws.row_values(1)

        if "status" in headers:
            ws.update_cell(row_idx, headers.index("status") + 1, status)
        if offered_slot is not None and "offered_slot_json" in headers:
            ws.update_cell(
                row_idx, headers.index("offered_slot_json") + 1, json.dumps(offered_slot)
            )
        if expires_at is not None and "expires_at" in headers:
            ws.update_cell(row_idx, headers.index("expires_at") + 1, expires_at)

    def expire_competing_waitlist_offers(
        self, *, start_iso: str, winning_row_idx: Optional[int] = None
    ) -> None:
        ws = self._worksheet("Waitlist")
        headers = ws.row_values(1)
        if "status" not in headers or "offered_slot_json" not in headers:
            return

        status_col = headers.index("status") + 1
        records = ws.get_all_records()

        for idx, row in enumerate(records, start=2):
            if winning_row_idx and idx == winning_row_idx:
                continue
            if str(row.get("status", "")).strip().upper() != "OFFERED":
                continue
            raw_json = str(row.get("offered_slot_json", "")).strip()
            if not raw_json:
                continue
            try:
                slot_data = json.loads(raw_json)
                if slot_data.get("start_iso") == start_iso:
                    ws.update_cell(idx, status_col, "EXPIRED")
            except json.JSONDecodeError:
                continue

    # =========================================================================
    # POST-CONSULTATION FOLLOW-UPS & REVIEW ROUTING
    # =========================================================================

    def create_followup_record(
        self,
        *,
        user_phone: str,
        patient_name: str,
        service: str,
        due_date: str,
        interval_days: int,
        booking_id: str = "",
    ) -> dict[str, Any]:
        ws = self._worksheet("FollowUps")
        followup_id = f"FU-{uuid.uuid4().hex[:6].upper()}"
        record = {
            "followup_id": followup_id,
            "created_at": datetime.now(settings.tz).isoformat(),
            "booking_id": booking_id,
            "user_phone": _normalize_phone(user_phone),
            "patient_name": patient_name,
            "service": service,
            "interval_days": interval_days,
            "due_date": due_date,
            "status": "PENDING",
            "feedback": "",
            "review_sent": "FALSE",
        }
        self._append_mapped_row(ws, record)
        return record

    def sync_followup_dropdowns_from_bookings(self) -> int:
        """Converts any 7D / 14D / 30D dropdown selections in Bookings into FollowUps rows."""
        ws = self._worksheet("Bookings")
        headers = ws.row_values(1)
        if "follow_up_after" not in headers:
            return 0

        fu_col = headers.index("follow_up_after") + 1
        records = ws.get_all_records()
        synced_count = 0

        for idx, row in enumerate(records, start=2):
            val = str(row.get("follow_up_after", "")).strip().upper()
            if val in ("7D", "14D", "30D"):
                days = int(val[:-1])
                base_str = str(row.get("appointment_date", "")).strip()
                try:
                    base_date = date.fromisoformat(base_str)
                except ValueError:
                    base_date = datetime.now(settings.tz).date()

                due_date = (base_date + timedelta(days=days)).isoformat()
                self.create_followup_record(
                    user_phone=str(row.get("user_phone", "")),
                    patient_name=str(row.get("patient_name", "Patient")),
                    service=str(row.get("service", "Follow-Up Consultation")),
                    due_date=due_date,
                    interval_days=days,
                    booking_id=str(row.get("booking_id", "")),
                )
                ws.update_cell(idx, fu_col, f"{val}_SYNCED")
                synced_count += 1

        return synced_count

    def get_due_followups(self) -> list[dict[str, Any]]:
        """Finds PENDING follow-ups due today or earlier (handles YYYY-MM-DD and DD/MM/YYYY)."""
        ws = self._worksheet("FollowUps")
        records = ws.get_all_records()
        today_date = datetime.now(settings.tz).date()
        due: list[dict[str, Any]] = []

        for idx, row in enumerate(records, start=2):
            status = str(row.get("status", "")).strip().upper()
            raw_due = str(row.get("due_date", "")).strip()
            if status != "PENDING" or not raw_due:
                continue

            parsed_due = None
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
                try:
                    parsed_due = datetime.strptime(raw_due, fmt).date()
                    break
                except ValueError:
                    continue

            if parsed_due and parsed_due <= today_date:
                row["_row_idx"] = idx
                row["user_phone"] = _normalize_phone(str(row.get("user_phone", "")))
                due.append(row)

        return due

    def update_followup_status(
        self,
        followup_id: str,
        *,
        status: str,
        feedback: Optional[str] = None,
        review_sent: Optional[bool] = None,
    ) -> None:
        ws = self._worksheet("FollowUps")
        headers = ws.row_values(1)
        records = ws.get_all_records()
        target = followup_id.strip().upper()

        for idx, row in enumerate(records, start=2):
            if str(row.get("followup_id", "")).strip().upper() == target:
                if "status" in headers:
                    ws.update_cell(idx, headers.index("status") + 1, status)
                if feedback is not None and "feedback" in headers:
                    ws.update_cell(idx, headers.index("feedback") + 1, feedback)
                if review_sent is not None and "review_sent" in headers:
                    ws.update_cell(
                        idx, headers.index("review_sent") + 1, "TRUE" if review_sent else "FALSE"
                    )
                return

    # =========================================================================
    # WEEKLY ROI DIGEST METRICS
    # =========================================================================

    def get_weekly_roi_metrics(self, days: int = 7) -> dict[str, Any]:
        """Aggregates 7-day booking, waitlist recovery, and follow-up stats for the ROI Digest.

        Always returns every key consumed by ``scheduler.send_weekly_roi_digest``
        with a numeric default, even when the Bookings/Waitlist or FollowUps sheet
        is empty or fails to load. A partial sheet failure only zeroes the metrics
        that depend on that sheet.
        """
        metrics: dict[str, Any] = dict(ROI_METRIC_DEFAULTS)
        cutoff_dt = datetime.now(settings.tz) - timedelta(days=days)

        try:
            services = self.get_clinic_services()
            avg_fee = (
                sum(s["fee"] for s in services) / len(services) if services else 500.0
            )
        except Exception:
            logger.warning("roi_metrics_services_failed; using default fee", exc_info=True)
            avg_fee = 500.0

        try:
            bookings_ws = self._worksheet("Bookings")
            booking_rows = bookings_ws.get_all_records()
        except Exception:
            logger.warning(
                "roi_metrics_bookings_failed; waitlist and booking metrics default to 0",
                exc_info=True,
            )
            booking_rows = []

        confirmed_count = 0
        waitlist_recovered = 0
        total_revenue = 0.0

        for row in booking_rows:
            try:
                created_raw = str(row.get("created_at", "")).strip()
                status = str(row.get("status", "")).strip().upper()
                if not created_raw or status != "CONFIRMED":
                    continue
                try:
                    created_dt = datetime.fromisoformat(created_raw).astimezone(settings.tz)
                except (TypeError, ValueError):
                    continue
                if created_dt < cutoff_dt:
                    continue

                confirmed_count += 1
                fee_raw = row.get("fee") or row.get("price") or avg_fee
                try:
                    total_revenue += float(fee_raw)
                except (TypeError, ValueError):
                    total_revenue += avg_fee
                if "waitlist" in str(row.get("notes", "")).lower():
                    waitlist_recovered += 1
            except Exception:
                logger.warning("roi_metrics_row_skipped", exc_info=True)
                continue

        try:
            fu_ws = self._worksheet("FollowUps")
            fu_rows = fu_ws.get_all_records()
        except Exception:
            logger.warning(
                "roi_metrics_followups_failed; follow-up metrics default to 0",
                exc_info=True,
            )
            fu_rows = []

        followups_sent = 0
        reviews_triggered = 0
        for row in fu_rows:
            try:
                status = str(row.get("status", "")).strip().upper()
                if status in ("SENT", "REVIEW_SENT", "BOOKING_REQUESTED"):
                    followups_sent += 1
                review_raw = str(row.get("review_sent", "")).strip().upper()
                if review_raw in ("TRUE", "1", "YES"):
                    reviews_triggered += 1
            except Exception:
                logger.warning("roi_metrics_followup_row_skipped", exc_info=True)
                continue

        metrics["confirmed_bookings"] = confirmed_count
        metrics["waitlist_recovered_count"] = waitlist_recovered
        metrics["followups_sent"] = followups_sent
        metrics["reviews_sent"] = reviews_triggered
        metrics["total_booked_value_inr"] = int(round(total_revenue))

        voice_attended = 0
        voice_bookings = 0
        after_hours_booked = 0
        try:
            voice_rows = self._worksheet(VOICE_CALLS_TAB).get_all_records()
        except Exception:
            logger.warning(
                "roi_metrics_voice_calls_failed; voice metrics default to 0",
                exc_info=True,
            )
            voice_rows = []

        for row in voice_rows:
            try:
                created_raw = str(row.get("created_at", "")).strip()
                if not created_raw:
                    continue
                try:
                    created_dt = datetime.fromisoformat(created_raw).astimezone(settings.tz)
                except (TypeError, ValueError):
                    continue
                if created_dt < cutoff_dt:
                    continue

                voice_attended += 1
                if str(row.get("outcome", "")).strip().upper() == VOICE_OUTCOME_BOOKED:
                    voice_bookings += 1
                    if str(row.get("after_hours", "")).strip().upper() in ("TRUE", "1", "YES"):
                        after_hours_booked += 1
            except Exception:
                logger.warning("roi_metrics_voice_row_skipped", exc_info=True)
                continue

        metrics["voice_ai_calls_attended"] = voice_attended
        metrics["voice_bookings_count"] = voice_bookings
        metrics["after_hours_booked_count"] = after_hours_booked

        # Backwards-compatible aliases retained for older callers/docs.
        metrics["waitlist_recovered"] = waitlist_recovered
        metrics["reviews_triggered"] = reviews_triggered
        metrics["estimated_revenue"] = round(total_revenue, 2)
        return metrics


def _worksheet(tab_name: str):
    """Module-level worksheet accessor (patchable in tests)."""
    client = GoogleWorkspaceClient()
    if hasattr(client, "_worksheet"):
        try:
            return client._worksheet(tab_name)
        except Exception:
            pass
    return client.spreadsheet.worksheet(tab_name)


def _normalize_phone(raw: str) -> str:
    digits = "".join(ch for ch in str(raw).strip() if ch.isdigit())
    if len(digits) < 8:
        raise ValueError("invalid_phone")
    if digits.startswith("0") and len(digits) == 11:
        return f"91{digits[1:]}"
    if len(digits) == 10:
        return f"91{digits}"
    return digits


def _safe_phone(raw: Any) -> str:
    """Digits for comparison; 10-digit inputs gain the `91` country code."""
    try:
        return _normalize_phone(raw)
    except ValueError:
        return "".join(ch for ch in str(raw) if ch.isdigit())


def _row_start_datetime(row: dict[str, Any]) -> Optional[datetime]:
    """Resolves a Bookings row's start in IST, preferring start_iso."""
    raw_iso = str(row.get("start_iso", "")).strip()
    if raw_iso:
        try:
            return datetime.fromisoformat(raw_iso).astimezone(settings.tz)
        except (TypeError, ValueError):
            pass

    raw_date = str(row.get("appointment_date", "")).strip()
    raw_time = str(row.get("start_time", "")).strip()
    if not raw_date or not raw_time:
        return None
    try:
        hour, minute = (int(part) for part in raw_time.split(":")[:2])
        return datetime.combine(
            date.fromisoformat(raw_date), time(hour, minute), tzinfo=settings.tz
        )
    except (TypeError, ValueError):
        return None


def _ensure_bookings_column_sync(ws: Any, header: str) -> int:
    """Returns the 1-based index of `header`, appending it to row 1 if needed."""
    headers = list(ws.row_values(1) or [])
    if header in headers:
        return headers.index(header) + 1

    new_col_idx = len(headers) + 1
    for idx, value in enumerate(headers, start=1):
        if not str(value).strip():
            new_col_idx = idx
            break

    col_count = getattr(ws, "col_count", None)
    if isinstance(col_count, int) and new_col_idx > col_count:
        ws.add_cols(1)
    ws.update_cell(1, new_col_idx, header)
    return new_col_idx


def _mark_booking_visit_confirmed_sync(booking_id: str) -> str:
    target = str(booking_id or "").strip().upper()
    if not target:
        return "not_found"

    ws = _worksheet(BOOKINGS_TAB)
    headers = list(ws.row_values(1) or [])
    if BOOKINGS_ID_COL not in headers:
        return "not_found"

    row_idx = None
    row_record: dict[str, Any] = {}
    for idx, row in enumerate(ws.get_all_records() or [], start=2):
        if str(row.get(BOOKINGS_ID_COL, "")).strip().upper() == target:
            row_idx = idx
            row_record = row
            break

    if row_idx is None:
        return "not_found"

    status = str(row_record.get(BOOKINGS_STATUS_COL, "")).strip().upper()
    if status not in ACTIVE_STATUSES:
        return "inactive"

    col_idx = _ensure_bookings_column_sync(ws, BOOKING_CONFIRMED_COL)
    patient_col_idx = _ensure_bookings_column_sync(ws, BOOKING_PATIENT_CONFIRMED_COL)
    existing = ""
    try:
        values = list(ws.row_values(row_idx) or [])
        if len(values) >= col_idx:
            existing = str(values[col_idx - 1]).strip()
    except Exception:
        cell = ws.cell(row_idx, col_idx)
        existing = str(getattr(cell, "value", "") or "").strip()

    if existing:
        return "already_confirmed"

    ws.update_cell(row_idx, col_idx, datetime.now(settings.tz).isoformat())
    ws.update_cell(row_idx, patient_col_idx, "TRUE")
    return "confirmed"


async def mark_booking_visit_confirmed(booking_id: str) -> str:
    """Records a reminder-confirmation timestamp without changing booking status."""
    return await asyncio.to_thread(_mark_booking_visit_confirmed_sync, booking_id)


def _read_clinic_kb_sync() -> List[KBEntry]:
    global _clinic_kb_cache, _kb_missing_tab_logged

    now = _cache_now()
    cached_ts, cached_entries = _clinic_kb_cache
    if cached_entries and (now - cached_ts) < _cache_ttl():
        return list(cached_entries)

    try:
        ws = _worksheet(CLINIC_KB_TAB)
    except gspread.WorksheetNotFound:
        if not _kb_missing_tab_logged:
            logger.warning("Clinic_KB tab is missing; returning an empty knowledge base.")
            _kb_missing_tab_logged = True
        return []
    except Exception as exc:
        logger.warning("Failed to read Clinic_KB tab: %s", exc)
        return list(cached_entries)

    try:
        records = ws.get_all_records()
    except Exception as exc:
        logger.warning("Failed to read Clinic_KB records: %s", exc)
        return list(cached_entries)

    entries: List[KBEntry] = []
    for row in records or []:
        topic = str(row.get("topic", "")).strip()
        if not topic:
            continue
        active_raw = str(row.get("active", "")).strip().lower()
        if active_raw not in {"true", "yes", "y", "1", "✓"}:
            continue
        entries.append(
            KBEntry(
                category=str(row.get("category", "")).strip(),
                topic=topic,
                details=str(row.get("details", "")).strip(),
                price_range=str(row.get("price_range", "")).strip(),
                downtime=str(row.get("downtime", "")).strip(),
            )
        )

    _clinic_kb_cache = (now, entries)
    return list(entries)


def _upsert_lead_sync(
    phone: str,
    whatsapp_name: str = "",
    concern_summary: str = "",
    suggested_service: str = "",
    language: str = "",
    status: str = "New Enquiry",
    *,
    concern_mode: str = "replace",
) -> str:
    if concern_mode not in ("replace", "append"):
        raise ValueError("invalid_concern_mode")
    if status not in LEAD_STATUSES:
        raise ValueError("invalid_status")

    normalized_phone = _normalize_phone(phone)
    ws = _worksheet(LEADS_TAB)
    now_iso = datetime.now(settings.tz).isoformat()

    with _LEADS_LOCK:
        col_values = ws.col_values(1)
        row_idx = None
        for index, value in enumerate(col_values):
            if index == 0 or not str(value).strip():
                continue
            try:
                if _normalize_phone(value) == normalized_phone:
                    row_idx = index + 1
                    break
            except ValueError:
                continue

        if row_idx is None:
            row = [
                normalized_phone,
                whatsapp_name,
                concern_summary,
                suggested_service,
                language,
                status,
                now_iso,
            ]
            ws.append_row(row, value_input_option="RAW")
            return "inserted"

        current = ws.row_values(row_idx)
        if not isinstance(current, list):
            records = ws.get_all_records()
            if isinstance(records, list) and 0 <= row_idx - 2 < len(records):
                record = records[row_idx - 2]
                current = [record.get(col, "") for col in LEADS_COLUMNS]
            else:
                current = []
        if len(current) < len(LEADS_COLUMNS):
            current = current + [""] * (len(LEADS_COLUMNS) - len(current))

        merged = list(current)
        merged[0] = normalized_phone
        for offset, new_value in (
            (1, whatsapp_name),
            (3, suggested_service),
            (4, language),
        ):
            if str(new_value).strip():
                merged[offset] = new_value

        note = str(concern_summary or "").strip()
        if concern_mode == "append":
            existing_concern = str(merged[2] or "").strip()
            if note:
                if not existing_concern:
                    merged[2] = note
                elif not existing_concern.endswith(note):
                    merged[2] = (existing_concern + " | " + note)[-250:]
        elif str(concern_summary).strip():
            merged[2] = concern_summary

        old_status = str(current[5]).strip() if len(current) > 5 else ""
        if LEAD_STATUS_RANK.get(old_status, 0) > LEAD_STATUS_RANK.get(status, 0):
            merged[5] = old_status
        else:
            merged[5] = status

        merged[6] = now_iso
        if len(merged) < len(LEADS_COLUMNS):
            merged = merged + [""] * (len(LEADS_COLUMNS) - len(merged))

        ws.update(
            f"A{row_idx}:G{row_idx}",
            [merged[: len(LEADS_COLUMNS)]],
            value_input_option="RAW",
        )
        return "updated"


def _ensure_tabs_sync() -> None:
    client = GoogleWorkspaceClient()
    for tab_name, columns in (
        (CLINIC_KB_TAB, CLINIC_KB_COLUMNS),
        (LEADS_TAB, LEADS_COLUMNS),
    ):
        try:
            ws = _worksheet(tab_name)
        except gspread.WorksheetNotFound:
            ws = client.spreadsheet.add_worksheet(
                title=tab_name, rows=200, cols=len(columns)
            )

        try:
            existing_headers = ws.row_values(1)
        except Exception:
            existing_headers = []

        if not existing_headers:
            ws.append_row(columns, value_input_option="RAW")


async def get_clinic_kb() -> List[KBEntry]:
    return await asyncio.to_thread(_read_clinic_kb_sync)


async def upsert_lead(
    phone: str,
    whatsapp_name: str = "",
    concern_summary: str = "",
    suggested_service: str = "",
    language: str = "",
    status: str = "New Enquiry",
    *,
    concern_mode: str = "replace",
) -> None:
    if concern_mode not in ("replace", "append"):
        raise ValueError("invalid_concern_mode")
    if status not in LEAD_STATUSES:
        raise ValueError("invalid_status")
    await asyncio.to_thread(
        _upsert_lead_sync,
        phone,
        whatsapp_name,
        concern_summary,
        suggested_service,
        language,
        status,
        concern_mode=concern_mode,
    )


async def mark_lead_booked(phone: str) -> None:
    await upsert_lead(phone, status="Booked")


async def ensure_kb_and_leads_tabs() -> None:
    await asyncio.to_thread(_ensure_tabs_sync)