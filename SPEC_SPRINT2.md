# Feature Specification: WhatsApp Clinic Bot — Sprint 2 (Reliability Hardening + 15-Minute Abandoned-Enquiry Nudge)

> **Executor directives (read first, apply to every step)**
> - Root directory = the existing bot repo root (post-Sprint 1, **89 passing tests**). Shell = **PowerShell** on Windows 11. Python = `venv\Scripts\python.exe` (always `venv\Scripts\python.exe -m ...`). Use `curl.exe`, not the PowerShell alias.
> - **Runtime is Python 3.9+.** Every NEW module starts with `from __future__ import annotations`. Pydantic v2 models use `Optional[X]` / `List[X]` / `Dict[K, V]` (never `X | None` or `list[X]` in a Pydantic model). No `match`, no `asyncio.TaskGroup`.
> - Before writing code against **gspread, requests/urllib3 `Retry`/`HTTPAdapter`, pydantic-settings, pytest-asyncio, sqlite3 (`INSERT ... ON CONFLICT`)**, query the **`context7` MCP** for current syntax. `playwright` MCP is **not used** in this sprint.
> - Do steps in order. Do not start step N+1 until step N's verification meets its pass criteria. If a verification fails, fix only the files listed in that step.
> - `SYMBOLS.md` (created in Sprint 1) is the symbol map. Step 1.1 appends a **"Sprint 2"** section to it. After Step 1.1, never guess an existing name; read it from `SYMBOLS.md`.
> - **No refactors.** Every line outside the edits named in §2 stays byte-identical. The 89 existing tests must keep passing at every step (the baseline is a floor, not a target).
> - Test totals below are **lower bounds** (`≥`), cumulative on top of 89. Extra tests are fine; failing or missing ones are not.

---

## 1. Objective & Scope

- **Goal:** When the AI enquiry module answers an `enquiry` turn, the phone is recorded in a new SQLite table. If the user stays silent for `NUDGE_DELAY_MINUTES` (default 15) and the enquiry is still inside WhatsApp's 24-hour free-form window (max age 23 h), the scheduler sends ONE interactive button message (`Book Consultation` / `Request Callback` / `Not Now`) in the user's language, at most once per enquiry cycle. Button taps are routed by `BUTTON_ID_PATTERN` to existing booking, Lead-callback, or polite-close flows, and every terminal action suppresses further nudges. Sprint 2 also hardens Google Sheets calls against transient socket drops and fixes a latent scheduler metric key mismatch.

- **Chosen Stack & Rationale (no new runtime dependencies):**
  - Existing: Python 3.9+, FastAPI 0.115, Pydantic v2 + `pydantic-settings`, `httpx`, `gspread`, SQLite (WAL).
  - `requests` and `urllib3` are already installed transitively by `gspread`/`google-auth`. `urllib3.util.retry.Retry` and `requests.adapters.HTTPAdapter` are used directly. **`allowed_methods` requires urllib3 ≥ 1.26**; Step 1.1 records the installed version and STOPs if it is lower.
  - SQLite `INSERT ... ON CONFLICT DO UPDATE` (needs SQLite ≥ 3.24; Python 3.9 on Windows bundles ≥ 3.31).
  - New module `nudge.py` holds all nudge copy, payloads and tap handlers, so `booking_engine.py` and `scheduler.py` stay thin.

- **Decisions made (change here before building if you disagree):**
  1. **Suppression is permanent and sticky per phone** (as written in your brief). A user who booked, requested a callback, or tapped `Not Now` is never nudged again, even after a later enquiry. `record_enquiry_activity` never clears `suppressed`.
  2. **Intent-based hooks live in `ai_enquiry.py`, not `booking_engine.py`.** The router only receives a boolean from `handle_free_text`, so it cannot know the intent. The 3 small additions to `handle_free_text`/`handle_ai_human_button` preserve their signatures, so Sprint 1 tests and the router's call site are untouched. Router-owned events (booking completion, `nudge_*` taps) are hooked in `booking_engine.py` as you specified.
  3. `suppress_nudge` on a phone with no row **inserts a suppressed row** (epoch sentinel `last_enquiry_at`), so someone who booked without ever enquiring is never nudged later.
  4. The Malayalam-script language `ml` gets its own Malayalam copy (you specified English and Manglish only). Button titles stay in English for all languages.
  5. The nudge body does not quote `concern_summary` (model-written text reads robotic when embedded). It is stored for staff and analytics only.
  6. No quiet hours: a nudge goes out `delay` minutes after the enquiry, even at night. (Easy follow-up if you want it.)

- **Out of Scope (must NOT build):**
  - Multiple nudges per cycle, a second reminder, WhatsApp template (HSM) messages for enquiries older than 23 h, quiet-hours logic.
  - Purging old `enquiry_nudges` rows, admin UI, doctor commands for nudges.
  - Any change to `Bookings`/`Waitlist`/`FollowUps`/`Services`/`Calendar_Settings` logic, emergency routing, doctor `#` commands, or existing `BUTTON_ID_PATTERN` ids.
  - Changing the Sprint 1 AI prompt, schema, or Groq contract.
  - Wrapping *existing* untouched `gspread` calls in `asyncio.to_thread` (the retry adapter is transport-level only).

---

## 2. File Manifest & Exact Interfaces

### 2.0 Nudge lifecycle (state-transition diagram)

