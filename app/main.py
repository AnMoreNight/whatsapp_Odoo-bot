import asyncio
import copy
import hashlib
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
import re
import time
from typing import Dict, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from app import (aftercare, ai_match, budget, conversation as conversations, history, jobs, locations, odoo_channel,
                 odoo_sync, quote, reminder, returning, services, staff)
from app.background import finish, run_alongside
from app.channels import Channel, get_channel
from app.config import settings
from app.conversation import KNOWN_FROM_CHAT, Conversation
from app.faq import (
    CLARIFY_SERVICE_MESSAGE,
    COMMON_STEMS,
    FALLBACK_MESSAGE,
    GENERAL_TOPIC,
    asked_for,
    asks_them,
    find_entry,
    get_candidates,
    get_entry_by_id,
    is_acknowledgement,
    fits,
    matches_both_ways,
    normalize_text,
    without_asking,
)
from app.intake import (
    APPROXIMATE_OUTRO,
    CITY_QUESTION,
    ENOUGH_PHOTOS,
    INTAKE_RECEIVED_AFTER_PHOTO,
    INTAKE_RECEIVED_MESSAGE,
    ITEM_QUESTION,
    METHOD_INTRO,
    METHOD_INTRO_AFTER_PHOTO,
    METHOD_OUTRO,
    NOW,
    is_greeting,
    items_without_photo,
    lines,
    WAITING_PHOTO,
    SEND_HERE,
    TOWN_QUESTION,
    Extraction,
    apply_extraction,
    answers_left_out,
    answers_yes_no,
    apply_photo_readings,
    area_asked,
    asked_about,
    asks_approximate,
    asks_for_call,
    asks_for_quote,
    asks_if_enough,
    asks_if_possible,
    asks_to_start,
    asks_to_start_loosely,
    asks_where_to_send,
    asked_in_other_words,
    awaits_photo,
    calls,
    counts_from_today,
    describe_for_ai,
    details_asked,
    enough_photos,
    extraction_from_ai,
    given_already,
    greeting_opener,
    handed_over,
    hello_back,
    known_place,
    looks_like_order_intent,
    mark_in_photo,
    mark_no_photo,
    mark_unknown,
    mentions_business,
    next_question,
    only_asks,
    only_greets,
    only_missing,
    only_when,
    opens_with_yes,
    opens_list,
    opens_with_greeting,
    photo_asked_again,
    photo_mismatch,
    spain_salutation,
    photo_reading_from_ai,
    place_only,
    plain,
    promises_photo,
    read_locally,
    read_town_answer,
    record_asked,
    reminded,
    resume_text,
    same_asked,
    says_dont_know,
    says_later,
    says_no_photo,
    says_one_more,
    says_photo_sent,
    says_will_send,
    sends_another_day,
    settle_other_work,
    question_in,
    speaks_of_own,
    turns_down,
    wants_it,
    wants_to_know,
    unanswered_details,
    without_opening,
    without_photo,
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
    reminders = asyncio.create_task(reminder.run(_remind)) if settings.next_day_reminder else None
    yield
    for task in (reader, reminders):
        if task:
            task.cancel()
    await finish(_FINISH_SECONDS)  # stopped to update it: the message just read still gets its reply


app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)", lifespan=_lifespan)


_FINISH_SECONDS = 40  # what's under way when the bot is stopped - a photo takes about that long to read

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
# "¿Y cuánto sería?" right after we've asked for what the price needs
_PRICE_ONCE_TOLD = "En cuanto nos lo diga, le daremos el precio."
_YES = "Sí."                        # "¿Trabajáis en Málaga?", "¿Limpiáis alfombras?" - as staff say it, and what we need to know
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
# ... the message itself, for how long the chat had been quiet before it, and what was said in it before
# (app/history.py), once read: {"message", "quiet", "chat"}
_current: Dict[str, dict] = {}

# "En breve un comercial se pondrá en contacto con usted." isn't said again to someone who has just read it
_SAID_LATELY_SECONDS = 15 * 60
# ... nor staff told again about a customer still waiting for them, before this
_TELL_AGAIN_SECONDS = 3600
# they write after this long: they're coming back, not going on with what we were saying
_BACK_AFTER_SECONDS = 3600
_EARLIER_PHOTOS = 4  # taken from what they sent before, the latest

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
        history.note(channel, contact, history.STAFF, echo)
        text_body = _said_in(echo)  # also what they wrote with a photo or a PDF
        resume = _RESUME_BOT_KEYWORD in text_body.lower()
        said = re.sub(re.escape(_RESUME_BOT_KEYWORD), " ", text_body, flags=re.IGNORECASE).strip()
        price = await _staff_price(contact, said)  # "Le saldría por 90 €. Cualquier duda nos dice /bot" too

        async with conversations.lock(contact):
            conversation = conversations.load(contact)
            conversation.waiting = None  # whoever was waiting for them isn't any more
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
    in the bot at all, it's _back_to_chat.
    True when the message was taken care of here; anything else (a question, a thanks)
    goes on to the usual replies."""
    if message.get("type") != "text":
        return False
    if conversation.is_collecting() and conversation.services and not conversation.adding_to:
        return False  # a new request being collected: its answers are the intake's
    text = message["text"]["body"].strip()
    if not conversation.requests:
        return False
    request = _in_question(conversation)
    if set(services.detect_services(text)) - {block["service"] for block in request["services"]}:
        return False  # something new to clean: a new request (or an item added), not this one
    if not (budget.awaits_answer(request) or conversation.is_paused()) and await _new_other_work(conversation, text):
        return False  # "¿Y limpian ventanas?": a specialist's (_other_work) - with a price to answer, the yes comes first
    if aftercare.answers_offer(conversation, text):
        return False  # "No, gracias" / "Sí" to "¿Tiene alguna otra pregunta?"
    # "¿Para cuándo...?" asked - or about to be, by the date step held for this burst ("Ok" + "Para el viernes") -
    # or they're waiting for the day, and say another ("Mejor el sábado")
    when_asked = budget.awaits_when(request) or bool((_held.get(conversation.phone) or {}).get("date_step")) \
        or budget.still_checking(request, returning.staff_wrote_at(conversation))
    in_chat = _priced_in_chat(conversation, request)
    came_back = not conversation.has_request_with_staff()
    if came_back and returning.staff_wrote_at(conversation) > _epoch(request["created_at"]) \
            and _request_of_chat(conversation, await _chat_before(channel, conversation)) is None:
        return False  # staff have dealt with something else by hand since that request (_back_to_chat)
    read = await budget.read_follow_up(text, request, when_asked, just_asked=_own_question_pending(conversation),
                                       in_chat=in_chat,
                                       staff_said=returning.staff_said(conversation) if in_chat else "")
    decision = read.decision
    if read.wants_date and (request.get("status") in ("price_sent", "postponed", "rejected") or in_chat):
        decision = budget.ACCEPTED  # asking for a date is a yes - also days later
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
        _note_when(conversation, request, read.when, text)
    moved_on = budget.staff_moved_on(request)
    if decision:
        budget.record_answer(request, decision, read.reason, text)
        odoo_sync.answer_given(conversation, request, wants_date=read.wants_date)
        logger.info("[%s] %s answered the price: %s%s%s", channel.id, conversation.phone, decision,
                    f" ({read.reason})" if read.reason else "", f" - for {read.when!r}" if read.when else "")
        if decision != budget.ACCEPTED:
            if not conversation.is_paused():  # a no or a "lo pienso": with staff in the chat, theirs to answer
                _hold(channel, conversation, hello, answer=_answer_to(decision))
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
               accepted=decision == budget.ACCEPTED, moved_on=moved_on, when=read.when)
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


def _staffs(conversation: Conversation) -> bool:
    """Staff have taken up what the bot had going on with them: they've written to them by hand since
    the intake began, or since the request reached them. The bot's questions end there (the client,
    2026-12-10: "ayer hablé con él y le sigue escribiendo") - unless the customer goes on answering
    them (_back_to_chat)."""
    wrote = returning.staff_wrote_at(conversation)
    if conversation.is_collecting():
        return wrote > (conversation.collecting_since or conversation.last_asked_at)
    return (conversation.is_with_staff() and bool(conversation.requests)
            and wrote > _epoch(conversation.requests[-1]["created_at"]))


def _taken_up(conversation: Conversation) -> bool:
    """What they write may be about what they have with staff: the bot has nothing of its own going
    on with them - no intake but a greeting's, with nothing in it (unless we've just reminded them of what we
    asked in it: that's what they answer), or one a photo has just opened,
    nor a request it sent staff - or staff have taken that up."""
    if conversation.is_collecting():
        empty = not (conversation.services or conversation.photos) and not reminded(conversation)
        return empty or _staffs(conversation) or _opened_by_photo(conversation)
    if conversation.is_with_staff() and conversation.requests:
        return quote.is_from_chat(conversation.requests[-1]) or _staffs(conversation)
    return True


async def _chat_before(channel: Channel, conversation: Conversation) -> Optional[history.Chat]:
    """What was said in their chat before the message being handled (app/history.py), read once."""
    current = _current[conversation.phone]
    if "chat" not in current:
        current["chat"] = await history.read(channel, conversation, current["message"])
    return current["chat"]


async def _read_in_chat(conversation: Conversation, chat: history.Chat) -> history.Reading:
    """What the message being handled wants, given their chat before it (history.understand) - and whether
    they were waiting for us until then, kept for the reply (_waits)."""
    current = _current[conversation.phone]
    read = await history.understand(chat, current["message"], conversation.requests[-1] if conversation.requests else None)
    current["owed"] = read.owed
    return read


def _waits(conversation: Conversation, chat: Optional[history.Chat]) -> list:
    """What they've been waiting for us to answer or tell them (history.Chat.waits) - nothing, if the AI
    says so, having read the conversation."""
    return [] if chat is None or _current[conversation.phone].get("owed") is False else chat.waits()


def _is_late(conversation: Conversation, chat: Optional[history.Chat], text: str) -> bool:
    """Our answer comes late: they've been waiting for it (_waits), or say so ("No he tenido respuesta")."""
    return bool(_waits(conversation, chat)) or (chat is not None and bool(chat.turns) and aftercare.says_waiting(text))


async def _call_back(channel: Channel, conversation: Conversation, message: dict) -> None:
    """They ask us to phone them ("Buenos días, me gustaría hablar con ustedes. ¿Me pueden llamar?"): "En breve un
    comercial le llamará." with their greeting, nothing asked over it, and staff are told to call them, with what's
    known of their job (_for_staff). What the message tells besides is kept for that ("Es para un sofá en Sevilla")."""
    text = _said_in(message)
    logger.info("[%s] %s asks to be phoned: %s", channel.id, conversation.phone, text)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    if mentions_business(text):
        conversation.business = True
    chat = await _chat_before(channel, conversation)
    chat = chat if chat is not None and chat.earlier() else None
    if conversation.is_collecting():
        apply_extraction(conversation, await _read(conversation, text))
    elif chat is None:
        await _keep_what_it_tells(conversation, text)
    _for_staff(channel, conversation, chat, phone_call=True)


