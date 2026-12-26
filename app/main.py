import asyncio
import copy
import hashlib
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import logging
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from app import (aftercare, ai_match, alerts, budget, conversation as conversations, followups, history, jobs, locations, notices,
                 odoo_channel, odoo_sync, panel, quote, reminder, returning, services, staff, stats, visits)
from app.background import finish, run_alongside, start_loops, stop_loops
from app.channels import Channel, get_channel
from app.config import settings
from app.conversation import KNOWN_FROM_CHAT, Conversation, ServiceBlock
from app.faq import (
    CLARIFY_SERVICE_MESSAGE,
    COMMON_STEMS,
    FALLBACK_MESSAGE,
    GENERAL_TOPIC,
    as_written,
    asked_for,
    asks_them,
    find_entry,
    get_candidates,
    get_entry_by_id,
    is_acknowledgement,
    fits,
    matches_both_ways,
    names,
    normalize_text,
    thanks_in,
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
    Opening,
    apply_extraction,
    answers_left_out,
    answers_yes_no,
    apply_photo_readings,
    area_asked,
    asked_about,
    asks_approximate,
    asks_for_a_day,
    asks_for_call,
    asks_for_quote,
    asks_for_us,
    asks_if_enough,
    asks_if_possible,
    asks_one_more,
    asks_to_start,
    asks_to_start_loosely,
    asks_what_we_do,
    asks_what_we_need,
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
    names_item,
    next_question,
    only_asks,
    only_greets,
    only_missing,
    only_when,
    opening_from_ai,
    opening_from_words,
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
    framed,
    is_frame,
)
from app.panel_store import phrase
from app import store
from app.store import first_time_seen, note_contact
from app.topic import detect_topic_mention
from app.whatsapp import download_media, mark_as_read, number_down, send_button_message, send_text_message, watch_health

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("faq-bot")

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    start_loops()
    alerts.start()  # what fails is told to staff and shown in the admin panel
    odoo_sync.resume_all()  # Odoo syncs left queued when the bot last stopped
    contacts = asyncio.create_task(odoo_sync.register_all())  # ... and who has no contact there yet
    # a number answered through Odoo (the older one, in Odoo's WhatsApp app): read every few seconds
    reader = asyncio.create_task(odoo_channel.run(_handle_customer_message, _handle_agent_echo)) \
        if odoo_channel.odoo_channels() else None
    # the next day's reminder: on or off in the admin panel (NEXT_DAY_REMINDER is how it starts) - looked for either way
    reminders = asyncio.create_task(reminder.run(_remind, lambda: followups.is_on("next_day")))
    followups.next_day_due = _reminder_due  # the panel's list of what's coming
    # the price's follow-up, the visit's reminder, the yearly message
    sends = asyncio.create_task(followups.run()) if settings.follow_ups else None
    # whether WhatsApp lets each number send - asked of 360dialog every half hour; off with FOLLOW_UPS=false too, as the checks run
    health = asyncio.create_task(watch_health()) if settings.follow_ups else None
    yield
    until = time.monotonic() + _FINISH_SECONDS
    # the reminders and follow-ups end after the send under way - cut in the middle, it would go twice -, and the Odoo number's reader
    # after the read under way: a message of staff's cut while it's handled (their price) would be lost
    stop_loops()
    for task in (contacts, health):
        if task:
            task.cancel()
    senders = {task for task in (reader, reminders, sends) if task}
    if senders:
        await asyncio.wait(senders, timeout=_FINISH_SECONDS)
    for task in senders:
        task.cancel()
    if senders:  # cut: what each was sending settles - a send not asked yet is unmarked, and goes after the restart
        await asyncio.wait(senders, timeout=1)
    await finish(max(0.0, until - time.monotonic()))  # stopped to update it: the message just read still gets its reply
    start_loops()  # all stopped: started again in this process (the tests), they run


app = FastAPI(title="WhatsApp FAQ Bot (Coexistence / 360dialog)", lifespan=_lifespan)
app.include_router(panel.router)  # /admin - off without ADMIN_PASSWORD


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


def _keys_of(phrase: str) -> Tuple[str, ...]:
    """The key of each line one of our phrases goes out on: laid out (app/layout.py lines), one reworded in the panel into a
    question and a sentence takes two - "¿En qué ciudad se encuentra?" / "Si lo prefiere, su código postal."."""
    return tuple(dict.fromkeys(" ".join(plain(line).split()) for line in phrase.split("\n") if line.strip()))


_WAITING_KEYS, _ITEM_KEYS, _CITY_KEYS = (_keys_of(phrase) for phrase in (WAITING_PHOTO, ITEM_QUESTION, CITY_QUESTION))
_RESUMED_WAITING_KEY = " ".join(plain(resume_text(WAITING_PHOTO)).split())

# a voice note (or any audio): we can't listen to it right now - the client's words (2026-12-08),
# the question on its own line
_OTHER = "Otros mensajes"
_AUDIO_MESSAGE = lines(phrase("audio_opener", "Disculpe, en este momento no puedo escuchar mensajes de voz.", _OTHER, "Audio: disculpa"),
                       phrase("audio_question", "¿Me podría llamar o escribir, por favor?", _OTHER, "Audio: pregunta"))

# a file that isn't a photo (a PDF, a Word document) with nothing written: the bot doesn't open it -
# said as the client says it of a voice note
_FILE_OPENER = phrase("file_opener", "Disculpe, en este momento no puedo abrir el archivo.", _OTHER, "Archivo (PDF...): disculpa")
_FILE_MESSAGE = lines(_FILE_OPENER, phrase("file_question", "¿Me podría escribir qué necesita, por favor?", _OTHER, "Archivo: pregunta"))

# work the bot doesn't handle (windows, an oven, a car...: services.OTHER) - the client (2026-12-10): "cuando
# lleguen peticiones de trabajos a realizar que no sea limpieza de tapicería, que indique algo así como: Disculpe
# le paso con un especialista para que le comente al respecto". The second, when the same reply asks about what the
# bot does handle ("un sofá y las ventanas")
_SPECIALIST_MESSAGE = phrase("specialist", "Disculpe, le paso con un especialista para que le comente al respecto.", _OTHER,
                             "Trabajos que no son de tapicería", "Ventanas, un horno, un coche...")
_SPECIALIST_FOR_THE_REST = "Para lo demás, le paso con un especialista para que le comente al respecto."

# the price sheet marks some provinces "POR AHORA NO DAMOS SERVICIO" (config/zones.json "no_service")
_NOT_SERVED_MESSAGE = phrase("not_served", "Lo sentimos, por ahora no damos servicio en {place}.", _OTHER, "Zona sin servicio",
                             "{place}: la provincia")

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
# ... the number the bot has replied on, while that's being handled: the panel's notices go once the whole reply has gone
_replied_on: Dict[str, str] = {}
# ... what the reply being put together asks besides its answer (_with_resume): noted as asked once it has gone (_send_reply)
_asks_pending: Dict[str, Callable[[], None]] = {}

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
    131047 when a staff notice went as plain text outside the 24 h window (needs the template). One failed for a reason of the
    number's own (the account locked, a payment) is an alert (app/alerts.py "delivery"); one delivered since, it's over."""
    if any(status.get("status") in ("delivered", "read") for status in statuses):
        alerts.clear(f"delivery:{channel.id}")
    for status in statuses:
        down = [why for e in status.get("errors") or [] for why in [number_down(e.get("code"))] if why] \
            if status.get("status") == "failed" else []
        if down:
            alerts.report(f"delivery:{channel.id}", f"El número {channel.label} no entrega los mensajes: {down[0]}",
                          json.dumps(status.get("errors"), ensure_ascii=False)[:300])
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


def _written_at(echo: dict) -> float:
    """When staff wrote what an echo copies, at the latest: WhatsApp and Odoo date it to the second, so the end of that second - its
    last millisecond, the day they wrote it: written at 23:59:59, their "mañana" is the day after that one, and so is their price's
    date -, not later than now. Read late (the bot stopped, Odoo out of reach), it's still then; read at once, it's after what the bot
    did in that second before it - staff writing to them since the bot asked (_staffs) holds as it did when it was dated on reading."""
    said = _timestamp(echo)
    return time.time() if said is None else min(said + 0.999, time.time())


_ANSWERED, _PAUSED = "answered", "paused"  # what the customer wrote was staff's (_staffs_when_written)


def _staffs_when_written(conversation: Conversation, message: dict) -> Optional[str]:
    """Whether what the customer wrote is staff's, judged as of when they wrote it - read late (the bot stopped, Odoo out of reach),
    it's still then, not when it's read: _ANSWERED, staff have written to them since - they've answered it, nothing is said to it (the
    number in Odoo brings what staff wrote after it in the same read: app/odoo_channel.py "staff_answered"; otherwise both are dated
    to the second, and in the same second which came first isn't known: staff's pause decides, as below); _PAUSED, staff had written
    to them less than the pause before it (Conversation.is_paused, then): as while staff write. None: the bot's - written once the
    pause would have ended. Read at once, that's staff's pause now, as always."""
    written = min(_timestamp(message) or time.time(), time.time())
    if message.get("staff_answered") or int(returning.staff_wrote_at(conversation)) > int(written):
        return _ANSWERED
    staff_wrote = conversation.human_active_at
    if staff_wrote is not None and (written - staff_wrote) / 60 < conversations.pause_minutes():
        return _PAUSED
    return None


def _staff_writing(conversation: Conversation, held: Optional[dict] = None) -> bool:
    """Staff are writing to them, as of what they wrote: their pause runs now (or the bot is stopped for them in the admin panel), or
    the message being handled was staff's when it was written (_staffs_when_written: read late, it's still then) - "Es muy caro", which
    staff answered, gets no "De acuerdo, lo tendremos en cuenta." once it's read after their pause. `held`: the reply held for their
    burst, as of its latest message that adds to it (_held_for). Read at once, that's staff's pause now, as always."""
    judged = (_current.get(conversation.phone) if held is None else held) or {}
    return conversation.is_paused() or judged.get("staffs") is not None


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
        # when they wrote it: read late - the bot was stopped, Odoo out of reach -, their "mañana" is still the day after that, and
        # the pause for their writing ran from then
        at = _written_at(echo)

        async with conversations.lock(contact):
            conversation = conversations.load(contact)
            conversation.waiting = None  # whoever was waiting for them isn't any more
            returning.note_staff_message(conversation, {**echo, "text": {"body": said}} if resume else echo, at)
            if resume:
                request = _request_priced(conversation)
                if price and request:
                    budget.record_price(request, price, said, at)
                    odoo_sync.price_sent(conversation, request)
                _note_staff_date(conversation, said, at)  # "Le esperamos el martes a las 10 /bot"
                visits.heard(channel, conversation, visits.STAFF, said, at)
                _hand_back(conversation)
                logger.info("[%s] human typed %r to %s - resuming bot immediately",
                            channel.id, _RESUME_BOT_KEYWORD, contact)
            else:
                conversation.human_active_at = max(at, conversation.human_active_at or 0)
                logger.info("[%s] human agent messaged %s directly - pausing bot for %.0f min",
                            channel.id, contact, conversations.pause_minutes())
                request = _request_priced(conversation)
                if price and request:
                    budget.record_price(request, price, text_body, at)
                    odoo_sync.price_sent(conversation, request)
                    logger.info("[%s] staff sent %s the price (%s) - request %s",
                                channel.id, contact, budget.price_label(request) or "no total", request["id"])
                elif price and conversation.is_collecting() and not conversation.adding_to:
                    # given before the request is complete ("el sofá serían 90 €, mándenos una foto"):
                    # the request gets it once it's built
                    conversation.pending_price = {**price, "text": text_body}
                    logger.info("[%s] staff gave %s a price before the request was complete - kept for it", channel.id, contact)
                _note_staff_date(conversation, text_body, at)
                visits.heard(channel, conversation, visits.STAFF, text_body, at)
            conversations.save(conversation)


def _hand_back(conversation: Conversation) -> None:
    """Staff's /bot - or the bot started again for them in the admin panel: a request staff had is done, the bot carries on."""
    if conversation.is_with_staff() and conversation.requests:
        odoo_sync.request_closed(conversation, conversation.requests[-1])  # the to-do is done
        conversation.requests[-1]["closed_by_staff"] = True  # a bare "ok" after this answers them
    conversation.hand_back()


async def _start_bot(phone: str) -> None:
    """The admin panel's "Reanudar el bot" for a customer: as if staff had typed /bot."""
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        _hand_back(conversation)
        conversations.save(conversation, said=False)
    logger.info("panel: the bot carries on with %s", phone)


async def _stop_bot(phone: str) -> None:
    """The admin panel's "Parar el bot" for a customer: quiet with them until it's started again there, or staff type /bot."""
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        conversation.bot_off_at = time.time()
        conversations.save(conversation, said=False)
    logger.info("panel: the bot stopped for %s", phone)


panel.start_bot, panel.stop_bot = _start_bot, _stop_bot


def _note_staff_date(conversation: Conversation, text: str, at: Optional[float] = None) -> None:
    """Staff ask "¿Para cuándo...?" - the bot won't ask it again - or give or propose the
    day themselves ("Le esperamos el martes a las 10"): the customer's "ok" to that is
    theirs, not a yes for the bot's date step (budget.staff_moved_on). `at`: when they wrote it."""
    if not text or not conversation.requests or (conversation.is_collecting() and not conversation.adding_to):
        return  # a new request being collected: nothing to put it on yet
    request = _in_question(conversation)
    if budget.asks_when(text):
        budget.mark_when_asked(request, budget.STAFF, at)
    if budget.staff_talks_date(text):
        budget.mark_date_by_staff(request, text, at)


def _request_priced(conversation: Conversation) -> Optional[dict]:
    """The request staff are pricing, if any - a price in their message is its price. Also once it has closed (REVIEW_PAUSE_DAYS),
    while it's recent and nothing else is being collected: "Se lo dejamos en 85 €" to one who had been sent 90 € went unread, and
    their "Vale" was a yes to 90 €."""
    last = conversation.requests[-1] if conversation.requests else None
    if last is None or not budget.reads_price(last):
        return None
    return last if conversation.has_request_with_staff() or (conversation.stage == "idle" and budget.is_recent(last)) else None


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
    asking = conversation.services or (conversation.asked_for and not _yes_to_price(conversation, message))
    if conversation.is_collecting() and asking and not conversation.adding_to:
        return False  # a new request being collected: its answers are the intake's
    text = message["text"]["body"].strip()
    if not conversation.requests:
        return False
    request = _in_question(conversation)
    named = services.detect_services(text)
    if set(named) - {block["service"] for block in request["services"]} or any(asks_one_more(conversation, key, text) for key in named):
        return False  # something new to clean - or "otro sofá": a new request (or an item added), not this one
    if not (budget.awaits_answer(request) or _staff_writing(conversation)) and await _new_other_work(conversation, text):
        return False  # "¿Y limpian ventanas?": a specialist's (_other_work) - with a price to answer, the yes comes first
    if aftercare.answers_offer(conversation, text) or (is_acknowledgement(text) and (
            _waiting(conversation).get("said_at") or _thanked_last(conversation, request))):
        return False  # "No, gracias" / "Sí" to "¿Tiene alguna otra pregunta?" - "Vale" to "En breve un comercial..." or to our thanks
    # "¿Para cuándo...?" asked - or about to be, by the date step held for this burst ("Ok" + "Para el viernes") -
    # or they're waiting for the day, and say another ("Mejor el sábado")
    when_asked = budget.awaits_when(request) or bool((_held.get(conversation.phone) or {}).get("date_step")) \
        or budget.still_checking(request, returning.staff_wrote_at(conversation))
    in_chat = _priced_in_chat(conversation, request)
    came_back = not conversation.has_request_with_staff()
    if came_back and returning.staff_wrote_at(conversation) > _epoch(request["created_at"]) \
            and _request_of_chat(conversation, await _chat_before(channel, conversation)) is None:
        return False  # staff have dealt with something else by hand since that request (_back_to_chat)
    # "Quiero consultar disponibilidad y presupuesto para una limpieza a domicilio", from one who has a price, or waits for it: no yes
    # to it, nor asking for a day - "Me parece bien el presupuesto, ¿cuándo podéis venir?" is
    if asks_for_quote(text) and not (budget.asks_amount(text) or budget.says_yes_in_words(text)) and await _asks_anew(conversation, text):
        return False
    read = await budget.read_follow_up(text, request, when_asked, just_asked=_own_question_pending(conversation),
                                       in_chat=in_chat,
                                       staff_said=returning.staff_said(conversation) if in_chat else "")
    if read.thanks:
        return _thanks_for_price(channel, conversation, message, request)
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
        if not _staff_writing(conversation):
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
            if not _staff_writing(conversation):  # a no or a "lo pienso": with staff in the chat, theirs to answer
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
    if moved_on and read.wants_date and not read.when and await _asks_anew(conversation, text):
        budget.forget_when(request)  # staff gave them a day for that job: "Hola, quiero pedir cita" is for another
    _date_step(channel, conversation, request, text, hello, asks=read.wants_date, answered=answers_when,
               accepted=decision == budget.ACCEPTED, moved_on=moved_on, when=read.when)
    return True


