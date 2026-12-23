"""Thin wrapper around 360dialog's Cloud-API-compatible send and media endpoints.
Every WhatsApp number is a separate channel with its own D360-API-KEY
(and, for Sandbox, its own base URL), so every call here takes a Channel. A number
answered through Odoo (provider "odoo") goes through app/odoo_channel.py instead."""

import asyncio
import logging
import time
from typing import Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx

from app import alerts, odoo_channel
from app.channels import Channel, all_channels, media_channel

logger = logging.getLogger("faq-bot")

_MAX_RETRIES_ON_RATE_LIMIT = 1
_GATEWAY_LOST = (502, 504)  # 360dialog's gateway lost Meta's answer (bad gateway, timed out): the message may have gone out
_DEFAULT_RETRY_DELAY_SECONDS = 2
_MAX_RETRY_DELAY_SECONDS = 5
# what WhatsApp answers when the number itself can't send - not one message's problem: an alert (app/alerts.py)
_NUMBER_DOWN_CODES = {131031: "la cuenta de WhatsApp está bloqueada",
                      133010: "el número no está registrado en WhatsApp (¿se ha desconectado?)",
                      131042: "hay un problema con el pago de WhatsApp",
                      368: "WhatsApp lo ha bloqueado por sus normas"}


_HEALTH_EVERY_SECONDS = 1800
_HEALTH_TIMEOUT = 20


def number_down(code: object) -> Optional[str]:
    """What's wrong with the number itself, if WhatsApp's error `code` says so (in Spanish, for the alert)."""
    return _NUMBER_DOWN_CODES.get(code) if isinstance(code, int) else None


async def watch_health() -> None:
    """Every half hour, WhatsApp's word on whether each 360dialog number can send (its health status): one that can't is an alert
    even when the bot has nothing to send through it - a number cut off gets no messages, and the bot sends nothing."""
    while True:
        for channel in all_channels():
            if channel.enabled and channel.provider != "odoo" and not channel.is_sandbox:
                await check_health(channel)
        await asyncio.sleep(_HEALTH_EVERY_SECONDS)


async def check_health(channel: Channel) -> None:
    try:
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT) as client:
            response = await client.get(f"{channel.api_base_url}/health_status", headers={"D360-API-KEY": channel.api_key})
    except httpx.HTTPError as exc:
        logger.warning("[%s] WhatsApp's health status of the number not read: %s", channel.id, exc)
        return
    if response.status_code in (401, 403):
        _alert_if_number_down(channel, response)
        return
    try:
        health = response.json().get("health_status") if response.status_code == 200 else None
    except (ValueError, AttributeError):
        health = None
    if not isinstance(health, dict):
        logger.warning("[%s] WhatsApp's health status of the number not read: %s %s", channel.id, response.status_code, response.text[:200])
        return
    entities = [e for e in health.get("entities") or [] if isinstance(e, dict) and e.get("entity_type") != "MESSAGE_TEMPLATE"]
    blocked = [e for e in entities if e.get("can_send_message") == "BLOCKED"] or (
        [health] if health.get("can_send_message") == "BLOCKED" and not entities else [])
    if blocked:
        why = "; ".join(str(error.get("error_description") or error.get("error_code"))
                        for entity in blocked for error in entity.get("errors") or [] if isinstance(error, dict))
        alerts.report(f"health:{channel.id}", f"El número {channel.label} no puede enviar mensajes: WhatsApp lo tiene bloqueado",
                      why or response.text)
        return
    for entity in entities:
        if entity.get("can_send_message") == "LIMITED":
            logger.warning("[%s] WhatsApp limits the number (%s): %s", channel.id, entity.get("entity_type"),
                           "; ".join(map(str, entity.get("additional_info") or [])))
    alerts.clear(f"health:{channel.id}")


def send_text_message(channel: Channel, to: str, body: str) -> Optional[str]:
    """Send a plain-text WhatsApp message to `to`, from `channel`'s number - its message id
    (its delivery comes back as a status with that id), None if it wasn't accepted, "" if
    we weren't told: it may have gone out."""
    if channel.provider == "odoo":
        return odoo_channel.post_text(channel, to, body)
    return _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "text",
            "text": {"body": body},
        },
    )


def send_template_message(channel: Channel, to: str, name: str, language: str, parameters: Sequence[str],
                          header_image_id: Optional[str] = None) -> Optional[bool]:
    """An approved message template - the only kind WhatsApp delivers outside the 24 h
    after `to` last wrote to this number. `parameters` fill the body's {{1}}, {{2}}...
    in order (single-line text: WhatsApp refuses line breaks and tabs in them);
    `header_image_id` is the uploaded image (upload_media) of a template with an image
    header. True once 360dialog took it, False if it refused it (e.g. a template not
    approved yet), None if it got it and didn't answer: it may have gone - not to be
    sent again (as app/odoo_channel.py send_template tells it)."""
    if channel.provider == "odoo":
        logger.error("[%s] template %s not sent: the number in Odoo sends its own (app/odoo_channel.py send_template)", channel.id, name)
        return False
    components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in parameters]}]
    if header_image_id:
        components.insert(0, {"type": "header", "parameters": [{"type": "image", "image": {"id": header_image_id}}]})
    posted = _post(
        channel,
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {"name": name, "language": {"code": language}, "components": components},
        },
    )
    return None if posted == "" else posted is not None


