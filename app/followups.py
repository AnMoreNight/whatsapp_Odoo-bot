"""The messages the bot sends on its own, on a day it works out - besides the next day's reminder (app/reminder.py). The client
(2026-12-22):
- three_day - "Seguimiento a los 3 días: los clientes que se les ha enviado presupuesto y no han dicho ni que sí ni que no":
  "Buenos días!, le mandamos su presupuesto hace X días, nos gustaría saber si llegaron a tomar alguna decisión. Para cualquier
  duda nos indica y lo conversamos, gracias!" - so many days after staff's price, while it has no yes or no (price_sent; or
  postponed: "lo pienso"), once per request. Not when staff have written to them since, by hand: they've followed it up;
- visit - "Recordatorio el día de antes: los clientes que ya se han cerrado con fecha": the day before the visit (app/visits.py);
- yearly - "Mensaje anual: los clientes que ya se le ha realizado servicio": a year after the visit;
- bedbug_prep - after staff's price for a bedbug treatment, how to get the home ready: as soon as staff have finished writing.
The texts of the last three are to come from the client: until they're set in the admin panel, those stay off.

Each is switched on or off in the admin panel, with its days, its hour and its text (panel_store "reminders") - the text is sent
as written, its blanks filled in ({dias}, {fecha}, {hora}: app/templates.py). On the number the customer last wrote to: within
24 hours of their last message as a message of the bot's; after that as the approved template (app/templates.py) - with none
approved, it isn't sent, and the panel says why.

When: on its day, from its hour to 20:00 in Spain. A day the bot was stopped isn't made up for later - a follow-up a week late
reads wrong. Never to one the bot is quiet with (stopped for them in the panel; the bedbug text alone doesn't wait for staff's
pause - it follows their price), nor what was cancelled for them in the panel ("Próximos envíos")."""

import asyncio
import logging
import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app import budget, conversation as conversations, history, panel_store, returning, store, templates, visits
from app.background import pause, stopping
from app.channels import Channel, get_channel
from app.config import settings
from app.intake import WAITING_INFO, greeting_for, opening_greeting, part_of_day, spain_salutation
from app.whatsapp import send_text_message

logger = logging.getLogger("faq-bot")

_MADRID = ZoneInfo("Europe/Madrid")
_TO_HOUR = 20  # nothing after 20:00 in Spain
_OPEN_SECONDS = 24 * 3600 - 600  # since their last message: what we write still reaches them
_EVERY_SECONDS = 60
_AGAIN_SECONDS = 600  # refused (Meta, Odoo or 360dialog turned it down): asked again after this long - twice as long after each refusal more
_AGAIN_MOST_SECONDS = 1800  # ... up to this: a refusal that ends in the late morning still lets the day's send go (_refused_lately)
_refused: Dict[str, Tuple[float, int]] = {}  # "three_day:<request id>", "visit:<visit id>"... -> when it was last refused, how many times
_STAFF_FOLLOWED_SECONDS = 3600  # staff writing this long after their price have followed it up themselves
_PREP_AFTER_SECONDS = 120  # the bedbug text: this long after staff's last message - their price, and whatever they add to it
_PREP_WITHIN_SECONDS = 24 * 3600

THREE_DAY_TEXT = ("Buenos días,\nLe mandamos su presupuesto hace {dias} días, nos gustaría saber si llegaron a tomar alguna decisión. "
                  "Para cualquier duda nos indica y lo conversamos, ¡gracias!")

# in the order the panel shows them
KINDS = ("next_day", "three_day", "visit", "yearly", "bedbug_prep")
NAMES = {"next_day": "Recordatorio del día siguiente (no ha mandado lo que se le pidió)",
         "three_day": "Seguimiento del presupuesto (no ha dicho ni que sí ni que no)",
         "visit": "Recordatorio de la cita (el día de antes)",
         "yearly": "Mensaje anual (un año después del servicio)",
         "bedbug_prep": "Chinches: cómo preparar la casa (después del precio)"}
