"""What the bot puts in the client's Odoo, and when (app/odoo.py makes the calls).

Who writes to a number on 360dialog is a contact there from their first message, as Odoo itself
makes one for who writes to the number it has ("Los clientes que están llegando al WhatsApp de
este número [+34 634 01 62 66] no se están registrando en ODOO" - the client, 2026-12-17).

The client uses Odoo for contacts and WhatsApp, not a sales funnel ("la venta es muy
directa. No debe de ir pasando por embudo de venta"), so a request becomes:
- the customer's contact, found by phone - also one Odoo's WhatsApp app created for
  the other number - or created once; with where they live, if it wasn't there, and the
  client's own tags for the service and the province (config/odoo.json), only ever added,
  never new ones;
- an internal note on it with the summary card staff get on WhatsApp, and the
  customer's photos attached;
- a To-Do "Revisar presupuesto" for staff (ODOO_REVIEW_USER), marked done when they
  close the request with /bot;
- for a company ("propuestas de clientes (empresas) para hacerle seguimiento"), a CRM
  opportunity as well.
An item added later, or another photo, is a further note on the same contact. So are the
price staff send the customer (read from their message, app/budget.py) - which also marks
the To-Do done - the customer's answer to it: accepted, thinking about it, rejected -
when they need it, and their asking for a date (staff give it).

Each change is queued on the request (request["odoo"]["jobs"]) and worked through in
order in the background: the customer's conversation never waits for Odoo. A job that
fails stays queued - Odoo down, the API key expired - and is retried at the customer's
next message or when the bot restarts. Off (nothing queued) without ODOO_URL/ODOO_API_KEY."""

import asyncio
import copy
import html
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from app import conversation as conversations
from app import budget, locations, odoo, quote, services, store
from app.background import run_alongside
from app.channels import Channel, business_numbers, get_channel
from app.conversation import Conversation
from app.config import settings
from app.whatsapp import download_media

logger = logging.getLogger("faq-bot")

REVIEW_SUMMARY = "Revisar presupuesto"
MAX_ATTACHED_PHOTOS = 10
_SPAIN = "34"  # a phone's prefix
_BETWEEN_CONTACTS_SECONDS = 1.0  # at startup, hundreds may have no contact yet: Odoo is asked for one at a time
_MADRID = ZoneInfo("Europe/Madrid")

# the client's own contact tags (config/odoo.json) - checked against the catalog at startup
with (Path(__file__).resolve().parent.parent / "config" / "odoo.json").open(encoding="utf-8") as _f:
    _CONFIG = json.load(_f)
SERVICE_TAGS: Dict[str, str] = _CONFIG.get("service_tags", {})
PROVINCE_TAGS: Dict[str, str] = _CONFIG.get("province_tags", {})
SOURCE_TAG: Optional[str] = _CONFIG.get("source_tag")
COUNTRY_CODE: Optional[str] = _CONFIG.get("country_code")
for _key in SERVICE_TAGS:
    if _key not in services.SERVICES:
        raise RuntimeError(f"config/odoo.json: service_tags names unknown service {_key!r}")
for _province in PROVINCE_TAGS:
    if _province not in locations.PROVINCES.values():
        raise RuntimeError(f"config/odoo.json: province_tags names unknown province {_province!r}")


def _tags(request: dict) -> List[str]:
    """The client's tags for this request: each item's service, the province, the source."""
    names = [SERVICE_TAGS.get(block["service"]) for block in request["services"]]
    province = (request.get("location") or {}).get("province")
    if province:
        names.append(PROVINCE_TAGS.get(province, province))
    names.append(SOURCE_TAG)
    return [n for n in dict.fromkeys(names) if n]

_running: set = set()  # phones whose queue is being worked through right now
_again: set = set()  # ... and that got a new job meanwhile


def _queue(conversation: Conversation, request: dict, job: dict) -> None:
    """Add `job` to the request's queue (saved with the conversation by the caller) and
    start working through it as soon as the customer's turn is saved."""
    if not odoo.is_configured():
        return
    state = request.setdefault("odoo", {})
    for key in ("partner_id", "activity_id", "lead_id", "error"):
        state.setdefault(key, None)
    state.setdefault("jobs", []).append({"key": uuid.uuid4().hex, **job})
    _start(conversation.phone)


def request_ready(channel_id: str, conversation: Conversation, request: dict, photos: List[dict]) -> None:
    """The request just went to staff - new, or with an item added (request["added"])."""
    _queue(conversation, request, {"do": "update" if request.get("added") else "new", "channel": channel_id,
                                   "photos": list(photos), "added": list(request.get("added") or [])})


