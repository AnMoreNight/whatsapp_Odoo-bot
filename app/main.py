import asyncio
import copy
import json
import logging
import re
import time
import unicodedata
from typing import Dict, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from app import ai_match, conversation as conversations, quote, services, staff
from app.channels import Channel, get_channel
from app.config import settings
from app.conversation import Conversation
from app.faq import (
    CLARIFY_SERVICE_MESSAGE,
    FALLBACK_MESSAGE,
    find_entry,
    get_candidates,
    get_entry_by_id,
    is_acknowledgement,
    is_greeting_like,
)
from app.intake import (
    INTAKE_RECEIVED_AFTER_PHOTO,
    INTAKE_RECEIVED_MESSAGE,
    ITEM_QUESTION,
    WAITING_PHOTO,
    Extraction,
    apply_extraction,
    answers_yes_no,
    apply_photo_readings,
    asks_for_quote,
    describe_for_ai,
    extraction_from_ai,
    greeting_opener,
    looks_like_order_intent,
    next_question,
    photo_reading_from_ai,
    read_locally,
    record_asked,
    resume_text,
)
from app.store import first_time_seen
from app.topic import detect_topic_mention
from app.whatsapp import download_media, mark_as_read, send_button_message, send_text_message

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("faq-bot")

app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)")

# faq_data/general.json's topic - questions that apply to every service (IVA, travel fee...)
_GENERAL_TOPIC = "general"

_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "menu", "start", "hola", "buenas",
    "buenos dias", "buenos días", "buenas tardes", "buenas noches",
    "buen dia", "buen día",
}
# a first message that opens with one of these gets greeted back
_GREETING_PREFIXES = {"hola", "buenas", "buenos dias", "buenas tardes", "buenas noches", "buen dia"}

# a reply within a minute of our question is part of the customer's own burst of messages
_REPEAT_AFTER_SECONDS = 60

# How a reply opens depends on what the customer just did - staff don't react to
# every message, and never with "¡Perfecto!" (the client: "se usa mucho la palabra
# perfecto, no poner eso, que sea más natural"). A plain answer to our question gets
# no opener: the next question is the reply (see _opener and _ask_next).
_REQUEST_OPENER = "¡Claro!"         # they asked for something: what to clean, a price
_ITEM_ANSWER_OPENER = "Muy bien."   # they said what to clean when we asked
_PROBLEM_OPENER = "Entendido."      # they described a pest problem (chinches) - not "¡Claro!" or "Muy bien."
_THANKS_OPENER = "¡Gracias!"        # they sent a photo or their location
_NOTED_OPENER = "De acuerdo."       # they told us something else - we still need the same answer

_NON_TEXT_MESSAGE = "Disculpe, ¿me lo podría escribir? Así lo anoto bien."  # "usted", like every other line

_PHOTO_TYPES = {"image", "video", "document"}
# a reaction or sticker is an acknowledgement - nothing to answer
_SILENT_TYPES = {"reaction", "sticker"}

# each customer's messages are handled one at a time, in order - otherwise a
# photo sent while a text is still being read by the AI races ahead of it.
# Keyed by phone alone: both business numbers share one customer record.
_customer_locks: Dict[str, asyncio.Lock] = {}

_HUMAN_HANDOFF_BUTTON_ID = "talk_to_human"
_HUMAN_HANDOFF_BUTTON_TITLE = "Hablar con alguien"  # 20-char WhatsApp limit
_HUMAN_HANDOFF_CONFIRMATION = (
    "De acuerdo, le hemos avisado a nuestro equipo. En breve le responderá una persona."
)

# a human agent can type this in the Business App to hand back to the bot - after
# they've replied by hand, or once they're done with a request (price, appointment)
_RESUME_BOT_KEYWORD = "/bot"