async def _back_to_chat(channel: Channel, conversation: Conversation, message: dict,
                        reading: Optional[asyncio.Task] = None) -> bool:
    """A customer who has talked with us before - by hand with staff, or on another day - writes
    again. The message is read with that conversation in front of it (app/history.py), not as a
    first one: the client (2026-12-10), on one who had sent the photo and got the price in
    September: "le ha vuelto a pedir la foto... se lo ha pedido varias veces". So when they want
    - done what they talked about ("¿Mañana podrías limpiar el sofá?"): the date step, and staff get
      what the chat has - the item, where, the photos, the price they were given and when;
    - something only the person dealing with them can answer - the quote they were given or wait
      for, their appointment, their job: "En breve un comercial se pondrá en contacto con usted."
      (the client's words) - "Disculpe la espera." before it if they've been waiting for us - and
      staff are told; also when they call off the appointment they had, which takes no more than an
      "entendido";
    - a quote that was left half-way: it goes on from what they told and sent then, asking only for
      what's still missing;
    - something new, or a question anyone could ask: as with anyone, where they are being known;
    - nothing (a thanks, an "ok" to what staff told them): at most a goodbye;
    - only hello: "Dígame." - or the apology, when it's our turn to answer them (_greet).
    Not while the bot has something of its own going on with them (_taken_up). With no earlier
    conversation to read, their own words tell ("le escribí la semana pasada"), or _came_back does.
    True when taken care of here."""
    kind, text = message.get("type"), _said_in(message)
    if kind not in _SENT_TYPES or not _taken_up(conversation):
        return False
    if kind == "text" and (only_greets(text) or calls(text) or aftercare.announces_question(text)):
        chat = await _chat_before(channel, conversation)  # have they talked with us, are they waiting for us (_greet)
        if chat is not None and chat.looking_for_work() and chat.waits():  # "Busco trabajo", nobody answered - "¿Hola?"
            return _still_about_a_job(channel, conversation, message)
        if chat is not None and chat.ignored() and chat.asked_for_quote() and conversation.stage == "idle":
            _take(channel, conversation, message)  # "¿Hola?" - nobody had answered their request: the bot goes on from it
            await _quote_from_chat(channel, conversation, chat, message, reading)
            return True
        if chat is not None and chat.waits() and ai_match.is_configured():
            await _read_in_chat(conversation, chat)
        return False  # what they want comes next
    chat = await _chat_before(channel, conversation)
    collecting = conversation.is_collecting() and bool(conversation.services or conversation.photos)
    if chat is None or not chat.earlier():
        if kind != "text" or collecting:
            return False
        if not (returning.refers_back(text) or (await _first_look(conversation, text)).earlier):
            known_new = chat is not None and chat.complete  # all of it is there, and there's nothing before today
            return not (known_new or conversation.requests) and await _came_back(channel, conversation, message, text)
        chat = history.Chat([], complete=False)
    if not text and chat.looking_for_work():  # "Busco trabajo" days ago, and now a certificate: about that too
        return _still_about_a_job(channel, conversation, message)
    if kind not in _PHOTO_TYPES | {"text"}:  # a voice note, a file, a location: staff's, if they're talking to them
        if chat.with_person():
            _take(channel, conversation, message)
            _for_staff(channel, conversation, chat)
            return True
        return False
    held = _held.get(conversation.phone) or {}
    by_photo, for_staff = _opened_by_photo(conversation), held.get("for_staff")
    if kind in _PHOTO_TYPES and not text and (held.get("date_step") or (for_staff and for_staff["words"])):
        read = history.Reading(history.PERSON)  # "¿Cuándo podríais limpiar la alfombra que os comenté?" + [foto]: goes with it
    else:
        read = await _read_in_chat(conversation, chat)
    logger.info("[%s] %s has talked with us before - what they want now: %s", channel.id, conversation.phone, read.wants)
    last = conversation.requests[-1] if conversation.requests else None
    with_staff, wants = conversation.is_with_staff(), read.wants
    if wants == history.QUOTE and (with_staff or (for_staff and for_staff["words"])
                                   or (not collecting and _request_of_chat(conversation, chat) is not None)):
        wants = history.PERSON  # staff have what's needed to quote it - or what they wrote just before
    if for_staff and not for_staff["words"] and wants in (history.DATE, history.QUOTE, history.NEW):
        held["for_staff"], held["photo"] = None, bool(chat.unanswered_photos())  # the photo they sent first was for this
    if (wants == history.INFO and not asks_to_start(text) and chat.talked_about(text)
            and not await _new_other_work(conversation, text) and not await _faq_entry(conversation, text)):
        wants = history.PERSON  # no FAQ answers it: not an intake for what they have with us
    if wants == history.INFO and asks_to_start(text) and not chat.opened():
        wants = history.NEW  # "Vi su anuncio, quería información" - nobody has talked to them yet
    if wants == history.DATE:
        _take(channel, conversation, message)
        await _date_from_chat(channel, conversation, chat, read, text)
        return True
    if wants == history.QUOTE:
        if by_photo:  # the photo they've just sent was the one it was waiting for
            await _facts_from_chat(conversation, chat)
        elif collecting:  # what the bot had asked them for: its intake goes on
            conversation.collecting_since = time.time()
        else:
            _take(channel, conversation, message)
            if not await _quote_from_chat(channel, conversation, chat, message, reading):
                _for_staff(channel, conversation, chat)
            return True
        return False
    if wants == history.PERSON:
        if with_staff and kind in _PHOTO_TYPES:
            return False  # another photo for the request staff have: sent on to them (_handle_photo)
        if last is not None and budget.price_stands(last) and budget.asks_amount(text) and _request_of_chat(conversation, chat):
            return False  # "¿Cuánto era?": the price they were sent
        _take(channel, conversation, message)
        _for_staff(channel, conversation, chat, decision=read.decision)
        return True
    if wants == history.GREETING or (wants == history.INFO and asks_to_start(text) and not asks_for_quote(text)):
        _take(channel, conversation, message)
        _hold(channel, conversation, hello_back(text), go_ahead=text)  # "Hola, soy la del sofá" - "Dígame."
        return True
    if wants == history.COURTESY and not by_photo:
        ours = chat.last_ours()
        to_staff = bool(ours) and ours[-1].who == history.STAFF
        thanks = aftercare.thanks_back(text) if to_staff else ""
        if read.decision or thanks:  # "Lo pienso y os digo" - "Gracias" to what staff told them
            _take(channel, conversation, message)
            _hold(channel, conversation, hello_back(text), answer=_answer_to(read.decision) if read.decision
                  else (thanks, aftercare.SAID_GOODBYE))
            return True
        if kind in _PHOTO_TYPES or to_staff:
            logger.info("[%s] %s: nothing to answer: %s", channel.id, conversation.phone, text or f"[{kind}]")
            if hello_back(text):  # "Buenos días, estupendo" + "¿Cómo se paga?": the answer opens with it
                _keep_greeting(channel, conversation, text)
            return True
        return False
    if wants == history.NEW:
        if collecting and not by_photo:  # staff have that one: this is another
            conversation.stage = "idle"
        if chat.prices():  # "Aprovechando que limpiáis el sofá, ¿cuánto cuesta esta butaca?": the butaca
            _current[conversation.phone]["quoted"] = chat.items()
        await _place_from_chat(conversation, chat)
        photos = [] if by_photo or with_staff else chat.unanswered_photos()
        if kind in _PHOTO_TYPES and not text:
            _held_for(channel, conversation)["by_photo"] = True
        elif photos:  # [foto] + "¿Cuánto costaría limpiar esta butaca?": that's the one
            conversation.start_intake()
            await _take_in_earlier(channel, conversation, photos)
    return False


def _still_about_a_job(channel: Channel, conversation: Conversation, message: dict) -> bool:
    """They wrote looking for work before, and what they send now is about that too: where to send the CV (_about_a_job)."""
    text = _said_in(message)
    logger.info("[%s] %s wrote looking for work before - what they send now is about it: %s", channel.id, conversation.phone,
                text or f"[{message.get('type')}]")
    conversation.job_seeker_at, conversation.stage, conversation.files = time.time(), "idle", []
    _hold(channel, conversation, hello_back(text), job=text)
    return True


def _opened_by_photo(conversation: Conversation) -> bool:
    """The intake going on is one a photo alone has just opened, from someone who has talked with us
    before: something new to clean is only a guess - what they write with it says."""
    return conversation.is_collecting() and bool((_held.get(conversation.phone) or {}).get("by_photo"))


def _answer_to(decision: str) -> tuple:
    """What's said to a "lo pienso" or a no, and what conversation.last_courtesy becomes."""
    return budget.REPLIES[decision], aftercare.SAID_GOODBYE if decision == budget.REJECTED else ""


def _take(channel: Channel, conversation: Conversation, message: dict) -> None:
    """The message is answered here: noted in the log, marked as read - and an intake a greeting had
    opened, with nothing in it, or a photo, wasn't one."""
    logger.info("[%s] message from %s: %s", channel.id, conversation.phone, _said_in(message) or f"[{message.get('type')}]")
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    if conversation.is_collecting() and (not (conversation.services or conversation.photos) or _opened_by_photo(conversation)):
        conversation.stage, conversation.services = "idle", []


def _request_of_chat(conversation: Conversation, chat: Optional[history.Chat]) -> Optional[dict]:
    """Their request in the bot, when it's what the chat has been about - nothing else has been named
    in it since. None when there's none, or staff dealt with something else by hand after it."""
    if not conversation.requests:
        return None
    request = _in_question(conversation)
    had = {block["service"] for block in request["services"]}
    return request if chat is None or not had or chat.items(since=_epoch(request["created_at"])) <= had else None


async def _facts_from_chat(conversation: Conversation, chat: history.Chat) -> None:
    """What they told us in the earlier chat, put in the intake as if they'd said it now - the place
    noted as not asked ("de lo que dijo antes en el chat")."""
    found = await history.facts(chat)
    apply_extraction(conversation, found)
    if found.city or found.postal_code:
        conversation.place_from = KNOWN_FROM_CHAT


async def _place_from_chat(conversation: Conversation, chat: history.Chat) -> None:
    """Where they said they were, for something new they ask for: not asked again."""
    if conversation.city or conversation.postal_code or conversation.known_place():
        return
    found = await history.facts(chat)
    if found.city or found.postal_code:
        conversation.chat_place = {"city": found.city, "postal_code": found.postal_code, "province_hint": found.province,
                                   "in_main_city": found.in_main_city, "address": found.area, "quoted": bool(chat.prices())}
        if conversation.is_collecting():
            conversation.use_known_place()


async def _from_chat(conversation: Conversation, chat: history.Chat, text: str, said: Optional[Extraction] = None) -> dict:
    """The request for what they talked about with staff (quote.from_chat): what the chat has and what
    they say now (`said`), what the bot was collecting if staff took that up by hand - and the price
    staff gave them."""
    if not (conversation.is_collecting() and conversation.services):
        conversation.start_intake()
    if chat.turns:
        await _facts_from_chat(conversation, chat)
    if said is not None:
        apply_extraction(conversation, said)
    record = quote.from_chat(conversation, text, chat.seen())
    price, turn = await history.price(chat, record)
    if price:
        budget.record_price(record, price, turn.text, turn.at)
    elif conversation.pending_price:
        budget.record_price(record, conversation.pending_price, conversation.pending_price.get("text") or "")
    return record


async def _date_from_chat(channel: Channel, conversation: Conversation, chat: history.Chat, read: history.Reading,
                          text: str) -> None:
    """They want done what they talked about with staff: the date step, on their request in the bot or
    on one opened for it."""
    said = await _first_look(conversation, text)
    request = _request_of_chat(conversation, chat)
    if request is None or (conversation.is_collecting() and conversation.services):
        request = await _from_chat(conversation, chat, text, said)
        conversation.requests = (conversation.requests + [request])[-10:]
        conversation.adding_to = conversation.pending_price = None
        for block in conversation.services:
            block.sent = True  # staff have it - in the chat
        conversation.stage = "ready"
    when = said.when_needed or read.when
    if when:
        _note_when(conversation, request, when, text)
    asks = budget.asks_for_date(text) or "?" in text
    budget.record_answer(request, budget.ACCEPTED, None, text)
    odoo_sync.answer_given(conversation, request, wants_date=asks)
    _date_step(channel, conversation, request, text, hello_back(text), asks=asks, answered=False, accepted=True,
               when=when, late=_is_late(conversation, chat, text))


async def _quote_from_chat(channel: Channel, conversation: Conversation, chat: history.Chat, message: dict,
                           reading: Optional[asyncio.Task]) -> bool:
    """A quote left half-way - the photo or the city hadn't come - goes on from where it was: what they
    told us and the photos they sent count as if they came now, and only what's missing is asked.
    The client's message about the method isn't sent again. False - nothing said - when they've told us or
    shown us what it is and the bot can't tell it: not asked again, it's staff's."""
    before = copy.deepcopy(conversation)
    conversation.start_intake()
    await _facts_from_chat(conversation, chat)
    if not conversation.services and message["type"] == "text" and (chat.photos() or any(t.who == history.STAFF for t in chat.latest())) \
            and not (services.detect_services(_said_in(message)) or (await _first_look(conversation, _said_in(message))).services):
        conversation.__dict__.update(before.__dict__)
        return False
    await _take_in_earlier(channel, conversation, chat.photos())
    conversation.told_before = [key for key, _, text in services.PROCESS_INFO if chat.told(text)]
    conversation.last_asked = chat.asked()  # "¿En qué ciudad está?", by hand: their message is read as its answer
    conversation.last_asked_details = details_asked(conversation, conversation.last_asked)
    if chat.photo_just_asked():
        conversation.photo_asked = sorted(chat.items()) or services.detect_services(_said_in(message))
    if message["type"] in _PHOTO_TYPES:
        await _handle_photo(channel, conversation, message, reading)
    else:
        await _handle_intake_reply(channel, conversation, _said_in(message), requested=True)
    return True


async def _take_in_earlier(channel: Channel, conversation: Conversation, media: list) -> None:
    """Photos they sent before, as the request's own: the AI reads them (all at once), and staff get
    them with the notice. They're taken as they are: no other is asked for because one cuts the sofa off."""
    media = media[-_EARLIER_PHOTOS:]
    readings = [_start_reading_photo(channel, {"type": m["kind"], m["kind"]: m}, _asked_for(conversation)) for m in media]
    for item, task in zip(media, readings):
        conversation.photos += 1
        if item["kind"] == "image" and item.get("id"):
            conversation.photo_media.append({"id": item["id"], "mime_type": item.get("mime_type")})
        if task:
            await _read_photo(conversation, task)
    if media:
        conversation.earlier_photos = conversation.photos
        logger.info("[%s] %s: %d photo(s) they sent before taken in", channel.id, conversation.phone, len(media))


