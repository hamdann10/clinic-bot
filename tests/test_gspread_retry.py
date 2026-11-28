from __future__ import annotations

import json
import threading
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import MagicMock

import pytest
import requests
import urllib3.util.retry
from requests.adapters import HTTPAdapter

import google_services
from google_services import (
    _get_gspread_session,
    _mount_retry_adapter,
    build_gspread_retry,
)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(urllib3.util.retry.time, "sleep", lambda *_: None)


def _fake_client(session: Optional[requests.Session] = None) -> MagicMock:
    client = MagicMock(name="gspread_client")
    if session is not None:
        client.http_client.session = session
    return client


def _session_with_retry() -> requests.Session:
    session = requests.Session()
    client = _fake_client(session)
    assert _mount_retry_adapter(client) is session
    return session


class _SequenceHandler(BaseHTTPRequestHandler):
    def _respond(self) -> None:
        self.server.call_count += 1  # type: ignore[attr-defined]
        idx = self.server.call_count - 1  # type: ignore[attr-defined]
        responses: List[int] = self.server.responses  # type: ignore[attr-defined]
        status = responses[idx] if 0 <= idx < len(responses) else 200
        payload = json.dumps({"status": status}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._respond()

    def do_PUT(self) -> None:
        self._respond()

    def do_POST(self) -> None:
        self._respond()

    def log_message(self, *args: Any) -> None:
        pass


class _DropThenRespondHandler(BaseHTTPRequestHandler):
    def _respond(self) -> None:
        self.server.call_count += 1  # type: ignore[attr-defined]
        if self.server.call_count == 1:  # type: ignore[attr-defined]
            self.close_connection = True  # type: ignore[attr-defined]
            self.connection.close()  # type: ignore[attr-defined]
            return
        status = 200
        payload = json.dumps({"status": status}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._respond()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture()
def local_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SequenceHandler)
    server.call_count = 0  # type: ignore[attr-defined]
    server.responses: List[int] = [200]  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    yield SimpleNamespace(url=url, server=server)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_retry_policy_attributes():
    retry = build_gspread_retry()

    assert retry.total == 3
    assert retry.backoff_factor == 0.5
    assert sorted(retry.status_forcelist) == [429, 500, 502, 503, 504]
    allowed = list(retry.allowed_methods)
    assert "GET" in allowed
    assert "PUT" in allowed
    assert "POST" not in allowed
    assert retry.raise_on_status is False


def test_mount_sets_retry_on_https_and_http_adapters():
    session = requests.Session()
    client = _fake_client(session)
    assert _mount_retry_adapter(client) is session

    for prefix in ("https://", "http://"):
        adapter = session.get_adapter(f"{prefix}api.example.com")
        assert isinstance(adapter, HTTPAdapter)
        assert adapter.max_retries.total == 3
        assert "GET" in adapter.max_retries.allowed_methods
        assert "PUT" in adapter.max_retries.allowed_methods
        assert "POST" not in adapter.max_retries.allowed_methods


def test_mount_legacy_session_client():
    session = requests.Session()
    client = MagicMock(name="gspread_client")
    client.session = session
    assert _mount_retry_adapter(client) is session

    adapter = session.get_adapter("https://api.example.com")
    assert adapter.max_retries.total == 3
    assert adapter.max_retries.allowed_methods[0] in ("GET", "PUT")


def test_mount_without_session_returns_none_and_warns(caplog: Any):
    client = MagicMock(name="gspread_client")
    assert _mount_retry_adapter(client) is None
    assert "gspread_retry_not_mounted" in caplog.text


def test_mount_is_idempotent():
    session = requests.Session()
    client = _fake_client(session)
    _mount_retry_adapter(client)
    first = session.get_adapter("https://api.example.com")
    _mount_retry_adapter(client)
    second = session.get_adapter("https://api.example.com")
    assert first is second


def test_get_retries_transient_503_then_succeeds(local_server: Any):
    session = _session_with_retry()
    local_server.server.responses = [503, 503, 200]  # type: ignore[attr-defined]

    resp = session.get(local_server.url)

    assert resp.status_code == 200
    assert local_server.server.call_count == 3  # type: ignore[attr-defined]


def test_put_retries_transient_503_then_succeeds(local_server: Any):
    session = _session_with_retry()
    local_server.server.responses = [503, 200]  # type: ignore[attr-defined]

    resp = session.put(local_server.url, json={"a": 1})

    assert resp.status_code == 200
    assert local_server.server.call_count == 2  # type: ignore[attr-defined]


def test_post_is_not_retried(local_server: Any):
    session = _session_with_retry()
    local_server.server.responses = [503, 200]  # type: ignore[attr-defined]

    resp = session.post(local_server.url, json={"a": 1})

    assert resp.status_code == 503
    assert local_server.server.call_count == 1  # type: ignore[attr-defined]


def test_exhausted_retries_return_last_response_not_retry_error(local_server: Any):
    session = _session_with_retry()
    local_server.server.responses = [503, 503, 503, 503]  # type: ignore[attr-defined]

    resp = session.get(local_server.url)

    assert resp.status_code == 503
    assert local_server.server.call_count == 4  # type: ignore[attr-defined]


def test_drop_then_success_after_remote_disconnect(local_server: Any):
    server = local_server.server
    server.responses = [200]  # type: ignore[attr-defined]

    class _DropHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.server.call_count += 1  # type: ignore[attr-defined]
            if self.server.call_count == 1:  # type: ignore[attr-defined]
                self.close_connection = True  # type: ignore[attr-defined]
                self.connection.close()  # type: ignore[attr-defined]
                return
            status = 200
            payload = json.dumps({"status": status}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    # Swap handler class on the running server is not possible; start a dedicated server instead.
    drop_server = ThreadingHTTPServer(("127.0.0.1", 0), _DropHandler)
    drop_server.call_count = 0  # type: ignore[attr-defined]
    drop_thread = threading.Thread(target=drop_server.serve_forever, daemon=True)
    drop_thread.start()
    try:
        session = _session_with_retry()
        resp = session.get(f"http://127.0.0.1:{drop_server.server_address[1]}")
        assert resp.status_code == 200
        assert drop_server.call_count == 2  # type: ignore[attr-defined]
    finally:
        drop_server.shutdown()
        drop_server.server_close()
        drop_thread.join(timeout=5)