```
                          (no row)
                             |
        AI answers `enquiry` turn: record_enquiry_activity()
                             v
   +-------------------> PENDING  <-------------------------------+
   |   new enquiry         |  (suppressed=0, nudge_sent_at=NULL)  |
   |   timer restarts      |                                      |
   |                       | now - last_enquiry_at >= delay       |
   |                       |   AND < 23h, scheduler cycle runs    |
   |                       v                                      |
   |                      DUE ----(older than 23h)----> EXPIRED (never sent; row stays inert)
   |                       |
   |           send_nudge() OK -> mark_nudge_sent()
   |           send fails  -> stays DUE, retried next cycle (until it expires)
   |                       v
   |                     SENT (nudge_sent_at set)
   |                       |
   |    +------------------+---------------------+---------------------+
   |    | nudge_book       | nudge_callback      | nudge_later         | user types a new enquiry
   |    v                  v                     v                     |
   |  SUPPRESSED         SUPPRESSED            SUPPRESSED              |
   |  + express_book     + Lead=Callback Req.  + warm reply            |
   |    flow               + reception alert                           |
   |                       + ack text                                  |
   +-------------------------------------------------------------------+

   Any state (PENDING / DUE / SENT) --> SUPPRESSED when:
       intent == ready_to_book | handoff_human | human_handoff | `ai_human` tap
       | booking completed | any nudge_* tap
   SUPPRESSED is terminal (sticky).
```

Data flow: `ai_enquiry.handle_free_text` → `session_store.record_enquiry_activity` → (scheduler `run_cycle` → `run_nudge_pass` → `session_store.get_due_enquiry_nudges` → `nudge.send_nudge` → `whatsapp_client.send_ai_buttons` → `session_store.mark_nudge_sent`) → user taps → `booking_engine` router (`BUTTON_ID_PATTERN`) → `nudge.handle_*` / `express_book`.

### 2.1 `.env.example` — MODIFY (append exactly; file must stay UTF-8 so `₹` survives)

```dotenv
# --- Sprint 2: abandoned-enquiry nudge ---
NUDGE_ENABLED=true
NUDGE_DELAY_MINUTES=15
# Optional. Shown in the nudge only if non-empty, e.g. ₹300
CONSULTATION_FEE_LABEL=
```

### 2.2 `config.py` — MODIFY (add three fields to the existing settings class; follow its style)

```python
nudge_enabled: bool = True
nudge_delay_minutes: int = Field(15, ge=1, le=1379)      # must stay < 23 h (1380 min) so a nudge can ever be due
consultation_fee_label: str = ""                         # validator: strip(); max 24 chars else ValueError
```
Failure modes: `NUDGE_DELAY_MINUTES=0` or `1380` → `pydantic.ValidationError` at startup. A fee label longer than 24 chars → `ValidationError`. The existing settings `env_file_encoding` must be `"utf-8"` (verify; if it is not, set it. This is the only permitted change to existing config lines).

### 2.3 `google_services.py` — MODIFY (retry adapter only; no existing function body changes)

```python
from typing import Any, Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

GSPREAD_RETRY_TOTAL = 3
GSPREAD_RETRY_BACKOFF = 0.5
GSPREAD_RETRY_STATUSES = (429, 500, 502, 503, 504)
GSPREAD_RETRY_METHODS = ("GET", "POST", "PUT")

def build_gspread_retry() -> Retry: ...
    # Retry(total=3, backoff_factor=0.5, status_forcelist=[429,500,502,503,504],
    #       allowed_methods=["GET","POST","PUT"], raise_on_status=False, respect_retry_after_header=True)
    # raise_on_status=False is REQUIRED: after retries are exhausted the last HTTP response is returned,
    # so gspread still raises its own APIError exactly as before (not requests.RetryError).
def _get_gspread_session(client: Any) -> Optional[requests.Session]: ...
    # gspread >= 6: client.http_client.session ; gspread 5.x: client.session ; else None
def _mount_retry_adapter(client: Any) -> Optional[requests.Session]: ...
    # Idempotent. Mounts ONE HTTPAdapter(max_retries=build_gspread_retry()) on "https://" and "http://".
    # Marks the adapter with attribute `_clinic_retry = True`; if both prefixes already carry the mark, do nothing.
    # If no session is found: logger.warning("gspread_retry_not_mounted") and return None. Never raises.
```
Edit location: call `_mount_retry_adapter(<client>)` on the line immediately after every place the gspread client is created or re-created (`GSPREAD_CLIENT_FACTORY` in SYMBOLS.md; include any re-authentication path).

Notes: `AuthorizedSession` subclasses `requests.Session`, so `mount` works. `RemoteDisconnected` surfaces as a connection/read error that `total=3` covers. `POST`/`PUT` are included as you specified (see the duplicate-write risk in §3).

### 2.4 `scheduler.py` — MODIFY

**(a) Metric key fix (Step 1.3).** Canonical key = `confirmed_bookings`.
```python
def _normalize_metrics(raw: Dict[str, Any]) -> Dict[str, Any]: ...
    # Returns a copy. Rule: if "confirmed_bookings" present -> keep it;
    # elif "total_confirmed" present -> copy its value into "confirmed_bookings".
    # Then delete "total_confirmed" from the copy. Missing both -> "confirmed_bookings" = 0.
    # Never raises on a missing key. A non-numeric value -> logger.warning and 0.
```
Every ROI/summary consumer in `scheduler.py` must read metrics only through `_normalize_metrics(...)` and only use the key `confirmed_bookings`. Do NOT edit the producer if it lives outside `scheduler.py`.

**(b) Nudge pass (Step 3.2).**
```python
NUDGE_MAX_PER_CYCLE = 20
NUDGE_SEND_GAP_S = 0.3

@dataclass
class NudgeStats:
    due: int = 0
    sent: int = 0
    failed: int = 0

async def run_nudge_pass(now: Optional[datetime] = None) -> NudgeStats: ...
```
`run_cycle()` gains one block at its END (existing jobs run first, untouched):
```python
if settings.nudge_enabled:           # read settings at call time, not import time
    try:
        <run run_nudge_pass using the SAME sync/async bridging style the existing run_cycle uses (SYMBOLS: RUN_CYCLE_KIND, ASYNC_BRIDGE)>
    except Exception:
        logger.exception("nudge_pass_failed")
```
`run_nudge_pass` algorithm (exact):
1. Non-blocking re-entrancy guard: module-level `_NUDGE_GUARD = threading.Lock()`; `if not _NUDGE_GUARD.acquire(blocking=False): return NudgeStats()`; always release in `finally`.
2. `candidates = session_store.get_due_enquiry_nudges(settings.nudge_delay_minutes, now=now, limit=NUDGE_MAX_PER_CYCLE)`; `stats.due = len(candidates)`.
3. For each candidate, in order: `ok = await nudge.send_nudge(c)`. If `ok`: `session_store.mark_nudge_sent(c.phone)`; `stats.sent += 1`. Else: `logger.warning("nudge_send_failed phone=%s", mask)`; `stats.failed += 1` (**do not** mark; it is retried next cycle until it ages out). Then `await asyncio.sleep(NUDGE_SEND_GAP_S)`. A per-candidate exception is caught, logged, counted as failed, and the loop continues.
4. Log one INFO line: `nudge_pass due=%d sent=%d failed=%d`. Return `stats`.

