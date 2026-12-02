from __future__ import annotations

from typing import Any, Optional

import pytest

from tests.conftest import make_webhook_payload, text_msg

PHONE = "919876543210"


def media_msg(
    media_type: str,
    *,
    mid: str = "wamid.media.1",
    caption: Optional[str] = None,
    voice: Optional[bool] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": f"media-{mid}"}
    if caption is not None:
        payload["caption"] = caption
    if media_type == "audio" and voice is not None:
        payload["voice"] = voice
    return {
        "id": mid,
        "timestamp": "1700000000",
        "type": media_type,
        media_type: payload,
    }


def extract(main_module, msg, *, name: str = "Test User"):
    return main_module._extract_messages(
        make_webhook_payload(wa_id=PHONE, name=name, msg=msg)
    )


def test_audio_voice_note_sets_is_voice_true(main_module):
    messages = extract(
        main_module,
        media_msg("audio", mid="wamid.audio.voice", voice=True),
    )

    assert len(messages) == 1
    assert messages[0]["media_type"] == "audio"
    assert messages[0]["is_voice"] is True
    assert messages[0]["caption"] == ""
    assert messages[0]["message_text"] == ""


def test_audio_without_voice_flag_sets_is_voice_false(main_module):
    messages = extract(main_module, media_msg("audio", mid="wamid.audio.plain"))

    assert len(messages) == 1
    assert messages[0]["media_type"] == "audio"
    assert messages[0]["is_voice"] is False


def test_image_caption_is_extracted(main_module):
    messages = extract(
        main_module,
        media_msg("image", mid="wamid.image.1", caption="Rash on my arm"),
    )

    assert messages[0]["media_type"] == "image"
    assert messages[0]["caption"] == "Rash on my arm"
    assert messages[0]["is_voice"] is False


@pytest.mark.parametrize("media_type", ["video", "document"])
@pytest.mark.parametrize("caption", [None, "My reports"])
def test_video_and_document_captions(main_module, media_type, caption):
    messages = extract(
        main_module,
        media_msg(media_type, mid=f"wamid.{media_type}.1", caption=caption),
    )

    assert len(messages) == 1
    assert messages[0]["media_type"] == media_type
    assert messages[0]["caption"] == (caption or "")


def test_plain_text_keeps_media_defaults_and_existing_fields(main_module):
    messages = extract(main_module, text_msg("Hello clinic", mid="wamid.text.media"))

    assert messages == [
        {
            "user_phone": PHONE,
            "profile_name": "Test User",
            "message_id": "wamid.text.media",
            "message_text": "Hello clinic",
            "media_type": None,
            "is_voice": False,
            "caption": "",
        }
    ]


@pytest.mark.parametrize(
    "msg",
    [
        {
            "id": "wamid.sticker.1",
            "timestamp": "1700000000",
            "type": "sticker",
            "sticker": {"id": "sticker-1"},
        },
        {
            "id": "wamid.location.1",
            "timestamp": "1700000000",
            "type": "location",
            "location": {"latitude": 9.9, "longitude": 76.2},
        },
        {
            "id": "wamid.contacts.1",
            "timestamp": "1700000000",
            "type": "contacts",
            "contacts": [{"name": {"formatted_name": "Someone"}}],
        },
        {
            "id": "wamid.reaction.1",
            "timestamp": "1700000000",
            "type": "reaction",
            "reaction": {"emoji": "👍", "message_id": "wamid.text.1"},
        },
    ],
)
def test_unsupported_types_are_still_dropped(main_module, msg):
    assert extract(main_module, msg) == []


def test_status_only_payload_is_ignored(main_module):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "test-entry",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [{"id": "wamid.status.1", "status": "read"}],
                        },
                    }
                ],
            }
        ],
    }

    assert main_module._extract_messages(payload) == []


@pytest.mark.parametrize(
    "payload",
    [{}, {"entry": []}, {"entry": [{"changes": []}]}, {"entry": [{}]}],
)
def test_malformed_payloads_do_not_raise(main_module, payload):
    assert main_module._extract_messages(payload) == []


def test_media_extracts_sender_phone_and_profile_name(main_module):
    messages = extract(
        main_module,
        media_msg("image", mid="wamid.image.phone", caption="Photo"),
        name="Asha Menon",
    )

    assert messages[0]["user_phone"] == PHONE
    assert messages[0]["profile_name"] == "Asha Menon"


def test_media_keeps_wamid(main_module):
    messages = extract(main_module, media_msg("document", mid="wamid.doc.keep"))

    assert messages[0]["message_id"] == "wamid.doc.keep"