def _thanks_for_price(channel: Channel, conversation: Conversation, message: dict, request: dict) -> bool:
    """They thank us for the price staff sent, and that's all (budget.thanks_for_price): "Muy bien, muchas gracias. Para cualquier
    duda nos indica." - the client's words (2026-12-24), where "¿Para cuándo lo necesitaría?" went. Once for each price, while
    they haven't answered it. Held for the burst like any reply: anything else in it that needs one is the reply - but said while
    staff's pause runs too, as the date step is, since their price always starts it (_say_thanks_for_price). Not when it's for
    what staff wrote since - a question, the day ("Podemos ir el jueves") -, nor once staff have answered it (read late). True
    when taken care of here."""
    last_by_staff = returning.staff_said(conversation)
    if (request.get("status") != "price_sent" or budget.thanked(request) or budget.asks_something(last_by_staff)
            or budget.staff_talks_date(last_by_staff) or conversation.bot_off_at is not None
            or (_current.get(conversation.phone) or {}).get("staffs") == _ANSWERED):
        return False
    text = message["text"]["body"].strip()
    logger.info("[%s] %s thanks us for the price - no date step: %s", channel.id, conversation.phone, text)
    if channel.send_read_receipts:
        mark_as_read(channel, message["id"])
    if settings.reply_wait_seconds > 0:
        _held_for(channel, conversation)["thanks_for_price"] = request["id"]
        _hold(channel, conversation, hello_back(text), answer=(aftercare.THANKS_FOR_PRICE, aftercare.OFFERED))
    else:
        _say_thanks_for_price(channel, conversation, {"answer": (aftercare.THANKS_FOR_PRICE, aftercare.OFFERED),
                                                      "thanks_for_price": request["id"]}, _greeting_in(hello_back(text)))
    return True


def _say_thanks_for_price(channel: Channel, conversation: Conversation, held: dict, greeting: str) -> bool:
    """The reply held for a thanks to the price (_thanks_for_price), said once for that price - while staff are writing too, but not
    over something else in the burst that's theirs to answer (`noted`: _note_while_paused). True when that's the reply held."""
    answer, request_id = held.get("answer"), held.get("thanks_for_price")
    if not (answer and answer[0] == aftercare.THANKS_FOR_PRICE and request_id):
        return False
    request = next((r for r in conversation.requests if r.get("id") == request_id), None)
    if (request is None or held.get("noted") or held.get("staffs") == _ANSWERED or budget.thanked(request)
            or request.get("status") != "price_sent"):
        return True
    if _send_reply(channel, conversation, _greeted(greeting, aftercare.THANKS_FOR_PRICE), aftercare.OFFERED) is not None:
        budget.mark_thanked(request)
    return True


def _thanked_last(conversation: Conversation, request: dict) -> bool:
    """Our reply to their thanks for the price (_thanks_for_price) is the last thing said to them: an "ok" now is to that, not a yes
    to the price."""
    return (budget.thanked(request) and aftercare.THANKS_FOR_PRICE in conversation.last_reply
            and returning.staff_wrote_at(conversation) <= request["thanked_at"])


def _yes_to_price(conversation: Conversation, message: dict) -> bool:
    """Asked what to clean in another request of theirs ("Quiero presupuesto para otra limpieza"), they say yes to the price they've
    been sent these days: "Vale, adelante con el sofá" isn't the sofa of the new one."""
    return any(budget.awaits_answer(r) and budget.price_stands(r) for r in conversation.requests[-1:]) \
        and budget.says_yes_in_words(_said_in(message))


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
    to them (as of what they wrote: _staff_writing). Their "Vale, adelante" is a yes to it."""
    if request.get("status") != "pending_price_review":
        return False
    if not conversation.has_request_with_staff():
        return True
    staff_wrote = conversation.human_active_at or 0
    return staff_wrote > _epoch(request.get("created_at")) and not _staff_writing(conversation)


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
    nor a request it sent staff - or staff have taken that up. One they asked for without saying what to clean isn't a
    greeting's (Conversation.asked_for): "Un sofá", to "¿Qué desea lavar?", was read as a yes to last month's price."""
    if conversation.is_collecting():
        empty = not (conversation.services or conversation.photos or conversation.asked_for) and not reminded(conversation)
        return empty or _staffs(conversation) or _opened_by_photo(conversation)
    if conversation.is_with_staff() and conversation.requests:
        return quote.is_from_chat(conversation.requests[-1]) or _staffs(conversation)
    return True


async def _answers_with_before(conversation: Conversation, kind: str, text: str) -> bool:
    """Asked what to clean, they name what they talked about with us: "El mismo sofá de la otra vez" - read with that chat, so that
    what they told and sent then isn't asked again."""
    return (kind == "text" and conversation.is_collecting() and conversation.asked_for
            and not (conversation.services or conversation.photos)
            and (returning.refers_back(text) or (await _first_look(conversation, text)).earlier))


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
    taken_up = _taken_up(conversation)
    answers_us = not taken_up and await _answers_with_before(conversation, kind, text)
    if kind not in _SENT_TYPES or not (taken_up or answers_us):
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
        said = await _first_look(conversation, text)
        if said.ours:  # "Necesito cambiar la cita", "Me habéis cobrado dos veces": staff's
            _take(channel, conversation, message)
            _for_staff(channel, conversation)
            return True
        if said.gives_up and not (conversation.requests or conversation.is_collecting()):  # "Déjelo, ya no me interesa"
            _take(channel, conversation, message)
            _give_up(channel, conversation, text)
            return True
        if not (returning.refers_back(text) or said.earlier):
            if conversation.requests:  # closed, and nothing of that time to read: another one, if that's what they ask for
                _current[conversation.phone]["new"] = not (conversation.has_request_with_staff() or budget.asks_amount(text)) \
                    and await _asks_anew(conversation, text)
                return False
            known_new = chat is not None and chat.complete  # all of it is there, and there's nothing before today
            return not known_new and await _came_back(channel, conversation, message, text)
        before = returning.speaks_of_before(text) or (await _first_look(conversation, text)).earlier  # "lo del sofá que hablamos"
        if before or not (conversation.is_collecting() and chat is not None and _only_the_bots(chat)):
            chat = history.Chat([], complete=False)  # not today's - "al final sí" may answer what we've just asked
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
    if wants == history.GREETING and answers_us:  # "Es por lo del sofá que le comenté", to "¿Qué desea lavar?": "Dígame." asks it again
        wants = history.PERSON
    if kind == "text" and wants != history.COURTESY and await _asks_anew(conversation, text):
        wants = _asked_anew(chat, text, wants, outright=(await _opening(conversation, text)).starts)
    if wants == history.DATE and not with_staff and _only_the_bots(chat) and _request_of_chat(conversation, chat) is None:
        wants = history.QUOTE  # "Al final sí, quiero limpiar un sofá", "Vale, pues adelante": nobody has given them a price to say yes to
    if wants == history.QUOTE and (with_staff or (for_staff and for_staff["words"])
                                   or (not collecting and _request_of_chat(conversation, chat) is not None)):
        wants = history.PERSON  # staff have what's needed to quote it - or what they wrote just before
    unanswered = _unanswered(conversation)
    if unanswered and wants == history.GREETING:
        wants = history.PERSON  # it's our turn
    elif unanswered and kind == "text" and wants in (history.DATE, history.QUOTE, history.NEW) and not (
            wants == history.DATE and (read.when or budget.asks_for_date(text) or budget.says_yes_in_words(text))):
        # "Hola, quiero limpiar un sofá", "Limpieza de sofá": the one they sent, and there's no price to say yes to - "y una alfombra" is another
        if says_one_more(text) or _new_items(_as_staff_have_it(conversation, chat), text):
            wants = history.NEW
        elif wants == history.DATE or services.detect_services(text):
            wants = history.PERSON
    if for_staff and not for_staff["words"] and wants in (history.DATE, history.QUOTE, history.NEW):
        held["for_staff"], held["photo"] = None, bool(chat.unanswered_photos())  # the photo they sent first was for this
    if (wants == history.INFO and not asks_to_start(text) and chat.talked_about(text)
            and not await _new_other_work(conversation, text) and not await _faq_entry(conversation, text)):
        wants = history.PERSON  # no FAQ answers it: not an intake for what they have with us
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
        same = unanswered and kind == "text" and await _asks_again(conversation, text)
        _for_staff(channel, conversation, chat, decision=read.decision, same=same, line=aftercare.ALREADY_HAVE if same else aftercare.CONTACT)
        return True
    if wants == history.GREETING or (wants == history.INFO and asks_to_start(text) and not (asks_for_quote(text) or asks_what_we_do(text))):
        _take(channel, conversation, message)
        _hold(channel, conversation, hello_back(text), go_ahead=text)  # "Hola, soy la del sofá" - "Dígame."
        return True
    if wants == history.COURTESY and not by_photo:
        ours = chat.last_ours()
        to_staff = bool(ours) and ours[-1].who == history.STAFF
        # a thanks to the price staff wrote, with no request of the bot's to keep it ("Vale, perfecto, gracias", "..., y felices
        # fiestas" - read as nothing to answer): the client's closing, as _thanks_for_price says it - not when what staff wrote
        # since asked something or went on to the day
        for_price = to_staff and any(t.who == history.STAFF and budget.read_price_locally(t.text) is not None for t in ours) \
            and not any(budget.asks_something(t.text) for t in ours) and not budget.staff_talks_date(ours[-1].text) \
            and thanks_in(text) and not budget.asks_something(text)
        thanks = (aftercare.THANKS_FOR_PRICE if for_price else aftercare.thanks_back(text)) if to_staff else ""
        if read.decision or thanks:  # "Lo pienso y os digo" - "Gracias" to what staff told them
            _take(channel, conversation, message)
            _hold(channel, conversation, hello_back(text), answer=_answer_to(read.decision) if read.decision
                  else (thanks, aftercare.OFFERED if for_price else aftercare.SAID_GOODBYE))
            return True
        if kind in _PHOTO_TYPES or to_staff:
            logger.info("[%s] %s: nothing to answer: %s", channel.id, conversation.phone, text or f"[{kind}]")
            if hello_back(text):  # "Buenos días, estupendo" + "¿Cómo se paga?": the answer opens with it
                _keep_greeting(channel, conversation, text)
            return True
        return False
    if wants == history.NEW:
        _current[conversation.phone]["new"] = True
        if collecting and not by_photo:  # staff have that one: this is another
            conversation.stage = "idle"
        if chat.prices() or unanswered:  # "Aprovechando que limpiáis el sofá, ¿cuánto cuesta esta butaca?": the butaca - and "otro sofá" too
            theirs = _as_staff_have_it(conversation, chat)
            _current[conversation.phone]["quoted"] = {block.service for block in theirs.services} - set(_new_items(theirs, text))
        await _place_from_chat(conversation, chat)
        photos = [] if by_photo or with_staff else chat.unanswered_photos()
        if kind in _PHOTO_TYPES and not text:
            _held_for(channel, conversation)["by_photo"] = True
        elif photos:  # [foto] + "¿Cuánto costaría limpiar esta butaca?": that's the one
            conversation.start_intake()
            await _take_in_earlier(channel, conversation, photos)
    return False


def _asked_anew(chat: history.Chat, text: str, wants: str, outright: bool) -> str:
    """What it is, of one who has talked with us before, to ask for a quote, an appointment or information without saying of
    what (_asks_anew) - `wants`, as the message reads with their chat before it. A new request, when there's nothing in the chat
    to come back to, when they say it's another ("quiero presupuesto para otra limpieza"), or when that was over a month ago and they
    ask for it `outright` - by its words alone, when the AI can't be asked, "¿Cuánto me costaba?" may be one too. Else, a quote is
    that of what they talked about: it goes on from where it was
    left - so does an appointment, a cleaning or "quería información", if only the bot had it (_only_the_bots) - or it's for the person dealing
    with them: asking for one is no yes to its price, for all the "disponibilidad" there's in it - but "Me parece bien el
    presupuesto, ¿cuándo podéis venir?" is."""
    wants_quote = asks_for_quote(text)
    # the photo we asked them for, however long ago: 52 days after "Necesitamos foto de cómo está" and "El lunes les mando foto", "Les
    # envío un vídeo para que me hagan presupuesto" is that quote's
    owed = chat.owes_photo() and bool(promises_photo(text))
    if (not chat.opened() or (wants == history.NEW and says_one_more(text))
            or (outright and chat.long_ago() and (wants != history.DATE or wants_quote) and not owed)):
        return history.NEW
    if _only_the_bots(chat) or (wants_quote and history.half_way(chat)):
        return history.QUOTE
    says_yes = wants == history.DATE and budget.says_yes_in_words(text)
    return history.PERSON if wants_quote and wants != history.QUOTE and not says_yes else wants


def _only_the_bots(chat: history.Chat) -> bool:
    """Their quote stopped at the bot's own questions: there's no price to say yes to, nor anyone who knows more."""
    return history.half_way(chat) and not any(t.who == history.STAFF for t in chat.latest())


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
    if found.no_photo and not chat.photos():
        _no_photo(conversation, "", found)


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
    conversation.asked_for = True
    await _facts_from_chat(conversation, chat)
    if not conversation.services and message["type"] == "text" and (chat.photos() or any(t.who == history.STAFF for t in chat.latest())) \
            and not (services.detect_services(_said_in(message)) or (await _first_look(conversation, _said_in(message))).services):
        conversation.__dict__.update(before.__dict__)
        return False
    await _take_in_earlier(channel, conversation, chat.photos())
    conversation.told_before = [key for key, _, _ in services.PROCESS_INFO
                                if any(chat.told(text) for text in services.process_info_versions(key))]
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
            conversation.photo_media.append({key: item.get(key) for key in ("id", "mime_type", "channel")})
        if task:
            await _read_photo(conversation, task)
    if media:
        conversation.earlier_photos = conversation.photos
        logger.info("[%s] %s: %d photo(s) they sent before taken in", channel.id, conversation.phone, len(media))