def _for_staff(channel: Channel, conversation: Conversation, chat: Optional[history.Chat] = None,
               line: str = aftercare.CONTACT, resume: bool = False, decision: Optional[str] = None, left: bool = False,
               phone_call: bool = False) -> None:
    """The message being handled is for staff to answer: the customer is told that someone will - once
    they stop writing, one reply to the burst (_say_for_staff) - and staff that they're waiting.
    `chat`: their earlier conversation, when it's about that; `line`: what they're told; `resume`:
    with what the bot was asking them after it; `decision`: they call off what they had with us, or say
    yes to a day of ours (history.Reading); `left`: they give up on the quote being collected (_give_up);
    `phone_call`: they ask us to phone them (_call_back)."""
    held, message = _held_for(channel, conversation), _current[conversation.phone]["message"]
    hello = hello_back(_said_in(message))
    if hello and not _greeting_in(held["opener"]):
        held["opener"] = hello
    said = history.in_words(history.Turn(time.time(), history.CUSTOMER, *history.content(message)), private=False)
    before = held.get("for_staff") or {}
    held["for_staff"] = {"texts": before.get("texts", []) + [said], "chat": before.get("chat") or chat,
                         "line": before.get("line") or line, "resume": before.get("resume", resume) and resume,
                         "thanks": before.get("thanks") or held["photo"]
                         or message.get("type") in _PHOTO_TYPES | {"location", "document"},
                         "words": before.get("words") or bool(_said_in(message)), "decision": decision, "left": left,
                         "phone_call": before.get("phone_call") or phone_call,
                         "late": before.get("late") or _is_late(conversation, chat, _said_in(message))}
    held["go_ahead"] = held["by_photo"] = None
    if settings.reply_wait_seconds <= 0:
        _say_held(channel, conversation, held)


def _waiting(conversation: Conversation) -> dict:
    """Since when they wait for staff to write to them: {"said_at": we told them someone will, "told_at":
    staff were told}. {} once staff have written - or when that was another time (ODOO_STAFF_CHAT_DAYS)."""
    waiting = conversation.waiting or {}
    latest = max(waiting.get("said_at") or 0, waiting.get("told_at") or 0)
    return waiting if time.time() - latest < settings.odoo_staff_chat_days * 86400 else {}


def _say_for_staff(channel: Channel, conversation: Conversation, texts: list, greeting: str = "", thanks: bool = False,
                   line: str = aftercare.CONTACT, resume: bool = False, chat: Optional[history.Chat] = None,
                   request_id: Optional[str] = None, late: bool = False, decision: Optional[str] = None, left: bool = False,
                   phone_call: bool = False, **_) -> None:
    """"En breve un comercial se pondrá en contacto con usted." - said once: what they add right after
    reading it is kept in mind, in other words; later, with nobody having written to them since - or
    to the request they sent us, or to what they'd written before (`late`) - we apologise for the wait.
    Staff are told (staff.notify_waiting), again after an hour. An appointment they call off (`decision`) -
    or a quote they give up on half-way (`left`: the intake ends there): "Entendido...", and staff are told; a
    yes to the day staff proposed, or the address they asked for: "Muy bien. En breve se lo confirmaremos."; asked
    to phone them (`phone_call`): "En breve un comercial le llamará." - once, and staff are told to call."""
    now, text = time.time(), "\n".join(texts)
    said_at, told_at = (_waiting(conversation).get(key) or 0 for key in ("said_at", "told_at"))
    if not told_at and conversation.requests:  # they got the request, and haven't written since
        got_it = _epoch(conversation.requests[-1]["created_at"])
        told_at = got_it if returning.staff_wrote_at(conversation) <= got_it else 0
    called_off = decision in budget.REPLIES
    call_told = phone_call and aftercare.CALL_SOON in conversation.last_reply  # "¿Me llamáis?" again, right after it
    tell = called_off or (phone_call and not call_told) or now - told_at >= _TELL_AGAIN_SECONDS
    if said_at:
        late = now - said_at >= _SAID_LATELY_SECONDS or all(map(calls, texts))
    else:
        late = late or (bool(told_at) and tell)
    courtesy = ""
    if called_off:
        reply, courtesy = _answer_to(decision)
        reply = "" if reply in conversation.last_reply else reply
    elif late:
        reply, said_at = f"{aftercare.SORRY} {aftercare.CALL_SOON}" if phone_call else aftercare.CONTACT_AGAIN, now
    elif phone_call:
        reply, said_at = "" if call_told else aftercare.CALL_SOON, now
    elif not said_at:
        reply, said_at = aftercare.CONFIRM_SOON if decision == budget.ACCEPTED else line, now
    else:  # they've just read it
        reply = aftercare.passed_on(text)
        if reply == aftercare.QUESTION_PASSED_ON and reply in conversation.last_reply:
            reply = aftercare.ALSO_PASSED_ON
        reply = "" if reply in conversation.last_reply else reply
    if reply:
        reply = lines(_THANKS_OPENER if thanks else "", reply)
        _send_reply(channel, conversation, _greeted(greeting, _with_resume(conversation, reply) if resume else reply), courtesy)
    conversation.waiting = {"said_at": said_at, "told_at": now if tell else told_at}
    logger.info("[%s] %s is waiting for staff%s: %s", channel.id, conversation.phone, "" if tell else " (they know)", text)
    if tell:
        why = staff.LEFT if left else staff.CALLED_OFF if called_off else staff.CALL if phone_call else staff.WAITING
        run_alongside(_tell_staff_waiting(channel, copy.deepcopy(conversation), text, chat, request_id, why))
    if left:
        conversation.finish_request()


async def _tell_staff_waiting(channel: Channel, conversation: Conversation, text: str, chat: Optional[history.Chat],
                              request_id: Optional[str], why: str) -> None:
    """The notice, with what's known of their job: their request in the bot, what the chat has, or what
    the bot has of it so far. `conversation` is a copy: nothing here goes into the customer's record."""
    collecting = conversation.is_collecting() and bool(conversation.services) and not conversation.adding_to
    request = next((r for r in conversation.requests if r["id"] == request_id), None)
    if request is None and chat is None and not collecting and not conversation.has_request_with_staff():
        chat = await history.read(channel, conversation, {})  # "¿Hola?": what it's about is in there
        chat = chat if chat is not None and chat.earlier() else None
    if request is None and not collecting:
        if chat is not None:
            request = _request_of_chat(conversation, chat)
        elif conversation.has_request_with_staff() and conversation.requests:
            request = conversation.requests[-1]
    if request is None and chat is not None:
        before = copy.deepcopy(conversation)
        try:
            request = await _from_chat(conversation, chat, text)
        except Exception:  # noqa: BLE001 - whatever can't be read of the chat, staff are told
            logger.exception("[%s] %s: their earlier chat couldn't be read - staff told without it", channel.id,
                             conversation.phone)
            conversation = before
    if request is None:
        if not conversation.is_collecting():
            conversation.start_intake()
        request = quote.build(conversation)
    staff.notify_waiting(channel, request, text, why)


async def _came_back(channel: Channel, conversation: Conversation, message: dict, text: str) -> bool:
    """A customer the bot has no request of nor an earlier chat to read (a 360dialog number: it has
    what has passed since the bot was there), coming back to go ahead with what they talked about
    with staff before: "Sí, quiero el servicio", "Al final sí lo hacemos", "¿Cuándo podrían
    venir?". Answering "¿Qué desea lavar?" there "no queda bien" (the client, 2026-12-08): a
    request is opened for what they talked about (quote.from_chat) and it takes the date step like
    any other: "Muy bien. ¿Para cuándo lo necesitaría?", and staff are told, to give the date.
    The AI reads whether the message comes back to something (app/budget.py read_return),
    knowing what we know of them (app/returning.py). True when taken care of here."""
    if not _might_continue(conversation, text):
        return False
    if await _new_other_work(conversation, text):
        return False  # "Me interesa una limpieza de ventanas": something to ask for, not to come back to
    read = await budget.read_return(text, returning.situation(conversation))
    if read.decision != budget.ACCEPTED:
        return False
    logger.info("[%s] %s comes back to what they talked about before - no request in the bot: one is opened",
                channel.id, conversation.phone)
    _take(channel, conversation, message)
    await _date_from_chat(channel, conversation, history.Chat([], complete=False),
                          history.Reading(history.DATE, read.when), text)
    return True


def _might_continue(conversation: Conversation, text: str) -> bool:
    """Whether a message from a customer with no request in the bot could come back to an
    earlier conversation - worth the AI's reading. Not what any first message is: a bare
    "gracias" / "ok", asking for information or a quote when we don't know them ("Quería
    información"), something to clean named as a new request ("Quiero limpiar un sofá"), a
    question for the FAQ ("¿Hacen factura?") - unless it says yes or asks for a date
    ("¿Cuándo podrían venir?")."""
    if is_acknowledgement(text):
        return False
    if budget.says_yes_in_words(text) or budget.asks_for_date(text):
        return True  # "Sí, quiero el servicio", "Al final sí lo hacemos": the AI judges
    if asks_to_start(text) and not returning.known(conversation):
        return False
    if services.detect_services(text) and (looks_like_order_intent(text) or asks_for_quote(text)):
        return False
    return "?" not in text


def _date_step(channel: Channel, conversation: Conversation, request: dict, text: str, hello: str, asks: bool,
               answered: bool, accepted: bool = False, moved_on: bool = False, when: Optional[str] = None, late: bool = False) -> None:
    """They want it done - a yes to the price (`accepted`), asking for a date (`asks`), or
    the answer to "¿Para cuándo...?" (`answered`) - and the date is staff's, given by hand.
    `when`: the day they say with it; `late`: they've been waiting for us to tell them. Recorded now; said - and staff told - once the customer
    stops writing (_hold): "Ok" + "Para el viernes" sent together get one reply and one notice
    with the when, not "¿Para cuándo...?" right after they said it (_say_date_step)."""
    came_back = not conversation.has_request_with_staff()  # closed: days later
    if came_back:
        budget.forget_old_when(request, _epoch(request["created_at"]))
    budget.record_date_request(request, text)
    step = {"request": request["id"], "asks": asks, "answered": answered, "accepted": accepted, "moved_on": moved_on,
            "when": when, "text": text, "hello": hello, "came_back": came_back, "late": late}
    if settings.reply_wait_seconds <= 0:
        _say_date_step(channel, conversation, step)
        return
    held = _held_for(channel, conversation)
    before = held.get("date_step")
    if before:  # the burst's earlier message was one too
        step.update({key: before[key] or step[key] for key in ("asks", "answered", "accepted", "came_back", "when", "hello", "late")})
        step["text"] = f"{before['text']}\n{text}"  # "¿Podrían venir el jueves?" + "Sobre las 12": staff get both
    held["date_step"] = step