DEFAULTS: Dict[str, dict] = {
    "next_day": {"enabled": settings.next_day_reminder, "text": WAITING_INFO},
    "three_day": {"enabled": True, "days": 3, "hour": 10, "text": THREE_DAY_TEXT},
    "visit": {"enabled": False, "days": 1, "hour": 10, "text": ""},
    "yearly": {"enabled": False, "days": 365, "hour": 10, "text": ""},
    "bedbug_prep": {"enabled": False, "text": ""},
}
# the blanks each one fills in (app/templates.py BLANKS): a text can have only those
FILLS: Dict[str, tuple] = {"next_day": (), "three_day": ("dias",), "visit": ("fecha", "hora"), "yearly": ("fecha", "hora"),
                           "bedbug_prep": ()}
# the template each one goes as outside the 24 hours (app/templates.py) - and Meta's category for it
TEMPLATES = {"three_day": ("seguimiento_presupuesto", "utility"), "visit": ("recordatorio_cita", "utility"),
             "yearly": ("mensaje_anual", "marketing"), "bedbug_prep": ("preparacion_chinches", "utility")}
DAYS_LIMITS = {"three_day": (2, 30), "visit": (1, 14), "yearly": (30, 730)}  # three_day from 2: "hace {dias} días"

# app/main.py: when a customer's next day's reminder is due, if it is (None: not due) - for the list of what's coming
next_day_due: Optional[Callable[[conversations.Conversation], Optional[float]]] = None


def rule(kind: str) -> dict:
    """A send's settings as the client left them in the panel, over the defaults."""
    said = (panel_store.get("reminders") or {}).get(kind) or {}
    found = dict(DEFAULTS[kind])
    if isinstance(said.get("enabled"), bool):
        found["enabled"] = said["enabled"]
    if isinstance(said.get("text"), str) and (said["text"].strip() or kind != "next_day"):
        found["text"] = said["text"].strip()
    low, high = DAYS_LIMITS.get(kind, (0, 0))
    if "days" in found and isinstance(said.get("days"), int) and low <= said["days"] <= high:
        found["days"] = said["days"]
    if "hour" in found and isinstance(said.get("hour"), int) and 8 <= said["hour"] < _TO_HOUR:
        found["hour"] = said["hour"]
    return found


def is_on(kind: str) -> bool:
    """Switched on, with a text to send."""
    found = rule(kind)
    return bool(found["enabled"]) and bool(found["text"].strip())


def default_template(kind: str) -> Optional[dict]:
    name = TEMPLATES.get(kind, (None, None))[0]
    return {"name": name, "text": DEFAULTS[kind]["text"]} if name and DEFAULTS[kind]["text"] else None


def cancelled(conversation: conversations.Conversation, key: str, since: float = 0.0) -> bool:
    """Cancelled for them in the panel - after `since`, for one that comes round again (the next day's reminder)."""
    at = conversation.cancelled.get(key)
    return at is not None and at >= since


# ---- when -----------------------------------------------------------------------------------------------------------

def _now(now: Optional[float]) -> datetime:
    return datetime.fromtimestamp(time.time() if now is None else now, _MADRID)


def _at(day: date, hour: int) -> float:
    return datetime(day.year, day.month, day.day, hour, tzinfo=_MADRID).timestamp()


def _in_hours(day: date, hour: int, now: datetime) -> bool:
    """`now` is on `day`, from `hour` to 20:00."""
    return now.date() == day and hour <= now.hour < _TO_HOUR


def three_day_due(request: dict, days: int) -> Optional[date]:
    """The day the follow-up of a request's price goes - while it awaits a yes or a no."""
    approved = (request.get("price") or {}).get("approved_ts")
    if not approved or request.get("status") not in ("price_sent", "postponed") or request.get("followed_up_at"):
        return None
    return datetime.fromtimestamp(approved, _MADRID).date() + timedelta(days=days)


