from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import gspread
import pytest

import google_services
from google_services import (
    CLINIC_KB_COLUMNS,
    CLINIC_KB_TAB,
    KBEntry,
    LEADS_COLUMNS,
    LEADS_TAB,
    LEAD_STATUSES,
)


@pytest.fixture(autouse=True)
def reset_kb_state(monkeypatch):
    google_services._clinic_kb_cache = (0.0, [])
    google_services._kb_missing_tab_logged = False
    yield
    google_services._clinic_kb_cache = (0.0, [])
    google_services._kb_missing_tab_logged = False


def _kb_rows() -> list[dict[str, str]]:
    return [
        {
            "category": "Dental",
            "topic": "Implant",
            "details": "Single tooth implant",
            "price_range": "Rs 30000-45000",
            "downtime": "2 days",
            "active": "TRUE",
        },
        {
            "category": "Hair",
            "topic": "Transplant",
            "details": "FUE hair transplant",
            "price_range": "Rs 80000-120000",
            "downtime": "7 days",
            "active": "yes",
        },
        {
            "category": "Skin",
            "topic": "Inactive",
            "details": "Should not load",
            "price_range": "n/a",
            "downtime": "n/a",
            "active": "false",
        },
        {
            "category": "Skin",
            "topic": "",
            "details": "Missing topic",
            "price_range": "n/a",
            "downtime": "n/a",
            "active": "TRUE",
        },
        {
            "category": "Skin",
            "topic": "Active variant",
            "details": "Laser",
            "price_range": "Rs 5000",
            "downtime": "1 day",
            "active": "✓",
        },
    ]


