from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

import booking_engine
import google_services
import session_store
import whatsapp_client
from tests.conftest import make_webhook_payload, text_msg

PHONE = "919876543210"


@pytest.fixture(autouse=True)
def block_network():
    """MockTransport is used below; this overrides the global hard block."""
    yield


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# 1. Typing indicator payload + silent failure
# ---------------------------------------------------------------------------


async def test_send_typing_indicator_posts_native_payload(monkeypatch):
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True})

    monkeypatch.setattr(whatsapp_client, "_get_client", lambda: _mock_client(handler))

    await whatsapp_client.send_typing_indicator("wamid.typing.1")

    assert captured["url"] == whatsapp_client.settings.whatsapp_messages_url
    assert captured["json"] == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.typing.1",
        "typing_indicator": {"type": "text"},
    }


async def test_send_typing_indicator_swallows_http_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad request")

    monkeypatch.setattr(whatsapp_client, "_get_client", lambda: _mock_client(handler))

    # Must never raise into the webhook path.
    await whatsapp_client.send_typing_indicator("wamid.typing.bad")


async def test_send_typing_indicator_skips_blank_message_id(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(whatsapp_client, "_get_client", lambda: client)

    await whatsapp_client.send_typing_indicator("")

    client.post.assert_not_called()


async def test_pooled_client_is_reused_and_closed(monkeypatch):
    first = whatsapp_client._get_client()
    second = whatsapp_client._get_client()

    assert first is second
    assert not first.is_closed

    await whatsapp_client.close_client()

    assert first.is_closed
    assert whatsapp_client._client is None


# ---------------------------------------------------------------------------
# 2. Webhook fires the typing indicator without blocking the router
# ---------------------------------------------------------------------------


def _post(main_module, body: bytes):
    client = TestClient(main_module.app)
    return client.post(
        "/webhook/whatsapp",
        content=body,
        headers={"content-type": "application/json"},
    )


def test_webhook_fires_typing_indicator_before_router(main_module, monkeypatch):
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    events: list[tuple[str, str]] = []

    typing = AsyncMock(side_effect=lambda mid: events.append(("typing", mid)))
    process = AsyncMock(side_effect=lambda **kwargs: events.append(("process", kwargs["message_id"])))
    monkeypatch.setattr(main_module.whatsapp_client, "send_typing_indicator", typing)
    monkeypatch.setattr(main_module.engine, "process_incoming_message", process)

    body = json.dumps(make_webhook_payload(msg=text_msg("hello", mid="wamid.typing.web"))).encode(
        "utf-8"
    )
    response = _post(main_module, body)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    typing.assert_awaited_once_with("wamid.typing.web")
    process.assert_awaited_once()
    assert events == [("typing", "wamid.typing.web"), ("process", "wamid.typing.web")]


def test_webhook_typing_indicator_does_not_fire_for_duplicates(main_module, monkeypatch):
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    main_module.engine.sessions.is_duplicate_message.side_effect = [False, True]
    typing = AsyncMock()
    process = AsyncMock()
    monkeypatch.setattr(main_module.whatsapp_client, "send_typing_indicator", typing)
    monkeypatch.setattr(main_module.engine, "process_incoming_message", process)

    body = json.dumps(make_webhook_payload(msg=text_msg("hello", mid="wamid.typing.dup"))).encode(
        "utf-8"
    )
    _post(main_module, body)
    _post(main_module, body)

    typing.assert_awaited_once_with("wamid.typing.dup")
    process.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3. Outbound reply goes out before post-reply Leads/Bookings writes
# ---------------------------------------------------------------------------


def _slot_session() -> dict[str, Any]:
    return {
        "offered_slots": [
            {
                "date": "2026-12-03",
                "start_time": "10:00",
                "end_time": "10:30",
                "display_time": "10:00 AM",
                "start_iso": "2026-12-03T10:00:00+05:30",
                "end_iso": "2026-12-03T10:30:00+05:30",
            }
        ],
        "pending_service": "General Consultation",
        "reschedule_booking_id": "",
    }


def _patch_booking_side_effects(engine, monkeypatch, order: list[str]) -> AsyncMock:
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt-latency"
    engine.gws.create_booking_record = lambda **k: {"booking_id": "BK-LAT1"}
    engine.wa.send_text = AsyncMock(side_effect=lambda *a, **k: order.append("reply"))
    lead = AsyncMock(side_effect=lambda *a, **k: order.append("leads_sheet"))
    monkeypatch.setattr(google_services, "mark_lead_booked", lead)
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)
    return lead