def photo_added(channel_id: str, conversation: Conversation, request: dict, media: dict) -> None:
    """Another photo of what staff already have."""
    _queue(conversation, request, {"do": "photo", "channel": channel_id, "photos": [media]})


def price_sent(conversation: Conversation, request: dict) -> None:
    """Staff sent the customer the price (app/budget.py)."""
    _queue(conversation, request, {"do": "price", "price": budget.price_label(request),
                                   "message": request["price"].get("message") or ""})


def answer_given(conversation: Conversation, request: dict, wants_date: bool = False) -> None:
    """The customer answered the price: accepted (and asks for a date, `wants_date`), will
    think about it, or rejected."""
    response = request["customer_response"]
    _queue(conversation, request, {"do": "answer", "decision": response["decision"], "reason": response.get("reason"),
                                   "text": response.get("text") or "", "price": budget.price_label(request),
                                   "when": request.get("when_needed") if response["decision"] == budget.ACCEPTED else None,
                                   "date": wants_date})


def date_requested(conversation: Conversation, request: dict, text: str) -> None:
    """The customer asks for a date for the cleaning (or said when they need it, once
    they'd accepted) - staff give it."""
    _queue(conversation, request, {"do": "date", "when": request.get("when_needed"), "text": text})


def when_given(conversation: Conversation, request: dict, text: str) -> None:
    """The customer said when they need it (their answer to "¿Para cuándo lo necesitaría?",
    or said while staff have the request)."""
    _queue(conversation, request, {"do": "when", "when": request.get("when_needed") or "", "text": text})


def detail_told(conversation: Conversation, request: dict, text: str) -> None:
    """The customer has told something else of what staff already have ("Es de 4 plazas"): the card as it is now."""
    _queue(conversation, request, {"do": "detail", "text": text})


def request_closed(conversation: Conversation, request: dict) -> None:
    """Staff typed /bot: they're done with this request."""
    if request.get("odoo"):  # never synced (Odoo off at the time): nothing to close
        _queue(conversation, request, {"do": "close"})


def resume(conversation: Conversation) -> None:
    """At each message of theirs: what's still queued for this customer (a sync that failed earlier), and their contact, if they
    have none."""
    if odoo.is_configured() and (any((r.get("odoo") or {}).get("jobs") for r in conversation.requests) or _written_to(conversation)):
        _start(conversation.phone)


def _written_to(conversation: Conversation) -> Optional[Channel]:
    """The number on 360dialog they've written to, if they have no contact in Odoo yet."""
    if conversation.odoo_partner_id or conversation.phone in business_numbers():
        return None
    return next((c for c in map(get_channel, conversation.channels) if c and c.provider != "odoo" and not c.is_sandbox), None)


def resume_all() -> None:
    """At startup: everything left queued when the bot stopped."""
    if not odoo.is_configured():
        return
    for phone in store.phones():
        data = store.load_conversation(phone) or {}
        if any((r.get("odoo") or {}).get("jobs") for r in data.get("requests", [])):
            _start(phone)


async def register_all() -> None:
    """At startup: those who'd written before everyone was given a contact, or while Odoo didn't answer."""
    if not odoo.is_configured():
        return
    for phone in store.phones():
        if phone in _running or not _written_to(conversations.load(phone)):
            continue
        _running.add(phone)
        if not await _work_loop(phone):
            return  # Odoo isn't answering: at their next message, or the next time the bot starts
        await asyncio.sleep(_BETWEEN_CONTACTS_SECONDS)


def _start(phone: str) -> None:
    if phone in _running:
        _again.add(phone)  # the running worker picks it up when it's done
        return
    _running.add(phone)
    run_alongside(_work_loop(phone))


async def _work_loop(phone: str) -> bool:
    try:
        while True:
            _again.discard(phone)
            done = await _work(phone)
            if phone not in _again:
                return done
    finally:
        _running.discard(phone)


async def _work(phone: str) -> bool:
    """False when Odoo didn't take something: it's left for later."""
    # the lock waits until the customer's message (or staff's) is handled and saved
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        pending = [copy.deepcopy(r) for r in conversation.requests if (r.get("odoo") or {}).get("jobs")]
        partner_id = conversation.odoo_partner_id
    if not pending:
        return await _register(conversation)
    for request in pending:
        state = request["odoo"]
        while state["jobs"]:
            job = state["jobs"][0]
            try:
                partner_id = state["partner_id"] or partner_id or await _partner(request, job)
                state["partner_id"] = partner_id
                changes = await _do(job, request, partner_id)
            except odoo.OdooError as exc:
                forget = bool(exc.missing and partner_id)  # the contact was deleted in Odoo: find or create it again
                if forget:
                    state["partner_id"] = partner_id = None
                logger.error("[odoo] request %s: %s - kept to retry at the customer's next message",
                             request["id"], exc)
                await _save(phone, request["id"], None, {"partner_id": state["partner_id"], "error": str(exc)},
                            partner_id=None, forget_partner=forget)
                return False
            state.update(changes)
            state["jobs"].pop(0)
            await _save(phone, request["id"], job["key"], {**changes, "partner_id": partner_id, "error": None},
                        partner_id=partner_id)
            logger.info("[odoo] request %s: %s synced (contact %s)", request["id"], job["do"], partner_id)
    return True


