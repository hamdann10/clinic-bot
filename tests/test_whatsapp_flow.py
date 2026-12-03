from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient

import express_booking
import flow_crypto
import flow_endpoint
import google_services
import session_store
import whatsapp_client
from config import get_settings
from session_store import LocalSessionStore

PHONE = "919876543210"
settings = get_settings()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rsa_private_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def private_pem(rsa_private_key) -> str:
    return rsa_private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


@pytest.fixture(scope="module")
def wrong_private_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _encrypt_request(payload: dict, public_key) -> tuple[dict, bytes, bytes]:
    aes_key = b"\x01" * 16
    iv = b"\x02" * 16

    encryptor = Cipher(algorithms.AES(aes_key), modes.GCM(iv)).encryptor()
    ciphertext = (
        encryptor.update(json.dumps(payload).encode("utf-8")) + encryptor.finalize()
    )
    encrypted_flow_data = base64.b64encode(ciphertext + encryptor.tag).decode("ascii")

    encrypted_aes_key = base64.b64encode(
        public_key.encrypt(
            aes_key,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    ).decode("ascii")

    body = {
        "encrypted_flow_data": encrypted_flow_data,
        "encrypted_aes_key": encrypted_aes_key,
        "initial_vector": base64.b64encode(iv).decode("ascii"),
    }
    return body, aes_key, iv


def _decrypt_response(encrypted: str, aes_key: bytes, iv: bytes) -> dict:
    raw = base64.b64decode(encrypted)
    flipped_iv = bytes(byte ^ 0xFF for byte in iv)
    decryptor = Cipher(
        algorithms.AES(aes_key), modes.GCM(flipped_iv, raw[-16:])
    ).decryptor()
    plaintext = decryptor.update(raw[:-16]) + decryptor.finalize()
    return json.loads(plaintext)


def _post_flow(main_module, body: dict, *, signature: str | None = None):
    raw = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return TestClient(main_module.app).post(
        "/webhook/whatsapp-flow", content=raw, headers=headers
    )


# ---------------------------------------------------------------------------
# 1. Cryptography round trip
# ---------------------------------------------------------------------------


def test_flow_request_and_response_round_trip(rsa_private_key, private_pem):
    body, aes_key, iv = _encrypt_request(
        {"action": "data_exchange", "data": {"date": "2026-12-05"}},
        rsa_private_key.public_key(),
    )

    decrypted_key, plaintext, request_iv = flow_crypto.decrypt_flow_request(
        private_key=private_pem, **body
    )

    assert decrypted_key == aes_key
    assert request_iv == iv
    assert json.loads(plaintext)["data"]["date"] == "2026-12-05"

    encrypted = flow_crypto.encrypt_flow_response(
        decrypted_key, request_iv, {"data": {"status": "active"}}
    )

    assert _decrypt_response(encrypted, aes_key, iv) == {
        "data": {"status": "active"}
    }


def test_initial_vector_bits_are_inverted_for_response():
    assert flow_crypto.flip_initial_vector(b"\x00\x01\xfe\xff") == b"\xff\xfe\x01\x00"


def test_decrypt_rejects_wrong_private_key(rsa_private_key, private_pem, wrong_private_pem):
    body, _, _ = _encrypt_request({"action": "ping"}, rsa_private_key.public_key())

    with pytest.raises(flow_crypto.FlowDecryptionError):
        flow_crypto.decrypt_flow_request(private_key=wrong_private_pem, **body)


# ---------------------------------------------------------------------------
# 2. Encrypted HTTP endpoint
# ---------------------------------------------------------------------------


def test_flow_endpoint_returns_421_on_bad_key(
    main_module, monkeypatch, rsa_private_key, private_pem, wrong_private_pem
):
    monkeypatch.setattr(main_module.settings, "APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "WHATSAPP_FLOW_PRIVATE_KEY", wrong_private_pem)
    body, _, _ = _encrypt_request({"action": "ping"}, rsa_private_key.public_key())

    response = _post_flow(main_module, body)

    assert response.status_code == 421


def test_flow_endpoint_enforces_signature(main_module, monkeypatch, rsa_private_key, private_pem):
    monkeypatch.setattr(main_module.settings, "APP_SECRET", "top-secret")
    monkeypatch.setattr(main_module.settings, "WHATSAPP_FLOW_PRIVATE_KEY", private_pem)
    body, _, _ = _encrypt_request({"action": "ping"}, rsa_private_key.public_key())

    response = _post_flow(main_module, body, signature="sha256=deadbeef")

    assert response.status_code == 403


def test_flow_endpoint_ping(main_module, monkeypatch, rsa_private_key, private_pem):
    monkeypatch.setattr(main_module.settings, "APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "WHATSAPP_FLOW_PRIVATE_KEY", private_pem)
    body, aes_key, iv = _encrypt_request({"action": "ping"}, rsa_private_key.public_key())

    response = _post_flow(main_module, body)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert _decrypt_response(response.text, aes_key, iv) == {
        "data": {"status": "active"}
    }


def test_flow_endpoint_init_returns_availability(
    main_module, monkeypatch, rsa_private_key, private_pem
):
    monkeypatch.setattr(main_module.settings, "APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")
    monkeypatch.setattr(main_module.settings, "WHATSAPP_FLOW_PRIVATE_KEY", private_pem)
    monkeypatch.setattr(main_module, "engine", FakeFlowEngine())
    body, aes_key, iv = _encrypt_request(
        {
            "action": "INIT",
            "screen": "AVAILABILITY",
            "data": {"service": "General Consultation"},
        },
        rsa_private_key.public_key(),
    )

    response = _post_flow(main_module, body)

    assert response.status_code == 200
    payload = _decrypt_response(response.text, aes_key, iv)
    assert payload["screen"] == "AVAILABILITY"
    assert payload["data"]["service"] == "General Consultation"
    assert payload["data"]["slots"]
    assert payload["data"]["include_days"][0] == "Mon"


# ---------------------------------------------------------------------------
# 3. INIT / data_exchange availability
# ---------------------------------------------------------------------------


class FakeFlowEngine:
    def __init__(self) -> None:
        self.calls: list[date] = []

    def _get_cached_services(self):
        return [
            {
                "service_id": "svc_general",
                "service_name": "General Consultation",
                "duration_mins": 30,
            }
        ]

    def _get_cached_day_settings(self, target_date):
        return {"is_open": target_date.weekday() < 6}

    def compute_open_slots(self, target_date, duration_override_mins=None, limit=10):
        self.calls.append(target_date)
        if target_date.weekday() >= 6:
            return []
        start_dt = datetime.combine(
            target_date, datetime.min.time().replace(hour=10), tzinfo=settings.tz
        )
        return [
            {
                "date": target_date.isoformat(),
                "start_time": "10:00",
                "end_time": "10:30",
                "display_time": "10:00 AM",
                "start_iso": start_dt.isoformat(),
                "end_iso": (start_dt + timedelta(minutes=30)).isoformat(),
            }
        ]


def _next_weekday() -> date:
    today = datetime.now(settings.tz).date()
    offset = (7 - today.weekday()) % 7
    return today + timedelta(days=offset)


async def test_init_returns_calendar_shape():
    engine = FakeFlowEngine()

    response = await flow_endpoint.build_flow_response(
        {"action": "INIT", "screen": "AVAILABILITY", "data": {"service": "General Consultation"}},
        engine,
    )

    assert response["screen"] == "AVAILABILITY"
    data = response["data"]
    assert data["include_days"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    assert data["min_date"] == datetime.now(settings.tz).date().isoformat()
    assert data["max_date"] >= data["min_date"]
    assert isinstance(data["unavailable_dates"], list)
    assert data["service"] == "General Consultation"
    assert data["reschedule_ref_id"] == ""
    assert data["slots"]
    assert set(data["slots"][0]) == {"id", "title"}


async def test_data_exchange_queries_requested_date():
    engine = FakeFlowEngine()
    target = _next_weekday()

    response = await flow_endpoint.build_flow_response(
        {
            "action": "data_exchange",
            "screen": "AVAILABILITY",
            "data": {
                "service": "svc_general",
                "date": target.isoformat(),
                "reschedule_ref_id": "BK-OLD1",
            },
        },
        engine,
    )

    data = response["data"]
    assert data["selected_date"] == target.isoformat()
    assert data["service"] == "General Consultation"
    assert data["reschedule_ref_id"] == "BK-OLD1"
    assert data["slots"] == [{"id": "10:00", "title": "10:00 AM"}]
    assert target in engine.calls


async def test_closed_days_are_reported_unavailable():
    engine = FakeFlowEngine()
    today = datetime.now(settings.tz).date()
    sunday = today + timedelta(days=(6 - today.weekday()) % 7)

    response = await flow_endpoint.build_flow_response(
        {"action": "INIT", "screen": "AVAILABILITY", "data": {"service": "General Consultation"}},
        engine,
    )

    assert sunday.isoformat() in response["data"]["unavailable_dates"]


# ---------------------------------------------------------------------------
# 4. Native Flow send + feature flag fallback
# ---------------------------------------------------------------------------


async def test_send_flow_builds_data_exchange_payload(monkeypatch):
    client = whatsapp_client.WhatsAppClient()
    captured = {}

    async def fake_post(payload):
        captured.update(payload)
        return {"messages": [{"id": "wamid.flow.out"}]}

    monkeypatch.setattr(client, "_post", fake_post)

    await client.send_flow(
        PHONE,
        flow_id="flow-123",
        body_text="Pick a slot",
        data={"service": "General Consultation"},
        header_text="Other Date & Time",
    )

    interactive = captured["interactive"]
    assert interactive["type"] == "flow"
    assert interactive["header"]["text"] == "Other Date & Time"
    parameters = interactive["action"]["parameters"]
    assert parameters["flow_message_version"] == "3"
    assert parameters["flow_action"] == "data_exchange"
    assert parameters["flow_id"] == "flow-123"
    assert parameters["flow_action_payload"]["screen"] == "AVAILABILITY"
    assert parameters["flow_action_payload"]["data"] == {
        "service": "General Consultation"
    }


class FlowRouter:
    def __init__(self, store) -> None:
        self.sessions = store
        self.wa = MagicMock()
        self.wa.send_flow = AsyncMock(return_value={})
        self.picker_calls = []

    async def _send_more_dates_list(self, phone, whatsapp_name, session):
        self.picker_calls.append((phone, whatsapp_name, session))


@pytest.fixture
def flow_router(tmp_session_db):
    router = FlowRouter(LocalSessionStore(tmp_session_db))
    express_booking._ACTIVE_ROUTER = router
    yield router
    express_booking._reset_express_state()


async def test_other_date_time_falls_back_to_text_picker(flow_router, monkeypatch):
    monkeypatch.setattr(express_booking.settings, "WHATSAPP_FLOW_ID", "")

    await express_booking.open_other_date_time(PHONE, "Test User")

    flow_router.wa.send_flow.assert_not_awaited()
    assert len(flow_router.picker_calls) == 1


async def test_other_date_time_sends_native_flow_when_configured(flow_router, monkeypatch):
    monkeypatch.setattr(express_booking.settings, "WHATSAPP_FLOW_ID", "flow-123")
    monkeypatch.setattr(express_booking.settings, "WHATSAPP_FLOW_MODE", "draft")
    flow_router.sessions.update_session(
        PHONE,
        pending_service="Hair Transplant Consultation",
        reschedule_booking_id="BK-OLD9",
    )

    await express_booking.open_other_date_time(PHONE, "Test User")

    flow_router.wa.send_flow.assert_awaited_once()
    kwargs = flow_router.wa.send_flow.await_args.kwargs
    assert kwargs["flow_id"] == "flow-123"
    assert kwargs["mode"] == "draft"
    assert kwargs["data"]["service"] == "Hair Transplant Consultation"
    assert kwargs["data"]["reschedule_ref_id"] == "BK-OLD9"
    assert flow_router.picker_calls == []


# ---------------------------------------------------------------------------
# 5. nfm_reply parsing + booking/reschedule completion
# ---------------------------------------------------------------------------


def _nfm_payload(response: dict) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "entry-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "contacts": [{"profile": {"name": "Test User"}, "wa_id": PHONE}],
                            "messages": [
                                {
                                    "id": "wamid.flow.in",
                                    "from": PHONE,
                                    "timestamp": "1700000000",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "nfm_reply",
                                        "nfm_reply": {
                                            "response_json": json.dumps(response)
                                        },
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def test_extract_messages_parses_nfm_reply(main_module):
    items = main_module._extract_messages(
        _nfm_payload(
            {
                "service": "General Consultation",
                "date": "2026-12-05",
                "time": "10:00",
                "reschedule_ref_id": "",
            }
        )
    )

    assert len(items) == 1
    assert items[0]["flow_response"] == {
        "service": "General Consultation",
        "date": "2026-12-05",
        "time": "10:00",
        "reschedule_ref_id": "",
    }


def _patch_flow_booking(engine, monkeypatch, *, booking_id="BK-FLOW1"):
    monkeypatch.setattr(google_services, "mark_lead_booked", AsyncMock())
    monkeypatch.setattr(session_store, "suppress_nudge", lambda *a, **k: None)
    engine.gws.is_slot_available = lambda *a, **k: True
    engine.gws.create_calendar_event = lambda **k: "evt-flow"
    engine.gws.create_booking_record = lambda **k: {"booking_id": booking_id}
    engine.gws.mark_booking_cancelled = lambda *a, **k: None
    engine.gws.cancel_calendar_event = lambda *a, **k: None


async def test_flow_submission_books_and_sends_boarding_pass(engine, monkeypatch):
    _patch_flow_booking(engine, monkeypatch)
    monkeypatch.setattr(engine, "_broadcast_waitlist_for_freed_booking", AsyncMock())

    await engine.handle_flow_submission(
        user_phone=PHONE,
        profile_name="Test User",
        message_id="wamid.flow.1",
        flow_response={
            "service": "General Consultation",
            "date": "2026-12-05",
            "time": "10:00",
            "reschedule_ref_id": "",
        },
    )

    card = engine.wa.send_text.await_args.args[1]
    assert card.startswith("✅ *BOOKING CONFIRMED*")
    assert "10:00 AM" in card
    assert "BK-FLOW1" in card
    assert "cancel" not in card.lower()


async def test_flow_submission_reschedules_and_releases_old_slot(engine, monkeypatch):
    _patch_flow_booking(engine, monkeypatch, booking_id="BK-NEW2")
    cancelled_events: list[str] = []
    cancelled_rows: list[int] = []
    notes: list[str] = []

    old_booking = {
        "booking_id": "BK-OLD2",
        "calendar_event_id": "evt-old",
        "_row_idx": 7,
        "appointment_date": "2026-12-05",
        "start_time": "15:00",
        "end_time": "15:30",
        "start_iso": "2026-12-05T15:00:00+05:30",
        "end_iso": "2026-12-05T15:30:00+05:30",
        "service": "General Consultation",
    }
    engine.gws.get_booking_by_id = lambda *a, **k: old_booking
    engine.gws.cancel_calendar_event = lambda event_id: cancelled_events.append(event_id)
    engine.gws.mark_booking_cancelled = lambda row_idx: cancelled_rows.append(row_idx)

    def create_booking(**kwargs):
        notes.append(kwargs.get("notes", ""))
        return {"booking_id": "BK-NEW2"}

    engine.gws.create_booking_record = create_booking
    monkeypatch.setattr(engine, "_broadcast_waitlist_for_freed_booking", AsyncMock())

    await engine.handle_flow_submission(
        user_phone=PHONE,
        profile_name="Test User",
        message_id="wamid.flow.2",
        flow_response={
            "service": "General Consultation",
            "date": "2026-12-05",
            "time": "10:00",
            "reschedule_ref_id": "BK-OLD2",
        },
    )

    card = engine.wa.send_text.await_args.args[1]
    assert card.startswith("✅ *BOOKING CONFIRMED*")
    assert "BK-NEW2" in card
    assert cancelled_events == ["evt-old"]
    assert cancelled_rows == [7]
    assert notes and "BK-OLD2" in notes[0]
    engine._broadcast_waitlist_for_freed_booking.assert_awaited_once()
