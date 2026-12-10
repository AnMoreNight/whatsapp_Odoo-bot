import asyncio
import copy
from contextlib import asynccontextmanager
import json
import logging
import re
import time
from typing import Dict, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from app import (aftercare, ai_match, budget, conversation as conversations, jobs, locations, odoo_channel, odoo_sync,
                 quote, returning, services, staff)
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
    fits,
    matches_both_ways,
    normalize_text,
)
from app.intake import (
    INTAKE_RECEIVED_AFTER_PHOTO,
    INTAKE_RECEIVED_MESSAGE,
    ITEM_QUESTION,
    METHOD_INTRO,
    METHOD_INTRO_AFTER_PHOTO,
    METHOD_OUTRO,
    is_greeting,
    lines,
    WAITING_PHOTO,
    Extraction,
    apply_extraction,
    answers_yes_no,
    apply_photo_readings,
    asked_about,
    asks_for_quote,
    asks_to_start,
    asks_to_start_loosely,
    describe_for_ai,
    extraction_from_ai,
    greeting_opener,
    handed_over,
    hello_back,
    looks_like_order_intent,
    mark_no_photo,
    mark_unknown,
    mentions_business,
    next_question,
    only_when,
    opens_with_greeting,
    photo_mismatch,
    spain_salutation,
    photo_reading_from_ai,
    place_only,
    plain,
    read_locally,
    read_town_answer,
    record_asked,
    resume_text,
    says_dont_know,
    says_no_photo,
    settle_other_work,
    unanswered_details,
)
from app.store import first_time_seen
from app.topic import detect_topic_mention
from app.whatsapp import download_media, mark_as_read, send_button_message, send_text_message

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("faq-bot")

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    odoo_sync.resume_all()  # Odoo syncs left queued when the bot last stopped
    # a number answered through Odoo (the older one, in Odoo's WhatsApp app): read every few seconds
    reader = asyncio.create_task(odoo_channel.run(_handle_customer_message, _handle_agent_echo)) \
        if odoo_channel.odoo_channels() else None
    yield
    if reader:
        reader.cancel()


app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)", lifespan=_lifespan)


# a message made only of these words (in any combination, give or take a typo) is a
# greeting: "Hola", "Hola, buenos días", "Muy buenas", "Buenas, ¿qué tal?"
_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "menu", "start", "hola", "buenas", "muy buenas",
    "buenos dias", "buenas tardes", "buenas noches", "buen dia", "que tal", "q tal", "k tal",
}

# an acknowledgement ("vale", "ok") within a minute of our question needs no reply (_nudge)
_REPEAT_AFTER_SECONDS = 60

# How a reply opens depends on what the customer just did - staff don't react to
# every message, and never with "¡Perfecto!" (the client: "se usa mucho la palabra
# perfecto, no poner eso, que sea más natural") or "¡Claro!" ("la palabra claro quitar",
# 2026-11-21). Asking for something (what to clean, a price) or a plain answer to our
# question gets no opener: the next question is the reply (see _opener and _ask_next).
_ITEM_ANSWER_OPENER = "Muy bien."   # they said what to clean when we asked
_PROBLEM_OPENER = "Entendido."      # they described a pest problem (chinches) - not "Muy bien."
_THANKS_OPENER = "¡Gracias!"        # they sent a photo or their location
_NOTED_OPENER = "De acuerdo."       # they told us something else - we still need the same answer
# "Quedamos a la espera de la foto..." and the way it's re-raised after an FAQ answer (resume_text)
_WAITING_KEY = " ".join(plain(WAITING_PHOTO).split())
_RESUMED_WAITING_KEY = " ".join(plain(resume_text(WAITING_PHOTO)).split())

# a voice note (or any audio): we can't listen to it right now - the client's words (2026-12-08),
# the question on its own line
_AUDIO_MESSAGE = lines("Disculpe, en este momento no puedo escuchar mensajes de voz.",
                       "¿Me podría llamar o escribir, por favor?")

# a file that isn't a photo (a PDF, a Word document) with nothing written: the bot doesn't open it -
# said as the client says it of a voice note
_FILE_OPENER = "Disculpe, en este momento no puedo abrir el archivo."
_FILE_MESSAGE = lines(_FILE_OPENER, "¿Me podría escribir qué necesita, por favor?")

# work the bot doesn't handle (windows, an oven, a car...: services.OTHER) - the client (2026-12-10): "cuando
# lleguen peticiones de trabajos a realizar que no sea limpieza de tapicería, que indique algo así como: Disculpe
# le paso con un especialista para que le comente al respecto". The second, when the same reply asks about what the
# bot does handle ("un sofá y las ventanas")
_SPECIALIST_MESSAGE = "Disculpe, le paso con un especialista para que le comente al respecto."
_SPECIALIST_FOR_THE_REST = "Para lo demás, le paso con un especialista para que le comente al respecto."

# the price sheet marks some provinces "POR AHORA NO DAMOS SERVICIO" (config/zones.json "no_service")
_NOT_SERVED_MESSAGE = "Lo sentimos, por ahora no damos servicio en {place}."

_PHOTO_TYPES = {"image", "video"}
# what someone looking for work may send with it: a CV, a photo of a certificate, a voice note (_about_a_job)
_SENT_TYPES = _PHOTO_TYPES | {"text", "document", "audio", "location"}
# a reaction or sticker is an acknowledgement - nothing to answer
_SILENT_TYPES = {"reaction", "sticker"}

# Customers send several messages at once - "Un sofá" and "En Córdoba", an album of photos -
# and WhatsApp delivers them one by one, seconds apart. Each is taken in as it comes, but what
# we still need is asked once they stop writing (_hold): one reply to all of them, not a
# question already answered by the message on its way. Each customer's messages are numbered
# as they arrive; the reply held for them waits for the last one. In memory: a restart only
# loses a few seconds' wait.
_message_numbers: Dict[str, int] = {}
_held: Dict[str, dict] = {}

# what the AI answered about the message being handled, per customer: {what it was asked: its answer} - each asked once
_answers: Dict[str, dict] = {}

# each customer's messages are handled one at a time, in order (conversations.lock) -
# otherwise a photo sent while a text is still being read by the AI races ahead of it

_HUMAN_HANDOFF_BUTTON_ID = "talk_to_human"
_HUMAN_HANDOFF_BUTTON_TITLE = "Hablar con alguien"  # 20-char WhatsApp limit
_HUMAN_HANDOFF_CONFIRMATION = "De acuerdo. En breve le responderemos."  # no "equipo", no "una persona"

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
        if value.get("statuses"):
            background.add_task(_note_deliveries, value["statuses"])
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


async def _note_deliveries(statuses: list) -> None:
    """When our last question reached the customer's phone ("delivered", or "read" if
    that comes first) - a message of theirs sent before then crossed it (_crossed)."""
    for status in statuses:
        phone = status.get("recipient_id")
        if status.get("status") not in ("delivered", "read") or not status.get("id") or not phone:
            continue
        async with conversations.lock(phone):
            conversation = conversations.load(phone)
            if conversation.last_asked_id == status["id"] and conversation.last_asked_delivered_at is None:
                conversation.last_asked_delivered_at = _timestamp(status) or time.time()
                conversations.save(conversation)


