"""A WhatsApp number the bot answers through the client's Odoo - the older number, connected
to Odoo's own WhatsApp app (straight to Meta, no 360dialog). Its connection stays as it
is: Odoo keeps receiving and sending, and staff keep chatting from Odoo's WhatsApp window.
The bot works inside it, the way it works with the WhatsApp Business App on the number on
360dialog (coexistence):

- every few seconds (ODOO_POLL_SECONDS) it reads the number's new incoming WhatsApp messages
  in Odoo (whatsapp.message, with their text and photos) and handles each as a message from
  the customer (app/main.py _handle_customer_message);
- its replies are posted into the customer's WhatsApp chat in Odoo, and Odoo sends them -
  staff see the whole conversation, the bot's replies included, in the same window;
- an outgoing message in that number that the bot didn't post is staff writing from Odoo:
  handled like a message staff send from the WhatsApp Business App (app/main.py
  _handle_agent_echo) - the bot pauses for that customer, reads the price they give, and
  "/bot" hands the chat back.

A customer the bot hasn't served yet and staff have written to in the last
ODOO_STAFF_CHAT_DAYS is staff's: the bot stays out of conversations staff already have.
Nothing older than when the bot started reading the number is handled.

Through Odoo's external API (app/odoo.py), as the API key's user: its replies show under
that user in Odoo. On Odoo's 24 hours rule: Odoo refuses free text once 24 h have passed
since the customer's last message - the bot only replies to what they just wrote."""

import asyncio
import base64
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from app import odoo, store
from app.background import run_alongside
from app.channels import Channel, all_channels
from app.config import settings

logger = logging.getLogger("faq-bot")

_BATCH = 50  # messages read per poll and direction
_ERROR_LOG_EVERY_SECONDS = 300  # an unreachable Odoo is logged once in a while, not every poll
_chats: Dict[Tuple[str, str], int] = {}  # (channel id, customer digits) -> the customer's WhatsApp chat in Odoo
_last_error_logged = 0.0

MessageHandler = Callable[[Channel, dict, Optional[str]], Awaitable[None]]
EchoHandler = Callable[[Channel, dict], Awaitable[None]]


def odoo_channels() -> List[Channel]:
    """The numbers the bot answers through Odoo (channels.json "provider": "odoo", "enabled": true)."""
    return [c for c in all_channels() if c.provider == "odoo" and c.enabled]


def digits(phone: Optional[str]) -> str:
    return re.sub(r"\D", "", phone or "")


def text_of(body: Optional[str]) -> str:
    """A message's text from Odoo's HTML: line breaks kept, a link as its text, bold as
    WhatsApp writes it (*bold*)."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", body or "")
    text = re.sub(r"(?i)</p>\s*<p[^>]*>", "\n", text)
    text = re.sub(r"(?i)<(?:b|strong)(?:\s[^>]*)?>|</(?:b|strong)>", "*", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


# WhatsApp's *bold* as WhatsApp reads it: asterisks against the text, not inside a word ("3*2,5" isn't bold)
_BOLD_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![\w*])")


def html_of(text: str) -> str:
    """The bot's reply as the HTML Odoo posts: its line breaks kept, and *bold* as HTML bold.
    Odoo's WhatsApp window shows text as typed - "*Lavado Premium*" with its asterisks, never
    bold (the client, 2026-12-09) - while <b> it shows bold; and Odoo turns <b> back into
    *bold* in the WhatsApp message it sends (odoo.tools.html2plaintext), which the customer's
    WhatsApp shows bold."""
    return _BOLD_RE.sub(r"<b>\1</b>", html.escape(text)).replace("\n", "<br/>")


def _utc(value: Optional[str]) -> Optional[float]:
    try:
        return datetime.strptime(value or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _key(channel: Channel, direction: str) -> str:
    return f"odoo_channel:{channel.id}:{direction}"


# ---- the bot's replies -------------------------------------------------------------------

def post_text(channel: Channel, to: str, body: str) -> Optional[str]:
    """Post the bot's reply into the customer's WhatsApp chat in Odoo, which sends it. An id
    for it ("odoo-mail-<id>"), None if Odoo refused it (no such chat, the 24 h passed...)."""
    customer = digits(to)
    try:
        chat = _chat_id(channel, customer)
        if chat is None:
            logger.error("[%s] no WhatsApp chat with %s in Odoo - reply not sent", channel.id, customer)
            return None
        posted = odoo._ids(odoo.call_sync("discuss.channel", "message_post", ids=[chat], body=html_of(body),
                                          body_is_html=True, message_type="whatsapp_message",
                                          subtype_xmlid="mail.mt_comment"))
    except odoo.OdooError as exc:
        logger.error("[%s] reply to %s not posted in Odoo: %s", channel.id, customer, exc)
        return None
    if not posted:
        logger.error("[%s] reply to %s: Odoo gave no message id", channel.id, customer)
        return None
    store.remember_own(f"mail:{posted[0]}")  # its outgoing copy isn't staff writing
    return f"odoo-mail-{posted[0]}"


def _chat_id(channel: Channel, customer: str) -> Optional[int]:
    if (channel.id, customer) not in _chats:
        found = odoo.call_sync("discuss.channel", "search_read",
                               domain=[["channel_type", "=", "whatsapp"], ["wa_account_id", "=", channel.odoo_account_id],
                                       ["whatsapp_number", "=", customer]],
                               fields=["id"], order="id desc", limit=1) or []
        if not found:
            return None
        _chats[(channel.id, customer)] = found[0]["id"]
    return _chats[(channel.id, customer)]


async def download(media: dict) -> Optional[Tuple[bytes, str]]:
    """A customer's photo (an Odoo attachment, media id "odoo:<id>") - its bytes and type."""
    try:
        attachment = int(str(media.get("id", "")).split(":", 1)[1])
        rows = await odoo.call("ir.attachment", "read", ids=[attachment], fields=["datas", "mimetype"])
    except (IndexError, ValueError):
        return None
    except odoo.OdooError as exc:
        logger.warning("photo %s not read from Odoo: %s", media.get("id"), exc)
        return None
    if not rows or not rows[0].get("datas"):
        return None
    return base64.b64decode(rows[0]["datas"]), rows[0].get("mimetype") or media.get("mime_type") or "image/jpeg"


