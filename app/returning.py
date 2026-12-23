"""Customers who come back. The client (2026-12-08): "muchos clientes a los dos o tres días te
escriben para decirte que sí quieren el servicio y no queda bien que le pregunte de nuevo qué
quiere lavar" - and an old client isn't asked again what's known of them (where they are).

Where the conversation they had with us can be read, it decides what they come back to (app/history.py,
app/main.py _back_to_chat). This is the rest of what's known, and what's done when it can't.

What the bot knows of a customer, besides what they write now:
- their earlier requests (app/quote.py): what, where, the price staff sent, their answer;
- that staff have written to them by hand, and the last thing staff said (the bot gets a copy of
  each message staff send - since it was connected);
- their contact in the client's Odoo, found by their phone (look_up): a client from before
  the bot - the old number's chats made a contact for each customer - and the city and
  address staff keep there.

What it does with it (app/main.py):
- a customer who comes back to go ahead or to ask for a date ("Sí, quiero el servicio", "Al
  final sí lo hacemos", "¿Cuándo podrían venir?") is never asked what to clean or where: with
  their request in the bot, it's that request's date step - also when the bot never saw the
  price (staff sent it as a voice note, a photo...); without one - they talked with staff by
  hand, or before the bot was there - a request is opened for what they talked about
  (quote.from_chat) and takes the same date step: "Muy bien. ¿Para cuándo lo necesitaría?",
  and staff are told, with what the bot knows of them;
- a customer we know who only says hello is answered "Dígame." - what they want comes next -
  not "¿Qué desea lavar?" / "¿En qué ciudad se encuentra?";
- a new request of theirs starts from the place we know (Conversation.use_known_place): the
  city isn't asked again, and the card tells staff where it came from."""

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from app import locations, odoo
from app.conversation import Conversation
from app.intake import plain

logger = logging.getLogger("faq-bot")

_LOOKUP_SECONDS = 4  # the customer's reply doesn't wait longer for Odoo
_RECHECK_SECONDS = 7 * 86400  # a contact staff add meanwhile is found within a week
_RETRY_SECONDS = 600  # Odoo didn't answer: asked again at a message 10 minutes on
# a contact Odoo made at the customer's first message (the old number's WhatsApp app makes one
# for everyone who writes) isn't a client from before: it has to be older than this. One the bot made at their first message
# (app/odoo_sync.py) says nothing of before however old it is - until staff have put in it where they live
_KNOWN_AFTER = timedelta(days=1)
# what staff wrote by hand last is what a customer coming back may be answering - for a month
_STAFF_SAID_SECONDS = 30 * 86400

# what staff sent by hand when it wasn't text - for the AI's reading of a customer coming back
_KINDS = {"audio": "un audio", "image": "una foto", "document": "un documento", "video": "un vídeo"}


def known(conversation: Conversation) -> bool:
    """We've dealt with this customer before: an earlier request, staff have written to them,
    or they're a client in the client's Odoo."""
    return bool(conversation.requests or conversation.human_active_at or conversation.staff_last
                or (conversation.odoo_contact or {}).get("known"))


def staff_said(conversation: Conversation) -> str:
    """The last thing staff wrote them by hand, while it can still be what they answer - not a
    price or a day from months ago."""
    said = conversation.staff_last or {}
    return said.get("text", "") if time.time() - (said.get("at") or 0) < _STAFF_SAID_SECONDS else ""


def staff_wrote_at(conversation: Conversation) -> float:
    """When staff last wrote to them by hand (0: never) - also before they handed the chat back with /bot."""
    return max(conversation.human_active_at or 0, (conversation.staff_last or {}).get("at") or 0)


def staff_wrote_recently(conversation: Conversation) -> bool:
    """Staff sent them something by hand within the month - text, a voice note, a photo."""
    return time.time() - ((conversation.staff_last or {}).get("at") or 0) < _STAFF_SAID_SECONDS


def note_staff_message(conversation: Conversation, echo: dict, at: Optional[float] = None) -> None:
    """Keep the last thing staff sent the customer by hand (a copy of it reaches the bot) - what
    a customer coming back days later ("Vale, adelante") may be answering. `at`: when they sent it."""
    kind = echo.get("type") or "text"
    text = (echo.get(kind) or {}).get("body" if kind == "text" else "caption") or ""  # "Le paso el presupuesto" with a PDF
    text = text.strip()
    if kind == "text" and not text:
        return
    conversation.staff_last = {"text": text[:500], "type": kind, "at": time.time() if at is None else at}


def situation(conversation: Conversation) -> str:
    """What we know of a customer with no request in the bot - how the AI reads whether their
    message comes back to an earlier conversation (app/budget.py read_return)."""
    parts = ["No tenemos anotada ninguna solicitud suya."]
    said = conversation.staff_last or {}
    recent = time.time() - (said.get("at") or 0) < _STAFF_SAID_SECONDS
    if said.get("text") and recent:
        parts.append(f"Le escribimos a mano por el chat; lo último que le dijimos: {said['text']!r}.")
    elif said.get("type") and said["type"] != "text" and recent:
        parts.append(f"Le escribimos a mano por el chat; lo último que le mandamos fue {_KINDS.get(said['type'], 'un archivo')}.")
    elif said or conversation.human_active_at:
        parts.append("Le hemos escrito a mano por el chat.")
    contact = conversation.odoo_contact or {}
    if contact.get("known"):
        parts.append(f"Ya es cliente nuestro: lo tenemos en la agenda desde {contact.get('since') or 'antes'}.")
    if len(parts) == 1:
        parts.append("Puede ser un cliente nuevo o alguien que habló con nosotros por el chat antes de que "
                     "lleváramos este registro.")
    return " ".join(parts)


