import logging
from typing import Optional

from fastapi import FastAPI, HTTPException, Request

from app import ai_match
from app.channels import Channel, get_channel
from app.config import settings
from app.faq import (
    CLARIFY_SERVICE_MESSAGE,
    FALLBACK_MESSAGE,
    find_entry,
    get_candidates,
    get_entry_by_id,
    is_greeting_like,
)
from app.intake import (
    INTAKE_RECEIVED_MESSAGE,
    build_greeting,
    build_intake_question,
    clear_awaiting_intake,
    detect_items,
    is_awaiting_intake,
    item_topic,
    looks_like_order_intent,
    set_awaiting_intake,
)
from app.state import is_bot_paused, mark_human_active, resume_bot
from app.topic import (
    clear_pending_question,
    detect_topic_mention,
    get_pending_question,
    get_topic,
    set_pending_question,
    set_topic,
)
from app.whatsapp import mark_as_read, send_button_message, send_text_message

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("faq-bot")

app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)")

# dedup for retried webhook deliveries
_seen_message_ids: set[str] = set()

_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "menu", "start", "hola", "buenas",
    "buenos dias", "buenos días", "buenas tardes", "buenas noches",
    "buen dia", "buen día",
}

_NON_TEXT_MESSAGE = "Disculpa, ¿me lo puedes escribir? Así lo anoto bien."

_HUMAN_HANDOFF_BUTTON_ID = "talk_to_human"
_HUMAN_HANDOFF_BUTTON_TITLE = "Hablar con alguien"  # 20-char WhatsApp limit
_HUMAN_HANDOFF_CONFIRMATION = (
    "\U0001F64B ¡Perfecto! Le hemos avisado a nuestro equipo, en breve te "
    "responderá una persona."
)

# a human agent can type this in the Business App to hand back to the bot early
_RESUME_BOT_KEYWORD = "/bot"


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/webhook/{channel_id}")
async def receive_webhook(channel_id: str, request: Request) -> dict:
    """One route per WhatsApp number - channel_id maps to channels.json."""
    channel = get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404)

    if settings.webhook_shared_secret:
        provided = request.headers.get("x-webhook-secret")
        if provided != settings.webhook_shared_secret:
            raise HTTPException(status_code=401)

    payload = await request.json()

    if payload.get("event") == "history":
        logger.info("[%s] history sync chunk received (ignored)", channel.id)
        return {"status": "ignored"}

    try:
        change = payload["entry"][0]["changes"][0]
    except (KeyError, IndexError, TypeError):
        logger.info("[%s] webhook payload had nothing actionable: %s", channel.id, payload)
        return {"status": "ignored"}

    field = change.get("field")
    value = change.get("value", {})

    if field == "smb_message_echoes":
        _handle_agent_echo(channel, value)
        return {"status": "handled"}

    if field == "messages":
        messages = value.get("messages")
        if not messages:
            return {"status": "ignored"}
        await _handle_customer_message(channel, messages[0])
        return {"status": "handled"}

    logger.info("[%s] unhandled webhook field %r: %s", channel.id, field, payload)
    return {"status": "ignored"}


def _handle_agent_echo(channel: Channel, value: dict) -> None:
    """Human sent this from the WhatsApp Business App - pause the bot for
    that contact, or resume immediately if they typed the resume keyword."""
    for echo in value.get("message_echoes", []):
        contact = echo.get("to")
        if not contact:
            continue

        text_body = echo.get("text", {}).get("body", "") if echo.get("type") == "text" else ""

        if _RESUME_BOT_KEYWORD in text_body.lower():
            resume_bot(channel.id, contact)
            logger.info("[%s] human typed %r to %s - resuming bot immediately",
                        channel.id, _RESUME_BOT_KEYWORD, contact)
            continue

        mark_human_active(channel.id, contact)
        logger.info("[%s] human agent messaged %s directly - pausing bot for %.0f min",
                    channel.id, contact, settings.human_pause_minutes)


def _send_reply(channel: Channel, to: str, body: str) -> None:
    """Plain text unless ENABLE_BUTTONS is on (off by default)."""
    if settings.enable_buttons:
        send_button_message(channel, to, body, [(_HUMAN_HANDOFF_BUTTON_ID, _HUMAN_HANDOFF_BUTTON_TITLE)])
    else:
        send_text_message(channel, to, body)


async def _ai_fallback_entry(text: str, topic: Optional[str], strict: bool) -> Optional[dict]:
    """OpenAI fallback when local matching finds nothing. No-op without an
    API key. strict=True stays within `topic` only; otherwise tries `topic`
    first (faster) then the full catalog."""
    if not ai_match.is_configured():
        return None

    if strict:
        picked_id = await ai_match.ai_select_entry_id(text, get_candidates(topic), current_topic=topic)
        return get_entry_by_id(picked_id) if picked_id else None

    if topic:
        picked_id = await ai_match.ai_select_entry_id(text, get_candidates(topic), current_topic=topic)
        if picked_id:
            return get_entry_by_id(picked_id)

    picked_id = await ai_match.ai_select_entry_id(text, get_candidates(None), current_topic=topic)
    return get_entry_by_id(picked_id) if picked_id else None


