"""What was said and sent before in a customer's chat - by them, by staff and by the bot.

The client (2026-12-10), on a customer who had sent the photo and got the price in September, and
now asked whether we could clean the sofa the next day: "este cliente me escribió en septiembre y
le ha vuelto a pedir la foto, ¿cómo podríamos mejorar eso?" - "se lo ha pedido varias veces". And on
one staff had talked to the day before: "ayer hablé con él y le sigue escribiendo. Le debería de
decir: en breve un comercial se pone en contacto (o algo así)".

So a customer who has talked with us before is read with that conversation in front (read):
- on the number in Odoo, their WhatsApp chat there - all of it, photos included, also from long
  before the bot;
- on a 360dialog number, WhatsApp gives no past messages: what passes is written down as it comes
  (note). The same customer's chat on the number in Odoo, if they have one, counts too.

understand() says what their message wants given that conversation (the AI; without it, local
rules); facts() and price() take from it what they told us and what staff quoted them, so nothing
is asked twice and staff get it with the notice. What the bot does with it: app/main.py
_back_to_chat."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from app import ai_match, budget, intake, jobs, odoo, odoo_channel, panel_store, returning, services, store
from app.channels import Channel
from app.config import settings
from app.conversation import Conversation
from app.faq import find_entry, fits, is_acknowledgement, matches_both_ways
from app.intake import Extraction, plain, spain_day

logger = logging.getLogger("faq-bot")

_MADRID = ZoneInfo("Europe/Madrid")
_READ_SECONDS = 8  # the customer's reply doesn't wait longer for Odoo
_LIMIT = 80  # messages read back, the latest
OCCASION_SECONDS = 6 * 3600  # they wrote longer ago than this: another occasion, not the one going on
_APART_SECONDS = 30 * 86400  # a silence this long separates one job they talked about from the next
_TOGETHER_SECONDS = 3600  # messages of ours this close together are one thing we told them
_JUST_NOW_SECONDS = 15 * 60  # written since then, they aren't waiting yet
_OUTRIGHT_WORDS = 25  # a yes in a longer message may be anything: without the AI, a person reads it
_TRANSCRIPT_CHARS = 7000  # of the conversation, the latest, that the AI gets
_LINE_CHARS = {"customer": 500, "staff": 350, "bot": 160}  # ... of each message: ours can be a whole page

CUSTOMER, STAFF, BOT = "customer", "staff", "bot"  # STAFF: written by hand


@dataclass
class Turn:
    """One message of the chat."""
    at: float
    who: str
    text: str = ""
    media: List[dict] = field(default_factory=list)  # {"kind": image / video / audio / document / location, "id", "mime_type", "name"}
    id: str = ""  # what a message quoting it calls it: WhatsApp's id, or "mail:<id>" in Odoo

    def __post_init__(self):
        if self.who == BOT and self.text:  # worded as now, if a phrase was changed in the admin panel since
            self.text = panel_store.as_now(self.text)


@dataclass
class Chat:
    """A customer's chat before the message being answered."""
    turns: List[Turn]  # oldest first
    complete: bool  # all of it: with nothing here they've never talked to us (a 360dialog number: since the bot)

    def earlier(self) -> bool:
        """They've talked with us before: staff have written to them by hand, they wrote on another
        occasion - not just what they and the bot are saying now -, or nobody answered them then."""
        since = time.time() - OCCASION_SECONDS
        return any(t.who == STAFF or (t.who == CUSTOMER and t.at < since) for t in self.turns) or self.ignored()

    def ignored(self) -> bool:
        """They wrote a while ago and nobody has ever answered them - staff, nor the bot (stopped, or not there yet)."""
        return all(t.who == CUSTOMER for t in self.turns) and bool(self.waits())

    def asked_for_quote(self) -> bool:
        """They asked us to clean something, or how much it is - not for a job ("interesado en trabajar limpiando sofás")."""
        return any(_named(t.text) and (intake.asks_for_quote(t.text) or intake.looks_like_order_intent(t.text)) and not jobs.says_so(t.text)
                   for t in self.latest() if t.who == CUSTOMER)

    def last_ours(self) -> List[Turn]:
        """The last thing we told them, staff or the bot - also when it came in several messages ("Jueves a
        las 16.00" + "¿Le viene bien?"). Not the next day's reminder (app/reminder.py): it's about what came before it."""
        said: List[Turn] = []
        for turn in reversed(self.turns):
            if turn.who == BOT and intake.is_reminder(turn.text):
                continue
            if turn.who == CUSTOMER:
                if said:
                    break
            elif said and (turn.who != said[-1].who or said[-1].at - turn.at > _TOGETHER_SECONDS):
                break
            else:
                said.append(turn)
        return said[::-1]

    def unanswered(self) -> List[Turn]:
        """What they've written since then that we have to answer - not a thanks, a greeting, a "lo pienso"
        or an "ok" to the day we gave them (_closing)."""
        ours, said = max((i for i, t in enumerate(self.turns) if t.who != CUSTOMER), default=-1), self.last_ours()
        # in the last thing we told them, or before it and that was about something else: "Ok, el martes a las 9.30"
        day_given = _gives_day(said) if any(budget.staff_talks_date(t.text) for t in said) else self.day_given()
        return [t for t in self.turns[ours + 1:] if t.media or not _closing(t.text, day_given)]

    def waits(self) -> List[Turn]:
        """It's our turn, in a conversation going on: what they've written that nobody has answered - or what
        staff said they'd tell them ("Le digo en un momento"). [] when they aren't waiting for us. By their words:
        the AI, if it reads the conversation, says whether they are (Reading.owed)."""
        pending = self.unanswered()
        if not pending:
            last = next((t for t in reversed(self.last_ours()) if t.media or not is_acknowledgement(t.text)), None)
            promised = last is not None and last.who == STAFF and not last.media and _PROMISED_RE.search(_flat_text(last))
            pending = [last] if promised else []
        return [t for t in pending if _JUST_NOW_SECONDS <= time.time() - t.at <= settings.odoo_staff_chat_days * 86400]

    def looking_for_work(self) -> bool:
        """What they wrote before was about a job with us, not about a cleaning (app/jobs.py)."""
        said = [t.text for t in self.turns if t.who == CUSTOMER and t.text]
        return any(map(jobs.says_so, said)) and not any((_named(text) or intake.asks_for_quote(text)) and not jobs.says_so(text) for text in said)

    def opened(self) -> bool:
        """There's something in it to come back to: staff have written to them, or they've told us or shown us something of
        what they want - not only a greeting, "Vi su anuncio, quería información" or that they look for work."""
        return any(t.who == STAFF or (t.who == CUSTOMER and (t.media or not (
            intake.only_greets(t.text) or intake.calls(t.text) or _asks_for_nothing_named(t.text) or jobs.says_so(t.text)))) for t in self.turns)

    def long_ago(self) -> bool:
        """What they talked about with us has ended: nothing has been said for over a month, but for what they're writing now."""
        since = time.time() - OCCASION_SECONDS
        before = max((t.at for t in self.turns if t.at < since), default=None)
        return (before is not None and time.time() - before > _APART_SECONDS
                and not any(t.who == STAFF for t in self.turns if t.at >= since))

    def said_now(self) -> List[str]:
        """What they've written in the conversation going on."""
        since = time.time() - OCCASION_SECONDS
        return [t.text for t in self.turns if t.who == CUSTOMER and t.at >= since and t.text]

    def with_person(self) -> bool:
        """Staff have written to them by hand within ODOO_STAFF_CHAT_DAYS: a conversation going on."""
        wrote = max((t.at for t in self.turns if t.who == STAFF), default=0)
        return time.time() - wrote < settings.odoo_staff_chat_days * 86400

    def _jobs(self) -> List[List[Turn]]:
        """The chat split where it was quiet for a month. What they're writing now goes with the last thing they talked
        about, unless it names another: "Necesito limpiar la alfombra que hablamos" + "¿Cuándo podéis recogerla?"."""
        split: List[List[Turn]] = []
        for turn in self.turns:
            if split and turn.at - split[-1][-1].at < _APART_SECONDS:
                split[-1].append(turn)
            else:
                split.append([turn])
        last = next((i for i in range(len(split) - 2, -1, -1) if any(map(_says_something, split[i]))), None)
        if last is not None and time.time() - split[-1][0].at < OCCASION_SECONDS and _goes_with(split[-1], split[last]):
            split[last:] = [[t for job in split[last:] for t in job]]
        return split

    def latest(self) -> List[Turn]:
        """The last job they talked about: the last of them with a photo, something to clean or a price
        in it - today's "Buenos días" isn't a job."""
        return next((job for job in reversed(self._jobs()) if any(_says_something(t) for t in job)), self.turns)

    def before_it(self) -> List[Turn]:
        """What was said of the same thing before that job: they asked about the sofa again yesterday, and where it is, its
        photo and its price were told in September. What that job doesn't have is taken from here."""
        spoken = [job for job in self._jobs() if any(map(_says_something, job))]
        before: List[Turn] = []
        for earlier, job in zip(reversed(spoken[:-1]), reversed(spoken)):
            if not _goes_with(job, earlier):
                break
            before = earlier + before
        return before

    def photos(self) -> List[dict]:
        """The photos and videos they sent of that job - none then: the ones of the same thing from before."""
        return _photos(self.latest()) or _photos(self.before_it())

    def unanswered_photos(self) -> List[dict]:
        """The ones they've sent since the last thing we told them."""
        ours = max((i for i, t in enumerate(self.turns) if t.who != CUSTOMER), default=-1)
        return _photos(self.turns[ours + 1:])

    def photos_meant(self, message: dict) -> List[dict]:
        """The ones they mean with "ya te la mandé" or "este": in the message theirs quotes - else those
        of the last job that has any, however long ago."""
        quoted = self.quoted(message)
        return (_photos([quoted]) if quoted else []) or next(filter(None, map(_photos, reversed(self._jobs()))), [])

    def seen(self) -> Optional[dict]:
        """What staff find in it of that job, for the card (quote.from_chat): {"when": the last day it was
        talked about before now, "photos": how many - None when there may be more than we have -,
        "photos_when"}. None with nothing to read."""
        job, since, photos = self.latest(), time.time() - OCCASION_SECONDS, self.photos()
        if not job:
            return None
        talked = [t.at for t in job if t.who == STAFF or t.at < since] or [job[-1].at]
        sent = [t.at for t in self.turns if any(m in photos for m in t.media)]
        return {"when": _on(max(talked)), "photos": len(photos) if photos or self.complete else None,
                "photos_when": _on(max(sent)) if sent else None}

    def items(self, since: float = 0, by_staff: bool = False) -> Set[str]:
        """What that job was about (services.json keys): what they named - else what staff did. `by_staff`: only that."""
        for who in (STAFF,) if by_staff else (CUSTOMER, STAFF):
            named = {key for t in self.latest() if t.who == who and t.at >= since for key in _named(t.text)}
            if named:
                return named
        return set()

    def talked_about(self, text: str) -> bool:
        """What `text` names to clean has been named in the chat before, by them or by staff."""
        named, other = _named(text), intake.other_work(text)
        before = {key for t in self.turns if t.who != BOT for key in _named(t.text)}
        return not named - before and not (other and not any(t.who != BOT and intake.other_work(t.text) for t in self.turns))

    def day_given(self) -> bool:
        """Staff have given or proposed them a day, and it's going on - not "Mañana le digo"."""
        return self.with_person() and any(t.who == STAFF and budget.staff_talks_date(t.text) and not _PROMISED_RE.search(_flat_text(t))
                                          for t in self.latest())

    def prices(self, before: bool = False) -> List[Turn]:
        """Staff's messages that read as that job's price, the latest first - `before`: as the price of the same thing
        the time before."""
        job = self.before_it() if before else self.latest()
        return [t for t in reversed(job) if t.who == STAFF and len(t.text) <= 600 and budget.read_price_locally(t.text)]

    def told(self, text: str) -> bool:
        """We've sent them this text for that job (the client's message about the method, also by hand)."""
        opening = _flat(text)[:60]
        return any(opening in _flat(t.text) for t in self.latest() if t.who != CUSTOMER)

    def asked(self) -> str:
        """What we asked them last, for their message to be read as the answer to it."""
        return _asked_in(self.last_ours())

    def owes_photo(self) -> bool:
        """We asked them for a photo, and none has come since."""
        return _waiting_for_photo(self)

    def photo_just_asked(self) -> bool:
        """Staff asked them for a photo in the last thing they told them."""
        return self.with_person() and any(t.who == STAFF and _ASKED_PHOTO_RE.search(_flat_text(t)) for t in self.last_ours())

    def quoted(self, message: dict) -> Optional[Turn]:
        """The message they're answering, when they quote it - WhatsApp says which one, if it's recent."""
        ref = (message.get("context") or {}).get("id")
        return next((t for t in self.turns if t.id == ref), None) if ref else None


