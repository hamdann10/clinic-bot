import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

from config import get_settings

settings = get_settings()


def _resolve_db_path(raw_path: str) -> Path:
    """Resolves SESSION_DB_PATH, keeping legacy relative paths next to this module."""
    path = Path(str(raw_path or "clinic_sessions.db")).expanduser()
    if not path.is_absolute():
        return Path(__file__).parent / path
    return path


DB_PATH = _resolve_db_path(settings.SESSION_DB_PATH)

AI_HISTORY_MAX_MESSAGES = 6
AI_HISTORY_MAX_CONTENT_CHARS = 500

AI_HISTORY_RETENTION_DAYS = 30
PROCESSED_MESSAGE_RETENTION_DAYS = 7
PROCESSED_MESSAGE_MAX_ID_CHARS = 512

NUDGE_DEFAULT_DELAY_MINUTES = 15
NUDGE_MAX_AGE_HOURS = 23
NUDGE_EPOCH_SENTINEL = "1970-01-01T00:00:00"
NUDGE_LANGUAGES = ("en", "ml", "manglish")

TREATMENT_CONTEXT_TTL_HOURS = 48


@dataclass(frozen=True)
class NudgeCandidate:
    phone: str
    whatsapp_name: str
    language: str
    concern_summary: str
    last_enquiry_at: str


@dataclass(frozen=True)
class TreatmentContext:
    service_id: str
    service_name: str
    updated_at: str


