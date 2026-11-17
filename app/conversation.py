"""Everything the bot knows about one customer, keyed by their phone number and
shared across both WhatsApp business numbers. Persisted in app/store.py."""

import asyncio
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional

from app import store
from app.config import settings

_STALE_SECONDS = 24 * 3600  # an intake untouched for a day starts over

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
    photos: int = 0  # photos/files received during the current intake
    photo_media: List[dict] = field(default_factory=list)  # this intake's images {"id", "mime_type"} - forwarded to staff
    photo_readings: List[dict] = field(default_factory=list)  # what each photo shows: {"summary", "items": [{"service", "values"}]}
    last_asked: str = ""  # last intake question sent - never sent twice in a row
    last_asked_at: float = 0.0
    last_asked_details: List[List[str]] = field(default_factory=list)  # [service, detail] it asked for
    resumed: str = ""  # last question re-raised after an FAQ answer - re-raised once only
    faq_interruptions: int = 0
    topic: Optional[str] = None  # FAQ topic the conversation is about
    pending_question: Optional[str] = None  # question awaiting "which service do you mean?"
    human_active_at: Optional[float] = None  # last time staff replied by hand
    when_needed: Optional[str] = None  # "para cuándo lo necesita" - urgent / a date / in some weeks
    province_hint: Optional[str] = None  # province the AI read for a town missing from config/locations.json
    address: Optional[str] = None  # street address, asked when scheduling
    requests: List[dict] = field(default_factory=list)  # quote requests (app/quote.py), latest last
    adding_to: Optional[str] = None  # id of the request with staff this intake adds an item to
    last_courtesy: str = ""  # app/aftercare.py: "offered" (asked if they need anything else) or "goodbye" - cleared by any other reply
    last_reply_at: float = 0.0  # when the bot last wrote to them (a reply held for more photos checks it)
    business: bool = False  # a company's request ("somos una empresa", an office) - a CRM lead in Odoo too
    odoo_partner_id: Optional[int] = None  # the customer's contact in Odoo, once found or created (app/odoo_sync.py)
    updated: float = field(default_factory=time.time)

    def block(self, service: str) -> Optional[ServiceBlock]:
        return next((b for b in self.services if b.service == service), None)

    def start_intake(self, services: List[str] = ()) -> None:
        self.stage = "collecting"
        self.services = [ServiceBlock(service=s) for s in services]
        self.photos = 0
        self.photo_media = []
        self.photo_readings = []
        self.when_needed = None  # a new request may be for a different date
        self.adding_to = None
        self._clear_questions()

    def add_to_request(self) -> None:
        """The customer adds something to the request staff already have ("también el
        colchón"): collected like a new intake - the city, the date and the items staff
        have are kept and not asked again; its photos are its own."""
        self.stage = "collecting"
        self.adding_to = self.requests[-1]["id"] if self.requests else None
        for block in self.services:
            block.sent = True
        self.photos = 0
        self.photo_media = []  # staff already got the earlier photos
        self.photo_readings = []
        self._clear_questions()

    def open_blocks(self) -> List[ServiceBlock]:
        """The items being collected now - not those staff already have."""
        return [b for b in self.services if not b.sent]

    def back_to_staff(self) -> None:
        """Nothing was added after all (another photo of what staff have): the request is theirs again."""
        self.stage = "ready"
        self.adding_to = None

    def _clear_questions(self) -> None:
        self.last_asked = ""
        self.last_asked_details = []
        self.resumed = ""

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
        """Staff replied by hand recently - the bot doesn't talk over them. A request being
        with staff doesn't pause it: the customer can still ask things (app/aftercare.py)."""
        if self.human_active_at is None:
            return False
        return (time.time() - self.human_active_at) / 60 < settings.human_pause_minutes

    def hand_back(self) -> None:
        """Staff typed the resume keyword: the bot carries on now - and a request they had
        is closed, so the next thing the customer asks for is a new request."""
        self.human_active_at = None
        if self.is_with_staff():
            self.finish_request()

    def finish_request(self) -> None:
        """The request is over: the next message starts a new one, asked from the
        start - the city too, since the next job can be elsewhere (a second home)."""
        self.stage = "idle"
        self.services = []
        self.adding_to = None
        self.city = self.postal_code = self.province_hint = None
        self.business = False


def load(phone: str) -> Conversation:
    data = store.load_conversation(phone)
    if data is None:
        return Conversation(phone=phone)
    known = {f.name for f in fields(Conversation)}
    conversation = Conversation(**{k: v for k, v in data.items() if k in known})
    conversation.services = [ServiceBlock(**b) for b in data.get("services", [])]
    # an intake untouched for a day starts over; a request with staff (and an item being added
    # to it) stays open until the chat - customer and staff - has been quiet for REVIEW_PAUSE_DAYS
    with_staff = conversation.is_with_staff() or conversation.adding_to
    limit = settings.review_pause_days * 86400 if with_staff else _STALE_SECONDS
    if conversation.stage != "idle" and time.time() - conversation.updated > limit:
        conversation.finish_request()  # a message now is a new request, not the old one
    return conversation


def save(conversation: Conversation) -> None:
    conversation.updated = time.time()
    store.save_conversation(conversation.phone, asdict(conversation))
