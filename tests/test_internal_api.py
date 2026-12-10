from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import google_services
import internal_api
import whatsapp_client
from config import get_settings
from google_services import GoogleWorkspaceClient

TZ = get_settings().tz
HEADERS = {"X-Internal-Key": "test-internal-key"}
API_KEY = "test-internal-key"

FUTURE_DAY = datetime.now(TZ).date() + timedelta(days=3)
FUTURE_DAY_ISO = FUTURE_DAY.isoformat()
PHONE = "919876543210"


# ---------------------------------------------------------------------------
# Fakes: a deterministic engine + Google client that never touch the network
# ---------------------------------------------------------------------------


class FakeGWS:
    def __init__(self) -> None:
        self.busy = False
        self.day_open = True
        self.bookings: list[dict[str, Any]] = []
        self.created_calendar: list[dict[str, Any]] = []
        self.created_records: list[dict[str, Any]] = []
        self.updated_rows: list[tuple[int, dict[str, Any]]] = []
        self.cancelled_events: list[str] = []
        self.rescheduled_events: list[tuple[str, str, str]] = []
        self.callbacks: list[dict[str, Any]] = []
        self.voice_events: list[dict[str, Any]] = []
        self.services = [
            {
                "service_id": "svc_general",
                "service_name": "General Consultation",
                "duration_mins": 30,
                "fee": 500.0,
            },
            {
                "service_id": "svc_laser",
                "service_name": "Laser Hair Removal",
                "duration_mins": 60,
                "fee": 1500.0,
            },
        ]

    # -- config tabs ------------------------------------------------------
    def get_clinic_services(self) -> list[dict[str, Any]]:
        return self.services

    def get_day_settings(self, target: date) -> Optional[dict[str, Any]]:
        if not self.day_open:
            return {"is_open": False}
        return {
            "is_open": True,
            "open_time": "09:00",
            "close_time": "18:00",
            "slot_duration_mins": 30,
            "buffer_mins": 0,
            "break_start": "",
            "break_end": "",
        }

    # -- calendar ---------------------------------------------------------
    def is_slot_available(self, start_iso: str, end_iso: str) -> bool:
        return not self.busy

    def create_calendar_event(self, **kwargs: Any) -> str:
        self.created_calendar.append(kwargs)
        return "evt-created-1"

    def cancel_calendar_event(self, event_id: str) -> None:
        self.cancelled_events.append(event_id)

    def reschedule_calendar_event(
        self, event_id: str, start_iso: str, end_iso: str
    ) -> None:
        self.rescheduled_events.append((event_id, start_iso, end_iso))

    # -- bookings ---------------------------------------------------------
    def booking_id_exists(self, booking_id: str) -> bool:
        return False

    def create_voice_booking_record(self, **kwargs: Any) -> dict[str, Any]:
        self.created_records.append(kwargs)
        return kwargs

    def get_active_booking_for_user(self, user_phone: str) -> Optional[dict[str, Any]]:
        active = [b for b in self.bookings if b.get("status") == "CONFIRMED"]
        return active[0] if active else None

    def find_active_booking(
        self, *, booking_id: str, user_phone: str
    ) -> Optional[dict[str, Any]]:
        for idx, row in enumerate(self.bookings, start=2):
            if str(row.get("booking_id", "")).upper() != booking_id.upper():
                continue
            if row.get("status") != "CONFIRMED":
                continue
            row_phone = "".join(ch for ch in str(row.get("user_phone", "")) if ch.isdigit())
            if row_phone != user_phone:
                continue
            row = dict(row)
            row["_row_idx"] = idx
            return row
        return None

    def update_booking_row(self, row_idx: int, fields: dict[str, Any]) -> None:
        self.updated_rows.append((row_idx, dict(fields)))

    # -- voice side tabs --------------------------------------------------
    def append_callback(self, **kwargs: Any) -> dict[str, Any]:
        self.callbacks.append(kwargs)
        return kwargs

    def record_voice_call(self, **kwargs: Any) -> dict[str, Any]:
        self.voice_events.append(kwargs)
        return kwargs


