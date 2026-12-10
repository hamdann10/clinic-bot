import asyncio
import hashlib
import hmac
import inspect
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response

import flow_endpoint
import internal_api
import whatsapp_client
from booking_engine import ClinicBookingEngine
from config import get_settings
from flow_crypto import FlowDecryptionError
from scheduler import ClinicReminderScheduler

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("clinic_webhook")


engine = ClinicBookingEngine()
scheduler = ClinicReminderScheduler(gws=engine.gws, wa=engine.wa, sessions=engine.sessions)

# The voice agent's Single-Writer API reuses this exact engine, so it shares the
# same Calendar client, Sheets caches and slot logic as the WhatsApp flow.
internal_api.set_engine(engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(scheduler.start_loop())
    try:
        yield
    finally:
        scheduler.stop()
        task.cancel()
        try:
            await whatsapp_client.close_client()
        except Exception:
            logger.warning("whatsapp_client_close_failed", exc_info=True)


def _docs_urls(env: str) -> dict[str, Any]:
    """Disables schema/documentation routes when running in production."""
    if str(env).strip().lower() == "production":
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {}


app = FastAPI(
    title="WhatsApp Clinic Booking & Revenue Recovery Engine",
    version="1.1.0",
    lifespan=lifespan,
    **_docs_urls(settings.ENV),
)

app.include_router(internal_api.router)


def _verify_meta_signature(raw_body: bytes, header_value: str, app_secret: str) -> bool:
    """Validates Meta's X-Hub-Signature-256 header against the raw request body."""
    if not app_secret:
        return True

    header_value = (header_value or "").strip()
    if not header_value.startswith("sha256="):
        return False

    provided = header_value.split("=", 1)[1].strip().lower()
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected, provided)
    except TypeError:
        return False


async def _is_duplicate_message(message_id: str) -> bool:
    """Returns True when Meta is retrying a webhook we already processed."""
    if not message_id:
        return False
    try:
        result = await asyncio.to_thread(
            engine.sessions.is_duplicate_message, message_id
        )
    except Exception:
        logger.warning("wamid_dedupe_check_failed", exc_info=True)
        return False
    return result is True


@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "timezone": settings.TIMEZONE}


@app.post("/admin/run-scheduler")
async def trigger_scheduler_now() -> dict[str, Any]:
    """Manually triggers a 24h reminder & follow-up check cycle for immediate testing."""
    stats = await scheduler.run_cycle()
    return {"status": "completed", **stats}

@app.post("/admin/run-roi-digest")
async def trigger_roi_digest_now() -> dict[str, Any]:
    """Manually sends the Weekly Clinic Report to DOCTOR_PHONE for immediate testing."""
    return await scheduler.send_weekly_roi_digest()


@app.get("/webhook/whatsapp")
@app.get("/webhook/whatsapp-webhook")
async def verify_whatsapp_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    """Handles Meta's Webhook Verification Challenge."""
    if hub_mode == "subscribe" and hub_verify_token == settings.WHATSAPP_VERIFY_TOKEN:
        logger.info("Meta WhatsApp Webhook verified successfully.")
        return Response(content=hub_challenge, media_type="text/plain", status_code=200)

    logger.warning("Webhook verification failed. Received token: %s", hub_verify_token)
    raise HTTPException(status_code=403, detail="Invalid verify token")


def _reply_text(title: str, reply_id: str = "") -> str:
    """Normalises any WhatsApp reply to the router's `Title (id)` shape.

    Interactive replies carry ``title``/``id`` while template quick-reply taps
    carry ``text``/``payload`` (and may omit the payload entirely). Both must
    reach the deterministic router identically so a single parser can route them.
    """
    title = str(title or "").strip()
    reply_id = str(reply_id or "").strip()
    return f"{title} ({reply_id})" if reply_id else title