async def test_booking_reply_sent_before_lead_sheet_write(engine, monkeypatch):
    order: list[str] = []
    _patch_booking_side_effects(engine, monkeypatch, order)

    await engine._handle_confirm_slot(
        PHONE, "Test User", _slot_session(), slot_idx=0
    )

    assert order == ["reply", "leads_sheet"]


async def test_booking_post_reply_writes_run_in_background_tasks(engine, monkeypatch):
    order: list[str] = []
    lead = _patch_booking_side_effects(engine, monkeypatch, order)
    background_tasks = BackgroundTasks()

    await engine._handle_confirm_slot(
        PHONE,
        "Test User",
        _slot_session(),
        slot_idx=0,
        background_tasks=background_tasks,
    )

    # The reply is already out; the slow Leads write is only queued.
    assert order == ["reply"]
    lead.assert_not_awaited()

    await background_tasks()

    assert order == ["reply", "leads_sheet"]
    lead.assert_awaited_once_with(PHONE)


async def test_cancellation_reply_sent_before_bookings_sheet_write(engine):
    order: list[str] = []
    engine.gws.get_booking_by_id = lambda bid: {
        "booking_id": bid,
        "appointment_date": "2027-01-04",
        "start_iso": "2027-01-04T10:00:00+05:30",
        "calendar_event_id": "evt-old",
        "_row_idx": 7,
    }
    engine.gws.cancel_calendar_event = lambda *a, **k: None
    engine.gws.mark_booking_cancelled = MagicMock(
        side_effect=lambda *a, **k: order.append("bookings_sheet")
    )
    engine.gws.get_top_waitlist_candidates = lambda **k: []
    engine.wa.send_interactive_buttons = AsyncMock(
        side_effect=lambda *a, **k: order.append("reply")
    )

    await engine._handle_cancel_and_backfill(PHONE, "Test User", booking_id="BK-OLD1")

    assert order == ["reply", "bookings_sheet"]


async def test_confirm_visit_replies_before_bookings_sheet_write(engine, monkeypatch):
    order: list[str] = []

    async def store(_bid: str) -> str:
        order.append("bookings_sheet")
        return "confirmed"

    monkeypatch.setattr(google_services, "mark_booking_visit_confirmed", AsyncMock(side_effect=store))
    engine.wa.send_text = AsyncMock(side_effect=lambda *a, **k: order.append("reply"))
    background_tasks = BackgroundTasks()

    await engine._handle_confirm_visit(
        PHONE, "BK-ABC123", background_tasks=background_tasks
    )

    assert order == ["reply"]
    await background_tasks()
    assert order == ["reply", "bookings_sheet"]


async def test_confirm_visit_without_background_tasks_keeps_result_copy(
    engine, monkeypatch
):
    monkeypatch.setattr(
        google_services,
        "mark_booking_visit_confirmed",
        AsyncMock(return_value="inactive"),
    )

    await engine._handle_confirm_visit(PHONE, "BK-GONE")

    engine.wa.send_text.assert_awaited_once_with(
        PHONE, booking_engine.VISIT_CONFIRM_INACTIVE_TEXT
    )


async def test_waitlist_recovery_reply_before_waitlist_sheet_write(engine):
    order: list[str] = []
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt-wl"
    engine.gws.create_booking_record = lambda **k: {"booking_id": "BK-WL1"}
    engine.gws.update_waitlist_status = MagicMock()
    engine.gws.expire_competing_waitlist_offers = MagicMock(
        side_effect=lambda **k: order.append("waitlist_sheet")
    )
    engine.wa.send_text = AsyncMock(side_effect=lambda *a, **k: order.append("reply"))
    session = {
        "pending_service": "General Consultation",
        "offered_slots": [
            {
                "date": "2027-01-05",
                "start_time": "11:00",
                "end_time": "11:30",
                "display_time": "11:00 AM",
                "start_iso": "2027-01-05T11:00:00+05:30",
                "end_iso": "2027-01-05T11:30:00+05:30",
                "service": "General Consultation",
                "waitlist_row_idx": 3,
            }
        ],
    }

    await engine._handle_claim_waitlist(PHONE, "Test User", session)

    assert order == ["reply", "waitlist_sheet"]
