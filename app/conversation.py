"""Everything the bot knows about one customer, keyed by their phone number and
shared across both WhatsApp business numbers. Persisted in app/store.py."""

import asyncio
import time
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional

from app import store
from app.config import settings

_STALE_SECONDS = 24 * 3600  # an intake untouched for a day starts over...
_REMINDED_STALE_SECONDS = 7 * 86400  # ... a week, once we've told them we're waiting for the rest (app/reminder.py): "Sí", "No, gracias" answer that
_FILE_BEFORE_SECONDS = 3600  # a file sent this long before the request started is the request's ("plano.pdf", then "Quiero presupuesto...")
_ASKED_TODAY_SECONDS = 24 * 3600  # asked "¿Tiene alguna otra pregunta?" since then, a new request doesn't have them asked again

# where a place we didn't ask for came from - the card says "(de su solicitud anterior)"
KNOWN_FROM_REQUEST = "su solicitud anterior"
KNOWN_FROM_ODOO = "su ficha de Odoo"
KNOWN_FROM_CHAT = "lo que dijo antes en el chat"


def _flat(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower().split())


def _same_name(a: str, b: str) -> bool:
    return _flat(a) == _flat(b)

# each customer's record is changed one step at a time: their messages, staff's, the Odoo sync
_locks: Dict[str, asyncio.Lock] = {}


def lock(phone: str) -> asyncio.Lock:
    """Hold it from loading a customer's conversation to saving it - keyed by phone alone:
    both business numbers share one customer record."""
    return _locks.setdefault(phone, asyncio.Lock())


@dataclass
class ServiceBlock:
    """One requested service and what we know about it."""
    service: str
    values: Dict[str, Any] = field(default_factory=dict)  # detail key -> value
    asked: List[str] = field(default_factory=list)  # details we've already asked for
    notes: List[str] = field(default_factory=list)  # anything else the customer said about it
    from_photo: List[str] = field(default_factory=list)  # details in `values` read from a photo, not said by the customer
    named_by_photo: bool = False  # the customer didn't name it - their photo showed it
    photo_reasked: bool = False  # their photos didn't show it, so we asked once more for one of it
    sent: bool = False  # already in the request staff have - nothing more is asked about it
    unknown: List[str] = field(default_factory=list)  # details the customer said they don't know ("No lo sé") - not asked again; staff judge
    photos_at_reask: int = 0  # photos received when we asked again for one of it (photo_reasked): it counts once another arrives
    several: bool = False  # "varias alfombras": more than one, how many not said
    # each one's details, when they tell them one by one ("una de 2x3", "otra de 1x2") - `values` are the first one's (intake._with_pieces)
    pieces: List[Dict[str, Any]] = field(default_factory=list)
    no_photo: bool = False  # they've none of it to send now, or want an approximate price before they do (intake.without_photo)


# what we've said to them, which is in the chat of the number we said it on
_SAID = ("last_reply", "last_courtesy", "line_counts", "resumed", "answers_given", "last_asked_at", "last_asked_id",
         "last_asked_delivered_at", "cv_asked_at")


