from __future__ import annotations

import hashlib
import hmac
import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import ai_enquiry
import google_services
import session_store
import whatsapp_client
from ai_enquiry import AIReply, handle_free_text
from config import Settings, get_settings
from google_services import KBEntry
from session_store import AI_HISTORY_RETENTION_DAYS, LocalSessionStore
from tests.conftest import make_webhook_payload, text_msg

PHONE = "919876543210"
APP_SECRET = "test-app-secret"


# =============================================================================
# CONFIG SURFACE
# =============================================================================


def test_production_hardening_defaults():
    s = Settings(
        whatsapp_access_token="test-token",
        whatsapp_phone_number_id="test-id",
        google_spreadsheet_id="test-sheet",
        google_calendar_id="test-calendar",
    )

    assert s.ENV == "development"
    assert s.META_APP_SECRET == ""
    assert s.AI_RATE_LIMIT_MAX == 10
    assert s.AI_RATE_LIMIT_WINDOW_SECONDS == 300
    assert s.SHEETS_CACHE_TTL_SECONDS == 300
    assert AI_HISTORY_RETENTION_DAYS == 30


def test_docs_urls_helper_disables_schema_routes_in_production(main_module):
    hidden = {"docs_url": None, "redoc_url": None, "openapi_url": None}

    assert main_module._docs_urls("production") == hidden
    assert main_module._docs_urls(" Production ") == hidden
    assert main_module._docs_urls("PRODUCTION") == hidden
    assert main_module._docs_urls("development") == {}
    assert main_module._docs_urls("") == {}

    # The module-level app is built for the current (non-prod) ENV.
    assert main_module.app.docs_url == "/docs"


# =============================================================================
# META WEBHOOK SIGNATURE
# =============================================================================


@pytest.fixture
def webhook(main_module, monkeypatch):
    """Returns (main_module, dispatch_mock) with router dispatch neutralised."""
    dispatch = MagicMock(name="process_incoming_message")
    monkeypatch.setattr(main_module.engine, "process_incoming_message", dispatch)
    return main_module, dispatch


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _post(main_module, body: bytes, headers: dict[str, str] | None = None):
    client = TestClient(main_module.app)
    merged = {"content-type": "application/json"}
    merged.update(headers or {})
    return client.post("/webhook/whatsapp", content=body, headers=merged)


def _json_body(wamid: str = "wamid.sig.1") -> bytes:
    payload = make_webhook_payload(msg=text_msg("Hello clinic", mid=wamid))
    return json.dumps(payload).encode("utf-8")


def test_valid_signature_is_accepted(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)
    body = _json_body()

    response = _post(
        main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)}
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    dispatch.assert_called_once()


def test_invalid_signature_returns_403(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)
    body = _json_body()

    response = _post(
        main_module, body, {"X-Hub-Signature-256": _sign("wrong-secret", body)}
    )

    assert response.status_code == 403
    dispatch.assert_not_called()


def test_missing_signature_returns_403(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)

    response = _post(main_module, _json_body())

    assert response.status_code == 403
    dispatch.assert_not_called()


def test_malformed_signature_header_returns_403(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)

    response = _post(
        main_module, _json_body(), {"X-Hub-Signature-256": "sha1=deadbeef"}
    )

    assert response.status_code == 403
    dispatch.assert_not_called()


def test_non_ascii_signature_header_is_rejected(main_module):
    body = _json_body()

    assert (
        main_module._verify_meta_signature(body, "sha256=ünicode", APP_SECRET)
        is False
    )


def test_signature_verification_skipped_when_secret_unset(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")

    response = _post(main_module, _json_body("wamid.sig.bypass"))

    assert response.status_code == 200
    dispatch.assert_called_once()


def test_invalid_json_with_valid_signature_is_ignored(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)
    body = b"{not-json"

    response = _post(
        main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)}
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored_invalid_json"}
    dispatch.assert_not_called()


# =============================================================================
# WAMID IDEMPOTENCY
# =============================================================================


def test_duplicate_wamid_suppresses_second_dispatch(webhook, monkeypatch):
    main_module, dispatch = webhook
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    main_module.engine.sessions.is_duplicate_message.side_effect = [False, True]
    body = _json_body("wamid.dup.webhook")

    first = _post(main_module, body)
    second = _post(main_module, body)

    assert first.status_code == 200
    assert second.status_code == 200
    assert dispatch.call_count == 1


def test_empty_wamid_is_never_recorded(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)

    assert store.is_duplicate_message("") is False
    assert store.is_duplicate_message(None) is False

    with store._connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM processed_messages").fetchone()[0]
    assert count == 0


