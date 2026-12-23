"""The reminder, the day after, to a customer who asked for a quote or for information and hasn't sent what we
asked them for. The client (2026-12-15): "a personas que solicitan información, pero luego no te mandan la
información completa: no te mandan las medidas, la foto, o simplemente clican y ya no te dicen nada más... se le
podría poner un recordatorio al día siguiente que le diga: Buenos días / Buenas tardes, quedamos a la espera de la
información solicitada para poderle brindar su presupuesto personalizado" - staff had been writing it by hand.

Who: those whose turn it is to answer what the bot asked (app/main.py _to_remind) - once per request, on the number
they wrote to.

When (due_at): the next day at about the time they last wrote. WhatsApp only delivers what a business writes in its
own words within 24 hours of the customer's last message (after that, an approved template - and the bot can't send
those through Odoo), so it goes an hour before they're over: as late as it can, for whoever said "mañana se la
mando, con luz del día" and does. Never at night: to someone who wrote late in the evening, the next day at 20:00;
early in the morning, that same evening - at a decent hour of the next day it wouldn't be delivered any more.

It doesn't say what we're waiting for, nor who we are, so what they write to it needs reading of its own: "¿Qué
información?", "Sí" (asks_which) and "¿Quién es?" (asks_who) get all of it asked again; "No, gracias" (intake.turns_down)
is the end of it (app/main.py _answers_reminder)."""

import logging
import re
import time
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, Optional
from zoneinfo import ZoneInfo

from app import store
from app.background import pause, stopping
from app.intake import part_of_day, plain, waiting_info, with_greeting
from app.services import detect_services

logger = logging.getLogger("faq-bot")

WHO_WE_ARE = "Somos SR Cleaner."  # "¿Quién es?"

_MADRID = ZoneInfo("Europe/Madrid")
_OPEN_SECONDS = 24 * 3600  # since their last message: for this long WhatsApp delivers what we write
_BEFORE_SECONDS = 3600  # reminded this long before that's over...
_AT_LEAST_SECONDS = 600  # ... or later, up to this long before: 8:00 comes then, the bot was stopped, it wasn't accepted
_FROM_HOUR, _TO_HOUR = 8, 20  # in Spain
_EVERY_SECONDS = 60
_AGAIN_SECONDS = 600  # it wasn't accepted (Odoo or 360dialog not answering): tried again after this long
_failed: Dict[str, float] = {}  # customer -> when it wasn't


def text(at: Optional[float] = None) -> str:
    """"Buenos días," and the client's line, as they wrote it - one opening with a greeting of its own ("Buenos días!, quedamos a la
    espera...") has that one, as the hour's, and one for any hour ("Buenas, quedamos...") the hour's words: not two."""
    return with_greeting(waiting_info(), part_of_day(at))


def due_at(wrote_at: float) -> float:
    """When to remind someone whose last message is from `wrote_at`."""
    wanted = datetime.fromtimestamp(wrote_at + _OPEN_SECONDS - _BEFORE_SECONDS, _MADRID)
    opens = wanted.replace(hour=_FROM_HOUR, minute=0, second=0, microsecond=0)
    closes = opens.replace(hour=_TO_HOUR)
    if wanted < opens and opens.timestamp() > wrote_at + _OPEN_SECONDS - _AT_LEAST_SECONDS:
        return (closes - timedelta(days=1)).timestamp()  # they wrote before 8:10: the evening before that's over
    return min(max(wanted, opens), closes).timestamp()


def last_chance(wrote_at: float) -> float:
    """The latest it can go to someone whose last message is from `wrote_at`."""
    return wrote_at + _OPEN_SECONDS - _AT_LEAST_SECONDS


def is_due(wrote_at: Optional[float], now: float) -> bool:
    """It's time, and WhatsApp still delivers it - not at night, if the bot was stopped when it was time."""
    return (wrote_at is not None and due_at(wrote_at) <= now <= wrote_at + _OPEN_SECONDS - _AT_LEAST_SECONDS
            and _FROM_HOUR <= datetime.fromtimestamp(now, _MADRID).hour <= _TO_HOUR)


# ---- looking for who to remind -----------------------------------------------------------------------------------

