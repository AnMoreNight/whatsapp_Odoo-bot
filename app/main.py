import asyncio
import copy
from contextlib import asynccontextmanager
import json
import logging
import time
from typing import Dict, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from app import aftercare, ai_match, conversation as conversations, locations, odoo_sync, quote, services, staff
from app.background import run_alongside
from app.channels import Channel, get_channel
from app.config import settings
from app.conversation import Conversation
from app.faq import (
    CLARIFY_SERVICE_MESSAGE,
    FALLBACK_MESSAGE,
    GENERAL_TOPIC,
    find_entry,
    get_candidates,
    get_entry_by_id,
    is_acknowledgement,
    is_greeting_like,
    matches_both_ways,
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
    hello_back,
    looks_like_order_intent,
    mentions_business,
    next_question,
    opens_with_greeting,
    photo_mismatch,
    photo_reading_from_ai,
    place_only,
    read_locally,
    record_asked,
    resume_text,
)
from app.store import first_time_seen
from app.topic import detect_topic_mention
from app.whatsapp import download_media, mark_as_read, send_button_message, send_text_message

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("faq-bot")

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    odoo_sync.resume_all()  # Odoo syncs left queued when the bot last stopped
    yield


app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)", lifespan=_lifespan)


# a message made only of these words (in any combination, give or take a typo) is a
# greeting: "Hola", "Hola, buenos días", "Muy buenas", "Buenas, ¿qué tal?"
_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "menu", "start", "hola", "buenas", "muy buenas",
    "buenos dias", "buenas tardes", "buenas noches", "buen dia", "que tal", "q tal", "k tal",
}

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

# the price sheet marks some provinces "POR AHORA NO DAMOS SERVICIO" (config/zones.json "no_service")
_NOT_SERVED_MESSAGE = "Lo sentimos, por ahora no damos servicio en {place}."

_PHOTO_TYPES = {"image", "video", "document"}
# photos sent at once: each customer's photos numbered as they arrive, and the reply waiting
# for the last of them (_reply_to_photos) - in memory: a restart only loses a few seconds' wait
_photo_numbers: Dict[str, int] = {}
_photo_replies: Dict[str, dict] = {}
# a reaction or sticker is an acknowledgement - nothing to answer
_SILENT_TYPES = {"reaction", "sticker"}

# each customer's messages are handled one at a time, in order (conversations.lock) -
# otherwise a photo sent while a text is still being read by the AI races ahead of it

_HUMAN_HANDOFF_BUTTON_ID = "talk_to_human"
_HUMAN_HANDOFF_BUTTON_TITLE = "Hablar con alguien"  # 20-char WhatsApp limit
_HUMAN_HANDOFF_CONFIRMATION = (
    "De acuerdo, le hemos avisado a nuestro equipo. En breve le responderá una persona."
)

# a human agent can type this in the Business App to hand back to the bot - after
# they've replied by hand (it'd stay quiet HUMAN_PAUSE_MINUTES), or once they're done
# with a request (price, appointment): it's closed, the next one starts afresh
_RESUME_BOT_KEYWORD = "/bot"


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
        # WhatsApp can put several messages in one webhook - photos sent at once: all of them
        contacts = value.get("contacts") or [{}]
        names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in contacts}
        for message in messages:
            profile_name = names.get(message.get("from")) or (contacts[0].get("profile") or {}).get("name")
            background.add_task(_handle_customer_message, channel, message, profile_name)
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

        async with conversations.lock(contact):
            conversation = conversations.load(contact)
            if _RESUME_BOT_KEYWORD in text_body.lower():
                if conversation.is_with_staff() and conversation.requests:
                    odoo_sync.request_closed(conversation, conversation.requests[-1])  # the to-do is done
                conversation.hand_back()
                logger.info("[%s] human typed %r to %s - resuming bot immediately",
                            channel.id, _RESUME_BOT_KEYWORD, contact)
            else:
                conversation.human_active_at = time.time()
                logger.info("[%s] human agent messaged %s directly - pausing bot for %.0f min",
                            channel.id, contact, settings.human_pause_minutes)
            conversations.save(conversation)