class FakeEngine:
    def __init__(self, gws: FakeGWS) -> None:
        self.gws = gws

    def _get_cached_day_settings(self, target: date) -> Optional[dict[str, Any]]:
        return self.gws.get_day_settings(target)

    def compute_open_slots(
        self,
        target_date: date,
        duration_override_mins: Optional[int] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        duration = duration_override_mins or 30
        slots: list[dict[str, Any]] = []
        cursor = datetime.combine(target_date, dt_time(9, 0), tzinfo=TZ)
        close = datetime.combine(target_date, dt_time(18, 0), tzinfo=TZ)
        while cursor + timedelta(minutes=duration) <= close and len(slots) < limit:
            end = cursor + timedelta(minutes=duration)
            slots.append(
                {
                    "date": target_date.isoformat(),
                    "start_time": cursor.strftime("%H:%M"),
                    "end_time": end.strftime("%H:%M"),
                    "display_time": cursor.strftime("%I:%M %p").lstrip("0"),
                    "start_iso": cursor.isoformat(),
                    "end_iso": end.isoformat(),
                }
            )
            cursor = end
        return slots


def _api_fixture(monkeypatch) -> SimpleNamespace:
    gws = FakeGWS()
    engine = FakeEngine(gws)
    app = FastAPI()
    app.include_router(internal_api.router)
    app.dependency_overrides[internal_api.get_engine] = lambda: engine
    monkeypatch.setattr(internal_api.settings, "INTERNAL_API_KEY", API_KEY)
    template = AsyncMock(return_value={"messages": [{"id": "wamid.template"}]})
    monkeypatch.setattr(internal_api.whatsapp_client, "send_template", template)
    buttons = AsyncMock(return_value={"messages": [{"id": "wamid.buttons"}]})
    monkeypatch.setattr(internal_api.whatsapp_client, "send_buttons", buttons)
    return SimpleNamespace(
        client=TestClient(app),
        gws=gws,
        engine=engine,
        template=template,
        buttons=buttons,
    )


@pytest.fixture
def api(monkeypatch) -> SimpleNamespace:
    return _api_fixture(monkeypatch)


def _active_booking(**overrides: Any) -> dict[str, Any]:
    row = {
        "booking_id": "DERO-AB12",
        "patient_name": "Asha",
        "user_phone": PHONE,
        "service": "General Consultation",
        "appointment_date": FUTURE_DAY_ISO,
        "start_time": "11:30",
        "end_time": "12:00",
        "start_iso": f"{FUTURE_DAY_ISO}T11:30:00+05:30",
        "end_iso": f"{FUTURE_DAY_ISO}T12:00:00+05:30",
        "calendar_event_id": "evt-existing-1",
        "status": "CONFIRMED",
        "notes": "Source: voice",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Auth (503 / 401)
# ---------------------------------------------------------------------------


def test_internal_api_returns_503_when_key_is_unset(api, monkeypatch):
    monkeypatch.setattr(internal_api.settings, "INTERNAL_API_KEY", "")

    response = api.client.get("/internal/bookings", params={"phone": "9876543210"})

    assert response.status_code == 503


def test_internal_api_returns_401_without_header(api):
    response = api.client.get("/internal/bookings", params={"phone": "9876543210"})

    assert response.status_code == 401


def test_internal_api_returns_401_with_wrong_header(api):
    response = api.client.get(
        "/internal/bookings",
        params={"phone": "9876543210"},
        headers={"X-Internal-Key": "wrong"},
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    "path,body",
    [
        ("/internal/availability", None),
        ("/internal/bookings", None),
        ("/internal/voice-booking", {"booked": False, "phone": "9876543210"}),
        ("/internal/voice-cancel", {"phone": "9876543210", "booking_id": "DERO-AB12"}),
        (
            "/internal/voice-reschedule",
            {
                "phone": "9876543210",
                "booking_id": "DERO-AB12",
                "new_date": FUTURE_DAY_ISO,
                "new_start_time": "11:30",
            },
        ),
        ("/internal/voice-callback", {"phone": "9876543210"}),
    ],
)
def test_every_internal_route_rejects_missing_key(api, path, body):
    kwargs: dict[str, Any] = {}
    if body is not None:
        kwargs["json"] = body
    if path == "/internal/availability":
        kwargs["params"] = {"date": FUTURE_DAY_ISO}

    response = api.client.post(path, **kwargs) if body is not None else api.client.get(
        path, **kwargs
    )

    assert response.status_code == 401


def test_valid_key_is_accepted(api):
    response = api.client.get(
        "/internal/bookings", params={"phone": "9876543210"}, headers=HEADERS
    )

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Phone + time normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("+91 98765 43210", PHONE),
        ("9876543210", PHONE),
        ("09876543210", PHONE),
        ("(91)-98765-43210", PHONE),
        ("0091 98765 43210", PHONE),
        ("91.98765.43210", PHONE),
        ("", ""),
    ],
)
def test_normalize_phone(raw, expected):
    assert internal_api.normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("11:30 AM", "11:30"),
        ("11:30am", "11:30"),
        ("11:30 A.M.", "11:30"),
        ("11:30", "11:30"),
        ("11.30", "11:30"),
        ("2:05 pm", "14:05"),
        ("9:00", "09:00"),
        ("12:00 AM", "00:00"),
    ],
)
def test_normalize_start_time(raw, expected):
    assert internal_api.normalize_start_time(raw) == expected


