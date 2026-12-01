from __future__ import annotations

from datetime import date, time

import pytest
from pydantic import ValidationError

import nudge
import ux_copy
from config import Settings


def _settings(**overrides):
    base = {
        "WHATSAPP_ACCESS_TOKEN": "test-token",
        "WHATSAPP_PHONE_NUMBER_ID": "test-phone-id",
        "GOOGLE_SPREADSHEET_ID": "test-sheet",
        "GOOGLE_CALENDAR_ID": "test-calendar",
    }
    base.update(overrides)
    return Settings(**base)


def test_first_name_extracts_token():
    assert ux_copy.first_name("Hamdan N") == "Hamdan"
    assert ux_copy.first_name("  Hamdan   Nair  ") == "Hamdan"
    assert ux_copy.first_name("ഹംദാൻ N") == "ഹംദാൻ"


def test_first_name_rejects_emoji_and_long_tokens():
    assert ux_copy.first_name("😀") == ""
    assert ux_copy.first_name("A" * 25) == ""
    assert ux_copy.first_name("") == ""


@pytest.mark.parametrize(
    "value",
    ["Hamdan N", "😀", "ഹംദാൻ N", "A" * 25, "", "  ", "O'Neil Jr"],
)
def test_first_name_parity_with_nudge(value):
    assert ux_copy.first_name(value) == nudge.first_name(value)


def test_truncate_title_cuts_on_word_boundary():
    title = ux_copy.truncate_title("Teeth whitening consultation")
    assert title == "Teeth whitening"
    assert len(title) <= ux_copy.LIST_TITLE_MAX
    assert not title.endswith(" ")


def test_truncate_title_single_long_word_uses_ellipsis():
    title = ux_copy.truncate_title("a" * 30)
    assert len(title) == ux_copy.LIST_TITLE_MAX
    assert title.endswith("…")
    assert not title.endswith(" ")


def test_row_description_for_uses_full_name_only_when_truncated():
    assert (
        ux_copy.row_description_for("Teeth whitening consultation", "Teeth whitening", "old")
        == "Teeth whitening consultation"
    )
    assert ux_copy.row_description_for("Braces", "Braces", "Existing description") == (
        "Existing description"
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        (time(14, 0), "2:00 PM"),
        (time(12, 0), "12:00 PM"),
        (time(0, 30), "12:30 AM"),
        (time(10, 30), "10:30 AM"),
    ],
)
def test_format_clock(value, expected):
    assert ux_copy.format_clock(value) == expected


def test_book_button_titles_for_all_day_buckets():
    today = date(2026, 12, 1)
    assert ux_copy.book_button_title(today, time(14, 0), today) == "Book 2:00 PM"
    assert ux_copy.book_button_title(date(2026, 12, 2), time(10, 0), today) == "Book Tom 10:00 AM"
    assert ux_copy.book_button_title(date(2026, 12, 3), time(10, 0), today) == "Book Thu 10:00 AM"
    assert ux_copy.book_button_title(date(2026, 12, 25), time(10, 0), today) == "Book 25 Dec 10:00 AM"
    for offset, expected_prefix in [(0, "Book 2:00 PM"), (1, "Book Tom"), (2, "Book Thu"), (8, "Book 9 Dec")]:
        title = ux_copy.book_button_title(date(2026, 12, 1 + offset), time(14, 0), today)
        assert title.startswith(expected_prefix)
        assert len(title) <= ux_copy.BTN_TITLE_MAX


def test_book_button_title_falls_back_to_earliest(monkeypatch):
    monkeypatch.setattr(ux_copy, "format_clock", lambda _t: "VERY LONG CLOCK LABEL")
    title = ux_copy.book_button_title(date(2026, 12, 1), time(10, 0), date(2026, 12, 1))
    assert title == "Book Earliest"
    assert len(title) <= ux_copy.BTN_TITLE_MAX


def test_build_greeting_uses_default_clinic_name(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    assert ux_copy.build_greeting_body("Hamdan N") == (
        "Hi Hamdan! 👋 Welcome to our clinic. Ask me anything about treatments or "
        "pricing, or tap below:"
    )


def test_build_greeting_uses_configured_clinic_name(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "Smile Dental")
    assert ux_copy.build_greeting_body("Hamdan N").startswith(
        "Hi Hamdan! 👋 Welcome to Smile Dental."
    )


def test_build_greeting_without_usable_name_starts_hi_there(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    assert ux_copy.build_greeting_body("😀").startswith("Hi there! 👋 Welcome to our clinic.")


def test_greeting_buttons_exact():
    assert ux_copy.greeting_buttons() == [
        {"id": "express_book", "title": "Book Consultation"},
        {"id": "ai_services", "title": "See Treatments"},
    ]


def test_helpline_footer_blank_and_set(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "")
    assert ux_copy.helpline_footer() == ""
    monkeypatch.setattr(ux_copy.settings, "clinic_helpline", "+91 98470 00000")
    assert ux_copy.helpline_footer() == "Need help? Call +91 98470 00000"


def test_maps_link_three_cases(monkeypatch):
    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "https://maps.example/clinic")
    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "Smile Dental")
    assert ux_copy.maps_link() == "https://maps.example/clinic"

    monkeypatch.setattr(ux_copy.settings, "clinic_maps_url", "")
    assert ux_copy.maps_link() == (
        "https://www.google.com/maps/search/?api=1&query=Smile+Dental"
    )

    monkeypatch.setattr(ux_copy.settings, "clinic_display_name", "")
    assert ux_copy.maps_link() == ""


def test_assert_reply_buttons_rejects_invalid_payloads():
    with pytest.raises(ValueError):
        ux_copy.assert_reply_buttons([{"id": "a", "title": "x" * 21}])
    with pytest.raises(ValueError):
        ux_copy.assert_reply_buttons([{"id": str(i), "title": "t"} for i in range(4)])
    with pytest.raises(ValueError):
        ux_copy.assert_reply_buttons(
            [{"id": "same", "title": "One"}, {"id": "same", "title": "Two"}]
        )


@pytest.mark.parametrize(
    "text",
    [
        "I want to reschedule",
        "please change my appointment",
        "postpone my visit",
        "maattanam",
        "Can I prepone the date?",
        "shift my slot",
        "അപ്പോയിന്റ്മെന്റ് മാറ്റണം",
    ],
)
def test_matches_update_intent_true(text):
    assert ux_copy.matches_update_intent(text) is True


@pytest.mark.parametrize(
    "text",
    ["cancel", "change", "update", "what is the price", "book a consultation"],
)
def test_matches_update_intent_false(text):
    assert ux_copy.matches_update_intent(text) is False


def test_config_rejects_bad_helpline():
    with pytest.raises(ValidationError):
        _settings(clinic_helpline="not-a-phone")


def test_config_rejects_non_https_maps_url():
    with pytest.raises(ValidationError):
        _settings(clinic_maps_url="http://maps.example/clinic")


def test_config_rejects_long_clinic_name():
    with pytest.raises(ValidationError):
        _settings(clinic_display_name="n" * 61)