def _send_reply(channel: Channel, conversation: Conversation, body: str, courtesy: str = "") -> None:
    """Plain text unless ENABLE_BUTTONS is on (off by default). `courtesy`: what
    conversation.last_courtesy becomes - any other reply clears it (app/aftercare.py)."""
    if settings.enable_buttons:
        send_button_message(channel, conversation.phone, body,
                            [(_HUMAN_HANDOFF_BUTTON_ID, _HUMAN_HANDOFF_BUTTON_TITLE)])
    else:
        send_text_message(channel, conversation.phone, body)
    conversation.last_courtesy = courtesy
    conversation.last_reply_at = time.time()


async def _ai_fallback_entry(text: str, topic: Optional[str], strict: bool) -> Optional[dict]:
    """The FAQ entry the AI picks, when local matching finds nothing or isn't sure.
    No-op without an API key; raises ai_match.Unavailable when the AI can't be asked.
    strict=True stays within `topic` (and the general entries) only; otherwise tries
    `topic` first (faster) then the full catalog."""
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
    photo_number = 0
    if message.get("type") in _PHOTO_TYPES:  # numbered on arrival: a reply waits for the last of a burst
        photo_number = _photo_numbers[sender] = _photo_numbers.get(sender, 0) + 1
    async with conversations.lock(sender):
        conversation = conversations.load(sender)
        odoo_sync.resume(conversation)  # an Odoo sync that failed earlier
        if profile_name:
            conversation.name = profile_name
        if channel.id not in conversation.channels:
            conversation.channels.append(channel.id)
        try:
            await _process_customer_message(channel, conversation, message, photo_number)
        finally:
            conversations.save(conversation)


async def _process_customer_message(channel: Channel, conversation: Conversation, message: dict,
                                    photo_number: int = 0) -> None:
    sender = conversation.phone
    if conversation.is_paused():
        logger.info("[%s] staff replied to %s by hand recently - bot quiet, skipping auto-reply", channel.id, sender)
        if conversation.is_collecting():
            await _note_while_paused(channel, conversation, message)
        return

    message_type = message.get("type")
    if message_type == "interactive":
        _handle_interactive_reply(channel, conversation, message)
        return
    if message_type in _SILENT_TYPES:
        return
    if message_type in _PHOTO_TYPES:
        await _handle_photo(channel, conversation, message, photo_number)
        return
    if message_type == "location":
        _handle_location(channel, conversation, message.get("location", {}))
        return
    if message_type != "text":
        _send_reply(channel, conversation, _NON_TEXT_MESSAGE)  # e.g. a voice note
        return

    text = message["text"]["body"].strip()
    logger.info("[%s] message from %s: %s", channel.id, sender, text)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    hello = hello_back(text)  # "Hola, ¿hacen factura?" - the reply opens with a greeting too
    if mentions_business(text):  # "somos una empresa" - its request is a CRM lead in Odoo too
        conversation.business = True

    if is_greeting_like(text, _GREETING_TRIGGERS):
        _greet(channel, conversation, text)
        return

    if aftercare.announces_question(text):  # "Hola, una consulta" - they're about to ask it
        _send_reply(channel, conversation, aftercare.go_ahead(hello), aftercare.OFFERED)
        return

    if conversation.is_collecting():
        if is_acknowledgement(text) and not answers_yes_no(conversation, text):
            _nudge(channel, conversation)
            return
    else:
        said = aftercare.courtesy(conversation, text)  # "gracias", "vale", "no, nada más"
        if said is not None:
            reply, courtesy = said
            if reply:
                _send_reply(channel, conversation, reply, courtesy)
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
                try:
                    entry = await _ai_fallback_entry(pending_question, clarified_topic, strict=True)
                except ai_match.Unavailable:
                    entry = None
            _send_reply(channel, conversation,
                        _with_resume(conversation, entry["answer"]) if entry else FALLBACK_MESSAGE)
            return
        # no service named - treat as a fresh message

    if conversation.is_collecting():
        if await _handle_intake_reply(channel, conversation, text):
            return
        # a question (or nothing the intake was waiting for) - answered below, the intake stays open
    elif conversation.is_with_staff():
        if await _add_while_with_staff(channel, conversation, text):
            return
    elif services.detect_services(text) and (looks_like_order_intent(text) or asks_for_quote(text)):
        # "I want to clean X" / "how much for X" - start collecting what's needed to quote it
        if await _start_intake(channel, conversation, text, quote=asks_for_quote(text)):
            return
    elif "?" not in text:
        # no item named, but the start of a request: the details of the item the chat is
        # about ("De 135, en Sevilla" after an answer about mattresses), or just where they
        # are ("Estoy en Sevilla") - not a question for the FAQ to guess at
        item = _item_described(conversation, text)
        if (item or place_only(text)) and await _start_intake(channel, conversation, text, item=item):
            return

    if conversation.has_request_with_staff() and asks_for_quote(text):
        # "¿cuánto me costaría?", "¿ya tienen el presupuesto?" - the price is staff's to give
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, aftercare.WITH_STAFF)))
        return

    await _answer_question(channel, conversation, text, hello)