def test_normalize_start_time_rejects_garbage():
    with pytest.raises(ValueError):
        internal_api.normalize_start_time("late evening")


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_availability_returns_open_slots(api):
    response = api.client.get(
        "/internal/availability",
        params={"date": FUTURE_DAY_ISO, "service": "General Consultation"},
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["date"] == FUTURE_DAY_ISO
    assert payload["service"] == "General Consultation"
    assert payload["clinic_open"] is True
    assert payload["slots"]
    assert payload["slots"][0]["start_time"] == "09:00"
    assert payload["slots"][0]["display_time"] == "9:00 AM"
    assert {"start_iso", "end_iso", "end_time"} <= set(payload["slots"][0])


def test_availability_reports_closed_day(api):
    api.gws.day_open = False

    response = api.client.get(
        "/internal/availability", params={"date": FUTURE_DAY_ISO}, headers=HEADERS
    )

    payload = response.json()
    assert payload["clinic_open"] is False
    assert payload["slots"] == []


def test_availability_rejects_bad_date(api):
    response = api.client.get(
        "/internal/availability", params={"date": "31-12-2030"}, headers=HEADERS
    )

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Bookings read
# ---------------------------------------------------------------------------


def test_bookings_returns_only_active_future_rows_for_normalized_phone(api):
    api.gws.bookings = [
        _active_booking(),
        _active_booking(booking_id="DERO-OLD1", status="CANCELLED"),
        _active_booking(booking_id="DERO-OTHR", user_phone="919000000000"),
    ]

    response = api.client.get(
        "/internal/bookings", params={"phone": "+91 98765 43210"}, headers=HEADERS
    )

    payload = response.json()
    assert payload["ok"] is True
    assert [row["booking_id"] for row in payload["bookings"]] == ["DERO-AB12"]
    assert set(payload["bookings"][0]) == {
        "booking_id",
        "patient_name",
        "service",
        "appointment_date",
        "start_time",
        "end_time",
        "status",
    }
    assert payload["bookings"][0]["status"] == "CONFIRMED"


def test_bookings_rejects_invalid_phone(api):
    response = api.client.get(
        "/internal/bookings", params={"phone": "--"}, headers=HEADERS
    )

    assert response.status_code == 400


def test_bookings_normalizes_sheet_formatted_times(api):
    api.gws.bookings = [_active_booking(start_time="11:30:00", end_time="12:00:00")]

    response = api.client.get(
        "/internal/bookings", params={"phone": PHONE}, headers=HEADERS
    )

    booking = response.json()["bookings"][0]
    assert booking["start_time"] == "11:30"
    assert booking["end_time"] == "12:00"


# ---------------------------------------------------------------------------
# Voice booking
# ---------------------------------------------------------------------------


def test_voice_booking_without_booking_only_records_a_call(api):
    response = api.client.post(
        "/internal/voice-booking",
        json={"booked": False, "phone": "+91 98765 43210", "notes": "asked price"},
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "recorded": True}
    assert api.gws.created_records == []
    assert api.gws.created_calendar == []
    assert api.template.await_count == 0
    assert len(api.gws.voice_events) == 1
    assert api.gws.voice_events[0]["outcome"] == "ATTENDED"
    assert api.gws.voice_events[0]["user_phone"] == PHONE
    assert api.gws.voice_events[0]["booking_id"] == ""


@pytest.mark.parametrize("start_time", ["11:30 AM", "11:30", "11:30am", "11.30"])
def test_voice_booking_normalizes_time_and_writes_every_flag(api, start_time):
    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": "+91 98765 43210",
            "patient_name": "Asha",
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": start_time,
            "notes": "called in the evening",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["date"] == FUTURE_DAY_ISO
    assert payload["start_time"] == "11:30"
    assert payload["end_time"] == "12:00"
    assert payload["booking_id"].startswith("DERO-")
    assert len(payload["booking_id"]) == len("DERO-") + 4
    assert payload["calendar_event_id"] == "evt-created-1"

    record = api.gws.created_records[0]
    assert record["user_phone"] == PHONE
    assert record["appointment_date"] == FUTURE_DAY_ISO
    assert record["start_time"] == "11:30"
    assert record["end_time"] == "12:00"
    assert record["calendar_event_id"] == "evt-created-1"
    assert record["notes"] == "Source: voice | called in the evening"

    event = api.gws.created_calendar[0]
    assert event["booking_id"] == payload["booking_id"]
    assert "11:30" in event["start_iso"]

    api.template.assert_awaited_once()
    kwargs = api.template.await_args.kwargs
    assert kwargs["to_phone"] == PHONE
    assert kwargs["template_name"] == "dero_booking_confirmation"
    assert kwargs["language_code"] == "en"
    assert kwargs["body_params"] == [
        "Asha",
        payload["booking_id"],
        "General Consultation",
        FUTURE_DAY.strftime("%a, %d %b %Y"),
        "11:30 AM",
    ]

    assert api.gws.voice_events[-1]["outcome"] == "BOOKED"
    assert api.gws.voice_events[-1]["booking_id"] == payload["booking_id"]


def test_voice_booking_survives_undeliverable_template(api):
    api.template.return_value = {"ok": False, "undeliverable": True}

    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "patient_name": "Asha",
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert len(api.gws.created_records) == 1
    # 131026 stays silent: no free-form fallback for non-WhatsApp numbers.
    api.buttons.assert_not_awaited()


def test_voice_booking_falls_back_to_interactive_buttons_on_132001(api):
    api.template.side_effect = _http_status_error(132001)

    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "patient_name": "Asha",
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert len(api.gws.created_records) == 1

    api.buttons.assert_awaited_once()
    kwargs = api.buttons.await_args.kwargs
    assert kwargs["to_phone"] == PHONE
    body = kwargs["body_text"]
    assert body.startswith("✅ *Booking Confirmed*")
    assert "Asha" in body
    assert payload["booking_id"] in body
    assert "General Consultation" in body
    assert FUTURE_DAY.strftime("%a, %d %b %Y") in body
    assert "11:30 AM" in body
    assert len(body) <= 1024
    assert kwargs["buttons"] == [
        (f"resched_start_{payload['booking_id']}", "Reschedule"),
        (f"cancel_ask_{payload['booking_id']}", "Cancel Booking"),
    ]


def test_voice_booking_stays_ok_when_132001_fallback_also_fails(api):
    api.template.side_effect = _http_status_error(132001)
    api.buttons.side_effect = RuntimeError("meta down")

    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "patient_name": "Asha",
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert len(api.gws.created_records) == 1
    assert len(api.gws.created_calendar) == 1


def test_voice_booking_survives_template_exception(api):
    api.template.side_effect = RuntimeError("meta down")

    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_voice_booking_returns_suggestions_when_slot_is_taken(api):
    api.gws.busy = True

    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is False
    assert payload["error"] == "slot_unavailable"
    assert payload["suggested_slots"]
    assert api.gws.created_records == []
    assert api.gws.created_calendar == []
    assert api.template.await_count == 0
    assert api.gws.voice_events == []


def test_voice_booking_rejects_off_grid_time(api):
    response = api.client.post(
        "/internal/voice-booking",
        json={
            "booked": True,
            "phone": PHONE,
            "service": "General Consultation",
            "date": FUTURE_DAY_ISO,
            "start_time": "11:45 AM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"] == "slot_unavailable"
    assert api.gws.created_records == []


@pytest.mark.parametrize(
    "body,detail",
    [
        ({"booked": True, "phone": "9876543210", "date": "nope", "start_time": "11:30"}, "invalid_date"),
        ({"booked": True, "phone": "9876543210", "date": FUTURE_DAY_ISO, "start_time": "noon"}, "invalid_time"),
        ({"booked": True, "phone": "", "date": FUTURE_DAY_ISO, "start_time": "11:30"}, "invalid_phone"),
    ],
)
def test_voice_booking_validates_input(api, body, detail):
    response = api.client.post("/internal/voice-booking", json=body, headers=HEADERS)

    assert response.status_code == 400
    assert response.json()["detail"] == detail


# ---------------------------------------------------------------------------
# Voice cancel
# ---------------------------------------------------------------------------


def test_voice_cancel_marks_cancelled_and_deletes_event(api):
    api.gws.bookings = [_active_booking()]

    response = api.client.post(
        "/internal/voice-cancel",
        json={"phone": "+91 98765 43210", "booking_id": "dero-ab12", "reason": "travel"},
        headers=HEADERS,
    )

    payload = response.json()
    assert payload == {"ok": True, "booking_id": "DERO-AB12", "status": "CANCELLED"}
    assert api.gws.cancelled_events == ["evt-existing-1"]
    row_idx, fields = api.gws.updated_rows[0]
    assert row_idx == 2
    assert fields["status"] == "CANCELLED"
    assert "travel" in fields["notes"]
    assert "Source: voice" in fields["notes"]


def test_voice_cancel_without_reason_leaves_notes_untouched(api):
    api.gws.bookings = [_active_booking()]

    api.client.post(
        "/internal/voice-cancel",
        json={"phone": PHONE, "booking_id": "DERO-AB12"},
        headers=HEADERS,
    )

    _, fields = api.gws.updated_rows[0]
    assert fields == {"status": "CANCELLED"}


def test_voice_cancel_returns_not_found_for_other_phone(api):
    api.gws.bookings = [_active_booking(user_phone="919000000000")]

    response = api.client.post(
        "/internal/voice-cancel",
        json={"phone": PHONE, "booking_id": "DERO-AB12", "reason": "travel"},
        headers=HEADERS,
    )

    assert response.json() == {"ok": False, "error": "not_found"}
    assert api.gws.cancelled_events == []
    assert api.gws.updated_rows == []


def test_voice_cancel_returns_not_found_for_inactive_booking(api):
    api.gws.bookings = [_active_booking(status="CANCELLED")]

    response = api.client.post(
        "/internal/voice-cancel",
        json={"phone": PHONE, "booking_id": "DERO-AB12"},
        headers=HEADERS,
    )

    assert response.json() == {"ok": False, "error": "not_found"}
    assert api.gws.cancelled_events == []


# ---------------------------------------------------------------------------
# Voice reschedule
# ---------------------------------------------------------------------------


def test_voice_reschedule_moves_event_and_resets_reminders(api):
    api.gws.bookings = [_active_booking()]
    new_day = FUTURE_DAY + timedelta(days=1)

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": "+91 98765 43210",
            "booking_id": "DERO-AB12",
            "new_date": new_day.isoformat(),
            "new_start_time": "2:00 PM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert payload == {
        "ok": True,
        "booking_id": "DERO-AB12",
        "new_date": new_day.isoformat(),
        "new_start_time": "14:00",
        "new_end_time": "14:30",
    }

    event_id, start_iso, end_iso = api.gws.rescheduled_events[0]
    assert event_id == "evt-existing-1"
    assert start_iso.startswith(f"{new_day.isoformat()}T14:00")
    assert end_iso.startswith(f"{new_day.isoformat()}T14:30")

    _, fields = api.gws.updated_rows[0]
    assert fields["appointment_date"] == new_day.isoformat()
    assert fields["start_time"] == "14:00"
    assert fields["end_time"] == "14:30"
    assert fields["start_iso"].startswith(f"{new_day.isoformat()}T14:00")
    assert fields["reminder_sent"] == "FALSE"
    assert fields["reminder_2h_sent"] == "FALSE"
    assert fields["patient_confirmed"] == "FALSE"
    assert fields["reminder_confirmed_at"] == ""

    api.template.assert_awaited_once()
    kwargs = api.template.await_args.kwargs
    assert kwargs["template_name"] == "dero_booking_updated"
    assert kwargs["language_code"] == "en"
    assert kwargs["body_params"][1] == "DERO-AB12"
    assert kwargs["body_params"][3] == new_day.strftime("%a, %d %b %Y")
    assert kwargs["body_params"][4] == "2:00 PM"


def test_voice_reschedule_survives_template_exception(api):
    api.gws.bookings = [_active_booking()]
    api.template.side_effect = RuntimeError("meta down")
    new_day = FUTURE_DAY + timedelta(days=1)

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": PHONE,
            "booking_id": "DERO-AB12",
            "new_date": new_day.isoformat(),
            "new_start_time": "2:00 PM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["new_start_time"] == "14:00"
    assert api.gws.rescheduled_events
    assert api.gws.updated_rows


def test_voice_reschedule_falls_back_to_interactive_buttons_on_132001(api):
    api.gws.bookings = [_active_booking()]
    api.template.side_effect = _http_status_error(132001)
    new_day = FUTURE_DAY + timedelta(days=1)

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": PHONE,
            "booking_id": "DERO-AB12",
            "new_date": new_day.isoformat(),
            "new_start_time": "2:00 PM",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["new_start_time"] == "14:00"
    assert api.gws.updated_rows

    api.buttons.assert_awaited_once()
    kwargs = api.buttons.await_args.kwargs
    assert kwargs["to_phone"] == PHONE
    body = kwargs["body_text"]
    assert body.startswith("✅ *Appointment Updated*")
    assert "Asha" in body
    assert "DERO-AB12" in body
    assert "General Consultation" in body
    assert new_day.strftime("%a, %d %b %Y") in body
    assert "2:00 PM" in body
    assert kwargs["buttons"] == [
        ("resched_start_DERO-AB12", "Reschedule"),
        ("cancel_ask_DERO-AB12", "Cancel Booking"),
    ]


def test_voice_reschedule_allows_keeping_the_same_slot(api):
    api.gws.bookings = [_active_booking()]
    api.gws.busy = True  # own event makes the calendar look busy at that time

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": PHONE,
            "booking_id": "DERO-AB12",
            "new_date": FUTURE_DAY_ISO,
            "new_start_time": "11:30 AM",
        },
        headers=HEADERS,
    )

    assert response.json()["ok"] is True
    _, fields = api.gws.updated_rows[0]
    assert fields["start_time"] == "11:30"


