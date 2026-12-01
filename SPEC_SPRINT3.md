# Feature Specification: WhatsApp Clinic Bot — Sprint 3 (UX Polish & Conversion Psychology, Milestones 1–3)

> **Executor directives (read first, apply to every step)**
> - Root directory = the existing bot repo root at `v1.3-prod-hardened` (**192+ passing tests**). Shell = **PowerShell** on Windows 11. Python = `venv\Scripts\python.exe` (always `venv\Scripts\python.exe -m ...`). Use `curl.exe`, not the PowerShell alias. If the repo is under git, first run `git switch -c sprint3-ux`.
> - **Runtime is Python 3.9+.** Every NEW module starts with `from __future__ import annotations`. Pydantic v2 models use `Optional[X]` / `List[X]` / `Dict[K, V]` (never `X | None`). No `match`, no `asyncio.TaskGroup`. No naive `datetime.now()`: use the repo's clinic-timezone clock helper (`SYMBOLS: CLINIC_NOW_FN`).
> - Before writing code against **gspread, pydantic-settings, FastAPI, httpx, sqlite3, pytest-asyncio**, query the **`context7` MCP** for current syntax. `playwright` MCP is **not used** in this sprint.
> - Do steps in order. Do not start step N+1 until step N's verification meets its pass criteria. If a verification fails, fix only the files listed in that step.
> - `SYMBOLS.md` (from Sprints 1–2) is the symbol map. Step 1.1 appends a **"Sprint 3"** section. After Step 1.1, never guess an existing name; read it from `SYMBOLS.md`.
> - **No refactors.** Lines outside the edits named in §2 stay byte-identical. The server stays `uvicorn --workers 1`; the in-memory state introduced here is valid only because of that (it is already an invariant of the Sprint 1 rate limiter).
> - **Existing tests:** any pre-existing test that must change because behaviour intentionally changed (e.g. the greeting buttons, the `express_book` screen, `choose_buttons`) is edited minimally, and each edit is logged as one row in `SPRINT3_TEST_CHANGES.md` (`| test id | old assertion | new assertion | justification |`). Silently deleting or weakening a test is a failure. `tests/conftest.py` autouse-fixture edits and the two scaffold `.md` files do not count toward the 3-file-per-step limit.
> - Test totals are **lower bounds** (`≥`) and cumulative on the 192 baseline.

---

## 1. Objective & Scope

- **Goal:** Make the patient journey feel like a confident concierge. A fresh booking ends on a clean "boarding pass" card with no cancel prompts. 24-hour reminders become 3-button messages (`Confirm Visit` / `Reschedule` / `Cancel`). A human is offered (`Request Callback`) only at earned boundaries. Tapping `Book Consultation` shows one express screen with the earliest real slot and a 1-tap booking button, and it carries the treatment the patient was already discussing. Voice notes, photos, videos and documents are captured as Leads with a warm, language-aware reply instead of being silently dropped.

- **Chosen Stack & Rationale (no new runtime dependencies):** existing Python 3.9+, FastAPI 0.115, Pydantic v2 + `pydantic-settings`, `httpx`, `gspread`, SQLite (WAL, `busy_timeout=5000`). New modules: `ux_copy.py` (all shared copy, titles, formatting; pure functions), `express_booking.py` (earliest-slot search + express screen + the `Other Date & Time` seam), `media_intake.py` (non-text capture). Reply buttons are always sent through the Sprint 1 `whatsapp_client.send_ai_buttons` (already validates ≤3 buttons, titles ≤20, body ≤1024).