def _greeted(hello: str, body: str) -> str:
    """The reply, opening with the greeting the customer's message opened with."""
    return f"{hello} {body}" if hello and not body.startswith("¡Hola") else body


async def _answer_question(channel: Channel, conversation: Conversation, text: str, hello: str) -> None:
    """The FAQ's answer. With none: a question about something we clean is answered the
    way staff do, by collecting what's needed to quote it ("¿Hacen limpieza de colchones
    a domicilio?" -> "¡Claro! ¿En qué ciudad...?"); while staff have the request, the rest
    is passed on to them; otherwise we ask the customer to put it another way."""
    mentioned_topic = detect_topic_mention(text)
    if mentioned_topic:
        conversation.topic = mentioned_topic
    current_topic = conversation.topic

    local, _score = find_entry(text, topic=current_topic)
    entry = local
    # a local match the message only partly covers is just a candidate - the AI
    # decides (that entry, another, or none: a date, a detail for staff)
    if local is None or (ai_match.is_configured() and not matches_both_ways(text, local)):
        try:
            entry = await _ai_fallback_entry(text, current_topic, strict=False)
        except ai_match.Unavailable:
            entry = local  # the AI couldn't be asked (no credit, network): the local match, as without it

    # ambiguous match from a different topic than expected - ask, don't guess
    if entry and entry.get("ambiguous") and entry["topic"] != current_topic:
        conversation.pending_question = text
        _send_reply(channel, conversation, _greeted(hello, CLARIFY_SERVICE_MESSAGE))
        return
    if entry:
        # general.json answers (IVA, travel fee...) apply to every service -
        # answering one shouldn't overwrite an already-established topic
        if entry["topic"] != current_topic and entry["topic"] != GENERAL_TOPIC:
            conversation.topic = entry["topic"]
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, entry["answer"])))
        return
    if any(conversation.block(key) is None for key in services.detect_services(text)):
        if await _request_items(channel, conversation, text):
            return
    if conversation.has_request_with_staff():
        # not a question we know - a detail, when they're free, something for the price: staff's
        logger.info("[%s] %s wrote something for staff (request with them): %s", channel.id, conversation.phone, text)
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, aftercare.passed_on(text))))
    else:
        _send_reply(channel, conversation, _greeted(hello, FALLBACK_MESSAGE))


async def _request_items(channel: Channel, conversation: Conversation, text: str) -> bool:
    """A question naming something we clean that no FAQ answer covers - taken as asking
    for it: added to the intake, to the request staff have, or a new request."""
    if conversation.is_collecting():
        return await _handle_intake_reply(channel, conversation, text, requested=True)
    return await _start_intake(channel, conversation, text, quote=True, adding=conversation.is_with_staff())


async def _add_while_with_staff(channel: Channel, conversation: Conversation, text: str) -> bool:
    """The request is with staff and the customer asks for something new to be cleaned
    ("también quiero limpiar el colchón", "¿y cuánto costaría el colchón?"): it's added
    to that request. False for anything else."""
    new_item = any(conversation.block(key) is None for key in services.detect_services(text))
    quote_asked = asks_for_quote(text)
    if new_item and (looks_like_order_intent(text) or quote_asked):
        return await _start_intake(channel, conversation, text, quote=quote_asked, adding=True)
    return False


def _with_resume(conversation: Conversation, answer: str) -> str:
    """An answer mid-intake, followed by what we were still waiting for -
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
              force: bool = False, allow_repeat: bool = False, after_photo: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is.
    Doesn't repeat the last question - unless `force`, or `allow_repeat` and the
    customer has moved on to something else a while after we asked it."""
    if _declined_area(channel, conversation):
        return
    pending = next_question(conversation)
    if pending is None:
        _complete_intake(channel, conversation, after_photo=after_photo)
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
    _send_reply(channel, conversation, f"{opener} {question}".strip())


