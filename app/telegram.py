import html as html_lib
import json
import mimetypes
import os
import re
import time

import requests

from .collector import _safe_get, normalize_image_url


TELEGRAM_MESSAGE_LIMIT = 4096
FOOTER_MARKER = "آخرین اخبار تکنولوژی | @MyNewsTechnology"


class TelegramDeliveryUnknown(requests.exceptions.ReadTimeout):
    """The Telegram API request may have been accepted, but no response was confirmed."""


class TelegramAPIError(RuntimeError):
    """Telegram request failed; fallback is safe only for explicit client rejection."""

    def __init__(self, message, *, fallback_safe=False, delivery_unknown=False):
        super().__init__(message)
        self.fallback_safe = fallback_safe
        self.delivery_unknown = delivery_unknown


def _credentials():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("Telegram credentials are required")
    return token, chat_id


def _post(token, method, payload, max_rate_limit_retries=2, files=None):
    for attempt in range(max_rate_limit_retries + 1):
        request_options = {"timeout": 30}
        if files is None:
            request_options["json"] = payload
        else:
            request_options["data"] = payload
            request_options["files"] = files
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/{method}",
                **request_options,
            )
        except requests.exceptions.ReadTimeout:
            # This exception is raised only around a Telegram API request.
            # Image-download timeouts happen elsewhere and must remain retryable.
            raise TelegramDeliveryUnknown(
                f"Telegram {method} response timed out; delivery status is unknown"
            ) from None
        except requests.RequestException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            status = f" (HTTP {status_code})" if status_code else ""
            raise TelegramAPIError(
                f"Telegram {method} request failed{status} ({type(exc).__name__})",
                fallback_safe=False,
            ) from None
        # Telegram answers 4xx with a JSON body ({"ok": false, ...}). Read the
        # body first; calling raise_for_status() first turned every rejection
        # into requests.HTTPError, which bypassed the fallback entirely.
        try:
            data = response.json()
        except ValueError:
            data = None

        if not isinstance(data, dict):
            try:
                response.raise_for_status()
            except requests.HTTPError:
                raise TelegramAPIError(
                    f"Telegram HTTP error in {method} (HTTP {getattr(response, 'status_code', 'unknown')})",
                    fallback_safe=False,
                    delivery_unknown=getattr(response, "status_code", 0) >= 500,
                ) from None
            raise TelegramAPIError(
                f"Telegram returned a non-JSON response in {method}",
                fallback_safe=False,
                delivery_unknown=True,
            )

        if data.get("ok"):
            return data

        retry_after = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and retry_after and attempt < max_rate_limit_retries:
            time.sleep(min(int(retry_after), 60) + 1)
            continue

        error_code = data.get("error_code")
        fallback_safe = method == "sendRichMessage" and isinstance(error_code, int) and 400 <= error_code < 500 and error_code != 429
        raise TelegramAPIError(
            data.get("description") or f"Telegram API error in {method}",
            fallback_safe=fallback_safe,
            delivery_unknown=isinstance(error_code, int) and error_code >= 500,
        )

    raise TelegramAPIError(f"Telegram rate limit persisted in {method}", fallback_safe=False)


MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024


def _download_image_for_upload(image_url):
    """Download a validated source image so Telegram need not fetch its URL."""
    # Use the collector's URL validator and manually validated redirect handling.
    # Do not follow publisher redirects blindly when downloading a media URL.
    with _safe_get(normalize_image_url(image_url), timeout=20) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not content_type.startswith("image/") or content_type == "image/svg+xml":
            raise ValueError(f"Source did not return a supported raster image ({content_type or 'unknown content type'})")

        content_length = response.headers.get("Content-Length")
        try:
            declared_size = int(content_length) if content_length else None
        except (TypeError, ValueError):
            declared_size = None
        if declared_size is not None and declared_size > MAX_IMAGE_UPLOAD_BYTES:
            raise ValueError("Source image exceeds Telegram's 10 MB upload limit")

        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_IMAGE_UPLOAD_BYTES:
                raise ValueError("Source image exceeds Telegram's 10 MB upload limit")
            chunks.append(chunk)
        image_bytes = b"".join(chunks)

    if not image_bytes:
        raise ValueError("Source image is empty")
    extension = mimetypes.guess_extension(content_type) or ".jpg"
    if extension == ".jpe":
        extension = ".jpg"
    return image_bytes, content_type, "hero" + extension


def _rich_html_to_plain_text(value: str) -> str:
    text = re.sub(r"<img[^>]*>", "", value or "", flags=re.IGNORECASE)
    text = re.sub(r"</?(?:details|summary|p|br|div|section|article)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", text)
    return text.strip()