def _flat(text: str) -> str:
    return " ".join(re.findall(r"\w+", plain(text)))


def _flat_text(turn: Turn) -> str:
    """Its words, for the rules below - not a link's ("...?igsh=" isn't a question)."""
    return plain(re.sub(r"https?://\S+", " ", turn.text))


def _named(text: str) -> Set[str]:
    """What it names to clean - not where the bedbugs are ("chinches en el colchón")."""
    return set(services.detect_services(text)) - set(services.pest_places(text))


def _goes_with(job: List[Turn], before: List[Turn]) -> bool:
    """`job` is about what they'd talked about `before`: it names nothing else to clean."""
    now, then = ({key for t in turns for key in _named(t.text)} for turns in (job, before))
    return now <= then or not then


def _asks_for_nothing_named(text: str) -> bool:
    """A quote, an appointment or information, with nothing of what it's for (intake.Opening)."""
    opening = intake.opening_from_words(text, budget.asks_for_date)
    return opening.starts or opening.maybe


def _photos(turns: List[Turn]) -> List[dict]:
    return [m for t in turns if t.who == CUSTOMER for m in t.media if m["kind"] in ("image", "video")]


def _on(at: float) -> str:
    day = spain_day(at)
    return "hoy" if day == spain_day(time.time()) else f"el {day}"