def _lock(phone: str) -> asyncio.Lock:
    return _customer_locks.setdefault(phone, asyncio.Lock())


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/webhook/{channel_id}")
async def receive_webhook(channel_id: str, request: Request, background: BackgroundTasks) -> dict:
    """One route per WhatsApp number - channel_id maps to channels.json. Answered at
    once, handled right after: WhatsApp re-sends a webhook it doesn't get an answer
    to within a few seconds, and the AI reading a message or photo takes longer
    (re-sent ones would still be dropped by message id, but replies came late)."""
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
        background.add_task(_handle_agent_echo, channel, value)
        return {"status": "accepted"}

    if field == "messages":
        _log_failed_deliveries(channel, value.get("statuses") or [])
        messages = value.get("messages")
        if not messages:
            return {"status": "ignored"}
        contacts = value.get("contacts") or [{}]
        profile_name = (contacts[0].get("profile") or {}).get("name")
        background.add_task(_handle_customer_message, channel, messages[0], profile_name)
        return {"status": "accepted"}

    logger.info("[%s] unhandled webhook field %r: %s", channel.id, field, payload)
    return {"status": "ignored"}


def _log_failed_deliveries(channel: Channel, statuses: list) -> None:
    """WhatsApp accepts a message first and reports a failed delivery later, here - e.g.
    131047 when a staff notice went as plain text outside the 24 h window (needs the template)."""
    for status in statuses:
        if status.get("status") == "failed":
            errors = "; ".join(f"{e.get('code')} {e.get('title')}" for e in status.get("errors", [])) or "no details"
            if any(e.get("code") == 131047 for e in status.get("errors", [])):
                errors += (" - that number hasn't written to this business number in the last 24 h, so WhatsApp "
                           "only delivers an approved template to it (staff notice: set STAFF_NOTIFY_TEMPLATE)")
            logger.error("[%s] WhatsApp couldn't deliver a message to %s: %s",
                         channel.id, status.get("recipient_id"), errors)


async def _handle_agent_echo(channel: Channel, value: dict) -> None:
    """Human sent this from the WhatsApp Business App - pause the bot for
    that customer, or resume immediately if they typed the resume keyword."""
    for echo in value.get("message_echoes", []):
        contact = echo.get("to")
        if not contact:
            continue
        text_body = echo.get("text", {}).get("body", "") if echo.get("type") == "text" else ""

        async with _lock(contact):
            conversation = conversations.load(contact)
            if _RESUME_BOT_KEYWORD in text_body.lower():
                conversation.hand_back()
                logger.info("[%s] human typed %r to %s - resuming bot immediately",
                            channel.id, _RESUME_BOT_KEYWORD, contact)
            else:
                conversation.human_active_at = time.time()
                logger.info("[%s] human agent messaged %s directly - pausing bot for %.0f min",
                            channel.id, contact, settings.human_pause_minutes)
            conversations.save(conversation)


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


async def _handle_customer_message(channel: Channel, message: dict, profile_name: Optional[str]) -> None:
    if not first_time_seen(message["id"]):
        return  # a retried webhook delivery

    sender = message["from"]
    async with _lock(sender):
        conversation = conversations.load(sender)
        if profile_name:
            conversation.name = profile_name
        if channel.id not in conversation.channels:
            conversation.channels.append(channel.id)
        try:
            await _process_customer_message(channel, conversation, message)
        finally:
            conversations.save(conversation)