def _declined_area(channel: Channel, conversation: Conversation) -> bool:
    """The customer's town is where the price sheet says "por ahora no damos servicio":
    they're told so and the intake ends, instead of being asked for photos of a job
    staff would turn down. Only for a place we're sure of (a postal code, a known
    town); an item added to a request staff already have isn't turned away."""
    if conversation.adding_to or not (conversation.city or conversation.postal_code):
        return False
    place = locations.not_served(locations.resolve(conversation.city, conversation.postal_code,
                                                   conversation.province_hint))
    if place is None:
        return False
    logger.info("[%s] %s is in %s - no service there for now (price sheet): intake closed",
                channel.id, conversation.phone, place)
    conversation.finish_request()
    _send_reply(channel, conversation, _NOT_SERVED_MESSAGE.format(place=place))
    return True


def _complete_intake(channel: Channel, conversation: Conversation, after_photo: bool = False,
                     tell_customer: bool = True) -> None:
    """Everything needed to quote is in: the request goes to staff - the client's process:
    "el propietario revisa, ajusta y aprueba la estimación antes de enviarla". The price,
    the customer's answer and the appointment are staff's; the bot keeps answering the
    customer's other questions meanwhile (app/aftercare.py). An item added while staff
    had the request goes into that same request, and they're told again. No closing
    message when staff are the ones talking to the customer (`tell_customer`)."""
    record = quote.build(conversation)
    previous = conversation.requests[-1] if conversation.requests else None
    if conversation.adding_to and previous and previous["id"] == conversation.adding_to:
        record = quote.amend(previous, record)
        conversation.requests[-1] = record
    else:
        conversation.requests = (conversation.requests + [record])[-10:]
    conversation.stage = "ready"
    conversation.adding_to = None
    logger.info("[%s] quote request %s %s - the price is staff's now:\n%s", channel.id, record["id"],
                "updated" if record.get("added") else "ready for price review", quote.card(record))
    logger.info("[%s] quote request record: %s", channel.id, json.dumps(record, ensure_ascii=False))
    if tell_customer:
        _send_reply(channel, conversation, INTAKE_RECEIVED_AFTER_PHOTO if after_photo else INTAKE_RECEIVED_MESSAGE)
    staff.notify(channel, record, list(conversation.photo_media))  # an added item: only its own photos
    odoo_sync.request_ready(channel.id, conversation, record, list(conversation.photo_media))


def _greet(channel: Channel, conversation: Conversation, text: str = "") -> None:
    """Greet - and carry on from where a half-collected request is instead of starting
    over. With the request at staff's, it isn't started over either: the customer has
    been helped already, so "¿Tiene alguna otra pregunta?"."""
    if conversation.is_with_staff():
        _send_reply(channel, conversation, f"{greeting_opener(text)} {aftercare.ANYTHING_ELSE}", aftercare.OFFERED)
        return
    if not conversation.is_collecting():
        conversation.start_intake()
    pending = next_question(conversation)
    if pending is None:  # everything's in already
        _complete_intake(channel, conversation)
        return
    question, asking = pending
    record_asked(conversation, question, asking)
    _send_reply(channel, conversation, f"{greeting_opener(text)} {question}")


def _nudge(channel: Channel, conversation: Conversation) -> None:
    """A message that needs no answer mid-intake ("vale", "ahora te la mando") - unless
    it came right behind our question (the customer's own burst of messages): one
    reminder while we wait for a photo, and what we still need if we haven't asked
    it yet (the customer told staff the rest while they had the chat). Otherwise no reply."""
    if time.time() - conversation.last_asked_at < _REPEAT_AFTER_SECONDS:
        return
    pending = next_question(conversation)
    if pending is None:  # everything's in already
        _complete_intake(channel, conversation)
    elif WAITING_PHOTO in pending[0] or pending[0] != conversation.last_asked:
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
    if conversation_start and opens_with_greeting(text):
        return greeting_opener(text)
    if problem:
        return _PROBLEM_OPENER
    if item_answer:
        return _ITEM_ANSWER_OPENER
    return _REQUEST_OPENER if request else ""