def _say_date_step(channel: Channel, conversation: Conversation, step: dict, greeting: str = "") -> bool:
    """The date step's reply (True when one was sent):
    - staff are told (staff.notify_date_request) - again once the when comes if the first
      notice didn't have it, or when the customer comes back to it after the request
      closed; not for a second "¿ya tienen fecha?" otherwise;
    - a date request always gets "Vamos a revisar disponibilidad y en un momento le
      indicamos." - with "¿Para cuándo lo necesitaría?" when that isn't known or asked
      yet (asked days before and never answered: again). To one who has been waiting for our
      answer ("Le digo mañana", and nobody did): "Disculpe la espera. Vamos a revisar...", and nothing asked;
    - a yes gets "Muy bien. ¿Para cuándo lo necesitaría?", or with the when known "Muy
      bien. Vamos a revisar disponibilidad..."; the answer to our question "Muy bien.
      Vamos a revisar disponibilidad...";
    - told that already, and staff haven't written to them since: it isn't said again. The when
      they add gets "Muy bien, lo tendremos en cuenta."; "¿Ya tienen fecha?", what anyone waiting
      for staff is told (_say_for_staff).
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
    wrote = returning.staff_wrote_at(conversation)
    if not staff_on_it and budget.should_tell_staff(request, wrote, step["came_back"]):
        staff.notify_date_request(channel, request, step["text"])
        budget.mark_staff_told(request)
        conversation.waiting = {**_waiting(conversation), "told_at": time.time()}
    logger.info("[%s] %s wants a date%s", channel.id, conversation.phone, f" - needs it {when!r}" if when else "")
    ours = step["answered"] and asked and asked["by"] == budget.BOT and (conversation.human_active_at or 0) <= asked["at"]
    if conversation.is_paused() and not ours and (step["moved_on"] or not (step["accepted"] or step["asks"])):
        return False  # staff are talking to them about it
    if budget.still_checking(request, wrote) and (when or not step["came_back"]):
        if not step["when"]:
            _say_for_staff(channel, conversation, step["text"].split("\n"), greeting or step["hello"], request_id=request["id"])
            return True
        reply = _NOTED_OPENER if budget.WHEN_NOTED in conversation.last_reply else budget.WHEN_NOTED
    elif step["asks"]:
        if when or step["late"] or (asked and not step["came_back"]):  # known, or just asked (by us or staff): not asked again
            reply = budget.CHECKING_AVAILABILITY
        else:
            reply = lines(budget.CHECKING_AVAILABILITY, budget.WHEN_QUESTION)
            budget.mark_when_asked(request, budget.BOT)
    elif when:
        reply = f"Muy bien. {budget.CHECKING_AVAILABILITY}"
    elif staff_asked:
        return False  # staff asked "¿Para cuándo...?" themselves: the chat doesn't get it twice
    else:
        reply = budget.ASK_WHEN
        budget.mark_when_asked(request, budget.BOT)
    if step["late"] and budget.CHECKING_AVAILABILITY in reply:
        reply = f"{aftercare.SORRY} {budget.CHECKING_AVAILABILITY}"
    _send_reply(channel, conversation, _greeted(greeting or step["hello"], reply))
    if budget.CHECKING_AVAILABILITY in reply:
        budget.mark_checking_said(request)
        conversation.waiting = {**_waiting(conversation), "said_at": time.time()}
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


def _note_when(conversation: Conversation, request: dict, when: str, text: str) -> None:
    budget.record_when(request, when, text, _epoch(request["created_at"]))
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
                    fallback=None, courtesy=None, go_ahead=None, answer=None, reply=False, price=False)
    message_id = None
    if settings.enable_buttons:
        send_button_message(channel, conversation.phone, body,
                            [(_HUMAN_HANDOFF_BUTTON_ID, _HUMAN_HANDOFF_BUTTON_TITLE)])
    else:
        message_id = send_text_message(channel, conversation.phone, body)
    conversation.last_courtesy = courtesy
    conversation.last_reply = body
    aftercare.note_said(conversation, body)
    history.note_reply(channel, conversation.phone, body, message_id)
    return message_id


def _to_remind(conversation: Conversation) -> bool:
    """It's time for the next day's reminder (app/reminder.py) and it's their turn: the bot has asked them for something
    that hasn't come - in its questions, or in the FAQ's answer ("...con las medidas y una foto te damos precio", "¿sobre
    qué es su pregunta?"). Not with staff writing to them by hand, nor once we've told them someone will write or call -
    it's our turn, then -, nor when they've said they'll send it some other day."""
    if conversation.reminded_at or conversation.another_day or not reminder.is_due(conversation.last_message_sent_at, time.time()):
        return False
    if conversation.is_paused() or _waiting(conversation).get("said_at"):
        return False
    if conversation.is_collecting():
        return bool(conversation.last_asked) and next_question(conversation) is not None and not _staffs(conversation)
    with_person = time.time() - returning.staff_wrote_at(conversation) < settings.odoo_staff_chat_days * 86400
    said = conversation.last_reply
    return conversation.stage == "idle" and not with_person and (asks_them(said) or CLARIFY_SERVICE_MESSAGE in said)


async def _remind(phone: str) -> Optional[bool]:
    """Remind a customer, once, of what they haven't sent us, if it's time (app/reminder.py run) - on the number they last
    wrote to. True when it's sent, False when it wasn't accepted, None when there's nothing to remind them of."""
    if not _to_remind(conversations.load(phone)):  # a look: most have nothing pending
        return None
    async with conversations.lock(phone):  # they may be writing just now: judged again after that
        conversation = conversations.load(phone)
        channel = get_channel(conversation.last_channel or (conversation.channels[0] if len(conversation.channels) == 1 else ""))
        if channel is None or not channel.enabled or not _to_remind(conversation):
            return None
        body = reminder.text()
        message_id = send_text_message(channel, phone, body)
        if message_id is None:  # not "", no answer: it may have gone out, and twice would be worse than not at all
            logger.error("[%s] the next day's reminder to %s wasn't accepted", channel.id, phone)
            return False
        logger.info("[%s] %s hasn't sent what we asked for: reminded", channel.id, phone)
        if not conversation.is_collecting():  # the FAQ's answer asked for it: what they send now is for a quote
            about = services.detect_services(conversation.last_reply)
            conversation.start_intake(about if len(about) == 1 else [])
        conversation.reminded_at = time.time()
        if counts_from_today(conversation.when_needed or ""):  # "mañana", said yesterday: asked again once they have the price
            conversation.when_needed = None
        conversation.last_reply, conversation.last_courtesy, conversation.resumed = body, "", ""
        conversation.line_counts.setdefault(_WAITING_KEY, 1)  # "Quedamos a la espera de la foto..." would say it twice
        history.note_reply(channel, phone, body, message_id)
        conversations.save(conversation)
    return True


async def _ai_fallback_entry(text: str, topic: Optional[str], strict: bool, about: str = "",
                             quoting: bool = False) -> Optional[dict]:
    """The FAQ entry the AI picks, when local matching finds nothing or isn't sure - once its answer has been
    read too: whether it says what they ask (ai_match.ai_answers).
    No-op without an API key; raises ai_match.Unavailable when the AI can't be asked.
    strict=True stays within `topic` (and the general entries) only; otherwise tries
    `topic` first (faster) then the full catalog. `about`, `quoting`: see ai_match.ai_select_entry_id."""
    if not ai_match.is_configured():
        return None

    for candidates in [get_candidates(topic)] if strict else [get_candidates(topic), get_candidates(None)] if topic else [get_candidates(None)]:
        picked_id = await ai_match.ai_select_entry_id(text, candidates, current_topic=topic, about=about, quoting=quoting)
        entry = get_entry_by_id(picked_id) if picked_id else None
        if entry and await ai_match.ai_answers(text, entry["questions"][0], entry["answer"]):
            return entry
        if entry:
            logger.info("%r doesn't answer %r - not used", picked_id, text)
    return None


async def _handle_customer_message(channel: Channel, message: dict, profile_name: Optional[str]) -> None:
    if not first_time_seen(message["id"]):
        return  # a retried webhook delivery

    sender = message["from"]
    number = _message_numbers[sender] = _message_numbers.get(sender, 0) + 1  # on arrival: see _held
    message = _by_content(message)
    history.note(channel, sender, history.CUSTOMER, message)
    # someone looking for work sends a certificate, their CV as a picture - not something to clean: not read
    unread = message.get("type") == "image" and _looking_for_work(conversations.load(sender))
    reading = None if unread else _start_reading_photo(channel, message)
    try:
        async with conversations.lock(sender):
            conversation = conversations.load(sender)
            # the next day's reminder doesn't break the silence: it's about what we'd asked them before it
            quiet_since = conversation.last_asked_at if reminded(conversation) else conversation.updated
            _current[sender] = {"message": message, "quiet": time.time() - quiet_since}
            odoo_sync.resume(conversation)  # an Odoo sync that failed earlier
            if profile_name:
                conversation.name = profile_name
            if message.get("type") in _SENT_TYPES:
                conversation.last_message_sent_at, conversation.last_channel = _timestamp(message), channel.id
            if channel.id not in conversation.channels:
                conversation.channels.append(channel.id)
            await returning.look_up(conversation)  # a client from before? (their contact in Odoo - once a week)
            try:
                await _process_customer_message(channel, conversation, message, reading)
            finally:
                _answers.pop(sender, None)
                _current.pop(sender, None)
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
    if message.get("type") == "text" and not conversation.is_paused() and asks_for_call(_said_in(message)):
        await _call_back(channel, conversation, message)
        return
    if await _follow_up(channel, conversation, message):
        return
    if conversation.is_paused() and not (message.get("type") == "text" and _own_question_pending(conversation)):
        logger.info("[%s] staff replied to %s by hand recently - bot quiet, skipping auto-reply", channel.id, sender)
        await _note_while_paused(channel, conversation, message, reading)
        return
    if not conversation.is_paused() and await _back_to_chat(channel, conversation, message, reading):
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

    if reminded(conversation) and _answers_reminder(channel, conversation, text, hello):
        return

    if only_greets(text) or calls(text):
        _greet(channel, conversation, text)
        return

    if aftercare.announces_question(text):  # "Hola, una consulta" - they're about to ask it
        # "Dígame." invites them to ask - once the burst ends: a question held from it ("Hola" +
        # "Una consulta" -> "¿Qué desea lavar?...") would talk over them, and if they ask it in the
        # same burst ("...¿Hacen factura?"), the answer is the reply
        _hold(channel, conversation, hello, go_ahead=text)
        return

    if asks_to_start(text) and not conversation.has_request_with_staff():
        # "Buenos días, quería información", "Quiero presupuesto": what to clean and where, as staff ask it - where,
        # only if it isn't in it ("...el servicio de limpieza en Madrid")
        starts = not conversation.is_collecting()
        if starts:
            conversation.start_intake()
        if not conversation.services:
            city, area = known_place(text)
            told = apply_extraction(conversation, Extraction(city=city, area=area), add_services=False)
            _no_photo(conversation, text, Extraction())
            _hold(channel, conversation, hello or ("" if starts or told else _NOTED_OPENER), force=True, unanswered=not (starts or told))
            return

    if conversation.is_collecting() and not _staffs(conversation):
        if is_acknowledgement(text) and not answers_yes_no(conversation, text) \
                and not (awaits_photo(conversation) and says_photo_sent(text)):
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
            if entry:
                if conversation.is_collecting():  # "Estoy en Coín, ¿cuánto tarda en secarse?" - "Un sofá de 3 plazas"
                    apply_extraction(conversation, await _read(conversation, text))
                answer = without_asking(entry["answer"], given_already(conversation)) or entry["answer"]
                _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, answer)))
                _remember_answer(conversation, answer)
                return
        # no service named, or nothing the FAQ has on it ("¿Hacen presupuestos por WhatsApp?" - "Para un sofá"): a fresh message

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
            if conversation.requests:
                _note_when(conversation, conversation.requests[-1], text, text)
                odoo_sync.when_given(conversation, conversation.requests[-1], text)
            _send_reply(channel, conversation, _greeted(hello, aftercare.PASSED_ON))
            return
    elif await _asks_for_it(conversation, text):
        # "I want to clean X" / "how much for X" - start collecting what's needed to quote it
        if await _start_intake(channel, conversation, text, quote=True):
            return
    elif "?" not in text:
        # no item named, but the start of a request: the details of the item the chat is
        # about ("De 135, en Sevilla" after an answer about mattresses), or just where they
        # are ("Estoy en Sevilla") - not a question for the FAQ to guess at
        item = _item_described(conversation, text)
        if (item or place_only(text)) and await _start_intake(channel, conversation, text, item=item):
            return

    last = conversation.requests[-1] if conversation.requests else None
    if last is not None and (asks_for_quote(text) or budget.asks_amount(text)) \
            and (not conversation.is_collecting() or conversation.adding_to):
        # "¿cuánto me costaría?", "¿ya tienen el presupuesto?", "¿Cuánto era?" about their request - also once it
        # closed (REVIEW_PAUSE_DAYS): the price is staff's to give; once given, it's the answer. "¿Cuánto era?" asks for a
        # quote no more than "¿Cuánto le debo?" does: read as a question for the FAQ, it got how sofas are priced
        if not budget.price_given(last) or conversation.adding_to:  # an item being added: not priced yet
            # a request opened for what they talked about with staff in the chat: its price is there, not here -
            # nor is that of work a specialist will talk to them about. An hour on, staff are told they're waiting
            elsewhere = not conversation.adding_to and not _awaits_price(last)
            said = aftercare.QUESTION_PASSED_ON if elsewhere else aftercare.WITH_STAFF
            _for_staff(channel, conversation, line=said, resume=True)
            return
        await _answer_question(channel, conversation, text, hello, priced=last)
        return

    await _answer_question(channel, conversation, text, hello)


def _answers_reminder(channel: Channel, conversation: Conversation, text: str, hello: str) -> bool:
    """The next day's reminder doesn't say what we're waiting for: asked which information, or told to go on ("¿Qué
    información?", "Sí"), everything that's missing is asked again - after who we are, to "¿Quién es?". "No, gracias" ends it
    there. Anything else - "Vale", "Luego te la mando", where they are, a question - is taken as always: False."""
    if _staffs(conversation) or answers_yes_no(conversation, text):  # "Sí" to "¿Tiene chaise longue?"
        return False
    if turns_down(text, bare=True):
        _give_up(channel, conversation, text)
        return True
    who = reminder.asks_who(text)
    if who or (reminder.asks_which(text) and not says_photo_sent(text)):
        _hold(channel, conversation, lines(hello, reminder.WHO_WE_ARE if who else ""), force=True, full=True)
        return True
    return False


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
    about it: they're told where to send it (jobs.reply) once a day, when they stop writing (_hold), and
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
    if only_greets(text) or calls(text) or is_acknowledgement(text) or aftercare.announces_question(text):
        return Extraction()
    if not _looking_for_work(conversation) and (asks_to_start(text) or only_when(text) or _asked_as_in_faq(conversation, text)):
        return Extraction()
    return await _read(conversation, text)