async def run(remind: Callable[[str], Awaitable[Optional[bool]]], switched_on: Callable[[], bool] = lambda: True) -> None:
    """Look every minute, for as long as the bot runs. `remind`: reminds a customer if it's their time for it - True once
    it's sent, False when it wasn't accepted, None when there's nothing to remind them of (app/main.py _remind).
    `switched_on`: whether it's on now (the admin panel) - off, nobody is looked at."""
    logger.info("Reminding customers, the next day, of what they haven't sent us")
    while not stopping():
        if switched_on():
            await look(remind)
        if not await pause(_EVERY_SECONDS):
            return


async def look(remind: Callable[[str], Awaitable[Optional[bool]]]) -> None:
    """Everyone who may be due: whoever has written within the 24 hours."""
    for phone in store.active_since(time.time() - _OPEN_SECONDS):
        if stopping():  # the bot is stopping: the rest after the restart
            return
        if time.time() - _failed.get(phone, 0) < _AGAIN_SECONDS:
            continue
        try:
            accepted = await remind(phone)
        except Exception:  # noqa: BLE001 - one customer's record mustn't leave the others without theirs
            logger.exception("the reminder to %s failed", phone)
            accepted = False
        if accepted is False:
            _failed[phone] = time.time()
        else:
            _failed.pop(phone, None)


# ---- what they write to it ------------------------------------------------------------------------------------------

# "¿Qué información?", "Perdone, ¿qué tenía que mandarle?", "No sé qué necesitan", "¿De qué presupuesto?", "¿Cuál?", "Dígame" - not
# "la foto que os mandé", "que ya la mandé" nor "hola, que quería saber si...": a question's "qué" opens it, or follows one of these
_WHICH_RE = re.compile(
    r"(?:^|[?.,;:!]|\b(?:hola|y|pero|perdon\w*|disculp\w+|si|ok|vale|pues|dig\w+|dime|deci\w+|se|saber|recuerd\w+|acuerd\w+|exactamente)\b)\W*"
    r"(?:de )?(?:que|cual(?:es)?)\b(?! (?:ya|no|si)\b)[^?]{0,25}\b(?:informacion|info|datos?|presupuesto|falt\w+|"
    r"necesit(?:a|an|as|ais|aba|aban|abas|abais)|hace falta|solicit\w+|ped\w+|pid\w+|era|habl\w+|(?:mand|envi|pas|dec)\w+|"
    r"(?:quier|quer)\w+(?: (?:ustedes|usted|saber|que \w+ \w+))?\W*$)(?:\b|$)|"
    r"^\W*(?:(?:hola|perdon\w*|disculp\w+|y|pero|si|ok|vale)\W+)*(?:(?:de )?que|cual(?:es)?|como|digame|diganme|diga|dime|decidme|"
    r"cuenteme|cuentame)\W*$")
# "¿Quién es?", "Hola, ¿quién eres?", "¿Con quién hablo?", "¿De parte de quién?" - not "¿Quién viene a limpiarlo?"
_WHO_RE = re.compile(r"\b(?:quien(?:es)? (?:es|eres|sois|son|me (?:escribe|habla))|(?:con|de parte de) quien(?: (?:hablo|estoy hablando|tengo el gusto))?)\b"
                     r"(?: (?:usted|ustedes|esto|este|vosotros|tu|por favor))*\W*$")
# made only of these: "Sí", "Sí, por favor", "Claro que sí", "Sí, sigo interesada", "Quiero el presupuesto"
_YES = frozenset("si sip claro interesa interesado interesada interesados interesadas quiero queremos".split())
_YES_WORDS = _YES | frozenset("que por favor gracias muchas hola buenos buenas buen dia dias tardes noches digame dime diga lo el la un me nos "
                              "sigo seguimos estoy estamos todavia aun presupuesto servicio pues ah vale ok bueno bien perfecto genial".split())


def _flat(said: str) -> str:
    return " ".join(plain(said).split())


def _words(said: str) -> set:
    return {re.sub(r"(\w)\1+", r"\1", word) for word in re.findall(r"[a-z]+", plain(said))}  # "siii", "nooo"


def asks_which(said: str) -> bool:
    """They ask what it is we're waiting for, or say yes, go on - naming nothing to clean: "¿Qué información me dais de las
    alfombras?" asks something else."""
    flat, words = _flat(said), _words(said)
    if len(flat.split()) > 10 or detect_services(said):
        return False
    return bool(_WHICH_RE.search(flat)) or ("?" not in said and bool(words & _YES) and words <= _YES_WORDS)


def asks_who(said: str) -> bool:
    return len(said.split()) <= 10 and bool(_WHO_RE.search(_flat(said)))