def _item_described(conversation: Conversation, text: str) -> Optional[str]:
    """The one item of the topic the chat is about (the last FAQ answer's) whose details
    `text` states outright - "De 135" is a mattress size. None otherwise."""
    if not conversation.topic:
        return None
    found = [key for key, service in services.SERVICES.items()
             if service.faq_topic == conversation.topic and services.stated_values(key, text)]
    return found[0] if len(found) == 1 else None


async def _start_intake(channel: Channel, conversation: Conversation, text: str, quote: bool = False,
                        adding: bool = False, item: Optional[str] = None) -> bool:
    """Start collecting what's needed to quote what the customer named (or the `item`
    their message describes) - `adding` it to the request staff already have. False if
    the message turns out to be some other question (the FAQ answers it) - a price
    request isn't one: it's answered by collecting the details."""
    before = copy.deepcopy(conversation)
    if adding:
        conversation.add_to_request()
    else:
        conversation.start_intake([item] if item else [])
    extraction = await _read(conversation, text)
    if extraction.question and not quote:
        conversation.__dict__.update(before.__dict__)
        return False
    apply_extraction(conversation, extraction)
    _remember_topic(conversation)
    problem = any(services.get(b.service).human_review for b in conversation.open_blocks())
    # "¡Claro!" answers a request; details given without being asked ("De 135, en Sevilla") get none
    _ask_next(channel, conversation, _opener(text, request=item is None and bool(services.detect_services(text) or quote),
                                             conversation_start=True, problem=problem))
    return True


async def _handle_intake_reply(channel: Channel, conversation: Conversation, text: str,
                               requested: bool = False) -> bool:
    """Record what a reply tells us and ask for whatever's still missing.
    False if it's really a question for the FAQ to answer."""
    new_services = [key for key in services.detect_services(text) if conversation.block(key) is None]
    # "¿y cuánto costaría un colchón?" adds the colchón - so does a question about one no FAQ answers (`requested`)
    quote = bool(new_services) and (requested or asks_for_quote(text))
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
        # a nudge - never the FAQ's "no te he entendido"
        _nudge(channel, conversation)
    return True


async def _take_in_photo(channel: Channel, conversation: Conversation, message: dict) -> None:
    """Count the photo/video/file and add what it shows - and what the customer wrote
    with it, which wins - to the details, so they aren't asked and the price uses them."""
    conversation.photos += 1
    logger.info("[%s] %s sent a photo/file", channel.id, conversation.phone)
    media = message.get(message["type"]) or {}
    if message["type"] == "image" and media.get("id"):  # forwarded to staff with the notice (app/staff.py)
        conversation.photo_media.append({"id": media["id"], "mime_type": media.get("mime_type")})
    caption = (media.get("caption") or "").strip()
    if caption:  # their own words - they win over what the photo shows
        extraction = await _read(conversation, caption)
        if not extraction.question:
            apply_extraction(conversation, extraction)
    if message["type"] == "image":
        await _read_photo(channel, conversation, media, caption)
    _remember_topic(conversation)


async def _handle_photo(channel: Channel, conversation: Conversation, message: dict,
                        photo_number: int = 0) -> None:
    """A photo/video/file answers the photo request; the next question skips what it
    shows. With the request at staff's, a photo of something new adds it to the
    request; another photo of what they already have is passed on to them. Each photo
    is taken in at once; the reply waits for the last of the photos sent together."""
    adding = conversation.is_with_staff()
    if adding:
        conversation.add_to_request()
    elif not conversation.is_collecting():
        conversation.start_intake()  # a photo out of the blue: what it shows, or we ask
    first_photo = conversation.photos == 0
    await _take_in_photo(channel, conversation, message)
    if adding and not conversation.open_blocks():  # nothing new in it
        conversation.back_to_staff()
        if conversation.requests:
            reading = conversation.photo_readings[-1] if conversation.photo_readings else None
            quote.add_photo(conversation.requests[-1], reading)
            if conversation.photo_media:  # staff get it too, like the request's other photos
                staff.forward_photo(channel, conversation.requests[-1], conversation.photo_media[-1])
                odoo_sync.photo_added(channel.id, conversation, conversation.requests[-1], conversation.photo_media[-1])
    _reply_to_photos(channel, conversation, photo_number, first_photo)


