from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

import ai_enquiry
import google_services
import media_intake
import nudge
import session_store
import whatsapp_client
from scheduler import run_nudge_pass
from tests.conftest import make_webhook_payload

APP_SECRET = "test-app-secret"
PHONE = "919876543210"


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _post(main_module, body: bytes, headers: Optional[dict[str, str]] = None):
    client = TestClient(main_module.app)
    merged = {"content-type": "application/json"}
    merged.update(headers or {})
    return client.post("/webhook/whatsapp", content=body, headers=merged)


def _media_msg(
    media_type: str, mid: str, caption: Optional[str] = None, voice: Optional[bool] = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": f"media-{mid}"}
    if caption is not None:
        payload["caption"] = caption
    if voice is not None:
        payload["voice"] = voice
    msg: dict[str, Any] = {"id": mid, "timestamp": "1700000000", "type": media_type}
    msg[media_type] = payload
    return msg


def _media_body(msg: dict[str, Any]) -> bytes:
    return json.dumps(make_webhook_payload(msg=msg)).encode("utf-8")


def _patch_media_send(monkeypatch) -> AsyncMock:
    send = AsyncMock(return_value={})
    monkeypatch.setattr(whatsapp_client, "send_ai_buttons", send)
    return send


async def test_valid_signed_image_webhook_runs_media_intake_once(
    main_module, tmp_session_db, monkeypatch
):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)

    body = _media_body(_media_msg("image", "wamid.m3.img.1", caption="Rash on left arm"))
    resp = _post(
        main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)}
    )

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    await ai_enquiry.drain_background_tasks()

    send.assert_awaited_once()
    phone_arg, body_arg, buttons_arg = send.await_args.args
    assert phone_arg == PHONE
    assert body_arg == media_intake.build_media_reply("en")
    assert buttons_arg == media_intake.MEDIA_BUTTONS

    upsert.assert_awaited_once()
    assert upsert.await_args.args[0] == PHONE
    assert upsert.await_args.args[2] == 'Sent photo - "Rash on left arm"'
    assert upsert.await_args.args[5] == "New Enquiry"
    assert upsert.await_args.kwargs.get("concern_mode") == "append"


async def test_valid_signed_audio_voice_note_webhook_leads_with_voice_note(
    main_module, tmp_session_db, monkeypatch
):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)

    body = _media_body(_media_msg("audio", "wamid.m3.audio.1", voice=True))
    resp = _post(
        main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)}
    )

    assert resp.status_code == 200
    await ai_enquiry.drain_background_tasks()

    send.assert_awaited_once()
    upsert.assert_awaited_once()
    assert upsert.await_args.args[2] == "Sent voice note"


async def test_unsigned_and_badly_signed_media_webhooks_are_rejected(
    main_module, mock_wa, tmp_session_db, monkeypatch
):
    send = _patch_media_send(monkeypatch)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)

    body = _media_body(_media_msg("image", "wamid.m3.sec.1", caption="Rash"))

    missing = _post(main_module, body)
    badly_signed = _post(main_module, body, {"X-Hub-Signature-256": _sign("wrong-secret", body)})

    assert missing.status_code == 403
    assert badly_signed.status_code == 403
    send.assert_not_awaited()


async def test_duplicate_wamid_media_webhook_is_handled_once(
    main_module, mock_wa, tmp_session_db, monkeypatch
):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", APP_SECRET)
    main_module.engine.sessions.is_duplicate_message = MagicMock(side_effect=[False, True])

    body = _media_body(_media_msg("image", "wamid.m3.dup.1", caption="Rash"))

    first = _post(main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)})
    second = _post(main_module, body, {"X-Hub-Signature-256": _sign(APP_SECRET, body)})

    assert first.status_code == 200
    assert second.status_code == 200
    await ai_enquiry.drain_background_tasks()

    send.assert_awaited_once()
    upsert.assert_awaited_once()


async def test_media_from_doctor_number_is_silently_ignored(engine, doctor_phone, tmp_session_db, monkeypatch):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    await engine.handle_media_entry(
        {
            "user_phone": doctor_phone,
            "profile_name": "Doctor",
            "message_id": "wamid.m3.doc.1",
            "message_text": "",
            "media_type": "image",
            "is_voice": False,
            "caption": "Rash",
        }
    )

    send.assert_not_awaited()
    upsert.assert_not_awaited()