async def _register(conversation: Conversation) -> bool:
    """Their contact, made - or found, if Odoo didn't answer when they were looked up (app/returning.py)."""
    channel, phone = _written_to(conversation), conversation.phone
    if channel is None:
        return True
    try:  # Spain for a Spanish phone; another's country isn't known until they say where the cleaning is
        partner_id, created = await odoo.find_or_create_partner(phone, conversation.name, note=_made_by(channel), tags=[SOURCE_TAG],
                                                                country_code=COUNTRY_CODE if phone.startswith(_SPAIN) else None)
    except odoo.OdooError as exc:
        logger.error("[odoo] %s has no contact yet: %s - tried again at their next message", phone, exc)
        return False
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        conversation.odoo_partner_id = partner_id
        if created:
            conversation.odoo_contact = {**(conversation.odoo_contact or {}), "id": partner_id, "known": False, "ours": True}
        conversations.save(conversation, said=False)
    logger.info("[odoo] %s is contact %s%s", phone, partner_id, ", created at their first message" if created else "")
    return True


async def _save(phone: str, request_id: str, done_job: Optional[str], values: Dict,
                partner_id: Optional[int] = None, forget_partner: bool = False) -> None:
    """Record a job's outcome in the stored conversation - reloaded, since the customer may
    have written meanwhile (their new jobs stay queued)."""
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        for request in conversation.requests:
            if request["id"] == request_id and request.get("odoo") is not None:
                state = request["odoo"]
                state.update(values)
                state["jobs"] = [j for j in state.get("jobs", []) if j["key"] != done_job]
        if partner_id:
            conversation.odoo_partner_id = partner_id
        elif forget_partner:
            conversation.odoo_partner_id = None
        conversations.save(conversation, said=False)


def _made_by(channel: Optional[Channel]) -> str:
    return f"Contacto creado por el bot de WhatsApp{f' (escribió al {channel.phone_number})' if channel else ''}."


def _lives(request: dict) -> dict:
    """The contact's city and postal code - a town our files don't have with the province they said it's in ("Ciudad Quesada,
    Alicante"): read again (returning._place), it's there, not a town of that name elsewhere (Quesada, in Jaén)."""
    location = request["location"]
    city = location.get("municipality") or location.get("city")
    if location.get("source") == "province_said" and location.get("municipality") and location.get("province"):
        city = f"{location['municipality']}, {location['province']}"
    return {"city": city, "zip_code": location.get("postal_code")}


async def _partner(request: dict, job: dict) -> int:
    customer = request["customer"]
    channel = get_channel(job.get("channel") or (customer.get("channels") or [""])[0])
    partner_id, created = await odoo.find_or_create_partner(customer["phone"], customer.get("name"), **_lives(request),
                                                            note=_made_by(channel), tags=_tags(request), country_code=COUNTRY_CODE)
    if created:
        logger.info("[odoo] contact %s created for %s", partner_id, customer["phone"])
    return partner_id


