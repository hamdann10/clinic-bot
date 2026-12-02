from __future__ import annotations

import types
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_enquiry
import google_services
import media_intake
import session_store

PHONE = "919876543210"


def _worksheet(existing: list[str] | None = None) -> MagicMock:
    ws = MagicMock()
    if existing is None:
        ws.col_values.return_value = ["phone"]
    else:
        ws.col_values.return_value = ["phone", existing[0]]
        ws.row_values.return_value = list(existing)
    return ws


def _existing_lead(concern: str = "Hair loss", status: str = "New Enquiry") -> list[str]:
    return [
        "+91 98765 43210",
        "Test User",
        concern,
        "svc_hair",
        "en",
        status,
        "old-time",
    ]


def _seed_language(phone: str, language: str) -> None:
    session_store.record_enquiry_activity(phone, "Test User", language, "")


# =============================================================================
# LEAD CONCERN APPEND (§2.3b)
# =============================================================================


async def test_append_mode_on_new_phone_writes_just_the_note(monkeypatch):
    ws = _worksheet()
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        PHONE,
        "Test User",
        "Sent photo",
        "",
        "en",
        "New Enquiry",
        concern_mode="append",
    )

    row = ws.append_row.call_args.args[0]
    assert row[2] == "Sent photo"
    assert ws.update.called is False


async def test_append_mode_appends_to_existing_concern(monkeypatch):
    ws = _worksheet(_existing_lead("Hair loss"))
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        PHONE, "Test User", "Sent photo", "", "en", concern_mode="append"
    )

    merged = ws.update.call_args.args[1][0]
    assert merged[2] == "Hair loss | Sent photo"


async def test_append_mode_does_not_duplicate_the_same_note(monkeypatch):
    ws = _worksheet(_existing_lead("Hair loss | Sent photo"))
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        PHONE, "Test User", "Sent photo", "", "en", concern_mode="append"
    )

    merged = ws.update.call_args.args[1][0]
    assert merged[2] == "Hair loss | Sent photo"


async def test_append_mode_keeps_only_the_last_250_chars(monkeypatch):
    ws = _worksheet(_existing_lead("x" * 240))
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        PHONE, "Test User", "Sent photo", "", "en", concern_mode="append"
    )

    merged = ws.update.call_args.args[1][0]
    assert len(merged[2]) == 250
    assert merged[2].endswith("Sent photo")


async def test_default_replace_mode_is_unchanged(monkeypatch):
    ws = _worksheet(_existing_lead("Old concern"))
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(PHONE, "Test User", "New concern")

    merged = ws.update.call_args.args[1][0]
    assert merged[2] == "New concern"


async def test_invalid_concern_mode_raises_before_any_io(monkeypatch):
    ws = _worksheet()
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    with pytest.raises(ValueError, match="invalid_concern_mode"):
        await google_services.upsert_lead(PHONE, concern_mode="prepend")

    assert ws.col_values.called is False
    assert ws.append_row.called is False
    assert ws.update.called is False


@pytest.mark.parametrize("status", ["Booked", "Callback Requested"])
async def test_media_append_never_downgrades_lead_status(monkeypatch, status):
    ws = _worksheet(_existing_lead("Hair loss", status=status))
    monkeypatch.setattr(google_services, "_worksheet", lambda tab: ws)

    await google_services.upsert_lead(
        PHONE, "Test User", "Sent photo", "", "en", "New Enquiry",
        concern_mode="append",
    )

    merged = ws.update.call_args.args[1][0]
    assert merged[5] == status


# =============================================================================
# MEDIA NOTE / REPLY COPY
# =============================================================================


@pytest.mark.parametrize(
    ("media_type", "is_voice", "expected"),
    [
        ("audio", True, "Sent voice note"),
        ("audio", False, "Sent audio"),
        ("image", False, "Sent photo"),
        ("video", False, "Sent video"),
        ("document", False, "Sent document"),
    ],
)
def test_media_note_variants(media_type, is_voice, expected):
    assert media_intake.media_note(media_type, is_voice, "") == expected


def test_media_note_caption_is_capped_at_60_chars_and_120_total():
    caption = "A" * 200

    note = media_intake.media_note("image", False, caption)

    assert note.startswith('Sent photo - "')
    assert note.endswith('"')
    assert len(note) <= media_intake.MEDIA_NOTE_MAX
    assert note.count("A") == 60