@dataclass
class Conversation:
    phone: str
    name: Optional[str] = None  # WhatsApp profile name
    channels: List[str] = field(default_factory=list)  # business numbers the customer has written to
    city: Optional[str] = None
    postal_code: Optional[str] = None
    # idle | collecting (intake open) | ready (request complete and with staff: the price, the
    # customer's answer and the appointment are theirs - the bot still answers everything else)
    stage: str = "idle"
    services: List[ServiceBlock] = field(default_factory=list)
    photos: int = 0  # photos/videos received during the current intake
    photo_media: List[dict] = field(default_factory=list)  # this intake's images {"id", "mime_type", "channel"} - forwarded to staff
    photo_readings: List[dict] = field(default_factory=list)  # what each photo shows: {"summary", "items": [{"service", "values"}]}
    last_asked: str = ""  # last intake question sent - never sent twice in a row
    last_asked_at: float = 0.0
    last_asked_details: List[List[str]] = field(default_factory=list)  # [service, detail] it asked for
    last_asked_id: Optional[str] = None  # WhatsApp's id of that question's message - its delivery comes back as a status
    last_asked_delivered_at: Optional[float] = None  # when it reached their phone (that status)
    last_message_sent_at: Optional[float] = None  # when they sent their latest message (WhatsApp's timestamp) - not a reaction
    last_channel: Optional[str] = None  # ... and the one of `channels` they sent it to
    said_on: Dict[str, dict] = field(default_factory=dict)  # what we've said (_SAID) on the others, by channel id (on_another_number)
    # this intake: when we reminded them, the next day, of what they hadn't sent us (app/reminder.py) - once
    reminded_at: Optional[float] = None
    another_day: bool = False  # this intake: they'll send it some other day ("El lunes te la mando") - not reminded the next one
    resumed: str = ""  # last question re-raised after an FAQ answer - re-raised once only
    line_counts: Dict[str, int] = field(default_factory=dict)  # each question line of this intake: times sent (app/main.py _lines_to_send)
    faq_interruptions: int = 0
    topic: Optional[str] = None  # FAQ topic the conversation is about
    pending_question: Optional[str] = None  # question awaiting "which service do you mean?"
    human_active_at: Optional[float] = None  # last time staff replied by hand
    when_needed: Optional[str] = None  # "para cuándo lo necesita" - urgent / a date / in some weeks
    province_hint: Optional[str] = None  # province the AI read for a town missing from config/locations.json
    in_main_city: Optional[bool] = None  # a province's name as the city ("Málaga"): True in the city itself, False a town (intake.TOWN_QUESTION)
    address: Optional[str] = None  # street address, asked when scheduling
    requests: List[dict] = field(default_factory=list)  # quote requests (app/quote.py), latest last
    adding_to: Optional[str] = None  # id of the request with staff this intake adds an item to
    adding_since: Optional[float] = None  # when that item started being added (a price staff give after it covers it)
    pending_price: Optional[dict] = None  # a price staff gave before the intake was complete - the request gets it once built
    last_courtesy: str = ""  # app/aftercare.py: "offered" (asked if they need anything else) or "goodbye" - cleared by any other reply
    # ... and when they were said, whatever has been said since (app/aftercare.py note_said): "¿Tiene alguna otra pregunta?" is
    # asked once, until another request on another day (start_intake)
    offered_at: Optional[float] = None
    goodbye_at: Optional[float] = None
    last_reply: str = ""  # the last message the bot sent them - "¿Para cuándo lo necesitaría?" still open (app/main.py)
    business: bool = False  # a company's request ("somos una empresa", an office) - a CRM lead in Odoo too
    odoo_partner_id: Optional[int] = None  # the customer's contact in Odoo, once found or created (app/odoo_sync.py)
    # what the bot knows of a customer coming back (app/returning.py):
    # their contact in the client's Odoo, looked up by phone: {"id", "known", "place", "since", "checked_at"} - and "ours", one the bot
    # made at their first message (app/odoo_sync.py)
    odoo_contact: Optional[dict] = None
    staff_last: Optional[dict] = None  # the last message staff wrote them by hand: {"text", "type", "at"}
    # where they said they were in an earlier chat (app/history.py), as an intake has it - "quoted": staff gave them a price there
    chat_place: Optional[dict] = None
    # they're waiting for staff to write to them: {"said_at": when we told them someone will, "told_at": when staff
    # were told} - None once staff write (app/main.py _say_for_staff)
    waiting: Optional[dict] = None
    collecting_since: Optional[float] = None  # when this intake began - staff writing after it have taken it up by hand
    # this intake: the bot has gone on to ask what it needs for a quote, with nothing named to clean yet (app/main.py _open_request,
    # _quote_from_chat): what they write next answers that, not what they talked about with us before - not so after a mere greeting
    asked_for: bool = False
    photo_claimed: bool = False  # this intake: they say they sent the photo before, and it isn't in what we have - staff look
    no_photo_said: bool = False  # this intake: they've no photo to send, said before what it's for ("No tengo foto, pero quiero un presupuesto")
    earlier_photos: int = 0  # this intake: how many of `photos` they'd sent before it, in the chat - taken as they are
    told_before: List[str] = field(default_factory=list)  # this intake: the client's method messages they've had (services.json "process_info")
    photo_asked: List[str] = field(default_factory=list)  # this intake: the items whose photo staff had just asked them for by hand
    place_from: Optional[str] = None  # this intake's place is what we knew (KNOWN_FROM_*), not asked again - None once they say one
    job_seeker_at: Optional[float] = None  # when they last wrote looking for work with us, not for a cleaning (app/jobs.py)
    cv_asked_at: Optional[float] = None  # when we last told them where to send their CV (app/jobs.py reply) - once a day
    answers_given: Dict[str, float] = field(default_factory=dict)  # FAQ answers sent them (app/main.py _remember_answer): key -> when
    files: List[dict] = field(default_factory=list)  # files that aren't photos (a PDF): {"name", "at"} - named on the card, staff open them
    bot_off_at: Optional[float] = None  # the bot stopped for them in the admin panel - quiet until it's started again there, or /bot
    visit_offer: Optional[dict] = None  # a day for the visit offered, awaiting the other side's yes (app/visits.py)
    visit_talk_at: Optional[float] = None  # when the chat last spoke of the visit's day: a bare "Viernes 18" after it answers it (app/visits.py)
    # when the chat last asked when for something else - a call, when it's needed by: the day said just after it answers that (app/visits.py)
    else_talk_at: Optional[float] = None
    else_talk_by: str = "staff"  # ... and who asked it: "staff" (the bot too) or "customer" - the other side's reply answers it
    day_said_at: Optional[float] = None  # when the chat last named a day or an hour: the AI reads the visit while it's recent (app/visits.py)
    # the messages the bot sends on its own (app/followups.py) cancelled for them in the admin panel: which -> when
    cancelled: Dict[str, float] = field(default_factory=dict)
    notices_told: Dict[str, float] = field(default_factory=dict)  # the admin panel's notices they've had (app/notices.py): id -> when
    updated: float = field(default_factory=time.time)

    def block(self, service: str) -> Optional[ServiceBlock]:
        """The item of that kind they're telling us about: the one being collected, before one staff have ("otro sofá")."""
        return min((b for b in self.services if b.service == service), key=lambda b: b.sent, default=None)

    def start_intake(self, services: List[str] = ()) -> None:
        self.stage = "collecting"
        self.services = [ServiceBlock(service=s) for s in services]
        self.photos = 0
        self.photo_media = []
        self.photo_readings = []
        self.files = [f for f in self.files if time.time() - f["at"] < _FILE_BEFORE_SECONDS]
        self.job_seeker_at = None  # they ask for a cleaning: a customer
        self.when_needed = None  # a new request may be for a different date
        self.adding_to = self.adding_since = None
        self.collecting_since = time.time()
        self.photo_claimed, self.earlier_photos, self.told_before, self.photo_asked = False, 0, [], []
        self.no_photo_said = self.asked_for = False
        if self.offered_at is not None and time.time() - self.offered_at > _ASKED_TODAY_SECONDS:
            self.offered_at = None
        self._clear_questions()
        self.use_known_place()

    def known_place(self) -> Optional[dict]:
        """Where this customer is, from what we already know of them: the place of their
        last request - else the one in their contact in the client's Odoo (app/returning.py
        keeps it only when it's a place the price sheet knows), or what they said in an earlier
        chat (app/history.py). None when none says."""
        for request in reversed(self.requests):
            location = request.get("location") or {}
            if location.get("city") or location.get("postal_code"):
                in_city = location.get("in_main_city")
                if in_city is None and location.get("municipality") and location.get("city"):
                    # recorded before in_main_city was kept: the town they named is the one it resolved to
                    in_city = _same_name(location["municipality"], location["city"]) or None
                return {"city": location.get("city"), "postal_code": location.get("postal_code"),
                        "province_hint": location.get("province"), "in_main_city": in_city,
                        "address": location.get("address"), "from": KNOWN_FROM_REQUEST}
        place = (self.odoo_contact or {}).get("place") if (self.odoo_contact or {}).get("known") else None
        if place:
            return {**place, "from": KNOWN_FROM_ODOO}
        return {**self.chat_place, "from": KNOWN_FROM_CHAT} if self.chat_place else None

    def use_known_place(self) -> None:
        """A customer we know isn't asked where they are again ("no queda bien" - the client,
        2026-12-08): the intake starts with the place we know, and the card says where it
        came from, for staff to confirm. The place they say, if they say one, wins."""
        if self.city or self.postal_code:
            return
        place = self.known_place()
        if place is None:
            return
        self.city, self.postal_code = place.get("city"), place.get("postal_code")
        self.province_hint, self.in_main_city = place.get("province_hint"), place.get("in_main_city")
        self.address = self.address or place.get("address")
        self.place_from = place["from"]

    def add_to_request(self) -> None:
        """The customer adds something to the request staff already have ("también el
        colchón"): collected like a new intake - the city, the date and the items staff
        have are kept and not asked again; its photos are its own, and those of a request that
        went to them with nothing named: they're of what is named now."""
        self.stage = "collecting"
        self.adding_to = self.requests[-1]["id"] if self.requests else None
        self.adding_since = self.collecting_since = time.time()
        self.photo_claimed, self.earlier_photos, self.told_before, self.photo_asked = False, 0, [], []
        self.no_photo_said = self.asked_for = False
        if self.services:
            self.photos, self.photo_readings = 0, []
        for block in self.services:
            block.sent = True
        self.photo_media = []  # staff already got the earlier photos
        self.files = []
        self._clear_questions()

    def open_blocks(self) -> List[ServiceBlock]:
        """The items being collected now - not those staff already have."""
        return [b for b in self.services if not b.sent]

    def hand_on(self, request_id: str, rest: List[ServiceBlock]) -> None:
        """Part of what they asked for went to staff before the `rest` was complete (work the
        bot doesn't handle: app/main.py _hand_over): the rest goes on being collected, as
        items added to that request."""
        self.stage = "collecting"
        self.adding_to = request_id
        self.adding_since = self.adding_since or time.time()
        for block in self.services:
            block.sent = block not in rest

    def back_to_staff(self) -> None:
        """Nothing was added after all (another photo of what staff have): the request is theirs again."""
        self.stage = "ready"
        self.adding_to = self.adding_since = None

    def _clear_questions(self) -> None:
        self.last_asked = ""
        self.last_asked_details = []
        self.resumed = ""
        self.line_counts = {}
        for said in self.said_on.values():
            said.update(resumed="", line_counts={})
        self.reminded_at, self.another_day = None, False

    def on_another_number(self, channel_id: str) -> None:
        """They write to this one of our numbers now, and to `last_channel` until now. They're the same customer: what they've told us,
        sent us and asked for counts here too. What we've said to them there isn't in this chat: here it's asked and answered as to
        anyone - but for what we'd said here before."""
        self.said_on[self.last_channel] = {name: getattr(self, name) for name in _SAID}
        here, new = self.said_on.pop(channel_id, {}), Conversation(self.phone)
        for name in _SAID:
            setattr(self, name, here.get(name, getattr(new, name)))

    def is_collecting(self) -> bool:
        return self.stage == "collecting"

    def is_with_staff(self) -> bool:
        """The request is complete and with staff, nothing being collected."""
        return self.stage == "ready"

    def has_request_with_staff(self) -> bool:
        """Staff have a request of this customer's to price - also while an item is
        being added to it (the price is still theirs to give)."""
        return self.is_with_staff() or self.adding_to is not None

    def is_paused(self) -> bool:
        """Staff replied by hand recently - the bot doesn't talk over them -, or stopped it for them in the admin panel. A request
        being with staff doesn't pause it: the customer can still ask things (app/aftercare.py)."""
        if self.bot_off_at is not None:
            return True
        if self.human_active_at is None:
            return False
        return (time.time() - self.human_active_at) / 60 < pause_minutes()

    def hand_back(self) -> None:
        """Staff typed the resume keyword: the bot carries on now - and a request they had
        is closed, so the next thing the customer asks for is a new request."""
        self.human_active_at = self.bot_off_at = None
        if self.is_with_staff():
            self.finish_request()

    def finish_request(self) -> None:
        """The request is over: the next message starts a new one. The place goes with it -
        the next one starts from the place of this one's request (use_known_place), noted
        as such on the card: the next job can be elsewhere (a second home), and the
        customer saying so changes it."""
        self.stage = "idle"
        self.services = []
        self.adding_to = self.adding_since = self.pending_price = None
        self.city = self.postal_code = self.province_hint = self.in_main_city = self.address = None
        self.place_from = None
        self.business = self.asked_for = False