async def _process_customer_message(channel: Channel, conversation: Conversation, message: dict) -> None:
    sender = conversation.phone
    if conversation.is_paused():
        why = "request with staff for the price" if conversation.is_with_staff() else "human recently active"
        logger.info("[%s] bot paused for %s (%s) - skipping auto-reply", channel.id, sender, why)
        return

    message_type = message.get("type")
    if message_type == "interactive":
        _handle_interactive_reply(channel, conversation, message)
        return
    if message_type in _SILENT_TYPES:
        return
    if message_type in _PHOTO_TYPES:
        await _handle_photo(channel, conversation, message)
        return
    if message_type == "location":
        _handle_location(channel, conversation, message.get("location", {}))
        return
    if message_type != "text":
        _send_reply(channel, sender, _NON_TEXT_MESSAGE)  # e.g. a voice note
        return

    text = message["text"]["body"].strip()
    logger.info("[%s] message from %s: %s", channel.id, sender, text)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])

    if is_greeting_like(text, _GREETING_TRIGGERS):
        _greet(channel, conversation, text)
        return

    if is_acknowledgement(text) and not answers_yes_no(conversation, text):
        if conversation.is_collecting():
            _remind_photo(channel, conversation)
        return

    # resolve a pending "which service do you mean?" clarification
    pending_question = conversation.pending_question
    if pending_question:
        clarified_topic = detect_topic_mention(text)
        conversation.pending_question = None
        if clarified_topic:
            conversation.topic = clarified_topic
            entry, _ = find_entry(pending_question, topic=clarified_topic, allow_fallback=False)
            if entry is None:
                entry = await _ai_fallback_entry(pending_question, clarified_topic, strict=True)
            _send_reply(channel, sender, entry["answer"] if entry else FALLBACK_MESSAGE)
            return
        # no service named - treat as a fresh message

    if conversation.is_collecting():
        if await _handle_intake_reply(channel, conversation, text):
            return
        # a question (or nothing the intake was waiting for) - the FAQ below handles it, the intake stays open
    elif services.detect_services(text) and (looks_like_order_intent(text) or asks_for_quote(text)):
        # "I want to clean X" / "how much for X" - start collecting what's needed to quote it
        if await _start_intake(channel, conversation, text, quote=asks_for_quote(text)):
            return

    mentioned_topic = detect_topic_mention(text)
    if mentioned_topic:
        conversation.topic = mentioned_topic

    current_topic = conversation.topic

    entry, _score = find_entry(text, topic=current_topic)

    if entry is None:
        entry = await _ai_fallback_entry(text, current_topic, strict=False)

    # ambiguous match from a different topic than expected - ask, don't guess
    if entry and entry.get("ambiguous") and entry["topic"] != current_topic:
        conversation.pending_question = text
        _send_reply(channel, sender, CLARIFY_SERVICE_MESSAGE)
        return

    if entry:
        # general.json answers (IVA, travel fee...) apply to every service -
        # answering one shouldn't overwrite an already-established topic
        if entry["topic"] != current_topic and entry["topic"] != _GENERAL_TOPIC:
            conversation.topic = entry["topic"]
        _send_reply(channel, sender, _with_resume(conversation, entry["answer"]))
    else:
        _send_reply(channel, sender, FALLBACK_MESSAGE)


def _with_resume(conversation: Conversation, answer: str) -> str:
    """An FAQ answer mid-intake, followed by what we were still waiting for -
    once per pending question, so a run of questions doesn't nag."""
    if not conversation.is_collecting():
        return answer
    conversation.faq_interruptions += 1
    pending = next_question(conversation)
    if pending is None or pending[0] == conversation.resumed:
        return answer
    question, asking = pending
    conversation.resumed = question
    record_asked(conversation, question, asking)
    return f"{answer}\n\n{resume_text(question)}"