def test_media_note_caption_is_stripped():
    assert media_intake.media_note("image", False, "  Rash  ") == 'Sent photo - "Rash"'


@pytest.mark.parametrize("media_type", ["sticker", "location", "", "unsupported"])
def test_media_note_unknown_type_raises(media_type):
    with pytest.raises(ValueError, match="invalid_media_type"):
        media_intake.media_note(media_type, False, "")


_EXPECTED_REPLIES = {
    "en": (
        "Thanks for sending that! \U0001f64f I can't review voice notes, photos or "
        "documents here in chat yet. Would you like our team to call you, or shall "
        "we book a consultation so the doctor can see you in person?"
    ),
    "manglish": (
        "Thanks for sending that! \U0001f64f Voice note, photo okke ivide chat-il "
        "nokkan ippol pattilla. Ningale team-ne vilikkan paranjal mathi, allenkil "
        "doctor-ne neril kananulla consultation book cheyyam."
    ),
    "ml": (
        "\u0d05\u0d2f\u0d1a\u0d4d\u0d1a\u0d24\u0d3f\u0d28\u0d4d \u0d28\u0d28\u0d4d\u0d26\u0d3f! "
        "\U0001f64f voice note, photo \u0d0e\u0d28\u0d4d\u0d28\u0d3f\u0d35 "
        "\u0d07\u0d35\u0d3f\u0d1f\u0d46 chat-\u0d7d \u0d28\u0d4b\u0d15\u0d4d\u0d15\u0d3e\u0d7b "
        "\u0d07\u0d2a\u0d4d\u0d2a\u0d4b\u0d7e \u0d15\u0d34\u0d3f\u0d2f\u0d3f\u0d32\u0d4d\u0d32. "
        "\u0d1e\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 team \u0d09\u0d1f\u0d7b "
        "\u0d35\u0d3f\u0d33\u0d3f\u0d15\u0d4d\u0d15\u0d23\u0d4b, "
        "\u0d05\u0d32\u0d4d\u0d32\u0d46\u0d19\u0d4d\u0d15\u0d3f\u0d7d "
        "\u0d21\u0d4b\u0d15\u0d4d\u0d1f\u0d31\u0d46 \u0d28\u0d47\u0d30\u0d3f\u0d7d "
        "\u0d15\u0d3e\u0d23\u0d3e\u0d7b consultation \u0d2c\u0d41\u0d15\u0d4d\u0d15\u0d4d "
        "\u0d1a\u0d46\u0d2f\u0d4d\u0d2f\u0d3e\u0d02."
    ),
}


@pytest.mark.parametrize("language", ["en", "manglish", "ml"])
def test_build_media_reply_exact_copy(language):
    assert media_intake.build_media_reply(language) == _EXPECTED_REPLIES[language]


@pytest.mark.parametrize("language", ["unknown", "", "EN", None])
def test_build_media_reply_falls_back_to_english(language):
    assert media_intake.build_media_reply(language) == _EXPECTED_REPLIES["en"]


def test_media_buttons_are_exactly_two_whitelisted_options():
    assert media_intake.MEDIA_BUTTONS == [
        {"id": "ai_human", "title": "Request Callback"},
        {"id": "express_book", "title": "Book Consultation"},
    ]


# =============================================================================
# HANDLE MEDIA MESSAGE
# =============================================================================


def _mock_send(monkeypatch) -> AsyncMock:
    send = AsyncMock(return_value={})
    monkeypatch.setattr(media_intake.whatsapp_client, "send_ai_buttons", send)
    return send


@pytest.mark.parametrize("language", ["en", "manglish", "ml"])
async def test_media_reply_is_one_interactive_in_stored_language(
    tmp_session_db, monkeypatch, language
):
    _seed_language(PHONE, language)
    send = _mock_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    result = await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="image",
        is_voice=False,
        caption="",
        message_id="wamid.media.lang",
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    send.assert_awaited_once()
    phone_arg, body_arg, buttons_arg = send.await_args.args
    assert phone_arg == PHONE
    assert body_arg == media_intake.build_media_reply(language)
    assert buttons_arg == media_intake.MEDIA_BUTTONS