def _says_something(turn: Turn) -> bool:
    return bool(any(m["kind"] in ("image", "video") for m in turn.media) or services.detect_services(turn.text)
                or (turn.who == STAFF and budget.read_price_locally(turn.text)))


# ---- writing it down, on the numbers that have no history ---------------------------------------

def content(message: dict) -> Tuple[str, List[dict]]:
    """What a WhatsApp message says and brings: (text, [{"kind", "id", "mime_type", "name"}])."""
    kind = message.get("type") or "text"
    part = message.get(kind) or {}
    if kind == "text":
        return (part.get("body") or "").strip(), []
    if kind == "location":
        return ", ".join(filter(None, [part.get("name"), part.get("address")])), [{"kind": kind}]
    if kind not in ("image", "video", "audio", "document"):
        return "", []
    caption, name = (part.get("caption") or "").strip(), (part.get("filename") or "").strip()
    return "" if caption == name else caption, [{"kind": kind, "id": part.get("id"), "mime_type": part.get("mime_type"),
                                                 **({"name": name} if name else {})}]


def note(channel: Channel, phone: str, who: str, message: dict) -> None:
    """Write down a message of the customer's or staff's on a 360dialog number - the number in Odoo
    keeps its chats there."""
    if channel.provider == "odoo":
        return
    text, media = content(message)
    if text or media:
        store.log_message(phone, message.get("id"), _at(message), who, text[:2000], [{**m, "channel": channel.id} for m in media])


def note_reply(channel: Channel, phone: str, body: str, message_id: Optional[str]) -> None:
    """... and one the bot sent."""
    if channel.provider != "odoo":
        store.log_message(phone, message_id, time.time(), BOT, body[:2000], [], received=False)


def _at(message: dict) -> float:
    try:
        return float(message["timestamp"])
    except (KeyError, TypeError, ValueError):
        return time.time()


# ---- reading it back ------------------------------------------------------------------------------

async def read(channel: Channel, conversation: Conversation, message: dict) -> Optional[Chat]:
    """The customer's chat before `message`. None when it can't be known now (the number is in Odoo
    and Odoo doesn't answer)."""
    turns = [Turn(**row) for row in store.logged_messages(conversation.phone, message.get("id"), _LIMIT)]
    in_odoo = channel.provider == "odoo"
    if odoo.is_configured():
        try:
            turns += await asyncio.wait_for(_in_odoo(conversation.phone, message), _READ_SECONDS)
        except (odoo.OdooError, asyncio.TimeoutError) as exc:
            logger.warning("[%s] earlier chat of %s not read from Odoo (%s)", channel.id, conversation.phone,
                           exc if str(exc) else type(exc).__name__)
            if in_odoo:
                return None
    said = conversation.staff_last or {}
    if said.get("at") and not any(t.who == STAFF for t in turns):  # from before messages were written down
        kind = said.get("type") or "text"
        turns.append(Turn(said["at"], STAFF, said.get("text") or "", [] if kind == "text" else [{"kind": kind}]))
    turns.sort(key=lambda t: t.at)
    return Chat(turns[-_LIMIT:], complete=in_odoo)


async def _in_odoo(phone: str, message: dict) -> List[Turn]:
    """Their WhatsApp chat in the client's Odoo. Who wrote each message: the chat's own contact is
    the customer; of the rest, the ones the bot posted are known (store.is_own), the others are staff's."""
    chats = await odoo.search_read("discuss.channel", [["channel_type", "=", "whatsapp"],
                                                       ["whatsapp_number", "=", odoo_channel.digits(phone)]],
                                   ["id", "whatsapp_partner_id"], limit=5, order="id desc")
    contact = {c["id"]: c["whatsapp_partner_id"][0] for c in chats if c.get("whatsapp_partner_id")}
    if not contact:
        return []
    domain = [["model", "=", "discuss.channel"], ["res_id", "in", list(contact)],
              ["message_type", "in", ["whatsapp_message", "comment"]]]
    if message.get("mail"):  # what they wrote after it is handled after it
        domain.append(["id", "<", message["mail"]])
    rows = await odoo.search_read("mail.message", domain, ["id", "body", "author_id", "attachment_ids", "create_date", "res_id"],
                                  limit=_LIMIT, order="id desc")
    files = await odoo_channel.files([a for row in rows for a in row.get("attachment_ids") or []])
    turns = []
    for row in reversed(rows):  # oldest first: Odoo gives the time to the second, not enough to tell two in a row apart
        ref, author = f"mail:{row['id']}", (row.get("author_id") or [None])[0]
        who = CUSTOMER if author == contact.get(row["res_id"]) else BOT if store.is_own(ref) else STAFF
        media = [odoo_channel.media_of(a, files) for a in row.get("attachment_ids") or []]
        text = odoo_channel.text_of(row.get("body"))
        if text or media:
            turns.append(Turn(odoo_channel.utc(row.get("create_date")) or time.time(), who, text, media, ref))
    return turns