def test_voice_reschedule_returns_not_found_for_other_phone(api):
    api.gws.bookings = [_active_booking(user_phone="919000000000")]

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": PHONE,
            "booking_id": "DERO-AB12",
            "new_date": FUTURE_DAY_ISO,
            "new_start_time": "14:00",
        },
        headers=HEADERS,
    )

    assert response.json() == {"ok": False, "error": "not_found"}
    assert api.gws.updated_rows == []
    assert api.gws.rescheduled_events == []


def test_voice_reschedule_suggests_when_new_slot_is_taken(api):
    api.gws.bookings = [_active_booking()]
    api.gws.busy = True

    response = api.client.post(
        "/internal/voice-reschedule",
        json={
            "phone": PHONE,
            "booking_id": "DERO-AB12",
            "new_date": (FUTURE_DAY + timedelta(days=1)).isoformat(),
            "new_start_time": "14:00",
        },
        headers=HEADERS,
    )

    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"] == "slot_unavailable"
    assert payload["suggested_slots"]
    assert api.gws.updated_rows == []
    assert api.template.await_count == 0


# ---------------------------------------------------------------------------
# Voice callback
# ---------------------------------------------------------------------------


def test_voice_callback_appends_normalized_phone(api):
    response = api.client.post(
        "/internal/voice-callback",
        json={
            "phone": "+91 98765 43210",
            "patient_name": "Asha",
            "reason": "wants pricing",
            "preferred_time": "evening",
        },
        headers=HEADERS,
    )

    assert response.json() == {"ok": True}
    assert api.gws.callbacks == [
        {
            "user_phone": PHONE,
            "patient_name": "Asha",
            "reason": "wants pricing",
            "preferred_time": "evening",
        }
    ]


