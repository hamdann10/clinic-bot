from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import session_store
from session_store import LocalSessionStore

PHONE = "+91 98765-43210"


def _store(tmp_path) -> LocalSessionStore:
    return LocalSessionStore(tmp_path / "clinic_sessions_test.db")


def _now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def test_migration_is_idempotent_and_preserves_old_rows(tmp_path):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE sessions (
            user_phone TEXT PRIMARY KEY,
            patient_name TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'IDLE',
            pending_date TEXT NOT NULL DEFAULT '',
            pending_time_pref TEXT NOT NULL DEFAULT 'ANY',
            pending_service TEXT NOT NULL DEFAULT 'General Consultation',
            offered_slots_json TEXT NOT NULL DEFAULT '[]',
            last_message_id TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO sessions (user_phone, patient_name, updated_at) VALUES (?, ?, ?)",
        ("919876543210", "Old Patient", "2026-01-01T10:00:00"),
    )
    conn.commit()
    conn.close()

    LocalSessionStore(db_path)
    LocalSessionStore(db_path)

    store = LocalSessionStore(db_path)
    with store._connect() as check:
        names = [
            row["name"]
            for row in check.execute("PRAGMA table_info(treatment_context)").fetchall()
        ]
        old = check.execute(
            "SELECT patient_name FROM sessions WHERE user_phone = ?",
            ("919876543210",),
        ).fetchone()
    assert names == ["phone", "service_id", "service_name", "updated_at"]
    assert old["patient_name"] == "Old Patient"


def test_set_then_get_round_trips(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())

    ctx = store.get_treatment_context(PHONE, now=_now())
    assert ctx is not None
    assert ctx.service_id == "svc_hair"
    assert ctx.service_name == "Hair Transplant"


def test_second_set_overwrites(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())
    store.set_treatment_context(PHONE, "svc_teeth", "Teeth Whitening", now=_now())

    ctx = store.get_treatment_context(PHONE, now=_now())
    assert ctx.service_id == "svc_teeth"
    assert ctx.service_name == "Teeth Whitening"


def test_ttl_47h59m_present_and_48h_absent(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())

    assert store.get_treatment_context(PHONE, now=_now() + timedelta(hours=47, minutes=59))
    assert store.get_treatment_context(PHONE, now=_now() + timedelta(hours=48)) is None


def test_clear_removes_and_unknown_is_noop(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())
    store.clear_treatment_context(PHONE)
    assert store.get_treatment_context(PHONE, now=_now()) is None

    store.clear_treatment_context("919000000000")


def test_phone_is_normalised_to_digits(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())

    assert store.get_treatment_context("919876543210", now=_now()) is not None


@pytest.mark.parametrize("service_id,service_name", [("", "Hair"), ("svc_hair", "")])
def test_blank_service_rejected(tmp_path, service_id, service_name):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="invalid_service"):
        store.set_treatment_context(PHONE, service_id, service_name)


def test_long_name_is_truncated(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context(PHONE, "svc_hair", "H" * 200, now=_now())

    ctx = store.get_treatment_context(PHONE, now=_now())
    assert len(ctx.service_name) == 80


def test_per_phone_isolation(tmp_path):
    store = _store(tmp_path)
    store.set_treatment_context("919876543210", "svc_hair", "Hair", now=_now())
    store.set_treatment_context("919000000000", "svc_teeth", "Teeth", now=_now())

    assert store.get_treatment_context("919876543210", now=_now()).service_id == "svc_hair"
    assert store.get_treatment_context("919000000000", now=_now()).service_id == "svc_teeth"


def test_second_connection_sees_committed_write(tmp_path):
    db_path = tmp_path / "shared.db"
    first = LocalSessionStore(db_path)
    first.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())

    second = LocalSessionStore(db_path)
    assert second.get_treatment_context(PHONE, now=_now()).service_name == "Hair Transplant"


def test_module_wrapper_uses_default_store(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "DB_PATH", tmp_path / "default.db")
    monkeypatch.setattr(session_store, "_default_store", None)
    monkeypatch.setattr(session_store, "_default_store_path", None)

    session_store.set_treatment_context(PHONE, "svc_hair", "Hair Transplant", now=_now())
    assert session_store.get_treatment_context(PHONE, now=_now()).service_id == "svc_hair"
    session_store.clear_treatment_context(PHONE)
    assert session_store.get_treatment_context(PHONE, now=_now()) is None