# ---- in words, for the AI and for staff ---------------------------------------------------------------

_DAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MEDIA_NAMES = {"image": ("foto", "fotos"), "video": ("vídeo", "vídeos"), "audio": ("audio", "audios"),
                "document": ("documento", "documentos"), "location": ("ubicación", "ubicaciones")}
# phone numbers, accounts and e-mail addresses: the AI doesn't need them to tell what they want
_PRIVATE_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|\b(?:[A-Z]{2})?\+?\d(?:[ .-]?\d){8,}\b")


def _today() -> str:
    now = datetime.now(_MADRID)
    return f"{_DAYS[now.weekday()]}, {spain_day(now.timestamp())} de {now.year}"


def in_words(turn: Turn, private: bool = True) -> str:
    """"[2 fotos] Este es el sofá" - for the AI (`private`), without phone numbers or addresses to write to."""
    kinds = [m["kind"] for m in turn.media]
    parts = [f"[{_MEDIA_NAMES[k][0] if kinds.count(k) == 1 else f'{kinds.count(k)} {_MEDIA_NAMES[k][1]}'}]"
             for k in dict.fromkeys(kinds) if k in _MEDIA_NAMES]
    text = " ".join(turn.text.split())
    limit = _LINE_CHARS[turn.who]
    text = text[:limit] + ("…" if len(text) > limit else "")
    return " ".join(parts + [_PRIVATE_RE.sub("[dato]", text) if private else text]).strip()


def transcript(turns: List[Turn], day=spain_day) -> str:
    """The conversation, a message a line, the latest last; `day` writes the day each was said ("8 de septiembre")."""
    names, lines, size = {CUSTOMER: "Cliente", STAFF: "Nosotros", BOT: "Bot"}, [], 0
    for turn in reversed(turns):
        line = f"[{day(turn.at)}, {datetime.fromtimestamp(turn.at, _MADRID):%H:%M}] {names[turn.who]}: {in_words(turn)}"
        size += len(line)
        if size > _TRANSCRIPT_CHARS:
            break
        lines.append(line)
    return "\n".join(reversed(lines)) or "(no la tenemos)"


# ---- what their message wants, given it --------------------------------------------------------------

# they want done what we talked about and have no day yet: the date step
DATE = "fecha"
# a quote left half-way because something of theirs was missing: what they told and sent before counts
QUOTE = "presupuesto"
# anything else about what they have going on with us - the price they were given or wait for, an
# appointment, their job, a complaint: only the person dealing with it can answer
PERSON = "atencion"
NEW = "nuevo"  # something else to clean
INFO = "informacion"  # a question anyone could ask: the FAQ's
GREETING = "saludo"  # who they are, or what it's about - what they want comes next
COURTESY = "cortesia"  # a thanks, an "ok": nothing to answer
_WANTS = (DATE, QUOTE, PERSON, NEW, INFO, GREETING, COURTESY)


@dataclass
class Reading:
    wants: str
    when: Optional[str] = None  # when they want it done, in their words
    # they'll think about it or send later what we asked for (budget.POSTPONED), or won't do it (REJECTED) - with PERSON,
    # an appointment they had, called off; ACCEPTED, with PERSON: a yes to a day of ours, or what we asked for to settle it
    decision: Optional[str] = None
    owed: Optional[bool] = None  # they were waiting for something of ours before this message - None: not read by the AI


_DECISIONS = {"lo_pensara": budget.POSTPONED, "no_lo_hara": budget.REJECTED, "confirma": budget.ACCEPTED}


async def understand(chat: Chat, message: dict, request: Optional[dict] = None) -> Reading:
    """What a message wants, read with the conversation before it - and the customer's last request
    in the bot, if there's one. A photo by itself says nothing the AI could read: what we were waiting for tells."""
    text, media = content(message)
    if text and ai_match.is_configured():
        quoted = chat.quoted(message)
        try:
            read_ = await ai_match.ai_read_in_chat(in_words(Turn(time.time(), CUSTOMER, text, media)),
                                                   transcript(chat.turns), _today(), _record(request),
                                                   in_words(quoted) if quoted else "")
        except ai_match.Unavailable:
            read_ = None
        if read_ and read_.get("quiere") in _WANTS:
            when, decision = read_.get("cuando"), read_.get("decide")
            owed = read_.get("pendiente")
            wants = read_["quiere"]
            locally = _understand_locally(chat, text, media).wants if is_acknowledgement(text) else None
            if wants == COURTESY and locally == DATE:
                wants = DATE  # "Vale, perfecto" to the price: a yes
            elif wants == DATE and budget.thanks_for_price(text, any(budget.asks_something(t.text) for t in chat.last_ours())):
                wants = COURTESY  # "Vale, perfecto, gracias" to the price: thanks, not a yes - nothing asked (budget.thanks_for_price)
            elif wants == PERSON and locally == COURTESY and not decision and "gracias" in plain(text):
                # a thanks for what we told them is for nobody to answer: the AI took it as staff's one time in four after
                # "...en un momento le indicamos." - and "Gracias" got "De acuerdo, lo tendremos en cuenta."
                wants = COURTESY
            return _possible(chat, text, Reading(wants, when.strip()[:120] if isinstance(when, str) and when.strip() else None,
                                                 _DECISIONS.get(decision) if isinstance(decision, str) else None,
                                                 owed if isinstance(owed, bool) else None))
    return _possible(chat, text, _understand_locally(chat, text, media))