async def _do(job: dict, request: dict, partner_id: int) -> Dict:
    state = request["odoo"]
    if job["do"] in ("new", "update", "detail"):  # what the request says of them, also on a contact there was already
        await odoo.fill_in(partner_id, **_lives(request), tags=_tags(request), country_code=COUNTRY_CODE)
    if job["do"] == "close":
        if state.get("activity_id"):
            await odoo.mark_done(state["activity_id"], "Solicitud cerrada por el equipo (/bot).")
        else:
            await odoo.post_note(partner_id, "<p>Solicitud cerrada por el equipo (/bot).</p>")
        return {"activity_id": None}
    if job["do"] == "price":
        price = f": {job['price']}" if job.get("price") else ""
        await odoo.post_note(partner_id, f"<p><b>Presupuesto enviado al cliente{html.escape(price)}.</b></p>"
                                         f"<p>{_quoted(job.get('message'))}</p>")
        if state.get("activity_id"):  # the review is done; an item added later gets a new to-do
            await odoo.mark_done(state["activity_id"], f"Presupuesto enviado{price}.")
        return {"activity_id": None}
    if job["do"] == "answer":
        price = f" ({job['price']})" if job.get("price") else ""
        accepted = f"El cliente acepta el presupuesto{price}"
        if quote.is_from_chat(request):
            accepted = f"El cliente vuelve y quiere el servicio que habló con ustedes {request['chat']['when']}{price}" \
                if request.get("chat") else (f"El cliente vuelve y quiere el servicio que habló antes con ustedes en el chat{price} "
                                             "(el bot no tiene esa conversación)")
        said = {budget.ACCEPTED: accepted + (" y pide fecha para la limpieza." if job.get("date") else "."),
                budget.POSTPONED: f"El cliente lo pensará{price}.",
                budget.REJECTED: f"El cliente no acepta el presupuesto{price}."}[job["decision"]]
        reason = f"<br/>Motivo: {html.escape(job['reason'])}" if job.get("reason") else ""
        when = f"<br/>Para cuándo lo necesita: {html.escape(job['when'])}" if job.get("when") else ""
        await odoo.post_note(partner_id, f"<p><b>{html.escape(said)}</b>{reason}{when}</p><p>{_quoted(job.get('text'))}</p>")
        return {}
    if job["do"] == "date":
        when = f"<br/>Para cuándo lo necesita: {html.escape(job['when'])}" if job.get("when") else ""
        await odoo.post_note(partner_id, f"<p><b>El cliente pide fecha para la limpieza.</b>{when}</p>"
                                         f"<p>{_quoted(job.get('text'))}</p>")
        return {}
    if job["do"] == "when":
        await odoo.post_note(partner_id, f"<p><b>Para cuándo lo necesita: {html.escape(job.get('when') or '')}</b></p>"
                                         f"<p>{_quoted(job.get('text'))}</p>")
        return {}
    if job["do"] == "detail":
        await odoo.post_note(partner_id, f"<p><b>El cliente ha dado otro dato de su solicitud.</b></p><p>{_quoted(job.get('text'))}</p>"
                                         f"{_card_html(request)}")
        return {}
    files = await _photos(job)
    if job["do"] == "photo":
        await odoo.post_note(partner_id, "<p>Otra foto que el cliente ha enviado para su solicitud.</p>", files)
        return {}
    card = _card_html(request)
    if job["do"] == "update":
        added = html.escape(", ".join(job.get("added") or [])) or "algo más"
        await odoo.post_note(partner_id, f"<p><b>El cliente ha añadido {added} a su solicitud.</b></p>{card}", files)
    else:
        await odoo.post_note(partner_id, f"<p><b>Solicitud de presupuesto por WhatsApp.</b></p>{card}", files)
    changes: Dict = {}
    if not state.get("activity_id"):
        # always someone's: Odoo leaves a to-do scheduled without a user unassigned, and then it's in
        # nobody's activity menu (the clock) - ODOO_REVIEW_USER, else the API key's own user
        assignee = (await odoo.user_id(settings.odoo_review_user) if settings.odoo_review_user else None) \
            or await odoo.own_user_id()
        today = datetime.now(_MADRID).date().isoformat()
        changes["activity_id"] = await odoo.schedule_todo(partner_id, REVIEW_SUMMARY, card, today, assignee)
    if request.get("business") and not state.get("lead_id"):
        changes["lead_id"] = await odoo.create_lead(partner_id, _lead_name(request), card, request["customer"]["phone"])
    return changes


async def _photos(job: dict) -> List[tuple]:
    """The job's photos, fetched from WhatsApp again (kept there 7 days) - one that can't
    be is left out: staff see it in the chat."""
    channel = get_channel(job.get("channel") or "")
    files = []
    for index, media in enumerate((job.get("photos") or [])[:MAX_ATTACHED_PHOTOS], start=1):
        downloaded = await download_media(channel, media) if channel else None
        if downloaded:
            data, mime_type = downloaded
            mime_type = (mime_type or "image/jpeg").split(";")[0].strip()
            files.append((f"foto_{index}.{mime_type.split('/')[-1]}", data, mime_type))
    return files


def _quoted(text: str) -> str:
    """Someone's own words for the chatter, line breaks kept."""
    return "«" + "<br/>".join(html.escape(line) for line in (text or "").strip().splitlines()) + "»"


def _card_html(request: dict) -> str:
    """The summary card staff get on WhatsApp, as HTML for the chatter."""
    lines = []
    for line in quote.card(request).split("\n"):
        text = html.escape(line.strip())
        lines.append(f"&nbsp;&nbsp;• {text[2:]}" if line.startswith("  - ") else text)
    return "<p>" + "<br/>".join(lines) + "</p>"


def _lead_name(request: dict) -> str:
    items = ", ".join(services.get(block["service"]).label for block in request["services"]) or "Solicitud"
    who = request["customer"].get("name") or odoo.e164(request["customer"]["phone"])
    return f"{items[:1].upper()}{items[1:]} - {who}"
