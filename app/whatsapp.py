"""Thin wrapper around 360dialog's Cloud-API-compatible send and media endpoints.
Every WhatsApp number is a separate channel with its own D360-API-KEY
(and, for Sandbox, its own base URL), so every call here takes a Channel."""

import logging
import time
from typing import Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.channels import Channel

logger = logging.getLogger("faq-bot")

_MAX_RETRIES_ON_RATE_LIMIT = 1
_DEFAULT_RETRY_DELAY_SECONDS = 2
_MAX_RETRY_DELAY_SECONDS = 5


def send_text_message(channel: Channel, to: str, body: str) -> None:
    """Send a plain-text WhatsApp message to `to`, from `channel`'s number."""
    _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "text",
            "text": {"body": body},
        },
    )


def send_template_message(channel: Channel, to: str, name: str, language: str, parameters: Sequence[str]) -> None:
    """An approved message template - the only kind WhatsApp delivers outside the 24 h
    after `to` last wrote to this number. `parameters` fill the body's {{1}}, {{2}}...
    in order (single-line text: WhatsApp refuses line breaks and tabs in them)."""
    _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": name,
                "language": {"code": language},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in parameters]}],
            },
        },
    )


def send_button_message(channel: Channel, to: str, body: str, buttons: Sequence[Tuple[str, str]]) -> None:
    """`buttons` is (id, title) pairs - WhatsApp caps titles at 20 chars, max 3 buttons.
    The id comes back in the webhook when tapped (message.interactive.button_reply.id)."""
    _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": bid, "title": title}}
                        for bid, title in buttons
                    ]
                },
            },
        },
    )


def mark_as_read(channel: Channel, message_id: str) -> None:
    """Show the double blue check to the user (purely cosmetic, safe to ignore failures)."""
    _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        },
    )


async def download_media(channel: Channel, media: dict) -> Optional[Tuple[bytes, str]]:
    """A received image's bytes and MIME type, or None if it can't be fetched (the
    Sandbox doesn't serve media). `media` is the webhook's image object: its link -
    or the one looked up by media id - points at Meta's CDN and is fetched through
    360dialog's host with the channel's key. The link is only valid for 5 minutes."""
    headers = {"D360-API-KEY": channel.api_key}
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            url, mime_type = media.get("url"), media.get("mime_type")
            if not url:
                info = await client.get(f"{channel.api_base_url}/{media['id']}", headers=headers)
                info.raise_for_status()
                found = info.json()
                url, mime_type = found["url"], found.get("mime_type") or mime_type
            cdn, host = urlsplit(url), urlsplit(channel.api_base_url)
            response = await client.get(urlunsplit((host.scheme, host.netloc, cdn.path, cdn.query, "")), headers=headers)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:  # the URL carries a temporary download token - not logged
        logger.warning("[%s] media %s not downloaded: 360dialog answered %s",
                       channel.id, media.get("id"), exc.response.status_code)
        return None
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("[%s] media %s not downloaded: %s", channel.id, media.get("id"), type(exc).__name__)
        return None
    return response.content, mime_type or response.headers.get("content-type", "image/jpeg")


def _post(channel: Channel, payload: dict, _attempt: int = 0) -> None:
    url = f"{channel.api_base_url}/messages"
    headers = {"D360-API-KEY": channel.api_key, "Content-Type": "application/json"}
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        # 429s are common on brand-new numbers without throughput history yet - worth one retry
        if exc.response.status_code == 429 and _attempt < _MAX_RETRIES_ON_RATE_LIMIT:
            delay = _retry_delay_seconds(exc.response)
            logger.warning(
                "[%s] 360dialog rate limit (429) - retrying in %.1fs", channel.id, delay
            )
            time.sleep(delay)
            _post(channel, payload, _attempt=_attempt + 1)
            return
        logger.error(
            "[%s] 360dialog API error %s: %s", channel.id, exc.response.status_code, exc.response.text
        )
    except httpx.HTTPError as exc:
        logger.error("[%s] 360dialog API request failed: %s", channel.id, exc)


def _retry_delay_seconds(response: httpx.Response) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), _MAX_RETRY_DELAY_SECONDS)
        except ValueError:
            pass
    return _DEFAULT_RETRY_DELAY_SECONDS