async def _asks_for_it(conversation: Conversation, text: str) -> bool:
    """Whether a message asks us to clean something it names - "Quiero limpiar una alfombra de 2x3, no tiene manchas",
    "Quería cita para mi sofá", "¿Cuánto costaría...?" - and doesn't ask something about it for the FAQ ("Las manchas
    de café salen del sofá"). As the AI reads it: a list of words ("manchas", "cita", "domicilio"...) took one in
    twenty for questions, and lost what they told us; the words tell only without the AI, or when what the message
    opens with is all the AI could take for a question (without_opening). "¿Limpiáis alfombras?", "Hola, hacéis limpieza de
    sofás a domicilio?" ask for it too: staff say "sí" and ask for the city and a photo - the FAQ, with no such question,
    gave the nearest one's answer, on leather or on how the price is worked out - and so does "¿Me podríais limpiar una
    alfombra?", for all its "?"."""
    if await _asks_if_we_do(conversation, text):
        return True
    named, own = bool(services.detect_services(text)), without_opening(text)
    parsed = await _reading_of(conversation, text)
    no_question = parsed.get("pregunta") is False if parsed is not None else asks_if_possible(own)
    if "?" in own and not asks_for_quote(text) and not no_question or _asked_as_in_faq(conversation, text):
        return named and asks_for_quote(text)
    if parsed is not None and not named:  # "quiero limpiar mi sova": the AI knows
        named = any(key != services.OTHER for key in extraction_from_ai(parsed, text).services)
    if not named or asks_for_quote(text) or no_question:
        return named
    return looks_like_order_intent(own) if parsed is None or own != text else parsed.get("pregunta") is not True


async def _asks_if_we_do(conversation: Conversation, text: str) -> bool:
    """"¿Limpiáis alfombras?", "¿Hacéis limpieza de tapicerías?" - of nothing that's for a specialist."""
    said = await _first_look(conversation, text)
    return said.asks_service and services.OTHER not in said.services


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
    """The question and the FAQ entry share a telling word other than "price" ("¿El precio incluye
    IVA?" and "¿El IVA está incluido...?" - not "limpiar" or "sofá"): the entry answers something
    about the price, not what it is."""
    words = set(normalize_text(text).split()) - _PRICE_WORDS - COMMON_STEMS
    return any(words & set(normalize_text(question).split()) for question in entry["questions"])


def _quoting(conversation: Conversation) -> bool:
    """The bot is collecting what's needed to quote something of theirs."""
    return conversation.is_collecting() and not _staffs(conversation) and bool(conversation.open_blocks())


def _greeted(hello: str, body: str) -> str:
    """The reply, opening with the greeting the customer's message opened with - on a line
    of its own (client, 2026-12-01: "Buenas noches / En qué ciudad se encuentra? / ...").
    The body is left as it is: it may be the client's own FAQ answer."""
    return f"{hello}\n{body}" if hello and not is_greeting(body) else body


async def _about_area(channel: Channel, conversation: Conversation, text: str, hello: str) -> bool:
    """They ask whether we work where they are - "¿Trabajáis en Málaga?", "Hola, venís a Coín?" - or where we do: as
    staff answer it, "Sí." and what they'd like cleaned - the place known from then on -, or where they are. A place the
    price sheet doesn't have, once something is going on, is for staff to answer. The FAQ only has where bedbugs are
    treated: that, when it's about them. True when that's what it was."""
    asked, said = area_asked(text), await _first_look(conversation, text)
    items = [key for key in dict.fromkeys([*said.services, *services.detect_services(text)]) if key != services.OTHER]
    if not (said.asks_area or asked is not None) or "bedbugs" in items or (not items and conversation.topic == "chinches"):
        return False
    said = replace(said, city=said.city or asked or None, when_needed=None, declined=[], unknown={},
                   services={key: said.services.get(key, {}) for key in items})
    named = bool(said.city or said.postal_code)
    go, refused = _goes_to(said, items), locations.not_served(locations.resolve(said.city, said.postal_code, said.province))
    starts, unknown = conversation.stage == "idle", not (conversation.city or conversation.postal_code)
    if starts or (conversation.is_collecting() and not _staffs(conversation)):
        if starts:
            conversation.start_intake()
        apply_extraction(conversation, only_missing(conversation, said, adds=True))
        _remember_topic(conversation)
        if go or starts or (unknown and refused):
            _hold(channel, conversation, lines(hello, _YES if go else ""), force=True, full=starts)
            return True
        if unknown and not named:  # "¿En qué zonas estáis?", having asked them where they are
            _send_reply(channel, conversation, _greeted(hello, CITY_QUESTION))
            return True
    elif go:
        _send_reply(channel, conversation, _greeted(hello, _YES))
        return True
    if refused:
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, _NOT_SERVED_MESSAGE.format(place=refused))))
    else:
        _for_staff(channel, conversation, line=aftercare.QUESTION_PASSED_ON, resume=True)
    return True


def _goes_to(said: Extraction, items: list) -> bool:
    """Whether the price sheet has the place they say, and what they want is done there."""
    location = locations.resolve(said.city, said.postal_code, said.province)
    return location.zone is not None and not location.no_service and not any(locations.service_limit(key, location) for key in items)


async def _keep_what_it_tells(conversation: Conversation, text: str) -> None:
    """A question that says what they have or where they are - "Tengo una alfombra de 2x3 con una mancha de café, ¿sale?",
    "Estoy en Coín, ¿hacéis factura?" - starts their request: what it tells is kept, and the answer ends with what we
    still need (_with_resume), as staff do. Not one about cleaning in general ("¿Se limpian los sofás de piel?"), nor
    from someone with an earlier conversation with us."""
    if conversation.stage != "idle" or _talked_before(conversation) or _looking_for_work(conversation):
        return
    said = await _read(conversation, text)
    said.services.pop(services.OTHER, None)
    if not (said.city or said.postal_code or (said.services and speaks_of_own(text))):
        return
    location = locations.resolve(said.city, said.postal_code, said.province)
    if location.no_service or any(locations.service_limit(key, location) for key in said.services):
        return  # "¿Tratáis las chinches en Madrid?" - the answer is that we don't: nothing to ask them
    conversation.start_intake()
    apply_extraction(conversation, said)


async def _answer_question(channel: Channel, conversation: Conversation, text: str, hello: str,
                           priced: Optional[dict] = None) -> None:
    """The FAQ's answer. With none: a question about something we clean is answered the
    way staff do, by collecting what's needed to quote it ("¿Hacen limpieza de colchones
    a domicilio?" -> "¿En qué ciudad...?"); asked the price while it's being collected: "En cuanto nos lo diga, le daremos
    el precio." with what's missing; a clear question no answer covers goes to staff ("Lo consultaremos y en breve le
    responderemos."), and so does the rest while they have the request. What fits nothing gets what to clean and where, if it's
    the first thing they write, as staff ask it; otherwise it's asked again in other words.
    An answer during the questions is followed by them (_with_resume): "Necesito limpiar varias alfombras y quisiera saber si
    la limpieza se hace en el hogar o en sus instalaciones" gets where, then the city, the measurements and the material
    (the client, 2026-12-11: "No sé por qué le ha dicho cómo se lava").
    `priced`: a price question about a request staff have priced - only a general answer
    fits ("¿El precio incluye IVA?"); a service's price answer ("el precio varía según el
    tamaño... envíenos una foto") is for before the price, so the answer is the price they
    were given. What it tells besides is kept (_keep_what_it_tells, _handle_intake_reply): told the size and asked
    for it again - "las medidas ya están arriba" (the client, 2026-12-10). Nor does the answer ask for what they've
    given us ("Nos pasas las medidas y te damos presupuesto": without_asking); if that's all it says, it isn't one."""
    if priced is None and await _about_area(channel, conversation, text, hello):
        return
    if priced is None and await _asks_if_we_do(conversation, text):  # ... what staff have already, or nothing new
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, _YES)))
        return
    entry, repeat = await _faq_entry(conversation, text), False
    current_topic = conversation.topic = detect_topic_mention(text) or conversation.topic
    if entry and priced is not None and (entry["topic"] != GENERAL_TOPIC or not _beyond_price(text, entry)):
        entry = None  # "¿ya tienen el presupuesto?" asks for the price, not about payment terms
    if entry and entry["topic"] != GENERAL_TOPIC and _about_specialists_work(conversation, text):
        entry = None  # "Es un local de 80 metros": theirs to answer - the FAQ has how moquetas are priced
    # "No dispongo de fotos ahora, ¿me dais un precio orientativo?", naming nothing: what to clean and where, as any request
    wants_quote = asks_approximate(text) or (says_no_photo(text) and asks_for_quote(text))
    if entry and wants_quote and entry["topic"] != GENERAL_TOPIC and (entry.get("ambiguous") or not current_topic) \
            and conversation.stage == "idle" and not services.detect_services(text) and not _talked_before(conversation):
        entry = None  # how one of them is priced isn't it: "...en cuanto nos envíes una foto"
    # ambiguous match from a different topic than expected - ask, don't guess
    if entry and entry.get("ambiguous") and entry["topic"] != current_topic:
        await _keep_what_it_tells(conversation, text)
        conversation.pending_question = text
        _send_reply(channel, conversation, _greeted(hello, CLARIFY_SERVICE_MESSAGE))
        return
    if entry:
        # general.json answers (IVA, travel fee...) apply to every service -
        # answering one shouldn't overwrite an already-established topic
        if entry["topic"] != current_topic and entry["topic"] != GENERAL_TOPIC:
            conversation.topic = entry["topic"]
        if priced is None:
            await _keep_what_it_tells(conversation, text)
        answer = without_asking(entry["answer"], given_already(conversation))
        repeat = bool(answer) and _answered_lately(conversation, answer)
        if repeat:
            logger.info("[%s] %s: the FAQ answer went out to them already, not again: %s", channel.id, conversation.phone, text)
        elif answer:
            _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, answer)))
            _remember_answer(conversation, answer)
            _send_on_if_ready(channel, conversation)
            return
    if priced is not None:  # "¿Cuánto era?" -> "El precio que le indicamos es de 90 €."
        label = budget.price_label(priced)
        reply = aftercare.PRICE_GIVEN.format(price=label) if label else aftercare.QUESTION_PASSED_ON
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, reply)))
        return
    asks = "?" in text or wants_to_know(text)
    if any(conversation.block(key) is None for key in services.detect_services(text)) and not (
            asks and speaks_of_own(text) and not budget.asks_for_date(text) and await _asks_something(conversation, text)):
        if await _request_items(channel, conversation, text):
            return
    if asks_for_quote(text) and _quoting(conversation):  # "¿Cuánto costaría limpiarlas?": the quote being collected
        _hold(channel, conversation, hello, force=True, price=True)
        return
    if not conversation.has_request_with_staff() and not _talked_before(conversation) \
            and (wants_quote or budget.asks_for_date(text) or await _asks_to_start(text)):  # "¿Tienen hueco mañana?" as a first message too
        # "Me gustaría tener un presupuesto", "¿Qué necesitáis saber?": not "no le he entendido" nor "lo
        # consultaremos" - what to clean and where (client, 2026-12-08: "debería decir en qué ciudad está,
        # qué desea lavar"); asked for, it's said again even if it was just asked
        logger.info("[%s] %s asks how to get a quote: %s", channel.id, conversation.phone, text)
        said = await _first_look(conversation, text)
        if not conversation.is_collecting():
            conversation.start_intake()
        _no_photo(conversation, text, said)
        _hold(channel, conversation, hello, force=True, full=True)
        return
    if _looking_for_work(conversation):  # nothing we know of, from someone looking for work: about that
        _hold(channel, conversation, hello, job=text)
        return
    if asks:
        # a clear question no FAQ answer covers ("¿Viene una sola persona o dos?"): staff will answer it, and
        # are told - "no le he entendido" to it gives the bot away; mid-request, what we still need follows
        logger.info("[%s] %s asked something no FAQ answer covers: %s", channel.id, conversation.phone, text)
        await _keep_what_it_tells(conversation, text)
        _for_staff(channel, conversation, line=aftercare.QUESTION_PASSED_ON, resume=True)
    elif conversation.has_request_with_staff():
        # a detail, when they're free, something for the price: staff's
        logger.info("[%s] %s wrote something for staff (request with them): %s", channel.id, conversation.phone, text)
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, aftercare.PASSED_ON)))
    elif conversation.is_collecting() and not _staffs(conversation):
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, _NOTED_OPENER)))
    elif _talked_before(conversation):  # something about what they have with us: not "no le he entendido"
        _for_staff(channel, conversation, _current[conversation.phone]["chat"])
    elif repeat:  # what they say to the answer they've had - "no se va el olor": staff's, not "no le he entendido"
        _for_staff(channel, conversation)
    elif not conversation.last_reply:  # the first thing they write: "Vengo de la web", "Hola, me interesa"
        logger.info("[%s] %s writes for the first time, naming nothing: %s", channel.id, conversation.phone, text)
        conversation.start_intake()
        _hold(channel, conversation, hello, force=True, full=True)
    else:
        _send_reply(channel, conversation, _greeted(hello, FALLBACK_MESSAGE))


def _answer_key(answer: str) -> str:
    return hashlib.sha1(answer.strip().encode()).hexdigest()[:12]


