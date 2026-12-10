from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import gspread
import pytest
import requests

import google_services


class FakeWorksheet:
    def __init__(self, headers, rows, *, col_count=None):
        self.headers = list(headers)
        self.rows = [list(row) for row in rows]
        self.col_count = col_count if col_count is not None else len(self.headers)
        self.header_writes = []
        self.cell_writes = []
        self.add_cols_calls = []

    def row_values(self, row_idx):
        if row_idx == 1:
            return list(self.headers)
        idx = row_idx - 2
        if idx < 0 or idx >= len(self.rows):
            return []
        return list(self.rows[idx])

    def get_all_records(self):
        records = []
        for row in self.rows:
            records.append(
                {
                    header: (row[idx] if idx < len(row) else "")
                    for idx, header in enumerate(self.headers)
                }
            )
        return records

    def update_cell(self, row_idx, col_idx, value):
        if row_idx == 1:
            self.header_writes.append((col_idx, value))
            while len(self.headers) < col_idx:
                self.headers.append("")
            self.headers[col_idx - 1] = value
            return
        self.cell_writes.append((row_idx, col_idx, value))
        idx = row_idx - 2
        while len(self.rows[idx]) < col_idx:
            self.rows[idx].append("")
        self.rows[idx][col_idx - 1] = value

    def add_cols(self, count):
        self.add_cols_calls.append(count)
        self.col_count += count

    def cell(self, row_idx, col_idx):
        values = self.row_values(row_idx)
        value = values[col_idx - 1] if len(values) >= col_idx else ""
        return MagicMock(value=value)


def _headers(*extra):
    return ["booking_id", "status", "patient_name", *extra]


def _patch_ws(monkeypatch, ws):
    monkeypatch.setattr(google_services, "_worksheet", lambda _tab: ws)


async def test_confirmed_appends_column_and_writes_timestamp(monkeypatch):
    ws = FakeWorksheet(_headers(), [["BK-ABC123", "CONFIRMED", "Test"]])
    _patch_ws(monkeypatch, ws)

    result = await google_services.mark_booking_visit_confirmed("BK-ABC123")

    assert result == "confirmed"
    assert ws.header_writes == [
        (4, "reminder_confirmed_at"),
        (5, "patient_confirmed"),
    ]
    assert len(ws.cell_writes) == 2
    row_idx, col_idx, value = ws.cell_writes[0]
    assert (row_idx, col_idx) == (2, 4)
    assert "T" in value
    assert ws.cell_writes[1] == (2, 5, "TRUE")
    assert ws.rows[0][1] == "CONFIRMED"


async def test_existing_column_is_reused(monkeypatch):
    ws = FakeWorksheet(
        _headers("reminder_confirmed_at"),
        [["BK-ABC123", "CONFIRMED", "Test", ""]],
    )
    _patch_ws(monkeypatch, ws)

    result = await google_services.mark_booking_visit_confirmed("BK-ABC123")

    assert result == "confirmed"
    assert ws.header_writes == [(5, "patient_confirmed")]
    assert ws.cell_writes[0][1] == 4
    assert ws.cell_writes == [
        (2, 4, ws.cell_writes[0][2]),
        (2, 5, "TRUE"),
    ]


async def test_full_grid_adds_a_column_first(monkeypatch):
    ws = FakeWorksheet(
        _headers(),
        [["BK-ABC123", "CONFIRMED", "Test"]],
        col_count=3,
    )
    _patch_ws(monkeypatch, ws)

    result = await google_services.mark_booking_visit_confirmed("BK-ABC123")

    assert result == "confirmed"
    assert ws.add_cols_calls == [1, 1]
    assert ws.header_writes == [
        (4, "reminder_confirmed_at"),
        (5, "patient_confirmed"),
    ]


async def test_second_call_is_already_confirmed(monkeypatch):
    ws = FakeWorksheet(
        _headers("reminder_confirmed_at"),
        [["BK-ABC123", "CONFIRMED", "Test", ""]],
    )
    _patch_ws(monkeypatch, ws)

    assert await google_services.mark_booking_visit_confirmed("BK-ABC123") == "confirmed"
    writes_after_first = len(ws.cell_writes)
    assert await google_services.mark_booking_visit_confirmed("BK-ABC123") == "already_confirmed"
    assert len(ws.cell_writes) == writes_after_first


async def test_unknown_booking_returns_not_found(monkeypatch):
    ws = FakeWorksheet(_headers(), [["BK-ABC123", "CONFIRMED", "Test"]])
    _patch_ws(monkeypatch, ws)

    assert await google_services.mark_booking_visit_confirmed("BK-NOPE") == "not_found"
    assert ws.cell_writes == []
    assert ws.header_writes == []


@pytest.mark.parametrize("status", ["CANCELLED", "COMPLETED", "NO-SHOW"])
async def test_inactive_status_returns_inactive(monkeypatch, status):
    ws = FakeWorksheet(_headers(), [["BK-ABC123", status, "Test"]])
    _patch_ws(monkeypatch, ws)

    assert await google_services.mark_booking_visit_confirmed("BK-ABC123") == "inactive"
    assert ws.cell_writes == []


async def test_column_found_by_header_name_when_reordered(monkeypatch):
    ws = FakeWorksheet(
        ["status", "reminder_confirmed_at", "booking_id"],
        [["CONFIRMED", "", "BK-ABC123"]],
    )
    _patch_ws(monkeypatch, ws)

    result = await google_services.mark_booking_visit_confirmed("BK-ABC123")

    assert result == "confirmed"
    assert ws.cell_writes[0][1] == 2
    assert ws.cell_writes[0][2]
    assert ws.cell_writes[1] == (2, 4, "TRUE")


async def test_status_cell_is_never_written(monkeypatch):
    ws = FakeWorksheet(_headers("reminder_confirmed_at"), [["BK-ABC123", "CONFIRMED", "Test", ""]])
    _patch_ws(monkeypatch, ws)

    await google_services.mark_booking_visit_confirmed("BK-ABC123")

    status_col = ws.headers.index("status") + 1
    assert all(col_idx != status_col for _row, col_idx, _value in ws.cell_writes)


async def test_patient_confirmed_is_reused_and_set_true_for_dero_rows(monkeypatch):
    ws = FakeWorksheet(
        ["booking_id", "status", "reminder_confirmed_at", "patient_confirmed"],
        [["DERO-AB12", "CONFIRMED", "", "FALSE"]],
    )
    _patch_ws(monkeypatch, ws)

    result = await google_services.mark_booking_visit_confirmed("DERO-AB12")

    assert result == "confirmed"
    assert ws.header_writes == []
    assert [col_idx for _row, col_idx, _value in ws.cell_writes] == [3, 4]
    assert ws.cell_writes[0][2]
    assert ws.cell_writes[1] == (2, 4, "TRUE")
    assert ws.rows[0][3] == "TRUE"


async def test_runs_through_to_thread_and_propagates_api_errors(monkeypatch):
    ws = FakeWorksheet(_headers("reminder_confirmed_at"), [["BK-ABC123", "CONFIRMED", "Test", ""]])
    _patch_ws(monkeypatch, ws)

    response = requests.Response()
    ws.update_cell = MagicMock(side_effect=gspread.exceptions.APIError(response))

    real_to_thread = asyncio.to_thread
    calls = []

    async def spy(func, *args, **kwargs):
        calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(google_services.asyncio, "to_thread", spy)

    with pytest.raises(gspread.exceptions.APIError):
        await google_services.mark_booking_visit_confirmed("BK-ABC123")

    assert calls == [google_services._mark_booking_visit_confirmed_sync]