async def test_media_reply_defaults_to_english(tmp_session_db, monkeypatch):
    send = _mock_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="audio",
        is_voice=True,
        caption="",
        message_id="wamid.media.default",
    )
    await ai_enquiry.drain_background_tasks()

    assert send.await_args.args[1] == media_intake.build_media_reply("en")


async def test_media_message_upserts_lead_and_records_activity(
    tmp_session_db, monkeypatch
):
    _seed_language(PHONE, "manglish")
    _mock_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="audio",
        is_voice=True,
        caption="",
        message_id="wamid.media.lead",
    )
    await ai_enquiry.drain_background_tasks()

    upsert.assert_awaited_once()
    args = upsert.await_args
    assert args.args == (PHONE, "Test User", "Sent voice note", "", "manglish", "New Enquiry")
    assert args.kwargs["concern_mode"] == "append"

    due = session_store.get_due_enquiry_nudges(
        now=datetime.now(google_services.settings.tz) + timedelta(minutes=16)
    )
    assert [c.phone for c in due] == [PHONE]
    assert due[0].concern_summary == "Sent voice note"


async def test_cooldown_allows_one_reply_per_minute(tmp_session_db, monkeypatch):
    _mock_send(monkeypatch)
    upsert = AsyncMock()
    monkeypatch.setattr(google_services, "upsert_lead", upsert)

    clock = {"now": 1000.0}
    monkeypatch.setattr(
        media_intake, "pytime", types.SimpleNamespace(monotonic=lambda: clock["now"])
    )

    send = media_intake.whatsapp_client.send_ai_buttons

    await media_intake.handle_media_message(
        phone=PHONE, whatsapp_name="Test User", media_type="image",
        is_voice=False, caption="", message_id="wamid.media.c1",
    )
    clock["now"] = 1030.0
    await media_intake.handle_media_message(
        phone=PHONE, whatsapp_name="Test User", media_type="image",
        is_voice=False, caption="", message_id="wamid.media.c2",
    )
    clock["now"] = 1061.0
    await media_intake.handle_media_message(
        phone=PHONE, whatsapp_name="Test User", media_type="image",
        is_voice=False, caption="", message_id="wamid.media.c3",
    )
    await ai_enquiry.drain_background_tasks()

    assert send.await_count == 2
    assert upsert.await_count == 3


async def test_failing_send_returns_true_without_raising(tmp_session_db, monkeypatch):
    send = AsyncMock(side_effect=RuntimeError("meta down"))
    monkeypatch.setattr(media_intake.whatsapp_client, "send_ai_buttons", send)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    result = await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="document",
        is_voice=False,
        caption="",
        message_id="wamid.media.failsend",
    )

    assert result is True
    send.assert_awaited_once()


async def test_failing_lead_upsert_still_sends_the_reply(tmp_session_db, monkeypatch):
    send = _mock_send(monkeypatch)
    monkeypatch.setattr(
        google_services, "upsert_lead", AsyncMock(side_effect=RuntimeError("sheets down"))
    )

    result = await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="video",
        is_voice=False,
        caption="",
        message_id="wamid.media.failled",
    )
    await ai_enquiry.drain_background_tasks()

    assert result is True
    send.assert_awaited_once()


async def test_failing_activity_record_still_sends_the_reply(tmp_session_db, monkeypatch):
    send = _mock_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())
    monkeypatch.setattr(
        session_store,
        "record_enquiry_activity",
        MagicMock(side_effect=RuntimeError("sqlite busy")),
    )

    result = await media_intake.handle_media_message(
        phone=PHONE,
        whatsapp_name="Test User",
        media_type="image",
        is_voice=False,
        caption="",
        message_id="wamid.media.failact",
    )

    assert result is True
    send.assert_awaited_once()


async def test_reset_media_state_isolates_the_cooldown(tmp_session_db, monkeypatch):
    send = _mock_send(monkeypatch)
    monkeypatch.setattr(google_services, "upsert_lead", AsyncMock())

    await media_intake.handle_media_message(
        phone=PHONE, whatsapp_name="Test User", media_type="image",
        is_voice=False, caption="", message_id="wamid.media.r1",
    )
    media_intake._reset_media_state()
    await media_intake.handle_media_message(
        phone=PHONE, whatsapp_name="Test User", media_type="image",
        is_voice=False, caption="", message_id="wamid.media.r2",
    )

    assert send.await_count == 2