def _answered_lately(conversation: Conversation, answer: str) -> bool:
    """The FAQ answer went out to them earlier on this occasion (history.OCCASION_SECONDS). Not sent again: "Consigo
    quitarle la mancha pero no se va el olor", right after the urine answer, had it a second time - the client
    (2026-12-12): "Repite el mismo texto". What they write then is staff's, as what no answer covers
    (_answer_question): a question is passed on, the rest noted."""
    at = conversation.answers_given.get(_answer_key(answer))
    return at is not None and time.time() - at < history.OCCASION_SECONDS


def _remember_answer(conversation: Conversation, answer: str) -> None:
    now = time.time()
    conversation.answers_given = {key: at for key, at in conversation.answers_given.items()
                                  if now - at < history.OCCASION_SECONDS}
    conversation.answers_given[_answer_key(answer)] = now


def _talked_before(conversation: Conversation) -> bool:
    """They have an earlier conversation with us, as read for the message being handled (_back_to_chat)."""
    chat = _current[conversation.phone].get("chat")
    return chat is not None and chat.earlier()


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
    un local comercial...?", whose words it has. What something costs that's being quoted isn't in the FAQ: "¿Cuánto
    sería?" was told, each time, that prices are worked out by the square metre."""
    topic, quoting = detect_topic_mention(text) or conversation.topic, _quoting(conversation)
    answers = _answers.setdefault(conversation.phone, {})
    if (text, topic, quoting) not in answers:
        local = trusted = None
        for said in dict.fromkeys([text, question_in(text)]):  # "Necesito limpiar dos alfombras. ¿Se lavan en casa?"
            found, _score = find_entry(said, topic=topic)
            if said != text and found is not None and topic and found["topic"] not in (topic, GENERAL_TOPIC):
                continue  # the question on its own says little: "¿Qué tengo que hacer?", next to a sofa, isn't about bedbugs
            local = local or found
            if found is not None and (matches_both_ways(said, found) or (_asks(text) and not about and fits(said, found))):
                trusted = found
                break
        if trusted is not None and quoting and asks_for_quote(text) and not _beyond_price(text, trusted):
            trusted = None
        entry = trusted
        if local is not None and trusted is None and ai_match.is_configured() or local is None:
            try:
                entry = await _ai_fallback_entry(text, topic, strict=False, about=about, quoting=quoting)
            except ai_match.Unavailable:
                entry = trusted  # the AI couldn't be asked (no credit, network): only a match we trust
        answers[(text, topic, quoting)] = entry
    return answers[(text, topic, quoting)]


async def _asks_something(conversation: Conversation, text: str) -> bool:
    """Next to what they want cleaned there's a question of their own, for someone to answer ("Quiero limpiar dos colchones y
    quería saber si tenéis tienda") - not what it costs, nor just "¿me podéis ayudar?" or "¿qué tengo que hacer?": what we
    need to know is the answer to those, and to "¿se puede limpiar?"."""
    if asks_for_quote(text) or asks_if_possible(text):
        return False
    parsed = await _reading_of(conversation, text)
    return parsed.get("pregunta") is True if parsed is not None else not asks_to_start_loosely(text)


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
    if new_item and await _asks_for_it(conversation, text):
        return await _start_intake(channel, conversation, text, quote=True, adding=True)
    return False


def _with_resume(conversation: Conversation, answer: str) -> str:
    """An answer mid-intake, followed by what we were still waiting for -
    once per pending question, so a run of questions doesn't nag. Nothing asked yet - the message answered is the one
    that asks for the cleaning ("Necesito limpiar varias alfombras y quisiera saber si..."): the questions as they are, the
    way staff go on. Not once staff have taken the intake up by hand, nor when, reminded of it, they say they'll send it
    ("Luego te la mando. ¿Trabajáis los sábados?"). What the questions ask for isn't asked in the answer too ("...con las
    medidas y una foto te damos precio"): the questions alone, if the answer says nothing else."""
    if not conversation.is_collecting() or _staffs(conversation) or (_current.get(conversation.phone) or {}).get("will_send"):
        return answer
    conversation.faq_interruptions += 1
    pending = next_question(conversation, again=reminded(conversation))
    if pending is None:
        return answer
    question, asking = pending
    to_send = _lines_to_send(conversation, question, crossed=_crossed(conversation), acknowledging=False)
    if not to_send or _same_question("\n".join(to_send), conversation.resumed):
        return answer  # what they've just read isn't asked again ("¿...?" crossed by their question)
    starts = not (conversation.line_counts or conversation.last_asked)  # staff's question by hand too (_quote_from_chat)
    conversation.resumed = "\n".join(to_send)
    _count_sent(conversation, to_send)
    record_asked(conversation, question, asking)
    conversation.last_asked_id = conversation.last_asked_delivered_at = None  # crossed: judged by when it was sent
    answer = without_asking(answer, asked_for(conversation.resumed))
    if not answer:
        return conversation.resumed
    return f"{answer}\n\n{conversation.resumed if starts else resume_text(conversation.resumed)}"


