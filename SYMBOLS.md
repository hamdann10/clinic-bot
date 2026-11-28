# SYMBOLS — Milestone 1 discovery

| Key | Value (file:name or file:line) | Notes |
|---|---|---|
| EXTRACT_FN | `main.py:_extract_messages` | Sync payload → list of message dicts |
| ROUTER_ENTRY_FN | `booking_engine.py:ClinicBookingEngine.process_incoming_message` | Async inbound message router |
| EMERGENCY_FN | `booking_engine.py:229-239` | Inline emergency keyword branch, no separate function |
| DOCTOR_CMD_FN | `booking_engine.py:241-249` + `_handle_doctor_followup_command` + `_handle_doctor_off_command` | Inline dispatch; handlers at lines 1237 and 1271 |
| BUTTON_DISPATCH_FN | `booking_engine.py:250-378` | Inline button/list id dispatch inside router |
| BUTTON_ID_PATTERN | `booking_engine.py:16` | `re.compile(r"\(([a-z0-9_-]+)\)$", re.IGNORECASE)` |
| FALLBACK_ANCHOR | `booking_engine.py:420-421` | Default receptionist day-first greeting call |
| ACTIVE_STATE_ANCHOR | `booking_engine.py:391-414` | Natural-text handling for AWAITING_* states |
| SERVICES_MENU_FN | `booking_engine.py:ClinicBookingEngine._send_service_list` | Line 676 |
| SERVICES_GETTER | `booking_engine.py:ClinicBookingEngine._get_cached_services` | Line 103; 300 s TTL |
| BOOKING_DONE_ANCHOR | `booking_engine.py:789` | `create_booking_record` call in `_handle_confirm_slot` |
| PHONE | `booking_engine.py:206` | Router parameter `user_phone` |
| NAME | `booking_engine.py:217` | Router local `effective_name` |
| TEXT | `booking_engine.py:225` | Router local `raw` from `message_text` |
| MSG_ID | `booking_engine.py:209` | Router parameter `message_id` |
| HTTP_CLIENT | `none` | Router has no shared httpx client today |
| WA_SEND_TEXT | `whatsapp_client.py:WhatsAppClient.send_text` | Line 43 |
| WA_POST_FN | `whatsapp_client.py:WhatsAppClient._post` | Line 19 |
| GS_PATCH_TARGETS | `get_day_settings`, `get_clinic_services`, `get_busy_intervals`, `is_slot_available`, `create_calendar_event`, `cancel_calendar_event`, `create_booking_record`, `get_active_booking_for_user`, `get_booking_by_id`, `mark_booking_cancelled`, `confirm_booking_attendance`, `update_followup_status`, `add_to_waitlist`, `get_top_waitlist_candidates`, `update_waitlist_status`, `expire_competing_waitlist_offers`, `create_followup_record` | `google_services` names used by `booking_engine` |
| SESSION_INIT_FN | `session_store.py:LocalSessionStore._init_db` | Line 25 |
| SESSION_CONN | `session_store.py:LocalSessionStore._connect` | Line 20 |
| CACHE_HELPER | `booking_engine.py:_get_cached_day_settings` and `_get_cached_services` | Lines 93 and 103; 300 s TTL |
| CACHE_CLOCK | `time.monotonic` | Imported as `pytime`; lines 95 and 104 |
| DEDUPE | `booking_engine.py:214` | Inline `last_message_id == message_id` check |
| MASK_FN | `none` | No masking helper exists today |
| DOCTOR_NUMBERS_SOURCE | `config.py:Settings.DOCTOR_PHONE` | Line 36; single doctor number |

## Sprint 2

| Key | Value (file:name or file:line) | Notes |
|---|---|---|
| GSPREAD_VERSION | `6.1.4` | Installed in `venv` |
| URLLIB3_VERSION | `2.8.0` | ≥ 1.26, supports `allowed_methods` |
| GSPREAD_CLIENT_FACTORY | `google_services.py:149` | `self.gc = gspread.authorize(creds)`; session is `client.http_client.session` (gspread 6.x) |
| METRIC_PRODUCER | `google_services.py:GoogleWorkspaceClient.get_weekly_roi_metrics` | Emits `confirmed_bookings` |
| METRIC_CONSUMERS | `scheduler.py:75` (`send_weekly_roi_digest`), `scheduler.py:19` (`_normalize_metrics`) | Canonical key `confirmed_bookings` |
| SUMMARY_FN | `scheduler.py:ClinicReminderScheduler.send_weekly_roi_digest` | Builds the weekly ROI text |
| ROI_FORMULA | `estimated_revenue` from `get_weekly_roi_metrics` = sum of booking `fee`/`price` (fallback average service fee) over confirmed bookings created in the last 7 days | Arithmetic, in words |
| RUN_CYCLE_FN | `scheduler.py:ClinicReminderScheduler.run_cycle` | Line 100 |
| RUN_CYCLE_KIND | `async` | Coroutine on `ClinicReminderScheduler` |
| CYCLE_INTERVAL | `settings.SCHEDULER_INTERVAL_SECONDS` = 300 s (5 min) | `config.py:42` |
| ASYNC_BRIDGE | `asyncio.to_thread(...)` for sync Google calls; direct `await` for async WhatsApp sends | Existing pattern in `run_cycle` |
| AI_ALERT_FN | `ai_enquiry._alert_reception` | Exists |
| AI_SPAWN_FN | `ai_enquiry._spawn` | Exists |
| BUTTON_DISPATCH_FN | `booking_engine.py:250-378` | Inline button/list id dispatch inside router |
| BUTTON_ID_PATTERN | `booking_engine.py:20` | `(?:(\(([a-z0-9_-]+)\)|^(express_book|ai_services|ai_human)$))` |
| BOOKING_DONE_ANCHOR | `booking_engine.py:818` | `create_booking_record` call in `_handle_confirm_slot` |
| WA_SEND_TEXT | `whatsapp_client.py:WhatsAppClient.send_text` | Line 43 |
| SESSION_INIT_FN | `session_store.py:LocalSessionStore._init_db` | Line 30 |
| SESSION_CONN | `session_store.py:LocalSessionStore._connect` | Line 23 |
| MASK_FN | `none` | No masking helper exists today |