def _ask_next(channel: Channel, conversation: Conversation, opener: str,
              force: bool = False, allow_repeat: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is.
    Doesn't repeat the last question - unless `force`, or `allow_repeat` and the
    customer has moved on to something else a while after we asked it."""
    pending = next_question(conversation)
    if pending is None:
        _complete_intake(channel, conversation, opener)
        return
    question, asking = pending
    repeat = question == conversation.last_asked
    if repeat and not force:
        just_asked = time.time() - conversation.last_asked_at < _REPEAT_AFTER_SECONDS
        if not allow_repeat or just_asked:
            return
    if not opener and repeat:  # an answer gets no opener - unless we still need the same thing
        opener = _NOTED_OPENER
    record_asked(conversation, question, asking)
    _send_reply(channel, conversation.phone, f"{opener} {question}".strip())


def _complete_intake(channel: Channel, conversation: Conversation, opener: str = "") -> None:
    """Everything needed to quote is in: the request goes to staff and the bot steps
    back - the client's process: "el bot se pausa y el propietario revisa, ajusta y
    aprueba la estimación antes de enviarla". Price, the customer's answer and the
    appointment are staff's; whatever the customer sends meanwhile is theirs to answer,
    until they hand back with /bot or the chat has been quiet for REVIEW_PAUSE_DAYS."""
    record = quote.build(conversation)
    conversation.requests = (conversation.requests + [record])[-10:]
    conversation.stage = "ready"
    logger.info("[%s] quote request %s ready for price review - bot quiet for %s until staff are done:\n%s",
                channel.id, record["id"], conversation.phone, quote.card(record))
    logger.info("[%s] quote request record: %s", channel.id, json.dumps(record, ensure_ascii=False))
    said = INTAKE_RECEIVED_AFTER_PHOTO if opener == _THANKS_OPENER else INTAKE_RECEIVED_MESSAGE
    _send_reply(channel, conversation.phone, said)
    staff.notify(channel, record)  # so staff know it's their turn - the bot won't answer this customer now


def _greet(channel: Channel, conversation: Conversation, text: str = "") -> None:
    """Greet - and if a quote is half-collected, carry on from there instead of starting over."""
    pending = next_question(conversation) if conversation.is_collecting() and conversation.services else None
    if pending is None:
        conversation.start_intake()
        pending = next_question(conversation)
    question, asking = pending
    record_asked(conversation, question, asking)
    _send_reply(channel, conversation.phone, f"{greeting_opener(text)} {question}")


def _remind_photo(channel: Channel, conversation: Conversation) -> None:
    """An acknowledgement ("vale", "ahora te la mando") while we wait for a
    photo gets one reminder - unless it came right behind our question (the
    customer's own burst of messages). After that, and otherwise, no reply."""
    if time.time() - conversation.last_asked_at < _REPEAT_AFTER_SECONDS:
        return
    pending = next_question(conversation)
    if pending and WAITING_PHOTO in pending[0]:
        _ask_next(channel, conversation, "")


async def _read(conversation: Conversation, text: str) -> Extraction:
    """What the message tells us - read by the AI when configured, otherwise
    (or if the call fails) by local rules. Keyword-named services always count."""
    parsed = await ai_match.ai_extract(text, describe_for_ai(conversation), conversation.last_asked)
    extraction = extraction_from_ai(parsed, text) if parsed is not None else read_locally(text, conversation)
    for key in services.detect_services(text):
        values = extraction.services.setdefault(key, {})
        quantity = services.quantity_before(text, key)  # "un colchón", "seis sillas" - if the AI missed it
        if quantity and "quantity" in services.get(key).details:
            values.setdefault("quantity", quantity)
    return extraction


def _remember_topic(conversation: Conversation) -> None:
    """FAQ topic follows the latest service that has one."""
    for block in reversed(conversation.services):
        topic = services.get(block.service).faq_topic
        if topic:
            conversation.topic = topic
            return


def _opener(text: str, request: bool, conversation_start: bool = False, item_answer: bool = False,
            problem: bool = False) -> str:
    """How the reply to a message opens: "¡Hola! ¡Buenas tardes!" when a first message
    opens with a greeting (as the client's staff answer), "Muy bien." when they say
    what to clean because we asked, "¡Claro!" when they ask for something (what to
    clean, a price), and nothing for an answer - the next question is the reply."""
    if conversation_start:
        cleaned = re.sub(r"[^a-z ]", "", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower())
        words = cleaned.split()
        if any(" ".join(words[:n]) in _GREETING_PREFIXES for n in (1, 2)):
            return greeting_opener(text)
    if problem:
        return _PROBLEM_OPENER
    if item_answer:
        return _ITEM_ANSWER_OPENER
    return _REQUEST_OPENER if request else ""


async def _start_intake(channel: Channel, conversation: Conversation, text: str, quote: bool = False) -> bool:
    """Start collecting what's needed to quote what the customer named. False
    if the message turns out to be some other question (the FAQ answers it) - a
    price request isn't one: it's answered by collecting the details."""
    before = copy.deepcopy(conversation)
    conversation.start_intake()
    extraction = await _read(conversation, text)
    if extraction.question and not quote:
        conversation.__dict__.update(before.__dict__)
        return False
    apply_extraction(conversation, extraction)
    _remember_topic(conversation)
    problem = any(services.get(b.service).human_review for b in conversation.services)
    _ask_next(channel, conversation, _opener(text, request=True, conversation_start=True, problem=problem))
    return True


async def _handle_intake_reply(channel: Channel, conversation: Conversation, text: str) -> bool:
    """Record what a reply tells us and ask for whatever's still missing.
    False if it's really a question for the FAQ to answer."""
    new_services = [key for key in services.detect_services(text) if conversation.block(key) is None]
    quote = bool(new_services) and asks_for_quote(text)  # "¿y cuánto costaría un colchón?" adds the colchón
    if not quote and ("?" in text or (new_services and not looks_like_order_intent(text))):
        return False

    extraction = await _read(conversation, text)
    question = extraction.question and not quote
    services_before = len(conversation.services)
    changed = apply_extraction(conversation, extraction, add_services=not question)
    if question:
        return False

    _remember_topic(conversation)
    if changed:
        added = len(conversation.services) > services_before
        # "un sofá" answering "¿Qué desea lavar?" - a price request ("necesitamos presupuesto...") is still a request
        item_answer = added and not quote and services_before == 0 and ITEM_QUESTION in conversation.last_asked
        problem = added and any(services.get(b.service).human_review for b in conversation.services[services_before:])
        # an item added ("y también los sillones") always gets a reply, even if what's next was just asked
        _ask_next(channel, conversation, _opener(text, request=quote or added, item_answer=item_answer, problem=problem),
                  allow_repeat=True, force=added)
    else:
        # nothing new and not a question ("ahora te la mando", chit-chat): at most
        # a photo reminder - never the FAQ's "no te he entendido"
        _remind_photo(channel, conversation)
    return True


async def _handle_photo(channel: Channel, conversation: Conversation, message: dict) -> None:
    """A photo/video/file answers the photo request. What a photo shows, and what the
    customer wrote with it, are added to the details first - so the next question
    skips what it already answers, and the price is worked out from it."""
    if not conversation.is_collecting():
        conversation.start_intake()  # a photo out of the blue: what it shows, or we ask
    first_photo = conversation.photos == 0
    conversation.photos += 1
    logger.info("[%s] %s sent a photo/file", channel.id, conversation.phone)
    media = message.get(message["type"]) or {}
    caption = (media.get("caption") or "").strip()
    if caption:  # their own words - they win over what the photo shows
        extraction = await _read(conversation, caption)
        if not extraction.question:
            apply_extraction(conversation, extraction)
    if message["type"] == "image":
        await _read_photo(channel, conversation, media, caption)
    _remember_topic(conversation)
    _ask_next(channel, conversation, _THANKS_OPENER, force=first_photo)


async def _read_photo(channel: Channel, conversation: Conversation, image: dict, caption: str) -> None:
    """What the photo shows (AI), kept for the request and added to the details the
    customer hasn't given. Off without the AI, or with PHOTO_ANALYSIS=false."""
    if not (settings.photo_analysis and ai_match.is_configured()):
        return
    downloaded = await download_media(channel, image)
    parsed = await ai_match.ai_read_photo(*downloaded, caption) if downloaded else None
    conversation.photo_readings.append(photo_reading_from_ai(parsed))
    apply_photo_readings(conversation)


def _handle_location(channel: Channel, conversation: Conversation, location: dict) -> None:
    """A shared location answers "¿En qué ciudad se encuentra?" - sent first, it
    starts the request ("¡Gracias! ¿Qué desea lavar?") instead of going unanswered."""
    first_city = conversation.city is None
    if not conversation.is_collecting():
        conversation.start_intake()
    conversation.city = location.get("name") or location.get("address") or "ubicación compartida"
    if first_city:
        _ask_next(channel, conversation, _THANKS_OPENER)


def _handle_interactive_reply(channel: Channel, conversation: Conversation, message: dict) -> None:
    interactive = message.get("interactive", {})
    if interactive.get("type") == "button_reply":
        button_id = interactive.get("button_reply", {}).get("id")

        if button_id == _HUMAN_HANDOFF_BUTTON_ID:
            conversation.human_active_at = time.time()
            send_text_message(channel, conversation.phone, _HUMAN_HANDOFF_CONFIRMATION)
            logger.info("[%s] %s tapped 'talk to a human' - pausing bot for %.0f min",
                        channel.id, conversation.phone, settings.human_pause_minutes)
            return

    logger.info("[%s] unhandled interactive reply from %s: %s", channel.id, conversation.phone, message)