def _timestamp(item: dict) -> Optional[float]:
    """WhatsApp's timestamp on a message or status (seconds), None if it has none."""
    try:
        return float(item["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None


def _crossed(conversation: Conversation) -> bool:
    """Their latest message was sent before our last question reached them - it crossed
    it, as when two messages go out a few seconds apart and our reply to the first lands
    between them on their phone (client's test, 2026-11-25: "Necesito el servicio de
    desinfección de chinches" / "he encontrado chinches en mi casa" got the same question
    twice). Without the delivery status yet, when the question was sent counts."""
    sent_at = conversation.last_message_sent_at
    seen_from = conversation.last_asked_delivered_at or conversation.last_asked_at
    return bool(sent_at and seen_from and sent_at < seen_from)


async def _handle_agent_echo(channel: Channel, value: dict) -> None:
    """Human sent this from the WhatsApp Business App - pause the bot for
    that customer, or resume immediately if they typed the resume keyword. A message
    giving the customer the price of their request is recorded (app/budget.py)."""
    for echo in value.get("message_echoes", []):
        contact = echo.get("to")
        if not contact:
            continue
        text_body = echo.get("text", {}).get("body", "") if echo.get("type") == "text" else ""
        resume = _RESUME_BOT_KEYWORD in text_body.lower()
        said = re.sub(re.escape(_RESUME_BOT_KEYWORD), " ", text_body, flags=re.IGNORECASE).strip()
        price = await _staff_price(contact, said)  # "Le saldría por 90 €. Cualquier duda nos dice /bot" too

        async with conversations.lock(contact):
            conversation = conversations.load(contact)
            returning.note_staff_message(conversation, {**echo, "text": {"body": said}} if resume else echo)
            if resume:
                request = _request_priced(conversation)
                if price and request:
                    budget.record_price(request, price, said)
                    odoo_sync.price_sent(conversation, request)
                _note_staff_date(conversation, said)  # "Le esperamos el martes a las 10 /bot"
                if conversation.is_with_staff() and conversation.requests:
                    odoo_sync.request_closed(conversation, conversation.requests[-1])  # the to-do is done
                    conversation.requests[-1]["closed_by_staff"] = True  # a bare "ok" after this answers them
                conversation.hand_back()
                logger.info("[%s] human typed %r to %s - resuming bot immediately",
                            channel.id, _RESUME_BOT_KEYWORD, contact)
            else:
                conversation.human_active_at = time.time()
                logger.info("[%s] human agent messaged %s directly - pausing bot for %.0f min",
                            channel.id, contact, settings.human_pause_minutes)
                request = _request_priced(conversation)
                if price and request:
                    budget.record_price(request, price, text_body)
                    odoo_sync.price_sent(conversation, request)
                    logger.info("[%s] staff sent %s the price (%s) - request %s",
                                channel.id, contact, budget.price_label(request) or "no total", request["id"])
                elif price and conversation.is_collecting() and not conversation.adding_to:
                    # given before the request is complete ("el sofá serían 90 €, mándenos una foto"):
                    # the request gets it once it's built
                    conversation.pending_price = {**price, "text": text_body}
                    logger.info("[%s] staff gave %s a price before the request was complete - kept for it", channel.id, contact)
                _note_staff_date(conversation, text_body)
            conversations.save(conversation)


def _note_staff_date(conversation: Conversation, text: str) -> None:
    """Staff ask "¿Para cuándo...?" - the bot won't ask it again - or give or propose the
    day themselves ("Le esperamos el martes a las 10"): the customer's "ok" to that is
    theirs, not a yes for the bot's date step (budget.staff_moved_on)."""
    if not text or not conversation.requests or (conversation.is_collecting() and not conversation.adding_to):
        return  # a new request being collected: nothing to put it on yet
    request = _in_question(conversation)
    if budget.asks_when(text):
        budget.mark_when_asked(request, budget.STAFF)
    if budget.staff_talks_date(text):
        budget.mark_date_by_staff(request, text)


def _request_priced(conversation: Conversation) -> Optional[dict]:
    """The request staff are pricing, if any - a price in their message is its price."""
    if conversation.has_request_with_staff() and conversation.requests and budget.reads_price(conversation.requests[-1]):
        return conversation.requests[-1]
    return None


async def _staff_price(contact: str, text: str) -> Optional[dict]:
    """The price staff's message gives, read before taking the customer's lock (the AI
    takes a moment; their messages don't wait for it) - while a request is being priced,
    or still being collected (a price given before the photo)."""
    if not text or not budget.may_give_price(text):
        return None
    conversation = conversations.load(contact)  # a look only: applied under the lock
    request = _request_priced(conversation)
    if request is not None and conversation.adding_to and conversation.open_blocks():
        # "Con la alfombra serían 130 € en total": the rug being added is part of what they price
        request = {**request, "services": request["services"] + _items_view(conversation.open_blocks())}
    elif request is None and conversation.is_collecting() and conversation.services:
        request = {"status": "pending_price_review", "price": {}, "services": _items_view(conversation.services)}
    return await budget.read_price(text, request) if request else None


def _items_view(blocks: list) -> list:
    """Items being collected, as a request lists them - for reading staff's price."""
    return [{"label": services.get(b.service).label, "summary": services.summary(b.service, b.values, b.from_photo)}
            for b in blocks]


async def _follow_up(channel: Channel, conversation: Conversation, message: dict) -> bool:
    """What the customer writes about their last request once it's with staff - or closed:
    "muchos clientes cuando reciben el precio no te dicen que sí al inicio, sino que te
    contactan un par de días después para pedirte fecha" (client, 2026-11-24). Read by
    budget.read_follow_up, and taken even while staff are writing and the bot is otherwise
    quiet:
    - their answer to the price is recorded (accepted / postponed / rejected);
    - a yes, or asking for a date, is the date step (_date_step): the bot asks "¿Para
      cuándo lo necesitaría?" and staff give the date by hand ("me debe de avisar a mí
      para que yo le diga fecha");
    - their answer to "¿Para cuándo...?" goes to staff too.
    Also while an item is being added to the request, and when a greeting has just opened
    an empty intake ("Buenas tardes", then "Quisiera confirmar la fecha"). Not a bare sí
    or no to "¿Tiene alguna otra pregunta?": that answers our question, not the price.
    Coming back days later, a customer isn't asked again what they want cleaned (the
    client, 2026-12-08 - app/returning.py): a price staff gave where the bot couldn't read
    it (a voice note) is still a price to say yes to (_priced_in_chat); having said yes
    before, "sí, sigo queriendo el servicio" is the date step again; and with no request
    in the bot at all, it's _came_back.
    True when the message was taken care of here; anything else (a question, a thanks)
    goes on to the usual replies."""
    if message.get("type") != "text":
        return False
    if conversation.is_collecting() and conversation.services and not conversation.adding_to:
        return False  # a new request being collected: its answers are the intake's
    text = message["text"]["body"].strip()
    if not conversation.requests:
        return await _came_back(channel, conversation, message, text)
    request = _in_question(conversation)
    if set(services.detect_services(text)) - {block["service"] for block in request["services"]}:
        return False  # something new to clean: a new request (or an item added), not this one
    if not (budget.awaits_answer(request) or conversation.is_paused()) and await _new_other_work(conversation, text):
        return False  # "¿Y limpian ventanas?": a specialist's (_other_work) - with a price to answer, the yes comes first
    if aftercare.answers_offer(conversation, text):
        return False  # "No, gracias" / "Sí" to "¿Tiene alguna otra pregunta?"
    # "¿Para cuándo...?" asked - or about to be, by the date step held for this burst ("Ok" + "Para el viernes")
    when_asked = budget.awaits_when(request) or bool((_held.get(conversation.phone) or {}).get("date_step"))
    in_chat = _priced_in_chat(conversation, request)
    read = await budget.read_follow_up(text, request, when_asked, just_asked=_own_question_pending(conversation),
                                       in_chat=in_chat,
                                       staff_said=returning.staff_said(conversation) if in_chat else "")
    decision = read.decision
    if read.wants_date and (request.get("status") in ("price_sent", "postponed", "rejected") or in_chat):
        decision = budget.ACCEPTED  # asking for a date is a yes - also days later
    came_back = not conversation.has_request_with_staff()
    if (not decision and read.wants and came_back and request.get("status") == budget.ACCEPTED
            and not budget.staff_moved_on(request)):
        decision = budget.ACCEPTED  # said yes before, never got a day: "Hola, sí, sigo queriendo el servicio"
    answers_when = bool(when_asked and read.when)
    if not (decision or read.wants_date or answers_when or read.about_price):
        return False
    logger.info("[%s] message from %s: %s", channel.id, conversation.phone, text)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    if conversation.is_collecting() and not conversation.services:
        conversation.stage = "idle"  # the empty intake a greeting opened: this is about their last request
    hello = hello_back(text)
    if not (decision or read.wants_date or answers_when):
        # "Es muy caro", "¿Me lo dejan en 80?": staff's to answer - not a decision, nor an FAQ answer
        logger.info("[%s] %s commented on the price: %s", channel.id, conversation.phone, text)
        if not conversation.is_paused():
            _send_reply(channel, conversation, _greeted(hello, aftercare.passed_on(text)))
        return True
    if read.when:
        _note_when(conversation, request, read.when)
    moved_on = budget.staff_moved_on(request)
    if decision:
        budget.record_answer(request, decision, read.reason, text)
        odoo_sync.answer_given(conversation, request, wants_date=read.wants_date)
        logger.info("[%s] %s answered the price: %s%s%s", channel.id, conversation.phone, decision,
                    f" ({read.reason})" if read.reason else "", f" - for {read.when!r}" if read.when else "")
        if decision != budget.ACCEPTED:
            if not conversation.is_paused():  # a no or a "lo pienso": with staff in the chat, theirs to answer
                _send_reply(channel, conversation, _greeted(hello, budget.REPLIES[decision]),
                            aftercare.SAID_GOODBYE if decision == budget.REJECTED else "")
            return True
        if moved_on and not read.wants_date:
            # an "ok" to the day staff gave or proposed ("Le esperamos el martes a las 10"): theirs - recorded only
            logger.info("[%s] %s: a yes to the day staff gave - no date step", channel.id, conversation.phone)
            return True
    elif read.wants_date:
        odoo_sync.date_requested(conversation, request, text)
    else:
        odoo_sync.when_given(conversation, request, text)
    _date_step(channel, conversation, request, text, hello, asks=read.wants_date, answered=answers_when,
               accepted=decision == budget.ACCEPTED, moved_on=moved_on)
    return True


def _in_question(conversation: Conversation) -> dict:
    """The request a yes to the price, a date or a "¿para cuándo?" is about: the last one. Work for
    a specialist asked for since ("¿Y limpian ventanas?"), with no price yet, doesn't take the
    place of the one before it while that waits for their answer or for when they need it, or
    they've answered it since: "Vale, adelante con el sofá" is a yes, not another sofa."""
    last = conversation.requests[-1]
    if quote.is_specialists(last) and not budget.price_given(last):
        earlier = next((r for r in reversed(conversation.requests) if not quote.is_specialists(r)), None)
        if earlier is not None and (budget.awaits_answer(earlier) or budget.awaits_when(earlier)
                                    or (earlier["customer_response"].get("at") or "") >= last["created_at"]):
            return earlier
    return last


def _priced_in_chat(conversation: Conversation, request: dict) -> bool:
    """Staff gave this request's price where the bot couldn't read it - a voice note, a photo
    of the quote, a call: no price on record, and the request has since closed (they're
    back days later) or staff have written to them since it reached them and aren't writing
    now. Their "Vale, adelante" is a yes to it."""
    if request.get("status") != "pending_price_review":
        return False
    if not conversation.has_request_with_staff():
        return True
    staff_wrote = conversation.human_active_at or 0
    return staff_wrote > _epoch(request.get("created_at")) and not conversation.is_paused()


def _epoch(stamp: Optional[str]) -> float:
    """A request's "2026-12-08 10:15:00" (the server's local time, time.strftime) as seconds."""
    try:
        return time.mktime(time.strptime(stamp or "", "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return 0.0


async def _came_back(channel: Channel, conversation: Conversation, message: dict, text: str) -> bool:
    """A customer the bot has no request of, coming back to go ahead with what they talked
    about with staff before - by hand, or before the bot was there: "Sí, quiero el
    servicio", "Al final sí lo hacemos", "¿Cuándo podrían venir?". Answering "¿Qué desea
    lavar?" there "no queda bien" (the client, 2026-12-08): a request is opened for what
    they talked about (quote.from_chat - the items the message names, the place we know of
    them, the price staff wrote them last if they did) and it takes the date step like any
    other: "Muy bien. ¿Para cuándo lo necesitaría?", and staff are told, to give the date.
    The AI reads whether the message comes back to something (app/budget.py read_return),
    knowing what we know of them (app/returning.py). Not while staff are writing to them:
    that chat is theirs. True when taken care of here."""
    if conversation.is_paused() or not _might_continue(conversation, text):
        return False
    if not returning.refers_back(text) and await _new_other_work(conversation, text):
        return False  # "Me interesa una limpieza de ventanas": something to ask for, not to come back to
    staff_said = returning.staff_said(conversation)
    staff_priced = bool(staff_said and budget.read_price_locally(staff_said))
    read = await budget.read_return(text, returning.situation(conversation), staff_priced)
    if read.decision != budget.ACCEPTED:
        return False
    logger.info("[%s] message from %s: %s", channel.id, conversation.phone, text)
    logger.info("[%s] %s comes back to what they talked about before - no request in the bot: one is opened",
                channel.id, conversation.phone)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    pests = services.pest_places(text)
    conversation.start_intake([key for key in services.detect_services(text) if key not in pests])  # the place we know
    record = quote.from_chat(conversation, text)
    conversation.requests = (conversation.requests + [record])[-10:]
    conversation.stage = "ready"
    for block in conversation.services:
        block.sent = True  # staff have it - in the chat
    if staff_said:  # what staff wrote them last: the price ("Serían 90 €"), the day ("Le esperamos el martes")
        price = await budget.read_price(staff_said, record) if budget.may_give_price(staff_said) else None
        if price:
            budget.record_price(record, price, staff_said)
        _note_staff_date(conversation, staff_said)
    if read.when:
        _note_when(conversation, record, read.when)
    budget.record_answer(record, budget.ACCEPTED, None, text)
    odoo_sync.answer_given(conversation, record, wants_date=read.wants_date)
    moved_on = budget.staff_moved_on(record)
    if moved_on and not read.wants_date:
        logger.info("[%s] %s: a yes to the day staff gave - no date step", channel.id, conversation.phone)
        return True
    _date_step(channel, conversation, record, text, hello_back(text), asks=read.wants_date, answered=False,
               accepted=True, moved_on=moved_on)
    return True


def _might_continue(conversation: Conversation, text: str) -> bool:
    """Whether a message from a customer with no request in the bot could come back to an
    earlier conversation - worth the AI's reading. Not what any first message is: a greeting,
    a question announced, a bare "gracias" / "ok" (unless staff wrote them last - it may
    answer that), asking for information or a quote when we don't know them ("Quería
    información"), something to clean named as a new request ("Quiero limpiar un sofá"), a
    question for the FAQ ("¿Hacen factura?") - unless it refers back ("lo del sofá que le
    comenté", "le escribí la semana pasada") or asks for a date ("¿Cuándo podrían venir?")."""
    if is_greeting_like(text, _GREETING_TRIGGERS) or aftercare.announces_question(text):
        return False
    if is_acknowledgement(text):
        return returning.staff_wrote_recently(conversation)
    if returning.refers_back(text) or budget.says_yes_in_words(text) or budget.asks_for_date(text):
        return True  # "Soy la del sofá, quería decirle que sí", "Sigo interesada en lo del colchón": the AI judges
    if asks_to_start(text) and not returning.known(conversation):
        return False
    if services.detect_services(text) and (looks_like_order_intent(text) or asks_for_quote(text)):
        return False
    if "?" in text:
        return budget.asks_for_date(text)
    return True


def _date_step(channel: Channel, conversation: Conversation, request: dict, text: str, hello: str,
               asks: bool, answered: bool, accepted: bool = False, moved_on: bool = False) -> None:
    """They want it done - a yes to the price (`accepted`), asking for a date (`asks`), or
    the answer to "¿Para cuándo...?" (`answered`) - and the date is staff's, given by hand.
    Recorded now; said - and staff told - once the customer stops writing (_hold): "Ok" +
    "Para el viernes" sent together get one reply and one notice with the when, not "¿Para
    cuándo...?" right after they said it (_say_date_step)."""
    budget.record_date_request(request, text)
    step = {"request": request["id"], "asks": asks, "answered": answered, "accepted": accepted, "moved_on": moved_on,
            "text": text, "hello": hello, "came_back": not conversation.has_request_with_staff()}  # closed: days later
    if settings.reply_wait_seconds <= 0:
        _say_date_step(channel, conversation, step)
        return
    held = _held.setdefault(conversation.phone, _new_held())
    held["channel"] = channel.id
    before = held.get("date_step")
    if before:  # the burst's earlier message was one too
        step.update({key: before[key] or step[key] for key in ("asks", "answered", "accepted", "came_back")},
                    hello=before["hello"] or hello)
    held["date_step"] = step


def _say_date_step(channel: Channel, conversation: Conversation, step: dict, greeting: str = "") -> bool:
    """The date step's reply (True when one was sent):
    - staff are told (staff.notify_date_request) - again once the when comes if the first
      notice didn't have it, or when the customer comes back to it after the request
      closed; not for a second "¿ya tienen fecha?" otherwise;
    - a date request always gets "Vamos a revisar disponibilidad y en un momento le
      indicamos." - with "¿Para cuándo lo necesitaría?" when that isn't known or asked
      yet (asked days before and never answered: again);
    - a yes gets "Muy bien. ¿Para cuándo lo necesitaría?", or with the when known "Muy
      bien. Vamos a revisar disponibilidad..."; the answer to our question "Muy bien.
      Vamos a revisar disponibilidad..." ("Muy bien, lo tendremos en cuenta." if that was
      said already).
    These are the bot's own steps, taken also while staff are writing - right after the
    price staff sent by hand ("¿Qué tal 110?", "ok", and nothing followed) - but not over
    the day staff gave or proposed themselves. A "¿Para cuándo...?" staff asked isn't
    asked again."""
    request = next((r for r in reversed(conversation.requests) if r["id"] == step["request"]), None)
    if request is None:
        return False
    when, asked = request.get("when_needed"), request.get("when_asked")
    staff_asked = bool(asked and asked["by"] == budget.STAFF)
    # staff asked "¿Para cuándo...?" or gave the day themselves and are in the chat: they see the answer
    staff_on_it = conversation.is_paused() and (staff_asked or step["moved_on"])
    if not staff_on_it and budget.should_tell_staff(request, conversation.human_active_at, step["came_back"]):
        staff.notify_date_request(channel, request, step["text"])
        budget.mark_staff_told(request)
    logger.info("[%s] %s wants a date%s", channel.id, conversation.phone, f" - needs it {when!r}" if when else "")
    ours = step["answered"] and asked and asked["by"] == budget.BOT and (conversation.human_active_at or 0) <= asked["at"]
    if conversation.is_paused() and not ours and (step["moved_on"] or not (step["accepted"] or step["asks"])):
        return False  # staff are talking to them about it
    if step["asks"]:
        if when or (asked and not step["came_back"]):  # known, or just asked (by us or staff): not asked again
            reply = budget.CHECKING_AVAILABILITY
        else:
            reply = lines(budget.CHECKING_AVAILABILITY, budget.WHEN_QUESTION)
            budget.mark_when_asked(request, budget.BOT)
    elif when:
        reply = (budget.WHEN_NOTED if step["answered"] and budget.checking_said(request)
                 else f"Muy bien. {budget.CHECKING_AVAILABILITY}")
    elif staff_asked:
        return False  # staff asked "¿Para cuándo...?" themselves: the chat doesn't get it twice
    else:
        reply = budget.ASK_WHEN
        budget.mark_when_asked(request, budget.BOT)
    _send_reply(channel, conversation, _greeted(greeting or step["hello"], reply))
    if budget.CHECKING_AVAILABILITY in reply:
        budget.mark_checking_said(request)
    return True


def _own_question_pending(conversation: Conversation) -> bool:
    """"¿Para cuándo lo necesitaría?" is the last thing we said, unanswered, and staff
    haven't written since: the reply to it is ours to answer, staff's pause or not -
    "lo necesitaría dependiendo del precio y no ha contestado" (client, 2026-11-21)."""
    if not conversation.requests or not conversation.has_request_with_staff():
        return False  # back days later, once the request closed: not an answer to what we asked then
    request = _in_question(conversation)
    asked = request.get("when_asked")
    return bool(asked and asked["by"] == budget.BOT and not request.get("when_needed")
                and conversation.last_reply.rstrip().endswith(budget.WHEN_QUESTION)
                and (conversation.human_active_at or 0) <= asked["at"])


def _note_when(conversation: Conversation, request: dict, when: str) -> None:
    budget.record_when(request, when)
    conversation.when_needed = request["when_needed"]


def _send_reply(channel: Channel, conversation: Conversation, body: str, courtesy: str = "") -> Optional[str]:
    """Plain text unless ENABLE_BUTTONS is on (off by default). `courtesy`: what
    conversation.last_courtesy becomes - any other reply clears it (app/aftercare.py).
    With a reply held for the customer's burst of messages (_hold), this one answers the
    burst: it opens with the greeting the burst opened with ("Hola" + "¿Hacen factura?" ->
    "Buenas tardes, / Sí, ..."), and the held reply then only asks what's still
    missing - not again what this one asked (_with_resume)."""
    held = _held.get(conversation.phone)
    if held and held.get("date_step"):  # a yes earlier in the burst ("Ok" + "¿Hacen factura?"): answered first
        _say_date_step(channel, conversation, held.pop("date_step"))
    if held:
        greeting = _greeting_in(held["opener"])
        first = body.split("\n")[0]
        if greeting and is_greeting(body) and first == f"{spain_salutation()}," and greeting != first:
            body = greeting + body[len(first):]  # "Buenas noches" + "Hola, ¿hacen factura?": their salutation, not the clock's
        if held.get("photo") and held.get("reply"):  # photos in the same burst are thanked in this reply
            body = lines(_THANKS_OPENER, body) if not is_greeting(body) else body.replace("\n", f"\n{_THANKS_OPENER}\n", 1)
        body = _greeted(greeting, body)
        # this reply answers the burst: the reply held for it isn't sent too (the question it would ask is in
        # this one's "Por cierto, ...", or was just asked)
        held.update(opener=held["opener"][len(greeting):].lstrip("\n") if greeting else held["opener"], force=False,
                    fallback=None, courtesy=None, go_ahead=None, reply=False)
    message_id = None
    if settings.enable_buttons:
        send_button_message(channel, conversation.phone, body,
                            [(_HUMAN_HANDOFF_BUTTON_ID, _HUMAN_HANDOFF_BUTTON_TITLE)])
    else:
        message_id = send_text_message(channel, conversation.phone, body)
    conversation.last_courtesy = courtesy
    conversation.last_reply = body
    return message_id


async def _ai_fallback_entry(text: str, topic: Optional[str], strict: bool, about: str = "") -> Optional[dict]:
    """The FAQ entry the AI picks, when local matching finds nothing or isn't sure.
    No-op without an API key; raises ai_match.Unavailable when the AI can't be asked.
    strict=True stays within `topic` (and the general entries) only; otherwise tries
    `topic` first (faster) then the full catalog. `about`: see ai_match.ai_select_entry_id."""
    if not ai_match.is_configured():
        return None

    if strict:
        picked_id = await ai_match.ai_select_entry_id(text, get_candidates(topic), current_topic=topic)
        return get_entry_by_id(picked_id) if picked_id else None

    if topic:
        picked_id = await ai_match.ai_select_entry_id(text, get_candidates(topic), current_topic=topic, about=about)
        if picked_id:
            return get_entry_by_id(picked_id)

    picked_id = await ai_match.ai_select_entry_id(text, get_candidates(None), current_topic=topic, about=about)
    return get_entry_by_id(picked_id) if picked_id else None


async def _handle_customer_message(channel: Channel, message: dict, profile_name: Optional[str]) -> None:
    if not first_time_seen(message["id"]):
        return  # a retried webhook delivery

    sender = message["from"]
    number = _message_numbers[sender] = _message_numbers.get(sender, 0) + 1  # on arrival: see _held
    message = _by_content(message)
    # someone looking for work sends a certificate, their CV as a picture - not something to clean: not read
    unread = message.get("type") == "image" and _looking_for_work(conversations.load(sender))
    reading = None if unread else _start_reading_photo(channel, message)
    try:
        async with conversations.lock(sender):
            conversation = conversations.load(sender)
            odoo_sync.resume(conversation)  # an Odoo sync that failed earlier
            if profile_name:
                conversation.name = profile_name
            conversation.last_message_sent_at = _timestamp(message)
            if channel.id not in conversation.channels:
                conversation.channels.append(channel.id)
            await returning.look_up(conversation)  # a client from before? (their contact in Odoo - once a week)
            try:
                await _process_customer_message(channel, conversation, message, reading)
            finally:
                _answers.pop(sender, None)
                conversations.save(conversation)
    finally:
        if reading and not reading.done():
            reading.cancel()  # not needed after all
        if sender in _held:
            run_alongside(_reply_when_quiet(sender, number))


async def _process_customer_message(channel: Channel, conversation: Conversation, message: dict,
                                    reading: Optional[asyncio.Task] = None) -> None:
    sender = conversation.phone
    if await _about_a_job(channel, conversation, message):
        return
    if message.get("type") == "document":
        _note_file(channel, conversation, message)
        if _said_in(message):  # what they wrote with it is their message
            message = {**message, "type": "text", "text": {"body": _said_in(message)}}
    if await _follow_up(channel, conversation, message):
        return
    if conversation.is_paused() and not (message.get("type") == "text" and _own_question_pending(conversation)):
        logger.info("[%s] staff replied to %s by hand recently - bot quiet, skipping auto-reply", channel.id, sender)
        await _note_while_paused(channel, conversation, message, reading)
        return

    message_type = message.get("type")
    if message_type == "interactive":
        _handle_interactive_reply(channel, conversation, message)
        return
    if message_type in _SILENT_TYPES:
        return
    if message_type in _PHOTO_TYPES:
        await _handle_photo(channel, conversation, message, reading)
        return
    if message_type == "document":
        _handle_file(channel, conversation)
        return
    if message_type == "location":
        _handle_location(channel, conversation, message.get("location", {}))
        return
    if message_type == "audio":  # a voice note
        _send_reply(channel, conversation, _AUDIO_MESSAGE)
        return
    if message_type != "text":
        # nothing the customer wrote to us - WhatsApp sends an "unsupported" message alongside
        # an album of photos (and for a poll, a view-once photo...): answering it with "¿me lo
        # podría escribir?" made no sense to them. Staff see whatever it was in the chat.
        logger.info("[%s] %r message from %s - nothing to answer: %s", channel.id, message_type, sender,
                    json.dumps(message.get("errors") or message.get(message_type) or {}, ensure_ascii=False)[:300])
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
        # "Dígame." invites them to ask - once the burst ends: a question held from it ("Hola" +
        # "Una consulta" -> "¿Qué desea lavar?...") would talk over them, and if they ask it in the
        # same burst ("...¿Hacen factura?"), the answer is the reply
        _hold(channel, conversation, hello, go_ahead=True)
        return

    if asks_to_start(text) and not conversation.has_request_with_staff():
        # "Buenos días, quería información", "Quiero presupuesto": what to clean and where, as staff ask it
        if not conversation.is_collecting():
            conversation.start_intake()
            _hold(channel, conversation, hello, force=True)
            return
        if not conversation.services:
            _hold(channel, conversation, hello or _NOTED_OPENER, force=True, unanswered=True)
            return

    if conversation.is_collecting():
        if is_acknowledgement(text) and not answers_yes_no(conversation, text):
            _nudge(channel, conversation, hello)
            return
    else:
        said = aftercare.courtesy(conversation, text)  # "gracias", "vale", "no, nada más"
        if said is not None:
            if settings.reply_wait_seconds > 0:  # one reply to the burst ("Gracias" + "Hasta luego")
                _hold(channel, conversation, hello, courtesy=text)
                return
            reply, courtesy = said
            if reply:  # "Hola, gracias" is greeted back too
                _send_reply(channel, conversation, _greeted(hello, reply), courtesy)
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
                        _greeted(hello, _with_resume(conversation, entry["answer"]) if entry else FALLBACK_MESSAGE))
            return
        # no service named - treat as a fresh message

    if conversation.is_with_staff():
        await _note_place(conversation, text)
    if await _other_work(channel, conversation, text, hello):
        return

    if conversation.is_collecting():
        if await _handle_intake_reply(channel, conversation, text):
            return
        # a question (or nothing the intake was waiting for) - answered below, the intake stays open
    elif conversation.is_with_staff():
        if await _add_while_with_staff(channel, conversation, text):
            return
        if "?" not in text and only_when(text):
            # "Es urgente", "Para el viernes": asked once the price is accepted - said before,
            # it goes on the request, to staff and to Odoo, not to the FAQ
            conversation.when_needed = text.strip()[:120]
            if conversation.requests:
                _note_when(conversation, conversation.requests[-1], conversation.when_needed)
                odoo_sync.when_given(conversation, conversation.requests[-1], text)
            _send_reply(channel, conversation, _greeted(hello, aftercare.PASSED_ON))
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

    last = conversation.requests[-1] if conversation.requests else None
    if last is not None and asks_for_quote(text) and (not conversation.is_collecting() or conversation.adding_to):
        # "¿cuánto me costaría?", "¿ya tienen el presupuesto?" about their request - also once it
        # closed (REVIEW_PAUSE_DAYS): the price is staff's to give; once given, it's the answer
        if not budget.price_given(last) or conversation.adding_to:  # an item being added: not priced yet
            # a request opened for what they talked about with staff in the chat: its price is there, not here -
            # nor is that of work a specialist will talk to them about
            elsewhere = quote.is_from_chat(last) or quote.is_specialists(last)
            said = aftercare.QUESTION_PASSED_ON if elsewhere and not conversation.adding_to else aftercare.WITH_STAFF
            _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, said)))
            return
        await _answer_question(channel, conversation, text, hello, priced=last)
        return

    await _answer_question(channel, conversation, text, hello)