def _for_staff(channel: Channel, conversation: Conversation, chat: Optional[history.Chat] = None,
               line: str = aftercare.CONTACT, resume: bool = False, decision: Optional[str] = None, left: bool = False,
               phone_call: bool = False, insist: bool = False, asked: str = "", same: bool = False) -> None:
    """The message being handled is for staff to answer: the customer is told that someone will - once
    they stop writing, one reply to the burst (_say_for_staff) - and staff that they're waiting.
    `chat`: their earlier conversation, when it's about that; `line`: what they're told; `resume`:
    with what the bot was asking them after it (`insist`: _lines_to_send); `decision`: they call off what they had with us, or say
    yes to a day of ours (history.Reading); `left`: they give up on the quote being collected (_give_up);
    `phone_call`: they ask us to phone them (_call_back); `asked`: what staff have to answer, when it isn't the message itself but
    a question that was waiting (_answer_waiting); `same`: they ask for what staff have already."""
    held, message = _held_for(channel, conversation), _current[conversation.phone]["message"]
    hello = hello_back(_said_in(message))
    if hello and not _greeting_in(held["opener"]):
        held["opener"] = hello
    said = history.in_words(history.Turn(time.time(), history.CUSTOMER, *history.content(message)), private=False)
    before = held.get("for_staff") or {}
    held["for_staff"] = {"texts": before.get("texts", []) + [asked or said], "chat": before.get("chat") or chat,
                         "line": before.get("line") or line, "resume": before.get("resume", resume) and resume,
                         "thanks": before.get("thanks") or held["photo"]
                         or message.get("type") in _PHOTO_TYPES | {"location", "document"},
                         "insist": before.get("insist") or insist,
                         "words": before.get("words") or bool(_said_in(message)), "decision": decision, "left": left,
                         "phone_call": before.get("phone_call") or phone_call, "same": before.get("same") or same,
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
                   phone_call: bool = False, insist: bool = False, answers: str = "", details: bool = False, same: bool = False,
                   **_) -> bool:
    """"En breve un comercial se pondrá en contacto con usted." - said once: what they add right after
    reading it is kept in mind, in other words; later, with nobody having written to them since - or
    to the request they sent us, or to what they'd written before (`late`) - we apologise for the wait.
    Staff are told (staff.notify_waiting), again after an hour. An appointment they call off (`decision`) -
    or a quote they give up on half-way (`left`: the intake ends there): "Entendido...", and staff are told; a
    yes to the day staff proposed, or the address they asked for: "Muy bien. En breve se lo confirmaremos."; asked
    to phone them (`phone_call`): "En breve un comercial le llamará." - once, and staff are told to call. `answers`: what the FAQ has
    on the rest of what they ask (_answers_held), said before. `details`: it tells something of what staff are pricing: they're told now.
    `same`: they ask for what staff have already: on our other number, staff are told, once, that it's the same person.
    What it tells them is noted as told once it has gone: one that didn't go isn't (False)."""
    now, text = time.time(), "\n".join(texts)
    said_at, told_at = (_waiting(conversation).get(key) or 0 for key in ("said_at", "told_at"))
    said_before = said_at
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
    theirs = conversation.requests[-1] if same and conversation.requests else None
    same = theirs is not None and _came_by_another(channel, theirs) and not theirs.get("same_told")
    if same:
        theirs["same_told"] = True
    tell, courtesy = tell or details or same, ""
    if called_off:
        reply, courtesy = _answer_to(decision)
        reply = "" if reply in conversation.last_reply else reply
    elif late:
        reply, said_at = f"{aftercare.SORRY} {aftercare.CALL_SOON}" if phone_call else aftercare.CONTACT_AGAIN, now
    elif phone_call:
        reply, said_at = "" if call_told else aftercare.CALL_SOON, now
    elif not said_at or (aftercare.ALREADY_HAVE in line and aftercare.ALREADY_HAVE not in conversation.last_reply):
        reply, said_at = aftercare.CONFIRM_SOON if decision == budget.ACCEPTED else line, now
    else:  # they've just read it
        reply = aftercare.passed_on(text)
        if reply == aftercare.QUESTION_PASSED_ON and reply in conversation.last_reply:
            reply = aftercare.ALSO_PASSED_ON
        reply = "" if reply in conversation.last_reply else reply
    went = True
    if reply or answers:
        reply = "\n\n".join(filter(None, [answers, lines(_THANKS_OPENER if thanks and reply else "", reply)]))
        went = _send_reply(channel, conversation, _greeted(greeting, _with_resume(conversation, reply, insist) if resume else reply),
                           courtesy) is not None
    conversation.waiting = {"said_at": said_at if went else said_before, "told_at": now if tell else told_at}
    logger.info("[%s] %s is waiting for staff%s: %s", channel.id, conversation.phone, "" if tell else " (they know)", text)
    if tell:
        why = staff.LEFT if left else staff.CALLED_OFF if called_off else staff.CALL if phone_call else staff.SAME if same \
            else staff.WAITING
        run_alongside(_tell_staff_waiting(channel, copy.deepcopy(conversation), text, chat, request_id, why))
    if left:
        conversation.finish_request()
    return went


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
    if not await _might_continue(conversation, text):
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


async def _might_continue(conversation: Conversation, text: str) -> bool:
    """Whether a message from a customer with no request in the bot could come back to an
    earlier conversation - worth the AI's reading. Not what any first message is: a bare
    "gracias" / "ok", asking for information, a quote or an appointment as anyone does who writes for the first time
    ("Quiero pedir cita", "¿Cuándo podrían venir?" - of one we know, only a quote), something to clean named as a new
    request ("Quiero limpiar un sofá"), a question for the FAQ ("¿Hacen factura?") - unless it says yes, or one we know asks for a
    date."""
    if is_acknowledgement(text):
        return False
    if await _asks_anew(conversation, text) and (asks_for_quote(text) or not returning.known(conversation)):
        return False  # "Quiero pedir cita" was told "Vamos a revisar disponibilidad", and staff to give a date for nobody knew what
    if budget.says_yes_in_words(text) or (await _opening(conversation, text)).returns:
        return True  # "Sí, quiero el servicio", "Al final sí lo hacemos": the AI judges
    if budget.asks_for_date(text):  # "¿Tenéis hueco el jueves en Coín?", "¿Cuándo podríais venir a por la alfombra?": as anyone does
        return returning.known(conversation)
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
    asked again. Whether staff are writing is as of when the customer wrote it (_staffs_when_written: read
    late, it's still then) - staff have answered it since: they're told, nothing is said. What it asks is
    noted as asked, and "Vamos a revisar..." as said, once the reply has gone: one that didn't go asked and
    said nothing (False), and their next message gets it."""
    request = next((r for r in reversed(conversation.requests) if r["id"] == step["request"]), None)
    if request is None:
        return False
    when, asked = request.get("when_needed"), request.get("when_asked")
    staff_asked = bool(asked and asked["by"] == budget.STAFF)
    # as of when they wrote what it answers: kept on the step held for their burst, else the message being handled
    staffs = step.get("staffs") or (_current.get(conversation.phone) or {}).get("staffs")
    paused = conversation.is_paused() or staffs is not None
    # staff asked "¿Para cuándo...?" or gave the day themselves and are in the chat: they see the answer
    staff_on_it = paused and (staff_asked or step["moved_on"])
    wrote = returning.staff_wrote_at(conversation)
    if not staff_on_it and budget.should_tell_staff(request, wrote, step["came_back"]):
        staff.notify_date_request(channel, request, step["text"])
        budget.mark_staff_told(request)
        conversation.waiting = {**_waiting(conversation), "told_at": time.time()}
    logger.info("[%s] %s wants a date%s", channel.id, conversation.phone, f" - needs it {when!r}" if when else "")
    if conversation.bot_off_at is not None or staffs == _ANSWERED:
        # stopped for them in the admin panel, or staff have answered it since: staff are told, nothing is said - nor noted as asked
        return False
    ours = step["answered"] and asked and asked["by"] == budget.BOT and (conversation.human_active_at or 0) <= asked["at"]
    if paused and not ours and (step["moved_on"] or not (step["accepted"] or step["asks"])):
        return False  # staff are talking to them about it
    if budget.still_checking(request, wrote) and (when or not step["came_back"]):
        if not step["when"]:
            return _say_for_staff(channel, conversation, step["text"].split("\n"), greeting or step["hello"], request_id=request["id"])
        reply = _NOTED_OPENER if budget.WHEN_NOTED in conversation.last_reply else budget.WHEN_NOTED
    elif step["asks"]:
        if when or step["late"] or (asked and not step["came_back"]):  # known, or just asked (by us or staff): not asked again
            reply = budget.CHECKING_AVAILABILITY
        else:
            reply = lines(budget.CHECKING_AVAILABILITY, budget.WHEN_QUESTION)
    elif when:
        reply = f"Muy bien. {budget.CHECKING_AVAILABILITY}"
    elif staff_asked:
        return False  # staff asked "¿Para cuándo...?" themselves: the chat doesn't get it twice
    else:
        reply = budget.ASK_WHEN
    if step["late"] and budget.CHECKING_AVAILABILITY in reply:
        reply = f"{aftercare.SORRY} {budget.CHECKING_AVAILABILITY}"
    if _send_reply(channel, conversation, _greeted(greeting or step["hello"], reply)) is None:
        return False  # it didn't go (staff are alerted to write to them): nothing asked, nor said
    if budget.WHEN_QUESTION in reply:
        budget.mark_when_asked(request, budget.BOT)
        visits.need_by_asked(conversation)  # "Para el viernes" answers it: not the visit's day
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
    missing - not again what this one asked (_with_resume). What it asks is asked once it has gone: one that didn't go
    (None) asked nothing, nor counts as asked."""
    asks = _asks_pending.pop(conversation.phone, None)  # taken before the date step's reply below: it's this one's
    if conversation.bot_off_at is not None:  # stopped for them in the admin panel: never written to - not even what was held
        logger.info("[%s] not sent to %s: the bot is stopped for them in the admin panel", channel.id, conversation.phone)
        return None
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
                    fallback=None, courtesy=None, go_ahead=None, answer=None, reply=False, price=False, insist=None)

    def send() -> Optional[str]:
        if settings.enable_buttons:
            return send_button_message(channel, conversation.phone, body, [(_HUMAN_HANDOFF_BUTTON_ID, _HUMAN_HANDOFF_BUTTON_TITLE)])
        return send_text_message(channel, conversation.phone, body)
    message_id = send()
    if message_id is None:  # certainly not sent ("": it may have gone - not again): once more
        message_id = send()
    if message_id is None:
        # not said: not their last reply, nor in what they've been told. They wrote and got nothing: staff are told
        logger.error("[%s] reply to %s not sent: %r", channel.id, conversation.phone, body[:200])
        alerts.report(f"reply:{conversation.phone}", f"No se pudo mandar la respuesta del bot al cliente {conversation.phone} "
                                                     f"(número {channel.label}): escríbale ustedes", body)
        return None
    alerts.clear(f"reply:{conversation.phone}")
    conversation.last_courtesy = courtesy
    conversation.last_reply = body
    if asks is not None:
        asks()
    aftercare.note_said(conversation, body)
    history.note_reply(channel, conversation.phone, body, message_id)
    _replied_on[conversation.phone] = channel.id
    return message_id


def _tell_notices(conversation: Conversation, held: Optional[dict] = None) -> None:
    """The admin panel's notices in force ("cerrado del 24 al 26") they haven't had, if the bot has just replied to them: a message
    of their own, once all of the reply has gone - not in the middle of it ("A continuación le dejo la información de nuestro
    método de trabajo." / the notice / the method) -, nor part of it: what the bot asked them is still its last question. Not to
    one the bot is stopped for, nor one staff are writing to, as of what they wrote (_staff_writing: a message read late that staff
    answered, or wrote while staff wrote, gets the date step and nothing more): with the next reply the bot sends them. `held`: the
    reply held for their burst, just said (_reply_when_quiet)."""
    if _staff_writing(conversation, held):
        return
    channel = get_channel(_replied_on.pop(conversation.phone, None) or "")
    if channel is None:
        return
    for notice in notices.to_tell(conversation):
        notice_id = send_text_message(channel, conversation.phone, notice["text"])
        if notice_id is None:
            break  # not accepted: with their next reply
        notices.told(conversation, notice)
        history.note_reply(channel, conversation.phone, notice["text"], notice_id)


def _to_remind(conversation: Conversation) -> bool:
    """It's time for the next day's reminder (app/reminder.py) and it's their turn: the bot has asked them for something
    that hasn't come - in its questions, or in the FAQ's answer ("...con las medidas y una foto te damos precio", "¿sobre
    qué es su pregunta?"). Not with staff writing to them by hand, nor once we've told them someone will write or call -
    it's our turn, then -, nor when they've said they'll send it some other day."""
    if conversation.reminded_at or not reminder.is_due(conversation.last_message_sent_at, time.time()):
        return False
    return followups.is_on("next_day") and _would_remind(conversation)


def _reminder_due(conversation: Conversation) -> Optional[float]:
    """When the next day's reminder goes to them, if it does - the admin panel's list of what's coming."""
    wrote_at = conversation.last_message_sent_at
    if conversation.reminded_at or not wrote_at or time.time() > reminder.last_chance(wrote_at) or not _would_remind(conversation):
        return None
    return max(reminder.due_at(wrote_at), time.time())


def _would_remind(conversation: Conversation) -> bool:
    """It's their turn for the next day's reminder, whenever it's time (_to_remind) - not cancelled for them in the admin panel."""
    if conversation.another_day or followups.cancelled(conversation, "next_day", conversation.last_message_sent_at or 0):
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
        _waiting_said(conversation)  # "Quedamos a la espera de la foto..." would say it twice
        history.note_reply(channel, phone, body, message_id)
        store.note_send(phone, "next_day")  # the panel's statistics: reminded_at goes with the next request
        conversations.save(conversation)
    return True


async def _ai_fallback_entry(text: str, topic: Optional[str], about: str = "", quoting: bool = False,
                             within: str = "", theirs: Optional[list] = None) -> Optional[dict]:
    """The FAQ entry the AI picks - once its answer has been read too: whether it says what they ask
    (ai_match.ai_answers). One of another service is as good as a general one if it's true of what they want cleaned too (`theirs`),
    or, not knowing it, of all we clean; if it isn't, and they haven't named a service, it's marked "ambiguous": they're asked which
    they mean (_answer_question). How a rug is dealt with, washed at ours, isn't how the rest is (services.done_alike): "¿Cuánto tarda
    en secar?" of a rug was told what a fitted carpet takes. No-op without an API key; raises ai_match.Unavailable when the AI can't
    be asked. Tries `topic` first (faster) then the full catalog - and, with no topic, once more without a pick that wasn't an answer.
    `about`, `quoting`, `within`: see ai_match.ai_select_entry_id."""
    if not ai_match.is_configured():
        return None

    theirs, refused = theirs or [], set()
    items = ", ".join(services.get(key).a_label for key in theirs)
    for pool in (topic, None):
        candidates = [entry for entry in get_candidates(pool) if entry["id"] not in refused and (not about or names(about, entry))
                      and services.done_alike(services.detect_services(entry["questions"][0]), theirs)]
        # "¿Limpiáis almohadas?": one entry names them, and it was picked one time in two - its answer is read either way
        picked_id = candidates[0]["id"] if about and len(candidates) == 1 else await ai_match.ai_select_entry_id(
            text, candidates, current_topic=topic, about=about, quoting=quoting, within=within, items=items)
        entry = get_entry_by_id(picked_id) if picked_id else None
        if entry is None:
            if pool is None:
                return None
            continue
        own = entry["topic"] in (topic, GENERAL_TOPIC)
        answers, holds, service = await ai_match.ai_answers(text, entry["questions"][0], entry["answer"], within=within,
                                                            service="" if own else entry["topic"], items=items, about=about)
        if answers and own:
            return entry
        about_it = services.detect_services(entry["answer"])  # "...una foto de la alfombra o moqueta"
        if (about_it and not set(about_it) & set(theirs)) or (
                not theirs and any(services.get(key).picked_up for key in services.detect_services(entry["questions"][0]))):
            holds = False
        if answers and holds:
            return {**entry, "topic": topic or GENERAL_TOPIC, "of": entry["topic"], "ambiguous": False}
        if answers and service == entry["topic"]:  # their message is about that one
            return {**entry, "ambiguous": False}
        if answers and not (topic or theirs):
            return {**entry, "ambiguous": True}
        refused.add(picked_id)
        logger.info("%r doesn't answer %r - not used", picked_id, text)
    return None


