from __future__ import annotations

import asyncio
import importlib
import sys
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import gspread
import httpx
import pytest

import ai_enquiry
import booking_engine
import session_store
from session_store import LocalSessionStore


@pytest.fixture(autouse=True)
def _reset_sprint3_state():
    """Isolate Sprint 3 in-memory dedupe/cooldown state around every test."""
    import importlib

    def _reset() -> None:
        reset_ai = getattr(ai_enquiry, "_reset_ai_state", None)
        if callable(reset_ai):
            reset_ai()
        try:
            express_booking = importlib.import_module("express_booking")
        except Exception:
            express_booking = None
        reset_express = (
            getattr(express_booking, "_reset_express_state", None)
            if express_booking
            else None
        )
        if callable(reset_express):
            reset_express()
        try:
            media_intake = importlib.import_module("media_intake")
        except Exception:
            media_intake = None
        reset_media = getattr(media_intake, "_reset_media_state", None) if media_intake else None
        if callable(reset_media):
            reset_media()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail loudly if a test accidentally reaches a real HTTP or Google endpoint."""

    async def _blocked_send(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("network blocked in tests")

    def _blocked_google(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("network blocked in tests")

    monkeypatch.setattr(httpx.AsyncClient, "send", _blocked_send)
    monkeypatch.setattr(gspread, "service_account", _blocked_google)
    monkeypatch.setattr(gspread, "authorize", _blocked_google)


@pytest.fixture
def tmp_session_db(tmp_path, monkeypatch) -> Any:
    """Create an isolated SQLite database and never touch clinic_sessions.db."""
    db_path = tmp_path / "clinic_sessions_test.db"
    monkeypatch.setattr(session_store, "DB_PATH", db_path)
    LocalSessionStore(db_path)
    return db_path


@pytest.fixture
def mock_gs() -> MagicMock:
    return MagicMock(name="google_workspace_client")


@pytest.fixture
def mock_wa() -> MagicMock:
    wa = MagicMock(name="whatsapp_client")
    wa.mark_as_read = AsyncMock(return_value=None)
    wa.send_text = AsyncMock(return_value={})
    wa.send_interactive_buttons = AsyncMock(return_value={})
    wa.send_interactive_list = AsyncMock(return_value={})
    wa.send_template = AsyncMock(return_value={})
    wa.send_ai_buttons = AsyncMock(return_value={})
    wa.send_flow = AsyncMock(return_value={})
    return wa


def _call_args_list(method: Any) -> list[Any]:
    return list(getattr(method, "await_args_list", []) or [])


def _collect_interactive(mock_wa: Any) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []

    for call in _call_args_list(mock_wa.send_ai_buttons):
        args = call.args
        if len(args) >= 3:
            payloads.append(
                {
                    "type": "button",
                    "to": args[0],
                    "body": args[1],
                    "buttons": list(args[2]),
                }
            )

    for call in _call_args_list(mock_wa.send_interactive_buttons):
        kwargs = call.kwargs
        args = call.args
        payloads.append(
            {
                "type": "button",
                "to": kwargs.get("to_phone", args[0] if args else ""),
                "body": kwargs.get("body_text", args[1] if len(args) > 1 else ""),
                "buttons": [
                    {"id": btn[0], "title": btn[1]}
                    for btn in kwargs.get("buttons", args[2] if len(args) > 2 else [])
                ],
                "header": kwargs.get("header_text"),
                "footer": kwargs.get("footer_text"),
            }
        )

    for call in _call_args_list(mock_wa.send_interactive_list):
        kwargs = call.kwargs
        args = call.args
        rows = []
        for section in kwargs.get("sections", args[3] if len(args) > 3 else []):
            rows.extend(section.get("rows", []))
        payloads.append(
            {
                "type": "list",
                "to": kwargs.get("to_phone", args[0] if args else ""),
                "body": kwargs.get("body_text", args[1] if len(args) > 1 else ""),
                "rows": rows,
                "header": kwargs.get("header_text"),
                "footer": kwargs.get("footer_text"),
            }
        )

    return payloads


def _collect_texts(mock_wa: Any) -> list[str]:
    return [
        str(call.args[1])
        for call in _call_args_list(mock_wa.send_text)
        if len(call.args) >= 2
    ]


def _collect_reply_buttons(mock_wa: Any) -> list[dict[str, str]]:
    buttons: list[dict[str, str]] = []
    for payload in _collect_interactive(mock_wa):
        buttons.extend(payload.get("buttons", []))
    return buttons


def _collect_list_titles(mock_wa: Any) -> list[str]:
    titles: list[str] = []
    for payload in _collect_interactive(mock_wa):
        for row in payload.get("rows", []):
            titles.append(str(row.get("title", "")))
    return titles


@pytest.fixture
def sent_interactive(mock_wa) -> list[dict[str, Any]]:
    """Every interactive payload captured by mock_wa, in send order."""
    return _collect_interactive(mock_wa)


@pytest.fixture
def sent_texts(mock_wa) -> list[str]:
    """Every plain-text body captured by mock_wa, in send order."""
    return _collect_texts(mock_wa)


@pytest.fixture
def all_reply_buttons(mock_wa) -> list[dict[str, str]]:
    """Flattened reply buttons across every interactive send."""
    return _collect_reply_buttons(mock_wa)


@pytest.fixture
def all_list_row_titles(mock_wa) -> list[str]:
    """Flattened list-row titles across every list send."""
    return _collect_list_titles(mock_wa)


@pytest.fixture
def engine(tmp_session_db, mock_gs, mock_wa):
    """Build the router without running its real Google/WhatsApp constructor."""
    eng = booking_engine.ClinicBookingEngine.__new__(booking_engine.ClinicBookingEngine)
    eng.gws = mock_gs
    eng.wa = mock_wa
    eng.sessions = LocalSessionStore(tmp_session_db)
    eng._settings_cache = {}
    eng._services_cache = (0.0, [])
    eng._claim_lock = asyncio.Lock()
    return eng


@pytest.fixture
def doctor_phone(monkeypatch) -> str:
    phone = "919876543210"
    monkeypatch.setattr(booking_engine.settings, "DOCTOR_PHONE", phone)
    return phone


@pytest.fixture
def main_module(monkeypatch):
    """Import main.py with its module-level engine replaced by mocks."""
    fake_gws = MagicMock(name="module_google_client")
    fake_wa = MagicMock(name="module_whatsapp_client")
    fake_sessions = MagicMock(name="module_session_store")

    monkeypatch.setattr(
        booking_engine, "GoogleWorkspaceClient", MagicMock(return_value=fake_gws)
    )
    monkeypatch.setattr(
        booking_engine, "WhatsAppClient", MagicMock(return_value=fake_wa)
    )
    monkeypatch.setattr(
        booking_engine, "LocalSessionStore", MagicMock(return_value=fake_sessions)
    )

    sys.modules.pop("main", None)
    module = importlib.import_module("main")
    yield module
    sys.modules.pop("main", None)


def make_webhook_payload(
    *,
    wa_id: str = "919876543210",
    name: str = "Test User",
    msg: dict[str, Any],
) -> dict[str, Any]:
    message = dict(msg)
    message.setdefault("from", wa_id)
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "test-entry",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "919000000000",
                                "phone_number_id": "test-phone-id",
                            },
                            "contacts": [
                                {
                                    "profile": {"name": name},
                                    "wa_id": wa_id,
                                }
                            ],
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def text_msg(body: str, mid: str = "wamid.1") -> dict[str, Any]:
    return {
        "id": mid,
        "timestamp": "1700000000",
        "type": "text",
        "text": {"body": body},
    }


def button_msg(button_id: str, mid: str = "wamid.2") -> dict[str, Any]:
    return {
        "id": mid,
        "timestamp": "1700000000",
        "type": "interactive",
        "interactive": {
            "type": "button_reply",
            "button_reply": {"id": button_id, "title": f"Button {button_id}"},
        },
    }


def template_button_msg(
    text: str, payload: Optional[str] = None, mid: str = "wamid.4"
) -> dict[str, Any]:
    """A tap on a Quick Reply button inside an outbound Meta Template."""
    button: dict[str, Any] = {"text": text}
    if payload is not None:
        button["payload"] = payload
    return {
        "id": mid,
        "timestamp": "1700000000",
        "type": "button",
        "button": button,
    }


def list_msg(row_id: str, mid: str = "wamid.3") -> dict[str, Any]:
    return {
        "id": mid,
        "timestamp": "1700000000",
        "type": "interactive",
        "interactive": {
            "type": "list_reply",
            "list_reply": {"id": row_id, "title": f"Row {row_id}"},
        },
    }