def test_voice_callback_rejects_invalid_phone(api):
    response = api.client.post(
        "/internal/voice-callback", json={"phone": ""}, headers=HEADERS
    )

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# whatsapp_client.send_template + Meta 131026
# ---------------------------------------------------------------------------


def _http_status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://graph.facebook.com/v21.0/123/messages")
    response = httpx.Response(
        400, json={"error": {"code": code, "message": "failed"}}, request=request
    )
    return httpx.HTTPStatusError("meta error", request=request, response=response)


async def test_send_template_swallows_131026(monkeypatch, caplog):
    class _FailingClient:
        async def send_template(self, **kwargs: Any) -> dict[str, Any]:
            raise _http_status_error(whatsapp_client.UNDELIVERABLE_ERROR_CODE)

    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", lambda: _FailingClient())

    result = await whatsapp_client.send_template(
        "919876543210", "dero_booking_confirmation", ["Asha", "DERO-AB12"]
    )

    assert result == {"ok": False, "undeliverable": True}


async def test_send_template_reraises_other_meta_errors(monkeypatch):
    class _FailingClient:
        async def send_template(self, **kwargs: Any) -> dict[str, Any]:
            raise _http_status_error(131000)

    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", lambda: _FailingClient())

    with pytest.raises(httpx.HTTPStatusError):
        await whatsapp_client.send_template(
            "919876543210", "dero_booking_confirmation", ["Asha"]
        )