def _by_content(message: dict) -> dict:
    """A photo, a video or an audio sent as a file ("enviar como documento", to keep its quality)
    is taken as what it is."""
    document = message.get("document") or {}
    kind = (document.get("mime_type") or "").split("/")[0]
    if message.get("type") == "document" and kind in _PHOTO_TYPES | {"audio"}:
        return {**message, "type": kind, kind: document}
    return message


def _said_in(message: dict) -> str:
    """What the customer wrote in a message: its text, or what came with a photo or a file -
    not the file's own name, which some phones send as that."""
    if message.get("type") == "text":
        return message["text"]["body"].strip()
    media = message.get(message.get("type") or "") or {}
    caption = (media.get("caption") or "").strip()
    return "" if caption == (media.get("filename") or "").strip() else caption


def _looking_for_work(conversation: Conversation) -> bool:
    """They've written looking for work (app/jobs.py) and have no request of their own open: what
    they send is about the job, not something to clean."""
    return jobs.looking(conversation) and not conversation.services and not conversation.has_request_with_staff()


async def _about_a_job(channel: Channel, conversation: Conversation, message: dict) -> bool:
    """Someone looking for work with us, not for a cleaning - they say so, send their CV, or go on
    about it: they're told where to send it (jobs.reply), once they stop writing (_hold), and
    nothing is asked. A request they have open too stays as it is. While staff are writing to
    them, only noted. True when that's what the message was."""
    kind = message.get("type")
    if kind not in _SENT_TYPES:
        return False
    text, still = _said_in(message), _looking_for_work(conversation)
    job = kind == "document" and jobs.is_cv(message["document"].get("filename"))
    if not job and text:
        job = jobs.says_so(text, still) if conversation.is_paused() else (await _first_look(conversation, text)).job
    elif not job:
        job = still
    if not job:
        return False
    logger.info("[%s] %s is looking for work, not for a cleaning: %s", channel.id, conversation.phone, text or f"[{kind}]")
    conversation.job_seeker_at = time.time()
    if _looking_for_work(conversation):  # nothing to ask them: not the intake a greeting opened, nor a file for it
        conversation.stage, conversation.files = "idle", []
    if conversation.is_paused():
        return True
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    _hold(channel, conversation, hello_back(text), job=text)
    return True