async def _handle_customer_message(channel: Channel, message: dict, profile_name: Optional[str]) -> None:
    if not first_time_seen(message["id"]):
        return  # a retried webhook delivery

    sender = message["from"]
    number = _message_numbers[sender] = _message_numbers.get(sender, 0) + 1  # on arrival: see _held
    note_contact(sender, channel.id, _timestamp(message) or time.time())  # the panel's statistics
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
            moved = message.get("type") in _SENT_TYPES and conversation.last_channel not in (None, channel.id)
            if moved:
                _to_another_number(channel, conversation)
            _current[sender] = {"message": message, "quiet": time.time() - quiet_since, "moved": moved}
            if profile_name:
                conversation.name = profile_name
            if message.get("type") in _SENT_TYPES:
                conversation.last_message_sent_at, conversation.last_channel = _timestamp(message), channel.id
            if channel.id not in conversation.channels:
                conversation.channels.append(channel.id)
            await returning.look_up(conversation)  # a client from before? (their contact in Odoo - once a week)
            odoo_sync.resume(conversation)  # they've none yet, or an Odoo sync failed earlier
            visits.heard(channel, conversation, visits.CUSTOMER, _said_in(message), _timestamp(message))  # "Ok" to "el martes a las 10"
            try:
                await _process_customer_message(channel, conversation, message, reading)
            finally:
                if sender in _held:  # what they write next in the burst may be about it (_named_before)
                    _held[sender].setdefault("texts", []).append(_said_in(message))
                _answers.pop(sender, None)
                try:
                    if sender not in _held:  # a reply held for the burst: the notices go after it (_reply_when_quiet)
                        _tell_notices(conversation)  # as of when they wrote it: before _current goes (_staff_writing)
                finally:
                    _current.pop(sender, None)
                stats.note_asked(conversation)  # what they ask for and from where, as far as they've said it
                conversations.save(conversation)
    finally:
        if reading and not reading.done():
            reading.cancel()  # not needed after all
        if sender in _held:
            run_alongside(_reply_when_quiet(sender, number))


def _to_another_number(channel: Channel, conversation: Conversation) -> None:
    """They wrote to one of our numbers before, and now to the other, `channel`: the same customer (Conversation.on_another_number).
    What they'd just written there has its reply there first."""
    logger.info("[%s] %s writes to this number now - to %s until now", channel.id, conversation.phone, conversation.last_channel)
    held = _held.pop(conversation.phone, None)
    before = get_channel(held["channel"]) if held else None
    if before is not None:
        _say_held(before, conversation, held)
    conversation.on_another_number(channel.id)


def _came_by_another(channel: Channel, request: dict) -> bool:
    """Staff got this request from our other number."""
    return request.get("channel") not in (None, channel.id)


async def _follow_up_then(channel: Channel, conversation: Conversation, message: dict, staffs: Optional[str]) -> bool:
    """_follow_up, for a message that was staff's when it was written (_staffs_when_written): the date step it holds for the burst is
    said - or not - as that, when it's said (_say_date_step)."""
    before = (_held.get(conversation.phone) or {}).get("date_step")
    if not await _follow_up(channel, conversation, message):
        return False
    step = (_held.get(conversation.phone) or {}).get("date_step")
    if staffs and step is not None and step is not before:
        step["staffs"] = staffs
    return True


async def _process_customer_message(channel: Channel, conversation: Conversation, message: dict,
                                    reading: Optional[asyncio.Task] = None) -> None:
    sender = conversation.phone
    staffs = _staffs_when_written(conversation, message)  # read late, as of when they wrote it
    if sender in _current:
        _current[sender]["staffs"] = staffs  # ... and so the date step for it (_say_date_step)
    if conversation.bot_off_at is not None or staffs == _ANSWERED:
        # stopped for them in the admin panel - or staff have written to them since they wrote it (read late: they've answered it):
        # nothing goes to them, whatever they write - the date step and the replies to the bot's own question, which go through
        # staff's pause, included. What they tell is still noted, as while staff write: their answer to the price recorded and staff
        # told of a yes or a date asked for (_follow_up, _say_date_step), the rest in the request
        if conversation.bot_off_at is not None:
            logger.info("[%s] the bot is stopped for %s in the admin panel - no reply", channel.id, sender)
        else:
            logger.info("[%s] staff have written to %s since they wrote this (read late): theirs - no reply", channel.id, sender)
        if message.get("type") == "document":  # its name goes with the request; what they wrote with it is their message
            _note_file(channel, conversation, message)
            if _said_in(message):
                message = {**message, "type": "text", "text": {"body": _said_in(message)}}
        if not await _follow_up_then(channel, conversation, message, staffs):
            await _note_while_paused(channel, conversation, message, reading)
        return
    paused = staffs == _PAUSED  # staff's pause ran when they wrote it - read at once, it runs now
    if await _about_a_job(channel, conversation, message):
        return
    if message.get("type") == "document":
        _note_file(channel, conversation, message)
        if _said_in(message):  # what they wrote with it is their message
            message = {**message, "type": "text", "text": {"body": _said_in(message)}}
    if message.get("type") == "text" and not paused and asks_for_call(_said_in(message)):
        await _call_back(channel, conversation, message)
        return
    if await _follow_up_then(channel, conversation, message, staffs):
        return
    if paused and not (message.get("type") == "text" and _own_question_pending(conversation)):
        logger.info("[%s] staff replied to %s by hand recently - bot quiet, skipping auto-reply", channel.id, sender)
        await _note_while_paused(channel, conversation, message, reading)
        return
    if not paused and await _back_to_chat(channel, conversation, message, reading):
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

    if _may_begin(conversation, text):
        opening = await _opening(conversation, text)
        if opening.announces:  # "Quería preguntarles una cosa", in words we don't have
            _hold(channel, conversation, hello, go_ahead=text)
            return
        if opening.starts:  # "Buenos días, quería información", "Quiero consultar disponibilidad y presupuesto para una limpieza"
            await _begin(channel, conversation, text, hello, opening)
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

    # what they've asked us waits for the item it's about: do they name it now?
    waiting = conversation.pending_question
    if waiting:
        topic, said = await _topic_said(conversation, text), await _first_look(conversation, text)
        collecting = conversation.is_collecting() and not _staffs(conversation)
        # the FAQ has nothing of its own on some ("Unas placas solares"); what's for a specialist, they'll talk to them about
        named = topic or (collecting and bool(set(said.services) - {services.OTHER}))
        unread = CLARIFY_SERVICE_MESSAGE in (_held.get(sender) or {}).get("said", [])  # two questions in a burst: both wait
        if named or conversation.services or not (conversation.is_collecting() or unread):  # else we're still asking them what to clean
            conversation.pending_question = None
        if named:
            conversation.topic = topic
            # "Un sofá", and nothing else, has its answer; "Un sofá de 3 plazas, no tengo foto. ¿Hacéis factura?", to what we ask them
            # for a quote, is taken in like any other message - and so is one that wants it cleaned, or asks something else
            if await _answer_waiting(channel, conversation, waiting, text, hello) and not (collecting or said.question or wants_it(text)):
                return
        # no service named, or nothing the FAQ has on it ("¿Hacen presupuestos por WhatsApp?" - "Para un sofá"): a fresh message

    placed = conversation.is_with_staff() and await _note_place(conversation, text)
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
        if await _about_theirs(channel, conversation, text, placed):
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
    another = bool(_current[sender].get("new"))  # read as a new request (_back_to_chat)
    if last is not None and not another and (asks_for_quote(text) or budget.asks_amount(text)) \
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
    if _for_a_person(conversation) and budget.asks_amount(text) and not services.detect_services(text):
        _for_staff(channel, conversation)  # "Tengo cita mañana" + "¿Cuánto me va a costar?"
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
    them (as of what they wrote: _staff_writing), only noted. True when that's what the message was."""
    kind = message.get("type")
    if kind not in _SENT_TYPES:
        return False
    text, still = _said_in(message), _looking_for_work(conversation)
    job = kind == "document" and jobs.is_cv(message["document"].get("filename"))
    if not job and text:
        job = jobs.says_so(text, still) if _staff_writing(conversation) else (await _first_look(conversation, text)).job
    elif not job:
        job = still
    if not job:
        return False
    logger.info("[%s] %s is looking for work, not for a cleaning: %s", channel.id, conversation.phone, text or f"[{kind}]")
    conversation.job_seeker_at = time.time()
    if _looking_for_work(conversation):  # nothing to ask them: not the intake a greeting opened, nor a file for it
        conversation.stage, conversation.files = "idle", []
    if _staff_writing(conversation):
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
    alfombra?", for all its "?", or "¿Cuándo podríais venir a limpiar un sofá?", which got how long in advance to book."""
    if await _asks_if_we_do(conversation, text):
        return True
    named, own = bool(services.detect_services(text)), without_opening(text)
    if _asked_as_in_faq(conversation, text):
        return named and asks_for_quote(text)
    parsed = await _reading_of(conversation, text)
    if parsed is not None and not named:  # "quiero limpiar mi sova": the AI knows
        named = any(key != services.OTHER for key in extraction_from_ai(parsed, text).services)
    no_question = parsed.get("pregunta") is False if parsed is not None else asks_if_possible(own)
    if not named or asks_for_quote(text) or no_question:
        return named
    if "?" in own:  # a doubt, or asking us for it: when we could come, or the price, in words that aren't ours ("Combien pour...?")
        return await _asks_only_for_us(conversation, text)
    return looks_like_order_intent(own) if parsed is None or own != text else parsed.get("pregunta") is not True


async def _asks_if_we_do(conversation: Conversation, text: str) -> bool:
    """"¿Limpiáis alfombras?", "¿Hacéis limpieza de tapicerías?" - of nothing that's for a specialist."""
    said = await _first_look(conversation, text)
    return said.asks_service and services.OTHER not in said.services


def _asked_as_in_faq(conversation: Conversation, text: str) -> bool:
    entry, _ = find_entry(text, topic=conversation.topic)
    return entry is not None and as_written(text, entry)


def _may_begin(conversation: Conversation, text: str) -> bool:
    """A message that names nothing to clean can be the start of a request (_opening): there's none of theirs under way, and
    what they write isn't about an earlier one, or what they talked about with us before - but for one that asks for it in so
    many words (asks_to_start), or read as something new (_back_to_chat): "Quiero presupuesto para otra limpieza"."""
    new = bool(_current[conversation.phone].get("new"))
    if (conversation.has_request_with_staff() and not new) or (conversation.is_collecting() and conversation.services):
        return False
    return asks_to_start(text) or new or not (conversation.requests or _talked_before(conversation))


async def _opening(conversation: Conversation, text: str) -> Opening:
    """What a message that names nothing to clean asks us for (intake.Opening), read once. Nothing of the kind when it says
    what it's about - something to clean, work for a specialist, a job with us, whether we work somewhere or clean something
    ("Sí.") -, only greets, thanks us or says where they are or when, or is one of the FAQ's questions as it's written there."""
    answers = _answers.setdefault(conversation.phone, {})
    if ("opening", text) not in answers:
        answers[("opening", text)] = await _read_opening(conversation, text)
    return answers[("opening", text)]


async def _asks_us_for(conversation: Conversation, text: str) -> Opening:
    """What the AI says a message asks us for (ai_match.ai_read_opening), asked once. Raises Unavailable when it can't be."""
    answers = _answers.setdefault(conversation.phone, {})
    if ("asks us for", text) not in answers:
        answers[("asks us for", text)] = opening_from_ai(
            await ai_match.ai_read_opening(text, jobs.STILL_LOOKING if _looking_for_work(conversation) else ""), text)
    return answers[("asks us for", text)]


async def _wants_a_cleaning_now(conversation: Conversation, text: str) -> bool:
    """One who wrote looking for work yesterday asks us for a cleaning today, naming nothing: "Necesito una limpieza a domicilio"."""
    if jobs.says_so(text):
        return False
    try:
        return (await _asks_us_for(conversation, text)).starts
    except ai_match.Unavailable:
        return False


async def _read_opening(conversation: Conversation, text: str) -> Opening:
    """_opening: the AI reads it; when it can't be asked, its words tell. "Hola, os mando medidas y fotos" is a start too - not "Ahora
    os mando una foto" to what we've asked."""
    if asks_to_start(text):
        return Opening(starts=True)
    if only_greets(text) or calls(text) or is_acknowledgement(text) or aftercare.announces_question(text) \
            or only_when(text) or place_only(text) or _asked_as_in_faq(conversation, text):
        return Opening()
    said = await _first_look(conversation, text)
    named = set(said.services) - {block.service for block in conversation.services}  # what we know of isn't in the message
    if named or services.detect_services(text) or said.job or said.gives_up or said.asks_service or said.asks_area:
        return Opening()
    try:
        opening = await _asks_us_for(conversation, text)
    except ai_match.Unavailable:
        opening = opening_from_words(text, budget.asks_for_date)
        opening.returns = opening.returns or returning.refers_back(text)
    if _for_a_person(conversation):  # "Tengo cita el jueves" + "¿Podéis venir antes?", "¿Cuánto me va a costar?", "Ubicación": about that
        words = opening_from_words(text, lambda _: False)
        opening = replace(opening, starts=(words.starts or words.maybe) and not budget.asks_amount(text))
    elif said.photo_promised and not conversation.is_collecting():
        opening = replace(opening, starts=True)
    if opening.returns and _going_on(conversation, text):
        return replace(opening, starts=opening.starts or budget.says_yes_in_words(text), returns=False)
    return opening


def _going_on(conversation: Conversation, text: str) -> bool:
    """They've asked or told us something in this conversation already, and nothing of it speaks of another day: "Vale, adelante" is
    about that."""
    chat = _current[conversation.phone].get("chat")
    if chat is None or chat.earlier():
        return False
    said = [before for before in chat.said_now() if not (
        only_greets(before) or calls(before) or is_acknowledgement(before) or aftercare.announces_question(before))]
    return bool(said) and not any(map(returning.refers_back, [*said, text]))


async def _asks_anew(conversation: Conversation, text: str) -> bool:
    """They ask for a quote, an appointment or information as one who writes for the first time does: not saying of what, and with
    nothing that takes up an earlier conversation."""
    opening = await _opening(conversation, text)
    return (opening.starts or opening.maybe) and not opening.returns and not (await _first_look(conversation, text)).ours


async def _begin(channel: Channel, conversation: Conversation, text: str, hello: str, opening: Opening) -> None:
    """They ask for a quote, an appointment or information without saying what to clean: what to clean and where is the reply, as
    staff ask it (the client, 2026-12-17: "No ha contestado bien. No ha preguntado que desea lavar. En q ciudad esta") - where,
    only if it isn't in it ("...el servicio de limpieza en Madrid"), nor what to clean if it's what they've just asked us about
    ("¿Cuánto tarda en secarse un sofá?" - "Vale, pues quiero presupuesto"). What else it tells is kept: when, that they've no photo
    to send. A question it asks besides is answered with them (_answer_question). Asked already and not answered: of the price,
    "en cuanto nos lo diga"; for anything else, what to clean is asked once more - "Quería información" got a bare "De acuerdo."."""
    told = await _open_request(conversation, text)
    if told:
        _answered_in_part(conversation, had_item=False)
    logger.info("[%s] %s asks for a quote or information, without saying what to clean: %s", channel.id, conversation.phone, text)
    if opening.question:
        await _answer_question(channel, conversation, text, hello, question=opening.question)
        return
    again = _asked_before(conversation, _ITEM_KEYS) and not told
    price, asks = again and asks_for_quote(text), "?" in text or asks_what_we_do(text)
    _hold(channel, conversation, hello or (_NOTED_OPENER if again and not (price or asks) else ""), force=True, unanswered=again,
          price=price, full=asks_what_we_need(text), insist=True)