def _possible(chat: Chat, text: str, read_: Reading) -> Reading:
    """Something new is something they name: "Necesito un presupuesto" is the one they talked about. And a quote
    left half-way needs one to go on from: not when they have the price, nor when that conversation isn't here
    ("hace un año me hicisteis un tratamiento", from another phone)."""
    if read_.wants == NEW and chat.opened() and intake.asks_for_quote(text) and intake.asks_to_start(text):
        read_.wants = QUOTE if half_way(chat) else PERSON
    if read_.wants == QUOTE and (chat.prices() or not chat.turns):
        read_.wants = PERSON
    if read_.decision == budget.ACCEPTED and read_.wants != PERSON:
        read_.decision = None  # "Sí, adelante" with the price: the date step
    return read_


def _record(request: Optional[dict]) -> str:
    """The customer's last request in the bot, for the AI."""
    if not request:
        return ""
    items = "; ".join(f"{b['label']}: {b['summary']}" if b.get("summary") else b["label"] for b in request["services"])
    state = {"price_sent": "precio mandado", "accepted": "precio aceptado", "postponed": "se lo está pensando",
             "rejected": "dijo que no"}.get(request.get("status"), "aún sin precio")
    price = budget.price_label(request)
    return f"{items or 'lo que hablaron en el chat'} ({request['created_at'][:10]}; {state}{f', {price}' if price else ''})"


_ASKED_PHOTO_RE = re.compile(r"\b(?:foto|fotos|fotografia|imagen)\b")


def _waiting_for_photo(chat: Chat) -> bool:
    """We asked for a photo and none has come since."""
    for turn in reversed(chat.latest()):
        if turn.who == CUSTOMER and any(m["kind"] in ("image", "video") for m in turn.media):
            return False
        if turn.who != CUSTOMER and _ASKED_PHOTO_RE.search(_flat_text(turn)):
            return True
    return False


# asking for it to be done, with a day: "¿Mañana podrías limpiar el sofá?", "¿Lo hacéis el jueves?", "¿Podría ser el viernes?" -
# not done: "El jueves limpiasteis el sofá y..."
_DO_IT_RE = re.compile(r"\b(?:(?:limpi|lav|recog)(?!aste|aron|ad[oa]|iste|ieron|ido)\w*|(?:hac|har|veni|vendr)\w*|"
                       r"pas(?:ar|ais|an|arian|ariais)\b|pod\w+ ser\b)")
# a day of ours they have to say yes to: "Lunes por la mañana se podría hacer", "¿Le viene bien el jueves?", "Me confirma",
# "Si desea que le guardemos la cita, nos pasa la dirección" - not "Le esperamos el jueves", "Agendado, si puede pago en efectivo"
_PROPOSES_RE = re.compile(r"\?|\b(?:podr\w+|pueden? (?:ser|hacer|hacerse|recoger|ir|venir|pasar)|(?:le|les|te|os) (?:viene|va|parece)|"
                          r"(?:me|nos) (?:confirm\w+|pas[ae]|indi(?:ca|que)|mand[ae]|envi[ae]|d[ai]|dice|diga|coment[ae])|confirme(?:me|nos)?|"
                          r"si (?:(?:lo|la|le|les|te|os) )?(?:dese\w+|quier\w+|interesa))\b")
# staff's answer is still to come: "Le digo en un momento", "Ahora le hago presupuesto", "Mañana se le está enviando su
# presupuesto" - not "Le confirmo la recogida" nor "Le hago un recibo"
_PROMISED_RE = re.compile(
    r"\b(?:(?:le|les|te|os|se (?:lo|la|los|las|le|les))\s+(?:digo|dire|diremos|decimos|aviso|avisare|avisamos|avisaremos|"
    r"pas(?:o|amos)(?! a\b)|mando|mandamos|envio|enviamos|llamo|llamamos|respondo|contesto|comento|indico|voy diciendo|"
    r"(?:hago|hacemos|preparo|preparamos) (?:(?:el|un|su|la|una) )?(?:presupuesto|propuesta)|"
    r"confirm(?:o|amos|are|aremos)(?! (?:la|el|los|las|su|que|para)\b))|"
    r"(?:ahora|enseguida|luego|momento|rato)[^.?!\n]{0,15} se (?:lo|la|los|las) (?:hago|hacemos|preparo)|"
    r"se (?:le|les|te|os) (?:pasa|envia|manda|dice|avisa|(?:esta|estara) (?:enviando|mandando|pasando|haciendo el presupuesto)|"
    r"enviara|mandara|pasara|dira|avisara|confirmara|llamara))\b")
# staff ask whether they go ahead: "¿Le parece bien?", "¿Quiere que se lo agende?" - not "¿Es de piel?"
_GO_AHEAD_RE = re.compile(r"\b(?:(?:le|les|te|os) (?:parece|interesa|viene|va|encaja)|quiere\w*|desea\w*|agend\w+|reserv\w+|lo hacemos)\b")
# "El día y la hora nos vienen bien", "Sin problema", "Les esperamos", "Te confirmo para el martes": a yes to a day of ours
# - "No me va bien el sábado" isn't
_AGREES_RE = re.compile(r"(?<!\bno )(?<!\btampoco )\b(?:(?:me|nos) (?:viene|vienen|va|van|parece) (?:muy )?bien|sin (?:ningun )?problema|"
                        r"ahi (?:estare|estaremos)|nos vemos|(?:os|les|los|te|le) esper(?:o|amos|are|aremos)|confirm(?:o|amos|ado|ada))\b")
_QUESTIONS_RE = re.compile(r"[^.!?\n]*\?")
# ... with a price, a yes to it: "Os confirmamos que estamos interesados en el servicio"
_INTERESTED_RE = re.compile(r"(?<!no )\b(?:estoy|estamos|estaria|estariamos) (?:muy )?interesad[oa]s?\b")
# "¿Cuándo me entregan la alfombra?", "¿Cuándo vendrá la alfombra?", "cuándo pasarían a recogerla": about what they have with us
_THEIR_JOB_RE = re.compile(r"\bcuando\b[^.?!\n]{0,40}\b(?:(?P<pickup>rec(?:og|oj)\w*)|(?:entreg|devuelv|devolv|devoluc|traer|traig|traen|llegar?)\w*|"
                           r"(?:viene|vienen|vendra|vendran) (?:la|las|mi|mis|nuestras?) alfombras?|est(?:a|an|ara|aran) list[oa]s?)")