def test_duplicate_message_returns_true_on_second_seen(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)

    assert store.is_duplicate_message("wamid.once") is False
    assert store.is_duplicate_message("wamid.once") is True
    assert store.is_duplicate_message("wamid.other") is False


def test_duplicate_message_prunes_rows_older_than_seven_days(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)
    old_seen = (datetime.now(get_settings().tz) - timedelta(days=10)).isoformat()

    with store._connect() as conn:
        conn.execute(
            "INSERT INTO processed_messages (wamid, seen_at) VALUES (?, ?)",
            ("wamid.stale", old_seen),
        )
        conn.commit()

    assert store.is_duplicate_message("wamid.fresh") is False

    with store._connect() as conn:
        rows = [
            row["wamid"]
            for row in conn.execute("SELECT wamid FROM processed_messages").fetchall()
        ]
    assert "wamid.stale" not in rows
    assert "wamid.fresh" in rows


# =============================================================================
# 30-DAY AI HISTORY RETENTION
# =============================================================================


def test_purge_old_ai_history_deletes_only_old_rows(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)
    now = datetime.now(get_settings().tz)

    with store._connect() as conn:
        conn.execute(
            "INSERT INTO ai_history (phone, role, content, created_at) VALUES (?, ?, ?, ?)",
            ("919870000001", "user", "ancient", (now - timedelta(days=40)).isoformat()),
        )
        conn.execute(
            "INSERT INTO ai_history (phone, role, content, created_at) VALUES (?, ?, ?, ?)",
            ("919870000001", "assistant", "fresh", now.isoformat()),
        )
        conn.commit()

    assert store.purge_old_ai_history(30) == 1
    assert [turn["content"] for turn in store.get_ai_history("919870000001")] == [
        "fresh"
    ]


def test_purge_old_ai_history_rejects_invalid_window(tmp_session_db):
    store = LocalSessionStore(tmp_session_db)

    with pytest.raises(ValueError, match="invalid_days"):
        store.purge_old_ai_history(0)


# =============================================================================
# PER-PHONE AI SLIDING-WINDOW RATE LIMIT
# =============================================================================


@pytest.fixture(autouse=True)
def _reset_ai_state():
    ai_enquiry._reset_state_for_tests()
    yield
    ai_enquiry._reset_state_for_tests()


def _reply(**overrides):
    data = {
        "reply_text": "We can help with that.",
        "language": "en",
        "intent": "enquiry",
        "concern_summary": "Wants treatment information.",
        "suggested_service_id": None,
        "handoff_human": False,
    }
    data.update(overrides)
    return AIReply.model_validate(data)


def _patch_ai(monkeypatch, reply):
    monkeypatch.setattr(ai_enquiry, "is_enabled", lambda: True)
    monkeypatch.setattr(ai_enquiry, "_api_key", lambda: "test-key")
    monkeypatch.setattr(google_services, "get_clinic_kb", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        ai_enquiry, "_get_service_ids", AsyncMock(return_value=["svc_general"])
    )
    monkeypatch.setattr(session_store, "get_ai_history", MagicMock(return_value=[]))
    monkeypatch.setattr(session_store, "append_ai_turn", MagicMock())
    monkeypatch.setattr(session_store, "suppress_nudge", MagicMock())
    monkeypatch.setattr(session_store, "record_enquiry_activity", MagicMock())
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_enquiry, "_alert_reception", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "_dispatch_express_book", AsyncMock())
    monkeypatch.setattr(ai_enquiry, "call_groq", AsyncMock(return_value=reply))


def _limit(monkeypatch, *, max_calls: int, window_s: int) -> None:
    monkeypatch.setattr(ai_enquiry.settings, "AI_RATE_LIMIT_MAX", max_calls)
    monkeypatch.setattr(ai_enquiry.settings, "AI_RATE_LIMIT_WINDOW_SECONDS", window_s)
    monkeypatch.setattr(ai_enquiry.settings, "ai_max_calls_per_phone_per_hour", 100)


async def test_window_rate_limit_sends_deterministic_buttons(monkeypatch):
    reply = _reply()
    _patch_ai(monkeypatch, reply)
    _limit(monkeypatch, max_calls=1, window_s=300)

    first = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="hair transplant cost?",
        message_id="wamid.window.1",
        client=None,
    )
    second = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="and the downtime?",
        message_id="wamid.window.2",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert first is True
    assert second is True
    assert ai_enquiry.call_groq.await_count == 1
    assert whatsapp_client.send_ai_buttons.await_count == 2

    args = whatsapp_client.send_ai_buttons.await_args.args
    assert args[0] == PHONE
    assert args[1] == ai_enquiry.AI_FALLBACK_TEXT
    assert [button["id"] for button in args[2]] == ["express_book", "ai_human"]
    assert all(len(button["title"]) <= 20 for button in args[2])
    assert len(args[1]) <= 1024


