"""What the bot puts in the client's Odoo, and when (app/odoo.py makes the calls).

The client uses Odoo for contacts and WhatsApp, not a sales funnel ("la venta es muy
directa. No debe de ir pasando por embudo de venta"), so a request becomes:
- the customer's contact, found by phone - also one Odoo's WhatsApp app created for
  the other number - or created once; tagged with the client's own tags for the
  service and the province (config/odoo.json), only ever added, never new ones;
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
from app.channels import get_channel
from app.conversation import Conversation
from app.config import settings
from app.whatsapp import download_media

logger = logging.getLogger("faq-bot")

REVIEW_SUMMARY = "Revisar presupuesto"
MAX_ATTACHED_PHOTOS = 10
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


def request_closed(conversation: Conversation, request: dict) -> None:
    """Staff typed /bot: they're done with this request."""
    if request.get("odoo"):  # never synced (Odoo off at the time): nothing to close
        _queue(conversation, request, {"do": "close"})


def resume(conversation: Conversation) -> None:
    """Work through what's still queued for this customer (a sync that failed earlier)."""
    if odoo.is_configured() and any((r.get("odoo") or {}).get("jobs") for r in conversation.requests):
        _start(conversation.phone)


def resume_all() -> None:
    """At startup: everything left queued when the bot stopped."""
    if not odoo.is_configured():
        return
    for phone in store.phones():
        data = store.load_conversation(phone) or {}
        if any((r.get("odoo") or {}).get("jobs") for r in data.get("requests", [])):
            _start(phone)


def _start(phone: str) -> None:
    if phone in _running:
        _again.add(phone)  # the running worker picks it up when it's done
        return
    _running.add(phone)
    run_alongside(_work_loop(phone))


async def _work_loop(phone: str) -> None:
    try:
        while True:
            _again.discard(phone)
            await _work(phone)
            if phone not in _again:
                return
    finally:
        _running.discard(phone)


async def _work(phone: str) -> None:
    # the lock waits until the customer's message (or staff's) is handled and saved
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        pending = [copy.deepcopy(r) for r in conversation.requests if (r.get("odoo") or {}).get("jobs")]
        partner_id = conversation.odoo_partner_id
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
                return
            state.update(changes)
            state["jobs"].pop(0)
            await _save(phone, request["id"], job["key"], {**changes, "partner_id": partner_id, "error": None},
                        partner_id=partner_id)
            logger.info("[odoo] request %s: %s synced (contact %s)", request["id"], job["do"], partner_id)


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
        conversations.save(conversation)


async def _partner(request: dict, job: dict) -> int:
    customer, location = request["customer"], request["location"]
    channel = get_channel(job.get("channel") or (customer.get("channels") or [""])[0])
    via = f" (escribió al {channel.phone_number})" if channel else ""
    partner_id, created = await odoo.find_or_create_partner(
        customer["phone"], customer.get("name"), location.get("municipality") or location.get("city"),
        location.get("postal_code"), note=f"Contacto creado por el bot de WhatsApp{via}.",
        tags=_tags(request), country_code=COUNTRY_CODE)
    if created:
        logger.info("[odoo] contact %s created for %s", partner_id, customer["phone"])
    return partner_id


async def _do(job: dict, request: dict, partner_id: int) -> Dict:
    state = request["odoo"]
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
    files = await _photos(job)
    if job["do"] == "photo":
        await odoo.post_note(partner_id, "<p>Otra foto que el cliente ha enviado para su solicitud.</p>", files)
        return {}
    # their service/province tags - also on a contact the bot already knew, and an added item's
    await odoo.add_tags(partner_id, _tags(request))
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