# ... asked: "¿Cuándo...?", "Quisiera saber cuándo..." - not "Cuando recojan la alfombra os pago"
_SAY_WHEN_RE = re.compile(r"\b(?:sab\w+|dec\w+|dic\w+|dig\w+|avis\w+|confirm\w+|pregunt\w+|indic\w+)\b[^.?!\n]{0,20}\bcuando\b")
# something to clean asked for, not only named ("Siguen mojados los sillones"): "También la alfombra", "Quería limpiar un colchón"
_ASKS_FOR_RE = re.compile(r"\b(?:quier\w+|quer(?:ia|emos|iamos|riamos)|quisier\w+|necesit\w+|(?:me|nos) gustaria|tambien|tb|ademas|aparte|"
                          r"otr[oa]s?|limpiar\w*|lavar\w*|se me olvid\w+|tengo (?:un|una|unos|unas|dos|tres|cuatro|\d+))\b")
# "Hasta el viernes", "Gracias, nos vemos allí a las 10", "Les esperamos mañana"
_THEN = (r"(?: (?:el|la|este|esta|alli|ahi|aqui|hoy|manana|luego|pronto|entonces|lunes|martes|miercoles|jueves|viernes|sabado|domingo|"
         r"dia|semana|proxim[oa]|que viene|por la|tarde|(?:a|sobre) las?|y media|\d{1,2}(?:[:.]\d{2})?h?))")
_SEE_YOU_RE = re.compile(rf"\b(?:hasta{_THEN}+|(?:nos vemos|(?:os|les|los|te|le) esper(?:o|amos|are|aremos)){_THEN}*)\W*$")
# a short message that only closes has one of these: "Genial, gracias por las instrucciones", "Vale, no pasa nada"...
_COURTESY_RE = re.compile(r"\b(?:ok|okis?|vale|gracias?|perfect[oa]|genial|estupendo|fenomenal|acuerdo|entendido|"
                          r"igualmente|de nada|sin (?:ningun )?problema|no (?:hay problema|pasa nada|te preocupes|se preocupe)|"
                          r"(?:os|les|los) esper(?:o|amos))\b")
_THANKS_FOR_RE = re.compile(r"\bgracias por [^.,;!?\n]+")  # "Gracias por tu rápida respuesta"
# ... and none of these: "Gracias, me pasa la factura cuando pueda", "Vale, espero su respuesta", "Ok, pero eran 150 €"
_WANTS_OF_US_RE = re.compile(r"\b(?:cuando|cuant[oa]s?|que (?:dia|hora)|donde|como|quier\w+|quer(?:ia|emos|iamos|ria|riamos)|quisier\w+|"
                             r"necesit\w+|gustaria|pued\w+|pod(?:eis|emos|ria\w*)|avis\w+|dig\w+|dime|dec\w+|mand\w+|envi\w+|"
                             r"pas(?:a|e|as|ais|ame|eme|en)(?! nada)|contest\w+|respon\w+|respuesta|llam\w+|noticias|presupuesto|precio|"
                             r"factura|informacion|esperando|a la espera|pendiente|pero)\b")
# staff ask for what settles an appointment: "Me pasa la dirección por favor y lo agendamos"
_ASKED_ADDRESS_RE = re.compile(r"\b(?:direccion|ubicacion|nombre completo|su nombre|telefono)\b")
# something of theirs we'd asked for, as staff put it too: "Tendrá foto por favor", "En q ciudad esta"
_ASKED_THEM_RE = re.compile(r"\?|\b(?:fotos?|ciudad|donde esta|de donde|medidas?|metros|tamano|material)\b")


_ASKS_PLACE_RE = re.compile(r"\b(?:ciudad|pueblo|localidad|de donde|donde (?:esta|estan|se encuentra|seria|vive|es))\b")  # "En q ciudad esta"


def _asked_in(ours: List[Turn]) -> str:
    """What messages of ours asked. Where they are, in the words the intake's rules know the question by."""
    said = "\n".join(t.text for t in ours if t.text)
    return f"{said}\n{intake.CITY_QUESTION}" if _ASKS_PLACE_RE.search(plain(said)) else said


def _gives_day(ours: List[Turn]) -> bool:
    """A day is settled in what we told them last: "Agendado para el martes a las 9.30" - not "¿Le viene bien el martes?"."""
    dated = next((i for i, t in enumerate(ours) if budget.staff_talks_date(t.text)), None)
    return dated is not None and not any(_PROPOSES_RE.search(_flat_text(t)) or _PROMISED_RE.search(_flat_text(t)) for t in ours[dated:])


def _closing(text: str, day_given: bool) -> bool:
    """Nothing in it waits for an answer: a thanks, a greeting, "Hasta el viernes", "Lo pienso y os digo", "En cuanto llegue le
    envío las fotos", a yes to the day we gave them (`day_given`)."""
    if intake.calls(text):
        return False
    if is_acknowledgement(text) or budget.only_says_yes(text) or intake.only_greets(text) or _says_see_you(text) or _only_courteous(text):
        return True
    answer = budget.read_answer_locally(text)
    return "?" not in text and (answer in (budget.POSTPONED, budget.REJECTED) or (day_given and answer == budget.ACCEPTED)
                                or intake.says_will_send(text))


def _says_see_you(text: str) -> bool:
    said = plain(text)
    return bool(_SEE_YOU_RE.search(said)) and "?" not in text and len(text.split()) <= 12 and not _WANTS_OF_US_RE.search(said)


