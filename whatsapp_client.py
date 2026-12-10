import asyncio
import logging
import uuid
from typing import Any, Optional
import httpx

from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# One pooled client per event loop: keeps TCP/TLS connections warm across Meta
# Graph API calls instead of paying a handshake on every message.
_client: Optional[httpx.AsyncClient] = None
_client_loop: Optional[asyncio.AbstractEventLoop] = None

CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 15.0


def _get_client() -> httpx.AsyncClient:
    """Returns the pooled client, recreating it if closed or on a new loop."""
    global _client, _client_loop

    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
            limits=httpx.Limits(
                max_connections=50,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            ),
        )
        _client_loop = loop
    return _client


async def close_client() -> None:
    """Closes the pooled client; wired into FastAPI's lifespan shutdown."""
    global _client, _client_loop

    client, _client, _client_loop = _client, None, None
    if client is not None and not client.is_closed:
        await client.aclose()


class WhatsAppClient:
    def __init__(self) -> None:
        self.url = settings.whatsapp_messages_url
        self.headers = {
            "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        }

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await _get_client().post(self.url, headers=self.headers, json=payload)
        if resp.status_code >= 400:
            logger.error(
                "Meta WhatsApp API error %s: %s", resp.status_code, resp.text
            )
        resp.raise_for_status()
        return resp.json()

    async def send_typing_indicator(self, message_id: str) -> None:
        """Shows the native WhatsApp typing bubble; never raises to the caller."""
        if not message_id:
            return
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        }
        try:
            await self._post(payload)
        except Exception as exc:
            logger.warning(
                "typing_indicator_failed message_id=%s: %s", message_id, exc
            )

    async def mark_as_read(self, message_id: str) -> None:
        """Marks an incoming WhatsApp message as read (blue ticks)."""
        if not message_id:
            return
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        try:
            await self._post(payload)
        except Exception as exc:
            logger.warning("Failed to mark message %s as read: %s", message_id, exc)

    async def send_text(self, to_phone: str, body: str) -> dict[str, Any]:
        """Sends a standard WhatsApp text message."""
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone.strip(),
            "type": "text",
            "text": {"preview_url": False, "body": body},
        }
        return await self._post(payload)

    async def send_interactive_buttons(
        self,
        to_phone: str,
        body_text: str,
        buttons: list[tuple[str, str]],
        header_text: str | None = None,
        footer_text: str | None = None,
    ) -> dict[str, Any]:
        """
        Sends an interactive button message (max 3 buttons).
        Each tuple in `buttons` is (button_id, button_title <= 20 chars).
        """
        action_buttons = [
            {
                "type": "reply",
                "reply": {
                    "id": btn_id[:256],
                    "title": btn_title[:20],
                },
            }
            for btn_id, btn_title in buttons[:3]
        ]

        interactive: dict[str, Any] = {
            "type": "button",
            "body": {"text": body_text[:1024]},
            "action": {"buttons": action_buttons},
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": str(to_phone).strip(),
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post(payload)

    async def send_interactive_list(
        self,
        to_phone: str,
        body_text: str,
        button_label: str,
        sections: list[dict[str, Any]],
        header_text: str | None = None,
        footer_text: str | None = None,
    ) -> dict[str, Any]:
        """
        Sends a native WhatsApp Interactive List (up to 10 total rows across sections).
        Each section dict: {"title": str, "rows": [{"id": str, "title": str, "description": str}]}
        Enforces Meta's strict character limits (title <= 24, description <= 72, max 10 rows).
        """
        sanitized_sections: list[dict[str, Any]] = []
        remaining_rows = 10

        for sec in sections:
            if remaining_rows <= 0:
                break
            rows_out: list[dict[str, str]] = []
            for row in sec.get("rows", [])[:remaining_rows]:
                row_obj: dict[str, str] = {
                    "id": str(row["id"])[:200],
                    "title": str(row["title"])[:24],
                }
                desc = str(row.get("description", "")).strip()
                if desc:
                    row_obj["description"] = desc[:72]
                rows_out.append(row_obj)
                remaining_rows -= 1

            if rows_out:
                sanitized_sections.append(
                    {
                        "title": str(sec.get("title", "Options"))[:24],
                        "rows": rows_out,
                    }
                )

        interactive: dict[str, Any] = {
            "type": "list",
            "body": {"text": body_text[:1024]},
            "action": {
                "button": button_label[:20],
                "sections": sanitized_sections,
            },
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone.strip(),
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post(payload)

    async def send_flow(
        self,
        to_phone: str,
        flow_id: str = "",
        body_text: str = "Choose a date and time",
        *,
        flow_token: str = "",
        screen: str = "AVAILABILITY",
        data: Optional[dict[str, Any]] = None,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        cta: str = "Book Now",
        mode: Optional[str] = None,
    ) -> dict[str, Any]:
        """Sends a native WhatsApp Flow card (data_exchange, Flow v3)."""
        resolved_flow_id = str(flow_id or settings.WHATSAPP_FLOW_ID or "").strip()
        if not resolved_flow_id:
            raise ValueError("missing_flow_id")

        parameters: dict[str, Any] = {
            "flow_message_version": "3",
            "flow_token": str(flow_token or uuid.uuid4().hex),
            "flow_id": resolved_flow_id,
            "flow_cta": str(cta or "Book Now")[:20],
            "flow_action": "data_exchange",
            "flow_action_payload": {
                "screen": str(screen or "AVAILABILITY"),
                "data": dict(data or {}),
            },
        }
        flow_mode = str(
            mode if mode is not None else getattr(settings, "WHATSAPP_FLOW_MODE", "")
        ).strip()
        if flow_mode and flow_mode.lower() != "published":
            parameters["mode"] = flow_mode

        interactive: dict[str, Any] = {
            "type": "flow",
            "body": {"text": str(body_text or "Choose a date and time")[:1024]},
            "action": {"name": "flow", "parameters": parameters},
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": str(header_text)[:60]}
        if footer_text:
            interactive["footer"] = {"text": str(footer_text)[:60]}

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": str(to_phone).strip(),
            "type": "interactive",
            "interactive": interactive,
        }
        return await self._post(payload)

    async def send_ai_buttons(
        self,
        to: str,
        body: str,
        buttons: list[dict[str, str]],
    ) -> None:
        """Sends ONE AI answer with up to three quick-reply buttons."""
        if not isinstance(buttons, list) or not 1 <= len(buttons) <= 3:
            raise ValueError("invalid_buttons")
        if not isinstance(body, str) or not 1 <= len(body) <= 1024:
            raise ValueError("invalid_body")

        action_buttons: list[dict[str, Any]] = []
        for button in buttons:
            button_id = str(button.get("id", ""))
            title = str(button.get("title", ""))
            if not 1 <= len(button_id) <= 256:
                raise ValueError("invalid_button_id")
            if not 1 <= len(title) <= 20:
                raise ValueError("invalid_button_title")
            action_buttons.append(
                {
                    "type": "reply",
                    "reply": {"id": button_id, "title": title},
                }
            )

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": str(to).strip(),
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {"buttons": action_buttons},
            },
        }
        await self._post(payload)

    async def send_template(
        self,
        to_phone: str,
        template_name: str,
        body_params: list[str],
        button_payloads: list[str] | None = None,
        language_code: str = "en",
    ) -> dict[str, Any]:
        """Sends an approved Meta WhatsApp Template with optional quick-reply payloads."""
        components: list[dict[str, Any]] = []
        if body_params:
            components.append(
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in body_params],
                }
            )
        if button_payloads:
            for idx, payload_id in enumerate(button_payloads[:3]):
                components.append(
                    {
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": str(idx),
                        "parameters": [{"type": "payload", "payload": payload_id}],
                    }
                )

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone.strip(),
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": components,
            },
        }
        return await self._post(payload)