async def test_send_template_success_returns_meta_payload(monkeypatch):
    class _OkClient:
        async def send_template(self, **kwargs: Any) -> dict[str, Any]:
            self.kwargs = kwargs
            return {"messages": [{"id": "wamid.1"}]}

    client = _OkClient()
    monkeypatch.setattr(whatsapp_client, "WhatsAppClient", lambda: client)

    result = await whatsapp_client.send_template(
        "919876543210",
        "dero_booking_confirmation",
        ["Asha", "DERO-AB12", "Consultation", "Mon, 08 Jan 2030", "11:30 AM"],
        language_code="en",
    )

    assert result == {"messages": [{"id": "wamid.1"}]}
    assert client.kwargs["template_name"] == "dero_booking_confirmation"
    assert client.kwargs["language_code"] == "en"


# ---------------------------------------------------------------------------
# Real GoogleWorkspaceClient writes (no network)
# ---------------------------------------------------------------------------


BOOKINGS_HEADERS = list(google_services.VOICE_BOOKING_COLUMNS)


def test_create_voice_booking_record_preserves_row1_order():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    ws = MagicMock()
    ws.row_values.return_value = list(BOOKINGS_HEADERS)
    gws._worksheet = MagicMock(return_value=ws)
    gws.get_clinic_services = MagicMock(return_value=[])

    gws.create_voice_booking_record(
        booking_id="DERO-AB12",
        user_phone="919876543210",
        patient_name="Asha",
        service="General Consultation",
        appointment_date="2030-01-08",
        start_time="11:30",
        end_time="12:00",
        start_iso="2030-01-08T11:30:00+05:30",
        end_iso="2030-01-08T12:00:00+05:30",
        calendar_event_id="evt-1",
        notes="Source: voice",
    )

    row = ws.append_row.call_args.args[0]
    assert row[0] == "DERO-AB12"
    assert row[2] == "919876543210"
    assert row[3] == "Asha"
    assert row[4] == "General Consultation"
    assert row[5] == "2030-01-08"
    assert row[6] == "11:30"
    assert row[7] == "12:00"
    assert row[8] == "2030-01-08T11:30:00+05:30"
    assert row[9] == "2030-01-08T12:00:00+05:30"
    assert row[10] == "evt-1"
    assert row[11] == "CONFIRMED"
    assert row[12] == "Source: voice"
    assert row[13] == "FALSE"
    assert row[15] == "FALSE"
    assert row[16] == "FALSE"
    assert row[17] == ""
    assert ws.append_row.call_args.kwargs["value_input_option"] == "USER_ENTERED"


