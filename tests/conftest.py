from __future__ import annotations

import asyncio
import importlib
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import gspread
import httpx
import pytest

import booking_engine
import session_store
from session_store import LocalSessionStore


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
    return wa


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
