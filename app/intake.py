"""Greeting + "name an item with no specific question" intake flow (client feedback)."""

import re
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from app.faq import normalize_text as _normalize

_MADRID = ZoneInfo("Europe/Madrid")

# if any of these stems appear, it's a specific question (price/duration/
# guarantee/method/...) and should get a real FAQ answer, not intake - even
# without a "?". Not inverted (listing "generic" words instead): an
# unrecognized word (e.g. a city name) must never disqualify intake, only a
# recognized specific-question word should.
_DIMENSION_STEMS = frozenset({
    "prec", "pres", "cues", "cost", "cuan", "tari", "pag", "fact", "iva",
    "meto", "proc", "func", "util", "prod", "gara", "segu", "conf",
    "tiem", "dur", "tard", "demo", "manc", "olor", "cit", "rese", "canc",
    "hora", "domi",
})


def looks_like_order_intent(text: str) -> bool:
    """True if `text` names something to clean with no specific question
    dimension attached. Only meaningful alongside detect_items()."""
    if "?" in text:
        return False
    stems = set(_normalize(text).split())
    return not (stems & _DIMENSION_STEMS)


def spain_salutation() -> str:
    """Buenos días / Buenas tardes / Buenas noches by Spain's local clock."""
    hour = datetime.now(_MADRID).hour
    if 6 <= hour < 14:
        return "Buenos días"
    if 14 <= hour < 21:
        return "Buenas tardes"
    return "Buenas noches"


def build_greeting() -> str:
    return (
        f"¡Hola! {spain_salutation()} 😊 ¿Qué desea lavar? "
        f"¿En qué ciudad se encuentra?"
    )


# (key, regex, topic for memory/routing, follow-up question to ask).
# sillon/sillones (armchairs, part of the sofa service) must stay distinct
# from bare sillas (dining chairs), which gets a different follow-up (count).
_ITEMS = [
    ("sofa", re.compile(r"\bsof[aá]s?\b"), "sofas",
     "¿nos podría mandar una foto del sofá, donde se vean bien las dimensiones y el nivel de suciedad?"),
    ("sillon", re.compile(r"\bsill[oó]n(es)?\b"), "sofas",
     "¿nos podría mandar una foto del sillón, donde se vean bien las dimensiones y el nivel de suciedad?"),
    ("sillas", re.compile(r"\bsillas?\b"), "sofas",
     "¿nos podría mandar una foto de las sillas, indicando también cuántas son?"),
    ("colchon", re.compile(r"\bcolch[oó]n(es)?\b"), "colchones",
     "¿qué tamaño tiene el colchón (individual, matrimonio...) y cómo está de sucio?"),
    ("alfombra", re.compile(r"\balfombr\w*|moquet\w*"), "alfombras_moquetas",
     "¿nos podría mandar una foto de la alfombra/moqueta junto con sus medidas (ancho x largo)?"),
    ("chinches", re.compile(r"\bchinch\w*"), "chinches",
     "¿cuántas habitaciones o camas están afectadas por las chinches, y tiene alguna foto de las picaduras o la zona?"),
]


def detect_items(text: str) -> List[str]:
    """Which item keys (see _ITEMS) are named in `text`, in order of appearance."""
    lowered = text.lower()
    found = []
    for key, pattern, _topic, _question in _ITEMS:
        if pattern.search(lowered):
            found.append(key)
    return found


def item_topic(item_key: str) -> Optional[str]:
    for key, _pattern, topic, _question in _ITEMS:
        if key == item_key:
            return topic
    return None


def build_intake_question(item_keys: List[str]) -> str:
    """One natural message covering every named item."""
    fragments = []
    seen = set()
    for key, _pattern, _topic, question in _ITEMS:
        if key in item_keys and key not in seen:
            fragments.append(question)
            seen.add(key)

    if not fragments:
        return "¿Nos podría contar un poco más sobre lo que le gustaría limpiar?"
    # each fragment already ends in "?", so joining with a space reads as
    # separate back-to-back questions
    return "¡Perfecto! " + " ".join(fragments)


# per-contact: "we just asked for photos/details, whatever they send next fulfills that"
_awaiting_intake: dict = {}  # (channel_id, contact) -> True


def set_awaiting_intake(channel_id: str, contact: str) -> None:
    _awaiting_intake[(channel_id, contact)] = True


def is_awaiting_intake(channel_id: str, contact: str) -> bool:
    return _awaiting_intake.get((channel_id, contact), False)


def clear_awaiting_intake(channel_id: str, contact: str) -> None:
    _awaiting_intake.pop((channel_id, contact), None)


INTAKE_RECEIVED_MESSAGE = "¡Perfecto, muchas gracias! En breve le confirmamos todo."