async def _open_request(conversation: Conversation, text: str) -> bool:
    """The request of one who names nothing to clean, with what the message does tell: where they are, when, that they've no
    photo to send - and what they've just asked us about. True if it tells something."""
    said = await _first_look(conversation, text)  # with what we knew of them, before the request is opened
    city, area = (said.city, said.area) if said.city or said.postal_code else known_place(text)
    named = _asked_about_before(conversation)
    if not conversation.is_collecting():
        conversation.start_intake()
    conversation.asked_for = True
    said = replace(said, city=city, area=area, services={key: {} for key in named})
    read_town_answer(conversation, text, said)  # "Quiero presupuesto para una limpieza en Sevilla capital"
    told = apply_extraction(conversation, said)
    _remember_topic(conversation)
    _no_photo(conversation, text, said)
    return told


def _asked_about_before(conversation: Conversation) -> list:
    """The one thing we clean that they've named in this conversation, asking us about it."""
    chat = _current[conversation.phone].get("chat")
    named = chat.items() - {services.OTHER} if chat is not None and not chat.earlier() else set()
    return list(named) if len(named) == 1 else []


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


async def _note_place(conversation: Conversation, text: str, moved: bool = False) -> bool:
    """Where they are, said once staff have a request that went without it - work for a
    specialist, about which nothing is asked ("Es un local de 80 metros en Sevilla"), or one they didn't answer it for: kept
    with it, and not asked when they add a sofa. `moved`: or it isn't where they'd said ("Perdón, al final es en Dos Hermanas").
    True if it's new."""
    if not conversation.requests or (not moved and (conversation.city or conversation.postal_code)):
        return False
    said = await _first_look(conversation, text)
    if not (said.city or said.postal_code) or said.question:
        return False
    if not apply_extraction(conversation, Extraction(city=said.city, province=said.province, postal_code=said.postal_code,
                                                     in_main_city=said.in_main_city, area=said.area)):
        return False
    quote.place_given(conversation.requests[-1], conversation)
    return True


async def _about_theirs(channel: Channel, conversation: Conversation, text: str, placed: bool) -> bool:
    """While staff have their request. What they tell of it - "Es de 4 plazas", "Perdón, es de 2x3", "En Mijas" (`placed`: _note_place) -
    goes on it, and staff are told: they were pricing 3 seats. And they may ask for it as if for the first time, to our other number or with
    an advert's text: nothing is asked again, nor answered with how sofas are priced - the client (2026-12-17), on one who had
    sent it minutes before to our other number: "aquí ha contestado mal". "Ya tenemos su solicitud. En breve le daremos su presupuesto
    personalizado." True when that's the reply."""
    if (await _first_look(conversation, text)).ours:  # "Quiero poner una queja", "Necesito cambiar la cita": staff's, not an FAQ's policy
        _for_staff(channel, conversation)
        return True
    if not conversation.requests or quote.is_specialists(conversation.requests[-1]):
        return False
    placed = placed or await _note_place(conversation, text, moved=True)
    if await _note_details(conversation, text) or placed:
        conversation.requests[-1] = quote.told_more(conversation.requests[-1], conversation)
        odoo_sync.detail_told(conversation, conversation.requests[-1], text)
        _tell_detail(channel, conversation, text)
    if not await _asks_again(conversation, text):
        return False
    logger.info("[%s] %s asks for what staff already have: %s", channel.id, conversation.phone, text)
    _for_staff(channel, conversation, same=True,
               line=aftercare.ALREADY_HAVE if _awaits_price(conversation.requests[-1]) else aftercare.CONTACT)
    return True


async def _note_details(conversation: Conversation, text: str) -> bool:
    """What a message tells of the items staff have, noted: their size, how many, a stain. True if any of it is new."""
    said = await _first_look(conversation, text)
    if "?" in text or said.question:
        return False
    items = {key: values for key, values in said.services.items() if key != services.OTHER and conversation.block(key) is not None}
    return bool(items) and apply_extraction(conversation, Extraction(
        services=items, notes=said.notes, vague=said.vague, unknown=said.unknown, pieces=said.pieces, several=said.several,
        another=said.another, anew=said.anew, corrects=said.corrects, restated=said.restated))


def _tell_detail(channel: Channel, conversation: Conversation, text: str) -> None:
    """Staff are told once the customer stops writing: "Es de 4 plazas" + "y es beige" is one notice."""
    held = _held_for(channel, conversation)
    held["details"].append(text)
    if settings.reply_wait_seconds <= 0:
        staff.notify_waiting(channel, conversation.requests[-1], text, staff.DETAIL)