def _visit_values(visit: dict) -> Dict[str, str]:
    said = visits.label(visit["day"], "")
    return {"fecha": said[3:] if said.startswith("el ") else said,
            "hora": (f"a las {visit['hour']}" if visit.get("hour", "")[:2].isdigit() else visit.get("hour")) or "a la hora acordada"}


# ---- sending --------------------------------------------------------------------------------------------------------

def _channel(conversation: conversations.Conversation) -> Optional[Channel]:
    channel = get_channel(conversation.last_channel or (conversation.channels[0] if len(conversation.channels) == 1 else ""))
    return channel if channel is not None and channel.enabled else None


async def _send(conversation: conversations.Conversation, kind: str, values: Dict[str, str], at: float,
                asking: Optional[Callable[[], None]] = None) -> Optional[bool]:
    """The send to the customer, as written or as its template: True once sent, False when it was refused, None when it can't go
    (no number, no approved template outside the 24 hours). `at`: the moment it was found due, whose part of the day is its
    greeting. `asking`: called the moment it's asked of Odoo or 360dialog - cut by a stop from then on, it may have gone."""
    channel = _channel(conversation)
    if channel is None:
        return None
    part, greeting = part_of_day(at), spain_salutation(at)
    text = greeting_for(templates.fill(rule(kind)["text"], values), part)  # in our words: a template goes as Meta approved it
    if conversation.last_message_sent_at and time.time() - conversation.last_message_sent_at < _OPEN_SECONDS:
        # as app/main.py sends: on the event loop - the number in Odoo notes what it posted in the database, which is the loop's
        if asking is not None:
            asking()
        message_id = send_text_message(channel, conversation.phone, text)
        if message_id is None:
            return False
    else:
        # a template goes as Meta approved it: one opening "Buenos días" doesn't go in the afternoon
        sent, text = await templates.send(channel, conversation.phone, kind, values, default_template(kind),
                                          fits=lambda record: opens_fitting(record.get("text") or "", part), asking=asking)
        if not sent:
            if sent is None:
                logger.info("[%s] %s to %s not sent: their 24 hours are over and no template approved fits now (%s)", channel.id, kind,
                            conversation.phone, greeting)
            return sent
        message_id = None
    conversation.last_reply, conversation.last_courtesy, conversation.resumed = text, "", ""
    history.note_reply(channel, conversation.phone, text, message_id)
    store.note_send(conversation.phone, kind)  # the panel's statistics
    logger.info("[%s] %s sent to %s", channel.id, kind, conversation.phone)
    return True


def opens_fitting(text: str, part: str) -> bool:
    """`text` doesn't open with the greeting of another part of the day than `part` ("morning", "afternoon", "night"): not "Buenos
    días" at 17:00 - nor "¡Buenos días!", "Hola, buenos días", "buenos dias"."""
    parts, _ = opening_greeting(text)
    return not parts or part in parts


async def _three_day(phone: str, now: datetime) -> None:
    rule_ = rule("three_day")
    look = conversations.load(phone)
    if not any(_in_hours(due, rule_["hour"], now) for r in look.requests for due in [three_day_due(r, rule_["days"])] if due):
        return
    async with conversations.lock(phone):
        if stopping():  # stopped while waiting for them: after the restart
            return
        conversation = conversations.load(phone)
        for request in conversation.requests:
            due = three_day_due(request, rule_["days"])
            if not due or not _in_hours(due, rule_["hour"], now) or cancelled(conversation, f"three_day:{request['id']}"):
                continue
            if conversation.is_paused() or _followed_by_staff(conversation, request):
                continue  # with staff now, or they've followed it up themselves
            await _send_marked(conversation, request, "followed_up_at", "three_day", {"dias": str(rule_["days"])}, now.timestamp())
            return