- **Decisions made (change here before building if you disagree):**
  1. **Config fields move up to Step 1.1.** The Turn-1 greeting in Milestone 1 needs the clinic name, so `CLINIC_DISPLAY_NAME`, `CLINIC_HELPLINE`, `CLINIC_MAPS_URL` are added in Step 1.1. Replacing every hardcoded placeholder stays in Milestone 2 (Step 2.5), as you specified.
  2. **Config defaults are safe, not fake.** Blank helpline ⇒ the `Need help?` footer line is omitted entirely; blank maps URL ⇒ generated from the display name if one is configured, else omitted; blank name ⇒ `our clinic`. No placeholder number or URL ever reaches a patient. `Calendar_Settings` overrides are deferred (env only), because its row layout is unknown to this spec.
  3. **Confirm Visit writes a NEW `Bookings` column** (`reminder_confirmed_at`, appended at the end, found by header name) and does not touch the `status` column. Your sprint-2 metric `confirmed_bookings` shows `Confirmed` already means "booked", so overwriting status would corrupt it.
  4. **Reminder `Reschedule` and `Cancel` reuse the EXISTING button ids** (`SYMBOLS: RESCHED_BTN_PREFIX`, `cancel_<id>`), so they hit the identical handlers, any confirmation step, and the waitlist recovery loop with zero new logic. Only `rem_confirm_<booking_id>` is a new id.
  5. **Handoff turns keep the Sprint 1 auto-alert** (a clinical/angry/"human please" user must never be lost because they didn't tap) and now also show a `Request Callback` button, so the user gets explicit control and a confirmation. A callback alert for the same phone within 10 minutes is de-duplicated, so reception isn't pinged twice.
  6. **The express `Book <time>` button reuses the existing `slot_<…>` id format**, so the existing booking handler (conflict checks, waitlist, confirmation card) does the booking. The express screen registers its offered slot exactly as the existing slot list does, so the tap is never "stale".
  7. **`Change Treatment` → treatment list → existing `svc_<id>` flow** (the existing next step, date picking). Returning to the express screen after a treatment change is a follow-up.
  8. **Typed-update safety net:** the new footer line invites patients to "message us to update your visit", so a narrow deterministic matcher (`matches_update_intent`) routes phrases like "change my appointment" to the existing reschedule flow for patients who have an active booking. Otherwise those messages would fall through to the AI.
  9. **Media captions are checked for emergency keywords** before the media reply, so "bleeding after surgery" + a photo is never answered with a generic bubble.
  10. **Media also records enquiry activity**, so the Sprint 2 abandoned-lead nudge applies to someone who sent a photo and went silent.
  11. **Booking-flow bubbles stay English-only** (as today). Only the media reply (and the existing nudge) mirrors `en` / `manglish` / `ml`.

- **Out of Scope (must NOT build):**
  - The WhatsApp Flow (`CalendarPicker`, `data_exchange`, `WHATSAPP_FLOW_ID`): only the seam function exists (§2.4). No flag is added.
  - Downloading, storing, transcribing, or viewing media (no Graph media fetch). `sticker`, `location`, `contacts`, `reaction` types remain dropped as today.
  - Returning to the express screen after `Change Treatment`; quiet hours; per-language booking-flow copy; `Calendar_Settings`-driven clinic profile.
  - Any change to emergency keyword logic, doctor `#` commands, HMAC verification, `wamid` dedup, or the Sprint 1/2 Groq contract (the prompt text changes only as listed in §2.5).
  - Refactoring `booking_engine.py` structure.

---

## 2. File Manifest & Exact Interfaces

### 2.0 UX state transitions and button/copy table

```
FIRST CONTACT / default fallback (also when AI fails)
  Greeting  [Book Consultation | See Treatments]          (2 buttons, no helpline, no reception)
     |-- Book Consultation (express_book) --> EXPRESS SCREEN
     |-- See Treatments    (ai_services)  --> treatment list --> svc_<id> --> existing date picker

FREE TEXT --> AI reply
  routine enquiry, no treatment named  [Book Consultation | See Treatments]
  routine enquiry, treatment named     [Book Consultation]
  out_of_scope                         [See Treatments | Book Consultation]
  handoff_human / human_handoff        [Request Callback | Book Consultation]   (+auto lead/alert)
  AI rate-limit fallback (once/hour)   [Request Callback | Book Consultation]

EXPRESS SCREEN (service = treatment context, else General Consultation)
  [Book <time>]       --> slot_<…> --> existing booking handler --> BOARDING PASS (no buttons)
  [Other Date & Time] (exp_other)     --> express_booking.open_other_date_time()   <-- M4 FLOW SEAM
                                          --> existing Pick Date -> Choose Time lists (decluttered)
  [Change Treatment]  (exp_treatment) --> treatment list --> svc_<id> --> existing date picker
  (no slot within 14 days)            --> existing "no slots"/waitlist path (not the stale message)

BOARDING PASS (fresh confirmation)   text only: details + helpline footer + "Plans change? ..." line
  typed cancel / reschedule / update-intent --> existing cancel / reschedule flows (unchanged)

24h REMINDER  [Confirm Visit | Reschedule | Cancel]
  rem_confirm_<id> --> Bookings.reminder_confirmed_at + warm reply
  resched id       --> existing reschedule flow     cancel_<id> --> existing cancel flow + waitlist recovery

NUDGE (Sprint 2, unchanged)  [Book Consultation | Request Callback | Not Now]
EMERGENCY (existing text)    + [Request Callback]
MEDIA (audio/image/video/document) --> Lead + soft handoff [Request Callback | Book Consultation]
```

| Surface | Button title | Chars | Button id |
|---|---|---|---|
| Greeting, AI routine, AI out_of_scope, handoff, rate-limit, nudge, media | `Book Consultation` | 17 | `express_book` (nudge: `nudge_book`) |
| Greeting, AI routine (no treatment), AI out_of_scope | `See Treatments` | 14 | `ai_services` |
| AI handoff, rate-limit, emergency, media | `Request Callback` | 16 | `ai_human` (nudge: `nudge_callback`) |
| Nudge | `Not Now` | 7 | `nudge_later` |
| 24h reminder | `Confirm Visit` | 13 | `rem_confirm_<booking_id>` (NEW) |
| 24h reminder | `Reschedule` | 10 | existing reschedule id |
| 24h reminder | `Cancel` | 6 | `cancel_<booking_id>` (existing) |
| Express screen | `Book <time>` (max `Book 25 Dec 10:00 AM`) | ≤ 20 | `slot_<…>` (existing format) |
| Express screen | `Other Date & Time` | 17 | `exp_other` (NEW) |
| Express screen | `Change Treatment` | 16 | `exp_treatment` (NEW) |

All reply-button titles ≤ 20 chars; all list-row titles ≤ 24 chars (enforced by `tests/test_ux_invariants.py`, §4).

### 2.1 `.env.example` and `config.py` — MODIFY (Step 1.1)

`.env.example` (append; file stays UTF-8):
```dotenv
# --- Sprint 3: clinic identity (blank = safe default, never a fake placeholder) ---
CLINIC_DISPLAY_NAME=
CLINIC_HELPLINE=
CLINIC_MAPS_URL=
```
`config.py` (add to the existing settings class; follow its style):
```python
clinic_display_name: str = ""    # strip(); max 60 chars else ValueError
clinic_helpline: str = ""        # "" or regex ^\+?[0-9][0-9 \-]{5,18}[0-9]$ else ValueError
clinic_maps_url: str = ""        # "" or must start with "https://" else ValueError; max 300 chars
```

### 2.2 `ux_copy.py` — CREATE (Step 1.1; pure functions, no I/O, no network)

```python
from __future__ import annotations
import re
from datetime import date, time
from typing import Dict, List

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

def first_name(whatsapp_name: str) -> str: ...
    # IDENTICAL semantics to nudge.first_name (Sprint 2): first whitespace token, kept only if it matches
    # ^[A-Za-zഀ-ൿ][A-Za-zഀ-ൿ.'-]{0,19}$, else "". "Hamdan N" -> "Hamdan".
def clinic_name() -> str: ...             # settings.clinic_display_name or DEFAULT_CLINIC_NAME
def helpline_footer() -> str: ...         # f"Need help? Call {settings.clinic_helpline}" or "" when blank
def maps_link() -> str: ...
    # settings.clinic_maps_url if set; elif display name set -> "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote_plus(name);
    # else "" (callers omit the maps line).
def truncate_title(text: str, limit: int = LIST_TITLE_MAX) -> str: ...
    # strip + collapse whitespace; if len <= limit return as is; else cut at the LAST space at index <= limit;
    # if no space (single long word) -> text[:limit-1] + "…". Never ends with a space; never mid-word when a space exists.
def row_description_for(full_name: str, title: str, existing: str = "") -> str: ...
    # if title != full_name (it was truncated): return full_name[:LIST_DESC_MAX]; else return existing[:LIST_DESC_MAX]
def format_clock(t: time) -> str: ...    # "2:00 PM", "10:30 AM", "12:00 PM" (no leading zero, no %-I; Windows-safe)
def day_label_short(d: date, today: date) -> str: ...   # Today -> "Today"? NOT used in titles; returns "Tom" | "Wed" | "25 Dec" (see book_button_title)
def day_label_long(d: date, today: date) -> str: ...    # "Today" | "Tomorrow" | "Wed, 3 Dec"
def book_button_title(d: date, start: time, today: date) -> str: ...
    # same day: f"Book {clock}"; next day: f"Book Tom {clock}"; 2..6 days: f"Book {Mon|Tue|...} {clock}";
    # >= 7 days: f"Book {day} {Mon} {clock}"; if len > 20 -> "Book Earliest".
def build_greeting_body(whatsapp_name: str) -> str: ...
    # f"Hi {first}! 👋 Welcome to {clinic_name()}. Ask me anything about treatments or pricing, or tap below:"
    # no usable first name -> "Hi there! 👋 Welcome to ..." (same remainder)
def greeting_buttons() -> List[Dict[str, str]]: ...      # [{express_book, Book Consultation}, {ai_services, See Treatments}]
def assert_reply_buttons(buttons: List[Dict[str, str]]) -> None: ...   # ValueError if >3, any title >20 / empty, or duplicate id
UPDATE_INTENT_RE: "re.Pattern[str]"
def matches_update_intent(text: str) -> bool: ...
```
`UPDATE_INTENT_RE` (case-insensitive, exact): `\b(re-?schedul\w*|postpone\w*|prepone\w*)\b|\b(change|shift|move|update)\s+(my\s+|the\s+)?(appointment|booking|visit|date|time|slot)\b|\b(maattanam|mattanam|maattam|maatti|maattu)\b|മാറ്റ`. It deliberately does NOT contain the bare word `cancel` (the existing cancel trigger owns that) or bare `change`/`update`.

### 2.3 `google_services.py` — MODIFY

**(a) Step 1.3: visit confirmation.**
```python
BOOKING_CONFIRMED_COL = "reminder_confirmed_at"

async def mark_booking_visit_confirmed(booking_id: str) -> str: ...
    # asyncio.to_thread(_mark_booking_visit_confirmed_sync, booking_id)
    # returns exactly one of: "confirmed" | "already_confirmed" | "not_found" | "inactive"
def _mark_booking_visit_confirmed_sync(booking_id: str) -> str: ...
def _ensure_bookings_column_sync(ws, header: str) -> int: ...      # 1-based column index
```
Algorithm: locate the booking row with the existing lookup (`SYMBOLS: BOOKING_LOOKUP_FN`, by header name `SYMBOLS: BOOKINGS_ID_COL`, never by hardcoded index). Not found → `"not_found"`. Status (header `SYMBOLS: BOOKINGS_STATUS_COL`) not in `SYMBOLS: ACTIVE_STATUSES` → `"inactive"`. `_ensure_bookings_column_sync`: if row 1 already contains `reminder_confirmed_at` return its index; else append the header in the first empty cell of row 1 (`ws.add_cols(1)` first if the grid is full); never insert or shift existing columns. If the cell for this row is non-empty → `"already_confirmed"`. Otherwise `ws.update_cell(row, col, <ISO-8601 IST timestamp>)` → `"confirmed"`. Errors propagate (callers catch). The write is a PUT, so the Sprint 2 retry adapter retries it safely (idempotent).

**(b) Step 3.2: lead note append.** Extend `upsert_lead` / `_upsert_lead_sync` with a keyword-only parameter, default preserving all current behaviour:
```python
async def upsert_lead(phone: str, whatsapp_name: str = "", concern_summary: str = "", suggested_service: str = "",
                      language: str = "", status: str = "New Enquiry", *, concern_mode: str = "replace") -> None: ...
    # concern_mode not in ("replace","append") -> ValueError("invalid_concern_mode") BEFORE any I/O
```
`"append"`: if the existing cell is empty → write the new note; elif the existing text already ends with the new note → unchanged; else `existing + " | " + note`, keeping only the LAST 250 chars. Status stays monotonic (Sprint 1 rule).

**(c) Step 2.5: hardcoded placeholders.** If `SYMBOLS: HELPLINE_LITERAL`, `MAPS_LITERAL` or `CLINIC_NAME_LITERALS` occur in this file, replace them with `ux_copy` calls (`helpline_footer()`, `maps_link()`, `clinic_name()`). If none occur here, this file is not touched in Step 2.5.

### 2.4 `express_booking.py` — CREATE (Step 2.3)

```python
from __future__ import annotations
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Dict, List, Optional, Tuple

EXPRESS_LOOKAHEAD_DAYS = 14

@dataclass(frozen=True)
class ExpressOffer:
    service_id: str
    service_name: str
    day: date
    window_open: time          # earliest opening of that day's windows
    window_close: time         # latest closing of that day's windows
    earliest_start: time
    slot_button_id: str        # built by the EXISTING slot-id builder (SYMBOLS: SLOT_ID_BUILDER_FN)

async def find_earliest_offer(phone: str, service_id: str, service_name: str,
                              *, now: Optional[datetime] = None) -> Optional[ExpressOffer]: ...
def build_express_body(offer: ExpressOffer, today: date) -> str: ...
def build_express_buttons(offer: ExpressOffer, today: date) -> List[Dict[str, str]]: ...
async def send_express_screen(phone: str, whatsapp_name: str) -> bool: ...
async def open_other_date_time(phone: str, whatsapp_name: str) -> None: ...     # THE MILESTONE-4 SEAM
```
`find_earliest_offer` (exact): `today = CLINIC_NOW_FN().date()`; for `offset` in `0..EXPRESS_LOOKAHEAD_DAYS`: `day = today + offset`; get that day's windows via `SYMBOLS: DAY_WINDOW_FN` (cached Calendar_Settings); **no windows (closed/holiday) ⇒ skip without a Bookings read**; else `slots = await SYMBOLS: AVAILABILITY_FN(day, service_id)` (the existing function, so lead-time, holidays, doctor availability and already-booked slots are all inherited; wrap in `asyncio.to_thread` if it is sync). First day with ≥1 slot wins; `earliest_start = min(slots)`. `window_open/close` = min open / max close of that day's windows. None found ⇒ return `None`. Sync gspread work only inside `asyncio.to_thread`.

`build_express_body` (exact; ≤ 1024 chars):
```text
{service_name}
📅 {day_label_long}
🕒 Open {format_clock(window_open)} – {format_clock(window_close)}
⚡ Earliest slot: {format_clock(earliest_start)}

Tap to book it, or choose another time.
```
`build_express_buttons`: `[{"id": offer.slot_button_id, "title": book_button_title(...)}, {"id": "exp_other", "title": "Other Date & Time"}, {"id": "exp_treatment", "title": "Change Treatment"}]`, validated with `assert_reply_buttons`.

`send_express_screen(phone, whatsapp_name)` (exact order):
1. `ctx = session_store.get_treatment_context(phone)` (Step 2.1). Resolve the service: if `ctx` and its `service_id` is still present and active in the Services cache (`SYMBOLS: SERVICES_GETTER`) use it; else General Consultation (`SYMBOLS: GENERAL_CONSULT_ID/NAME`).
2. Set the session's selected service with the existing setter (`SYMBOLS: SESSION_SET_SERVICE_FN`) so the later `slot_` tap books THIS service.
3. `offer = await find_earliest_offer(...)`. `None` ⇒ return `False` (the caller then runs the existing "no slots"/waitlist path, **never** the stale-slot message).
4. Register the offered slot exactly as the existing slot list does (`SYMBOLS: OFFERED_SLOTS_REGISTER_FN` / the `STALE_CHECK_MECHANISM`), so the `slot_` tap passes the existing stale check.
5. `await whatsapp_client.send_ai_buttons(phone, body, buttons)`; return `True`. A send exception propagates to the router's existing error handling.

`open_other_date_time(phone, whatsapp_name)` **(the seam)**: today it only calls the existing date picker (`SYMBOLS: DATE_PICKER_FN`) with the session's selected service. It is the ONLY function the router calls for `exp_other`. Milestone 4 will change only this function's body (branching on a future `WHATSAPP_FLOW_ID` flag) and never touch `booking_engine.py`. Docstring must state this.

### 2.5 `ai_enquiry.py` — MODIFY

**(a) Step 1.5: quiet escalation.**
```python
BUTTON_TITLES = {BTN_BOOK: "Book Consultation", BTN_SERVICES: "See Treatments", BTN_HUMAN: "Request Callback"}
RATE_LIMIT_TEXT = ("You've sent a few messages, and I want to make sure you get the right help 😊 "
                   "Our team can call you directly, or you can book a consultation.")
_ALERT_DEDUPE_WINDOW_S = 600
_RL_NOTIFY_WINDOW_S = 3600
def _reset_ai_state() -> None: ...     # clears the Sprint 1 rate-limit/seen-id state (reuse SYMBOLS: AI_STATE_RESET_FN if it exists) + _alert_recent + _rl_notified
```
`choose_buttons` (replaces the Sprint 1 table; first match wins):

| Condition | Buttons |
|---|---|
| `handoff_human` or `intent == "human_handoff"` | `[BTN_HUMAN, BTN_BOOK]` |
| `intent == "ready_to_book"` | `[BTN_BOOK]` |
| `intent == "out_of_scope"` | `[BTN_SERVICES, BTN_BOOK]` |
| `intent == "enquiry"` and `suggested_service_id` is not None | `[BTN_BOOK]` |
| `intent == "enquiry"` | `[BTN_BOOK, BTN_SERVICES]` |

`_alert_reception` gains de-duplication: if this phone was alerted < 600 s ago (monotonic clock, module dict `_alert_recent`) log INFO `alert_deduped` and return; otherwise send and record. `handle_ai_human_button` is unchanged except it now always sends the ack (the alert may be deduped). Rate-limited branch of `handle_free_text`: the first time within a 3600 s window per phone (`_rl_notified`) send `RATE_LIMIT_TEXT` via `send_ai_buttons(phone, RATE_LIMIT_TEXT, [BTN_HUMAN, BTN_BOOK])` and return `True` (and suppress the Sprint 2 nudge for that phone); later hits in the same window return `False` as before. A send failure here is caught, logged, and returns `False`.

**(b) Step 2.2: treatment persistence + prompt.** In `handle_free_text`, after the Lead upsert is scheduled (Sprint 1 step 5) and for `intent in ("enquiry", "ready_to_book")` with `reply.suggested_service_id` not None: resolve its display name from the Services cache and call `session_store.set_treatment_context(phone, service_id, service_name)` inside `try/except Exception: logger.warning("treatment_ctx_failed", exc_info=True)`. This runs **before** the `ready_to_book` dispatch of `express_book`.

`build_system_prompt` additions (insert after HARD RULES, before `SERVICE IDS`; text exact):
```text
COMFORT FIRST
- If the person asks about pain, comfort, anaesthesia, safety, downtime or worries, FIRST give the concrete comfort/pain-management/recovery details found in the CLINIC KNOWLEDGE BASE in 1-2 short sentences, THEN gently offer a consultation. If the knowledge base has no such detail, say the doctor will explain it in the consultation. Never invent comfort or recovery claims.

STYLE EXAMPLES (shape only; the facts inside <angle brackets> must come from the knowledge base for the current question; never copy example facts)
User: hair transplant cheyyumbol pain undo?
Reply: Pedikkanda 😊 <anaesthesia detail from KB> athinal procedure time-il pain ariyilla. Pinne <discomfort/recovery detail from KB> undaakum. Doctor consultation-il ellaam clear aayi parayum, book cheyyatte?
User: teeth whitening price ethra?
Reply: Teeth whitening <price_range from KB> range-il aanu. Final cost doctor ningale nokkiyittu mathrame parayu. Oru consultation book cheyyatte?
User: implant cheythal ethra divasam rest edukkanam?
Reply: Usually <downtime from KB> mathi, pinne normal ayi work cheyyam. Ningalude case-il doctor exact aayi parayum. Consultation set aakkatte?
User: How long is recovery after a chin filler?
Reply: <downtime from KB>. Most people go back to routine quickly, but the doctor will confirm for you. Shall I help you book a consultation?
Style rules: write the way a friendly Kerala receptionist texts. Short sentences. Do not repeat the same word or particle twice in a sentence. Never translate English word-for-word into Malayalam. Mix English clinic words (consultation, doctor, procedure, price) naturally.
```

### 2.6 `session_store.py` — MODIFY (Step 2.1)

Migration (idempotent, added to the SAME `SESSION_INIT_FN`; existing tables untouched):
```sql
CREATE TABLE IF NOT EXISTS treatment_context (
    phone       TEXT PRIMARY KEY,
    service_id  TEXT NOT NULL,
    service_name TEXT NOT NULL,
    updated_at  TEXT NOT NULL            -- UTC 'YYYY-MM-DDTHH:MM:SS'
);
```
```python
TREATMENT_CONTEXT_TTL_HOURS = 48

@dataclass(frozen=True)
class TreatmentContext:
    service_id: str
    service_name: str
    updated_at: str

def set_treatment_context(phone: str, service_id: str, service_name: str, *, now: Optional[datetime] = None) -> None: ...
    # normalise phone to digits (ValueError("invalid_phone") if empty); blank service_id/service_name -> ValueError("invalid_service");
    # service_name truncated to 80; INSERT ... ON CONFLICT(phone) DO UPDATE SET service_id, service_name, updated_at
def get_treatment_context(phone: str, *, now: Optional[datetime] = None) -> Optional[TreatmentContext]: ...
    # None when no row or updated_at <= now - 48h
def clear_treatment_context(phone: str) -> None: ...      # DELETE; no error if none
```
Same connection helper (`SESSION_CONN`) and commit style as Sprint 2.

### 2.7 `scheduler.py` — MODIFY (Step 1.4)

The existing 24-hour reminder sender (`SYMBOLS: REMINDER_SEND_FN`) keeps its body text, dedupe flag, and timing **unchanged**. Only the transport changes:
```python
def build_reminder_buttons(booking_id: str) -> List[Dict[str, str]]: ...
    # [{"id": f"rem_confirm_{booking_id}", "title": "Confirm Visit"},
    #  {"id": <existing reschedule id for booking_id, via SYMBOLS: RESCHED_BTN_PREFIX>, "title": "Reschedule"},
    #  {"id": f"cancel_{booking_id}", "title": "Cancel"}]     # validated with ux_copy.assert_reply_buttons
```
Send via `whatsapp_client.send_ai_buttons(phone, existing_body, build_reminder_buttons(booking_id))`. **Fallback:** if `send_ai_buttons` raises (or the body > 1024 chars), log WARNING and send the ORIGINAL plain-text reminder through the original code path, so a reminder is never lost. The "reminder sent" flag is set exactly as today, after whichever send succeeded.

### 2.8 `booking_engine.py` — MODIFY (edits by step; nothing else)

**`BUTTON_ID_PATTERN`** — add these alternatives (write them so `pattern.fullmatch(id)` is true, in the existing entries' style; `<booking id charset>` from `SYMBOLS: BOOKING_ID_CHARSET`):
`rem_confirm_<booking id charset>+` (Step 1.4), `exp_other`, `exp_treatment` (Step 2.4). Existing alternatives untouched. Regex assertion test (parametrized): all of `rem_confirm_BK123`, `exp_other`, `exp_treatment` match; all legacy ids from `SYMBOLS` (`express_book`, `svc_x`, `date_x`, `slot_x`, `cancel_x`, `ai_services`, `ai_human`, `nudge_book`, `nudge_callback`, `nudge_later`) still match; `rem_confirm_`, `rem_confirm`, `exp_otherx`, `exp_`, `nudge_` do **not** fullmatch.

**Step 1.2 — boarding pass:** in each confirmation builder in `SYMBOLS: CONFIRM_CARD_FNS`: send as **plain text** (no buttons, via the existing text sender) = existing confirmation body (unchanged facts: service, date, time, doctor, maps line) with the maps line built from `ux_copy.maps_link()` only if non-empty, then `helpline_footer()` (if non-empty) as its own line, then a blank line, then `FOOTER_LINE` as the last line. Any existing text in the card that contains the word "cancel" (any case) is removed. This card is the ONLY place the helpline footer may appear after Step 1.6.

**Step 1.4 — reminder confirm:** dispatch `rem_confirm_<booking_id>`: `status = await google_services.mark_booking_visit_confirmed(booking_id)`; reply (plain text, English): `confirmed` / `already_confirmed` → `Thank you! Your visit is confirmed. We look forward to seeing you 😊`; `inactive` → `This booking is no longer active. Message us anytime if you'd like to book again.`; `not_found` → same as `inactive`. Any exception → log WARNING and reply `Thanks! We've noted it. See you soon 😊` (never a stack trace, never silence).

**Step 1.6 — quiet escalation (router):**
1. Default greeting/menu branch (and first-contact greeting): replace with `send_ai_buttons(phone, ux_copy.build_greeting_body(name), ux_copy.greeting_buttons())`; if that raises, fall back to the existing plain-text greeting.
2. Remove the `Need help? Call …` footer (and any helpline/reception button) from **every** mid-flow bubble: treatment list, date list, time list, express/confirm prompts, "no slots", waitlist prompts. Only the Step 1.2 card keeps it. The sites are `SYMBOLS: HELPLINE_FOOTER_SITES`.
3. Emergency reply (`SYMBOLS: EMERGENCY_REPLY_FN`): the existing text and 108/ER guidance are unchanged. If the current send is plain text, send the same text via `send_ai_buttons(phone, same_text, [{"id": "ai_human", "title": "Request Callback"}])` and fall back to the original plain-text send on any exception. If it already sends buttons, retitle any human/reception/helpline button to `Request Callback` with id `ai_human`.
4. Retitle every remaining human-escalation button to `Request Callback` (`SYMBOLS` lists them).
5. **Typed-update safety net**, inserted AFTER the existing natural-text cancel/reschedule matchers and BEFORE the AI hook: `if ux_copy.matches_update_intent(text) and <has active booking: SYMBOLS: ACTIVE_BOOKING_LOOKUP_FN(phone)>: dispatch the SAME handler the existing typed "reschedule" trigger uses (SYMBOLS: RESCHEDULE_HANDLER); return`.

**Step 2.4 — express routing and context** (edits):
- `express_book` (all entry points that dispatch it: tap, `nudge_book`, AI `ready_to_book`): replace its body with `if await express_booking.send_express_screen(phone, name): return`, else run the **existing** no-slots/waitlist path. The false *"That slot list refreshed—which day would you like to book?"* text must no longer be reachable from `express_book` (`SYMBOLS: STALE_SLOT_MSG_SITES`); it stays ONLY on `slot_<…>`/`date_<…>` taps that fail the existing staleness check.
- `exp_other` → `await express_booking.open_other_date_time(phone, name)`.
- `exp_treatment` → the existing services-menu function (`SYMBOLS: SERVICES_MENU_FN`).
- At `SYMBOLS: SERVICE_SELECT_ANCHOR` (`svc_<id>` handling): after the existing logic, `session_store.set_treatment_context(phone, service_id, service_name)` in `try/except Exception: logger.warning(...)`.
- At `BOOKING_DONE_ANCHOR`, next to the existing Sprint 1/2 lines: `session_store.clear_treatment_context(phone)` in `try/except Exception: logger.warning(...)`.

**Step 2.5 — copy polish:** (1) every chat greeting that interpolates `whatsapp_name` uses `ux_copy.first_name(whatsapp_name)` (sites: `SYMBOLS: GREETING_FIRST_NAME_SITES`); if it returns `""` the sentence is rewritten without a name (`Hi there!`), and the full `whatsapp_name` is still written to `Leads` and `Bookings` unchanged. (2) `Pick Date` and `Choose Time` list rows: **omit the `description` key entirely** (no `Open 09:00 - 19:00`, no `General Consultation • Tap to confirm`). (3) Treatment list rows: `title = ux_copy.truncate_title(service_name)`; `description = ux_copy.row_description_for(service_name, title, existing_description)`. If two truncated titles in one list are identical, keep them (the description disambiguates). (4) Replace `SYMBOLS: CLINIC_NAME_LITERALS`, `HELPLINE_LITERAL`, `MAPS_LITERAL` with `clinic_name()`, `helpline_footer()`/`settings.clinic_helpline`, `maps_link()`.

**Step 3.3 — media routing:** see §2.10.

### 2.9 `main.py` — MODIFY (Steps 3.1 and 3.3)

**3.1 extraction:** in the existing message-extraction function (`SYMBOLS: EXTRACT_FN`) add, in the same return structure's style and defaulting to `None`/`""` for every non-media message so existing consumers are unaffected:
```python
media_type: Optional[str]    # "audio" | "image" | "video" | "document" | None
is_voice: bool               # message["audio"].get("voice") is True; False otherwise
caption: str                 # message[type].get("caption", "") for image/video/document; "" otherwise
```
Other types (`sticker`, `location`, `contacts`, `reaction`, `unsupported`) are still dropped exactly as today. **3.3 dispatch:** where messages are dispatched (`SYMBOLS: MEDIA_DROP_SITE`), if `media_type is not None` call `await booking_engine.handle_media_entry(msg)` instead of dropping. HMAC verification and `wamid` dedup run **before** this point and are not modified: a duplicate `wamid` or an invalid signature must never reach the handler.

### 2.10 `media_intake.py` — CREATE (Step 3.2) and `booking_engine.handle_media_entry` (Step 3.3)

```python
from __future__ import annotations
MEDIA_TYPES = ("audio", "image", "video", "document")
MEDIA_REPLY_COOLDOWN_S = 60
MEDIA_NOTE_MAX = 120

def media_note(media_type: str, is_voice: bool, caption: str) -> str: ...
    # audio+is_voice -> "Sent voice note"; audio -> "Sent audio"; image -> "Sent photo"; video -> "Sent video"; document -> "Sent document"
    # with a non-empty caption: f'{base} - "{caption[:60].strip()}"'; whole note truncated to 120. Unknown type -> ValueError("invalid_media_type").
def build_media_reply(language: str) -> str: ...        # unknown language -> "en"
MEDIA_BUTTONS = [{"id": "ai_human", "title": "Request Callback"}, {"id": "express_book", "title": "Book Consultation"}]
def _reset_media_state() -> None: ...                  # clears the cooldown dict (tests)
async def handle_media_message(*, phone: str, whatsapp_name: str, media_type: str, is_voice: bool,
                               caption: str, message_id: Optional[str]) -> bool: ...
```
`handle_media_message` (exact order; never raises; returns `True` when the message was handled, even if the reply send failed):
1. `lang = session_store.get_enquiry_language(phone)` (default `"en"`); `note = media_note(...)`.
2. Schedule via the Sprint 1 tracked-task helper (`SYMBOLS: AI_SPAWN_FN`): `google_services.upsert_lead(phone, whatsapp_name, note, "", lang, "New Enquiry", concern_mode="append")`.
3. `session_store.record_enquiry_activity(phone, whatsapp_name, lang, note)` in `try/except` (the Sprint 2 nudge then applies).
4. Cooldown: if a reply was sent to this phone < 60 s ago (monotonic clock) → return `True` without replying (a 5-photo album yields ONE reply).
5. `await whatsapp_client.send_ai_buttons(phone, build_media_reply(lang), MEDIA_BUTTONS)`; on exception log WARNING (phone masked); return `True`.

**Media reply copy (exact):**

| Lang | `build_media_reply` |
|---|---|
| `en` | `Thanks for sending that! 🙏 I can't review voice notes, photos or documents here in chat yet. Would you like our team to call you, or shall we book a consultation so the doctor can see you in person?` |
| `manglish` | `Thanks for sending that! 🙏 Voice note, photo okke ivide chat-il nokkan ippol pattilla. Ningale team-ne vilikkan paranjal mathi, allenkil doctor-ne neril kananulla consultation book cheyyam.` |
| `ml` | `അയച്ചതിന് നന്ദി! 🙏 voice note, photo എന്നിവ ഇവിടെ chat-ൽ നോക്കാൻ ഇപ്പോൾ കഴിയില്ല. ഞങ്ങളുടെ team ഉടൻ വിളിക്കണോ, അല്ലെങ്കിൽ ഡോക്ടറെ നേരിൽ കാണാൻ consultation ബുക്ക് ചെയ്യാം.` |

`booking_engine.handle_media_entry(msg)` (Step 3.3, exact order): (1) sender in `SYMBOLS: DOCTOR_NUMBERS_SOURCE` → return (silent, as today). (2) If `msg.caption` is non-empty and the existing emergency matcher (`SYMBOLS: EMERGENCY_FN`) fires on it → run the existing emergency handler and return. (3) `await media_intake.handle_media_message(...)`.

### 2.11 Test scaffolding — `tests/conftest.py` (Step 1.1, autouse + helpers only)

```python
@pytest.fixture(autouse=True)
def _reset_sprint3_state(): ...        # calls ai_enquiry._reset_ai_state() and media_intake._reset_media_state() if those attributes exist; before AND after each test
def sent_interactive(mock_wa) -> List[Dict[str, Any]]: ...   # every interactive payload captured by mock_wa, in order
def sent_texts(mock_wa) -> List[str]: ...                     # every plain-text body captured
def all_reply_buttons(mock_wa) -> List[Dict[str, str]]: ...   # flattened reply buttons
def all_list_row_titles(mock_wa) -> List[str]: ...            # flattened list-row titles
```

---

## 3. Edge Cases & Invariants

- **Copy invariants (tested in `tests/test_ux_invariants.py`):** every reply-button title ≤ 20 chars with no duplicate ids per message; every list-row title ≤ 24 chars with no mid-word cut; every interactive body ≤ 1024 chars; `Talk to Reception` appears nowhere; `Request Callback` appears only in the surfaces in §2.0; the string `Need help?` / the configured helpline appears **only** in the boarding-pass card; the boarding-pass card never contains "cancel" (any case) and never carries buttons.
- **Typed commands stay reliable:** the existing typed `cancel` / `reschedule` triggers are untouched and still beat the AI. `matches_update_intent` runs only after them, only for patients with an active booking, and is deliberately narrow (§2.2). A non-booked patient typing "change my appointment" is NOT routed to reschedule (falls to the AI as before).
- **Reminder safety:** a stale `Confirm Visit` tap on a cancelled/completed booking returns the `inactive` reply and writes nothing. A double tap is idempotent (`already_confirmed`). The new column is found by header name; existing column positions never move. A failed interactive send falls back to the original plain-text reminder; the reminder-sent flag semantics are unchanged.
- **Express correctness:** the express screen is computed with the repo's existing availability function (lead time, holidays, doctor hours, already-booked slots inherited). If the slot is taken between screen and tap, the existing `slot_` conflict/waitlist logic handles it. The stale-slot message is reachable only from `slot_`/`date_` taps that genuinely fail the existing staleness check. At most 15 day-iterations; closed days cost no Bookings read.
- **Treatment context:** expires after 48 h, is cleared on booking completion, is overwritten by the latest AI suggestion or `svc_` selection, and falls back to General Consultation if the stored service no longer exists/active in the cached Services tab. Phone is digits-only everywhere.
- **Escalation dedupe:** a callback alert for the same phone within 600 s is suppressed, but the user always receives the acknowledgement. The AI rate-limit bubble is sent at most once per phone per hour; later rate-limited messages fall back to the greeting as before. All dedupe state is in-memory (valid for `--workers 1`; a restart clears it, which is acceptable).
- **Media:** HMAC + `wamid` dedup run before any media handling; a replayed webhook produces no second Lead write and no second reply. A multi-photo album yields one reply (60 s cooldown) but every photo still appends its note (idempotent when identical). Lead status stays monotonic. Media sent by a doctor number is ignored. No media is downloaded or stored. Captions are scanned for emergency keywords first; captions are truncated to 60 chars in the Lead note and never logged in full.
- **Async/DB safety:** all gspread calls inside `asyncio.to_thread`; SQLite methods are short sync calls via the existing connection pattern (WAL, `busy_timeout=5000`); background Lead writes use the Sprint 1 tracked-task helper; every new hook is wrapped in `try/except` with a WARNING log and can never block a reply or a booking.
- **Security/logging:** phone numbers masked to the last 4 digits in every new log line; no secrets or full captions in logs. Config validators reject non-`https` maps URLs and malformed helplines at startup.
- **Seam discipline:** after Step 2.4, `booking_engine.py` knows the Other-date-time action only as `exp_other` → `express_booking.open_other_date_time`. A test asserts the router calls exactly that function (spy), so Milestone 4 changes one function body.
- **Python 3.9:** no `X | Y` annotations in Pydantic models, no `str.removeprefix` reliance beyond 3.9, no `zip(strict=)`.

---

## 4. Sequential Execution Milestones

### Milestone 1: Strategic Friction & Quiet Escalation

**Step 1.1 — Discovery, config, `ux_copy.py`, test helpers**
- **Files touched:** `config.py`, `ux_copy.py`, `tests/test_ux_copy.py` (+ `.env.example`, `tests/conftest.py` autouse/helpers only, scaffold `SYMBOLS.md` "Sprint 3" section and `SPRINT3_TEST_CHANGES.md`)
- **Exact tasks:**
  1. Append the §2.1 block to `.env.example`; add the three fields + validators to `config.py`.
  2. Create `ux_copy.py` per §2.2 and the §2.11 conftest helpers.
  3. Using `Select-String` (never read whole files), append to `SYMBOLS.md` a "Sprint 3" table `| Key | Value (file:name or file:line) | Notes |` with a row for **every** key (no `TODO`): `CLINIC_NOW_FN`, `GREETING_FN`, `GREETING_FIRST_NAME_SITES`, `HELPLINE_FOOTER_SITES`, `HELPLINE_LITERAL`, `MAPS_LITERAL`, `CLINIC_NAME_LITERALS`, `CONFIRM_CARD_FNS`, `CANCEL_TEXT_TRIGGERS`, `RESCHEDULE_TEXT_TRIGGERS`, `CANCEL_HANDLER`, `RESCHEDULE_HANDLER`, `RESCHED_BTN_PREFIX`, `ACTIVE_BOOKING_LOOKUP_FN`, `BOOKING_ID_CHARSET`, `BOOKING_LOOKUP_FN`, `BOOKINGS_ID_COL`, `BOOKINGS_STATUS_COL`, `ACTIVE_STATUSES`, `REMINDER_SEND_FN`, `EMERGENCY_FN`, `EMERGENCY_REPLY_FN`, `EXPRESS_BOOK_FN`, `STALE_SLOT_MSG_SITES`, `STALE_CHECK_MECHANISM`, `OFFERED_SLOTS_REGISTER_FN`, `SLOT_ID_BUILDER_FN`, `SESSION_SET_SERVICE_FN`, `GENERAL_CONSULT_ID`, `GENERAL_CONSULT_NAME`, `SERVICE_SELECT_ANCHOR`, `SERVICES_GETTER`, `SERVICES_MENU_FN`, `DATE_PICKER_FN`, `DAY_WINDOW_FN`, `AVAILABILITY_FN`, `AI_STATE_RESET_FN`, `AI_SPAWN_FN`, `EXTRACT_FN`, `MEDIA_DROP_SITE`, `SIGN_HELPER`, `DOCTOR_NUMBERS_SOURCE`, `BOOKING_DONE_ANCHOR`, `BUTTON_ID_PATTERN`.
  4. `tests/test_ux_copy.py` (≥ 14 tests): `first_name` (`"Hamdan N"`→`Hamdan`, emoji→`""`, Malayalam kept, 25-letter→`""`) **and parity with `nudge.first_name` on those inputs**; `truncate_title("Teeth whitening consultation")` ≤ 24, ends on a word boundary, no trailing space; a single 30-letter word → 24 chars ending `…`; `row_description_for` returns the full name only when truncated; `format_clock` (`2:00 PM`, `12:00 PM`, `12:30 AM`, `10:30 AM`); `book_button_title` for same day / tomorrow / `Wed` / `25 Dec` (each ≤ 20, exact strings) and the `Book Earliest` fallback; `build_greeting_body("Hamdan N")` equals the exact spec sentence with `our clinic` default and with a configured name; no-name greeting starts `Hi there!`; `helpline_footer()` blank→`""`, set→`Need help? Call <number>`; `maps_link()` three cases; `assert_reply_buttons` rejects a 21-char title, 4 buttons, duplicate ids; `matches_update_intent` true for `"I want to reschedule"`, `"please change my appointment"`, `"postpone my visit"`, `"maattanam"`; false for `"cancel"`, `"change"`, `"what is the price"`; config validators (bad helpline, `http://` maps, 61-char name).
- **Verification command:**
```powershell
venv\Scripts\python.exe -c "import pathlib; t=pathlib.Path('SYMBOLS.md').read_text(encoding='utf-8'); i=t.find('Sprint 3'); s=t[i:] if i>=0 else ''; keys=['CLINIC_NOW_FN','GREETING_FN','HELPLINE_FOOTER_SITES','CONFIRM_CARD_FNS','CANCEL_TEXT_TRIGGERS','RESCHEDULE_HANDLER','RESCHED_BTN_PREFIX','ACTIVE_BOOKING_LOOKUP_FN','BOOKING_ID_CHARSET','BOOKINGS_ID_COL','BOOKINGS_STATUS_COL','ACTIVE_STATUSES','REMINDER_SEND_FN','EMERGENCY_REPLY_FN','EXPRESS_BOOK_FN','STALE_SLOT_MSG_SITES','OFFERED_SLOTS_REGISTER_FN','SLOT_ID_BUILDER_FN','SESSION_SET_SERVICE_FN','GENERAL_CONSULT_ID','SERVICE_SELECT_ANCHOR','SERVICES_GETTER','DATE_PICKER_FN','DAY_WINDOW_FN','AVAILABILITY_FN','AI_SPAWN_FN','EXTRACT_FN','MEDIA_DROP_SITE','SIGN_HELPER','BOOKING_DONE_ANCHOR']; miss=[k for k in keys if k not in s]; print('SYMBOLS3_OK' if s and not miss and 'TODO' not in s else 'SYMBOLS3_FAIL '+str(miss))"; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first command prints exactly `SYMBOLS3_OK`; pytest `0 failed`, `≥ 206 passed`; exit codes 0.

**Step 1.2 — Boarding-pass confirmation card**
- **Files touched:** `booking_engine.py`, `tests/test_boarding_pass.py`
- **Exact tasks:** apply the §2.8 "Step 1.2" edit to every function in `SYMBOLS: CONFIRM_CARD_FNS`. Tests (≥ 8; `mock_gs`, `mock_wa`, `tmp_session_db`):
  1. A fresh booking through the router sends **no** interactive payload with `Reschedule`/`Cancel` buttons (the confirmation is plain text).
  2. The card text contains the facts the old card had (service, date, time, doctor).
  3. The card text ends with `Plans change? Just message us here anytime to update your visit.` as its **last line**.
  4. The card text contains no "cancel" in any case.
  5. With `CLINIC_HELPLINE` set the card has the `Need help? Call …` line exactly once, above the final line; blank → no such line.
  6. Maps line present only when `maps_link()` is non-empty.
  7. Typed `cancel` and typed `reschedule` (parametrized with the phrases in `SYMBOLS: CANCEL_TEXT_TRIGGERS` / `RESCHEDULE_TEXT_TRIGGERS`, mixed case, surrounding spaces) from a patient with an active booking still reach the existing cancel / reschedule handlers (spied) and never the AI.
  8. A waitlist-recovery / reschedule completion that uses the same builder renders the same card.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_boarding_pass.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 8 passed`; full run `0 failed`, `≥ 214 passed`; exit codes 0. Every pre-existing test edited is listed in `SPRINT3_TEST_CHANGES.md`.

**Step 1.3 — Visit-confirmation store method**
- **Files touched:** `google_services.py`, `tests/test_visit_confirm.py`
- **Exact tasks:** implement §2.3(a). Tests (≥ 9; mocked worksheets, `asyncio.to_thread` spied):
  1. Active booking without the column → header appended at the first empty cell of row 1, timestamp written, returns `confirmed`.
  2. The column already exists (anywhere) → reused, no header write.
  3. A full grid → `add_cols(1)` called before the header write.
  4. Second call → `already_confirmed`, no write.
  5. Unknown id → `not_found`, no write.
  6. A `Cancelled`/non-active status → `inactive`, no write.
  7. The column is located by header name even when columns are reordered in the fixture.
  8. The `status` cell is never written.
  9. `to_thread` is the execution path; a gspread `APIError` propagates.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_visit_confirm.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 9 passed`; full run `0 failed`, `≥ 223 passed`; exit codes 0.

**Step 1.4 — Interactive 24-hour reminders**
- **Files touched:** `scheduler.py`, `booking_engine.py`, `tests/test_reminder_buttons.py`
- **Exact tasks:** implement §2.7 and the §2.8 "Step 1.4" dispatch + `BUTTON_ID_PATTERN` entry. Tests (≥ 12):
  1. The reminder is ONE interactive message with exactly 3 buttons titled `Confirm Visit`, `Reschedule`, `Cancel` (each ≤ 20 chars) and the original body text unchanged.
  2. Button ids: `rem_confirm_<id>`, the existing reschedule id format, `cancel_<id>`.
  3. A failing `send_ai_buttons` → the original plain-text reminder is sent and the reminder-sent flag is set once.
  4. A body > 1024 chars → plain-text fallback.
  5. Reminder timing/dedupe unchanged (no second reminder on the next cycle).
  6. Tapping `rem_confirm_<id>` → `mark_booking_visit_confirmed` called once with that id → the warm reply.
  7. `already_confirmed` → the same warm reply.
  8. `inactive` and `not_found` → the "no longer active" reply.
  9. A store exception → the fallback "noted" reply, no stack trace.
  10. Tapping the reminder's `Reschedule` id reaches the same handler as tapping the existing reschedule button (spied).
  11. Tapping the reminder's `Cancel` id reaches the existing cancel handler and, when completed, the waitlist recovery loop (spied).
  12. **Regex assertion test** (§2.8) for `BUTTON_ID_PATTERN`, positives and negatives.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_reminder_buttons.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 12 passed`; full run `0 failed`, `≥ 235 passed`; exit codes 0.

**Step 1.5 — AI escalation: quiet by default**
- **Files touched:** `ai_enquiry.py`, `tests/test_quiet_escalation.py`
- **Exact tasks:** implement §2.5(a). Tests (≥ 12; Groq via `httpx.MockTransport`):
  1. `choose_buttons` returns exactly the table for each of 5 conditions, and no result ever contains the title `Talk to Reception`.
  2. `BUTTON_TITLES[BTN_HUMAN] == "Request Callback"` (16 chars).
  3. A routine `enquiry` with `suggested_service_id=None` sends `[Book Consultation, See Treatments]`.
  4. A routine `enquiry` with a known service id sends only `[Book Consultation]`.
  5. A handoff turn sends `[Request Callback, Book Consultation]` and still upserts the Lead as `Callback Requested` and alerts reception once.
  6. A tap on `ai_human` within 600 s of that alert sends the ack but **no second** alert; after 600 s (patched monotonic clock) it alerts again.
  7. The rate-limit branch (cap forced to 1): the second message gets `RATE_LIMIT_TEXT` with `[Request Callback, Book Consultation]`, `handle_free_text` returns `True`, and no Groq call happens.
  8. A third message in the same hour returns `False` (router default greeting).
  9. After 3600 s (patched) the rate-limit bubble can be sent again.
  10. The nudge for a rate-limit-notified phone is suppressed.
  11. `_reset_ai_state()` clears all dedupe/limit state (the autouse fixture proves cross-test isolation).
  12. The updated Sprint 1/2 tests (`choose_buttons`, rate limit returning `False`, `ai_human` ack) are logged in `SPRINT3_TEST_CHANGES.md` with justification.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_quiet_escalation.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 12 passed`; full run `0 failed`, `≥ 247 passed`; exit codes 0.

**Step 1.6 — Router: quiet greeting, footers removed, earned callback**
- **Files touched:** `booking_engine.py`, `tests/test_quiet_router.py`, `tests/test_ux_invariants.py` (CREATE)
- **Exact tasks:** apply §2.8 "Step 1.6" edits 1–5. Create `tests/test_ux_invariants.py` with `FOOTER_MARKERS = ("Need help?", <configured helpline digits>)` and a helper that drives these flows with `mock_wa` and returns every payload: first contact, services list, date list, time list, no-slots, waitlist prompt, AI reply, emergency, nudge, media-less default. Tests (≥ 14 across both files):
  1. Turn-1 greeting is one interactive message with exactly `[Book Consultation, See Treatments]` and the exact §2.2 body (`Hi Hamdan! 👋 Welcome to our clinic. …`).
  2. No-name greeting → `Hi there!`.
  3. The default fallback (AI disabled) sends the same greeting.
  4. If the interactive greeting send fails, the old plain-text greeting is sent.
  5–7. No payload from the services list, date list, time list, no-slots or waitlist prompts contains a footer marker.
  8. The emergency reply text is unchanged and now carries exactly one `Request Callback` button (`ai_human`); it still wins priority over an active booking state and never calls the AI; a button-send failure falls back to the plain-text emergency reply.
  9. No payload anywhere contains the title `Talk to Reception`.
  10. `Request Callback` appears only on: handoff, rate-limit, emergency, nudge, media-fallback (spied sources).
  11. Update-intent routing: a booked patient typing `"please change my appointment"` reaches the existing reschedule handler, **not** the AI; an unbooked patient typing it reaches the AI.
  12. Typed `cancel` still beats update-intent and the AI.
  13. Invariant scan: every reply button title ≤ 20 and every interactive body ≤ 1024 across all driven flows.
  14. The helpline footer appears in the boarding-pass card and nowhere else.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_quiet_router.py tests\test_ux_invariants.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 14 passed`; full run `0 failed`, `≥ 261 passed`; exit codes 0. `git diff booking_engine.py` shows only the §2.8 edits.

---

### Milestone 2: Context Continuity, Express-First Booking & Copy Polish

**Step 2.1 — Treatment context store**
- **Files touched:** `session_store.py`, `tests/test_treatment_context.py`
- **Exact tasks:** add the §2.6 migration to `SESSION_INIT_FN` and the three functions. Tests (≥ 10; `tmp_session_db`, explicit `now=`):
  1. The migration is idempotent and the old tables/rows are untouched (old-schema upgrade test).
  2. `set` then `get` round-trips.
  3. A second `set` overwrites.
  4. `get` at 47 h 59 m → present; at 48 h → `None`.
  5. `clear` removes; `clear` on an unknown phone is a no-op.
  6. Phone `"+91 98765-43210"` normalises to digits.
  7. Blank service id/name → `ValueError("invalid_service")`.
  8. A name > 80 chars is truncated.
  9. Per-phone isolation.
  10. WAL: a second connection sees committed writes.
- **Verification command:**
```powershell
venv\Scripts\python.exe -c "import session_store as s; print('CTX_OK', s.TREATMENT_CONTEXT_TTL_HOURS)"; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** prints `CTX_OK 48`; pytest `0 failed`, `≥ 271 passed`; exit codes 0.

**Step 2.2 — AI treatment persistence + prompt upgrade**
- **Files touched:** `ai_enquiry.py`, `tests/test_ai_prompt_context.py`
- **Exact tasks:** implement §2.5(b). Tests (≥ 9):
  1. An `enquiry` reply with a valid `suggested_service_id` stores the context (id + display name from the Services mock).
  2. A reply with `suggested_service_id=None` leaves any existing context untouched.
  3. `out_of_scope` never stores.
  4. For `ready_to_book`, the context is stored **before** `express_book` is dispatched (call-order spy).
  5. A failing `set_treatment_context` does not affect the reply (`handle_free_text` returns `True`).
  6. `build_system_prompt` contains the `COMFORT FIRST` section and exactly 4 `User:` examples (3 Manglish, 1 English).
  7. The examples contain no Malayalam-script text and no repeated token pairs such as `kondu kondu`.
  8. The prompt still contains the Sprint 1 HARD RULES verbatim, the SERVICE IDS line and the KB block.
  9. The prompt is < 7,000 chars with a 6,000-char KB block.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_ai_prompt_context.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 9 passed`; full run `0 failed`, `≥ 280 passed`; exit codes 0.

**Step 2.3 — `express_booking.py` (earliest slot + seam)**
- **Files touched:** `express_booking.py`, `tests/test_express_booking.py`
- **Exact tasks:** implement §2.4. Tests (≥ 18; mocked `DAY_WINDOW_FN`/`AVAILABILITY_FN`, fixed clock):
  1. Today has a future slot → today's offer, `earliest_start` is the minimum slot.
  2. Today is fully booked → the next open day.
  3. Closed days are skipped **without** any availability read (call-count spy).
  4. No slot within the 14-day horizon → `None`, with ≤ 15 day iterations.
  5. `window_open/close` = min open / max close of a two-window day.
  6. The service is passed to availability.
  7. `slot_button_id` comes from the existing builder.
  8–10. `build_express_body` for today / tomorrow / `Wed, 3 Dec` equals the exact §2.4 text and is ≤ 1024.
  11. Buttons are exactly 3, in order `Book …`, `Other Date & Time`, `Change Treatment`, with ids `<slot id>`, `exp_other`, `exp_treatment`.
  12. `Book 2:00 PM` / `Book Tom 10:00 AM` / `Book Wed 10:00 AM` titles are exact and ≤ 20.
  13. `send_express_screen` uses the treatment context's service when still active, else General Consultation.
  14. A stale/inactive context service falls back to General Consultation.
  15. It sets the session service and registers the offered slot (spies), before sending.
  16. No offer → returns `False` and sends nothing.
  17. `open_other_date_time` calls the existing date picker exactly once with the selected service.
  18. `open_other_date_time` has a docstring that mentions "Milestone 4".
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_express_booking.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 18 passed`; full run `0 failed`, `≥ 298 passed`; exit codes 0.

**Step 2.4 — Router: express-first entry, stale-copy fix, context carry**
- **Files touched:** `booking_engine.py`, `tests/test_express_router.py`
- **Exact tasks:** apply §2.8 "Step 2.4" edits. Tests (≥ 16; `mock_gs`, `mock_wa`, `tmp_session_db`):
  1. A fresh `express_book` tap with empty session state sends the express screen and **never** contains `slot list refreshed`.
  2. The same via `nudge_book` and via AI `ready_to_book`.
  3. A genuinely stale `slot_<…>` tap still sends the stale message.
  4. A genuinely stale `date_<…>` tap still sends it.
  5. Tapping the express `Book <time>` button reaches the existing booking handler and creates the booking (`mock_gs` write) with the express service, with no stale message (the slot was registered).
  6. With treatment context `Hair Transplant Consultation` the express screen shows it and the booking is created for it, not General Consultation.
  7. With no context → General Consultation.
  8. With a context older than 48 h → General Consultation.
  9. Selecting `svc_<id>` stores the context.
  10. A completed booking clears the context.
  11. A failing context write never breaks `svc_` or booking completion.
  12. `exp_other` calls `express_booking.open_other_date_time` exactly once (spy). The router imports nothing else for this action.
  13. `exp_treatment` calls the existing services menu.
  14. No slots in 14 days → the existing no-slots/waitlist path runs, not the stale message.
  15. `BUTTON_ID_PATTERN` fullmatches `exp_other`, `exp_treatment` and still matches all legacy ids; non-matches per §2.8.
  16. Priority regression (parametrized ×4): emergency, doctor `#`, active booking-state text, `BUTTON_ID_PATTERN` ids never invoke the AI hook.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_express_router.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 16 passed`; full run `0 failed`, `≥ 314 passed`; exit codes 0. Edited pre-existing `express_book` tests are logged in `SPRINT3_TEST_CHANGES.md`.

**Step 2.5 — Copy polish: names, decluttered lists, titles, placeholders**
- **Files touched:** `booking_engine.py`, `google_services.py` (only if `SYMBOLS` shows hardcoded literals there; else untouched), `tests/test_copy_polish.py`; `tests/test_ux_invariants.py` is extended (MODIFY)
- **Exact tasks:** apply §2.8 "Step 2.5" and §2.3(c). Tests (≥ 14):
  1. A patient named `"Hamdan N"` is greeted `Hi Hamdan!` in every greeting site, and `Leads`/`Bookings` writes still receive `"Hamdan N"`.
  2. An emoji-only name → no name in the greeting.
  3. Date-list rows have **no** `description` key.
  4. Time-list rows have **no** `description` key.
  5. No list in any driven flow has the same non-empty description on all rows.
  6. Treatment `"Teeth whitening consultation"` → title `Teeth whitening` (≤ 24, no `consulta`), description = the full name.
  7. A short name → unchanged title and the existing description.
  8. A single 30-letter word → 23 chars + `…`.
  9. Two names that truncate to the same title both appear, with different descriptions.
  10. A scan of `booking_engine.py` and `google_services.py` source finds none of `+91-98470-00000`, `Your+Clinic+Name`, `Your Clinic Name`.
  11. With the three env vars blank: no helpline line, no maps line, and the name is `our clinic`.
  12. With the three env vars set: the boarding-pass card shows them exactly.
  13. The invariants test now asserts every list-row title ≤ 24 across all flows.
  14. The invariants test asserts the helpline appears only in the boarding-pass card.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_copy_polish.py tests\test_ux_invariants.py -q; venv\Scripts\python.exe -m pytest -q; Select-String -Path booking_engine.py,google_services.py -Pattern "98470-00000","Your\+Clinic\+Name","Your Clinic Name" -SimpleMatch | Measure-Object | ForEach-Object { "LITERALS_LEFT=" + $_.Count }
```
- **Pass criteria:** first run `≥ 14 passed`; full run `0 failed`, `≥ 328 passed`; the last command prints `LITERALS_LEFT=0`; exit codes 0.

---

### Milestone 3: Zero-Leak Voice Note & Photo Lead Capture

**Step 3.1 — Webhook extraction of media messages**
- **Files touched:** `main.py`, `tests/test_media_extraction.py`
- **Exact tasks:** implement §2.9 (3.1 part). Tests (≥ 9; fixtures built with `make_webhook_payload`):
  1. `audio` with `voice: true` → `media_type="audio"`, `is_voice=True`.
  2. `audio` without `voice` → `is_voice=False`.
  3. `image` with a caption → `caption` set.
  4. `video` and `document` (with and without caption).
  5. A plain text message → `media_type is None`, `caption == ""`, and all pre-existing fields identical to before.
  6. `sticker`, `location`, `contacts`, `reaction` → dropped as today (no media type).
  7. A status-only payload and a malformed body → no exception.
  8. The sender phone and profile name are extracted for media exactly as for text.
  9. The extracted message id (`wamid`) is present for media.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_media_extraction.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 9 passed`; full run `0 failed`, `≥ 337 passed`; exit codes 0.

**Step 3.2 — Lead note append + media intake module**
- **Files touched:** `google_services.py`, `media_intake.py`, `tests/test_media_intake.py`
- **Exact tasks:** implement §2.3(b) and §2.10 (`media_intake.py`). Tests (≥ 16; mocked worksheet, `httpx` blocked, `tmp_session_db`, patched monotonic clock):
  1. `upsert_lead(concern_mode="append")` on a new phone writes just the note.
  2. On an existing lead with a concern it appends ` | Sent photo`.
  3. Repeating the same note does not duplicate it.
  4. The stored text is capped to the last 250 chars.
  5. The default mode (`replace`) behaves exactly as in Sprint 1 (regression).
  6. An invalid mode → `ValueError("invalid_concern_mode")` before any I/O.
  7. Lead status never downgrades (`Booked` stays `Booked`) when media arrives.
  8. `media_note` strings for all 5 variants and the caption form (60-char caption cap, total ≤ 120).
  9. An unknown type → `ValueError("invalid_media_type")`.
  10. `build_media_reply` returns the exact three copies and falls back to `en`.
  11. `handle_media_message` sends ONE interactive message with exactly `[Request Callback, Book Consultation]` (ids `ai_human`, `express_book`) in the stored language (`en`, `manglish`, `ml` parametrized), defaulting to `en`.
  12. It upserts the Lead (append mode, `New Enquiry`) and records enquiry activity.
  13. A second media message within 60 s: Lead appended, **no** second reply; after 60 s (patched) a reply is sent again.
  14. A failing `send_ai_buttons` → returns `True`, no exception.
  15. A failing Lead upsert or activity record → the reply is still sent.
  16. `_reset_media_state()` isolates tests (autouse fixture).
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_media_intake.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 16 passed`; full run `0 failed`, `≥ 353 passed`; exit codes 0.

**Step 3.3 — Webhook dispatch + router media entry (security preserved)**
- **Files touched:** `main.py`, `booking_engine.py`, `tests/test_media_router.py`
- **Exact tasks:** implement §2.9 (3.3 part) and `booking_engine.handle_media_entry` (§2.10); extend `tests/test_ux_invariants.py` by adding the media reply to the driven flows only if it costs no extra file (otherwise assert in the new test file). Tests (≥ 12; use `SYMBOLS: SIGN_HELPER` for valid signatures):
  1. A validly signed `image` webhook → `handle_media_entry` runs once → one interactive reply and one Lead write.
  2. A validly signed `audio` voice-note webhook → Lead note `Sent voice note`.
  3. An **unsigned / badly signed** media webhook → rejected exactly as for text (same status code), nothing handled.
  4. The same `wamid` delivered twice → handled once (one reply, one Lead write).
  5. A doctor-number sender's media → no reply, no Lead write.
  6. An image caption containing an emergency keyword → the existing emergency reply is sent, `media_intake` is not called.
  7. A caption without emergency words → the media reply, and the Lead note includes the caption (≤ 60 chars).
  8. A media message during an active booking state does not alter the booking session state.
  9. `sticker`/`location` payloads are still silently ignored (no reply, no Lead write).
  10. A text message still follows the unchanged router path (regression; AI hook not invoked for media).
  11. A media message from a phone with a `Callback Requested`/`Booked` lead does not downgrade its status.
  12. After a media message and 15+ minutes of silence (via the Sprint 2 nudge pass with a patched clock) the abandoned-enquiry nudge is sent once.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_media_router.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** first run `≥ 12 passed`; full run `0 failed`, `≥ 365 passed`; exit codes 0. `git diff main.py` shows only the extraction additions and the media dispatch branch; the HMAC and dedup code is byte-identical.

**Step 3.4 — Live smoke test (manual, server running)**
- **Files touched:** none
- **Exact tasks:**
  1. Set `CLINIC_DISPLAY_NAME`, `CLINIC_HELPLINE`, `CLINIC_MAPS_URL` in `.env` (UTF-8). Start `venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1`.
  2. From a real WhatsApp test number: say `hi` → 2-button greeting with your first name and clinic name, no helpline. Tap `Book Consultation` → the express screen (earliest slot, window, 3 buttons), **no** "slot list refreshed". Tap `Other Date & Time` → the decluttered date list (no repeated subtitles); check treatment titles ≤ 24 chars with no mid-word cut.
  3. Ask `hair transplant cheyyumbol pain undo?` → a natural Manglish comfort answer with only `Book Consultation`. Tap it → the express screen names the hair-transplant service.
  4. Book the express slot → the boarding-pass card (no buttons, helpline once, the "Plans change?" line last). Type `cancel` → the existing cancel flow starts.
  5. Create a booking for tomorrow and force the reminder (temporarily set the reminder window or edit the booking time) → the 3-button reminder; tap `Confirm Visit` → the warm reply and the `reminder_confirmed_at` cell is filled in `Bookings`.
  6. Send a voice note, then a photo, then `ask a human please` → the media bubble (once for rapid media), a `Leads` row with `Sent voice note | Sent photo`, and the `Request Callback` tap alerting reception once.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** `0 failed`, `≥ 365 passed`; the user confirms every observation in tasks 2–6; the server log has no `ERROR` lines from `ux_copy`, `express_booking`, `media_intake`, `scheduler`, or `ai_enquiry` (WARNING `nudge_hook_failed`/`treatment_ctx_failed` should not appear either).
