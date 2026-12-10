from __future__ import annotations

from tests.conftest import (
    button_msg,
    list_msg,
    make_webhook_payload,
    template_button_msg,
    text_msg,
)


def test_plain_text_extracts_phone_text_id_and_profile(main_module):
    payload = make_webhook_payload(
        wa_id="919876543210",
        name="Test User",
        msg=text_msg("Hello clinic", mid="wamid.text.1"),
    )

    messages = main_module._extract_messages(payload)

    assert messages == [
        {
            "user_phone": "919876543210",
            "profile_name": "Test User",
            "message_id": "wamid.text.1",
            "message_text": "Hello clinic",
            "media_type": None,
            "is_voice": False,
            "caption": "",
        }
    ]


def test_interactive_button_reply_extracts_id(main_module):
    payload = make_webhook_payload(
        msg=button_msg("express_book", mid="wamid.btn.1"),
    )

    messages = main_module._extract_messages(payload)

    assert len(messages) == 1
    assert messages[0]["message_id"] == "wamid.btn.1"
    assert messages[0]["message_text"] == "Button express_book (express_book)"


def test_interactive_list_reply_extracts_id(main_module):
    payload = make_webhook_payload(
        msg=list_msg("date_2026-12-01", mid="wamid.list.1"),
    )

    messages = main_module._extract_messages(payload)

    assert len(messages) == 1
    assert messages[0]["message_id"] == "wamid.list.1"
    assert messages[0]["message_text"] == "Row date_2026-12-01 (date_2026-12-01)"


def test_template_quick_reply_extracts_text_and_payload(main_module):
    payload = make_webhook_payload(
        msg=template_button_msg(
            "Confirm Visit", "rem_confirm_BK-ABC123", mid="wamid.tpl.1"
        ),
    )

    messages = main_module._extract_messages(payload)

    assert len(messages) == 1
    assert messages[0]["message_id"] == "wamid.tpl.1"
    assert messages[0]["message_text"] == "Confirm Visit (rem_confirm_BK-ABC123)"
    assert messages[0]["media_type"] is None


def test_template_quick_reply_without_payload_keeps_the_label(main_module):
    payload = make_webhook_payload(
        msg=template_button_msg("Cancel Booking", mid="wamid.tpl.2"),
    )

    messages = main_module._extract_messages(payload)

    assert len(messages) == 1
    assert messages[0]["message_text"] == "Cancel Booking"


def test_template_quick_reply_ignores_blank_payload(main_module):
    payload = make_webhook_payload(
        msg=template_button_msg("Reschedule", "", mid="wamid.tpl.3"),
    )

    messages = main_module._extract_messages(payload)

    assert messages[0]["message_text"] == "Reschedule"


def test_status_only_payload_is_ignored(main_module):
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "statuses": [
                                {"id": "wamid.status.1", "status": "read"}
                            ]
                        },
                    }
                ]
            }
        ]
    }

    assert main_module._extract_messages(payload) == []


def test_malformed_or_empty_body_is_safe(main_module):
    assert main_module._extract_messages({}) == []
    assert main_module._extract_messages({"entry": []}) == []
    assert main_module._extract_messages({"entry": [{"changes": [{"value": {}}]}]}) == []


def test_non_text_image_message_is_now_extracted(main_module):
    payload = make_webhook_payload(
        msg={
            "id": "wamid.image.1",
            "timestamp": "1700000000",
            "type": "image",
            "image": {"id": "media-1", "mime_type": "image/jpeg"},
        }
    )

    messages = main_module._extract_messages(payload)

    assert len(messages) == 1
    assert messages[0]["media_type"] == "image"
    assert messages[0]["caption"] == ""
