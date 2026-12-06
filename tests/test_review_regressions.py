import json

import pytest
import requests

import app.main as news_main
from app.telegram import TelegramDeliveryUnknown
import app.telegram as telegram
import app.storage as storage
from app.storage import StateStore


def test_outbox_retains_all_retryable_deliveries_over_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MAX_OUTBOX", 2)
    store = StateStore(tmp_path / "state.json")
    outbox = [
        {"key": "pending-1", "message": "one", "status": "pending"},
        {"key": "pending-2", "message": "two", "status": "pending"},
        {"key": "completed-1", "message": "three", "status": "sent"},
        {"key": "completed-2", "message": "four", "status": "sent"},
    ]

    store.save(set(), [], outbox)

    saved = store.load_outbox()
    assert {record["key"] for record in saved} == {
        "pending-1",
        "pending-2",
    }


def test_outbox_caps_only_fully_delivered_history(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MAX_OUTBOX", 2)
    store = StateStore(tmp_path / "state.json")
    outbox = [
        {"key": "old", "message": "old", "status": "sent"},
        {"key": "newer", "message": "newer", "status": "sent"},
        {"key": "newest", "message": "newest", "status": "sent"},
    ]

    store.save(set(), [], outbox)

    assert [record["key"] for record in store.load_outbox()] == ["newer", "newest"]


def test_media_read_timeout_is_not_mistaken_for_telegram_delivery():
    # Image downloads happen before the Telegram API call. Their read timeout
    # must leave the outbox pending rather than falsely marking the story sent.
    assert not news_main._delivery_unknown(requests.exceptions.ReadTimeout("image download timed out"))


def test_telegram_api_read_timeout_is_treated_as_ambiguous_delivery():
    assert news_main._delivery_unknown(TelegramDeliveryUnknown("Telegram response timed out"))



def test_telegram_transport_error_does_not_leak_bot_token(monkeypatch):
    from app import telegram

    token = "super-secret-bot-token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@channel")
    monkeypatch.setattr(
        telegram.requests,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            requests.exceptions.ConnectionError(f"failed https://api.telegram.org/bot{token}/sendRichMessage")
        ),
    )

    with pytest.raises(telegram.TelegramAPIError) as caught:
        telegram._post(token, "sendRichMessage", {"chat_id": "@channel"})

    assert token not in str(caught.value)


def test_telegram_retries_unfetchable_image_with_multipart_upload(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@channel")
    calls = []

    def fake_post(token, method, payload, max_rate_limit_retries=2, files=None):
        calls.append((method, payload, files))
        if len(calls) == 1:
            raise telegram.TelegramAPIError("Bad Request: failed to get HTTP URL content")
        return {"ok": True, "result": {"message_id": 123}}

    monkeypatch.setattr(telegram, "_post", fake_post)
    monkeypatch.setattr(
        telegram,
        "_download_image_for_upload",
        lambda url: (b"image-bytes", "image/jpeg", "hero.jpg"),
    )

    result = telegram.publish_rich_message("<b>خبر</b>", "https://images.example/story.jpg")

    assert result["ok"] is True
    assert len(calls) == 2
    assert calls[1][0] == "sendRichMessage"
    assert calls[1][2] == {"hero": ("hero.jpg", b"image-bytes", "image/jpeg")}
    uploaded_payload = json.loads(calls[1][1]["rich_message"])
    assert uploaded_payload["media"][0]["media"]["media"] == "attach://hero"


def test_image_download_timeout_does_not_mark_telegram_delivery_unknown(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@channel")

    def fake_post(token, method, payload, max_rate_limit_retries=2, files=None):
        raise telegram.TelegramAPIError("Bad Request: failed to get HTTP URL content")

    monkeypatch.setattr(telegram, "_post", fake_post)
    monkeypatch.setattr(
        telegram,
        "_download_image_for_upload",
        lambda url: (_ for _ in ()).throw(requests.exceptions.ReadTimeout("image CDN timeout")),
    )

    with pytest.raises(telegram.TelegramAPIError) as caught:
        telegram.publish_rich_message("<b>خبر</b>", "https://images.example/story.jpg")

    assert not caught.value.delivery_unknown
    assert not news_main._delivery_unknown(caught.value)



def test_telegram_image_fallback_error_keeps_safe_api_reason(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@channel")
    calls = []

    def fake_post(token, method, payload, max_rate_limit_retries=2, files=None):
        calls.append(method)
        if len(calls) == 1:
            raise telegram.TelegramAPIError("Bad Request: failed to get HTTP URL content")
        raise telegram.TelegramAPIError("Bad Request: uploaded media reference is invalid")

    monkeypatch.setattr(telegram, "_post", fake_post)
    monkeypatch.setattr(
        telegram,
        "_download_image_for_upload",
        lambda url: (b"image-bytes", "image/jpeg", "hero.jpg"),
    )

    with pytest.raises(telegram.TelegramAPIError) as caught:
        telegram.publish_rich_message("<b>خبر</b>", "https://images.example/story.jpg")

    assert "uploaded media reference is invalid" in str(caught.value)
    assert "test-token" not in str(caught.value)