### 2.5 SQLite — `session_store.py` — MODIFY

Migration (idempotent; add to the SAME init function that already creates `sessions`, `missed_calls`, `ai_history` — `SESSION_INIT_FN`; no second init path; existing tables untouched, so no data loss):

```sql
CREATE TABLE IF NOT EXISTS enquiry_nudges (
    phone           TEXT PRIMARY KEY,
    whatsapp_name   TEXT NOT NULL DEFAULT '',
    language        TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en','ml','manglish')),
    concern_summary TEXT NOT NULL DEFAULT '',
    last_enquiry_at TEXT NOT NULL,                 -- UTC, format 'YYYY-MM-DDTHH:MM:SS' (fixed width => lexicographic compare is valid)
    nudge_sent_at   TEXT,                          -- NULL until sent
    suppressed      INTEGER NOT NULL DEFAULT 0 CHECK (suppressed IN (0,1))
);
CREATE INDEX IF NOT EXISTS idx_enquiry_nudges_due
    ON enquiry_nudges (suppressed, nudge_sent_at, last_enquiry_at);
```

Public interface (sync; reuse the module's existing connection helper `SESSION_CONN`; same commit style; every method is one transaction):

```python
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

NUDGE_DEFAULT_DELAY_MINUTES = 15
NUDGE_MAX_AGE_HOURS = 23
NUDGE_EPOCH_SENTINEL = "1970-01-01T00:00:00"
NUDGE_LANGUAGES = ("en", "ml", "manglish")

@dataclass(frozen=True)
class NudgeCandidate:
    phone: str
    whatsapp_name: str
    language: str
    concern_summary: str
    last_enquiry_at: str

def record_enquiry_activity(phone: str, whatsapp_name: str, language: str, concern_summary: str,
                            *, now: Optional[datetime] = None) -> None: ...
def suppress_nudge(phone: str) -> None: ...
def get_due_enquiry_nudges(delay_minutes: int = 15, max_age_hours: int = 23,
                           *, now: Optional[datetime] = None, limit: int = 50) -> List[NudgeCandidate]: ...
def mark_nudge_sent(phone: str, *, now: Optional[datetime] = None) -> bool: ...
def get_enquiry_language(phone: str) -> str: ...      # stored language, or "en" when no row
```

Exact semantics:
- **Normalisation:** `phone = re.sub(r"\D", "", phone)`; empty → `ValueError("invalid_phone")`. `language` not in `NUDGE_LANGUAGES` → `ValueError("invalid_language")` (raised before any I/O). `whatsapp_name` truncated to 80, `concern_summary` to 120. `now` defaults to `datetime.now(timezone.utc)`; all stored times are UTC formatted `%Y-%m-%dT%H:%M:%S`.
- **`record_enquiry_activity`** — one statement:
  ```sql
  INSERT INTO enquiry_nudges (phone, whatsapp_name, language, concern_summary, last_enquiry_at, nudge_sent_at, suppressed)
  VALUES (:phone, :name, :lang, :concern, :now, NULL, 0)
  ON CONFLICT(phone) DO UPDATE SET
      whatsapp_name   = CASE WHEN excluded.whatsapp_name   <> '' THEN excluded.whatsapp_name   ELSE enquiry_nudges.whatsapp_name   END,
      language        = excluded.language,
      concern_summary = CASE WHEN excluded.concern_summary <> '' THEN excluded.concern_summary ELSE enquiry_nudges.concern_summary END,
      last_enquiry_at = excluded.last_enquiry_at,
      nudge_sent_at   = NULL;
  ```
  `nudge_sent_at = NULL` is the "brand-new enquiry after a prior cycle" reset (a pending row is already NULL, so it is equivalent). `suppressed` is **never** modified on conflict.
- **`suppress_nudge`**: `INSERT ... (phone, '', 'en', '', NUDGE_EPOCH_SENTINEL, NULL, 1) ON CONFLICT(phone) DO UPDATE SET suppressed = 1`. Idempotent.
- **`get_due_enquiry_nudges`**: `delay_minutes < 1` or `max_age_hours < 1` → `ValueError("invalid_window")`. With `cutoff_due = now - delay_minutes` and `cutoff_age = now - max_age_hours`:
  `WHERE suppressed = 0 AND nudge_sent_at IS NULL AND last_enquiry_at <= :cutoff_due AND last_enquiry_at > :cutoff_age ORDER BY last_enquiry_at ASC LIMIT :limit`. (This is `now - last >= delay` and `now - last < max_age`, strictly inside the 24 h window.)
- **`mark_nudge_sent`**: `UPDATE enquiry_nudges SET nudge_sent_at = :now WHERE phone = :phone AND nudge_sent_at IS NULL AND suppressed = 0`; returns `cursor.rowcount == 1`. A second call returns `False` (at-most-once).

### 2.6 `ai_enquiry.py` — MODIFY (three additions; signatures and return values unchanged)

All three calls are wrapped as `try: ... except Exception: logger.warning("nudge_hook_failed", exc_info=True)`, so the user reply is never affected.
1. In `handle_free_text`, right after the successful `send_ai_buttons` and the two `append_ai_turn` calls (Sprint 1 step 8), when `reply.intent == "enquiry"` and not `handoff_human`: `session_store.record_enquiry_activity(phone, whatsapp_name, reply.language, reply.concern_summary)`. (`out_of_scope` does NOT record.)
2. In `handle_free_text`, at Sprint 1 step 5 (right after the Lead upsert is scheduled), when `reply.intent == "ready_to_book"` or `reply.handoff_human` or `reply.intent == "human_handoff"`: `session_store.suppress_nudge(phone)`. This runs even if the later bubble send fails.
3. In `handle_ai_human_button`, after the Lead upsert is scheduled: `session_store.suppress_nudge(phone)`.

### 2.7 `nudge.py` — CREATE

```python
from __future__ import annotations
from typing import Dict, List, Tuple
import session_store, whatsapp_client
from session_store import NudgeCandidate

NUDGE_BTN_BOOK = "nudge_book"
NUDGE_BTN_CALLBACK = "nudge_callback"
NUDGE_BTN_LATER = "nudge_later"
NUDGE_BUTTONS: List[Dict[str, str]] = [
    {"id": NUDGE_BTN_BOOK,     "title": "Book Consultation"},   # 17 chars
    {"id": NUDGE_BTN_CALLBACK, "title": "Request Callback"},    # 16 chars
    {"id": NUDGE_BTN_LATER,    "title": "Not Now"},             # 7 chars
]

def first_name(whatsapp_name: str) -> str: ...
    # first whitespace token; kept only if it matches ^[A-Za-zഀ-ൿ][A-Za-zഀ-ൿ.'-]{0,19}$ else "".
def build_nudge_body(language: str, whatsapp_name: str, fee_label: str) -> str: ...
    # language not in (en, ml, manglish) -> treated as "en". Templates below. Result <= 1024 chars.
def build_nudge_message(c: NudgeCandidate, fee_label: str) -> Tuple[str, List[Dict[str, str]]]: ...
    # returns (body, NUDGE_BUTTONS copy)
async def send_nudge(c: NudgeCandidate) -> bool: ...
    # settings = current settings. ONE call: whatsapp_client.send_ai_buttons(c.phone, body, buttons). True on success.
    # Catches Exception -> logger.warning (phone masked) -> False. Never raises.
def callback_ack_text(language: str) -> str: ...
def later_text(language: str) -> str: ...
async def handle_nudge_callback(phone: str, whatsapp_name: str) -> None: ...
async def handle_nudge_later(phone: str) -> None: ...
```

**Copy (exact).** `{n}` = `" " + first_name` or `""`; `{fee}` sentence only when `fee_label` is non-empty after strip, otherwise the empty string (no stray double spaces; the builder collapses `"  "` to `" "`).

| Lang | Nudge body |
|---|---|
| `en` | `Hi{n}! 👋 Just checking in on your enquiry. Would you like to book a consultation with our doctor?{fee} Tap below and I'll set it up, or ask me anything else.` with `{fee}` = ` The consultation fee is {fee_label}.` |
| `manglish` | `Hi{n}! 👋 Ningalude enquiry kandirunnu. Doctor-ne kananulla consultation book cheyyano?{fee} Thazhe tap cheyyuka, allenkil ethenkilum samshayam undenkil chodichottoo.` with `{fee}` = ` Consultation fee {fee_label} aanu.` |
| `ml` | `നമസ്കാരം{n}! 👋 നിങ്ങളുടെ enquiry ഞങ്ങൾ കണ്ടു. ഡോക്ടറെ കാണാൻ ഒരു consultation ബുക്ക് ചെയ്യണോ?{fee} താഴെ tap ചെയ്യൂ, അല്ലെങ്കിൽ എന്ത് സംശയവും ചോദിക്കാം.` with `{fee}` = ` Consultation fee {fee_label} ആണ്.` |

| Lang | `later_text` (sent after `Not Now`) | `callback_ack_text` (sent after `Request Callback`) |
|---|---|---|
| `en` | `No worries! 😊 Message anytime if you have questions.` | `Thank you! 🙏 Our reception team will call you shortly.` |
| `manglish` | `Kuzhappamilla! 😊 Ethenkilum samshayam undenkil eppozhum message ayakkoo.` | `Thank you! 🙏 Reception team ningale udane vilikkum.` |
| `ml` | `കുഴപ്പമില്ല! 😊 എന്തെങ്കിലും സംശയം ഉണ്ടെങ്കിൽ എപ്പോൾ വേണമെങ്കിലും മെസ്സേജ് ചെയ്യൂ.` | `നന്ദി! 🙏 ഞങ്ങളുടെ reception team ഉടൻ നിങ്ങളെ വിളിക്കും.` |

**WhatsApp payload produced by `send_ai_buttons` for an `en` candidate with fee `₹300` (reference; Sprint 1 builds it, do not hand-build it):**
```json
{
  "messaging_product": "whatsapp",
  "to": "919876543210",
  "type": "interactive",
  "interactive": {
    "type": "button",
    "body": {"text": "Hi Anu! 👋 Just checking in on your enquiry. Would you like to book a consultation with our doctor? The consultation fee is ₹300. Tap below and I'll set it up, or ask me anything else."},
    "action": {"buttons": [
      {"type": "reply", "reply": {"id": "nudge_book",     "title": "Book Consultation"}},
      {"type": "reply", "reply": {"id": "nudge_callback", "title": "Request Callback"}},
      {"type": "reply", "reply": {"id": "nudge_later",    "title": "Not Now"}}
    ]}
  }
}
```

**Handlers (exact):**
- `handle_nudge_callback(phone, whatsapp_name)`: `lang = session_store.get_enquiry_language(phone)`. Then, in this order, each step wrapped so a failure never blocks the next: (1) `session_store.suppress_nudge(phone)`; (2) schedule via the Sprint 1 tracker (`SYMBOLS: AI_SPAWN_FN`, i.e. `ai_enquiry._spawn`) `google_services.upsert_lead(phone, whatsapp_name, status="Callback Requested")`; (3) `await ai_enquiry._alert_reception(phone, whatsapp_name, "Requested callback via follow-up nudge")` (`SYMBOLS: AI_ALERT_FN`; a blank `RECEPTION_ALERT_PHONE` is already handled inside it); (4) send `callback_ack_text(lang)` via the existing text sender (`SYMBOLS: WA_SEND_TEXT`). Never raises.
- `handle_nudge_later(phone)`: `suppress_nudge(phone)`, then send `later_text(get_enquiry_language(phone))` via `WA_SEND_TEXT`. Never raises.
- `nudge_book` has no handler function. The router suppresses and then re-dispatches `express_book` (§2.8).

### 2.8 `booking_engine.py` — MODIFY (three small edits; nothing else)

1. `BUTTON_ID_PATTERN`: add `nudge_book|nudge_callback|nudge_later` to the alternation (existing alternatives untouched).
2. Button dispatch (inside the existing `BUTTON_ID_PATTERN` branch; use the local names for phone/name from `SYMBOLS.md`):
   - `nudge_book` → `session_store.suppress_nudge(phone)`, then run the **exact same code path** that `express_book` runs today (call `BUTTON_DISPATCH_FN` with the id `express_book` and the same other arguments).
   - `nudge_callback` → `await nudge.handle_nudge_callback(phone, name)`
   - `nudge_later` → `await nudge.handle_nudge_later(phone)`
3. At `BOOKING_DONE_ANCHOR`, next to the Sprint 1 `reset_ai_history` / `mark_lead_booked` lines, add `session_store.suppress_nudge(phone)` inside `try/except Exception: logger.warning(...)`.

---

## 3. Edge Cases & Invariants

- **At-most-once per cycle:** `mark_nudge_sent` is an atomic conditional UPDATE (`nudge_sent_at IS NULL AND suppressed = 0`); a second call returns `False`. The `_NUDGE_GUARD` lock stops overlapping `run_cycle`s from double-sending.
- **Send failure ≠ lost nudge:** a failed send leaves the row DUE, and it is retried on the next cycle until it ages past 23 h. The failure is logged at WARNING and the scheduler never crashes (per-candidate try/except plus the outer `try/except` in `run_cycle`).
- **24-hour window:** only enquiries with `last_enquiry_at` strictly within the last 23 h are eligible; older rows are inert (no template fallback this sprint).
- **Real latency = delay + scheduler interval.** A nudge is sent on the first cycle after the 15-minute mark. Step 1.1 records `CYCLE_INTERVAL` in `SYMBOLS.md`. If it is more than a few minutes, tell the user (do not change it).
- **Sticky suppression:** `suppressed` is only ever set to 1 by code. Nothing sets it back to 0. `record_enquiry_activity` never touches it.
- **Timer semantics:** each new enquiry turn restarts the 15-minute timer; the user must be silent for 15 minutes since their LAST recorded enquiry.
- **Async/DB safety:** the SQLite methods are short sync calls using the module's existing connection pattern (WAL). The scheduler's `await asyncio.sleep(NUDGE_SEND_GAP_S)` keeps bursts ≤ 20 messages per cycle. `nudge.py` never calls blocking gspread directly (Lead upserts use the Sprint 1 async `google_services.upsert_lead` through the tracked-task helper).
- **Hook safety:** every Sprint 2 hook in `ai_enquiry.py` and `booking_engine.py` is wrapped in try/except with a WARNING log. A nudge-tracking failure can never block a reply, a booking, or an alert.
- **Retry adapter risk (as requested):** `POST` is in `allowed_methods`. If a write (e.g. `append_row` into `Bookings`) reaches Google but the response is lost with `RemoteDisconnected`, the retry can append a **duplicate row**. The Sprint 1 `Leads` upsert is protected (lookup-then-write under a lock, and `update` is idempotent), but `Bookings`/`Waitlist` appends are not. This is accepted per the brief, and the user should keep it in mind when reading duplicate-row reports.
- **Backoff blocking:** urllib3 sleeps (≈ 0.5–2 s) happen in the calling thread. For any *pre-existing* synchronous gspread call that runs directly in the event loop, a retry can briefly block it. Do not "fix" this in this sprint.
- **Retry adapter correctness:** `raise_on_status=False` preserves gspread's own `APIError` behaviour after exhausted retries. A `RetryError` leaking out is a test failure.
- **Metric fix:** `_normalize_metrics` accepts either key, always emits `confirmed_bookings`, and never raises on missing keys (ROI shows `0` confirmed instead of crashing).
- **Config validation:** `NUDGE_DELAY_MINUTES` ∈ [1, 1379]; a blank fee label means the fee sentence is omitted entirely. `.env` must be saved as UTF-8 for `₹`.
- **Privacy/logs:** phone numbers in new log lines are masked to the last 4 digits (use `SYMBOLS: MASK_FN` or the Sprint 1 `_mask`). The nudge copy never includes `concern_summary` or any medical detail.
- **Interactive-message limits:** body ≤ 1024 chars, titles ≤ 20 chars, 3 buttons (all enforced by Sprint 1's `send_ai_buttons`).

---

## 4. Sequential Execution Milestones

### Milestone 1: Reliability Hardening & Scheduler Bug Fix

**Step 1.1 — Discovery + config**
- **Files touched:** `config.py`, `.env.example`, `tests/test_config_nudge.py` (+ scaffold: append a "Sprint 2" section to `SYMBOLS.md`)
- **Exact tasks:**
  1. Append the §2.1 block to `.env.example`. Add the §2.2 fields (and the UTF-8 encoding check) to `config.py`.
  2. Run `venv\Scripts\python.exe -m pip show gspread urllib3 requests`. Record the versions. If `urllib3` < 1.26, STOP and report.
  3. Search with `Select-String` (do not read whole files): `total_confirmed`, `confirmed_bookings`, `def run_cycle`, `gspread.` / `service_account` / `authorize` (client creation), `asyncio.run` / `run_coroutine_threadsafe` / `BackgroundScheduler` / `AsyncIOScheduler` (scheduler kind), and the ROI/summary function.
  4. Append to `SYMBOLS.md` a "Sprint 2" table with a row for each key (no `TODO` cells): `GSPREAD_VERSION`, `URLLIB3_VERSION`, `GSPREAD_CLIENT_FACTORY` (file:line of every place a client is created, and whether the session is `client.http_client.session` or `client.session`), `METRIC_PRODUCER` (file:function), `METRIC_CONSUMERS` (every file:line that reads either key), `SUMMARY_FN`, `ROI_FORMULA` (the arithmetic, in words), `RUN_CYCLE_FN`, `RUN_CYCLE_KIND` (`sync` or `async`), `CYCLE_INTERVAL` (seconds/minutes), `ASYNC_BRIDGE` (how sync code awaits async sends, or `n/a`), `AI_ALERT_FN`, `AI_SPAWN_FN` (confirm `ai_enquiry._alert_reception` and `_spawn` exist), plus re-confirm `BUTTON_DISPATCH_FN`, `BUTTON_ID_PATTERN`, `BOOKING_DONE_ANCHOR`, `WA_SEND_TEXT`, `SESSION_INIT_FN`, `SESSION_CONN`, `MASK_FN`.
  5. `tests/test_config_nudge.py` (≥ 6 tests, `monkeypatch.setenv` + a fresh settings instance, never the cached global): defaults (`15`, `True`, `""`); `NUDGE_DELAY_MINUTES=30` parses; `0` and `1380` raise `ValidationError`; `NUDGE_ENABLED=false` parses; `CONSULTATION_FEE_LABEL=" ₹300 "` → `"₹300"`; a 25-char label raises `ValidationError`.
- **Verification command:**
```powershell
venv\Scripts\python.exe -c "import pathlib; t=pathlib.Path('SYMBOLS.md').read_text(encoding='utf-8'); keys=['GSPREAD_VERSION','URLLIB3_VERSION','GSPREAD_CLIENT_FACTORY','METRIC_PRODUCER','METRIC_CONSUMERS','SUMMARY_FN','ROI_FORMULA','RUN_CYCLE_FN','RUN_CYCLE_KIND','CYCLE_INTERVAL','ASYNC_BRIDGE','AI_ALERT_FN','AI_SPAWN_FN']; miss=[k for k in keys if k not in t]; print('SYMBOLS2_OK' if not miss and 'TODO' not in t else 'SYMBOLS2_FAIL '+str(miss))"; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first command prints exactly `SYMBOLS2_OK`; pytest reports `0 failed` and `≥ 95 passed` (89 + 6); exit codes 0.

**Step 1.2 — `gspread` retry adapter**
- **Files touched:** `google_services.py`, `tests/test_gspread_retry.py`
- **Exact tasks:**
  1. Query `context7` for `urllib3.util.retry.Retry` (`allowed_methods`, `raise_on_status`) and `requests.adapters.HTTPAdapter(max_retries=...)`.
  2. Implement §2.3 (constants, `build_gspread_retry`, `_get_gspread_session`, `_mount_retry_adapter`) and insert the mount call after each client creation listed in `SYMBOLS.md: GSPREAD_CLIENT_FACTORY`.
  3. `tests/test_gspread_retry.py` (≥ 9 tests; `time.sleep` patched at `urllib3.util.retry.time.sleep` so no real backoff):
     1. `build_gspread_retry()` has `total=3`, `backoff_factor=0.5`, `status_forcelist` exactly `{429,500,502,503,504}`, `allowed_methods` ⊇ `{GET,POST,PUT}`, `raise_on_status is False`.
     2. Mounting on a fake client with `http_client.session` (a real `requests.Session`) sets `max_retries` on both `get_adapter("https://x")` and `get_adapter("http://x")`.
     3. A legacy fake client with `.session` works the same way.
     4. A client with no session → returns `None`, logs WARNING, no exception.
     5. Mounting twice keeps one adapter instance (idempotent).
     6. With a stdlib `http.server` on `127.0.0.1` (random port, background thread) answering 503, 503, then 200: a `GET` through the mounted session returns 200 after exactly 3 requests.
     7. The same for `POST` (503 then 200).
     8. A server that closes the socket without responding on the first request, then answers 200: the call succeeds (covers `RemoteDisconnected`).
     9. A server that always returns 503: the call returns the 503 `Response` (not `requests.exceptions.RetryError`) after 4 total requests.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_gspread_retry.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first run `≥ 9 passed`; the full run `0 failed`, `≥ 104 passed`; exit codes 0. `git diff google_services.py` shows only added constants/functions plus the one-line mount call(s).

**Step 1.3 — Scheduler metric key fix**
- **Files touched:** `scheduler.py`, `tests/test_scheduler_metrics.py`
- **Exact tasks:**
  1. Implement `_normalize_metrics` (§2.4a). Route every consumer listed in `SYMBOLS.md: METRIC_CONSUMERS` (within `scheduler.py`) through it and rename all reads to `confirmed_bookings`.
  2. `tests/test_scheduler_metrics.py` (≥ 6 tests, calling `SUMMARY_FN` and the ROI arithmetic from `SYMBOLS.md: ROI_FORMULA`):
     1. A dict with only `confirmed_bookings=7` → the summary shows 7 and ROI is computed from 7.
     2. A dict with only legacy `total_confirmed=7` → the identical output as test 1 (regression for the mismatch).
     3. Both keys present with different values → `confirmed_bookings` wins.
     4. Neither key → 0 confirmed, no `KeyError`.
     5. A non-numeric value → 0 plus a WARNING.
     6. `_normalize_metrics` does not mutate its input and never returns `total_confirmed`.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_scheduler_metrics.py -q; venv\Scripts\python.exe -c "import scheduler; print('KEY_OK', scheduler._normalize_metrics({'total_confirmed': 3}))"; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first run `≥ 6 passed`; the second prints `KEY_OK {'confirmed_bookings': 3}` (plus any other keys the dict had; the legacy key must be absent); the full run `0 failed`, `≥ 110 passed`; exit codes 0.

---

### Milestone 2: SQLite Abandoned-Enquiry Nudge Tracking

- **Files touched:** `session_store.py`, `tests/test_enquiry_nudges.py` (+ `tests/conftest.py` only if `tmp_session_db` needs no change; it should not)
- **Exact tasks:**
  1. Add the §2.5 migration to `SESSION_INIT_FN` and implement the five public functions plus `NudgeCandidate` and the constants, exactly per §2.5.
  2. `tests/test_enquiry_nudges.py` (≥ 18 tests, `tmp_session_db`, explicit `now=` values, never real time):
     1. The migration is idempotent (the init function run twice; one table; the index exists).
     2. **Upgrade safety:** build a DB with the OLD schema and sample `sessions`/`missed_calls`/`ai_history` rows, run init, and assert the old rows are unchanged and `enquiry_nudges` exists.
     3. `record` inserts a row with `suppressed=0` and `nudge_sent_at IS NULL`.
     4. A second `record` refreshes `last_enquiry_at`, keeps one row.
     5. An empty name/concern does not overwrite stored values, and a non-empty one does.
     6. `language` is overwritten on a new enquiry.
     7. **Cycle reset:** after `mark_nudge_sent`, a new `record` sets `nudge_sent_at` back to NULL.
     8. `record` never clears `suppressed` (suppress, then record: still 1).
     9. Invalid language → `ValueError("invalid_language")` and no row.
     10. Phone `"+91 98765-43210"` is stored as `919876543210`; an empty digits string → `ValueError("invalid_phone")`.
     11. `suppress_nudge` on an existing row sets 1; on a missing row inserts a suppressed row with the epoch sentinel; it is idempotent.
     12. `get_due`: at exactly 15:00 minutes after → returned (`>=` boundary).
     13. `get_due`: at 14:59 → not returned.
     14. `get_due`: at 22 h 59 m → returned; at exactly 23 h → not returned (`<` boundary).
     15. `get_due` excludes suppressed rows, rows with `nudge_sent_at` set, and sentinel rows.
     16. `get_due` orders oldest first and honours `limit`.
     17. `get_due` with `delay_minutes=0` → `ValueError("invalid_window")`.
     18. `mark_nudge_sent` returns `True` once and `False` the second time; it returns `False` for a suppressed row and for an unknown phone.
     19. `get_enquiry_language` returns the stored value, and `"en"` for an unknown phone.
     20. WAL-mode safety: two sequential connections (per the module's pattern) see each other's committed writes.
- **Verification command:**
```powershell
venv\Scripts\python.exe -c "import session_store as s; print('NUDGE_STORE_OK', s.NUDGE_DEFAULT_DELAY_MINUTES, s.NUDGE_MAX_AGE_HOURS, s.NUDGE_LANGUAGES)"; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first command prints `NUDGE_STORE_OK 15 23 ('en', 'ml', 'manglish')`; pytest `0 failed`, `≥ 128 passed` (110 + 18); exit codes 0. `git diff session_store.py` shows only additions (the migration lines inside the init function, new constants, dataclass, and functions).

---

### Milestone 3: 15-Minute Smart Nudge Loop

**Step 3.1 — `nudge.py` (copy, payloads, tap handlers)**
- **Files touched:** `nudge.py`, `tests/test_nudge.py`
- **Exact tasks:**
  1. Implement §2.7 exactly (copy tables verbatim). Mock `whatsapp_client`, `session_store` (use `tmp_session_db`), `google_services`, and `ai_enquiry._alert_reception`/`_spawn` in tests.
  2. `tests/test_nudge.py` (≥ 16 tests):
     1. `NUDGE_BUTTONS` has 3 entries; ids exactly `nudge_book|nudge_callback|nudge_later`; every title ≤ 20 chars.
     2. `en` body with a name and fee `₹300` equals the exact reference string in §2.7, and contains `₹300`.
     3. `en` body with an empty fee has no "fee" text and no double space.
     4. `manglish` body is the exact template (with and without a fee).
     5. `ml` body is the exact template (with and without a fee).
     6. Every body ≤ 1024 chars, and exactly one intro (the body contains a single `Hi`/`നമസ്കാരം`).
     7. An unknown language falls back to `en`.
     8. `first_name`: `"Anu Raj"` → `Anu`; `"🔥🔥"` → `""`; a 25-letter name → `""`; a Malayalam-script name is kept; an empty string → `""`. With no usable name the body has no stray space before `!`.
     9. `send_nudge` calls `send_ai_buttons` exactly once with `(phone, body, NUDGE_BUTTONS)` and returns `True`.
     10. `send_nudge` returns `False` (no raise) when `send_ai_buttons` raises.
     11. `handle_nudge_later`: suppresses, and sends exactly the `later_text` for the stored language (`en`, `manglish`, `ml` parametrized).
     12. `handle_nudge_callback`: suppresses, schedules the Lead upsert with `status="Callback Requested"`, calls the alert once with text containing `follow-up nudge`, sends the localized ack.
     13. A failing Lead upsert still sends the alert and the ack.
     14. A failing alert still sends the ack.
     15. A failing ack send does not raise.
     16. A blank `RECEPTION_ALERT_PHONE` → no alert send, no exception (callback + ack still happen).
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_nudge.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first run `≥ 16 passed`; the full run `0 failed`, `≥ 144 passed`; exit codes 0.

**Step 3.2 — Scheduler nudge loop**
- **Files touched:** `scheduler.py`, `tests/test_nudge_scheduler.py`
- **Exact tasks:**
  1. Implement `NudgeStats`, `run_nudge_pass`, the constants and the `run_cycle` block (§2.4b), at the END of `run_cycle`.
  2. `tests/test_nudge_scheduler.py` (≥ 11 tests; real `tmp_session_db`; `nudge.send_nudge` mocked; `asyncio.sleep` patched):
     1. One due row, successful send → `sent=1`, `send_nudge` called once, `nudge_sent_at` set (a second pass sends nothing).
     2. A send returning `False` → `failed=1`, `nudge_sent_at` stays NULL, and the next pass retries it.
     3. A send raising an exception → counted failed, the loop continues, the next candidate is sent.
     4. A suppressed row, a not-yet-due row (14 min), and an expired row (23 h 1 m) are never sent.
     5. More than 20 due rows → at most 20 sent in one pass; the rest go next pass.
     6. `NUDGE_ENABLED=false` → `run_cycle` never calls `get_due_enquiry_nudges` (spy) and existing jobs still run.
     7. `NUDGE_DELAY_MINUTES=30` is passed through (a 20-minute-old row is not sent; a 31-minute-old one is).
     8. An exception inside `run_nudge_pass` does not propagate out of `run_cycle`, and the exception is logged.
     9. Re-entrancy: while the guard is held, a concurrent `run_nudge_pass` returns zeroed stats without sending.
     10. The guard is released after an exception (a following pass works).
     11. Existing `run_cycle` behaviour is unchanged when no candidates exist (the pre-existing scheduler tests still pass).
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_nudge_scheduler.py -q; venv\Scripts\python.exe -m pytest -q
```
- **Pass criteria:** the first run `≥ 11 passed`; the full run `0 failed`, `≥ 155 passed`; exit codes 0.

**Step 3.3 — Router + AI hooks, end-to-end**
- **Files touched:** `booking_engine.py`, `ai_enquiry.py`, `tests/test_router_nudge_hooks.py`
- **Exact tasks:**
  1. Apply §2.8 edits 1–3 to `booking_engine.py` and §2.6 additions 1–3 to `ai_enquiry.py`.
  2. `tests/test_router_nudge_hooks.py` (≥ 13 tests; Groq via `httpx.MockTransport`, plus `mock_gs`, `mock_wa`, `tmp_session_db` from Sprint 1):
     1. An AI `enquiry` turn (bubble sent) creates an `enquiry_nudges` row with the reply language and concern summary.
     2. An `out_of_scope` turn creates no row.
     3. A failed `send_ai_buttons` creates no row.
     4. `ready_to_book` → the row is suppressed (even if absent beforehand).
     5. `handoff_human=true` → suppressed (even if the bubble send fails).
     6. The `ai_human` tap → suppressed.
     7. Booking completion → suppressed (alongside the Sprint 1 history reset and `mark_lead_booked`); a failing `suppress_nudge` does not break the booking.
     8. `nudge_book` → suppressed and `express_book`'s handler is invoked (the same mock call as a direct `express_book` tap).
     9. `nudge_callback` → the Lead upsert with `Callback Requested`, the reception alert, the ack text, suppressed.
     10. `nudge_later` → the warm reply text, suppressed, no booking handler called.
     11. `BUTTON_ID_PATTERN` matches the three new ids and still matches all Sprint 1/original ids (parametrized).
     12. A failure inside the `ai_enquiry` nudge hook (patch `record_enquiry_activity` to raise) → the user still gets the AI bubble and `handle_free_text` returns `True`.
     13. **Full lifecycle:** enquiry turn → 16 minutes later `run_nudge_pass` sends one nudge → `nudge_later` tap → a later `run_nudge_pass` sends nothing → a new enquiry does NOT revive it (sticky suppression).
     14. **Priority regression (parametrized ×4):** emergency text, a doctor `#` command, an active booking-state text input and a `BUTTON_ID_PATTERN` id still never invoke `handle_free_text`.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest tests\test_router_nudge_hooks.py -q; venv\Scripts\python.exe -m pytest -q; venv\Scripts\python.exe -c "import re, booking_engine as b; p=b.BUTTON_ID_PATTERN; p=p if hasattr(p,'match') else re.compile(p); print('PATTERN2_OK', all(p.match(x) for x in ['nudge_book','nudge_callback','nudge_later','express_book','ai_human','ai_services']))"
```
- **Pass criteria:** the first run `≥ 13 passed`; the full run `0 failed`, `≥ 168 passed`; the last command prints `PATTERN2_OK True`; exit codes 0. `git diff booking_engine.py` shows ONLY the pattern alternation, the three dispatch branches, and the one completion-hook line. `git diff ai_enquiry.py` shows ONLY the three try/except-wrapped hook calls.

**Step 3.4 — Live smoke test (manual, server running)**
- **Files touched:** none
- **Exact tasks:**
  1. In `.env` set `NUDGE_DELAY_MINUTES=2` (temporary), `NUDGE_ENABLED=true`, `RECEPTION_ALERT_PHONE`, and `CONSULTATION_FEE_LABEL=₹300`. Start the app: `venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000` (no `--reload`).
  2. From a real WhatsApp test number: send `"hair transplant cost entha?"` and stay silent. Within `2 min + one scheduler cycle` receive ONE interactive message with 3 buttons in Manglish, mentioning `₹300`.
  3. Tap `Request Callback`: confirm the reception phone gets an alert, the Leads row shows `Callback Requested`, you get the ack, and no second nudge ever arrives.
  4. Repeat with a fresh number and `Not Now` (warm reply, no more nudges) and with `Book Consultation` (the normal booking flow starts).
  5. Restore `NUDGE_DELAY_MINUTES=15`.
- **Verification command:**
```powershell
venv\Scripts\python.exe -m pytest -q; venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('clinic_sessions.db'); print('NUDGE_ROWS', c.execute('select phone, suppressed, nudge_sent_at is not null from enquiry_nudges order by last_enquiry_at desc limit 5').fetchall())"
```
- **Pass criteria:** pytest `0 failed`; `NUDGE_ROWS` shows each test phone with `suppressed=1` after its tap and a non-null send flag; the user confirms the observations in tasks 2–4; the server log contains `nudge_pass due=1 sent=1 failed=0` and no ERROR lines from `nudge`/`scheduler`.
