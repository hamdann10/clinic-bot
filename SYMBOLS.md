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

## Sprint 3

| Key | Value (file:name or file:line) | Notes |
|---|---|---|
| CLINIC_NOW_FN | `datetime.now(settings.tz)` | Inline clinic-timezone clock; `settings.tz` is the ZoneInfo property |
| GREETING_FN | `booking_engine.py:ClinicBookingEngine._send_day_first_greeting` | Default/first-contact greeting builder |
| GREETING_FIRST_NAME_SITES | `booking_engine.py:495,516,560` | Greeting name interpolations |
| HELPLINE_FOOTER_SITES | `booking_engine.py:507,569,596,637,672,722,749,784,891,968,1001,1069,1150,1209,1260` | `footer_text=self._helpline_footer` sites |
| HELPLINE_LITERAL | `booking_engine.py:99-100` | `settings.CLINIC_EMERGENCY_PHONE` inside `_helpline_footer` |
| MAPS_LITERAL | `booking_engine.py:499`, `scheduler.py:232`, `config.py:20` | `settings.CLINIC_MAPS_URL` |
| CLINIC_NAME_LITERALS | `booking_engine.py:560`, `scheduler.py:141` | `settings.CLINIC_NAME` |
| CONFIRM_CARD_FNS | `booking_engine.py:874-895`, `booking_engine.py:1257-1260` | Fresh + waitlist-recovery confirmation builders |
| CANCEL_TEXT_TRIGGERS | `booking_engine.py:451` | `("cancel", "cancel booking", "cancel appointment")` |
| RESCHEDULE_TEXT_TRIGGERS | `none` | No existing typed reschedule phrases; button/update-intent path resolves an active booking |
| CANCEL_HANDLER | `booking_engine.py:ClinicBookingEngine._handle_ask_cancel_confirmation` | Existing two-step cancel |
| RESCHEDULE_HANDLER | `booking_engine.py:ClinicBookingEngine._handle_start_reschedule` | Existing swap-not-drop reschedule |
| RESCHED_BTN_PREFIX | `resched_start_` | Existing reschedule id prefix |
| ACTIVE_BOOKING_LOOKUP_FN | `google_services.py:GoogleWorkspaceClient.get_active_booking_for_user` | Earliest CONFIRMED booking |
| BOOKING_ID_CHARSET | `[A-Z0-9-]` | `BK-XXXXXX` ids |
| BOOKING_LOOKUP_FN | `google_services.py:GoogleWorkspaceClient.get_booking_by_id` | Header-name lookup |
| BOOKINGS_ID_COL | `booking_id` | Bookings header |
| BOOKINGS_STATUS_COL | `status` | Bookings header |
| ACTIVE_STATUSES | `{"CONFIRMED"}` | Active booking status |
| REMINDER_SEND_FN | `scheduler.py:ClinicReminderScheduler.run_cycle` (24h branch) | Existing reminder sender |
| EMERGENCY_FN | `booking_engine.py:238-248` | Inline emergency keyword guardrail |
| EMERGENCY_REPLY_FN | `booking_engine.py:238-248` | Inline emergency reply |
| EXPRESS_BOOK_FN | `booking_engine.py:282-286` | `express_book` dispatch |
| STALE_SLOT_MSG_SITES | `booking_engine.py:806` | "That slot list refreshed" message |
| STALE_CHECK_MECHANISM | `booking_engine.py:799-814` | `offered_slots` + `slot_idx`/time match check |
| OFFERED_SLOTS_REGISTER_FN | `booking_engine.py:645`, `booking_engine.py:1135` | `offered_slots=` session writes |
| SLOT_ID_BUILDER_FN | `booking_engine.py:682-689` | `slot_{idx}` list-row ids |
| SESSION_SET_SERVICE_FN | `session_store.py:LocalSessionStore.update_session` | `pending_service` setter |
| GENERAL_CONSULT_ID | `svc_general` | Services cache convention |
| GENERAL_CONSULT_NAME | `General Consultation` | `booking_engine.py:524` |
| SERVICE_SELECT_ANCHOR | `booking_engine.py:346-348` | `svc_` dispatch |
| SERVICES_GETTER | `booking_engine.py:ClinicBookingEngine._get_cached_services` | 300 s TTL |
| SERVICES_MENU_FN | `booking_engine.py:ClinicBookingEngine._send_service_list` | Treatment list |
| DATE_PICKER_FN | `booking_engine.py:ClinicBookingEngine._send_more_dates_list` | Date list |
| DAY_WINDOW_FN | `booking_engine.py:ClinicBookingEngine._get_cached_day_settings` | Cached Calendar_Settings windows |
| AVAILABILITY_FN | `booking_engine.py:ClinicBookingEngine.compute_open_slots` | Existing availability calculation |
| AI_STATE_RESET_FN | `ai_enquiry.py:_reset_state_for_tests` | Sprint 1 reset helper (wrapped by `_reset_ai_state`) |
| AI_SPAWN_FN | `ai_enquiry.py:_spawn` | Tracked background task helper |
| EXTRACT_FN | `main.py:_extract_messages` | Sync webhook extraction |
| MEDIA_DROP_SITE | `main.py:188-199` | Message dispatch loop |
| SIGN_HELPER | `main.py:_verify_meta_signature` | HMAC verification |
| DOCTOR_NUMBERS_SOURCE | `config.py:Settings.DOCTOR_PHONE` | Doctor number |
| BOOKING_DONE_ANCHOR | `booking_engine.py:836` | `create_booking_record` call in `_handle_confirm_slot` |
| BUTTON_ID_PATTERN | `booking_engine.py:22-25` | Interactive id regex |