async def _asks_again(conversation: Conversation, text: str) -> bool:
    """They ask for what staff have already, as one who writes for the first time does: "Necesito una limpieza de mi sofá", "Quiero consultar
    disponibilidad y presupuesto para una limpieza a domicilio". Not how much it is ("¿Cuánto me costaría?"), nor something about it,
    nor whether we do it ("¿Limpiáis sofás, verdad?": "Sí.") or what else we do, nor that they're waiting for it."""
    if budget.asks_amount(text) or aftercare.only_awaits(text) or asks_what_we_do(text) or await _asks_if_we_do(conversation, text):
        return False
    named = [key for key in services.detect_services(text) if key != services.OTHER]
    if not named:
        return await _asks_anew(conversation, text)
    wants = wants_it(text) or asks_for_quote(text) or any(services.named_anew(text, key) for key in named)
    if not wants:  # "Limpieza de mi sofá"
        try:
            wants = (await _asks_us_for(conversation, text)).starts
        except ai_match.Unavailable:
            return False
    if not (wants and await _asks_for_it(conversation, text)):
        return False
    # "¿Limpiáis sofás de piel?" is a doubt, for all that it reads as asking for it now and then: the FAQ has its answer
    entry = await _faq_entry(conversation, text) if (await _first_look(conversation, text)).question else None
    return entry is None or asks_for_quote(entry["questions"][0])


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
    """They ask whether we work where they are - "¿Trabajáis en Málaga?", "Hola, venís a Coín?" - or where we do; not whether it
    costs more there ("¿Sale más caro por vivir fuera de la capital?" got a "Sí."). As staff answer it: "Sí." and what they'd
    like cleaned - the place known from then on -, or where they are. A place the price sheet doesn't have, once something is
    going on, is for staff to answer. The FAQ only has where bedbugs are treated: that, when it's about them. True when that's
    what it was."""
    asked, said = area_asked(text), await _first_look(conversation, text)
    items = [key for key in dict.fromkeys([*said.services, *services.detect_services(text)]) if key != services.OTHER]
    if not said.asks_area or "bedbugs" in items or (not items and conversation.topic == "chinches"):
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
            _hold(channel, conversation, lines(hello, _YES if go else ""), force=True, full=starts, insist=True)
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
                           priced: Optional[dict] = None, question: str = "") -> None:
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
    given us ("Nos pasas las medidas y te damos presupuesto": without_asking); if that's all it says, it isn't one.
    `question`: what they want to know in a message that asks for a quote naming nothing (_begin) - "Quiero presupuesto para una
    limpieza. ¿El desplazamiento está incluido?": its answer, and what to clean and where - once they stop writing: the next
    message may tell it. One whose answer depends on what they want cleaned ("¿Cuánto tarda en secarse?") is answered once they
    say it (_answer_waiting). From a town we don't serve, that's the answer to whatever they ask about the job."""
    if priced is None and not question and await _about_area(channel, conversation, text, hello):
        return
    if priced is None and not question and await _asks_if_we_do(conversation, text):  # ... what staff have already, or nothing new
        theirs = conversation.requests[-1] if conversation.is_with_staff() and conversation.requests else None
        if theirs and _came_by_another(channel, theirs) and _awaits_price(theirs) and aftercare.ALREADY_HAVE not in conversation.last_reply:
            _for_staff(channel, conversation, line=lines(_YES, aftercare.ALREADY_HAVE), same=True)
            return
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, _YES)))
        return
    if priced is None and conversation.is_collecting() and not _staffs(conversation) and _not_served(conversation):
        _hold(channel, conversation, hello, force=True)  # they're told so (_declined_area)
        return
    # nobody staff know: what they ask for is asked for anew
    anew = not conversation.has_request_with_staff() and (not _talked_before(conversation) or bool(_current[conversation.phone].get("new")))
    if priced is None and not question and anew and _quoting(conversation) and not conversation.line_counts \
            and budget.asks_for_date(text) and not opening_from_words(text, budget.asks_for_date).question:
        # "Quiero limpiar mi sofá" + "¿Tenéis disponibilidad?", with nothing asked of them yet: the request itself - staff ask where,
        # and a photo. Once we've asked, "¿Cuándo podríais venir?" is staff's to answer
        await _open_request(conversation, text)
        _hold(channel, conversation, hello, force=True, full=True)
        return
    entry, repeat = await _faq_entry(conversation, question or text, within=text if question else ""), False
    current_topic = conversation.topic = await _topic_said(conversation, text) or _topic_before(conversation, text) or conversation.topic
    asks = "?" in text or wants_to_know(text) or (await _first_look(conversation, text)).question
    if entry and not (asks or question or asks_for_quote(text)) and asks_for_quote(entry["questions"][0]) and not as_written(text, entry):
        entry = None  # "Es de 4 plazas" tells us something: it doesn't ask how sofas are priced
    if entry and priced is not None and (entry["topic"] != GENERAL_TOPIC or not _beyond_price(text, entry)):
        entry = None  # "¿ya tienen el presupuesto?" asks for the price, not about payment terms
    if entry and priced is None and _quoting(conversation) and budget.asks_for_date(question or text) and not as_written(question or text, entry):
        entry = None  # "¿Cuándo podríais venir?", in the middle of it: the day, which staff give - not how far ahead to book
    if entry and entry.get("of", entry["topic"]) != GENERAL_TOPIC and _about_specialists_work(conversation, text):
        entry = None  # "Es un local de 80 metros": theirs to answer - the FAQ has how moquetas are priced
    # "No dispongo de fotos ahora, ¿me dais un precio orientativo?", naming nothing: what to clean and where, as any request
    wants_quote = asks_approximate(text) or (says_no_photo(text) and asks_for_quote(text))
    if entry and wants_quote and entry["topic"] != GENERAL_TOPIC and (entry.get("ambiguous") or not current_topic) \
            and conversation.stage == "idle" and not services.detect_services(text) and not _talked_before(conversation):
        entry = None  # how one of them is priced isn't it: "...en cuanto nos envíes una foto"
    # ambiguous match from a different topic than expected - ask, don't guess
    if entry and entry.get("ambiguous") and entry["topic"] != current_topic:
        if question:  # what to clean is what we ask them
            _wait_for_item(conversation, question)
            _hold(channel, conversation, hello, force=True, insist=True)
            return
        await _keep_what_it_tells(conversation, text)
        _wait_for_item(conversation, text)
        _hold(channel, conversation, hello, said=CLARIFY_SERVICE_MESSAGE)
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
        elif answer and (question or (_held.get(conversation.phone) or {}).get("said")):
            _hold(channel, conversation, hello, force=bool(question), insist=True if question else None, said=answer)
            return
        elif answer:
            _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, answer)))
            _remember_answer(conversation, answer)
            _send_on_if_ready(channel, conversation)
            return
    if question:
        if repeat or await _asks_only_for_us(conversation, question):
            _hold(channel, conversation, hello, force=True, insist=True)
        else:  # no answer covers it: staff's - and what to clean and where
            logger.info("[%s] %s asked something no FAQ answer covers: %s", channel.id, conversation.phone, question)
            _for_staff(channel, conversation, line=aftercare.QUESTION_PASSED_ON, resume=True, insist=True)
        return
    if priced is not None:  # "¿Cuánto era?" -> "El precio que le indicamos es de 90 €."
        label = budget.price_label(priced)
        reply = aftercare.PRICE_GIVEN.format(price=label) if label else aftercare.QUESTION_PASSED_ON
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, reply)))
        return
    if any(conversation.block(key) is None for key in services.detect_services(text)) and not (
            asks and speaks_of_own(text) and not budget.asks_for_date(text) and await _asks_something(conversation, text)):
        if await _request_items(channel, conversation, text):
            return
    if _quoting(conversation) and (asks_for_quote(text) or (
            "?" in text and not budget.asks_for_date(text) and await _asks_only_for_us(conversation, text))):
        # "¿Cuánto costaría limpiarlas?", "Málaga capital. ¿Cuánto?": the quote being collected
        _hold(channel, conversation, hello, force=True, price=True)
        return
    # ... and "¿Cuándo podríais venir?" in the middle of it is staff's to answer, not another way to ask for it
    if anew and (wants_quote or asks_what_we_need(text) or (not _quoting(conversation) and (
            (budget.asks_for_date(text) and not _for_a_person(conversation)) or await _asks_anew(conversation, text)))):
        # "Me gustaría tener un presupuesto", "¿Qué necesitáis saber?": not "no le he entendido" nor "lo
        # consultaremos" - what to clean and where (client, 2026-12-08: "debería decir en qué ciudad está,
        # qué desea lavar"); asked for, it's said again even if it was just asked
        logger.info("[%s] %s asks how to get a quote: %s", channel.id, conversation.phone, text)
        await _open_request(conversation, text)
        _hold(channel, conversation, hello, force=True, full=True)
        return
    if _looking_for_work(conversation):  # nothing we know of, from someone looking for work: about that
        _hold(channel, conversation, hello, job=text)
        return
    if asks:
        if (await _opening(conversation, text)).announces:  # "¿Puedo haceros una pregunta?": nothing to answer yet
            _hold(channel, conversation, hello, go_ahead=text)
            return
        # a clear question no FAQ answer covers ("¿Tenéis tienda física?"): staff will answer it, and
        # are told - "no le he entendido" to it gives the bot away; mid-request, what we still need follows
        logger.info("[%s] %s asked something no FAQ answer covers: %s", channel.id, conversation.phone, text)
        await _keep_what_it_tells(conversation, text)
        _for_staff(channel, conversation, line=aftercare.QUESTION_PASSED_ON, resume=True)
    elif conversation.has_request_with_staff():
        # a detail, when they're free, something for the price: staff's
        logger.info("[%s] %s wrote something for staff (request with them): %s", channel.id, conversation.phone, text)
        _send_reply(channel, conversation, _greeted(hello, _with_resume(conversation, aftercare.PASSED_ON)))
    elif conversation.is_collecting() and not _staffs(conversation):
        _hold(channel, conversation, lines(hello, _NOTED_OPENER), force=True)
    elif _talked_before(conversation):  # something about what they have with us: not "no le he entendido"
        _for_staff(channel, conversation, _current[conversation.phone]["chat"])
    elif repeat or _on_an_answer(conversation, text) or _for_a_person(conversation) \
            or any(_waiting(conversation).get(key) for key in ("said_at", "told_at")):
        # "no se va el olor", to the answer they've had; "Os mando la dirección", for the appointment they have: staff's - and from
        # one waiting for staff, told so or not: their "En breve un comercial..." refused, staff were told all the same - it's said again
        _for_staff(channel, conversation)
    elif not conversation.last_reply:  # the first thing they write: "Vengo de la web", "Hola, soy Ana, de Coín"
        logger.info("[%s] %s writes for the first time, naming nothing: %s", channel.id, conversation.phone, text)
        await _open_request(conversation, text)
        _hold(channel, conversation, hello, force=True, full=True)
    else:
        _send_reply(channel, conversation, _greeted(hello, FALLBACK_MESSAGE))


def _wait_for_item(conversation: Conversation, question: str) -> None:
    """A question whose answer depends on what they want cleaned, kept for when they name it - one a line."""
    waiting = [*(conversation.pending_question or "").split("\n"), " ".join(question.split())]
    conversation.pending_question = "\n".join(dict.fromkeys(filter(None, waiting)))


async def _answer_waiting(channel: Channel, conversation: Conversation, waiting: str, named: str, hello: str = "") -> bool:
    """The questions that waited for what they want cleaned (_wait_for_item), now that they've told us, or a photo shows it
    (`named`): the reply to that opens with their answers (_say_held). One the FAQ has nothing on goes to staff. True if any is
    answered - or if it's all they wanted: the item, named for staff to know, isn't one more to add to what they have."""
    answered = False
    for question in waiting.split("\n"):
        entry = await _faq_entry(conversation, question, within=f"{question}\n{named}")
        if entry is not None and entry["topic"] in (conversation.topic, GENERAL_TOPIC):
            answer = without_asking(entry["answer"], given_already(conversation)) or entry["answer"]
            if not _answered_lately(conversation, answer):
                _hold(channel, conversation, hello, said=answer)
                answered = True
        elif not await _asks_only_for_us(conversation, question):
            logger.info("[%s] %s asked something no FAQ answer covers: %s", channel.id, conversation.phone, question)
            _for_staff(channel, conversation, line=aftercare.QUESTION_PASSED_ON, resume=True, insist=True, asked=question)
            answered = answered or conversation.has_request_with_staff()
    return answered


async def _asks_only_for_us(conversation: Conversation, question: str) -> bool:
    """A question that is the request itself, in other words - the price, when we could come, what we need to know ("¿Hacen
    presupuestos por WhatsApp?"): with nothing in the FAQ on it, what we ask them is the answer, not staff's."""
    try:
        asked = await _asks_us_for(conversation, question)
    except ai_match.Unavailable:
        return asks_for_us(question, budget.asks_for_date)
    return asked.starts and not asked.question


def _answer_key(answer: str) -> str:
    return hashlib.sha1(answer.strip().encode()).hexdigest()[:12]


def _answered_lately(conversation: Conversation, answer: str) -> bool:
    """The FAQ answer went out to them earlier on this occasion (history.OCCASION_SECONDS). Not sent again: "Consigo
    quitarle la mancha pero no se va el olor", right after the urine answer, had it a second time - the client
    (2026-12-12): "Repite el mismo texto". What they write then is staff's, as what no answer covers
    (_answer_question): a question is passed on, the rest noted."""
    at = conversation.answers_given.get(_answer_key(answer))
    return at is not None and time.time() - at < history.OCCASION_SECONDS


def _on_an_answer(conversation: Conversation, text: str) -> bool:
    """By its words, what they write is about an answer that went out to them earlier on this occasion - not sure enough to be
    answered with it, but to know what they're talking about."""
    entry, _ = find_entry(text, topic=conversation.topic)
    return entry is not None and _answered_lately(conversation, without_asking(entry["answer"], given_already(conversation)))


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
    """All staff have, or will once they stop writing, is work for a specialist (services.OTHER) and the message names nothing the
    bot handles: it's about that work, which only the FAQ's general answers (payment, invoices)
    cover - "¿Cómo hacemos para una visita?", of an awning, got how to book one for bedbugs."""
    if conversation.is_with_staff():
        theirs = bool(conversation.requests) and quote.is_specialists(conversation.requests[-1])
    else:
        theirs = conversation.is_collecting() and {block.service for block in conversation.services} == {services.OTHER}
    return theirs and not detect_topic_mention(text) and not services.detect_services(text)


def _for_a_person(conversation: Conversation) -> bool:
    """Someone of ours is to write to them about something they've told us - their appointment, a complaint: "En breve un comercial se
    pondrá en contacto con usted." has just been said, or will be once they stop writing."""
    held = (_held.get(conversation.phone) or {}).get("for_staff")
    return (bool(held) and held["line"] == aftercare.CONTACT) or (
        bool(_waiting(conversation).get("said_at")) and aftercare.CONTACT in conversation.last_reply)



async def _topic_said(conversation: Conversation, text: str) -> Optional[str]:
    """The service a message names, for the FAQ - also one whose name isn't in our words ("sillas", which we offer ourselves:
    "¿sobre qué es su pregunta: sofás y sillas, colchones...?"; "mi sova"; "die Matratze"): as it was read (_first_look)."""
    topic = detect_topic_mention(text)
    if topic is None:
        topics = {services.get(key).faq_topic for key in (await _first_look(conversation, text)).services} - {None}
        topic = topics.pop() if len(topics) == 1 else None
    return topic


async def _faq_entry(conversation: Conversation, text: str, about: str = "", within: str = "") -> Optional[dict]:
    """The FAQ entry that answers a message - in the topic it names, else the conversation's -
    or None. One of the FAQ's own questions, word for word, needs no judging; any other is for the AI to pick (that entry,
    another, or none: a date, a detail for staff), however much it looks like one of them: "...disponibilidad y presupuesto
    para una limpieza a domicilio" got what travel costs (2026-12-17). When the AI can't be asked, a question - "?" or "quería
    saber si..." - is answered by an entry that fits it; anything else only by one it matches both ways ("en dos" matched an
    answer about a second visit, "La casa tiene 90 metros" one about rugs: a detail is for staff).
    `about`: the work outside the catalogue they ask for (_other_work): only an entry about that
    same thing answers it - "¿Limpian locales comerciales?" isn't "¿Pueden hacer el servicio en
    un local comercial...?", whose words it has. What something costs that's being quoted isn't in the FAQ: "¿Cuánto
    sería?" was told, each time, that prices are worked out by the square metre. `within`: the whole message, when `text` is
    only the question in it."""
    theirs = _wants_cleaned(conversation, within or text)
    topic = (detect_topic_mention(text) if within else await _topic_said(conversation, text)) or _topic_before(conversation, within or text) \
        or conversation.topic or next(filter(None, (services.get(item).faq_topic for item in theirs)), None)
    quoting = _quoting(conversation)
    answers, key = _answers.setdefault(conversation.phone, {}), (text, topic, quoting, *theirs)
    if key not in answers:
        entry, written = None, False
        for said in dict.fromkeys([text, question_in(text)]):  # "Necesito limpiar dos alfombras. ¿Se lavan en casa?"
            found, _score = find_entry(said, topic=topic)
            if said != text and found is not None and topic and found["topic"] not in (topic, GENERAL_TOPIC):
                continue  # the question on its own says little: "¿Qué tengo que hacer?", next to a sofa, isn't about bedbugs
            written = found is not None and as_written(said, found)
            if written or (found is not None and (not about or names(about, found)) and (
                    matches_both_ways(said, found) or (_asks(text) and not about and fits(said, found)))):
                entry = found
                break
        if entry is not None and quoting and asks_for_quote(text) and not _beyond_price(text, entry):
            entry, written = None, False
        if not written and ai_match.is_configured():
            try:
                entry = await _ai_fallback_entry(text, topic, about=about, quoting=quoting, within=within, theirs=theirs)
            except ai_match.Unavailable:  # no credit, network: the match by its words
                entry = _of_which(entry, topic, theirs)
        elif not written:
            entry = _of_which(entry, topic, theirs)
        answers[key] = entry
    return answers[key]


def _of_which(entry: Optional[dict], topic: Optional[str], theirs: list) -> Optional[dict]:
    """An entry matched by its words alone, of a service they haven't named: nobody has judged that it holds for theirs. They're asked
    which it is - unless we know what they want cleaned: "¿lo recogéis?", of a sofa, isn't how rugs travel in the rain."""
    if entry is None or entry["topic"] in (topic, GENERAL_TOPIC):
        return entry
    return None if topic or theirs else {**entry, "ambiguous": True}


def _wants_cleaned(conversation: Conversation, text: str) -> list:
    """What they want cleaned, as far as we know: what the message names - or what they've asked us for, if it names nothing, or
    what they named earlier in the burst (_named_before)."""
    asked_for = conversation.services if conversation.is_collecting() or conversation.has_request_with_staff() else []
    named = services.detect_services(text) or [block.service for block in asked_for] or _named_before(conversation)
    return [key for key in named if key != services.OTHER]


def _named_before(conversation: Conversation) -> list:
    """What the latest of their messages before this one in the burst that names something to clean names: "Quería confirmar que
    os llegaron las alfombras" + "¿Y cuándo estarían de vuelta?" is about rugs - not how to turn a sofa's cushions over, nor
    "¿sobre qué es su pregunta...?" (2026-12-18)."""
    for said in reversed((_held.get(conversation.phone) or {}).get("texts") or []):
        named = services.detect_services(said)
        if named:
            return named
    return []


def _topic_before(conversation: Conversation, text: str) -> Optional[str]:
    """The FAQ topic of what they named earlier in the burst (_named_before), when `text` names nothing."""
    if services.detect_services(text):
        return None
    return next(filter(None, (services.get(key).faq_topic for key in _named_before(conversation))), None)


async def _asks_something(conversation: Conversation, text: str) -> bool:
    """Next to what they want cleaned there's a question of their own, for someone to answer ("Quiero limpiar dos colchones y
    quería saber si tenéis tienda") - not what it costs, nor just "¿me podéis ayudar?" or "¿qué tengo que hacer?": what we
    need to know is the answer to those, and to "¿se puede limpiar?"."""
    if asks_for_quote(text) or asks_if_possible(text):
        return False
    parsed = await _reading_of(conversation, text)
    return parsed.get("pregunta") is True if parsed is not None else not asks_to_start_loosely(text)


async def _request_items(channel: Channel, conversation: Conversation, text: str) -> bool:
    """A question naming something we clean that no FAQ answer covers, or work for a specialist
    (_other_work) - taken as asking for it: added to the intake, to the request staff have, or
    a new request."""
    if conversation.is_collecting():
        return await _handle_intake_reply(channel, conversation, text, requested=True)
    return await _start_intake(channel, conversation, text, quote=True, adding=conversation.is_with_staff())


async def _add_while_with_staff(channel: Channel, conversation: Conversation, text: str) -> bool:
    """The request is with staff and the customer asks for something new to be cleaned
    ("también quiero limpiar el colchón", "¿y cuánto costaría otro sofá?"): it's added
    to that request. False for anything else."""
    if _new_items(conversation, text) and await _asks_for_it(conversation, text):
        return await _start_intake(channel, conversation, text, quote=True, adding=True)
    return False


def _new_items(conversation: Conversation, text: str) -> list:
    """What a message names that staff don't have: another kind of item, or one more of the same ("otro sofá")."""
    return [key for key in services.detect_services(text)
            if conversation.block(key) is None or asks_one_more(conversation, key, text)]


def _add_to_request(conversation: Conversation, text: str) -> None:
    """The request staff have is opened again, for what they want besides (Conversation.add_to_request)."""
    new = _new_items(conversation, text)
    conversation.add_to_request()
    _open_one_more(conversation, new)


def _open_one_more(conversation: Conversation, new: list) -> None:
    """One more of what staff have ("otro sofá") is an item of its own: its own details, and its own photo - or what's asked instead of it,
    if they had none of the other. It was lost, and they were told how sofas are priced."""
    for key in new:
        theirs = conversation.block(key)
        if theirs is not None:
            conversation.services.append(ServiceBlock(service=key))
            if theirs.no_photo:
                mark_no_photo(conversation, have_none=True, items=[key])


def _with_resume(conversation: Conversation, answer: str, insist: bool = False, after_photo: bool = False) -> str:
    """An answer mid-intake, followed by what we were still waiting for -
    once per pending question, so a run of questions doesn't nag. Nothing asked yet - the message answered is the one
    that asks for the cleaning ("Necesito limpiar varias alfombras y quisiera saber si..."): the questions as they are, the
    way staff go on. Not once staff have taken the intake up by hand, nor when, reminded of it, they say they'll send it
    ("Luego te la mando. ¿Trabajáis los sábados?"). What the questions ask for isn't asked in the answer too ("...con las
    medidas y una foto te damos precio"): the questions alone, if the answer says nothing else. `insist`: their message asked
    for a quote too - what to clean is asked again, though they've just read it - and `after_photo`: as in _lines_to_send."""
    if not conversation.is_collecting() or _staffs(conversation) or (_current.get(conversation.phone) or {}).get("will_send"):
        return answer
    conversation.faq_interruptions += 1
    pending = next_question(conversation, again=reminded(conversation))
    if pending is None:
        return answer
    question, asking = pending
    to_send = _lines_to_send(conversation, question, crossed=_crossed(conversation) and not after_photo, acknowledging=False,
                             after_photo=after_photo, insist=insist)
    if not to_send or (not after_photo and _same_question("\n".join(to_send), conversation.resumed)):
        return answer  # what they've just read isn't asked again ("¿...?" crossed by their question)
    starts = not (conversation.line_counts or conversation.last_asked)  # staff's question by hand too (_quote_from_chat)
    resumed = "\n".join(to_send)

    def asked() -> None:  # once the reply has gone (_send_reply): one that didn't asked nothing
        conversation.resumed = resumed
        _count_sent(conversation, to_send)
        record_asked(conversation, question, asking)
        conversation.last_asked_id = conversation.last_asked_delivered_at = None  # crossed: judged by when it was sent
    _asks_pending[conversation.phone] = asked
    answer = without_asking(answer, asked_for(resumed))
    if not answer:
        return resumed
    return f"{answer}\n\n{resumed if starts else resume_text(resumed)}"


def _ask_next(channel: Channel, conversation: Conversation, opener: str, force: bool = False) -> None:
    """Ask for whatever's still missing, or close the intake once nothing is - once the
    customer stops writing (_hold)."""
    _hold(channel, conversation, opener, force=force)


def _held_for(channel: Channel, conversation: Conversation) -> dict:
    """What's held for the customer's burst (with REPLY_WAIT_SECONDS=0 nothing is: each reply is said
    at once). "reply": a reply of the intake / courtesies was asked for (_hold) - not for an entry
    made only for the date step, something for staff or a kept greeting. "back": the burst came after a quiet
    while (_BACK_AFTER_SECONDS) - what we asked is far up the chat. "staffs": whether its latest message that adds to it was staff's
    when it was written (_staffs_when_written) - read late, the reply to the burst is as of then (_say_held)."""
    held = _held.get(conversation.phone) if settings.reply_wait_seconds > 0 else None
    if held is None:
        quiet = (_current.get(conversation.phone) or {}).get("quiet", 0)
        held = {"opener": "", "force": False, "photo": False, "fallback": None, "courtesy": None, "date_step": None,
                "reply": False, "reminder": False, "unanswered": None, "go_ahead": None, "full": False, "job": None,
                "file": False, "for_staff": None, "answer": None, "by_photo": False, "waits": None, "price": False,
                "will_send": False, "insist": None, "said": [], "details": [], "texts": [], "back": quiet >= _BACK_AFTER_SECONDS}
        if settings.reply_wait_seconds > 0:
            _held[conversation.phone] = held
    held["channel"] = channel.id
    if conversation.phone in _current:  # a message being handled adds to it
        held["staffs"] = _current[conversation.phone].get("staffs")
    return held


def _hold(channel: Channel, conversation: Conversation, opener: str = "", force: bool = False,
          photo: bool = False, fallback: Optional[tuple] = None, courtesy: Optional[str] = None,
          reminder: bool = False, unanswered: Optional[bool] = None, go_ahead: Optional[str] = None,
          full: bool = False, job: Optional[str] = None, file: bool = False, answer: Optional[tuple] = None,
          waits: Optional[dict] = None, price: bool = False, will_send: bool = False, insist: Optional[bool] = None,
          said: str = "", replied: str = "") -> None:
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
    collected will cost (_ask_now). `will_send`: reminded of what's missing, they say they'll send it (_ask_now). `insist`: they've
    told or sent us something: what to clean, or where, if it's still open, is asked again (_lines_to_send) - False: not now
    ("Luego os digo"), whatever else there's in the burst. `said`: the FAQ's answer to a question that waits with the rest
    (_answers_held): the reply opens with it. `replied`: what they wrote back to what we'd asked (_handle_intake_reply) - an answer
    the bot can't read still counts (_ask_now `replies`).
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
    if insist is not None:
        held["insist"] = insist if held.get("insist") is None else held["insist"] and insist
    if said and said not in held["said"]:
        held["said"].append(said)
    if replied:
        held["replies"] = held.get("replies", []) + [replied]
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
        _tell_notices(conversation, held)
        conversations.save(conversation)


def _answers_held(conversation: Conversation, held: dict) -> str:
    """What the FAQ has on the questions of the burst, and on those that waited for the item. "¿Sobre qué es su pregunta: sofás y
    sillas...?" goes last - and not if they've named it meanwhile, or the reply asks what to clean anyway. "" once they've
    called the request off."""
    if held.get("answer") and conversation.stage == "idle":
        return ""
    said = [answer for answer in held["said"] if answer != CLARIFY_SERVICE_MESSAGE]
    for answer in said:
        _remember_answer(conversation, answer)
    if _asks_which(conversation, held):
        said.append(CLARIFY_SERVICE_MESSAGE)
    return "\n\n".join(said)


def _asks_which(conversation: Conversation, held: dict) -> bool:
    asks_item = held["force"] and conversation.is_collecting() and not _asked_before(conversation, _ITEM_KEYS)
    return CLARIFY_SERVICE_MESSAGE in held["said"] and bool(conversation.pending_question) and not asks_item


def _say_held(channel: Channel, conversation: Conversation, held: dict) -> None:
    """The reply to the customer's burst of messages: what we still need (or the request
    is with staff now), opened as _hold gathered; for photos, the thanks - or that they
    show something else than what was asked for, and the right photo is asked for - or,
    photos of what staff already have, that we pass them on. The date step (_date_step)
    first - also while staff are writing; the rest only when they aren't, as of the burst (_staff_writing: read late, it's
    then - "Muchas gracias", written while staff wrote, gets nothing). Courtesies get
    one reply for the whole burst ("Gracias" + "Hasta luego": "A usted. Que tenga un buen día.").
    What the FAQ answers to them (_answers_held) goes before what we ask. A request called off in the burst that asked for it
    ("Quiero presupuesto" + "Perdón, me he equivocado de número") is answered as that.
    A burst that a reply has answered already still sends on what's ready for staff: "[foto]" +
    "¿Cómo se paga?" answered the question and left the request there. A question for staff next to work for a specialist: the
    specialist will answer it - "Lo consultaremos..." and "le paso con un especialista..." were two replies that said the same."""
    greeting, step, for_staff = _greeting_in(held["opener"]), held.get("date_step"), held.get("for_staff")
    if step and for_staff:  # "Necesito la factura" + "¿Cuándo podéis venir?": one reply, and one notice with both
        step = {**step, "text": "\n".join(for_staff["texts"] + [step["text"]])}
    thanks = held["photo"] and conversation.is_with_staff()  # "¿Cuándo podríais venir?" + [foto] of what they have already
    if step and _say_date_step(channel, conversation, step, lines(greeting or step["hello"], _THANKS_OPENER) if thanks else greeting):
        greeting = ""
        held = {**held, "opener": "" if _greeting_in(held["opener"]) else held["opener"], "courtesy": None, "fallback": None,
                "go_ahead": None, "for_staff": None, "answer": None,  # "Buenas" + "Sí, quiero el servicio": no "Dígame." after
                "photo": held["photo"] and not thanks}
    if _staff_writing(conversation, held):
        _say_thanks_for_price(channel, conversation, held, greeting)  # the bot's own reply to their price, as the date step
        return  # staff are talking to them
    # looking for work, or something only staff can answer: said also when an FAQ answer went out mid-burst
    said, for_staff, details = _answers_held(conversation, held), held.get("for_staff"), held.get("details")
    by_specialist = bool(for_staff) and not said and for_staff["line"] == aftercare.QUESTION_PASSED_ON \
        and _ready_for_staff(conversation) and bool(handed_over(conversation))
    if details and not for_staff and settings.reply_wait_seconds > 0 and conversation.requests:
        staff.notify_waiting(channel, conversation.requests[-1], "\n".join(details), staff.DETAIL)
    if held.get("job"):
        said = "\n\n".join(filter(None, [said, jobs.reply(conversation)]))
        if said:  # told already today: nothing again
            _send_reply(channel, conversation, _greeted(greeting, _with_resume(conversation, said)))
    elif for_staff and by_specialist:
        _say_for_staff(channel, conversation, **{**for_staff, "line": ""})  # only staff are told
    elif for_staff:
        _say_for_staff(channel, conversation, greeting=greeting, answers=said, details=bool(details), **for_staff)
    elif said:
        if conversation.is_collecting() and not _staffs(conversation) and _declined_area(channel, conversation, greeting):
            return
        if held["photo"] and not _ready_for_staff(conversation):  # else the closing thanks them for it
            said = f"{_THANKS_OPENER}\n{said}"
        if not (_asks_which(conversation, held) or held.get("will_send")):
            said = _with_resume(conversation, said, insist=bool(held.get("insist")), after_photo=held["photo"])
        _send_reply(channel, conversation, _greeted(greeting, said))
    if held.get("job") or for_staff or said or not held.get("reply", True):  # only the date step was held, or the burst is answered
        going_on = for_staff and held.get("reply") and conversation.is_collecting() and not _taken_up(conversation)
        if going_on or _ready_for_staff(conversation):  # "¿Y la factura de octubre?" + "También quiero lavar una alfombra"
            opener = lines(greeting, _THANKS_OPENER if held["photo"] else "") if by_specialist else ""
            _ask_now(channel, conversation, opener, after_photo=held["photo"])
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
    if held.get("answer") and (not held["force"] or conversation.stage == "idle"):  # "Quiero presupuesto" + "Perdone, ya no lo necesito"
        if _say_thanks_for_price(channel, conversation, held, greeting):
            return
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
             back=held.get("back", False), will_send=held.get("will_send", False) and not held["photo"], insist=bool(held.get("insist")),
             replies=held.get("replies") or [])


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
             unanswered: bool = False, price: bool = False, back: bool = False, will_send: bool = False, insist: bool = False,
             replies: Optional[List[str]] = None) -> None:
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
    `insist`: they've told us something, or sent it, but not what to clean, or where: asked again (_lines_to_send).
    `replies`: what they wrote back to our last question that answered some of it. When all that's still open is the rest of what
    it asked, which they've just read - no photo, and we know what and where -, that was their answer, in words the bot can't read
    ("Orina y caca de perro" to the stains and urine, the AI out of reach): the request goes to staff as it is, noted on the card -
    "De acuerdo." left them waiting for us and us for them (the client, 2026-12-21: "no ha contestado nada, solo ha dicho de acuerdo").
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
        after_photo=after_photo, insist=insist and not (price and unanswered))
    if not to_send:
        record_asked(conversation, question, asking, sent=False)  # what they have just above
        if to_specialist:
            _send_reply(channel, conversation, _greeted(_greeting_in(opener), _SPECIALIST_MESSAGE))
            return
        if crossed or not (force or opener):
            return
        if replies and force and not (reminder or will_send or price) and _answered_unread(conversation, question, asking):
            logger.info("[%s] %s answered what we asked in words the bot can't read - to staff as it is", channel.id, conversation.phone)
            _complete_intake(channel, conversation, after_photo=after_photo, greeting=_greeting_in(opener),
                             unclear=unanswered_details(conversation))
            return
        if not will_send and (unanswered or price or question == TOWN_QUESTION or (force and not reminder and not awaits_photo(conversation))) and all(
                conversation.line_counts.get(_line_key(line), 0) >= (1 if price and _line_key(line) in _WAITING_KEYS else 2)
                for line in question.split("\n")):
            logger.info("[%s] %s: asked twice, still not answered - to staff as it is", channel.id, conversation.phone)
            _complete_intake(channel, conversation, after_photo=after_photo, greeting=_greeting_in(opener),
                             unanswered=unanswered_details(conversation))
            return
        # not said again: it counts - and, asked for the price, all of it: they've been told it depends on that. Not while we
        # don't know what it's for: with nothing to quote, it isn't for staff yet
        _count_sent(conversation, [line for line in question.split("\n")
                                   if (price and conversation.services) or _line_key(line) in _WAITING_KEYS], said=False)
        said = lines(opener, _PRICE_ONCE_TOLD) if price else lines(opener) if opener else _NOTED_OPENER
        _send_reply(channel, conversation, said.rstrip(",") if is_greeting(said) and "\n" not in said else said)
        return
    body = "\n".join(([lines(opener)] if opener else []) + to_send  # the question's lines as next_question laid them out
                     + ([_SPECIALIST_FOR_THE_REST] if to_specialist else []))
    message_id = _send_reply(channel, conversation, body)
    if message_id is None:  # it didn't go (staff are told): nothing in it was asked - nor counted
        return
    record_asked(conversation, question, asking)
    _count_sent(conversation, to_send)
    conversation.last_asked_id, conversation.last_asked_delivered_at = message_id, None