# ---- reading the number --------------------------------------------------------------------

async def run(handle_message: MessageHandler, handle_echo: EchoHandler) -> None:
    """Read the Odoo numbers for as long as the bot runs."""
    global _last_error_logged
    channels = odoo_channels()
    if not channels:
        return
    if not odoo.is_configured():
        logger.error("Odoo number(s) %s configured, but ODOO_URL / ODOO_API_KEY aren't set - not read",
                     ", ".join(c.id for c in channels))
        return
    logger.info("Answering through Odoo: %s (every %.0f s)", ", ".join(f"{c.label} ({c.id})" for c in channels),
                settings.odoo_poll_seconds)
    while True:
        for channel in channels:
            try:
                await poll_once(channel, handle_message, handle_echo)
            except odoo.OdooError as exc:
                if time.time() - _last_error_logged > _ERROR_LOG_EVERY_SECONDS:
                    _last_error_logged = time.time()
                    logger.error("[%s] Odoo number not read: %s", channel.id, exc)
            except Exception:  # noqa: BLE001 - one bad poll mustn't stop the bot reading the number
                logger.exception("[%s] reading the Odoo number failed", channel.id)
        await asyncio.sleep(settings.odoo_poll_seconds)


async def poll_once(channel: Channel, handle_message: MessageHandler, handle_echo: EchoHandler) -> None:
    """One read of the number: what customers wrote since the last one, then what staff sent."""
    await _start_from_now(channel)
    await _incoming(channel, handle_message)
    await _outgoing(channel, handle_echo)


async def _start_from_now(channel: Channel) -> None:
    """The first time the number is read, what's already in Odoo isn't answered."""
    for direction in ("inbound", "outbound"):
        if store.get_state(_key(channel, direction)) is None:
            latest = await odoo.search_read("whatsapp.message", [["wa_account_id", "=", channel.odoo_account_id],
                                                                 ["message_type", "=", direction]],
                                            ["id"], limit=1, order="id desc")
            store.set_state(_key(channel, direction), str(latest[0]["id"] if latest else 0))


async def _new(channel: Channel, direction: str, fields: List[str]) -> List[dict]:
    last = int(store.get_state(_key(channel, direction)) or 0)
    return await odoo.search_read("whatsapp.message", [["wa_account_id", "=", channel.odoo_account_id],
                                                       ["message_type", "=", direction], ["id", ">", last]],
                                  fields, limit=_BATCH, order="id asc")