# what WhatsApp takes as an image to send: JPEG or PNG, up to 5 MB (360dialog's media docs)
UPLOADABLE_IMAGE_TYPES = {"image/jpeg", "image/png"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


async def upload_media(channel: Channel, data: bytes, mime_type: str) -> Optional[str]:
    if channel.provider == "odoo":
        return None
    """Upload an image so a message can carry it (a template's image header): its media
    id, or None if 360dialog refused it. Kept by WhatsApp 30 days after last use."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{channel.api_base_url}/media", headers={"D360-API-KEY": channel.api_key},
                data={"messaging_product": "whatsapp"},
                files={"file": ("foto." + mime_type.split("/")[-1], data, mime_type)})
            response.raise_for_status()
            return response.json()["id"]
    except httpx.HTTPStatusError as exc:
        logger.warning("[%s] photo not uploaded: 360dialog answered %s %s",
                       channel.id, exc.response.status_code, exc.response.text[:200])
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("[%s] photo not uploaded: %s", channel.id, type(exc).__name__)
    return None


def send_button_message(channel: Channel, to: str, body: str, buttons: Sequence[Tuple[str, str]]) -> Optional[str]:
    """`buttons` is (id, title) pairs - WhatsApp caps titles at 20 chars, max 3 buttons.
    The id comes back in the webhook when tapped (message.interactive.button_reply.id).
    What it gives, as send_text_message: the message id, None if it wasn't accepted, "" if we weren't told."""
    if channel.provider == "odoo":  # buttons aren't sent through Odoo: the text alone
        return odoo_channel.post_text(channel, to, body)
    return _post(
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
    if channel.provider == "odoo":
        return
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
    if str(media.get("id", "")).startswith("odoo:"):
        return await odoo_channel.download(media)  # a photo sent to the number in Odoo: one of its attachments
    channel = media_channel(channel, media)
    if channel.provider == "odoo":
        return None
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


def _post(channel: Channel, payload: dict, _attempt: int = 0) -> Optional[str]:
    """Send it; the message id if 360dialog accepted it ("sent" if it gave none), None if
    not (WhatsApp may still fail to deliver it - that comes back later as a status, see
    app/main.py _log_failed_deliveries), "" if it got the message and didn't answer - nor
    did its gateway get Meta's answer (502, 504): it may have gone out, and isn't sent twice."""
    url = f"{channel.api_base_url}/messages"
    headers = {"D360-API-KEY": channel.api_key, "Content-Type": "application/json"}
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        alerts.clear(f"number:{channel.id}")
        try:
            return (response.json().get("messages") or [{}])[0].get("id") or "sent"
        except (ValueError, AttributeError, IndexError):
            return "sent"
    except httpx.HTTPStatusError as exc:
        # 429s are common on brand-new numbers without throughput history yet - worth one retry
        if exc.response.status_code == 429 and _attempt < _MAX_RETRIES_ON_RATE_LIMIT:
            delay = _retry_delay_seconds(exc.response)
            logger.warning(
                "[%s] 360dialog rate limit (429) - retrying in %.1fs", channel.id, delay
            )
            time.sleep(delay)
            return _post(channel, payload, _attempt=_attempt + 1)
        logger.error(
            "[%s] 360dialog API error %s: %s", channel.id, exc.response.status_code, exc.response.text
        )
        if exc.response.status_code in _GATEWAY_LOST:
            return ""
        _alert_if_number_down(channel, exc.response)
    except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
        logger.error("[%s] 360dialog didn't answer - the message may have gone out: %s", channel.id, type(exc).__name__)
        return ""
    except httpx.HTTPError as exc:
        logger.error("[%s] 360dialog API request failed: %s", channel.id, exc)
    return None


def _alert_if_number_down(channel: Channel, response: httpx.Response) -> None:
    """360dialog refuses the number's key - revoked, or the number disconnected -, or WhatsApp says the number can't send."""
    try:
        code = (response.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        code = None
    if response.status_code in (401, 403):
        why = "360dialog no acepta su clave (el número se ha desconectado o la clave ha caducado)"
    elif code in _NUMBER_DOWN_CODES:
        why = _NUMBER_DOWN_CODES[code]
    else:
        return
    alerts.report(f"number:{channel.id}", f"El número {channel.label} no puede enviar mensajes: {why}", response.text)


def _retry_delay_seconds(response: httpx.Response) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), _MAX_RETRY_DELAY_SECONDS)
        except ValueError:
            pass
    return _DEFAULT_RETRY_DELAY_SECONDS