def test_window_limiter_slides_after_window(monkeypatch):
    _limit(monkeypatch, max_calls=1, window_s=60)
    monkeypatch.setattr(
        ai_enquiry,
        "time",
        MagicMock(monotonic=MagicMock(side_effect=[100.0, 130.0, 161.0])),
    )

    assert ai_enquiry._window_limited(PHONE) is False
    assert ai_enquiry._window_limited(PHONE) is True
    assert ai_enquiry._window_limited(PHONE) is False


async def test_legacy_hourly_limit_sends_bubble_then_false(monkeypatch):
    reply = _reply()
    _patch_ai(monkeypatch, reply)
    _limit(monkeypatch, max_calls=10, window_s=300)
    monkeypatch.setattr(ai_enquiry.settings, "ai_max_calls_per_phone_per_hour", 1)

    first = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="one",
        message_id="wamid.hourly.1",
        client=None,
    )
    second = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="two",
        message_id="wamid.hourly.2",
        client=None,
    )
    third = await handle_free_text(
        phone=PHONE,
        whatsapp_name="Test User",
        text="three",
        message_id="wamid.hourly.3",
        client=None,
    )
    await ai_enquiry.drain_background_tasks()

    assert first is True
    assert second is True
    assert third is False
    assert ai_enquiry.call_groq.await_count == 1


# =============================================================================
# SHEETS TTL CACHE
# =============================================================================


@pytest.fixture(autouse=True)
def _clear_sheets_cache():
    google_services.clear_cache()
    google_services._clinic_kb_cache = (0.0, [])
    yield
    google_services.clear_cache()
    google_services._clinic_kb_cache = (0.0, [])


def _service_client(monkeypatch):
    client = google_services.GoogleWorkspaceClient.__new__(
        google_services.GoogleWorkspaceClient
    )
    ws = MagicMock()
    ws.get_all_records.return_value = [
        {
            "service_id": "svc_acne",
            "service_name": "Acne Treatment",
            "duration_mins": 30,
            "fee": "1000",
            "active": "TRUE",
        }
    ]
    monkeypatch.setattr(client, "_worksheet", lambda tab: ws)
    return client, ws


def test_services_tab_read_is_cached(monkeypatch):
    client, ws = _service_client(monkeypatch)

    first = client.get_clinic_services()
    second = client.get_clinic_services()

    assert first == second
    assert ws.get_all_records.call_count == 1


def test_services_cache_expires_after_ttl(monkeypatch):
    client, ws = _service_client(monkeypatch)
    monkeypatch.setattr(
        google_services,
        "pytime",
        MagicMock(monotonic=MagicMock(side_effect=[100.0, 401.0])),
    )

    client.get_clinic_services()
    client.get_clinic_services()

    assert ws.get_all_records.call_count == 2


def test_clear_cache_forces_reread(monkeypatch):
    client, ws = _service_client(monkeypatch)

    client.get_clinic_services()
    google_services.clear_cache()
    client.get_clinic_services()

    assert ws.get_all_records.call_count == 2


def test_calendar_settings_tab_read_is_cached(monkeypatch):
    target = date(2026, 12, 1)
    client = google_services.GoogleWorkspaceClient.__new__(
        google_services.GoogleWorkspaceClient
    )
    ws = MagicMock()
    ws.get_all_records.return_value = [
        {
            "day_of_week": target.strftime("%A").lower(),
            "is_open": "TRUE",
            "open_time": "09:00",
            "close_time": "18:00",
            "slot_duration_mins": 30,
            "buffer_mins": 0,
            "break_start": "",
            "break_end": "",
        }
    ]
    monkeypatch.setattr(client, "_worksheet", lambda tab: ws)

    first = client.get_day_settings(target)
    second = client.get_day_settings(target)

    assert first is not None
    assert first == second
    assert first["is_open"] is True
    assert ws.get_all_records.call_count == 1


def test_kb_ttl_follows_settings(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [
        {
            "category": "Dental",
            "topic": "Implant",
            "details": "Single tooth",
            "price_range": "Rs 1",
            "downtime": "1 day",
            "active": "TRUE",
        }
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)
    monkeypatch.setattr(google_services.settings, "SHEETS_CACHE_TTL_SECONDS", 10)
    monkeypatch.setattr(
        google_services,
        "pytime",
        MagicMock(monotonic=MagicMock(side_effect=[100.0, 111.0])),
    )

    first = google_services._read_clinic_kb_sync()
    second = google_services._read_clinic_kb_sync()

    assert first == [KBEntry("Dental", "Implant", "Single tooth", "Rs 1", "1 day")]
    assert second == first
    assert ws.get_all_records.call_count == 2