UNDELIVERABLE_ERROR_CODE = 131026
TEMPLATE_NOT_APPROVED_ERROR_CODE = 132001


def meta_error_code(exc: Exception) -> Optional[int]:
    """Best-effort extraction of Meta's numeric error code from a failed send."""
    response = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    for key in ("code", "error_subcode"):
        try:
            return int(error.get(key))
        except (TypeError, ValueError):
            continue
    return None


async def send_template(
    to_phone: str,
    template_name: str,
    body_params: list[str],
    language_code: str = "en",
) -> dict[str, Any]:
    """Sends an approved Utility template.

    Meta error ``131026`` (recipient not on WhatsApp) means the message can
    never be delivered, so it is logged and reported instead of raised: a
    voice booking must still succeed when WhatsApp is unreachable.
    """
    try:
        return await WhatsAppClient().send_template(
            to_phone=to_phone,
            template_name=template_name,
            body_params=body_params,
            language_code=language_code,
        )
    except httpx.HTTPStatusError as exc:
        if meta_error_code(exc) == UNDELIVERABLE_ERROR_CODE:
            logger.warning(
                "template_undeliverable template=%s to=%s code=%s",
                template_name,
                "******" + str(to_phone)[-4:],
                UNDELIVERABLE_ERROR_CODE,
            )
            return {"ok": False, "undeliverable": True}
        raise


async def send_ai_buttons(
    to: str,
    body: str,
    buttons: list[dict[str, str]],
) -> None:
    """Module-level wrapper used by ai_enquiry (keeps the existing HTTP stack)."""
    await WhatsAppClient().send_ai_buttons(to, body, buttons)


async def send_buttons(
    to_phone: str,
    body_text: str,
    buttons: list[tuple[str, str]],
    header_text: str | None = None,
    footer_text: str | None = None,
) -> dict[str, Any]:
    """Module-level interactive reply-buttons send.

    Used for the free-form fallback while a scheduled Utility template is still
    pending Meta approval, so the caller stays inside the 24h service window.
    """
    return await WhatsAppClient().send_interactive_buttons(
        to_phone=to_phone,
        body_text=body_text,
        buttons=buttons,
        header_text=header_text,
        footer_text=footer_text,
    )


async def send_typing_indicator(message_id: str) -> None:
    """Module-level typing indicator helper; safe to queue as a webhook task."""
    await WhatsAppClient().send_typing_indicator(message_id)