async def _first_look(conversation: Conversation, text: str) -> Extraction:
    """The message read for what decides where it goes before anything else: someone looking for
    work (`job`), or work we don't handle (services.OTHER). The intake then uses the same
    reading (_reading_of). Nothing to look for in a greeting, an "ok", a question announced,
    "quería información", just a day, or one of the FAQ's questions as it's written there -
    once they're looking for work, the last three may be about it too."""
    if is_greeting_like(text, _GREETING_TRIGGERS) or is_acknowledgement(text) or aftercare.announces_question(text):
        return Extraction()
    if not _looking_for_work(conversation) and (asks_to_start(text) or only_when(text) or _asked_as_in_faq(conversation, text)):
        return Extraction()
    return await _read(conversation, text)


def _asked_as_in_faq(conversation: Conversation, text: str) -> bool:
    entry, _ = find_entry(text, topic=conversation.topic)
    said = set(normalize_text(text).split())
    return entry is not None and any(said == set(normalize_text(question).split()) for question in entry["questions"])


def _note_file(channel: Channel, conversation: Conversation, message: dict) -> None:
    """A file that isn't a photo: its name goes with the request - staff open it in the chat."""
    name = (message["document"].get("filename") or "").strip()[:80] or "un archivo"
    logger.info("[%s] %s sent a file: %s", channel.id, conversation.phone, name)
    if conversation.is_with_staff() and conversation.requests:
        quote.add_file(conversation.requests[-1], name)
    else:
        conversation.files = (conversation.files + [{"name": name, "at": time.time()}])[-10:]


def _handle_file(channel: Channel, conversation: Conversation) -> None:
    """A file that isn't a photo, with nothing written: it doesn't answer the photo request, nor
    start one ("¡Gracias! / ¿Qué desea lavar?" to a CV - the client, 2026-12-10). Staff have
    their request: passed on to them; one being collected: what we still need; nothing known:
    they're asked to write what they need (_say_held)."""
    if conversation.is_with_staff():
        _hold(channel, conversation, fallback=(aftercare.FILE_PASSED_ON, ""))
    else:
        _hold(channel, conversation, force=True, file=True)


async def _new_other_work(conversation: Conversation, text: str) -> Optional[str]:
    """The work outside what the bot handles a message asks for ("6 ventanas, el horno y la
    nevera"), in their words - None when it asks for none, or only for what we've noted."""
    what = (await _first_look(conversation, text)).services.get(services.OTHER, {}).get("what")
    block = conversation.block(services.OTHER)
    return what if what and not services.says_already(block.values.get("what") if block else None, what) else None


async def _other_work(channel: Channel, conversation: Conversation, text: str, hello: str) -> bool:
    """They ask for work the bot doesn't handle: a specialist's, whatever else is going on - added
    to what's being collected, to the request staff have, or a request of its own, and once
    they stop writing staff are told and the customer too (_ask_now). More of it once staff
    have it is kept with the rest: the specialist sees it in the chat. A question the FAQ
    answers isn't one: "¿Los cojines también se limpian?" has the client's own answer."""
    what = await _new_other_work(conversation, text)
    if not what:
        return False
    if _asks(text) and not asks_for_quote(text) and await _faq_entry(conversation, text, about=what):
        return False
    logger.info("[%s] %s asks for work the bot doesn't handle: %s", channel.id, conversation.phone, what)
    block = conversation.block(services.OTHER)
    if conversation.is_with_staff() and block is not None:
        block.values["what"] = services.add_said(block.values.get("what"), what)
        if not await _add_while_with_staff(channel, conversation, text):  # "y el horno, y también un colchón"
            _hold(channel, conversation, hello, fallback=(aftercare.passed_on(text), ""))
        return True
    return await _request_items(channel, conversation, text)