def test_create_voice_booking_record_appends_missing_header():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    ws = MagicMock()
    ws.row_values.return_value = BOOKINGS_HEADERS[:-1]
    gws._worksheet = MagicMock(return_value=ws)
    gws.get_clinic_services = MagicMock(return_value=[])

    gws.create_voice_booking_record(
        booking_id="DERO-AB12",
        user_phone="919876543210",
        patient_name="Asha",
        service="General Consultation",
        appointment_date="2030-01-08",
        start_time="11:30",
        end_time="12:00",
        start_iso="2030-01-08T11:30:00+05:30",
        end_iso="2030-01-08T12:00:00+05:30",
        calendar_event_id="evt-1",
        notes="Source: voice",
    )

    ws.update_cell.assert_called_once_with(
        1, len(BOOKINGS_HEADERS), "reminder_confirmed_at"
    )


def test_create_voice_booking_record_keeps_legacy_followup_header():
    """A sheet with `follow_up_after` must not gain a stray `followup_plan`."""
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    headers = ["follow_up_after" if h == "followup_plan" else h for h in BOOKINGS_HEADERS]
    ws = MagicMock()
    ws.row_values.return_value = headers
    gws._worksheet = MagicMock(return_value=ws)
    gws.get_clinic_services = MagicMock(return_value=[])

    gws.create_voice_booking_record(
        booking_id="DERO-AB12",
        user_phone="919876543210",
        patient_name="Asha",
        service="General Consultation",
        appointment_date="2030-01-08",
        start_time="11:30",
        end_time="12:00",
        start_iso="2030-01-08T11:30:00+05:30",
        end_iso="2030-01-08T12:00:00+05:30",
        calendar_event_id="evt-1",
        notes="Source: voice",
    )

    ws.update_cell.assert_not_called()


def test_list_upcoming_bookings_skips_cancelled_past_and_other_phones():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    ws = MagicMock()
    now = datetime.now(TZ)
    ws.get_all_records.return_value = [
        {
            "booking_id": "DERO-AB12",
            "user_phone": "919876543210",
            "status": "CONFIRMED",
            "start_iso": (now + timedelta(days=2)).isoformat(),
            "appointment_date": (now + timedelta(days=2)).date().isoformat(),
            "start_time": "11:30",
            "end_time": "12:00",
            "patient_name": "Asha",
            "service": "General Consultation",
        },
        {
            "booking_id": "DERO-PAST",
            "user_phone": "919876543210",
            "status": "CONFIRMED",
            "start_iso": (now - timedelta(days=2)).isoformat(),
            "appointment_date": (now - timedelta(days=2)).date().isoformat(),
            "start_time": "11:30",
            "end_time": "12:00",
        },
        {
            "booking_id": "DERO-CANC",
            "user_phone": "919876543210",
            "status": "CANCELLED",
            "start_iso": (now + timedelta(days=2)).isoformat(),
            "appointment_date": (now + timedelta(days=2)).date().isoformat(),
            "start_time": "11:30",
            "end_time": "12:00",
        },
        {
            "booking_id": "DERO-OTHR",
            "user_phone": "919000000000",
            "status": "CONFIRMED",
            "start_iso": (now + timedelta(days=2)).isoformat(),
            "appointment_date": (now + timedelta(days=2)).date().isoformat(),
            "start_time": "11:30",
            "end_time": "12:00",
        },
    ]
    gws._worksheet = MagicMock(return_value=ws)

    rows = gws.list_upcoming_bookings("9876543210")

    assert [row["booking_id"] for row in rows] == ["DERO-AB12"]
    assert rows[0]["status"] == "CONFIRMED"
    assert rows[0]["start_time"] == "11:30"