def _only_courteous(text: str) -> bool:
    """"Genial, gracias por las instrucciones", "El sofá ha quedado estupendo, gracias" - not "Gracias, me pasa la factura", an
    address with a thanks, nor "Ok, lo haremos en septiembre": they ask for nothing, choose no day, and don't say yes to anything."""
    said = _THANKS_FOR_RE.sub("gracias ", plain(text))
    if not _COURTESY_RE.search(said) or "?" in text or len(text.split()) > 12 or re.search(r"\d", said):
        return False
    return not (_WANTS_OF_US_RE.search(said) or _ASKS_FOR_RE.search(said) or _INTERESTED_RE.search(said) or intake.mentions_time(text)
                or budget.asks_for_date(text) or budget.says_yes_in_words(text))


def _had_appointment(chat: Chat, days: float) -> bool:
    """A day was settled with them in the last `days`: staff gave it, or they said yes to the one staff proposed."""
    job = [t for t in chat.latest() if time.time() - t.at < days * 86400]
    for i, turn in enumerate(job):
        if turn.who == STAFF and budget.staff_talks_date(turn.text) and not budget.asks_when(turn.text) and (_gives_day([turn]) or any(
                t.who == CUSTOMER and budget.read_answer_locally(t.text) == budget.ACCEPTED for t in job[i + 1:])):
            return True
    return False


def half_way(chat: Chat) -> bool:
    """Their quote stopped at something we still needed of them: no price given - nor a voice note, a photo
    or a file of staff's it may be in - and they owe us the photo, or an answer to what we asked last; or only the
    bot had it - or nobody, and it's something the bot asks about. Not once they've sent it: "Tenía pendiente de
    recibir el presupuesto" is staff's."""
    by_hand = [t for t in chat.latest() if t.who == STAFF]
    if not chat.turns or chat.prices() or any(m["kind"] in ("audio", "document", "image") for t in by_hand for m in t.media):
        return False
    if not any(t.who != CUSTOMER for t in chat.latest()):
        return bool(chat.items())  # not "Acabamos de hablar por teléfono, le mando las medidas de los toldos"
    if not by_hand or _waiting_for_photo(chat):
        return True
    ours = chat.last_ours()
    return (not chat.unanswered() and any(_ASKED_THEM_RE.search(_flat_text(t)) for t in ours)
            and not any(budget.staff_talks_date(t.text) for t in ours))


def _understand_locally(chat: Chat, text: str, media: List[dict]) -> Reading:
    """Without the AI: what's said outright. What isn't goes to the person dealing with them."""
    priced, ours, said = chat.prices(), chat.last_ours(), plain(text)
    if not text:
        # one more, once they've sent some and staff are asking them about those, is for staff
        by_hand = any(t.who == STAFF for t in chat.latest())
        if any(m["kind"] in ("image", "video") for m in media) and half_way(chat) \
                and (not by_hand or _waiting_for_photo(chat) or not _photos(chat.latest())):
            return Reading(QUOTE)
        return Reading(PERSON if chat.with_person() else NEW)
    to_staff = bool(ours) and ours[-1].who == STAFF
    answer, wants_date, wants_quote = budget.read_answer_locally(text), budget.asks_for_date(text), intake.asks_for_quote(text)
    when = text.strip()[:120] if intake.mentions_time(text) else None
    if intake.calls(text):  # "???": someone has to answer them
        return Reading(PERSON)
    if answer in (budget.POSTPONED, budget.REJECTED):
        # "No va a haber nadie en casa el viernes, lo dejo": the appointment they had, called off - staff have to know
        if _had_appointment(chat, 30 if when else settings.odoo_staff_chat_days):
            return Reading(PERSON, decision=None if "?" in text else answer)
        return Reading(COURTESY, decision=answer)
    # said outright: not in a long message ("Me parece bien el presupuesto, pero...") nor "¿Confirmamos lo de mañana?"
    outright = len(text.split()) <= _OUTRIGHT_WORDS
    agrees = answer == budget.ACCEPTED or bool(_AGREES_RE.search(_QUESTIONS_RE.sub(" ", said)))
    if agrees and to_staff and not wants_date and any(budget.staff_talks_date(t.text) for t in ours):
        # "Me parece bien el lunes", "Ok" to a day staff propose: they have to know. To "Le esperamos el jueves", nothing
        if "?" not in text and _gives_day(ours) and len(text.split()) <= 12:
            return Reading(COURTESY)
        return Reading(PERSON, decision=budget.ACCEPTED if outright and "?" not in text else None)
    if _says_see_you(text):
        return Reading(COURTESY)
    if not media and "?" not in text and half_way(chat) and (
            intake.says_will_send(text) or (chat.photo_just_asked() and intake.says_later(text))):
        return Reading(COURTESY, decision=budget.POSTPONED)
    if to_staff and "?" not in text and re.search(r"\d", text) and any(_ASKED_ADDRESS_RE.search(_flat_text(t)) for t in ours):
        return Reading(PERSON, decision=budget.ACCEPTED)  # "Me pasa la dirección y lo agendamos" - "Calle de la Rosa 5"
    if is_acknowledgement(text):
        if answer != budget.ACCEPTED or not to_staff or _ASKED_PHOTO_RE.search(_flat_text(ours[-1])):
            return Reading(COURTESY)  # "¿Me manda una foto?" - "Vale"
        last = _flat_text(ours[-1])
        asks_else = "?" in last and not budget.read_price_locally(ours[-1].text) and not _GO_AHEAD_RE.search(last)
        if any(budget.read_price_locally(t.text) for t in ours) and not asks_else:
            return Reading(DATE)  # "Serían 90 €" + "¿Le parece bien?" - "Sí"
        return Reading(PERSON if "?" in last else COURTESY)
    if _only_courteous(text) and not (to_staff and any("?" in _flat_text(t) for t in ours)) \
            and not (half_way(chat) and _tells_something(chat, text)):
        return Reading(COURTESY)  # "Vale, gracias por tu rápida respuesta"
    asks_when = "?" in text or "cuándo" in text.lower() or bool(_SAY_WHEN_RE.search(said))
    about_theirs = _THEIR_JOB_RE.search(said) if asks_when and (priced or chat.photos() or chat.with_person()) else None
    if about_theirs:  # "¿Cuándo pasarían a recoger la alfombra?" - "¿Cuándo me la entregan?"
        return Reading(DATE if about_theirs.group("pickup") and not chat.day_given() else PERSON, when)
    if not chat.talked_about(text) and not returning.refers_back(text) and (
            media or wants_quote or "?" in text or _ASKS_FOR_RE.search(said) or not chat.with_person() or chat.unanswered_photos()):
        return Reading(NEW)
    if wants_date or (outright and when and not wants_quote and _DO_IT_RE.search(said) and (priced or chat.photos())):
        return Reading(PERSON if chat.day_given() else DATE, when)  # "¿A qué hora venís mañana?": the day staff gave
    says_yes = outright and (budget.says_yes_in_words(text) or (bool(priced) and (agrees or bool(_INTERESTED_RE.search(said)))))
    if says_yes and not half_way(chat):
        if chat.day_given() and not wants_quote:  # the one staff proposed - not "Aceptamos el presupuesto"
            return Reading(PERSON, decision=None if "?" in text else budget.ACCEPTED)
        return Reading(DATE, when)
    if wants_quote or intake.asks_to_start(text) or says_yes:
        if half_way(chat):
            return Reading(QUOTE)
        return Reading(PERSON if chat.opened() else NEW)  # "Vi su anuncio...", from one nobody has talked to
    entry, _ = find_entry(text)
    if entry is not None and (matches_both_ways(text, entry) or ("?" in text and fits(text, entry))):
        return Reading(INFO)
    return Reading(QUOTE if half_way(chat) and _tells_something(chat, text) else PERSON)