async def _send_marked(conversation: conversations.Conversation, request: dict, field: str, kind: str, values: Dict[str, str],
                       at: float) -> Optional[bool]:
    """A request's send, marked as gone (`field`) before it goes: cut by a stop once it has been asked of Odoo or 360dialog - a
    template through Odoo is a few calls -, it may have gone, and isn't sent again after the restart; cut before that, it certainly
    didn't, and goes after the restart. Unmarked when it didn't go (refused, nothing to send it as) - refused, it isn't asked again
    for a while (_refused_lately). The mark isn't something said to them: their chat's last message stays when it was."""
    key = f"{kind}:{request['id']}"
    if _refused_lately(key):
        return None
    had, before = field in request, request.get(field)
    request[field] = time.time()
    conversations.save(conversation, said=False)
    asked: List[bool] = []

    def unmark() -> None:
        if had:
            request[field] = before
        else:
            request.pop(field, None)
        conversations.save(conversation, said=False)
    try:
        sent = await _send(conversation, kind, values, at, asking=lambda: asked.append(True))
    except asyncio.CancelledError:
        if not asked:  # stopped before it was asked: it certainly didn't go - it goes after the restart
            unmark()
        raise  # asked: it may have gone - marked
    except Exception:
        _note_outcome(key, False)
        unmark()
        raise
    _note_outcome(key, sent)
    if not sent:
        unmark()
    else:
        conversations.save(conversation)  # what it said, their last reply now
    return sent


def _refused_lately(key: str) -> bool:
    """Its send was refused not long ago: not asked again yet - 10 minutes after a refusal, twice as long after each one more, half an
    hour at most. What Meta turns down for the account or the template it turns down again, and through Odoo each try is one more
    failed message on the customer's contact: two an hour at most, not one a minute. Nor hours between tries: a send isn't made up
    on another day, and a refusal fixed at 12:45 (the account's payment) still has it go by 13:15, not at 15:10, when its "Buenos
    días" no longer goes. A moment's failure goes at the next try."""
    at, times = _refused.get(key, (0.0, 0))
    return bool(times) and time.time() - at < min(_AGAIN_SECONDS * 2 ** (times - 1), _AGAIN_MOST_SECONDS)


def _note_outcome(key: str, sent: Optional[bool]) -> None:
    """How a send went, for _refused_lately: refused (False), it waits; gone, it's forgotten. None - nothing to send it as - changes
    nothing. A day on, a refusal is forgotten: each of these sends has a day of its own."""
    now = time.time()
    for old in [k for k, (at, _) in _refused.items() if now - at > 86400]:
        del _refused[old]
    if sent is False:
        _refused[key] = (now, _refused.get(key, (0.0, 0))[1] + 1)
    elif sent:
        _refused.pop(key, None)


def _followed_by_staff(conversation: conversations.Conversation, request: dict) -> bool:
    """Staff have written to them by hand since their price: they've followed it up themselves."""
    return returning.staff_wrote_at(conversation) > request["price"]["approved_ts"] + _STAFF_FOLLOWED_SECONDS


async def _on_visit_day(visit: dict, kind: str, now: datetime) -> None:
    if visit["sent"].get(kind) or visit.get("off", {}).get(kind) or _refused_lately(f"{kind}:{visit['id']}"):
        return
    async with conversations.lock(visit["phone"]):
        if stopping():  # stopped while waiting for them: after the restart
            return
        conversation = conversations.load(visit["phone"])
        if conversation.is_paused() or cancelled(conversation, f"{kind}:{visit['id']}"):
            return
        current = next((v for v in store.visits_of(visit["phone"]) if v["id"] == visit["id"]), None)
        if current is None or current["day"] != visit["day"] or current["sent"].get(kind):
            return  # moved or removed meanwhile, or sent
        # marked as gone before it goes: cut by a stop once it's asked of Odoo or 360dialog, it may have gone - not sent again after
        # the restart; cut before, it goes after the restart
        stamp = current["sent"][kind] = time.time()
        store.save_visit(current)
        asked: List[bool] = []
        try:
            sent = await _send(conversation, kind, _visit_values(current), now.timestamp(), asking=lambda: asked.append(True))
        except asyncio.CancelledError:
            if not asked:  # stopped before it was asked: it certainly didn't go
                _settle_visit(current, kind, stamp, False)
            raise  # asked: it may have gone - marked
        except Exception:
            _note_outcome(f"{kind}:{visit['id']}", False)
            _settle_visit(current, kind, stamp, False)
            raise
        _note_outcome(f"{kind}:{visit['id']}", sent)
        _settle_visit(current, kind, stamp, bool(sent))
        if sent:
            conversations.save(conversation)


