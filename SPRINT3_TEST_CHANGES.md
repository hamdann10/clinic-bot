# Sprint 3 — Test Changes Log

Every pre-existing test that is intentionally changed in Sprint 3 is logged here.

| test id | old assertion | new assertion | justification |
|---|---|---|---|
| `tests/test_ai_enquiry.py::test_choose_buttons_exact_mapping` | handoff `[express_book]`; ready `[express_book, ai_human]`; enquiry `[express_book, ai_services, ai_human]` | handoff `[ai_human, express_book]`; ready `[express_book]`; enquiry `[express_book, ai_services]` | Sprint 3 quiet escalation moves `Request Callback` to earned handoff only and drops it from routine replies. |
| `tests/test_ai_enquiry.py::test_handle_free_text_enquiry_sends_one_bubble_and_writes_history` | expected three routine buttons ending in `ai_human` | expects two routine buttons (`express_book`, `ai_services`) | Routine enquiry no longer offers a human callback. |
| `tests/test_ai_enquiry.py::test_handle_free_text_handoff_alerts_and_uses_book_button` | handoff expected `[express_book]` | handoff expects `[ai_human, express_book]` | Handoff is an earned boundary and now exposes `Request Callback` first. |
| `tests/test_ai_enquiry.py::test_handle_free_text_rate_limit_skips_http` | third message returned `False` | third message returns `True` and sends `RATE_LIMIT_TEXT` | Sprint 3 sends the one-per-hour rate-limit bubble once, then returns `False` on later hits. |
| `tests/test_ai_history.py::test_booking_completion_clears_ai_history` | expected `send_interactive_buttons` | expects `send_text` | Fresh confirmation is now a plain-text boarding pass with no buttons. |
| `tests/test_router_ai_hook.py::test_router_enquiry_uses_one_ai_bubble_and_history` | expected three routine buttons including `ai_human` | expects two routine buttons | Routine AI replies are quiet by default. |
| `tests/test_router_ai_hook.py::test_failing_mark_lead_booked_does_not_break_booking` | expected `send_interactive_buttons` | expects `send_text` | Boarding-pass confirmation is plain text. |
| `tests/test_router_nudge_hooks.py::test_booking_completion_suppresses_nudge` | stubbed only `send_interactive_buttons` | stubs `send_text` and `send_interactive_buttons` | Boarding-pass confirmation uses the text sender. |
| `tests/test_router_nudge_hooks.py::test_failing_suppress_does_not_break_booking` | expected `send_interactive_buttons` | expects `send_text` | Boarding-pass confirmation is plain text. |
| `tests/test_security_hardening.py::test_legacy_hourly_limit_still_returns_false` | second hourly-limited message returned `False` | renamed to `test_legacy_hourly_limit_sends_bubble_then_false`; second returns `True` (bubble) and third returns `False` | Sprint 3 adds the once-per-hour rate-limit bubble. |
| `tests/test_router_priority.py::test_emergency_keyword_sends_alert` | expected emergency via `send_text` | expects emergency via `send_ai_buttons` with one `Request Callback` button | Emergency reply now carries an earned callback button. |
| `tests/test_router_priority.py::test_emergency_takes_priority_over_button_id` | expected `send_text` | expects `send_ai_buttons` | Same emergency transport change; priority order is unchanged. |
| `tests/test_router_priority.py::test_express_book_routes_to_confirm_slot` | spied `_handle_confirm_slot(slot_idx=0)` | renamed to `test_express_book_routes_to_express_booking`; spies `_start_express_booking(phone, name)` returning `True` | Milestone 2 makes `express_book` open the express screen instead of confirming a pre-offered slot. |
| `tests/test_router_nudge_hooks.py::test_nudge_book_suppresses_and_runs_express_book_path` | spied `_handle_confirm_slot(slot_idx=0)` | spies `_start_express_booking(phone, name)`; nudge suppression still asserted | `nudge_book` now opens the express screen, matching `express_book`. |
| `tests/test_router_ai_hook.py::test_priority_regression_never_calls_ai` (button case) | monkeypatched `_handle_confirm_slot` for `express_book` | monkeypatches `_start_express_booking` | Keeps the priority assertion (AI never called) while tracking the new express dispatch. |
| `tests/test_router_nudge_hooks.py::test_priority_regression_never_calls_ai` (button case) | monkeypatched `_handle_confirm_slot` for `express_book` | monkeypatches `_start_express_booking` | Same dispatch change; priority order is unchanged. |
