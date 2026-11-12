"""Everything the bot knows about one customer, keyed by their phone number and
shared across both WhatsApp business numbers. Persisted in app/store.py."""

import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional

from app import store
from app.config import settings

_STALE_SECONDS = 24 * 3600  # an intake untouched for a day starts over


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


@dataclass
class Conversation:
    phone: str
    name: Optional[str] = None  # WhatsApp profile name
    channels: List[str] = field(default_factory=list)  # business numbers the customer has written to
    city: Optional[str] = None
    postal_code: Optional[str] = None
    # idle | collecting (intake open) | ready (request complete and with staff - price, the
    # customer's answer, the appointment - so the bot stays quiet)
    stage: str = "idle"
    services: List[ServiceBlock] = field(default_factory=list)
    photos: int = 0  # photos/files received during the current intake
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
    updated: float = field(default_factory=time.time)

    def block(self, service: str) -> Optional[ServiceBlock]:
        return next((b for b in self.services if b.service == service), None)

    def start_intake(self, services: List[str] = ()) -> None:
        self.stage = "collecting"
        self.services = [ServiceBlock(service=s) for s in services]
        self.photos = 0
        self.photo_readings = []
        self.when_needed = None  # a new request may be for a different date
        self.last_asked = ""
        self.last_asked_details = []
        self.resumed = ""

    def is_collecting(self) -> bool:
        return self.stage == "collecting"

    def is_with_staff(self) -> bool:
        return self.stage == "ready"

    def is_paused(self) -> bool:
        """The bot stays quiet: the request is with staff, or staff replied by hand recently."""
        if self.is_with_staff():
            return True
        if self.human_active_at is None:
            return False
        return (time.time() - self.human_active_at) / 60 < settings.human_pause_minutes

    def hand_back(self) -> None:
        """Staff typed the resume keyword: the bot carries on - after a request they
        had, with a fresh conversation (the next message is a new request)."""
        self.human_active_at = None
        if self.is_with_staff():
            self.finish_request()

    def finish_request(self) -> None:
        """The request is over: the next message starts a new one, asked from the
        start - the city too, since the next job can be elsewhere (a second home)."""
        self.stage = "idle"
        self.services = []
        self.city = self.postal_code = self.province_hint = None


def load(phone: str) -> Conversation:
    data = store.load_conversation(phone)
    if data is None:
        return Conversation(phone=phone)
    known = {f.name for f in fields(Conversation)}
    conversation = Conversation(**{k: v for k, v in data.items() if k in known})
    conversation.services = [ServiceBlock(**b) for b in data.get("services", [])]
    # an intake untouched for a day starts over; a request with staff stays theirs until
    # the chat - customer and staff - has been quiet for REVIEW_PAUSE_DAYS
    limit = settings.review_pause_days * 86400 if conversation.is_with_staff() else _STALE_SECONDS
    if conversation.stage != "idle" and time.time() - conversation.updated > limit:
        conversation.finish_request()  # a message now is a new request, not the old one
    return conversation


def save(conversation: Conversation) -> None:
    conversation.updated = time.time()
    store.save_conversation(conversation.phone, asdict(conversation))