async def _note_place(conversation: Conversation, text: str) -> None:
    """Where they are, said once staff have a request that went without it - work for a
    specialist, about which nothing is asked ("Es un local de 80 metros en Sevilla"): kept
    with it, and not asked when they add a sofa."""
    if conversation.city or conversation.postal_code or not conversation.requests:
        return
    said = await _first_look(conversation, text)
    if (said.city or said.postal_code) and not said.question:
        apply_extraction(conversation, Extraction(city=said.city, province=said.province, postal_code=said.postal_code,
                                                  in_main_city=said.in_main_city, area=said.area))
        quote.place_given(conversation.requests[-1], conversation)


_ASKS_RE = re.compile(r"\b(?:queria|quisiera|quiero|me gustaria|necesito|queriamos) saber\b|\bpregunt|\bconsult")


def _asks(text: str) -> bool:
    """A question, with "?" or without ("Quería saber si hacen factura")."""
    return "?" in text or bool(_ASKS_RE.search(plain(text)))


_PRICE_WORDS = frozenset(normalize_text("precio precios presupuesto presupuestos cuesta cuestan costaria costo coste "
                                         "tarifa tarifas cobrar cobran cuanto").split())


def _beyond_price(text: str, entry: dict) -> bool:
    """The question and the FAQ entry share a word other than "price" ("¿El precio incluye
    IVA?" and "¿El IVA está incluido...?"): the entry answers something about the price,
    not what it is."""
    words = set(normalize_text(text).split()) - _PRICE_WORDS
    return any(words & set(normalize_text(question).split()) for question in entry["questions"])


def _greeted(hello: str, body: str) -> str:
    """The reply, opening with the greeting the customer's message opened with - on a line
    of its own (client, 2026-12-01: "Buenas noches / En qué ciudad se encuentra? / ...").
    The body is left as it is: it may be the client's own FAQ answer."""
    return f"{hello}\n{body}" if hello and not is_greeting(body) else body


async def _answer_question(channel: Channel, conversation: Conversation, text: str, hello: str,
                           priced: Optional[dict] = None) -> None:
    """The FAQ's answer. With none: a question about something we clean is answered the
    way staff do, by collecting what's needed to quote it ("¿Hacen limpieza de colchones
    a domicilio?" -> "¿En qué ciudad...?"); while staff have the request, the rest
    is passed on to them; otherwise we ask the customer to put it another way.
    `priced`: a price question about a request staff have priced - only a general answer
    fits ("¿El precio incluye IVA?"); a service's price answer ("el precio varía según el
    tamaño... envíenos una foto") is for before the price, so the answer is the price they
    were given."""
    entry = await _faq_entry(conversation, text)
    current_topic = conversation.topic = detect_topic_mention(text) or conversation.topic
    if entry and priced is not None and (entry["topic"] != GENERAL_TOPIC or not _beyond_price(text, entry)):
        entry = None  # "¿ya tienen el presupuesto?" asks for the price, not about payment terms
    if entry and entry["topic"] != GENERAL_TOPIC and _about_specialists_work(conversation, text):
        entry = None  # "Es un local de 80 metros": theirs to answer - the FAQ has how moquetas are priced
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
    if priced is not None:  # "¿Cuánto era?" -> "El precio que le indicamos es de 90 €."
        label = budget.price_label(priced)
        reply = aftercare.PRICE_GIVEN.format(price=label) if label else aftercare.QUESTION_PASSED_ON
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, reply)))
        return
    if any(conversation.block(key) is None for key in services.detect_services(text)):
        if await _request_items(channel, conversation, text):
            return
    if not conversation.has_request_with_staff() and await _asks_to_start(text):
        # "Me gustaría tener un presupuesto", "¿Qué necesitáis saber?": not "no le he entendido" nor "lo
        # consultaremos" - what to clean and where (client, 2026-12-08: "debería decir en qué ciudad está,
        # qué desea lavar"); asked for, it's said again even if it was just asked
        logger.info("[%s] %s asks how to get a quote: %s", channel.id, conversation.phone, text)
        if not conversation.is_collecting():
            conversation.start_intake()
        _hold(channel, conversation, hello, force=True, full=True)
        return
    if _looking_for_work(conversation):  # nothing we know of, from someone looking for work: about that
        _hold(channel, conversation, hello, job=text)
        return
    if conversation.has_request_with_staff():
        # not a question we know - a detail, when they're free, something for the price: staff's
        logger.info("[%s] %s wrote something for staff (request with them): %s", channel.id, conversation.phone, text)
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, aftercare.passed_on(text))))
    elif "?" in text or conversation.is_collecting():
        # a clear question no FAQ answer covers ("¿Viene una sola persona o dos?"): staff will answer it -
        # "no le he entendido" to it gives the bot away; mid-request, what we still need follows
        logger.info("[%s] %s asked something no FAQ answer covers: %s", channel.id, conversation.phone, text)
        reply = aftercare.QUESTION_PASSED_ON if "?" in text else _NOTED_OPENER
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, reply)))
    else:
        _send_reply(channel, conversation, _greeted(hello, FALLBACK_MESSAGE))


def _about_specialists_work(conversation: Conversation, text: str) -> bool:
    """All staff have is work for a specialist (services.OTHER) and the message names nothing the
    bot handles: it's about that work, which only the FAQ's general answers (payment, invoices)
    cover."""
    return (conversation.is_with_staff() and bool(conversation.requests) and quote.is_specialists(conversation.requests[-1])
            and not detect_topic_mention(text) and not services.detect_services(text))


async def _faq_entry(conversation: Conversation, text: str, about: str = "") -> Optional[dict]:
    """The FAQ entry that answers a message - in the topic it names, else the conversation's -
    or None. A local match the message only partly covers is just a candidate - the AI decides
    (that entry, another, or none: a date, a detail for staff); without the AI it isn't trusted:
    "en dos" matched an answer about a second visit, "La casa tiene 90 metros" one about rugs.
    A question - "?" or "quería saber si..." - is answered by an entry that fits it; anything
    else only by one it matches both ways (a detail is for staff: "lo tendremos en cuenta").
    `about`: the work outside the catalogue they ask for (_other_work): only an entry about that
    same thing answers it - "¿Limpian locales comerciales?" isn't "¿Pueden hacer el servicio en
    un local comercial...?", whose words it has."""
    topic = detect_topic_mention(text) or conversation.topic
    answers = _answers.setdefault(conversation.phone, {})
    if (text, topic) not in answers:
        local, _score = find_entry(text, topic=topic)
        trusted = local if local is not None and (
            matches_both_ways(text, local) or (_asks(text) and not about and fits(text, local))) else None
        entry = trusted
        if local is not None and trusted is None and ai_match.is_configured() or local is None:
            try:
                entry = await _ai_fallback_entry(text, topic, strict=False, about=about)
            except ai_match.Unavailable:
                entry = trusted  # the AI couldn't be asked (no credit, network): only a match we trust
        answers[(text, topic)] = entry
    return answers[(text, topic)]


async def _asks_to_start(text: str) -> bool:
    """A request for a quote or information that names nothing to clean, or asking what we
    need to know, worded beyond asks_to_start's words - "Me gustaría tener un presupuesto",
    "¿Qué necesitáis saber?", "Me pasaron vuestro número, quería saber precios". Asked only
    once no FAQ answer fits. The AI judges; without it, the local words (asks_to_start_loosely)."""
    try:
        said = await ai_match.ai_asks_to_start(text)
    except ai_match.Unavailable:
        said = None
    return asks_to_start_loosely(text) if said is None else said


async def _request_items(channel: Channel, conversation: Conversation, text: str) -> bool:
    """A question naming something we clean that no FAQ answer covers, or work for a specialist
    (_other_work) - taken as asking for it: added to the intake, to the request staff have, or
    a new request."""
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
    if pending is None:
        return answer
    question, asking = pending
    to_send = _lines_to_send(conversation, question, crossed=_crossed(conversation), acknowledging=False)
    if not to_send or _same_question("\n".join(to_send), conversation.resumed):
        return answer  # what they've just read isn't asked again ("¿...?" crossed by their question)
    conversation.resumed = "\n".join(to_send)
    _count_sent(conversation, to_send)
    record_asked(conversation, question, asking)
    conversation.last_asked_id = conversation.last_asked_delivered_at = None  # crossed: judged by when it was sent
    return f"{answer}\n\n{resume_text(conversation.resumed)}"