async def _incoming(channel: Channel, handle_message: MessageHandler) -> None:
    rows = await _new(channel, "inbound", ["id", "mobile_number", "mail_message_id", "create_date"])
    if not rows:
        return
    mail_ids = [row["mail_message_id"][0] for row in rows if row.get("mail_message_id")]
    mails = {m["id"]: m for m in await odoo.call("mail.message", "read", ids=mail_ids,
                                                 fields=["body", "attachment_ids", "res_id", "author_id"]) or []}
    attachment_ids = [a for m in mails.values() for a in m.get("attachment_ids") or []]
    attachments = {a["id"]: a for a in (await odoo.call("ir.attachment", "read", ids=attachment_ids,
                                                        fields=["mimetype", "name"]) or [] if attachment_ids else [])}
    for row in rows:
        store.set_state(_key(channel, "inbound"), str(row["id"]))  # read once, whatever happens next
        customer = digits(row.get("mobile_number"))
        mail = mails.get(row["mail_message_id"][0]) if row.get("mail_message_id") else None
        if not customer or mail is None:
            continue
        if mail.get("res_id"):
            _chats[(channel.id, customer)] = mail["res_id"]
        if await _staff_chat(channel, customer, row["mobile_number"]):
            logger.info("[%s] %s is in a chat staff have - left to them", channel.id, customer)
            continue
        name = (mail.get("author_id") or [None, None])[1]
        for message in _messages(row, customer, mail, attachments):
            run_alongside(handle_message(channel, message, name))  # in order, like webhook deliveries


def _messages(row: dict, customer: str, mail: dict, attachments: Dict[int, dict]) -> List[dict]:
    """The Odoo message as the WhatsApp messages the bot handles: its text, and each photo,
    video, audio or file (its text as the first one's caption)."""
    text = text_of(mail.get("body"))
    base = {"from": customer, "timestamp": str(_utc(row.get("create_date")) or time.time())}
    found = []
    for index, attachment in enumerate(mail.get("attachment_ids") or []):
        mime = (attachments.get(attachment) or {}).get("mimetype") or "application/octet-stream"
        kind = next((k for k in ("image", "video", "audio") if mime.startswith(k + "/")), "document")
        media = {"id": f"odoo:{attachment}", "mime_type": mime}
        if kind == "document":  # its name says whether it's a CV (app/jobs.py)
            media["filename"] = (attachments.get(attachment) or {}).get("name") or ""
        if text and index == 0:
            media["caption"] = text
        found.append({**base, "id": f"odoo-{row['id']}-{attachment}", "type": kind, kind: media})
    if not found and text:
        found.append({**base, "id": f"odoo-{row['id']}", "type": "text", "text": {"body": text}})
    return found


async def _staff_chat(channel: Channel, customer: str, mobile_number: str) -> bool:
    """A customer the bot hasn't served yet, whom staff wrote to in the last ODOO_STAFF_CHAT_DAYS:
    their conversation is staff's (the number was theirs alone until the bot came in)."""
    data = store.load_conversation(customer) or {}
    if data.get("last_reply") or data.get("requests") or settings.odoo_staff_chat_days <= 0:
        return False
    since = (datetime.now(timezone.utc) - timedelta(days=settings.odoo_staff_chat_days)).strftime("%Y-%m-%d %H:%M:%S")
    return bool(await odoo.call("whatsapp.message", "search_count",
                                domain=[["wa_account_id", "=", channel.odoo_account_id], ["message_type", "=", "outbound"],
                                        ["mobile_number", "=", mobile_number], ["create_date", ">=", since]]))


async def _outgoing(channel: Channel, handle_echo: EchoHandler) -> None:
    rows = await _new(channel, "outbound", ["id", "mobile_number", "mail_message_id", "body", "state"])
    for row in rows:
        store.set_state(_key(channel, "outbound"), str(row["id"]))
        mail = row["mail_message_id"][0] if row.get("mail_message_id") else None
        if mail and store.is_own(f"mail:{mail}"):
            if row.get("state") in ("error", "bounced"):
                logger.error("[%s] the bot's reply to %s wasn't delivered (Odoo: %s)", channel.id,
                             digits(row.get("mobile_number")), row["state"])
            continue
        customer = digits(row.get("mobile_number"))
        if customer:
            # staff wrote from Odoo: what a message from the WhatsApp Business App is on 360dialog
            await handle_echo(channel, {"message_echoes": [{"to": customer, "type": "text",
                                                            "text": {"body": text_of(row.get("body"))}}]})