async def test_emergency_caption_sends_emergency_reply_not_media_intake(
    engine, tmp_session_db, monkeypatch
):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    await engine.handle_media_entry(
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.m3.emg.1",
            "message_text": "",
            "media_type": "image",
            "is_voice": False,
            "caption": "Severe bleeding after surgery",
        }
    )

    engine.wa.send_ai_buttons.assert_awaited_once()
    send_args = engine.wa.send_ai_buttons.await_args.args
    assert "Urgent Medical Alert" in send_args[1]
    assert send_args[2] == [{"id": "ai_human", "title": "Request Callback"}]
    send.assert_not_awaited()
    upsert.assert_not_awaited()


async def test_clean_caption_media_lead_note_includes_caption(engine, tmp_session_db, monkeypatch):
    send = _patch_media_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    await engine.handle_media_entry(
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.m3.cap.1",
            "message_text": "",
            "media_type": "image",
            "is_voice": False,
            "caption": "Rash on left arm",
        }
    )
    await ai_enquiry.drain_background_tasks()

    send.assert_awaited_once()
    assert upsert.await_args.args[2] == 'Sent photo - "Rash on left arm"'


async def test_media_during_active_booking_state_keeps_session_state(engine, tmp_session_db, monkeypatch):
    send = _patch_media_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    engine.sessions.update_session(PHONE, state="AWAITING_SLOT_CHOICE")

    await engine.handle_media_entry(
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.m3.state.1",
            "message_text": "",
            "media_type": "video",
            "is_voice": False,
            "caption": "",
        }
    )

    assert engine.sessions.get_session(PHONE)["state"] == "AWAITING_SLOT_CHOICE"


async def test_sticker_and_location_payloads_are_still_ignored(
    main_module, mock_wa, tmp_session_db, monkeypatch
):
    dispatch = MagicMock()
    monkeypatch.setattr(main_module.engine, "process_incoming_message", dispatch)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")

    for msg in (
        {"id": "wamid.m3.sticker.1", "timestamp": "1700000000", "type": "sticker", "sticker": {"id": "s1"}},
        {"id": "wamid.m3.loc.1", "timestamp": "1700000000", "type": "location", "location": {"latitude": 9.9, "longitude": 76.2}},
    ):
        body = json.dumps(make_webhook_payload(msg=msg)).encode("utf-8")
        resp = _post(main_module, body)

        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    dispatch.assert_not_called()


async def test_text_message_still_uses_ai_path_and_media_does_not(
    main_module, mock_wa, tmp_session_db, monkeypatch
):
    ai_hook = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_enquiry, "handle_free_text", ai_hook)
    monkeypatch.setattr(main_module.engine, "wa", mock_wa)
    monkeypatch.setattr(main_module.settings, "META_APP_SECRET", "")

    text_resp = _post(
        main_module,
        json.dumps(make_webhook_payload(msg={"id": "wamid.m3.txt.1", "timestamp": "1700000000", "type": "text", "text": {"body": "Hello clinic"}})).encode("utf-8"),
    )
    assert text_resp.status_code == 200
    await ai_enquiry.drain_background_tasks()
    ai_hook.assert_awaited_once()

    media_send = _patch_media_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    media_body = _media_body(_media_msg("image", "wamid.m3.medi.1", caption="Rash"))
    media_resp = _post(main_module, media_body)
    assert media_resp.status_code == 200

    assert ai_hook.await_count == 1
    media_send.assert_awaited_once()


async def test_media_lead_does_not_downgrade_booked_status(engine, tmp_session_db, monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", PHONE]
    ws.row_values.return_value = [
        PHONE,
        "Test User",
        "Hair loss",
        "svc_hair",
        "en",
        "Booked",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)
    send = _patch_media_send(monkeypatch)

    await engine.handle_media_entry(
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.m3.booked.1",
            "message_text": "",
            "media_type": "image",
            "is_voice": False,
            "caption": "Rash",
        }
    )
    await ai_enquiry.drain_background_tasks()

    send.assert_awaited_once()
    merged = ws.update.call_args.args[1][0]
    assert merged[5] == "Booked"


async def test_media_enquiry_nudge_fires_after_15_minutes_of_silence(
    engine, tmp_session_db, monkeypatch
):
    _patch_media_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    send_nudge = AsyncMock(return_value=True)
    monkeypatch.setattr(nudge, "send_nudge", send_nudge)

    await engine.handle_media_entry(
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.m3.nudge.1",
            "message_text": "",
            "media_type": "image",
            "is_voice": False,
            "caption": "",
        }
    )
    await ai_enquiry.drain_background_tasks()

    due_now = datetime.now(session_store.settings.tz) + timedelta(minutes=20)
    due = session_store.get_due_enquiry_nudges(now=due_now)
    assert [c.phone for c in due] == [PHONE]

    stats = await run_nudge_pass(now=due_now)
    assert stats.sent == 1
    send_nudge.assert_awaited_once()
    assert session_store.get_due_enquiry_nudges(now=due_now) == []