def _answered_unread(conversation: Conversation, question: str, asking: list) -> bool:
    """All that's still open is what our last message asked, and they've just read it: no photo, nor what to clean or where."""
    shown = {_line_key(line) for line in conversation.last_reply.split("\n")}
    keys = [_line_key(line) for line in question.split("\n") if line.strip()]
    return bool(keys and conversation.services and (conversation.city or conversation.postal_code)) \
        and all(key in shown and key not in _WAITING_KEYS for key in keys) \
        and not any(services.get(service_key).details[detail_key].type == "photo" for service_key, detail_key in asking)


def _line_key(line: str) -> str:
    """A question line however it was sent: "Por cierto, ¿en qué ciudad...?" is "¿En qué ciudad...?"."""
    key = " ".join(plain(line).split())
    key = key[len("por cierto, "):] if key.startswith("por cierto, ") else key
    return _WAITING_KEYS[0] if key == _RESUMED_WAITING_KEY else key


def _asked_before(conversation: Conversation, keys: Tuple[str, ...]) -> bool:
    """One of our phrases has gone out to them - on any of its lines (_keys_of)."""
    return any(conversation.line_counts.get(key) for key in keys)


def _waiting_said(conversation: Conversation) -> None:
    """"Quedamos a la espera de la foto..." counts as said, all its lines: not said to them now."""
    for key in _WAITING_KEYS:
        conversation.line_counts.setdefault(key, 1)


def _lines_to_send(conversation: Conversation, question: str, crossed: bool = False,
                   acknowledging: bool = True, reminder: bool = False, after_photo: bool = False, insist: bool = False) -> list:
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
    they've answered with the photo - the rest is asked again: "¡Gracias!" alone left them waiting for us, and us for them.
    `insist`: so did the "De acuerdo." to "En Coín", "Quería información" or a photo that came instead of what we'd just asked.
    Nothing goes on without what to clean, and then where: with nothing new to ask, the first of the two still open is asked
    again at once."""
    # a list's opening, closing and headings go with its lines, whichever of them go (intake.framed)
    return framed(question, _questions_to_send(conversation, question, crossed, acknowledging, reminder, after_photo, insist))


def _questions_to_send(conversation: Conversation, question: str, crossed: bool, acknowledging: bool, reminder: bool,
                      after_photo: bool, insist: bool) -> list:
    shown = {_line_key(line) for line in conversation.last_reply.split("\n")}
    pending = [line for line in question.split("\n")
               if line.strip() and not is_frame(line) and not asked_in_other_words(conversation, _line_key(line), shown)]
    counts = conversation.line_counts
    if conversation.photos or _asked_before(conversation, _WAITING_KEYS):
        pending = [line for line in pending if _line_key(line) not in _WAITING_KEYS]
    if (crossed or not acknowledging) and any("foto" in line and "?" in line for line in shown):
        shown.update(_WAITING_KEYS)
    if after_photo and any(line in _WAITING_KEYS or ("foto" in line and "?" in line) for line in shown):
        return [line for line in pending if counts.get(_line_key(line), 0) < 2]
    fresh = [line for line in pending if not counts.get(_line_key(line)) and _line_key(line) not in shown]
    if fresh or crossed or reminder:
        return fresh
    if insist:
        keys = {_line_key(line) for line in pending}
        shown.difference_update(next((group for group in (_ITEM_KEYS, _CITY_KEYS) if keys & set(group)), ()))
    return [line for line in pending if _line_key(line) not in shown and counts.get(_line_key(line), 0) < 2]


def _count_sent(conversation: Conversation, sent_lines: list, said: bool = True) -> None:
    """`said`: it went out to them - what a line of the list for an item without a photo asks is then asked once, however
    it's worded next (intake.same_asked)."""
    asked = {}  # each key once: "Cuando pueda, envíenos la foto..." is all of "Quedamos a la espera..." (_line_key)
    for line in sent_lines:
        key = _line_key(line)
        asked.update(dict.fromkeys((*(_WAITING_KEYS if key in _WAITING_KEYS else (key,)), *(same_asked(key) if said else ()))))
    for key in asked:
        conversation.line_counts[key] = conversation.line_counts.get(key, 0) + 1


def _answered_in_part(conversation: Conversation, had_item: bool) -> None:
    """They've told us something, if not all we asked: where they are, or when, but not what to clean - or that, but not where
    (`had_item`: they'd said it before). The question still open hasn't gone unanswered: asking it again at once (_lines_to_send `insist`)
    isn't one of the two times it's asked. Counted, a request told piece by piece went to staff at the third message, with nothing
    in it."""
    for key in _ITEM_KEYS if not conversation.services else () if had_item else _CITY_KEYS:
        if conversation.line_counts.get(key):
            conversation.line_counts[key] -= 1


def _enough_in(opener: str) -> str:
    """"Con esas fotos es suficiente, disculpe.", if that's what the reply opens with."""
    return next((line for line in opener.split("\n") if line in ENOUGH_PHOTOS.values()), "")


def _same_question(a: str, b: str) -> bool:
    """The same question, however it was laid out - a question stored before the layout
    changed ("¿...? ¿...?" on one line) is still the one we asked."""
    return " ".join((a or "").split()) == " ".join((b or "").split())


def _not_served(conversation: Conversation) -> Optional[str]:
    """The customer's town, when it's where the price sheet says "por ahora no damos servicio". Only a place we're sure of (a postal
    code, a known town); an item added to a request staff already have isn't turned away."""
    if conversation.adding_to or conversation.place_from or not (conversation.city or conversation.postal_code):
        return None  # a place we knew of them (not said now) isn't reason to turn them away: staff judge it
    return locations.not_served(locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint))