async def _handle_customer_message(channel: Channel, message: dict) -> None:
    message_id = message["id"]
    if message_id in _seen_message_ids:
        return
    _seen_message_ids.add(message_id)

    sender = message["from"]

    if is_bot_paused(channel.id, sender):
        logger.info("[%s] bot paused for %s (human recently active) - skipping auto-reply",
                    channel.id, sender)
        return

    if message.get("type") == "interactive":
        _handle_interactive_reply(channel, sender, message)
        return

    # a photo/file always counts as answering a pending intake question
    awaiting_intake = is_awaiting_intake(channel.id, sender)
    if awaiting_intake and message.get("type") != "text":
        clear_awaiting_intake(channel.id, sender)
        logger.info("[%s] %s sent a photo/file for the intake question", channel.id, sender)
        _send_reply(channel, sender, INTAKE_RECEIVED_MESSAGE)
        return

    if message.get("type") != "text":
        _send_reply(channel, sender, _NON_TEXT_MESSAGE)
        return

    text = message["text"]["body"].strip()
    logger.info("[%s] message from %s: %s", channel.id, sender, text)

    # a text reply without "?" also counts as answering the intake question;
    # with "?" it's a new question instead, so fall through to normal handling
    if awaiting_intake:
        clear_awaiting_intake(channel.id, sender)
        if "?" not in text:
            if channel.send_read_receipts:
                mark_as_read(channel, message_id)
            logger.info("[%s] %s replied with intake details: %s", channel.id, sender, text)
            _send_reply(channel, sender, INTAKE_RECEIVED_MESSAGE)
            return

    if channel.send_read_receipts:
        mark_as_read(channel, message_id)

    if is_greeting_like(text, _GREETING_TRIGGERS):
        _send_reply(channel, sender, build_greeting())
        return

    # resolve a pending "which service do you mean?" clarification
    pending_question = get_pending_question(channel.id, sender)
    if pending_question:
        clarified_topic = detect_topic_mention(text)
        clear_pending_question(channel.id, sender)
        if clarified_topic:
            set_topic(channel.id, sender, clarified_topic)
            entry, _ = find_entry(pending_question, topic=clarified_topic, allow_fallback=False)
            if entry is None:
                entry = await _ai_fallback_entry(pending_question, clarified_topic, strict=True)
            _send_reply(channel, sender, entry["answer"] if entry else FALLBACK_MESSAGE)
            return
        # no service named - treat as a fresh message

    # bare "I want to clean X" with no specific question - ask what's needed
    items = detect_items(text)
    if items and looks_like_order_intent(text):
        primary_topic = item_topic(items[0])
        if primary_topic:
            set_topic(channel.id, sender, primary_topic)
        set_awaiting_intake(channel.id, sender)
        _send_reply(channel, sender, build_intake_question(items))
        return

    mentioned_topic = detect_topic_mention(text)
    if mentioned_topic:
        set_topic(channel.id, sender, mentioned_topic)

    current_topic = get_topic(channel.id, sender)

    entry, _score = find_entry(text, topic=current_topic)

    if entry is None:
        entry = await _ai_fallback_entry(text, current_topic, strict=False)

    # ambiguous match from a different topic than expected - ask, don't guess
    if entry and entry.get("ambiguous") and entry["topic"] != current_topic:
        set_pending_question(channel.id, sender, text)
        _send_reply(channel, sender, CLARIFY_SERVICE_MESSAGE)
        return

    if entry:
        if entry["topic"] != current_topic:
            set_topic(channel.id, sender, entry["topic"])
        _send_reply(channel, sender, entry["answer"])
    else:
        _send_reply(channel, sender, FALLBACK_MESSAGE)


def _handle_interactive_reply(channel: Channel, sender: str, message: dict) -> None:
    interactive = message.get("interactive", {})
    if interactive.get("type") == "button_reply":
        button_id = interactive.get("button_reply", {}).get("id")

        if button_id == _HUMAN_HANDOFF_BUTTON_ID:
            mark_human_active(channel.id, sender)
            send_text_message(channel, sender, _HUMAN_HANDOFF_CONFIRMATION)
            logger.info("[%s] %s tapped 'talk to a human' - pausing bot for %.0f min",
                        channel.id, sender, settings.human_pause_minutes)
            return

    logger.info("[%s] unhandled interactive reply from %s: %s", channel.id, sender, message)