def _reply_to_photos(channel: Channel, conversation: Conversation, photo_number: int, first_photo: bool) -> None:
    """Customers send several photos at once - WhatsApp delivers them one by one, seconds
    apart. Answering each would ask for a photo that's already on its way ("¿Nos podría
    mandar una foto del sillón?" with the armchair's photo coming next) and send staff a
    notice per photo, so the reply waits until no more photos come for PHOTO_BURST_SECONDS:
    one reply, one notice with all of them. Not if their next message has been answered
    meanwhile - that reply says what we still need."""
    if settings.photo_burst_seconds <= 0 or not photo_number:
        _photo_reply(channel, conversation, first_photo)
        return
    waiting = _photo_replies.setdefault(conversation.phone, {"first": False, "since": time.time()})
    waiting.update(first=waiting["first"] or first_photo, channel=channel.id)
    run_alongside(_reply_after_photos(conversation.phone, photo_number))


async def _reply_after_photos(phone: str, photo_number: int) -> None:
    await asyncio.sleep(settings.photo_burst_seconds)
    if _photo_numbers.get(phone) != photo_number:
        return  # another photo came since: the reply waits for that one
    async with conversations.lock(phone):
        if _photo_numbers.get(phone) != photo_number:
            return
        waiting = _photo_replies.pop(phone, None)
        channel = get_channel(waiting["channel"]) if waiting else None
        if channel is None:
            return
        conversation = conversations.load(phone)
        if conversation.is_paused() or conversation.last_reply_at > waiting["since"]:
            return  # staff are talking to them, or their next message was answered already
        _photo_reply(channel, conversation, waiting["first"])
        conversations.save(conversation)


def _photo_reply(channel: Channel, conversation: Conversation, first_photo: bool) -> None:
    """The reply to the customer's photo(s): thanks, and what we still need - or, for
    photos of what staff already have, that we pass them on."""
    if conversation.is_with_staff():
        _send_reply(channel, conversation, aftercare.THANKS_PASSED_ON)
        return
    # a photo of something else than what they asked for: say so, and ask for the right one
    mismatch = photo_mismatch(conversation)
    _ask_next(channel, conversation, f"{_THANKS_OPENER} {mismatch}" if mismatch else _THANKS_OPENER,
              force=first_photo or bool(mismatch), after_photo=True)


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
    """A shared location answers "¿En qué ciudad se encuentra?" - sent first, it starts
    the request ("¡Gracias! ¿Qué desea lavar?"). With the city known it's where to go:
    kept as the address, thanked for, and we carry on. With the request at staff's,
    it's passed on to them."""
    place = location.get("name") or location.get("address")
    if conversation.is_with_staff():
        conversation.address = location.get("address") or place or conversation.address
        _send_reply(channel, conversation, aftercare.THANKS_PASSED_ON)
        return
    if not conversation.is_collecting():
        conversation.start_intake()
    if conversation.city is None:
        conversation.city = place or "ubicación compartida"
    else:
        conversation.address = location.get("address") or place or conversation.address
    _ask_next(channel, conversation, _THANKS_OPENER, force=True)


async def _note_while_paused(channel: Channel, conversation: Conversation, message: dict) -> None:
    """Staff are talking to the customer mid-intake: the bot says nothing, but what the
    customer tells them still goes into the request - so it isn't asked again once the
    bot is back - and a request that's complete goes to staff with its card (without the
    closing message: staff are the ones talking to the customer)."""
    kind = message.get("type")
    if kind == "text":
        text = message["text"]["body"].strip()
        if is_greeting_like(text, _GREETING_TRIGGERS) or (
                is_acknowledgement(text) and not answers_yes_no(conversation, text)):
            return
        extraction = await _read(conversation, text)
        if extraction.question:
            return
        apply_extraction(conversation, extraction)
        _remember_topic(conversation)
    elif kind in _PHOTO_TYPES:
        await _take_in_photo(channel, conversation, message)
    elif kind == "location":
        location = message.get("location", {})
        if conversation.city is None:
            conversation.city = location.get("name") or location.get("address") or "ubicación compartida"
    else:
        return
    if conversation.services and next_question(conversation) is None:
        _complete_intake(channel, conversation, tell_customer=False)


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