def test_append_callback_uses_ist_timestamp_and_normalized_phone():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    ws = MagicMock()
    ws.row_values.return_value = list(google_services.CALLBACKS_COLUMNS)
    gws._worksheet = MagicMock(return_value=ws)

    record = gws.append_callback(
        user_phone="+91 98765 43210", patient_name="Asha", reason="pricing"
    )

    assert record["user_phone"] == "919876543210"
    assert record["source"] == "voice"
    assert record["status"] == "PENDING"
    created = datetime.fromisoformat(record["created_at"])
    assert created.utcoffset() == timedelta(hours=5, minutes=30)

    row = ws.append_row.call_args.args[0]
    assert row == [
        record["callback_id"],
        record["created_at"],
        "919876543210",
        "Asha",
        "pricing",
        "",
        "voice",
        "PENDING",
    ]


def test_ensure_tab_creates_missing_callbacks_tab():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    created_ws = MagicMock()
    created_ws.row_values.return_value = []
    gws._worksheet = MagicMock(side_effect=__import__("gspread").WorksheetNotFound("x"))
    gws.spreadsheet = MagicMock()
    gws.spreadsheet.add_worksheet.return_value = created_ws

    ws = gws.ensure_tab(
        google_services.CALLBACKS_TAB, google_services.CALLBACKS_COLUMNS
    )

    assert ws is created_ws
    created_ws.append_row.assert_called_once_with(
        google_services.CALLBACKS_COLUMNS, value_input_option="RAW"
    )


# ---------------------------------------------------------------------------
# Weekly Clinic Report voice counters
# ---------------------------------------------------------------------------


def test_weekly_roi_metrics_count_voice_calls_and_after_hours_bookings():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    gws.get_clinic_services = MagicMock(return_value=[])
    now = datetime.now(TZ)

    def _ws(tab: str) -> MagicMock:
        worksheet = MagicMock(name=tab)
        if tab == google_services.VOICE_CALLS_TAB:
            worksheet.get_all_records.return_value = [
                {
                    "created_at": now.isoformat(),
                    "outcome": "BOOKED",
                    "after_hours": "TRUE",
                },
                {
                    "created_at": now.isoformat(),
                    "outcome": "ATTENDED",
                    "after_hours": "TRUE",
                },
                {
                    "created_at": (now - timedelta(days=30)).isoformat(),
                    "outcome": "BOOKED",
                    "after_hours": "TRUE",
                },
            ]
        else:
            worksheet.get_all_records.return_value = []
        return worksheet

    gws._worksheet = MagicMock(side_effect=_ws)

    stats = gws.get_weekly_roi_metrics(7)

    assert stats["voice_ai_calls_attended"] == 2
    assert stats["voice_bookings_count"] == 1
    assert stats["after_hours_booked_count"] == 1


def test_weekly_roi_metrics_default_voice_counters_when_tab_is_missing():
    gws = GoogleWorkspaceClient.__new__(GoogleWorkspaceClient)
    gws.get_clinic_services = MagicMock(return_value=[])
    gws._worksheet = MagicMock(side_effect=RuntimeError("no sheet"))

    stats = gws.get_weekly_roi_metrics(7)

    assert stats["voice_ai_calls_attended"] == 0
    assert stats["voice_bookings_count"] == 0
    assert stats["after_hours_booked_count"] == 0


# ---------------------------------------------------------------------------
# main.py wiring
# ---------------------------------------------------------------------------


def test_main_mounts_internal_router(main_module, monkeypatch):
    monkeypatch.setattr(internal_api.settings, "INTERNAL_API_KEY", "")

    response = TestClient(main_module.app).get(
        "/internal/availability", params={"date": FUTURE_DAY_ISO}
    )

    assert response.status_code == 503