def _declined_area(channel: Channel, conversation: Conversation, greeting: str = "") -> bool:
    """We don't serve the customer's town (_not_served): they're told so - greeted back if their message opened with a greeting - and
    the intake ends, instead of being asked for photos of a job staff would turn down."""
    place = _not_served(conversation)
    if place is None:
        return False
    logger.info("[%s] %s is in %s - no service there for now (price sheet): intake closed",
                channel.id, conversation.phone, place)
    stats.note_asked(conversation)  # the panel's statistics: asked from there - before the place goes with the request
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
                     tell_customer: bool = True, greeting: str = "", unanswered: tuple = (), enough: str = "",
                     unclear: tuple = ()) -> None:
    """Everything needed to quote is in: the request goes to staff - the client's process:
    "el propietario revisa, ajusta y aprueba la estimación antes de enviarla". The price,
    the customer's answer and the appointment are staff's; the bot keeps answering the
    customer's other questions meanwhile (app/aftercare.py). An item added while staff
    had the request goes into that same request, and they're told again. No closing
    message when staff are the ones talking to the customer (`tell_customer`). `enough`: what the
    closing opens with, for one who asks whether more photos are needed. Work the bot
    doesn't handle closes in the client's words for it: a specialist will talk to them. `unanswered`: what they never answered,
    asked twice; `unclear`: what their answer didn't say in words the bot can read - both on the card."""
    to_specialist, only_that = bool(handed_over(conversation)), not asked_about(conversation)
    # of an item they've no photo of, an approximate price is what we've told them they'll get
    outro = APPROXIMATE_OUTRO if any(without_photo(conversation, b) for b in conversation.open_blocks()) else METHOD_OUTRO
    record = quote.build(conversation, unanswered, unclear)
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
    record["channel"] = channel.id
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
        elif not (conversation.services or conversation.photos):  # asked twice, they haven't said what for: a person asks them
            closing = aftercare.CONTACT
            # staff are told (staff.notify, below); the customer, once it has gone - one that didn't go told them nothing
            conversation.waiting = {"said_at": _waiting(conversation).get("said_at") or 0, "told_at": time.time()}
        else:
            closing = (INTAKE_RECEIVED_AFTER_PHOTO if after_photo else INTAKE_RECEIVED_MESSAGE).replace(METHOD_OUTRO, outro)
        if enough:
            closing = lines(enough, METHOD_INTRO if _process_info_due(record) else "" if priced else outro)
        if _send_reply(channel, conversation, _greeted(greeting, closing)) is not None and closing == aftercare.CONTACT:
            conversation.waiting = {**_waiting(conversation), "said_at": time.time()}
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
    "Disculpe la espera. En breve un comercial se pondrá en contacto con usted.", and staff are told. One whose request staff have, and
    who greets us on our other number, is known there too: "Ya tenemos su solicitud. En breve le daremos su presupuesto
    personalizado." - the bot had greeted them with "¿Tiene alguna otra pregunta?" (2026-12-17)."""
    opener = greeting_opener(text) if re.search(r"\w", text) else ""  # "???"
    back = _staffs(conversation) or (conversation.is_with_staff()
                                     and _current[conversation.phone]["quiet"] >= _BACK_AFTER_SECONDS)
    if back or (conversation.stage == "idle" and (returning.known(conversation) or _talked_before(conversation)
                                                  or jobs.looking(conversation))):
        _hold(channel, conversation, opener, go_ahead=text, waits=_left_waiting(conversation, text))
        return
    if conversation.is_with_staff() and _current[conversation.phone].get("moved"):
        unpriced = bool(conversation.requests) and _awaits_price(conversation.requests[-1])
        _hold(channel, conversation, opener, go_ahead=text,
              waits={"texts": [text], "line": aftercare.ALREADY_HAVE, "same": True} if unpriced else None)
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


def _unanswered(conversation: Conversation) -> bool:
    """Staff have their request to price, and nobody has written to them since they sent it. Also once it has closed, the chat quiet
    for a day (REVIEW_PAUSE_DAYS): for a month it's still our turn."""
    last = conversation.requests[-1] if conversation.requests else None
    return (last is not None and _awaits_price(last) and budget.is_recent(last)
            and returning.staff_wrote_at(conversation) <= _epoch(last["created_at"]))


def _as_staff_have_it(conversation: Conversation, chat: history.Chat) -> Conversation:
    """What staff have priced for them in that job, or have to, as a request still open: what their message names besides is new
    (_new_items) - also what they only asked the bot about since ("¿También limpiáis colchones?")."""
    last, job = conversation.requests[-1] if conversation.requests else None, chat.latest()
    theirs = quote.items_of(last) if last is not None and (not job or _epoch(last["created_at"]) >= int(job[0].at)) else []
    if chat.prices():
        theirs += [ServiceBlock(service=key) for key in chat.items(by_staff=bool(theirs)) - {block.service for block in theirs}]
    return Conversation(conversation.phone, stage="ready", services=theirs)


def _left_waiting(conversation: Conversation, text: str) -> Optional[dict]:
    """It's our turn to answer a customer who only greets us: staff have their request (_unanswered, once it's closed) and haven't written to
    them, they've been told someone will and nobody has, what they last wrote wasn't answered, or staff
    said they'd tell them something (history.Chat.waits). In a chat staff have going on with them, "¿Hola?"
    says it by itself. What _say_for_staff needs - None when they aren't waiting."""
    chat, now = _current[conversation.phone].get("chat"), time.time()
    said_at = _waiting(conversation).get("said_at")
    waiting = {"texts": [text], "chat": chat if chat is not None and chat.earlier() else None, "late": True}
    if said_at:
        return waiting if now - said_at >= _SAID_LATELY_SECONDS or calls(text) else None
    theirs = {**waiting, "same": True}  # about the request staff have: on our other number, it's the same person
    if conversation.is_with_staff() and not _staffs(conversation):
        return theirs if conversation.requests and not budget.price_given(conversation.requests[-1]) else None
    if conversation.stage == "idle" and _unanswered(conversation):
        return theirs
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
        extraction = extraction_from_ai(parsed, text, known=[block.service for block in conversation.services])
        answers_left_out(extraction, conversation, text)  # "No" to what we asked, read as something else
        if extraction.job and _looking_for_work(conversation):  # told so, the AI takes a quote they ask for next for that too
            extraction.job = jobs.says_so(text, still=True) and not await _wants_a_cleaning_now(conversation, text)
        # "¿Me podríais limpiar un colchón?" asks whether we do it, as without the AI - read so of a rug, not of a mattress.
        # Only of what it names, and not of a day, which staff give: "¿Mañana podríais venir a limpiarlo?", "¿Limpiáis sofás este sábado?"
        extraction.asks_service = not asks_for_a_day(text, extraction.when_needed) and (extraction.asks_service or (
            "?" in text and asks_if_possible(text) and bool(services.detect_services(text))))
    else:
        extraction = read_locally(text, conversation)
        extraction.job = jobs.says_so(text, _looking_for_work(conversation))
        extraction.photo_promised = promises_photo(text)
        extraction.gives_up = budget.read_answer_locally(text) == budget.REJECTED and not services.detect_services(text)
    extraction.said = text
    read_town_answer(conversation, text, extraction)  # "en la ciudad" / "en un pueblo"
    settle_other_work(conversation, extraction, text)  # "¿limpian ventanas?" - not the windows of an end-of-works cleaning
    other = extraction.services.get(services.OTHER, {}).get("what") or ""
    specialists = set(services.detect_services(other)) - set(extraction.services)
    # "tengo chinches en el colchón", and "Sí, en el colchón y en el sofá" to "¿Ha encontrado chinches en más de una habitación?":
    # where they are, not an order
    pest_places = services.pest_places(text, [key for key, _ in conversation.last_asked_details])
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
        _add_to_request(conversation, text)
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
    if only_when(text):  # "Para el viernes", which the local rules leave out
        extraction.when_needed = extraction.when_needed or text.strip()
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
    waiting_for, had_none = next_question(conversation), conversation.no_photo_said
    if conversation.adding_to and (not question or wants_it(text) or asks_for_quote(text)):
        _open_one_more(conversation, _new_items(conversation, text))  # "Y otro sofá", adding a mattress to their request
    if question and (wants_it(text) or (says_one_more(text) and asks_for_quote(text)) or (
            not conversation.services and (speaks_of_own(text) or names_item(text)))):
        # "Buenas tardes" + "Necesito limpiar varias alfombras y quisiera saber si...", "¿Y otra de 1x2 cuánto sería?", "Un sofá de 3
        # plazas en Coín, ¿hacéis factura?" to what we asked: theirs, and a question
        changed = apply_extraction(conversation, only_missing(conversation, extraction, adds=True))
        _remember_topic(conversation)
    else:
        changed = apply_extraction(conversation, extraction, add_services=not question)
    if says_dont_know(text):  # "No lo sé" to "¿Cuántos metros...?": not asked again, staff judge it
        changed = bool(mark_unknown(conversation, text, answered=changed)) or changed
    if question:
        if awaited and extraction.photo_promised == NOW:  # "Ahora se la mando. ¿Cuánto tarda en secarse?"
            _waiting_said(conversation)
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
        _waiting_said(conversation)  # no reminder of what's on its way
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
    if changed or (conversation.no_photo_said and not had_none):
        _answered_in_part(conversation, had_item=services_before > 0)
    unanswered = bool(waiting_for and still and waiting_for[0] == still[0]) and not promised  # none of what we asked
    price = unanswered and (asks_for_quote(text) or approximate)  # "Solo quiero saber el precio"
    # the list for an item without a photo is the client's whole reply to it: "Para darle un presupuesto aproximado..."
    listed = no_photo and bool(still) and opens_list(conversation, still[0])
    opener = _opener(text, item_answer=item_answer, problem=problem) or (  # no "De acuerdo." to "¿Cuándo podríais venir a limpiarlo?"
        _NOTED_OPENER if ((unanswered and not (price or asks)) or no_photo or promised) and not listed else "")
    # "Luego os digo" - or, reminded the next day, that they'll send it: nothing is asked for again (_ask_now) - unless they want
    # something more cleaned
    will_send = not (no_photo or where_to_send or enough or if_we_do or price or added) and (
        (later and reminded(conversation))
        or (not (changed or promised) and (says_later(text) or budget.read_answer_locally(text) == budget.POSTPONED)))
    if will_send:
        opener = lines(hello_back(text), _NOTED_OPENER)
    if if_we_do:  # "¿También limpiáis las sillas?"
        opener, unanswered = lines(hello_back(text), _YES), False
    elif enough:  # "¿Más fotos?"
        opener = lines(hello_back(text), enough_photos(conversation, sorry=asked_again))
    elif where_to_send:  # "¿La mando por aquí?"
        opener, unanswered = lines(hello_back(text), SEND_HERE), False
        _waiting_said(conversation)
    not_now = later or says_later(text) or budget.read_answer_locally(text) == budget.POSTPONED
    # what they wrote back, when it answers some of what we've just asked and may answer the rest in words the bot can't read ("Orina y
    # caca de perro": the urine, not the stains) - not "Luego le digo", the photo on its way, a question, nor what answers something
    # else ("De lana", to the stains): they may well go on
    told = [pair for pair in conversation.last_asked_details if (extraction.services.get(pair[0]) or {}).get(pair[1]) is not None]
    answer = bool(told) and not (not_now or promised or no_photo or about_photo or enough or if_we_do or where_to_send or "?" in text)
    _hold(channel, conversation, opener, force=True, unanswered=unanswered, price=price, will_send=will_send, insist=not not_now,
          replied=text if answer else "")
    return True


def _give_up(channel: Channel, conversation: Conversation, text: str) -> None:
    """They don't want the quote any more, half-way through asking for it ("Ok, déjelo", "Ya he encontrado a
    otro", "No, gracias"), or it wasn't for us ("Me he equivocado de número"): "Entendido. Muchas gracias por su
    respuesta.", nothing else is asked, nor reminded of the next day, and staff are told - they may still win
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
                         reading: Optional[asyncio.Task] = None) -> str:
    """Count the photo or video and add what it shows - and what the customer wrote
    with it, which wins - to the details, so they aren't asked and the price uses them.
    What else they ask in it ("¿Hacéis factura?") - "" for the price, if it can be cleaned or if
    the photo will do: what we do with the photo is the answer."""
    conversation.photos += 1
    logger.info("[%s] %s sent a photo", channel.id, conversation.phone)
    media = message.get(message["type"]) or {}
    if message["type"] == "image" and media.get("id"):  # forwarded to staff with the notice (app/staff.py)
        conversation.photo_media.append({"id": media["id"], "mime_type": media.get("mime_type"), "channel": channel.id})
    caption, asked = _said_in(message), ""
    if caption:  # their own words - they win over what the photo shows
        extraction = await _read(conversation, caption)
        # "¿Cuánto por estas ventanas?" asks for it, as in a text of its own (_start_intake)
        asks_for = not extraction.question or asks_for_quote(caption) or names_item(caption) or services.OTHER in extraction.services
        apply_extraction(conversation, extraction, add_services=asks_for)
        asked = question_in(caption) if extraction.question else ""
        if asks_for_quote(asked) or asks_if_possible(asked) or asks_if_enough(conversation, asked):
            asked = ""
    if reading:
        await _read_photo(conversation, reading)
    _remember_topic(conversation)
    return asked


async def _handle_photo(channel: Channel, conversation: Conversation, message: dict,
                        reading: Optional[asyncio.Task] = None) -> None:
    """A photo or video answers the photo request; the next question skips what it
    shows. With the request at staff's, a photo of something new adds it to the
    request; another photo of what they already have is passed on to them. Each photo
    is taken in at once; the reply waits for the last of the photos sent together
    (_hold) - one reply, and one staff notice with all of them. What they ask with it, and what
    waited for the item it shows ("¿Cuánto tarda en secarse?" - [foto]), is answered in it."""
    adding = conversation.is_with_staff()
    if adding:
        _add_to_request(conversation, _said_in(message))
    elif not conversation.is_collecting():
        conversation.start_intake()  # a photo out of the blue: what it shows, or we ask
    had_item = bool(conversation.services)
    asked = await _take_in_photo(channel, conversation, message, reading)
    if conversation.services:
        _answered_in_part(conversation, had_item)
    if asked:
        _wait_for_item(conversation, asked)
    if conversation.pending_question and conversation.services:
        waiting, conversation.pending_question = conversation.pending_question, None
        await _answer_waiting(channel, conversation, waiting, ", ".join(services.get(b.service).a_label for b in conversation.services))
    if adding and not conversation.open_blocks():  # nothing new in it
        conversation.back_to_staff()
        if conversation.requests:
            last_reading = conversation.photo_readings[-1] if conversation.photo_readings else None
            quote.add_photo(conversation.requests[-1], last_reading)
            if conversation.photo_media:  # staff get it too, like the request's other photos
                staff.forward_photo(channel, conversation.requests[-1], conversation.photo_media[-1])
                odoo_sync.photo_added(channel.id, conversation, conversation.requests[-1], conversation.photo_media[-1])
    _hold(channel, conversation, lines(hello_back(_said_in(message)), _THANKS_OPENER), force=True, photo=True, insist=True)  # "Buenas noches," too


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
    _answered_in_part(conversation, had_item=bool(conversation.services))
    _hold(channel, conversation, _THANKS_OPENER, force=True, insist=True)


def _location_place(location: dict) -> tuple:
    """(town, postal code, address) of a shared location: the town and postal code its
    address gives ("Plaza del Torico, 44001 Teruel" - Teruel, 44001), or the town it's named
    after; the address - or the coordinates of a bare pin - kept for staff. No town read:
    None, and we still ask "¿En qué ciudad se encuentra?" (a shop's or a street's name isn't one).
    The name with the postal code is the town, also one the client's files don't have: "41310 Brenes", not "Sevilla" after it."""
    address, name = (location.get("address") or "").strip(), (location.get("name") or "").strip()
    postal = re.search(r"\b\d{5}\b", address)
    city = None
    parts = [p.strip() for p in reversed(address.split(","))]
    coded = [p for p in parts if postal and postal.group() in p]  # "41600 Arahal" - before the province after it ("Sevilla")
    for part in coded + [p for p in parts if p not in coded] + [name]:
        candidate = re.sub(r"\b\d{5}\b", " ", part).strip()
        if candidate and (locations.find_municipality(candidate) or locations.canonical_province(candidate)
                          or part in coded and not re.search(r"\d", candidate) and len(candidate.split()) <= 6):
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
    said = _said_in(message)
    if settings.reply_wait_seconds > 0 and kind in _SENT_TYPES and not (kind == "text" and (only_greets(said) or is_acknowledgement(said))):
        _held_for(channel, conversation)["noted"] = True  # something for staff in the burst: no thanks for the price over it
    if kind == "text":
        text = message["text"]["body"].strip()
        if only_greets(text):
            if not conversation.is_collecting():
                _keep_greeting(channel, conversation, text)
            return
        if is_acknowledgement(text) and not answers_yes_no(conversation, text):
            return
        if conversation.is_with_staff():
            if not (_new_items(conversation, text) and (looks_like_order_intent(text) or asks_for_quote(text))):
                return  # a question or a detail for staff: theirs, in the chat
            before = copy.deepcopy(conversation)
            _add_to_request(conversation, text)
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
            _add_to_request(conversation, _said_in(message))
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
                        channel.id, conversation.phone, conversations.pause_minutes())
            return

    logger.info("[%s] unhandled interactive reply from %s: %s", channel.id, conversation.phone, message)