def _extract_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extracts actionable user text, interactive button, template quick-reply, and media messages."""
    extracted: list[dict[str, Any]] = []

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            # Ignore delivery/read status updates
            if "statuses" in value and "messages" not in value:
                continue

            contacts = value.get("contacts", [])
            profile_name = ""
            if contacts:
                profile_name = contacts[0].get("profile", {}).get("name", "")

            for msg in value.get("messages", []):
                msg_type = msg.get("type")
                user_phone = msg.get("from", "")
                message_id = msg.get("id", "")
                text_body = ""
                media_type: Optional[str] = None
                is_voice = False
                caption = ""
                flow_response: Optional[dict[str, Any]] = None

                if msg_type == "text":
                    text_body = msg.get("text", {}).get("body", "").strip()
                elif msg_type == "interactive":
                    interactive = msg.get("interactive", {})
                    if interactive.get("type") == "button_reply":
                        btn = interactive.get("button_reply", {})
                        text_body = _reply_text(btn.get("title", ""), btn.get("id", ""))
                    elif interactive.get("type") == "list_reply":
                        lst = interactive.get("list_reply", {})
                        text_body = _reply_text(lst.get("title", ""), lst.get("id", ""))
                    elif interactive.get("type") == "nfm_reply":
                        # WhatsApp Flow completion: response_json carries the
                        # selected service/date/time as a JSON string.
                        nfm = interactive.get("nfm_reply", {}) or {}
                        raw_response = nfm.get("response_json", "")
                        if isinstance(raw_response, dict):
                            flow_response = raw_response
                        else:
                            try:
                                parsed = json.loads(str(raw_response or "{}"))
                            except Exception:
                                parsed = {}
                            flow_response = parsed if isinstance(parsed, dict) else {}
                elif msg_type == "button":
                    # Quick-reply taps on outbound Meta Template messages arrive
                    # as {"text": "Confirm Visit", "payload": "..."} with the
                    # payload sometimes omitted, so keep the label routable.
                    btn = msg.get("button", {}) or {}
                    text_body = _reply_text(btn.get("text", ""), btn.get("payload", ""))
                elif msg_type in ("audio", "image", "video", "document"):
                    media_type = msg_type
                    media_payload = msg.get(msg_type, {}) or {}
                    if msg_type == "audio":
                        is_voice = media_payload.get("voice") is True
                    else:
                        caption = str(media_payload.get("caption", "") or "")

                if user_phone and (
                    text_body or media_type is not None or flow_response is not None
                ):
                    item = {
                        "user_phone": user_phone,
                        "profile_name": profile_name,
                        "message_id": message_id,
                        "message_text": text_body,
                        "media_type": media_type,
                        "is_voice": is_voice,
                        "caption": caption,
                    }
                    if flow_response is not None:
                        item["flow_response"] = flow_response
                    extracted.append(item)
    return extracted


async def _process_message_with_post_reply_tasks(
    item: dict[str, Any],
    post_reply_tasks: BackgroundTasks,
) -> None:
    """Runs the router, then flushes the slow Sheets writes it queued."""
    try:
        if item.get("flow_response") is not None:
            outcome = engine.handle_flow_submission(
                user_phone=item["user_phone"],
                profile_name=item["profile_name"],
                message_id=item["message_id"],
                flow_response=item["flow_response"],
                background_tasks=post_reply_tasks,
            )
        else:
            outcome = engine.process_incoming_message(
                user_phone=item["user_phone"],
                profile_name=item["profile_name"],
                message_id=item["message_id"],
                message_text=item["message_text"],
                background_tasks=post_reply_tasks,
            )
        if inspect.isawaitable(outcome):
            await outcome
    finally:
        await post_reply_tasks()


@app.post("/webhook/whatsapp")
@app.post("/webhook/whatsapp-webhook")
async def receive_whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, str]:
    """Receives incoming WhatsApp events and dispatches them asynchronously."""
    raw_body = await request.body()
    if not _verify_meta_signature(
        raw_body,
        request.headers.get("X-Hub-Signature-256", ""),
        settings.META_APP_SECRET,
    ):
        logger.warning("webhook_signature_rejected")
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        payload = json.loads(raw_body)
    except Exception:
        return {"status": "ignored_invalid_json"}

    messages = _extract_messages(payload)
    for item in messages:
        if await _is_duplicate_message(item["message_id"]):
            logger.info("duplicate_webhook_suppressed")
            continue
        if item.get("message_id"):
            # Queued first so the native "typing..." bubble appears while the
            # deterministic router and AI fallback are still working.
            background_tasks.add_task(
                whatsapp_client.send_typing_indicator, item["message_id"]
            )
        if item.get("media_type") is not None:
            await engine.handle_media_entry(item)
            continue
        background_tasks.add_task(
            _process_message_with_post_reply_tasks,
            item,
            BackgroundTasks(),
        )

    return {"status": "ok"}


@app.post("/webhook/whatsapp-flow")
async def receive_whatsapp_flow(request: Request) -> Response:
    """Handles encrypted WhatsApp Flow (data_exchange) requests."""
    raw_body = await request.body()
    app_secret = str(
        getattr(settings, "APP_SECRET", "") or settings.META_APP_SECRET or ""
    )
    if not flow_endpoint.verify_flow_signature(
        raw_body,
        request.headers.get("X-Hub-Signature-256", ""),
        app_secret,
    ):
        logger.warning("whatsapp_flow_signature_rejected")
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        encrypted_response = await flow_endpoint.handle_encrypted_request(
            raw_body,
            engine,
            settings.WHATSAPP_FLOW_PRIVATE_KEY,
        )
    except FlowDecryptionError:
        # 421 tells Meta to re-fetch the public key and retry.
        logger.warning("whatsapp_flow_decrypt_failed")
        raise HTTPException(status_code=421, detail="Cannot decrypt flow request")

    return Response(content=encrypted_response, media_type="text/plain")


@app.post("/webhook/missed-call")
async def receive_missed_call_webhook(
    request: Request,
    secret: str = Query(default=""),
) -> dict[str, Any]:
    """
    Receives missed-call triggers from Android MacroDroid, Exotel, or MyOperator
    and sends an instant WhatsApp booking prompt with a 1-hour per-caller cooldown.
    """
    header_secret = request.headers.get("X-Webhook-Secret", "")
    provided_secret = header_secret or secret
    if settings.MISSED_CALL_WEBHOOK_SECRET and provided_secret != settings.MISSED_CALL_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    caller_phone = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        caller_phone = str(
            body.get("caller_phone")
            or body.get("From")
            or body.get("caller_number")
            or body.get("phone")
            or ""
        ).strip()
    else:
        form = await request.form()
        caller_phone = str(
            form.get("caller_phone")
            or form.get("From")
            or form.get("caller_number")
            or form.get("phone")
            or ""
        ).strip()

    if not caller_phone:
        raise HTTPException(status_code=400, detail="Missing caller_phone")

    result = await engine.handle_missed_call(caller_phone)
    return result

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)