async def _run_to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.mark.asyncio
async def test_kb_maps_columns_to_kbentry(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [_kb_rows()[0]]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    result = await google_services.get_clinic_kb()

    assert result == [
        KBEntry(
            category="Dental",
            topic="Implant",
            details="Single tooth implant",
            price_range="Rs 30000-45000",
            downtime="2 days",
        )
    ]


@pytest.mark.asyncio
async def test_kb_skips_inactive_rows(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = _kb_rows()
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    result = await google_services.get_clinic_kb()

    topics = [entry.topic for entry in result]
    assert "Inactive" not in topics
    assert "Missing topic" not in topics
    assert "Implant" in topics
    assert "Transplant" in topics
    assert "Active variant" in topics


@pytest.mark.asyncio
async def test_kb_accepts_active_variants(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [
        {
            "category": "C",
            "topic": "One",
            "details": "d",
            "price_range": "p",
            "downtime": "t",
            "active": "1",
        },
        {
            "category": "C",
            "topic": "Two",
            "details": "d",
            "price_range": "p",
            "downtime": "t",
            "active": "TRUE",
        },
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    result = await google_services.get_clinic_kb()

    assert [entry.topic for entry in result] == ["One", "Two"]


@pytest.mark.asyncio
async def test_kb_cache_hit_within_300s(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [_kb_rows()[0]]
    calls = {"count": 0}

    def worksheet(tab):
        calls["count"] += 1
        return ws

    monkeypatch.setattr(google_services, "_worksheet", worksheet)
    monkeypatch.setattr(google_services, "pytime", MagicMock(monotonic=MagicMock(side_effect=[100.0, 101.0])))

    first = await google_services.get_clinic_kb()
    second = await google_services.get_clinic_kb()

    assert first == second
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_kb_cache_refreshes_after_ttl(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [_kb_rows()[0]]
    calls = {"count": 0}

    def worksheet(tab):
        calls["count"] += 1
        return ws

    monkeypatch.setattr(google_services, "_worksheet", worksheet)
    monkeypatch.setattr(
        google_services,
        "pytime",
        MagicMock(monotonic=MagicMock(side_effect=[100.0, 401.0])),
    )

    await google_services.get_clinic_kb()
    await google_services.get_clinic_kb()

    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_kb_missing_tab_returns_empty(monkeypatch):
    def worksheet(tab):
        raise gspread.WorksheetNotFound("missing")

    monkeypatch.setattr(google_services, "_worksheet", worksheet)

    assert await google_services.get_clinic_kb() == []


@pytest.mark.asyncio
async def test_kb_gspread_error_returns_stale_cache(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [_kb_rows()[0]]
    calls = {"count": 0}

    def worksheet(tab):
        calls["count"] += 1
        if calls["count"] == 1:
            return ws
        raise RuntimeError("sheets down")

    monkeypatch.setattr(google_services, "_worksheet", worksheet)
    monkeypatch.setattr(
        google_services,
        "pytime",
        MagicMock(monotonic=MagicMock(side_effect=[100.0, 401.0])),
    )

    first = await google_services.get_clinic_kb()
    second = await google_services.get_clinic_kb()

    assert second == first
    assert second != []


@pytest.mark.asyncio
async def test_kb_uses_asyncio_to_thread(monkeypatch):
    ws = MagicMock()
    ws.get_all_records.return_value = [_kb_rows()[0]]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)
    monkeypatch.setattr(google_services.asyncio, "to_thread", _run_to_thread)
    spy = MagicMock(wraps=_run_to_thread)
    monkeypatch.setattr(google_services.asyncio, "to_thread", spy)

    await google_services.get_clinic_kb()

    assert spy.called


@pytest.mark.asyncio
async def test_upsert_lead_inserts_new_phone(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone"]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        "919876543210",
        whatsapp_name="Test User",
        concern_summary="Hair loss",
        suggested_service="svc_hair",
        language="en",
        status="New Enquiry",
    )

    assert ws.append_row.called
    row = ws.append_row.call_args.args[0]
    assert row[0] == "919876543210"
    assert row[1] == "Test User"
    assert row[2] == "Hair loss"
    assert row[5] == "New Enquiry"
    assert ws.update.called is False


@pytest.mark.asyncio
async def test_upsert_lead_updates_existing_phone(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", "+91 98765 43210"]
    ws.row_values.return_value = [
        "+91 98765 43210",
        "Old Name",
        "Old concern",
        "svc_old",
        "en",
        "New Enquiry",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        "919876543210",
        whatsapp_name="New Name",
        concern_summary="New concern",
        status="Callback Requested",
    )

    assert ws.append_row.called is False
    assert ws.update.called
    args = ws.update.call_args.args
    assert args[0] == "A2:G2"
    merged = args[1][0]
    assert merged[0] == "919876543210"
    assert merged[1] == "New Name"
    assert merged[2] == "New concern"
    assert merged[3] == "svc_old"
    assert merged[5] == "Callback Requested"


@pytest.mark.asyncio
async def test_upsert_lead_does_not_downgrade_booked(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", "919876543210"]
    ws.row_values.return_value = [
        "919876543210",
        "Name",
        "Concern",
        "svc",
        "en",
        "Booked",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead("919876543210", status="New Enquiry")

    merged = ws.update.call_args.args[1][0]
    assert merged[5] == "Booked"


@pytest.mark.asyncio
async def test_upsert_lead_upgrades_status(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", "919876543210"]
    ws.row_values.return_value = [
        "919876543210",
        "Name",
        "Concern",
        "svc",
        "en",
        "New Enquiry",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead("919876543210", status="Callback Requested")

    merged = ws.update.call_args.args[1][0]
    assert merged[5] == "Callback Requested"


@pytest.mark.asyncio
async def test_upsert_lead_empty_concern_does_not_overwrite(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", "919876543210"]
    ws.row_values.return_value = [
        "919876543210",
        "Name",
        "Old concern",
        "svc",
        "en",
        "New Enquiry",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead("919876543210", concern_summary="")

    merged = ws.update.call_args.args[1][0]
    assert merged[2] == "Old concern"


@pytest.mark.asyncio
async def test_upsert_lead_invalid_status_raises_before_io(monkeypatch):
    ws = MagicMock()
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    with pytest.raises(ValueError, match="invalid_status"):
        await google_services.upsert_lead("919876543210", status="Bad")

    assert ws.col_values.called is False
    assert ws.append_row.called is False
    assert ws.update.called is False


@pytest.mark.asyncio
async def test_upsert_lead_uses_asyncio_to_thread(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone"]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)
    monkeypatch.setattr(google_services.asyncio, "to_thread", _run_to_thread)
    spy = MagicMock(wraps=_run_to_thread)
    monkeypatch.setattr(google_services.asyncio, "to_thread", spy)

    await google_services.upsert_lead("919876543210")

    assert spy.called


@pytest.mark.asyncio
async def test_mark_lead_booked_sets_booked(monkeypatch):
    ws = MagicMock()
    ws.col_values.return_value = ["phone", "919876543210"]
    ws.row_values.return_value = [
        "919876543210",
        "Name",
        "Concern",
        "svc",
        "en",
        "New Enquiry",
        "old-time",
    ]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.mark_lead_booked("919876543210")

    merged = ws.update.call_args.args[1][0]
    assert merged[5] == "Booked"


@pytest.mark.asyncio
async def test_ensure_kb_and_leads_tabs_creates_missing_tabs(monkeypatch):
    client = MagicMock()
    ws_kb = MagicMock()
    ws_leads = MagicMock()
    ws_kb.row_values.return_value = []
    ws_leads.row_values.return_value = []

    def worksheet(tab):
        raise gspread.WorksheetNotFound(tab)

    monkeypatch.setattr(google_services, "_worksheet", worksheet)
    client.spreadsheet.add_worksheet.side_effect = [ws_kb, ws_leads]
    monkeypatch.setattr(google_services, "GoogleWorkspaceClient", lambda: client)

    await google_services.ensure_kb_and_leads_tabs()

    assert client.spreadsheet.add_worksheet.call_count == 2
    first = client.spreadsheet.add_worksheet.call_args_list[0].kwargs
    second = client.spreadsheet.add_worksheet.call_args_list[1].kwargs
    assert first["title"] == CLINIC_KB_TAB
    assert first["rows"] == 200
    assert first["cols"] == len(CLINIC_KB_COLUMNS)
    assert second["title"] == LEADS_TAB
    assert second["rows"] == 200
    assert second["cols"] == len(LEADS_COLUMNS)
    assert ws_kb.append_row.called
    assert ws_leads.append_row.called


@pytest.mark.asyncio
async def test_ensure_tabs_does_not_overwrite_existing_headers(monkeypatch):
    ws = MagicMock()
    ws.row_values.return_value = ["phone"]
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    client = MagicMock()
    monkeypatch.setattr(google_services, "GoogleWorkspaceClient", lambda: client)

    await google_services.ensure_kb_and_leads_tabs()

    client.spreadsheet.add_worksheet.assert_not_called()
    ws.append_row.assert_not_called()


def test_normalize_phone_validates_and_normalizes():
    assert google_services._normalize_phone("919876543210") == "919876543210"
    assert google_services._normalize_phone("+91 98765 43210") == "919876543210"
    assert google_services._normalize_phone("9876543210") == "919876543210"
    with pytest.raises(ValueError, match="invalid_phone"):
        google_services._normalize_phone("12345")