# a message that refers back to an earlier conversation - read for it even with something named or asked. It speaks of one: "lo del
# sofá que le comenté", "le escribí la semana pasada", "la limpieza que hablamos"...
_TALKED_RE = re.compile(
    r"\b(lo del|lo de la|lo de los|(?:lo|(?:la|el|las|los) \w+) que (hablamos|me (dijo|dijeron|comento|comentaron|paso|pasaron|mando|"
    r"mandaron|envio|enviaron))|(le|les|te|os) (escribi|comente|dije|pregunte|consulte|hable)|la otra vez|la semana pasada|"
    r"el otro dia|hace (unos|un par de|dos|tres|cuatro|varios|pocos) dias|el presupuesto que|el precio que|"
    r"como (le|les|te|os) (dije|comente)|(soy|somos) (el|la|los|las) del)\b")
# ... or they've made up their mind, of that or of what we asked them a moment ago: "ya me decidí", "al final sí"
_DECIDED_RE = re.compile(
    r"\b(ya me (he )?decidi|ya nos (hemos )?decidi|al final|(me|nos) lo (he|hemos) pensado|lo (he|hemos) pensado|sigo queriendo|"
    r"seguimos queriendo|sigo interesad[oa]|seguimos interesad[oa]s|(decir|decirle|decirles|deciros) que si)\b")


def speaks_of_before(text: str) -> bool:
    return bool(_TALKED_RE.search(plain(text)))


def refers_back(text: str) -> bool:
    return speaks_of_before(text) or bool(_DECIDED_RE.search(plain(text)))


async def look_up(conversation: Conversation) -> None:
    """Their contact in the client's Odoo, by phone - once a week at most; Odoo not answering
    within a few seconds leaves it for later (the customer's reply doesn't wait). Off without
    Odoo."""
    if not odoo.is_configured():
        return
    checked = (conversation.odoo_contact or {}).get("checked_at") or 0
    if time.time() - checked < _RECHECK_SECONDS:
        return
    try:
        contact = await asyncio.wait_for(_contact(conversation), _LOOKUP_SECONDS)
    except (odoo.OdooError, asyncio.TimeoutError) as exc:
        logger.warning("[odoo] contact of %s not looked up (%s) - carried on without it", conversation.phone,
                       exc if str(exc) else type(exc).__name__)
        conversation.odoo_contact = {**(conversation.odoo_contact or {}),
                                     "checked_at": time.time() - _RECHECK_SECONDS + _RETRY_SECONDS}
        return
    conversation.odoo_contact = contact
    if contact.get("id") and not conversation.odoo_partner_id:
        conversation.odoo_partner_id = contact["id"]
    if contact.get("known"):
        logger.info("[odoo] %s is a client from before (contact %s, since %s)%s", conversation.phone, contact["id"],
                    contact.get("since"), " - place known" if contact.get("place") else "")


_FIELDS = ["city", "zip", "street", "street2", "state_id", "create_date"]


async def _contact(conversation: Conversation) -> dict:
    """One call to Odoo (each takes a moment): the contact by its id once known - else by
    phone, as Odoo keeps it sanitized ("+34611222333", however it was typed) or as typed;
    the oldest if there are several, as app/odoo.py find_partner."""
    now = time.time()
    number = odoo.e164(conversation.phone)
    domain = [["id", "=", conversation.odoo_partner_id]] if conversation.odoo_partner_id else \
        ["|", ["phone_sanitized", "=", number], ["phone", "ilike", number[-9:]]]
    rows = await odoo.search_read("res.partner", domain, ["id"] + _FIELDS, limit=1, order="id")
    if not rows:
        return {"id": None, "known": False, "place": None, "since": None, "checked_at": now}
    row = rows[0]
    created, ours = _utc(row.get("create_date")), bool((conversation.odoo_contact or {}).get("ours"))
    known = any(_text(row.get(field)) for field in ("street", "city", "zip")) if ours else \
        bool(created and datetime.now(timezone.utc) - created > _KNOWN_AFTER)
    return {"id": row["id"], "known": known, "place": _place(row), "since": created.strftime("%Y-%m-%d") if created else None,
            "checked_at": now, "ours": ours}


def _utc(value) -> Optional[datetime]:
    """Odoo's "2025-03-28 05:46:32" (UTC)."""
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _text(value) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _place(row: dict) -> Optional[dict]:
    """The place in their Odoo contact, as an intake would have it - only one the price sheet
    can place (a town or postal code it knows); otherwise the customer is asked as usual."""
    city, zip_code = _text(row.get("city")), _text(row.get("zip"))
    zip_code = zip_code if zip_code and re.fullmatch(r"\d{5}", zip_code) else None
    state = row.get("state_id")
    province = re.sub(r"\s*\([A-Z]{2}\)$", "", state[1]).strip() if isinstance(state, list) and len(state) > 1 \
        and isinstance(state[1], str) else None
    if not (city or zip_code):
        return None
    location = locations.resolve(city, zip_code, province=province)  # their town in that province: "Priego" of Córdoba isn't Cuenca's
    if location.source == "unresolved" or not location.province:
        return None
    street = ", ".join(filter(None, [_text(row.get("street")), _text(row.get("street2"))])) or None
    # as read again later in the chat, the same place: a town we don't know with its province - "Priego, Córdoba", as a customer
    # who writes it is kept (not Priego, in Cuenca) -, a town we know as our files name it
    named = f"{location.municipality}, {location.province}" if location.source == "province_said" and location.municipality \
        else location.municipality or city
    # the city in a contact is the town itself: "Málaga" there is the city, not its province
    return {"city": named, "postal_code": zip_code, "province_hint": location.province,
            "in_main_city": True if city and locations.canonical_province(city) else None, "address": street}