def _ask_next(channel: Channel, conversation: Conversation, opener: str, force: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is - once the
    customer stops writing (_hold)."""
    _hold(channel, conversation, opener, force=force)


def _new_held() -> dict:
    """What's held for the customer's burst. "reply": a reply of the intake / courtesies was
    asked for (_hold) - not for an entry made only for the date step or a kept greeting."""
    return {"opener": "", "force": False, "photo": False, "fallback": None, "courtesy": None, "date_step": None,
            "reply": False, "reminder": False, "unanswered": None, "go_ahead": None, "full": False, "job": None,
            "file": False}


def _hold(channel: Channel, conversation: Conversation, opener: str = "", force: bool = False,
          photo: bool = False, fallback: Optional[tuple] = None, courtesy: Optional[str] = None,
          reminder: bool = False, unanswered: Optional[bool] = None, go_ahead: bool = False,
          full: bool = False, job: Optional[str] = None, file: bool = False) -> None:
    """Hold the reply until the customer stops writing (_held), adding what this message
    brings to it: the opener (a greeting wins over any other, else the first one stays -
    "Un sofá" + "En Córdoba" is "Muy bien. ¿Nos podría mandar una foto...?"), whether the
    question is asked even if it was just asked (`force`), whether it
    answers photos (`photo`: the thanks, a photo of the wrong item, "la tendremos en
    cuenta"), what to say if nothing else is (`fallback`: (text, courtesy)), and the
    courtesies to answer in one go (`courtesy`: "Gracias" + "Hasta luego"). `full`: they
    asked what we need ("¿Qué necesitáis saber?") - all of it, also what they've just read,
    unless their message crossed it. `job`: what they wrote looking for work - "Busco trabajo" +
    their CV get one reply (_about_a_job). `file`: a file the bot doesn't open (_handle_file).
    REPLY_WAIT_SECONDS=0: said straight away."""
    held = _held.get(conversation.phone) if settings.reply_wait_seconds > 0 else None
    if held is None:
        held = _new_held()
        if settings.reply_wait_seconds > 0:
            _held[conversation.phone] = held
    held["channel"] = channel.id
    held["reply"] = True
    if opener and (not held["opener"] or (_greeting_in(opener) and not _greeting_in(held["opener"]))):
        held["opener"] = opener
    held["force"] |= force
    held["full"] = held.get("full", False) or full
    held["photo"] |= photo
    held["file"] = held.get("file", False) or file
    if job is not None:
        held["job"] = (held.get("job") or []) + [job]
    held["reminder"] = held.get("reminder", False) or reminder
    if go_ahead:
        held["go_ahead"] = True
    elif not courtesy:  # "Hola, una consulta" / "Buenas" + something to answer in the same burst: that's the reply
        held["go_ahead"] = None
    if photo:
        unanswered = False  # a photo is an answer
    if unanswered is not None:  # every message of the burst answered none of what we asked
        held["unanswered"] = unanswered if held.get("unanswered") is None else held["unanswered"] and unanswered
    held["fallback"] = fallback or held["fallback"]
    if courtesy:
        held["courtesy"] = (held.get("courtesy") or []) + [courtesy]
    if settings.reply_wait_seconds <= 0:
        _say_held(channel, conversation, held)


def _keep_greeting(channel: Channel, conversation: Conversation, text: str) -> None:
    """A greeting while staff are writing gets no reply of its own - but the bot's reply
    to the rest of the burst ("Buenas tardes" + "Vale, adelante": the date step) opens with it."""
    if settings.reply_wait_seconds > 0:
        held = _held.setdefault(conversation.phone, _new_held())
        held["channel"] = channel.id
        if not _greeting_in(held["opener"]):
            held["opener"] = greeting_opener(text)


def _greeting_in(opener: str) -> str:
    """The greeting line the opener opens with (greeting_opener: "Buenas tardes,"), else ""."""
    return opener.split("\n")[0] if is_greeting(opener) else ""


async def _reply_when_quiet(phone: str, number: int) -> None:
    """Say the reply held for the customer once message `number` - their latest when it
    was taken in - has been followed by none for REPLY_WAIT_SECONDS."""
    await asyncio.sleep(settings.reply_wait_seconds)
    if _message_numbers.get(phone) != number:
        return  # they wrote again: the reply waits for that message
    async with conversations.lock(phone):
        if _message_numbers.get(phone) != number or phone not in _held:
            return
        held = _held.pop(phone)
        channel = get_channel(held["channel"])
        if channel is None:
            return
        conversation = conversations.load(phone)
        _say_held(channel, conversation, held)  # while staff are writing, only the date step
        conversations.save(conversation)


def _say_held(channel: Channel, conversation: Conversation, held: dict) -> None:
    """The reply to the customer's burst of messages: what we still need (or the request
    is with staff now), opened as _hold gathered; for photos, the thanks - or that they
    show something else than what was asked for, and the right photo is asked for - or,
    photos of what staff already have, that we pass them on. The date step (_date_step)
    first - also while staff are writing; the rest only when they aren't. Courtesies get
    one reply for the whole burst ("Gracias" + "Hasta luego": "A usted. Que tenga un buen día.").
    A burst that a reply has answered already still sends on what's ready for staff: "[foto]" +
    "¿Cómo se paga?" answered the question and left the request there."""
    greeting = _greeting_in(held["opener"])
    if held.get("date_step") and _say_date_step(channel, conversation, held["date_step"], greeting):
        greeting = ""
        held = {**held, "opener": "" if _greeting_in(held["opener"]) else held["opener"], "courtesy": None,
                "fallback": None, "go_ahead": None}  # "Buenas" + "Sí, quiero el servicio": answered, no "Dígame." after
    if conversation.is_paused():
        return  # staff are talking to them
    if held.get("job"):  # looking for work - said also when an FAQ answer went out mid-burst
        said = jobs.reply(conversation, " ".join(held["job"]))
        _send_reply(channel, conversation, _greeted(greeting, _with_resume(conversation, said)))
    if held.get("job") or not held.get("reply", True):  # only the date step was held, or the burst is answered
        if _ready_for_staff(conversation):
            _ask_now(channel, conversation, "")
        return
    if held.get("file") and not conversation.services and not conversation.has_request_with_staff():
        _send_reply(channel, conversation, _greeted(greeting, _FILE_MESSAGE))  # we don't know what they need
        return
    if held.get("go_ahead"):  # "Una consulta": "Dígame." - nothing asked over it
        _send_reply(channel, conversation, aftercare.go_ahead(greeting), aftercare.OFFERED)
        return
    if conversation.is_with_staff():
        if held["photo"]:
            _send_reply(channel, conversation, _greeted(greeting, aftercare.THANKS_PASSED_ON))
        elif not _say_courtesy(channel, conversation, held, greeting) and held["fallback"]:
            text, courtesy = held["fallback"]  # text "": the greeting only (we've just asked "¿...otra pregunta?")
            body = _greeted(greeting, text) if text else greeting.rstrip(",")
            if body:
                _send_reply(channel, conversation, body, courtesy)
        return
    if not conversation.is_collecting():
        _say_courtesy(channel, conversation, held, greeting)
        return  # or the request ended meanwhile (no service in their town - they were told)
    mismatch = photo_mismatch(conversation) if held["photo"] else None
    opener = held["opener"] or (_THANKS_OPENER if held["photo"] else "")
    if mismatch:  # "¡Gracias! Parece que nos ha enviado una foto de un sofá, pero ..."
        opener = lines(greeting, f"{_THANKS_OPENER} {mismatch}")
    elif held.get("file"):  # "Disculpe, en este momento no puedo abrir el archivo." and what we still need
        opener = lines(greeting, _FILE_OPENER)
    full = bool(mismatch) or (held.get("full", False) and not _crossed(conversation))
    _ask_now(channel, conversation, opener, force=held["force"] or bool(mismatch), after_photo=held["photo"],
             full=full, reminder=held.get("reminder", False), unanswered=bool(held.get("unanswered")))


def _ready_for_staff(conversation: Conversation) -> bool:
    """Something in what's being collected only has to go to staff: everything we asked for is
    in, or there's work for a specialist (services.OTHER)."""
    return conversation.is_collecting() and bool(conversation.services) and (
        next_question(conversation) is None or bool(handed_over(conversation)))


def _say_courtesy(channel: Channel, conversation: Conversation, held: dict, greeting: str) -> bool:
    """The one reply to the burst's courtesies (aftercare.courtesy over all of them). True
    when something was said."""
    texts = held.get("courtesy")
    if not texts:
        return False
    said = aftercare.courtesy(conversation, " ".join(texts)) or aftercare.courtesy(conversation, texts[-1])
    if not said or not said[0]:
        return False
    _send_reply(channel, conversation, _greeted(greeting, said[0]), said[1])
    return True


def _ask_now(channel: Channel, conversation: Conversation, opener: str, force: bool = False,
             after_photo: bool = False, full: bool = False, reminder: bool = False,
             unanswered: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is - never what
    the customer has just read (_lines_to_send): with nothing new to ask, the opener alone
    ("¡Gracias!" for a photo, "Buenas tardes" for a greeting) or, when they told us
    something (`force`), "De acuerdo." - and nothing at all for a message that crossed our
    question (_crossed): they wrote it before it reached them. `full`: the whole question
    again (their photo shows another item: the right one is asked for).
    `reminder`: an "ok" a while after our question - what's still missing that it didn't
    have ("Quedamos a la espera de la foto..."), nothing else. Asked twice and still
    `unanswered`: the request goes to staff as it is, what's missing noted on the card -
    not asked a third time, and not left waiting for an answer that isn't coming.
    Work for a specialist asked for along with something the bot does handle ("un sofá y las
    ventanas") goes to staff now (_hand_over): the reply says so after the question."""
    if _declined_area(channel, conversation, _greeting_in(opener)):
        return
    pending = next_question(conversation)
    if pending is None:  # "Buenas noches" + "Mañana": the closing message is greeted too
        _complete_intake(channel, conversation, after_photo=after_photo, greeting=_greeting_in(opener))
        return
    to_specialist = bool(handed_over(conversation))
    if to_specialist:
        _hand_over(channel, conversation)
    question, asking = pending
    crossed = _crossed(conversation) and not after_photo
    to_send = question.split("\n") if full else _lines_to_send(
        conversation, question, crossed, (force or reminder) and not to_specialist, reminder=reminder and not force)
    record_asked(conversation, question, asking, sent=bool(to_send))
    if not to_send:
        if to_specialist:
            _send_reply(channel, conversation, _greeted(_greeting_in(opener), _SPECIALIST_MESSAGE))
            return
        if crossed or not (force or opener):
            return
        if unanswered and all(conversation.line_counts.get(_line_key(line), 0) >= 2 for line in question.split("\n")):
            logger.info("[%s] %s: asked twice, still not answered - to staff as it is", channel.id, conversation.phone)
            _complete_intake(channel, conversation, greeting=_greeting_in(opener),
                             unanswered=unanswered_details(conversation))
            return
        said = lines(opener) if opener else _NOTED_OPENER
        _send_reply(channel, conversation, said.rstrip(",") if is_greeting(said) and "\n" not in said else said)
        return
    _count_sent(conversation, to_send)
    body = "\n".join(([lines(opener)] if opener else []) + to_send  # the question's lines as next_question laid them out
                     + ([_SPECIALIST_FOR_THE_REST] if to_specialist else []))
    conversation.last_asked_id = _send_reply(channel, conversation, body)
    conversation.last_asked_delivered_at = None


def _line_key(line: str) -> str:
    """A question line however it was sent: "Por cierto, ¿en qué ciudad...?" is "¿En qué ciudad...?"."""
    key = " ".join(plain(line).split())
    key = key[len("por cierto, "):] if key.startswith("por cierto, ") else key
    return _WAITING_KEY if key == _RESUMED_WAITING_KEY else key


def _lines_to_send(conversation: Conversation, question: str, crossed: bool = False,
                   acknowledging: bool = True, reminder: bool = False) -> list:
    """The lines of the pending question to send now - never what the customer has just
    read in our last message ("ha repetido eso dos veces", client 2026-11-25). A line not
    asked yet is asked; one asked before only once nothing new is left to ask, if our last
    message didn't have it, and twice at most: it's still there above, and staff take it
    from there. A message that crossed our last one gets only what's new because of it.
    "Quedamos a la espera de la foto" right after "¿Nos podría mandar una foto...?" only
    as the reply to something they told us (`acknowledging`: "Depende del precio" ->
    "De acuerdo. / Quedamos a la espera..."), not on its own."""
    pending = [line for line in question.split("\n") if line.strip()]
    shown = {_line_key(line) for line in conversation.last_reply.split("\n")}
    if (crossed or not acknowledging) and any("foto" in line and "?" in line for line in shown):
        shown.add(_WAITING_KEY)
    counts = conversation.line_counts
    fresh = [line for line in pending if not counts.get(_line_key(line)) and _line_key(line) not in shown]
    if fresh or crossed:
        return fresh
    again = [line for line in pending if _line_key(line) not in shown and counts.get(_line_key(line), 0) < 2]
    return [line for line in again if _line_key(line) == _WAITING_KEY] if reminder else again


def _count_sent(conversation: Conversation, sent_lines: list) -> None:
    for line in sent_lines:
        key = _line_key(line)
        conversation.line_counts[key] = conversation.line_counts.get(key, 0) + 1


def _same_question(a: str, b: str) -> bool:
    """The same question, however it was laid out - a question stored before the layout
    changed ("¿...? ¿...?" on one line) is still the one we asked."""
    return " ".join((a or "").split()) == " ".join((b or "").split())


def _declined_area(channel: Channel, conversation: Conversation, greeting: str = "") -> bool:
    """The customer's town is where the price sheet says "por ahora no damos servicio":
    they're told so - greeted back if their message opened with a greeting - and the intake
    ends, instead of being asked for photos of a job staff would turn down. Only for a place
    we're sure of (a postal code, a known town); an item added to a request staff already
    have isn't turned away."""
    if conversation.adding_to or conversation.place_from or not (conversation.city or conversation.postal_code):
        return False  # a place we knew of them (not said now) isn't reason to turn them away: staff judge it
    place = locations.not_served(locations.resolve(conversation.city, conversation.postal_code,
                                                   conversation.province_hint))
    if place is None:
        return False
    logger.info("[%s] %s is in %s - no service there for now (price sheet): intake closed",
                channel.id, conversation.phone, place)
    conversation.finish_request()
    _send_reply(channel, conversation, _greeted(greeting, _NOT_SERVED_MESSAGE.format(place=place)))
    return True


def _hand_over(channel: Channel, conversation: Conversation) -> None:
    """The work for a specialist goes to staff at once, and the rest of what they asked for goes
    on being collected, as items added to that request: one request, and staff told again
    once the rest is complete. The photos and files so far are the rest's."""
    rest = asked_about(conversation)
    theirs = ("services", "photos", "photo_media", "photo_readings", "files", "pending_price")
    kept = {name: getattr(conversation, name) for name in theirs}
    conversation.services = [block for block in conversation.services if block not in rest]
    conversation.photos, conversation.photo_media, conversation.photo_readings = 0, [], []
    conversation.files, conversation.pending_price = [], None
    _complete_intake(channel, conversation, tell_customer=False)
    for name, value in kept.items():
        setattr(conversation, name, value)
    conversation.hand_on(conversation.requests[-1]["id"], rest)


def _complete_intake(channel: Channel, conversation: Conversation, after_photo: bool = False,
                     tell_customer: bool = True, greeting: str = "", unanswered: tuple = ()) -> None:
    """Everything needed to quote is in: the request goes to staff - the client's process:
    "el propietario revisa, ajusta y aprueba la estimación antes de enviarla". The price,
    the customer's answer and the appointment are staff's; the bot keeps answering the
    customer's other questions meanwhile (app/aftercare.py). An item added while staff
    had the request goes into that same request, and they're told again. No closing
    message when staff are the ones talking to the customer (`tell_customer`). Work the bot
    doesn't handle closes in the client's words for it: a specialist will talk to them."""
    to_specialist, only_that = bool(handed_over(conversation)), not asked_about(conversation)
    record = quote.build(conversation, unanswered)
    previous = conversation.requests[-1] if conversation.requests else None
    if conversation.adding_to and previous and previous["id"] == conversation.adding_to:
        record = quote.amend(previous, record, conversation.adding_since)
        conversation.requests[-1] = record
    else:
        conversation.requests = (conversation.requests + [record])[-10:]
    if conversation.pending_price:  # staff gave its price before it was complete
        pending = conversation.pending_price
        budget.record_price(record, pending, pending.get("text") or "")
    priced = record.get("status") == "price_sent" and (record.get("price") or {}).get("approved_ts")
    conversation.stage = "ready"
    conversation.adding_to = None
    logger.info("[%s] quote request %s %s - the price is staff's now:\n%s", channel.id, record["id"],
                "updated" if record.get("added") else "ready for price review", quote.card(record))
    logger.info("[%s] quote request record: %s", channel.id, json.dumps(record, ensure_ascii=False))
    if tell_customer and to_specialist and only_that:
        _send_reply(channel, conversation, _greeted(greeting, _SPECIALIST_MESSAGE))
    elif tell_customer:
        # with the client's method message to follow, the closing leads into it ("A continuación
        # le dejo la información de nuestro método de trabajo"); without one, it says we'll confirm
        if _process_info_due(record):
            closing = METHOD_INTRO_AFTER_PHOTO if after_photo else METHOD_INTRO
        elif priced:  # staff gave the price already: no "en breve le daremos su presupuesto"
            closing = "Gracias por la foto." if after_photo else "Muchas gracias."
        else:
            closing = INTAKE_RECEIVED_AFTER_PHOTO if after_photo else INTAKE_RECEIVED_MESSAGE
        _send_reply(channel, conversation, _greeted(greeting, closing))
        _send_process_info(channel, conversation, record)
        if to_specialist:
            _send_reply(channel, conversation, _SPECIALIST_FOR_THE_REST)
    else:  # staff are talking to the customer: their method text, if any, is theirs to send - not later
        record.setdefault("process_info_sent", []).extend(key for key, _ in _process_info_due(record))
    staff.notify(channel, record, list(conversation.photo_media))  # an added item: only its own photos
    odoo_sync.request_ready(channel.id, conversation, record, list(conversation.photo_media))
    if conversation.pending_price:
        odoo_sync.price_sent(conversation, record)
        conversation.pending_price = None


def _send_process_info(channel: Channel, conversation: Conversation, record: dict) -> None:
    """The client's message about the cleaning process for what's in the request
    (services.json "process_info") - what they send once the photo is in, before they give
    the price: "Después de mandar la foto yo mando esta información genérica del proceso de
    limpieza. Y ya le digo el precio". Once per request: an item added later only gets one
    the request hasn't had."""
    sent = record.setdefault("process_info_sent", [])
    due = _process_info_due(record)
    for key, text in due:
        _send_reply(channel, conversation, text)
        sent.append(key)
    if due:  # then the client's own last line (2026-12-01): "En breve le daremos su presupuesto personalizado."
        _send_reply(channel, conversation, METHOD_OUTRO)


def _process_info_due(record: dict) -> list:
    """The client's method messages this request should get and hasn't had yet."""
    sent = record.get("process_info_sent") or []
    return [(key, text) for key, text in services.process_info([block["service"] for block in record["services"]])
            if key not in sent]


def _greet(channel: Channel, conversation: Conversation, text: str = "") -> None:
    """Greet - and carry on from where a half-collected request is instead of starting
    over. With the request at staff's, it isn't started over either: the customer has
    been helped already, so "¿Tiene alguna otra pregunta?" - unless what they write next
    says what they want ("Buenas noches" + "Deseo limpiar un colchón": the greeting opens
    the reply to that). Everything in already: the request goes to staff. A customer we
    know (app/returning.py) - an earlier request, staff have written to them, a client in
    Odoo - is coming back: "Dígame.", not "¿Qué desea lavar?" - what they want comes next
    ("Sí, quiero el servicio": the date step, not the intake again). The same to someone who
    wrote looking for work (app/jobs.py)."""
    if conversation.is_with_staff():
        offered = conversation.last_courtesy == aftercare.OFFERED  # asked already: the greeting only
        _hold(channel, conversation, greeting_opener(text),
              fallback=("" if offered else aftercare.ANYTHING_ELSE, aftercare.OFFERED))
        return
    if not conversation.is_collecting() and (returning.known(conversation) or jobs.looking(conversation)):
        _hold(channel, conversation, greeting_opener(text), go_ahead=True)
        return
    if not conversation.is_collecting():
        conversation.start_intake()
    _ask_next(channel, conversation, greeting_opener(text), force=True)


def _nudge(channel: Channel, conversation: Conversation, greeting: str = "") -> None:
    """An acknowledgement mid-intake ("vale", "ok") needs no answer - unless
    it came right behind our question (the customer's own burst of messages): one
    reminder while we wait for a photo, and what we still need if we haven't asked
    it yet (the customer told staff the rest while they had the chat). Otherwise no reply.
    One that opens with a greeting ("Hola, vale") is greeted back, with what we still need."""
    if greeting:
        _ask_next(channel, conversation, greeting, force=True)
        return
    if time.time() - conversation.last_asked_at < _REPEAT_AFTER_SECONDS:
        return
    pending = next_question(conversation)
    if pending is None or WAITING_PHOTO in pending[0] or not _same_question(pending[0], conversation.last_asked):
        _hold(channel, conversation, "", reminder=True)  # everything in already: the request goes to staff


async def _reading_of(conversation: Conversation, text: str) -> Optional[dict]:
    """The AI's reading of a message (ai_match.ai_extract), asked for once: the first look at it
    (_first_look) and the intake use the same one - unless what we tell the AI about the
    conversation changed in between. None without the AI, or when the call failed."""
    known = describe_for_ai(conversation) + (jobs.CONTEXT if _looking_for_work(conversation) else "")
    asked = (text, known, conversation.last_asked if conversation.is_collecting() else "")
    answers = _answers.setdefault(conversation.phone, {})
    if asked not in answers:
        answers[asked] = await ai_match.ai_extract(*asked)
    return answers[asked]


async def _read(conversation: Conversation, text: str) -> Extraction:
    """What the message tells us - read by the AI when configured, otherwise
    (or if the call fails) by local rules. Keyword-named services always count - unless the
    word is part of what they want from a specialist ("tapizar un sofá")."""
    parsed = await _reading_of(conversation, text)
    if parsed is not None:
        extraction = extraction_from_ai(parsed, text)
    else:
        extraction = read_locally(text, conversation)
        extraction.job = jobs.says_so(text, _looking_for_work(conversation))
    read_town_answer(conversation, text, extraction)  # "en la ciudad" / "en un pueblo"
    settle_other_work(conversation, extraction, text)  # "¿limpian ventanas?" - not the windows of an end-of-works cleaning
    other = extraction.services.get(services.OTHER, {}).get("what") or ""
    specialists = set(services.detect_services(other)) - set(extraction.services)
    pest_places = services.pest_places(text)  # "tengo chinches en el colchón": where they are, not an order
    for key in pest_places:
        if conversation.block(key) is None:
            extraction.services.pop(key, None)
    extraction.declined = extraction.declined or services.declined(text)  # "no quiero limpiar el colchón"
    for key in services.detect_services(text):
        if key in pest_places or key in extraction.declined or key in specialists:
            continue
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


def _opener(text: str, item_answer: bool = False, problem: bool = False) -> str:
    """How the reply to a message opens: "Buenas noches," when it opens with a
    greeting - also mid-request ("Buenas noches, deseo limpiar un colchón"), as the
    client's staff answer -, "Muy bien." when they say what to clean because we asked,
    "Entendido." for a pest problem, and nothing otherwise: asking for something (what
    to clean, a price) or answering us, the next question is the reply."""
    if opens_with_greeting(text):
        return greeting_opener(text)
    if problem:
        return _PROBLEM_OPENER
    return _ITEM_ANSWER_OPENER if item_answer else ""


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
    _ask_next(channel, conversation, _opener(text, problem=problem))
    return True


async def _handle_intake_reply(channel: Channel, conversation: Conversation, text: str,
                               requested: bool = False) -> bool:
    """Record what a reply tells us and ask for whatever's still missing.
    False if it's really a question for the FAQ to answer."""
    new_services = [key for key in services.detect_services(text) if conversation.block(key) is None]
    # "¿y cuánto costaría un colchón?" adds the colchón - so does a question about one no FAQ answers, or asking for
    # work for a specialist (`requested`)
    quote = requested or (bool(new_services) and asks_for_quote(text))
    if not quote and ("?" in text or (new_services and not looks_like_order_intent(text))):
        return False

    extraction = await _read(conversation, text)
    question = extraction.question and not quote
    services_before = len(conversation.services)
    waiting_for = next_question(conversation)
    changed = apply_extraction(conversation, extraction, add_services=not question)
    if question:
        return False
    if says_dont_know(text):  # "No lo sé" to "¿Cuántos metros...?": not asked again, staff judge it
        changed = bool(mark_unknown(conversation)) or changed
    # "No puedo mandaros fotos": to staff without it - "De acuerdo." and what's still needed, else that
    # the quote follows (client, 2026-12-08: "Tendría que contestar que en breve se le dará su presupuesto")
    no_photo = _no_photo(conversation, text, extraction)
    changed = no_photo or changed

    _remember_topic(conversation)
    if not changed and is_acknowledgement(text):
        _nudge(channel, conversation, hello_back(text))  # "vale", "ok": at most a nudge
        return True
    added = len(conversation.services) > services_before
    # "un sofá" answering "¿Qué desea lavar?" - a price request ("necesitamos presupuesto...") is still a request
    item_answer = added and not quote and services_before == 0 and ITEM_QUESTION in conversation.last_asked
    problem = added and any(services.get(b.service).human_review for b in conversation.services[services_before:])
    # what they wrote always gets a reply - an item added ("y también los sillones"), and also
    # what isn't the answer ("Depende del precio" went unanswered, client feedback 2026-11-21):
    # "De acuerdo." and what we still need. Never the FAQ's "no le he entendido"
    still = next_question(conversation)
    unanswered = bool(waiting_for and still and waiting_for[0] == still[0])  # none of what we asked
    opener = _opener(text, item_answer=item_answer, problem=problem) or (_NOTED_OPENER if unanswered or no_photo else "")
    _hold(channel, conversation, opener, force=True, unanswered=unanswered)
    return True


def _no_photo(conversation: Conversation, text: str, extraction: Extraction) -> bool:
    """They say they can't send the photo - the AI's reading, however it's put, or the local
    words: the items still lacking one go to staff without it. True when that changed any."""
    return (extraction.no_photo or says_no_photo(text)) and bool(mark_no_photo(conversation))


async def _take_in_photo(channel: Channel, conversation: Conversation, message: dict,
                         reading: Optional[asyncio.Task] = None) -> None:
    """Count the photo or video and add what it shows - and what the customer wrote
    with it, which wins - to the details, so they aren't asked and the price uses them."""
    conversation.photos += 1
    logger.info("[%s] %s sent a photo", channel.id, conversation.phone)
    media = message.get(message["type"]) or {}
    if message["type"] == "image" and media.get("id"):  # forwarded to staff with the notice (app/staff.py)
        conversation.photo_media.append({"id": media["id"], "mime_type": media.get("mime_type")})
    caption = _said_in(message)
    if caption:  # their own words - they win over what the photo shows
        extraction = await _read(conversation, caption)
        # "¿Cuánto por estas ventanas?" asks for it, as in a text of its own (_start_intake)
        if not extraction.question or asks_for_quote(caption) or services.OTHER in extraction.services:
            apply_extraction(conversation, extraction)
    if reading:
        await _read_photo(conversation, reading)
    _remember_topic(conversation)


async def _handle_photo(channel: Channel, conversation: Conversation, message: dict,
                        reading: Optional[asyncio.Task] = None) -> None:
    """A photo or video answers the photo request; the next question skips what it
    shows. With the request at staff's, a photo of something new adds it to the
    request; another photo of what they already have is passed on to them. Each photo
    is taken in at once; the reply waits for the last of the photos sent together
    (_hold) - one reply, and one staff notice with all of them."""
    adding = conversation.is_with_staff()
    if adding:
        conversation.add_to_request()
    elif not conversation.is_collecting():
        conversation.start_intake()  # a photo out of the blue: what it shows, or we ask
    await _take_in_photo(channel, conversation, message, reading)
    if adding and not conversation.open_blocks():  # nothing new in it
        conversation.back_to_staff()
        if conversation.requests:
            last_reading = conversation.photo_readings[-1] if conversation.photo_readings else None
            quote.add_photo(conversation.requests[-1], last_reading)
            if conversation.photo_media:  # staff get it too, like the request's other photos
                staff.forward_photo(channel, conversation.requests[-1], conversation.photo_media[-1])
                odoo_sync.photo_added(channel.id, conversation, conversation.requests[-1], conversation.photo_media[-1])
    _hold(channel, conversation, lines(hello_back(_said_in(message)), _THANKS_OPENER), force=True, photo=True)  # "Buenas noches," too


def _start_reading_photo(channel: Channel, message: dict) -> Optional[asyncio.Task]:
    """The AI starts reading a photo the moment it arrives, alongside the customer's other
    photos - not once those before it have been read: an album of four took minutes, one
    after the other. What it shows is added in turn (_read_photo). None for anything but
    a photo, without the AI, or with PHOTO_ANALYSIS=false."""
    if message.get("type") != "image" or not (settings.photo_analysis and ai_match.is_configured()):
        return None
    return asyncio.create_task(_photo_reading(channel, message.get("image") or {}, _said_in(message)))


async def _photo_reading(channel: Channel, image: dict, caption: str) -> Optional[dict]:
    downloaded = await download_media(channel, image)
    return await ai_match.ai_read_photo(*downloaded, caption) if downloaded else None


async def _read_photo(conversation: Conversation, reading: asyncio.Task) -> None:
    """What the photo shows (AI), kept for the request and added to the details the
    customer hasn't given - with which of their photos it is ("n"): one sent after we asked
    again for one is taken as it is (intake.photo_need)."""
    read = photo_reading_from_ai(await reading)
    read["n"] = conversation.photos
    conversation.photo_readings.append(read)
    apply_photo_readings(conversation)


def _handle_location(channel: Channel, conversation: Conversation, location: dict) -> None:
    """A shared location answers "¿En qué ciudad se encuentra?" - sent first, it starts
    the request ("¡Gracias! ¿Qué desea lavar?"). With the city known it's where to go:
    kept as the address, thanked for, and we carry on. With the request at staff's,
    it's passed on to them."""
    city, postal_code, address = _location_place(location)
    if conversation.is_with_staff():
        if conversation.requests and not (conversation.city or conversation.postal_code):  # as in _note_place
            _take_location(conversation, city, postal_code, address)
            quote.place_given(conversation.requests[-1], conversation)
        conversation.address = address
        _send_reply(channel, conversation, aftercare.THANKS_PASSED_ON)
        return
    if not conversation.is_collecting():
        conversation.start_intake()
    _take_location(conversation, city, postal_code, address)
    _ask_next(channel, conversation, _THANKS_OPENER, force=True)


def _location_place(location: dict) -> tuple:
    """(town, postal code, address) of a shared location: the town and postal code its
    address gives ("Plaza del Torico, 44001 Teruel" - Teruel, 44001), or the town it's named
    after; the address - or the coordinates of a bare pin - kept for staff. No town read:
    None, and we still ask "¿En qué ciudad se encuentra?" (a shop's or a street's name isn't one)."""
    address, name = (location.get("address") or "").strip(), (location.get("name") or "").strip()
    postal = re.search(r"\b\d{5}\b", address)
    city = None
    for part in [p.strip() for p in reversed(address.split(","))] + [name]:
        candidate = re.sub(r"\b\d{5}\b", " ", part).strip()
        if candidate and (locations.find_municipality(candidate) or locations.canonical_province(candidate)):
            city = candidate
            break
    lat, lng = location.get("latitude"), location.get("longitude")
    kept = ", ".join(x for x in (name if name and name not in address else "", address) if x)
    return city, postal.group() if postal else None, kept or (f"{lat}, {lng}" if lat is not None else "ubicación compartida")


def _take_location(conversation: Conversation, city: Optional[str], postal_code: Optional[str], address: str) -> None:
    if conversation.place_from and (city or postal_code):  # where they are now, not the place we knew of them
        conversation.city = conversation.postal_code = conversation.province_hint = conversation.in_main_city = None
        conversation.place_from = None
    if city and conversation.city is None:
        conversation.city = city
    if postal_code and not conversation.postal_code:
        conversation.postal_code = postal_code
    conversation.address = address  # it says exactly where they are - not asked whether they're in the city or a town


async def _note_while_paused(channel: Channel, conversation: Conversation, message: dict,
                             reading: Optional[asyncio.Task] = None) -> None:
    """Staff are talking to the customer: the bot says nothing, but what the customer
    tells them still goes into the request - so it isn't asked again once the bot is back -
    and a request that's complete goes to staff with its card (without the closing message:
    staff are the ones talking to the customer). Quiet isn't deaf: an item added to the
    request staff have ("También quiero limpiar este colchón de 135", and its photo) goes
    into it too. A greeting is kept for the reply to the rest of the burst (_keep_greeting)."""
    kind = message.get("type")
    if kind == "text":
        text = message["text"]["body"].strip()
        if is_greeting_like(text, _GREETING_TRIGGERS):
            if not conversation.is_collecting():
                _keep_greeting(channel, conversation, text)
            return
        if is_acknowledgement(text) and not answers_yes_no(conversation, text):
            return
        if conversation.is_with_staff():
            new_item = any(conversation.block(key) is None for key in services.detect_services(text))
            if not (new_item and (looks_like_order_intent(text) or asks_for_quote(text))):
                return  # a question or a detail for staff: theirs, in the chat
            before = copy.deepcopy(conversation)
            conversation.add_to_request()
            extraction = await _read(conversation, text)
            if extraction.question and not asks_for_quote(text):
                conversation.__dict__.update(before.__dict__)
                return
        elif conversation.is_collecting():
            extraction = await _read(conversation, text)
            if extraction.question:
                return
        else:
            return
        apply_extraction(conversation, extraction)
        _no_photo(conversation, text, extraction)  # told staff they can't send it: not asked once the bot is back
        _remember_topic(conversation)
    elif kind in _PHOTO_TYPES:
        adding = conversation.is_with_staff()
        if adding:
            conversation.add_to_request()
        elif not conversation.is_collecting():
            return
        await _take_in_photo(channel, conversation, message, reading)
        if adding and not conversation.open_blocks():  # another photo of what staff have: on the request
            conversation.back_to_staff()
            if conversation.requests:
                quote.add_photo(conversation.requests[-1],
                                conversation.photo_readings[-1] if conversation.photo_readings else None)
                if conversation.photo_media:
                    odoo_sync.photo_added(channel.id, conversation, conversation.requests[-1], conversation.photo_media[-1])
            return
    elif kind == "location":
        city, postal_code, address = _location_place(message.get("location", {}))
        if conversation.is_with_staff():
            conversation.address = address
            return
        if not conversation.is_collecting():
            return
        _take_location(conversation, city, postal_code, address)
    else:
        return
    if conversation.is_collecting() and conversation.services and next_question(conversation) is None:
        _complete_intake(channel, conversation, tell_customer=False)
    elif conversation.is_collecting():  # "un sofá y las ventanas": staff are there to talk about the windows
        for block in handed_over(conversation):
            block.sent = True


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