class LocalSessionStore:
    """Fast local SQLite store for patient conversation state and message deduplication."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    user_phone TEXT PRIMARY KEY,
                    patient_name TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'IDLE',
                    pending_date TEXT NOT NULL DEFAULT '',
                    pending_time_pref TEXT NOT NULL DEFAULT 'ANY',
                    pending_service TEXT NOT NULL DEFAULT 'General Consultation',
                    pending_duration_mins INTEGER NOT NULL DEFAULT 30,
                    reschedule_booking_id TEXT NOT NULL DEFAULT '',
                    offered_slots_json TEXT NOT NULL DEFAULT '[]',
                    last_message_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
            if "pending_duration_mins" not in cols:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN pending_duration_mins INTEGER NOT NULL DEFAULT 30"
                )
            if "reschedule_booking_id" not in cols:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN reschedule_booking_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS missed_calls (
                    caller_phone TEXT PRIMARY KEY,
                    last_alert_at TEXT NOT NULL,
                    total_calls INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_history (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone      TEXT    NOT NULL,
                    role       TEXT    NOT NULL CHECK (role IN ('user','assistant')),
                    content    TEXT    NOT NULL,
                    created_at TEXT    NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ai_history_phone_id
                ON ai_history (phone, id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS enquiry_nudges (
                    phone            TEXT PRIMARY KEY,
                    whatsapp_name    TEXT NOT NULL DEFAULT '',
                    language         TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en','ml','manglish')),
                    concern_summary TEXT NOT NULL DEFAULT '',
                    last_enquiry_at TEXT NOT NULL,
                    nudge_sent_at   TEXT,
                    suppressed      INTEGER NOT NULL DEFAULT 0 CHECK (suppressed IN (0,1))
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_enquiry_nudges_due
                ON enquiry_nudges (suppressed, nudge_sent_at, last_enquiry_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS treatment_context (
                    phone        TEXT PRIMARY KEY,
                    service_id   TEXT NOT NULL,
                    service_name TEXT NOT NULL,
                    updated_at   TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    wamid   TEXT PRIMARY KEY,
                    seen_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_processed_messages_seen_at
                ON processed_messages (seen_at)
                """
            )
            conn.commit()

    def _now_iso(self) -> str:
        return datetime.now(settings.tz).isoformat()

    def get_session(self, user_phone: str) -> dict[str, Any]:
        clean_phone = user_phone.strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE user_phone = ?", (clean_phone,)
            ).fetchone()

            if row:
                try:
                    offered_slots = json.loads(row["offered_slots_json"] or "[]")
                except json.JSONDecodeError:
                    offered_slots = []

                return {
                    "user_phone": row["user_phone"],
                    "patient_name": row["patient_name"],
                    "state": row["state"] or "IDLE",
                    "pending_date": row["pending_date"],
                    "pending_time_pref": row["pending_time_pref"] or "ANY",
                    "pending_service": row["pending_service"] or "General Consultation",
                    "pending_duration_mins": int(row["pending_duration_mins"] or 30),
                    "reschedule_booking_id": row["reschedule_booking_id"] or "",
                    "offered_slots": offered_slots,
                    "last_message_id": row["last_message_id"],
                    "updated_at": row["updated_at"],
                }

            now_iso = self._now_iso()
            conn.execute(
                """
                INSERT INTO sessions (
                    user_phone, patient_name, state, pending_date,
                    pending_time_pref, pending_service, pending_duration_mins,
                    reschedule_booking_id, offered_slots_json, last_message_id, updated_at
                ) VALUES (?, '', 'IDLE', '', 'ANY', 'General Consultation', 30, '', '[]', '', ?)
                """,
                (clean_phone, now_iso),
            )
            conn.commit()

        return {
            "user_phone": clean_phone,
            "patient_name": "",
            "state": "IDLE",
            "pending_date": "",
            "pending_time_pref": "ANY",
            "pending_service": "General Consultation",
            "pending_duration_mins": 30,
            "reschedule_booking_id": "",
            "offered_slots": [],
            "last_message_id": "",
            "updated_at": now_iso,
        }

    def update_session(
        self,
        user_phone: str,
        *,
        patient_name: Optional[str] = None,
        state: Optional[str] = None,
        pending_date: Optional[str] = None,
        pending_time_pref: Optional[str] = None,
        pending_service: Optional[str] = None,
        pending_duration_mins: Optional[int] = None,
        reschedule_booking_id: Optional[str] = None,
        offered_slots: Optional[list[dict[str, Any]]] = None,
        last_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        current = self.get_session(user_phone)
        updated = {
            "user_phone": current["user_phone"],
            "patient_name": patient_name if patient_name is not None else current["patient_name"],
            "state": state if state is not None else current["state"],
            "pending_date": pending_date if pending_date is not None else current["pending_date"],
            "pending_time_pref": pending_time_pref if pending_time_pref is not None else current["pending_time_pref"],
            "pending_service": pending_service if pending_service is not None else current["pending_service"],
            "pending_duration_mins": (
                pending_duration_mins
                if pending_duration_mins is not None
                else current["pending_duration_mins"]
            ),
            "reschedule_booking_id": (
                reschedule_booking_id
                if reschedule_booking_id is not None
                else current["reschedule_booking_id"]
            ),
            "offered_slots": offered_slots if offered_slots is not None else current["offered_slots"],
            "last_message_id": last_message_id if last_message_id is not None else current["last_message_id"],
            "updated_at": self._now_iso(),
        }

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET patient_name = ?,
                    state = ?,
                    pending_date = ?,
                    pending_time_pref = ?,
                    pending_service = ?,
                    pending_duration_mins = ?,
                    reschedule_booking_id = ?,
                    offered_slots_json = ?,
                    last_message_id = ?,
                    updated_at = ?
                WHERE user_phone = ?
                """,
                (
                    updated["patient_name"],
                    updated["state"],
                    updated["pending_date"],
                    updated["pending_time_pref"],
                    updated["pending_service"],
                    updated["pending_duration_mins"],
                    updated["reschedule_booking_id"],
                    json.dumps(updated["offered_slots"]),
                    updated["last_message_id"],
                    updated["updated_at"],
                    updated["user_phone"],
                ),
            )
            conn.commit()
        return updated

    def reset_session(self, user_phone: str, last_message_id: Optional[str] = None) -> None:
        self.update_session(
            user_phone,
            state="IDLE",
            pending_date="",
            pending_time_pref="ANY",
            pending_service="General Consultation",
            pending_duration_mins=30,
            reschedule_booking_id="",
            offered_slots=[],
            last_message_id=last_message_id,
        )

    def append_ai_turn(self, phone: str, role: str, content: str) -> None:
        if role not in {"user", "assistant"}:
            raise ValueError("invalid_role")

        clean_phone = str(phone).strip()
        clean_content = str(content).strip()[:AI_HISTORY_MAX_CONTENT_CHARS]
        if not clean_content:
            return

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ai_history (phone, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (clean_phone, role, clean_content, self._now_iso()),
            )
            conn.execute(
                """
                DELETE FROM ai_history
                WHERE phone = ? AND id NOT IN (
                    SELECT id FROM ai_history
                    WHERE phone = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                """,
                (clean_phone, clean_phone, AI_HISTORY_MAX_MESSAGES),
            )
            conn.commit()

    def get_ai_history(
        self, phone: str, limit: int = AI_HISTORY_MAX_MESSAGES
    ) -> list[dict[str, str]]:
        clean_phone = str(phone).strip()
        safe_limit = max(0, min(int(limit), AI_HISTORY_MAX_MESSAGES))
        if safe_limit == 0:
            return []

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content
                    FROM ai_history
                    WHERE phone = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (clean_phone, safe_limit),
            ).fetchall()

        return [{"role": row["role"], "content": row["content"]} for row in rows]

    def reset_ai_history(self, phone: str) -> None:
        clean_phone = str(phone).strip()
        with self._connect() as conn:
            conn.execute("DELETE FROM ai_history WHERE phone = ?", (clean_phone,))
            conn.commit()

    def purge_old_ai_history(self, days: int = AI_HISTORY_RETENTION_DAYS) -> int:
        """Deletes AI conversation rows older than `days` and returns the row count.

        `created_at` is written by `_now_iso()` in the clinic timezone, so the
        ISO-string comparison is valid while `settings.tz` stays unchanged.
        """
        safe_days = int(days)
        if safe_days < 1:
            raise ValueError("invalid_days")

        cutoff_iso = (
            datetime.now(settings.tz) - timedelta(days=safe_days)
        ).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM ai_history WHERE created_at < ?", (cutoff_iso,)
            )
            conn.commit()
        return int(cursor.rowcount or 0)

    def is_duplicate_message(self, wamid: Optional[str]) -> bool:
        """Atomically records a WhatsApp message id.

        Returns True when the id was already seen (Meta webhook retry).
        Returns False for empty ids, which are never recorded.
        """
        clean_wamid = str(wamid or "").strip()[:PROCESSED_MESSAGE_MAX_ID_CHARS]
        if not clean_wamid:
            return False

        now_dt = datetime.now(settings.tz)
        cutoff_iso = (
            now_dt - timedelta(days=PROCESSED_MESSAGE_RETENTION_DAYS)
        ).isoformat()

        with self._connect() as conn:
            conn.execute(
                "DELETE FROM processed_messages WHERE seen_at < ?", (cutoff_iso,)
            )
            cursor = conn.execute(
                "INSERT OR IGNORE INTO processed_messages (wamid, seen_at) VALUES (?, ?)",
                (clean_wamid, now_dt.isoformat()),
            )
            conn.commit()

        return cursor.rowcount == 0

    @staticmethod
    def _nudge_clean_phone(phone: str) -> str:
        digits = re.sub(r"\D", "", str(phone))
        if not digits:
            raise ValueError("invalid_phone")
        return digits

    @staticmethod
    def _nudge_now_dt(now: Optional[datetime] = None) -> datetime:
        value = now if now is not None else datetime.now(timezone.utc)
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    @staticmethod
    def _nudge_now_iso(now: Optional[datetime] = None) -> str:
        return LocalSessionStore._nudge_now_dt(now).strftime("%Y-%m-%dT%H:%M:%S")

    def record_enquiry_activity(
        self,
        phone: str,
        whatsapp_name: str,
        language: str,
        concern_summary: str,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        clean_phone = self._nudge_clean_phone(phone)
        if language not in NUDGE_LANGUAGES:
            raise ValueError("invalid_language")
        clean_name = str(whatsapp_name or "")[:80]
        clean_concern = str(concern_summary or "")[:120]
        now_iso = self._nudge_now_iso(now)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO enquiry_nudges (
                    phone, whatsapp_name, language, concern_summary,
                    last_enquiry_at, nudge_sent_at, suppressed
                ) VALUES (?, ?, ?, ?, ?, NULL, 0)
                ON CONFLICT(phone) DO UPDATE SET
                    whatsapp_name   = CASE WHEN excluded.whatsapp_name   <> '' THEN excluded.whatsapp_name   ELSE enquiry_nudges.whatsapp_name   END,
                    language        = excluded.language,
                    concern_summary = CASE WHEN excluded.concern_summary <> '' THEN excluded.concern_summary ELSE enquiry_nudges.concern_summary END,
                    last_enquiry_at = excluded.last_enquiry_at,
                    nudge_sent_at   = NULL
                """,
                (clean_phone, clean_name, language, clean_concern, now_iso),
            )
            conn.commit()

    def suppress_nudge(self, phone: str) -> None:
        clean_phone = self._nudge_clean_phone(phone)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO enquiry_nudges (
                    phone, whatsapp_name, language, concern_summary,
                    last_enquiry_at, nudge_sent_at, suppressed
                ) VALUES (?, '', 'en', '', ?, NULL, 1)
                ON CONFLICT(phone) DO UPDATE SET suppressed = 1
                """,
                (clean_phone, NUDGE_EPOCH_SENTINEL),
            )
            conn.commit()

    def get_due_enquiry_nudges(
        self,
        delay_minutes: int = 15,
        max_age_hours: int = 23,
        *,
        now: Optional[datetime] = None,
        limit: int = 50,
    ) -> List[NudgeCandidate]:
        if delay_minutes < 1 or max_age_hours < 1:
            raise ValueError("invalid_window")
        now_dt = self._nudge_now_dt(now)
        cutoff_due = (now_dt - timedelta(minutes=delay_minutes)).strftime("%Y-%m-%dT%H:%M:%S")
        cutoff_age = (now_dt - timedelta(hours=max_age_hours)).strftime("%Y-%m-%dT%H:%M:%S")

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT phone, whatsapp_name, language, concern_summary, last_enquiry_at
                FROM enquiry_nudges
                WHERE suppressed = 0 AND nudge_sent_at IS NULL AND last_enquiry_at <= ? AND last_enquiry_at > ?
                ORDER BY last_enquiry_at ASC
                LIMIT ?
                """,
                (cutoff_due, cutoff_age, limit),
            ).fetchall()

        return [
            NudgeCandidate(
                phone=row["phone"],
                whatsapp_name=row["whatsapp_name"] or "",
                language=row["language"] or "en",
                concern_summary=row["concern_summary"] or "",
                last_enquiry_at=row["last_enquiry_at"],
            )
            for row in rows
        ]

    def mark_nudge_sent(self, phone: str, *, now: Optional[datetime] = None) -> bool:
        clean_phone = self._nudge_clean_phone(phone)
        now_iso = self._nudge_now_iso(now)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE enquiry_nudges
                SET nudge_sent_at = ?
                WHERE phone = ? AND nudge_sent_at IS NULL AND suppressed = 0
                """,
                (now_iso, clean_phone),
            )
            conn.commit()
        return cursor.rowcount == 1

    def get_enquiry_language(self, phone: str) -> str:
        clean_phone = self._nudge_clean_phone(phone)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT language FROM enquiry_nudges WHERE phone = ?",
                (clean_phone,),
            ).fetchone()
        if row is None:
            return "en"
        return str(row["language"] or "en")

    def set_treatment_context(
        self,
        phone: str,
        service_id: str,
        service_name: str,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        clean_phone = self._nudge_clean_phone(phone)
        clean_id = str(service_id or "").strip()
        clean_name = str(service_name or "").strip()[:80]
        if not clean_id or not clean_name:
            raise ValueError("invalid_service")
        now_iso = self._nudge_now_iso(now)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO treatment_context (phone, service_id, service_name, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    service_id   = excluded.service_id,
                    service_name = excluded.service_name,
                    updated_at   = excluded.updated_at
                """,
                (clean_phone, clean_id, clean_name, now_iso),
            )
            conn.commit()

    def get_treatment_context(
        self, phone: str, *, now: Optional[datetime] = None
    ) -> Optional[TreatmentContext]:
        clean_phone = self._nudge_clean_phone(phone)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT service_id, service_name, updated_at
                FROM treatment_context
                WHERE phone = ?
                """,
                (clean_phone,),
            ).fetchone()
        if row is None:
            return None

        cutoff_iso = (
            self._nudge_now_dt(now) - timedelta(hours=TREATMENT_CONTEXT_TTL_HOURS)
        ).strftime("%Y-%m-%dT%H:%M:%S")
        if str(row["updated_at"] or "") <= cutoff_iso:
            return None
        return TreatmentContext(
            service_id=str(row["service_id"]),
            service_name=str(row["service_name"]),
            updated_at=str(row["updated_at"]),
        )

    def clear_treatment_context(self, phone: str) -> None:
        clean_phone = self._nudge_clean_phone(phone)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM treatment_context WHERE phone = ?", (clean_phone,)
            )
            conn.commit()

    def check_and_record_missed_call(
        self, caller_phone: str, cooldown_minutes: int = 60
    ) -> dict[str, Any]:
        clean_phone = caller_phone.strip().lstrip("+")
        if clean_phone.startswith("0") and len(clean_phone) == 11:
            clean_phone = f"91{clean_phone[1:]}"
        elif len(clean_phone) == 10:
            clean_phone = f"91{clean_phone}"

        now_dt = datetime.now(settings.tz)
        now_iso = now_dt.isoformat()

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM missed_calls WHERE caller_phone = ?", (clean_phone,)
            ).fetchone()

            if not row:
                conn.execute(
                    "INSERT INTO missed_calls (caller_phone, last_alert_at, total_calls) VALUES (?, ?, 1)",
                    (clean_phone, now_iso),
                )
                conn.commit()
                return {"should_send": True, "clean_phone": clean_phone, "reason": "first_call"}

            total_calls = int(row["total_calls"] or 1) + 1
            try:
                last_dt = datetime.fromisoformat(row["last_alert_at"]).astimezone(settings.tz)
                elapsed_mins = (now_dt - last_dt).total_seconds() / 60.0
            except ValueError:
                elapsed_mins = float(cooldown_minutes + 1)

            if elapsed_mins < cooldown_minutes:
                conn.execute(
                    "UPDATE missed_calls SET total_calls = ? WHERE caller_phone = ?",
                    (total_calls, clean_phone),
                )
                conn.commit()
                return {
                    "should_send": False,
                    "clean_phone": clean_phone,
                    "reason": f"cooldown_active ({int(cooldown_minutes - elapsed_mins)}m left)",
                }

            conn.execute(
                "UPDATE missed_calls SET last_alert_at = ?, total_calls = ? WHERE caller_phone = ?",
                (now_iso, total_calls, clean_phone),
            )
            conn.commit()
            return {"should_send": True, "clean_phone": clean_phone, "reason": "cooldown_elapsed"}

    def get_weekly_missed_call_stats(self, days: int = 7) -> dict[str, int]:
        cutoff_iso = (datetime.now(settings.tz) - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT total_calls FROM missed_calls WHERE last_alert_at >= ?",
                (cutoff_iso,),
            ).fetchall()
        unique_callers = len(rows)
        total_calls = sum(int(r["total_calls"] or 1) for r in rows)
        return {"unique_callers": unique_callers, "total_calls": total_calls}


_default_store: Optional[LocalSessionStore] = None
_default_store_path: Optional[Path] = None


def _get_default_store() -> LocalSessionStore:
    global _default_store, _default_store_path

    current_path = Path(DB_PATH)
    if _default_store is None or _default_store_path != current_path:
        _default_store = LocalSessionStore(current_path)
        _default_store_path = current_path
    return _default_store


def append_ai_turn(phone: str, role: str, content: str) -> None:
    _get_default_store().append_ai_turn(phone, role, content)


def get_ai_history(
    phone: str, limit: int = AI_HISTORY_MAX_MESSAGES
) -> list[dict[str, str]]:
    return _get_default_store().get_ai_history(phone, limit)


def reset_ai_history(phone: str) -> None:
    _get_default_store().reset_ai_history(phone)


def purge_old_ai_history(days: int = AI_HISTORY_RETENTION_DAYS) -> int:
    return _get_default_store().purge_old_ai_history(days)


def is_duplicate_message(wamid: Optional[str]) -> bool:
    return _get_default_store().is_duplicate_message(wamid)


def record_enquiry_activity(
    phone: str,
    whatsapp_name: str,
    language: str,
    concern_summary: str,
    *,
    now: Optional[datetime] = None,
) -> None:
    _get_default_store().record_enquiry_activity(phone, whatsapp_name, language, concern_summary, now=now)


def suppress_nudge(phone: str) -> None:
    _get_default_store().suppress_nudge(phone)


def get_due_enquiry_nudges(
    delay_minutes: int = 15,
    max_age_hours: int = 23,
    *,
    now: Optional[datetime] = None,
    limit: int = 50,
) -> List[NudgeCandidate]:
    return _get_default_store().get_due_enquiry_nudges(delay_minutes, max_age_hours, now=now, limit=limit)


def mark_nudge_sent(phone: str, *, now: Optional[datetime] = None) -> bool:
    return _get_default_store().mark_nudge_sent(phone, now=now)


def get_enquiry_language(phone: str) -> str:
    return _get_default_store().get_enquiry_language(phone)


def set_treatment_context(
    phone: str,
    service_id: str,
    service_name: str,
    *,
    now: Optional[datetime] = None,
) -> None:
    _get_default_store().set_treatment_context(
        phone, service_id, service_name, now=now
    )


def get_treatment_context(
    phone: str, *, now: Optional[datetime] = None
) -> Optional[TreatmentContext]:
    return _get_default_store().get_treatment_context(phone, now=now)


def clear_treatment_context(phone: str) -> None:
    _get_default_store().clear_treatment_context(phone)
