from __future__ import annotations

import pytest
from pydantic import ValidationError

from config import Settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("NUDGE_ENABLED", raising=False)
    monkeypatch.delenv("NUDGE_DELAY_MINUTES", raising=False)
    monkeypatch.delenv("CONSULTATION_FEE_LABEL", raising=False)
    yield


def _fresh(**overrides):
    values = {
        "whatsapp_access_token": "test-token",
        "whatsapp_phone_number_id": "test-id",
        "google_spreadsheet_id": "test-sheet",
        "google_calendar_id": "test-calendar",
    }
    values.update(overrides)
    return Settings(**values)


def test_nudge_defaults_load_cleanly():
    s = _fresh()
    assert s.nudge_enabled is True
    assert s.nudge_delay_minutes == 15
    assert s.consultation_fee_label == ""


def test_nudge_delay_minutes_30_parses():
    s = _fresh(nudge_delay_minutes=30)
    assert s.nudge_delay_minutes == 30


def test_nudge_delay_minutes_bounds():
    with pytest.raises(ValidationError):
        _fresh(nudge_delay_minutes=0)
    with pytest.raises(ValidationError):
        _fresh(nudge_delay_minutes=1380)


def test_nudge_disabled_parses():
    s = _fresh(nudge_enabled=False)
    assert s.nudge_enabled is False


def test_consultation_fee_label_strips_and_validates():
    s = _fresh(consultation_fee_label="  ₹300  ")
    assert s.consultation_fee_label == "₹300"
    with pytest.raises(ValidationError):
        _fresh(consultation_fee_label="x" * 25)


def test_env_override_loads_into_fresh_settings(monkeypatch):
    monkeypatch.setenv("NUDGE_DELAY_MINUTES", "45")
    monkeypatch.setenv("NUDGE_ENABLED", "false")
    s = Settings(
        whatsapp_access_token="test-token",
        whatsapp_phone_number_id="test-id",
        google_spreadsheet_id="test-sheet",
        google_calendar_id="test-calendar",
    )
    assert s.nudge_delay_minutes == 45
    assert s.nudge_enabled is False
