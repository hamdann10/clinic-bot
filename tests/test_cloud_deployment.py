from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import google_services
import session_store
from config import Settings

PHONE = "919876543210"


def _settings_without_env_file(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "WHATSAPP_ACCESS_TOKEN": "test-token",
        "WHATSAPP_PHONE_NUMBER_ID": "123",
        "GOOGLE_SPREADSHEET_ID": "sheet-id",
        "GOOGLE_CALENDAR_ID": "calendar-id",
    }
    values.update(overrides)
    return Settings(**values)


# ---------------------------------------------------------------------------
# 1. Configurable SQLite path
# ---------------------------------------------------------------------------


def test_session_db_path_defaults_to_local_file():
    assert Settings.model_fields["SESSION_DB_PATH"].default == "clinic_sessions.db"


def test_session_db_path_is_env_configurable(monkeypatch):
    monkeypatch.setenv("SESSION_DB_PATH", "/data/clinic_sessions.db")

    settings = _settings_without_env_file()

    assert settings.SESSION_DB_PATH == "/data/clinic_sessions.db"


def test_absolute_session_db_path_is_used_as_is(tmp_path):
    target = tmp_path / "data" / "clinic_sessions.db"

    assert session_store._resolve_db_path(str(target)) == target


def test_relative_session_db_path_stays_next_to_module():
    expected = Path(session_store.__file__).parent / "clinic_sessions.db"

    assert session_store._resolve_db_path("clinic_sessions.db") == expected


def test_custom_db_path_creates_missing_parent_dirs(tmp_path):
    db_path = tmp_path / "data" / "nested" / "clinic_sessions.db"
    assert not db_path.parent.exists()

    store = session_store.LocalSessionStore(db_path)
    store.update_session(PHONE, patient_name="Test User")

    assert db_path.parent.is_dir()
    assert db_path.exists()
    assert store.get_session(PHONE)["patient_name"] == "Test User"


# ---------------------------------------------------------------------------
# 2. Flexible Google service-account loading
# ---------------------------------------------------------------------------


def test_service_account_json_env_is_parsed(monkeypatch):
    info = {
        "type": "service_account",
        "project_id": "clinic-test",
        "private_key": "not-a-real-key",
        "client_email": "bot@clinic-test.iam.gserviceaccount.com",
    }
    monkeypatch.setattr(
        google_services.settings, "GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps(info)
    )
    factory = MagicMock(return_value="json-creds")
    monkeypatch.setattr(
        google_services.Credentials, "from_service_account_info", factory
    )

    creds = google_services._load_service_account_credentials()

    assert creds == "json-creds"
    factory.assert_called_once_with(info, scopes=google_services.SCOPES)


def test_service_account_file_fallback_is_unchanged(monkeypatch):
    monkeypatch.setattr(google_services.settings, "GOOGLE_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setattr(
        google_services.settings, "GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json"
    )
    factory = MagicMock(return_value="file-creds")
    monkeypatch.setattr(
        google_services.Credentials, "from_service_account_file", factory
    )

    creds = google_services._load_service_account_credentials()

    assert creds == "file-creds"
    factory.assert_called_once_with("service_account.json", scopes=google_services.SCOPES)


# ---------------------------------------------------------------------------
# 3. Public health check
# ---------------------------------------------------------------------------


def test_health_is_public_and_returns_ok(main_module):
    response = TestClient(main_module.app).get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