def _ask_next(channel: Channel, conversation: Conversation, opener: str, force: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is - once the
    customer stops writing (_hold)."""
    _hold(channel, conversation, opener, force=force)


def _held_for(channel: Channel, conversation: Conversation) -> dict:
    """What's held for the customer's burst (with REPLY_WAIT_SECONDS=0 nothing is: each reply is said
    at once). "reply": a reply of the intake / courtesies was asked for (_hold) - not for an entry
    made only for the date step, something for staff or a kept greeting. "back": the burst came after a quiet
    while (_BACK_AFTER_SECONDS) - what we asked is far up the chat."""
    held = _held.get(conversation.phone) if settings.reply_wait_seconds > 0 else None
    if held is None:
        quiet = (_current.get(conversation.phone) or {}).get("quiet", 0)
        held = {"opener": "", "force": False, "photo": False, "fallback": None, "courtesy": None, "date_step": None,
                "reply": False, "reminder": False, "unanswered": None, "go_ahead": None, "full": False, "job": None,
                "file": False, "for_staff": None, "answer": None, "by_photo": False, "waits": None, "price": False,
                "will_send": False, "back": quiet >= _BACK_AFTER_SECONDS}
        if settings.reply_wait_seconds > 0:
            _held[conversation.phone] = held
    held["channel"] = channel.id
    return held


def _hold(channel: Channel, conversation: Conversation, opener: str = "", force: bool = False,
          photo: bool = False, fallback: Optional[tuple] = None, courtesy: Optional[str] = None,
          reminder: bool = False, unanswered: Optional[bool] = None, go_ahead: Optional[str] = None,
          full: bool = False, job: Optional[str] = None, file: bool = False, answer: Optional[tuple] = None,
          waits: Optional[dict] = None, price: bool = False, will_send: bool = False) -> None:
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
    `go_ahead`: what they wrote before saying what they want ("Una consulta"): "Dígame.", if they
    don't go on - or, with `waits`, that someone will write to them (_left_waiting). `answer`: (text, courtesy) for a "lo pienso", a no or a thanks to staff - if they
    say nothing else that needs a reply; the first two win over a thanks. `price`: they ask what the job being
    collected will cost (_ask_now). `will_send`: reminded of what's missing, they say they'll send it (_ask_now).
    REPLY_WAIT_SECONDS=0: said straight away."""
    held = _held_for(channel, conversation)
    held["reply"] = True
    if opener and (not held["opener"] or (_greeting_in(opener) and not _greeting_in(held["opener"]))):
        held["opener"] = opener
    held["force"] |= force
    held["full"] = held.get("full", False) or full
    held["photo"] |= photo
    held["file"] = held.get("file", False) or file
    held["price"] = held.get("price", False) or price
    held["will_send"] = held.get("will_send", False) or will_send
    if job is not None:
        held["job"] = (held.get("job") or []) + [job]
    held["reminder"] = held.get("reminder", False) or reminder
    if go_ahead:
        held["go_ahead"], held["waits"] = go_ahead, waits
    elif not courtesy:  # "Hola, una consulta" / "Buenas" + something to answer in the same burst: that's the reply
        held["go_ahead"] = None
    if answer:
        decided = held.get("answer") and held["answer"][0] in budget.REPLIES.values()
        held["answer"] = held["answer"] if decided else answer
    elif not courtesy:
        held["answer"] = None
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
        held = _held_for(channel, conversation)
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
    greeting, step, for_staff = _greeting_in(held["opener"]), held.get("date_step"), held.get("for_staff")
    if step and for_staff:  # "Necesito la factura" + "¿Cuándo podéis venir?": one reply, and one notice with both
        step = {**step, "text": "\n".join(for_staff["texts"] + [step["text"]])}
    thanks = held["photo"] and conversation.is_with_staff()  # "¿Cuándo podríais venir?" + [foto] of what they have already
    if step and _say_date_step(channel, conversation, step, lines(greeting or step["hello"], _THANKS_OPENER) if thanks else greeting):
        greeting = ""
        held = {**held, "opener": "" if _greeting_in(held["opener"]) else held["opener"], "courtesy": None, "fallback": None,
                "go_ahead": None, "for_staff": None, "answer": None,  # "Buenas" + "Sí, quiero el servicio": no "Dígame." after
                "photo": held["photo"] and not thanks}
    if conversation.is_paused():
        return  # staff are talking to them
    # looking for work, or something only staff can answer: said also when an FAQ answer went out mid-burst
    for_staff = held.get("for_staff")
    if held.get("job"):
        said = jobs.reply(conversation)
        if said:  # told already today: nothing again
            _send_reply(channel, conversation, _greeted(greeting, _with_resume(conversation, said)))
    elif for_staff:
        _say_for_staff(channel, conversation, greeting=greeting, **for_staff)
    if held.get("job") or for_staff or not held.get("reply", True):  # only the date step was held, or the burst is answered
        going_on = for_staff and held.get("reply") and conversation.is_collecting() and not _taken_up(conversation)
        if going_on or _ready_for_staff(conversation):  # "¿Y la factura de octubre?" + "También quiero lavar una alfombra"
            _ask_now(channel, conversation, "", after_photo=held["photo"])
        return
    if held.get("file") and not conversation.services and not conversation.has_request_with_staff():
        _send_reply(channel, conversation, _greeted(greeting, _FILE_MESSAGE))  # we don't know what they need
        return
    if held.get("go_ahead"):  # "Una consulta": "Dígame." - nothing asked over it
        waits = held.get("waits")
        if waits:  # "¿Hola?" - nobody has written to them yet
            _say_for_staff(channel, conversation, greeting=greeting, **waits)
        else:
            _send_reply(channel, conversation, aftercare.go_ahead(greeting), aftercare.OFFERED)
        return
    if held.get("answer") and not held["force"]:
        said, courtesy = held["answer"]
        # "Lo pienso" said again gets nothing more - a thanks does: it's for what staff have written since our last reply
        if said not in budget.REPLIES.values() or said not in conversation.last_reply:
            _send_reply(channel, conversation, _greeted(greeting, said), courtesy)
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
    if not conversation.is_collecting() or _staffs(conversation):
        _say_courtesy(channel, conversation, held, greeting)
        return  # or the request ended meanwhile (no service in their town - they were told)
    mismatch = photo_mismatch(conversation) if held["photo"] else None
    opener = held["opener"]
    if held["photo"] and (opener in ("", greeting, _NOTED_OPENER) or _enough_in(opener)):  # "Hola, en Toledo" + [foto]
        opener = lines(greeting, _THANKS_OPENER)
    if mismatch:  # "¡Gracias! Parece que nos ha enviado una foto de un sofá, pero ..."
        opener = lines(greeting, f"{_THANKS_OPENER} {mismatch}")
    elif held.get("file"):  # "Disculpe, en este momento no puedo abrir el archivo." and what we still need
        opener = lines(greeting, _FILE_OPENER)
    full = bool(mismatch) or (held.get("full", False) and not _crossed(conversation))
    _ask_now(channel, conversation, opener, force=held["force"] or bool(mismatch), after_photo=held["photo"],
             full=full, reminder=held.get("reminder", False), unanswered=bool(held.get("unanswered")), price=held.get("price", False),
             back=held.get("back", False), will_send=held.get("will_send", False) and not held["photo"])


def _send_on_if_ready(channel: Channel, conversation: Conversation) -> None:
    """Their question has been answered, and what they told with it was the last thing missing ("Sin manchas ni
    orines. ¿Cuánto tardáis?"): the request goes to staff once they stop writing (_say_held)."""
    if not _ready_for_staff(conversation):
        return
    if settings.reply_wait_seconds > 0:
        _held_for(channel, conversation)
    else:
        _ask_now(channel, conversation, "")


def _ready_for_staff(conversation: Conversation) -> bool:
    """Something in what's being collected only has to go to staff: everything we asked for is
    in, or there's work for a specialist (services.OTHER)."""
    return conversation.is_collecting() and not _staffs(conversation) and bool(conversation.services) and (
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
             unanswered: bool = False, price: bool = False, back: bool = False, will_send: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is - never what
    the customer has just read (_lines_to_send): with nothing new to ask, the opener alone
    ("¡Gracias!" for a photo, "Buenas tardes" for a greeting) or, when they told us
    something (`force`), "De acuerdo." - and nothing at all for a message that crossed our
    question (_crossed): they wrote it before it reached them. `full`: the whole question
    again (their photo shows another item: the right one is asked for).
    `reminder`: an "ok" a while after our question - what's still missing that it didn't
    have ("Quedamos a la espera de la foto..."), nothing else. Asked twice and still
    `unanswered` - or all the rest told, and only whether it's the city or a town left, or they've written something else and
    no photo is on its way ("Es la etiqueta, para que vean el material") -: the request
    goes to staff as it is, what's missing noted on the card - not asked a third time, and not left
    waiting for an answer that isn't coming. `price`: they ask what it will cost, with what we've asked for still to come -
    what's missing that they haven't just read, else that they'll have the price as soon as they tell us; asked enough
    already, it goes to staff too. `back` after a while (_BACK_AFTER_SECONDS), what's still open is asked again, all of it: what we
    asked is far up the chat - "En cuanto nos lo diga..." to "sigo interesada en el presupuesto" nine days on said nothing.
    `will_send`: to the next day's reminder, "Luego te la mando" or "Ya os diré" - "De acuerdo.", and nothing is asked.
    Work for a specialist asked for along with something the bot does handle ("un sofá y las
    ventanas") goes to staff now (_hand_over): the reply says so after the question."""
    if _declined_area(channel, conversation, _greeting_in(opener)):
        return
    pending = next_question(conversation, again=reminded(conversation))
    if pending is None:  # "Buenas noches" + "Mañana": the closing message is greeted too
        _complete_intake(channel, conversation, after_photo=after_photo, greeting=_greeting_in(opener), enough=_enough_in(opener))
        return
    to_specialist = bool(handed_over(conversation))
    if to_specialist:
        _hand_over(channel, conversation)
    question, asking = pending
    crossed = _crossed(conversation) and not after_photo
    back = back and (force or after_photo)
    to_send = [] if will_send else question.split("\n") if full or back else _lines_to_send(
        conversation, question, crossed, (force or reminder) and not to_specialist, reminder=reminder and not force,
        after_photo=after_photo)
    record_asked(conversation, question, asking, sent=bool(to_send))
    if not to_send:
        if to_specialist:
            _send_reply(channel, conversation, _greeted(_greeting_in(opener), _SPECIALIST_MESSAGE))
            return
        if crossed or not (force or opener):
            return
        if not will_send and (unanswered or price or question == TOWN_QUESTION or (force and not reminder and not awaits_photo(conversation))) and all(
                conversation.line_counts.get(_line_key(line), 0) >= (1 if price and _line_key(line) == _WAITING_KEY else 2)
                for line in question.split("\n")):
            logger.info("[%s] %s: asked twice, still not answered - to staff as it is", channel.id, conversation.phone)
            _complete_intake(channel, conversation, after_photo=after_photo, greeting=_greeting_in(opener),
                             unanswered=unanswered_details(conversation))
            return
        # not said again: it counts - and, asked for the price, all of it: they've been told it depends on that
        _count_sent(conversation, [line for line in question.split("\n") if price or _line_key(line) == _WAITING_KEY], said=False)
        said = lines(opener, _PRICE_ONCE_TOLD) if price else lines(opener) if opener else _NOTED_OPENER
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
                   acknowledging: bool = True, reminder: bool = False, after_photo: bool = False) -> list:
    """The lines of the pending question to send now - never what the customer has just
    read in our last message ("ha repetido eso dos veces", client 2026-11-25). A line not
    asked yet is asked; one asked before only once nothing new is left to ask, if our last
    message didn't have it, and twice at most: it's still there above, and staff take it
    from there. A message that crossed our last one gets only what's new because of it.
    "Quedamos a la espera de la foto" right after "¿Nos podría mandar una foto...?" only
    as the reply to something they told us (`acknowledging`: "Depende del precio" ->
    "De acuerdo. / Quedamos a la espera..."), not on its own - and once, while none has come:
    said to every message, also with their photos there, it was "requesting and requesting"
    (2026-12-10). `reminder`: that line at most. `after_photo`: asked for a photo and something else - or waiting for it -,
    they've answered with the photo - the rest is asked again: "¡Gracias!" alone left them waiting for us, and us for them."""
    shown = {_line_key(line) for line in conversation.last_reply.split("\n")}
    pending = [line for line in question.split("\n")
               if line.strip() and not asked_in_other_words(conversation, _line_key(line), shown)]
    counts = conversation.line_counts
    if conversation.photos or counts.get(_WAITING_KEY):
        pending = [line for line in pending if _line_key(line) != _WAITING_KEY]
    if (crossed or not acknowledging) and any("foto" in line and "?" in line for line in shown):
        shown.add(_WAITING_KEY)
    if after_photo and any(line == _WAITING_KEY or ("foto" in line and "?" in line) for line in shown):
        return [line for line in pending if counts.get(_line_key(line), 0) < 2]
    fresh = [line for line in pending if not counts.get(_line_key(line)) and _line_key(line) not in shown]
    if fresh or crossed or reminder:
        return fresh
    return [line for line in pending if _line_key(line) not in shown and counts.get(_line_key(line), 0) < 2]


def _count_sent(conversation: Conversation, sent_lines: list, said: bool = True) -> None:
    """`said`: it went out to them - what a line of the list for an item without a photo asks is then asked once, however
    it's worded next (intake.same_asked)."""
    for line in sent_lines:
        key = _line_key(line)
        for asked in (key, *(same_asked(key) if said else ())):
            conversation.line_counts[asked] = conversation.line_counts.get(asked, 0) + 1


def _enough_in(opener: str) -> str:
    """"Con esas fotos es suficiente, disculpe.", if that's what the reply opens with."""
    return next((line for line in opener.split("\n") if line in ENOUGH_PHOTOS.values()), "")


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
                     tell_customer: bool = True, greeting: str = "", unanswered: tuple = (), enough: str = "") -> None:
    """Everything needed to quote is in: the request goes to staff - the client's process:
    "el propietario revisa, ajusta y aprueba la estimación antes de enviarla". The price,
    the customer's answer and the appointment are staff's; the bot keeps answering the
    customer's other questions meanwhile (app/aftercare.py). An item added while staff
    had the request goes into that same request, and they're told again. No closing
    message when staff are the ones talking to the customer (`tell_customer`). `enough`: what the
    closing opens with, for one who asks whether more photos are needed. Work the bot
    doesn't handle closes in the client's words for it: a specialist will talk to them."""
    to_specialist, only_that = bool(handed_over(conversation)), not asked_about(conversation)
    # of an item they've no photo of, an approximate price is what we've told them they'll get
    outro = APPROXIMATE_OUTRO if any(without_photo(conversation, b) for b in conversation.open_blocks()) else METHOD_OUTRO
    record = quote.build(conversation, unanswered)
    previous = conversation.requests[-1] if conversation.requests else None
    if conversation.adding_to and previous and previous["id"] == conversation.adding_to:
        record = quote.amend(previous, record, conversation.adding_since)
        conversation.requests[-1] = record
    else:
        conversation.requests = (conversation.requests + [record])[-10:]
        record["process_info_sent"] = list(conversation.told_before)  # in the earlier chat it goes on from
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
            closing = (INTAKE_RECEIVED_AFTER_PHOTO if after_photo else INTAKE_RECEIVED_MESSAGE).replace(METHOD_OUTRO, outro)
        if enough:
            closing = lines(enough, METHOD_INTRO if _process_info_due(record) else "" if priced else outro)
        _send_reply(channel, conversation, _greeted(greeting, closing))
        _send_process_info(channel, conversation, record, outro)
        if to_specialist:
            _send_reply(channel, conversation, _SPECIALIST_FOR_THE_REST)
    else:  # staff are talking to the customer: their method text, if any, is theirs to send - not later
        record.setdefault("process_info_sent", []).extend(key for key, _ in _process_info_due(record))
    staff.notify(channel, record, list(conversation.photo_media))  # an added item: only its own photos
    odoo_sync.request_ready(channel.id, conversation, record, list(conversation.photo_media))
    if conversation.pending_price:
        odoo_sync.price_sent(conversation, record)
        conversation.pending_price = None


def _send_process_info(channel: Channel, conversation: Conversation, record: dict, outro: str = METHOD_OUTRO) -> None:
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
        _send_reply(channel, conversation, outro)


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
    ("Sí, quiero el servicio": the date step, not the intake again). The same to one whose request
    or intake staff have taken up by hand, or whose request staff have and greets us an hour on or
    later - they're coming back to it, not going on - and to someone who wrote looking for work
    (app/jobs.py). When it's our turn to answer them (_left_waiting), that's what they come for:
    "Disculpe la espera. En breve un comercial se pondrá en contacto con usted.", and staff are told."""
    opener = greeting_opener(text) if re.search(r"\w", text) else ""  # "???"
    back = _staffs(conversation) or (conversation.is_with_staff()
                                     and _current[conversation.phone]["quiet"] >= _BACK_AFTER_SECONDS)
    if back or (conversation.stage == "idle" and (returning.known(conversation) or _talked_before(conversation)
                                                  or jobs.looking(conversation))):
        _hold(channel, conversation, opener, go_ahead=text, waits=_left_waiting(conversation, text))
        return
    if conversation.is_with_staff() and calls(text):  # "¿Hola?" minutes after sending it
        unpriced = bool(conversation.requests) and _awaits_price(conversation.requests[-1])
        _for_staff(channel, conversation, line=aftercare.WITH_STAFF if unpriced else aftercare.CONTACT)
        return
    if conversation.is_with_staff():
        _hold(channel, conversation, greeting_opener(text), fallback=(aftercare.after_greeting(conversation), aftercare.OFFERED))
        return
    if not conversation.is_collecting():
        conversation.start_intake()
    _ask_next(channel, conversation, opener, force=bool(opener))


def _awaits_price(request: dict) -> bool:
    """Staff have it to price - and not what they talked about before, nor a specialist's work, whose price isn't here."""
    return not (budget.price_given(request) or quote.is_from_chat(request) or quote.is_specialists(request))


def _left_waiting(conversation: Conversation, text: str) -> Optional[dict]:
    """It's our turn to answer a customer who only greets us: staff have their request and haven't written to
    them, they've been told someone will and nobody has, what they last wrote wasn't answered, or staff
    said they'd tell them something (history.Chat.waits). In a chat staff have going on with them, "¿Hola?"
    says it by itself. What _say_for_staff needs - None when they aren't waiting."""
    chat, now = _current[conversation.phone].get("chat"), time.time()
    said_at = _waiting(conversation).get("said_at")
    waiting = {"texts": [text], "chat": chat if chat is not None and chat.earlier() else None, "late": True}
    if said_at:
        return waiting if now - said_at >= _SAID_LATELY_SECONDS or calls(text) else None
    if conversation.is_with_staff() and not _staffs(conversation):
        return waiting if conversation.requests and not budget.price_given(conversation.requests[-1]) else None
    turns = _waits(conversation, chat)
    if turns:
        before = [history.in_words(t, private=False) if t.who == history.CUSTOMER
                  else f"(le dijimos: {history.in_words(t, private=False)})" for t in turns[-3:]]
        return {**waiting, "texts": before + [text]}
    return {**waiting, "late": False} if calls(text) and chat is not None and chat.with_person() else None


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
        answers_left_out(extraction, conversation, text)  # "No" to what we asked, read as something else
        # "¿Me podríais limpiar un colchón?" asks whether we do it, as without the AI - read so of a rug, not of a mattress.
        # Only of what it names: "¿Mañana podríais venir a limpiarlo?" asks for a day
        extraction.asks_service = extraction.asks_service or (
            "?" in text and asks_if_possible(text) and bool(services.detect_services(text)))
    else:
        extraction = read_locally(text, conversation)
        extraction.job = jobs.says_so(text, _looking_for_work(conversation))
        extraction.photo_promised = promises_photo(text)
        extraction.gives_up = budget.read_answer_locally(text) == budget.REJECTED and not services.detect_services(text)
    read_town_answer(conversation, text, extraction)  # "en la ciudad" / "en un pueblo"
    settle_other_work(conversation, extraction, text)  # "¿limpian ventanas?" - not the windows of an end-of-works cleaning
    other = extraction.services.get(services.OTHER, {}).get("what") or ""
    specialists = set(services.detect_services(other)) - set(extraction.services)
    pest_places = services.pest_places(text)  # "tengo chinches en el colchón": where they are, not an order
    for key in pest_places:
        if conversation.block(key) is None:
            extraction.services.pop(key, None)
    extraction.declined = extraction.declined or services.declined(text)  # "no quiero limpiar el colchón"
    quoted = (_current.get(conversation.phone) or {}).get("quoted") or set()  # staff have priced those: theirs already
    if set(services.detect_services(text) or extraction.services) - quoted:
        specialists |= quoted
        for key in quoted:
            extraction.services.pop(key, None)
    for key in services.detect_services(text):
        if key in pest_places or key in extraction.declined or key in specialists:
            continue
        values = extraction.services.setdefault(key, {})
        quantity = services.quantity_before(text, key)  # "un colchón", "seis sillas" - if the AI missed it
        if quantity and "quantity" in services.get(key).details:
            values.setdefault("quantity", quantity)
        if key not in extraction.several and services.size_detail(key) is not None and services.several_named(text, key):
            extraction.several.append(key)  # "varias alfombras" left out of the AI's reading: more than one, as read_counts has it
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
    _no_photo(conversation, text, extraction)  # "No tengo foto, pero quiero un presupuesto para un sofá": not asked for it
    _remember_topic(conversation)
    problem = any(services.get(b.service).human_review for b in conversation.open_blocks())
    opener = _opener(text, problem=problem)
    if extraction.asks_service or extraction.asks_area and _goes_to(extraction, [b.service for b in conversation.open_blocks()]):
        opener = lines(hello_back(text), _YES)  # "¿Estáis en Sevilla? ¿Qué precio tiene una alfombra?", "¿Limpiáis sofás?"
    _ask_next(channel, conversation, opener)
    return True


async def _handle_intake_reply(channel: Channel, conversation: Conversation, text: str,
                               requested: bool = False) -> bool:
    """Record what a reply tells us and ask for whatever's still missing.
    False if it asks something for the FAQ to answer - what it tells besides is recorded all the same ("Estoy en
    Coín. ¿Cuánto tarda en secarse?").
    A photo is asked for, and once more if the one they send doesn't show enough (intake.photo_need):
    - "Aquí están las fotos": nothing is said until they're here; "En un ratito la mando": "De
      acuerdo.", and it's waited for;
    - asked for another, whatever else they write - "La tengo enrollada, esa es de cuando la compré" -
      means those they've sent are what there is: the request goes on with them, staff judge;
    - "¿Más fotos?": "Con esas fotos es suficiente, disculpe." - also when they ask it by themselves;
    - "¿La mando por aquí?": "Por aquí mismo, gracias."
    The client (2026-12-10), on two customers asked for photos over and over: one answered "ok, déjelo"."""
    new_services = [key for key in services.detect_services(text) if conversation.block(key) is None]
    if_we_do = await _asks_if_we_do(conversation, text)
    # "¿y cuánto costaría un colchón?", "¿también limpiáis sillas?" add it - so does a question about one no FAQ answers, or
    # asking for work for a specialist (`requested`)
    quote = requested or if_we_do or (bool(new_services) and asks_for_quote(text))
    awaited, asked_again = awaits_photo(conversation), photo_asked_again(conversation)
    enough = asks_if_enough(conversation, text) or (
        "?" in text and bool(conversation.photos) and (await _first_look(conversation, text)).photo_sent)
    sent_before = enough or (awaited and (says_photo_sent(text) or await _quotes_photo(channel, conversation, text)
                                          or (await _first_look(conversation, text)).photo_sent))
    where_to_send = not enough and asks_where_to_send(conversation, text)
    asks = "?" in text or (bool(new_services) and not await _asks_for_it(conversation, text))

    extraction = await _read(conversation, text)
    if extraction.gives_up and not quote and not asks:
        _give_up(channel, conversation, text)
        return True
    # "Luego te la mando", "Esta tarde lo mido y os digo" - not "Sí, es de 3 plazas" to the reminder, which the AI reads as a yes
    # to the photo
    later = says_will_send(text) or (bool(extraction.photo_promised) and not (reminded(conversation) and opens_with_yes(text)))
    _current[conversation.phone]["will_send"] = later and reminded(conversation)
    conversation.another_day = conversation.another_day or sends_another_day(text, later)
    # about the photo: "No tengo foto, ¿me podéis dar precio igual?", "¿Se la puedo mandar esta noche?", "¿Un presupuesto
    # aproximado es posible?" - without it, that is, or with what we've asked for instead
    approximate = asks_approximate(text) and not new_services and any(
        services.get(b.service).without_photo and (awaited or b.no_photo) for b in conversation.open_blocks())
    about_photo = sent_before or where_to_send or approximate or (awaited and (
        extraction.no_photo or says_no_photo(text) or (bool(extraction.photo_promised) and only_asks(text))))
    question = (asks or extraction.question) and not quote and not about_photo
    services_before = len(conversation.services)
    waiting_for = next_question(conversation)
    if question and (wants_it(text) or (says_one_more(text) and asks_for_quote(text)) or (not conversation.services and speaks_of_own(text))):
        # "Buenas tardes" + "Necesito limpiar varias alfombras y quisiera saber si...", "¿Y otra de 1x2 cuánto sería?": theirs, and a question
        changed = apply_extraction(conversation, only_missing(conversation, extraction, adds=True))
        _remember_topic(conversation)
    else:
        changed = apply_extraction(conversation, extraction, add_services=not question)
    if says_dont_know(text):  # "No lo sé" to "¿Cuántos metros...?": not asked again, staff judge it
        changed = bool(mark_unknown(conversation, text, answered=changed)) or changed
    if question:
        if awaited and extraction.photo_promised == NOW:  # "Ahora se la mando. ¿Cuánto tarda en secarse?"
            conversation.line_counts.setdefault(_WAITING_KEY, 1)
        return False
    if not changed and not asked_again and turns_down(text):  # to another photo, "No, gracias" is about the photo
        _give_up(channel, conversation, text)
        return True
    if not awaited and conversation.photos and not changed and (says_photo_sent(text) or extraction.photo_sent):
        changed = bool(mark_in_photo(conversation))  # "Se ve entero en la que os envié" to "¿Tiene chaise longue?": staff look
    # "No puedo mandaros fotos": to staff without it - "De acuerdo." and what's still needed, else that
    # the quote follows (client, 2026-12-08: "Tendría que contestar que en breve se le dará su presupuesto")
    no_photo = _no_photo(conversation, text, extraction, approximate)
    promised = extraction.photo_promised if awaited and not (sent_before or no_photo or where_to_send) else None
    if sent_before and not no_photo:
        if awaited:
            await _photo_sent_before(channel, conversation)
        no_photo = True  # not asked for again either
    elif asked_again and not (no_photo or promised or where_to_send or is_acknowledgement(text)):
        no_photo = bool(mark_no_photo(conversation, asked_again=True))
    changed = no_photo or changed

    _remember_topic(conversation)
    if promised == NOW:
        conversation.line_counts.setdefault(_WAITING_KEY, 1)  # no reminder of what's on its way
        if not changed:
            if hello_back(text):
                _keep_greeting(channel, conversation, text)
            return True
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
    unanswered = bool(waiting_for and still and waiting_for[0] == still[0]) and not promised  # none of what we asked
    price = unanswered and (asks_for_quote(text) or approximate)  # "Solo quiero saber el precio"
    # the list for an item without a photo is the client's whole reply to it: "Para darle un presupuesto aproximado..."
    listed = no_photo and bool(still) and opens_list(conversation, still[0])
    opener = _opener(text, item_answer=item_answer, problem=problem) or (
        _NOTED_OPENER if ((unanswered and not price) or no_photo or promised) and not listed else "")
    # reminded the next day, they say they'll send it, or tell us: nothing is asked for again (_ask_now) - unless they want
    # something more cleaned
    will_send = reminded(conversation) and not (no_photo or where_to_send or enough or if_we_do or price or added) and (
        later or (not changed and (says_later(text) or budget.read_answer_locally(text) == budget.POSTPONED)))
    if will_send:
        opener = lines(hello_back(text), _NOTED_OPENER)
    if if_we_do:  # "¿También limpiáis las sillas?"
        opener, unanswered = lines(hello_back(text), _YES), False
    elif enough:  # "¿Más fotos?"
        opener = lines(hello_back(text), enough_photos(conversation, sorry=asked_again))
    elif where_to_send:  # "¿La mando por aquí?"
        opener, unanswered = lines(hello_back(text), SEND_HERE), False
        conversation.line_counts.setdefault(_WAITING_KEY, 1)
    _hold(channel, conversation, opener, force=True, unanswered=unanswered, price=price, will_send=will_send)
    return True


def _give_up(channel: Channel, conversation: Conversation, text: str) -> None:
    """They don't want the quote any more, half-way through asking for it ("Ok, déjelo", "Ya he encontrado a
    otro", "No, gracias"), or it wasn't for us ("Me he equivocado de número"): "Entendido, muchas gracias por
    consultarnos.", nothing else is asked, nor reminded of the next day, and staff are told - they may still win
    them back. What they were adding to a request staff have is dropped; that one is staff's."""
    logger.info("[%s] %s gives up half-way through: %s", channel.id, conversation.phone, text)
    if conversation.adding_to:
        conversation.services = [block for block in conversation.services if block.sent]
        conversation.back_to_staff()
        _for_staff(channel, conversation, decision=budget.REJECTED)
    elif conversation.services or conversation.photos:
        _for_staff(channel, conversation, decision=budget.REJECTED, left=True)
    else:
        conversation.stage = "idle"
        _hold(channel, conversation, hello_back(text), answer=_answer_to(budget.REJECTED))


def _no_photo(conversation: Conversation, text: str, extraction: Extraction, approximate: bool = False) -> bool:
    """They say they can't send the photo - the AI's reading, however it's put, or the local
    words: the items still lacking one go to staff without it, or with what's asked instead
    (intake.without_photo). Said before what it's for ("No tengo foto, pero quiero un presupuesto
    aproximado"), it counts for what they then name. `approximate`: they ask for an approximate price,
    with the photo still to come ("Cuando pueda lo hago"). Of several items, it's about those they
    say it of. True when that changed any."""
    items = [key for key in items_without_photo(text) if conversation.block(key)]
    if extraction.no_photo or says_no_photo(text):
        conversation.no_photo_said = True
    marked = []
    if conversation.no_photo_said:
        marked = mark_no_photo(conversation, have_none=True, items=items)
        conversation.no_photo_said = not asked_about(conversation)
    elif approximate:
        marked = mark_no_photo(conversation, approximate=True, items=items)
    return bool(marked)


async def _quotes_photo(channel: Channel, conversation: Conversation, text: str) -> bool:
    """Their message answers a photo they sent ("Este es el sofá", quoting it): that's the one. Not a
    question about it ("¿Esta mancha sale?")."""
    message = _current[conversation.phone]["message"]
    if not message.get("context") or ("?" in text and not asks_for_quote(text)):
        return False
    chat = await _chat_before(channel, conversation)
    quoted = chat.quoted(message) if chat else None
    return quoted is not None and quoted.who == history.CUSTOMER and any(m["kind"] in _PHOTO_TYPES for m in quoted.media)


async def _photo_sent_before(channel: Channel, conversation: Conversation) -> None:
    """"Ya te la mandé", "Este es el sofá completo", "Este": the photo we're waiting for is one we have,
    and it isn't asked for again ("se lo ha pedido varias veces" - the client, 2026-12-10). The ones
    they've sent for this request are taken as they are; with none, those in the earlier chat
    (history.Chat.photos_meant); not there either, staff get the request with that noted, to look for it."""
    if not conversation.photos:
        chat = await _chat_before(channel, conversation)
        await _take_in_earlier(channel, conversation, chat.photos_meant(_current[conversation.phone]["message"]) if chat else [])
        conversation.photo_claimed = not conversation.photos
    mark_no_photo(conversation)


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
        asks_for = not extraction.question or asks_for_quote(caption) or services.OTHER in extraction.services
        apply_extraction(conversation, extraction, add_services=asks_for)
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


def _start_reading_photo(channel: Channel, message: dict, wanted: str = "") -> Optional[asyncio.Task]:
    """The AI starts reading a photo the moment it arrives, alongside the customer's other
    photos - not once those before it have been read: an album of four took minutes, one
    after the other. What it shows is added in turn (_read_photo). `wanted`: what they've
    asked us to clean (_asked_for) - of the message's sender, when not given. None for anything
    but a photo, without the AI, or with PHOTO_ANALYSIS=false."""
    if message.get("type") != "image" or not (settings.photo_analysis and ai_match.is_configured()):
        return None
    return asyncio.create_task(_photo_reading(channel, message.get("image") or {}, _said_in(message), message.get("from"), wanted))


async def _photo_reading(channel: Channel, image: dict, caption: str, sender: Optional[str], wanted: str) -> Optional[dict]:
    downloaded = await download_media(channel, image)
    if not downloaded:
        return None
    if not wanted and sender:  # by now what they wrote just before it ("Una alfombra") has been read
        wanted = _asked_for(conversations.load(sender))
    return await ai_match.ai_read_photo(*downloaded, caption, wanted)


def _asked_for(conversation: Conversation) -> str:
    """What they've said they want cleaned, for the AI to know what a close-up is of: "una alfombra, un sofá"."""
    if conversation.stage == "idle":
        return ""
    return ", ".join(services.get(b.service).a_label for b in conversation.services
                     if b.service != services.OTHER and not b.named_by_photo)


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
        if only_greets(text):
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
            extraction = only_missing(conversation, extraction, adds=wants_it(text)) if extraction.question else extraction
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