def _truncate_plain(plain: str) -> str:
    # sendMessage has a 4096-character limit. Preserve the end of the post so
    # the source and channel footer remain visible after truncation.
    if len(plain) <= TELEGRAM_MESSAGE_LIMIT:
        return plain
    if FOOTER_MARKER in plain:
        body, _tail = plain.split(FOOTER_MARKER, 1)
        body = body.rstrip()
        # Keep the "source" line that sits just above the footer.
        source_line = ""
        if "\n" in body:
            head, last_line = body.rsplit("\n", 1)
            if last_line.startswith("📡"):
                body, source_line = head.rstrip(), last_line
        suffix = "\n…\n" + (source_line + "\n" if source_line else "") + FOOTER_MARKER
        available = max(0, TELEGRAM_MESSAGE_LIMIT - len(suffix))
        return body[:available].rstrip() + suffix
    return plain[: TELEGRAM_MESSAGE_LIMIT - 1].rstrip() + "…"


def publish_message(text):
    token, chat_id = _credentials()
    return _post(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


def publish_photo(image_url, caption):
    if not image_url:
        return None
    token, chat_id = _credentials()
    return _post(
        token,
        "sendPhoto",
        {
            "chat_id": chat_id,
            "photo": image_url,
            "caption": caption,
            "parse_mode": "HTML",
        },
    )


def build_rich_message_payload(html, image_url=""):
    rich_message = {
        "html": html,
        "is_rtl": True,
    }

    if image_url:
        image_url = normalize_image_url(image_url)
        # Telegram Rich Messages require media to be declared in the
        # InputRichMessage.media field and referenced from the HTML by tg://.
        rich_message["html"] = f'<img src="tg://photo?id=hero"/>\n\n{html}'
        rich_message["media"] = [
            {
                "id": "hero",
                "media": {
                    "type": "photo",
                    "media": image_url,
                },
            }
        ]

    return {
        "chat_id": os.environ.get("TELEGRAM_CHAT_ID"),
        "rich_message": rich_message,
    }


def publish_rich_message(html, image_url=""):
    """Publish a rich news post, with a plain Telegram fallback if needed."""
    token, chat_id = _credentials()
    payload = build_rich_message_payload(html, image_url)
    try:
        return _post(token, "sendRichMessage", payload)
    except TelegramAPIError as rich_error:
        # Keep the image-required publication contract, but do not let Telegram's
        # inability to fetch a publisher CDN URL permanently block a valid story.
        if image_url:
            if "failed to get http url content" not in str(rich_error).lower():
                raise
            try:
                image_bytes, content_type, filename = _download_image_for_upload(image_url)
                rich_message = payload["rich_message"]
                rich_message["media"][0]["media"]["media"] = "attach://hero"
                multipart_payload = {
                    "chat_id": chat_id,
                    "rich_message": json.dumps(rich_message, ensure_ascii=False),
                }
                print("[TELEGRAM_IMAGE_UPLOAD_FALLBACK] Telegram could not fetch source image URL; retrying with multipart upload")
                return _post(
                    token,
                    "sendRichMessage",
                    multipart_payload,
                    files={"hero": (filename, image_bytes, content_type)},
                )
            except Exception as upload_error:
                safe_upload_error = (
                    str(upload_error)
                    if isinstance(upload_error, (TelegramAPIError, TelegramDeliveryUnknown))
                    else type(upload_error).__name__
                )
                # Publisher API errors are sanitized; raw network exception
                # strings may contain signed URLs, so never print those.
                safe_upload_error = re.sub(r"https?://\S+", "[redacted URL]", safe_upload_error)[:240]
                raise TelegramAPIError(
                    f"Telegram rich message image URL fetch failed: {rich_error}; "
                    f"uploaded image retry failed: {safe_upload_error}",
                    fallback_safe=False,
                    delivery_unknown=(
                        isinstance(upload_error, TelegramDeliveryUnknown)
                        or getattr(upload_error, "delivery_unknown", False)
                    ),
                ) from None
        if not rich_error.fallback_safe:
            raise
        plain = _rich_html_to_plain_text(html)
        if not plain:
            raise
        print(f"[TELEGRAM_FALLBACK] sendRichMessage rejected: {rich_error}")
        try:
            return _post(
                token,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": _truncate_plain(plain),
                    "disable_web_page_preview": True,
                },
            )
        except TelegramDeliveryUnknown:
            raise
        except TelegramAPIError as fallback_error:
            if fallback_error.delivery_unknown:
                raise
            raise RuntimeError(
                f"Telegram rich message failed: {rich_error}; "
                f"plain message fallback failed: {fallback_error}"
            ) from None
        except Exception as fallback_error:
            raise RuntimeError(
                f"Telegram rich message failed: {rich_error}; "
                f"plain message fallback failed: {fallback_error}"
            ) from None