def _settle_visit(told: dict, kind: str, stamp: float, sent: bool) -> None:
    """A visit's mark once its send is done (`stamp`: the mark it had while it went), as the visit is now - corrected or removed in the
    panel while it went, it isn't put back as it was. Not gone - or gone with another day or hour than it has now -: still to go."""
    after = next((v for v in store.visits_of(told["phone"]) if v["id"] == told["id"]), None)
    if after is None:
        return
    if sent and _visit_values(after) == _visit_values(told):
        if after["sent"].get(kind):
            return
        after["sent"][kind] = stamp
    elif after["sent"].get(kind) == stamp:
        del after["sent"][kind]
    else:
        return
    store.save_visit(after)


async def _bedbug_prep(phone: str, now: float) -> None:
    look = conversations.load(phone)
    if not any(_prep_due(look, r, now) for r in look.requests):
        return
    async with conversations.lock(phone):
        if stopping():  # stopped while waiting for them: after the restart
            return
        conversation = conversations.load(phone)
        for request in conversation.requests:
            if _prep_due(conversation, request, now):
                await _send_marked(conversation, request, "prep_sent_at", "bedbug_prep", {}, now)
                return


def _prep_waits(conversation: conversations.Conversation, request: dict, now: float) -> bool:
    """The bedbug text is still to go for this request: staff priced a bedbug treatment in the last 24 hours, and the customer hasn't
    turned it down."""
    approved = (request.get("price") or {}).get("approved_ts")
    return (bool(approved) and not request.get("prep_sent_at") and any(s.get("service") == "bedbugs" for s in request.get("services", []))
            and now - approved < _PREP_WITHIN_SECONDS and request.get("status") != budget.REJECTED
            and conversation.bot_off_at is None and not cancelled(conversation, f"bedbug_prep:{request['id']}"))


def _prep_at(conversation: conversations.Conversation, request: dict) -> float:
    """When it goes: staff done writing (their price, and what they add to it), from 8:00."""
    at = max(request["price"]["approved_ts"], returning.staff_wrote_at(conversation)) + _PREP_AFTER_SECONDS
    when = _now(at)
    if when.hour >= _TO_HOUR:
        return _at(when.date() + timedelta(days=1), 8)
    return _at(when.date(), 8) if when.hour < 8 else at


def _prep_due(conversation: conversations.Conversation, request: dict, now: float) -> bool:
    return (_prep_waits(conversation, request, now) and now - returning.staff_wrote_at(conversation) >= _PREP_AFTER_SECONDS
            and _TO_HOUR > _now(now).hour >= 8)


async def look(now: Optional[float] = None) -> None:
    """Whoever's send is due now."""
    at = _now(now)
    today = at.date()
    if is_on("three_day") and at.hour >= rule("three_day")["hour"]:
        for phone in store.active_since(at.timestamp() - (rule("three_day")["days"] + 2) * 86400):
            await _guarded(_three_day(phone, at), phone)
    for kind, sign in (("visit", 1), ("yearly", -1)):
        if is_on(kind) and at.hour >= rule(kind)["hour"] and at.hour < _TO_HOUR:
            day = (today + timedelta(days=sign * rule(kind)["days"])).isoformat()
            for visit in store.visits_between(day, day):
                await _guarded(_on_visit_day(visit, kind, at), visit["phone"])
    if is_on("bedbug_prep"):
        for phone in store.active_since(at.timestamp() - _PREP_WITHIN_SECONDS):
            await _guarded(_bedbug_prep(phone, at.timestamp()), phone)