def _tells_something(chat: Chat, text: str) -> bool:
    """It gives what the quote needs - what to clean, a detail of it, where they are - as the answer to what we asked."""
    reader = _reader(chat.latest())
    said = intake.read_locally(text, reader)
    intake.read_town_answer(reader, text, said)
    return bool(intake.apply_extraction(reader, said))


# ---- what they told us and what staff quoted them ---------------------------------------------------------

async def facts(chat: Chat) -> Extraction:
    """What they told us about that job before: what to clean, its details and where they are - in
    their own words, as if they'd said it now. What they didn't say of it then, as they'd told it the time before."""
    found, before = await asyncio.gather(_facts_of(chat.latest()), _facts_of(chat.before_it()))
    for key in chat.items():  # named only by staff ("El sofá serían 90 €"), or missed
        found.services.setdefault(key, {})
    if not (found.city or found.postal_code):
        found = replace(found, city=before.city, province=before.province, postal_code=before.postal_code,
                        in_main_city=before.in_main_city, area=found.area or before.area)
    for key in list(found.services or before.services):  # of what it's about now - not the rug they also had cleaned then
        found.services[key] = {**before.services.get(key, {}), **found.services.get(key, {})}
        if key in before.notes:
            found.notes.setdefault(key, before.notes[key])
        if key in before.pieces:
            found.pieces.setdefault(key, before.pieces[key])
        unknown = [name for name in found.unknown.get(key, []) + before.unknown.get(key, []) if name not in found.services[key]]
        if unknown:
            found.unknown[key] = list(dict.fromkeys(unknown))
    return found


async def _facts_of(job: List[Turn]) -> Extraction:
    found = _facts_locally(job)
    unknown = found.unknown  # "No lo sé" to what we asked: not asked again
    if ai_match.is_configured() and any(t.who == CUSTOMER and t.text for t in job):
        parsed = await ai_match.ai_extract_chat(transcript(job))
        if parsed is not None:  # what's said in it: "¿Es en Vigo?" - "Sí" too
            in_city, found = found.in_main_city, intake.extraction_from_ai(parsed, "\n".join(t.text for t in job))
            found.in_main_city = in_city
    no_photo = found.no_photo or any(t.who == CUSTOMER and intake.says_no_photo(t.text) for t in job)
    return Extraction(city=found.city, province=found.province, postal_code=found.postal_code, in_main_city=found.in_main_city,
                      area=found.area, services=found.services, notes=found.notes, vague=found.vague, pieces=found.pieces,
                      several=found.several, no_photo=no_photo,
                      unknown={key: list(dict.fromkeys(unknown.get(key, []) + found.unknown.get(key, []))) for key in {*unknown, *found.unknown}})


def _facts_locally(job: List[Turn]) -> Extraction:
    """What the local rules read in their messages (_reader) - not what else they said of the item:
    without the AI that's whole messages, and staff have them in the chat."""
    reader = _reader(job)
    return Extraction(city=reader.city, province=reader.province_hint, postal_code=reader.postal_code,
                      in_main_city=reader.in_main_city, area=reader.address,
                      services={b.service: dict(b.values) for b in reader.services},
                      pieces={b.service: b.pieces for b in reader.services if len(b.pieces) > 1},
                      several=[b.service for b in reader.services if b.several],
                      unknown={b.service: list(b.unknown) for b in reader.services if b.unknown})


def _reader(job: List[Turn]) -> Conversation:
    """Their messages read one after the other by the local rules, as an intake would."""
    reader = Conversation(phone="")
    reader.stage = "collecting"
    asking: List[Turn] = []  # what we said since they last wrote: "En qué ciudad está" + "Tendrá foto"
    for i, turn in enumerate(job):
        if turn.who != CUSTOMER:
            asking = asking + [turn] if i and job[i - 1].who != CUSTOMER else [turn]
            reader.last_asked = _asked_in(asking)  # "¿Usted se encuentra en la ciudad o en algún pueblo?" - "En la ciudad"
            reader.last_asked_details = intake.details_asked(reader, reader.last_asked)  # "De qué material es" - "No lo sé"
        elif turn.text:
            said = intake.read_locally(turn.text, reader)
            intake.read_town_answer(reader, turn.text, said)
            answered = intake.apply_extraction(reader, said)
            if intake.says_dont_know(turn.text):
                intake.mark_unknown(reader, turn.text, answered)
    return reader


async def price(chat: Chat, request: dict) -> Tuple[Optional[dict], Optional[Turn]]:
    """The last price staff wrote them for that job - or for the same thing the time before - (app/budget.py
    read_price) and the message that gave it - (None, None) when none did where it can be read (a voice note, a PDF)."""
    for turn in (chat.prices() or chat.prices(before=True))[:3]:
        found = await budget.read_price(turn.text, request)
        if found:
            return found, turn
    return None, None