def pause_minutes() -> float:
    """How long the bot keeps quiet once staff write to a customer by hand: what the client set in the admin panel, else
    HUMAN_PAUSE_MINUTES."""
    from app import panel_store
    minutes = (panel_store.get("pause") or {}).get("minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and 0 < minutes <= 7 * 24 * 60:
        return float(minutes)
    return settings.human_pause_minutes


def load(phone: str) -> Conversation:
    data = store.load_conversation(phone)
    if data is None:
        return Conversation(phone=phone)
    known = {f.name for f in fields(Conversation)}
    conversation = Conversation(**{k: v for k, v in data.items() if k in known})
    conversation.services = [_current(ServiceBlock(**b)) for b in data.get("services", [])]
    _as_now(conversation)
    if "offered_at" not in data and conversation.requests:  # recorded before this was kept: they've most likely been asked
        conversation.offered_at = conversation.updated
    # an intake untouched for a day starts over - for a week, once reminded; a request with staff (and an item being added
    # to it) stays open until the chat - customer and staff - has been quiet for REVIEW_PAUSE_DAYS
    with_staff = conversation.is_with_staff() or conversation.adding_to
    limit = settings.review_pause_days * 86400 if with_staff else _REMINDED_STALE_SECONDS if conversation.reminded_at else _STALE_SECONDS
    if conversation.stage != "idle" and time.time() - conversation.updated > limit:
        conversation.finish_request()  # a message now is a new request, not the old one
    return conversation


def _as_now(conversation: Conversation) -> None:
    """What the bot said them, worded as now if a phrase was changed in the admin panel since: "asked once only" goes on
    knowing the question."""
    from app import panel_store
    from app.intake import plain  # imported here: app.intake imports this module
    conversation.last_reply, conversation.last_asked, conversation.resumed = (
        panel_store.as_now(text) for text in (conversation.last_reply, conversation.last_asked, conversation.resumed))
    # the counts are kept by app/main.py _line_key, which reads a phrase as plain(...) does
    conversation.line_counts = panel_store.as_now_counts(conversation.line_counts, lambda text: " ".join(plain(text).split()))


def _current(block: ServiceBlock) -> ServiceBlock:
    """A stored item with only the details services.json still has - a question the client
    replaced (bedbugs: "¿En cuántas habitaciones...?" became "¿...en más de una habitación?",
    2026-12-01) leaves answers no detail reads any more."""
    from app import services  # services.json, loaded once; imported here as app.services doesn't need this module
    service = services.SERVICES.get(block.service)
    if service is None:
        return block
    block.values = {k: v for k, v in block.values.items() if k in service.details}
    block.asked = [k for k in block.asked if k in service.details]
    block.unknown = [k for k in block.unknown if k in service.details]
    block.from_photo = [k for k in block.from_photo if k in service.details]
    return block


def save(conversation: Conversation, said: bool = True) -> None:
    """`said`: something has been said in their chat. Not when it's only what Odoo has of them (app/odoo_sync.py): the chat has been quiet
    for as long as it had."""
    if said:
        conversation.updated = time.time()
    store.save_conversation(conversation.phone, asdict(conversation), conversation.updated)