async def _guarded(job, phone: str) -> None:
    if stopping():  # the bot is stopping: nothing more is sent - it's looked at again once it's back
        job.close()
        return
    try:
        await job
    except Exception:  # noqa: BLE001 - one customer's record mustn't leave the others without theirs
        logger.exception("a send to %s failed", phone)


async def run() -> None:
    """Look every minute, for as long as the bot runs."""
    logger.info("Sending what's due on its day: follow-ups of prices, visits' reminders, the yearly message")
    while not stopping():
        await look()
        if not await pause(_EVERY_SECONDS):
            return


# ---- what's coming, for the panel ("Próximos envíos") ---------------------------------------------------------------

def coming(days_ahead: int = 7, now: Optional[float] = None) -> List[dict]:
    """What will go in the next days, soonest first: {"kind", "phone", "name", "at", "key" (to cancel it), "about", "on"}."""
    at = _now(now)
    today, until = at.date(), at.timestamp() + days_ahead * 86400
    out = []
    seen = set()
    if next_day_due is not None:
        for phone in store.active_since(at.timestamp() - 86400):
            conversation = conversations.load(phone)
            due = next_day_due(conversation)
            if due is not None:
                out.append({"kind": "next_day", "phone": phone, "name": conversation.name, "at": due, "key": "next_day",
                            "about": "lo que se le pidió", "on": is_on("next_day")})
    three = rule("three_day")
    for phone in store.active_since(at.timestamp() - (three["days"] + 2) * 86400):
        conversation = conversations.load(phone)
        if conversation.bot_off_at is not None:
            continue  # the bot is stopped for them: nothing goes
        for request in conversation.requests:
            due = three_day_due(request, three["days"])
            key = f"three_day:{request['id']}"
            if due is None or due < today or cancelled(conversation, key) or (phone, key) in seen or _followed_by_staff(conversation, request):
                continue
            when = _at(due, three["hour"])
            if when <= until:
                seen.add((phone, key))
                out.append({"kind": "three_day", "phone": phone, "name": conversation.name, "at": max(when, at.timestamp()), "key": key,
                            "about": f"presupuesto {budget.price_label(request) or 'sin total'}", "on": is_on("three_day")})
    for kind, sign in (("visit", 1), ("yearly", -1)):
        days = rule(kind)["days"]
        first, last = today + timedelta(days=sign * days), today + timedelta(days=sign * days + days_ahead)
        for visit in store.visits_between(first.isoformat(), last.isoformat()):
            if visit["sent"].get(kind) or visit.get("off", {}).get(kind):
                continue
            conversation = conversations.load(visit["phone"])
            key = f"{kind}:{visit['id']}"
            if cancelled(conversation, key) or conversation.bot_off_at is not None:
                continue
            day = date.fromisoformat(visit["day"]) - timedelta(days=sign * days)
            out.append({"kind": kind, "phone": visit["phone"], "name": conversation.name, "at": max(_at(day, rule(kind)["hour"]), at.timestamp()),
                        "key": key, "about": "cita " + visits.label(visit["day"], visit.get("hour", "")), "on": is_on(kind)})
    for phone in store.active_since(at.timestamp() - _PREP_WITHIN_SECONDS):
        conversation = conversations.load(phone)
        for request in conversation.requests:
            if _prep_waits(conversation, request, at.timestamp()) and _prep_at(conversation, request) <= until:
                out.append({"kind": "bedbug_prep", "phone": phone, "name": conversation.name, "key": f"bedbug_prep:{request['id']}",
                            "at": max(_prep_at(conversation, request), at.timestamp()), "about": "tratamiento de chinches",
                            "on": is_on("bedbug_prep")})
    return sorted(out, key=lambda item: item["at"])


async def cancel(phone: str, key: str) -> None:
    """A send cancelled for a customer in the panel."""
    async with conversations.lock(phone):
        conversation = conversations.load(phone)
        conversation.cancelled[key] = time.time()
        conversations.save(conversation, said=False)
