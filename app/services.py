"""Service catalog (config/services.json): which services exist, how they're
spotted in a message, and which details are needed before each one can be quoted."""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_PATH = Path(__file__).resolve().parent.parent / "config" / "services.json"
_TYPES = {"photo", "integer", "number", "boolean", "text", "choice"}
_NUMBER_WORDS = {
    "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6,
    "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12,
}


@dataclass(frozen=True)
class Detail:
    key: str
    label: str
    type: str
    required: bool = False
    question: Optional[str] = None
    choices: Tuple[str, ...] = ()
    from_photo: bool = False  # a photo shows it reliably - read from the customer's photos when they don't say it
    short: Any = None  # how a value reads on the staff card: "{} plazas", or [if yes, if no] for a yes/no


@dataclass(frozen=True)
class AskGroup:
    details: Tuple[str, ...]
    text: Optional[str] = None  # used when every detail in the group is still missing


@dataclass(frozen=True)
class Service:
    key: str
    label: str
    patterns: Tuple["re.Pattern[str]", ...]
    faq_topic: Optional[str]
    details: Dict[str, Detail]
    ask: Tuple[AskGroup, ...]
    human_review: bool = False
    a_label: str = ""  # with its article, for replies: "un colchón" / "unas sillas"
    the_label: str = ""  # "el colchón" / "las sillas"


def _load() -> Dict[str, Service]:
    with _PATH.open(encoding="utf-8") as f:
        raw = json.load(f)

    catalog: Dict[str, Service] = {}
    for entry in raw["services"]:
        key = entry["key"]
        if key in catalog:
            raise RuntimeError(f"services.json: duplicate service key {key!r}")
        details = {}
        for detail_key, spec in entry["details"].items():
            detail = Detail(key=detail_key, label=spec["label"], type=spec["type"],
                            required=spec.get("required", False), question=spec.get("question"),
                            choices=tuple(spec.get("choices", ())), from_photo=spec.get("from_photo", False),
                            short=spec.get("short"))
            if detail.short is not None and not (
                    (detail.type == "boolean" and isinstance(detail.short, list) and len(detail.short) == 2)
                    or (detail.type != "boolean" and isinstance(detail.short, str) and "{}" in detail.short)):
                raise RuntimeError(f"services.json: {key}.{detail_key} 'short' must be "
                                   + ("[if yes, if no]" if detail.type == "boolean" else "a text with {} for the value"))
            if detail.type not in _TYPES:
                raise RuntimeError(f"services.json: {key}.{detail_key} has unknown type {detail.type!r}")
            if detail.from_photo and detail.type == "photo":
                raise RuntimeError(f"services.json: {key}.{detail_key} is the photo itself - 'from_photo' is for what it shows")
            if detail.required and not detail.question:
                raise RuntimeError(f"services.json: {key}.{detail_key} is required but has no question")
            if detail.type == "choice" and not detail.choices:
                raise RuntimeError(f"services.json: {key}.{detail_key} is a choice with no choices")
            details[detail_key] = detail

        ask = tuple(AskGroup(details=tuple(group["details"]), text=group.get("text")) for group in entry["ask"])
        asked = {d for group in ask for d in group.details}
        if asked - details.keys():
            raise RuntimeError(f"services.json: {key}.ask names unknown details {asked - details.keys()}")
        never_asked = {d.key for d in details.values() if d.required} - asked
        if never_asked:
            # the intake could never complete for this service
            raise RuntimeError(f"services.json: {key} has required details never asked: {never_asked}")

        catalog[key] = Service(
            key=key, label=entry["label"],
            patterns=tuple(re.compile(p) for p in entry["patterns"]),
            faq_topic=entry.get("faq_topic"), details=details, ask=ask,
            human_review=entry.get("human_review", False),
            a_label=entry["a_label"], the_label=entry["the_label"],
        )
    return catalog


SERVICES = _load()


def get(key: str) -> Service:
    return SERVICES[key]


def detect_services(text: str) -> List[str]:
    """Service keys named in `text`, in catalog order."""
    lowered = text.lower()
    return [s.key for s in SERVICES.values() if any(p.search(lowered) for p in s.patterns)]


def mentions(text: str) -> List[Tuple[int, str]]:
    """(position, service key) of the first mention of each service in `text`, in text order."""
    lowered = text.lower()
    found = []
    for service in SERVICES.values():
        starts = [m.start() for p in service.patterns for m in [p.search(lowered)] if m]
        if starts:
            found.append((min(starts), service.key))
    return sorted(found)


def quantity_before(text: str, service_key: str) -> Optional[int]:
    """"seis sillas", "2 colchones" -> the number right before the service word, if any."""
    lowered = text.lower()
    for pattern in SERVICES[service_key].patterns:
        match = pattern.search(lowered)
        if match:
            words = re.findall(r"\w+", lowered[:match.start()])[-2:]
            for word in reversed(words):
                if word.isdigit():
                    return int(word)
                if word in _NUMBER_WORDS:
                    return _NUMBER_WORDS[word]
    return None


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower().strip()


def clean_value(detail: Detail, value: Any) -> Any:
    """`value` converted to the detail's type, or None if it isn't a usable value."""
    if value is None or isinstance(value, (list, dict)):
        return None
    if detail.type == "integer":
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)) and value == int(value) and value > 0:
            return int(value)
        if isinstance(value, str):
            words = re.findall(r"\w+", _plain(value))  # "son seis", "6 sillas"
            digits = [int(w) for w in words if w.isdigit() and int(w) > 0]
            named = [_NUMBER_WORDS[w] for w in words if w in _NUMBER_WORDS]
            # a digit first, then a number word other than "un"/"una", usually the
            # article: "es un sofá de 3 plazas" / "es un sofá de tres plazas" -> 3
            return (digits or [n for n in named if n > 1] or named or [None])[0]
        return None
    if detail.type == "number":
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)) and value > 0:
            return value
        if isinstance(value, str):
            match = re.search(r"\d+(?:[.,]\d+)?", value)
            return float(match.group().replace(",", ".")) if match else None
        return None
    if detail.type == "boolean":
        if isinstance(value, bool):
            return value
        words = re.findall(r"\w+", _plain(str(value)))  # "no, sin chaise" -> no
        if words and words[0] in {"si", "true", "yes"}:
            return True
        if words and words[0] in {"no", "false"}:
            return False
        return None
    if detail.type in ("text", "choice"):
        text = str(value).strip()[:200]
        if not text:
            return None
        if detail.type == "choice":
            return _named_choice(detail, text) or text  # an unlisted answer is kept as said, for staff
        return text
    return None  # photos come from images, never from text


def _named_choice(detail: Detail, text: str) -> Optional[str]:
    """The one choice `text` names: "lana" in "es de lana y no tiene orines",
    "135" in "135x190"."""
    plain = _plain(text)
    named = []
    for choice in detail.choices:
        edge = r"\d" if choice.isdigit() else r"\w"
        if re.search(rf"(?<!{edge}){re.escape(_plain(choice))}(?!{edge})", plain):
            named.append(choice)
    return named[0] if len(named) == 1 else None


_NO_WORDS = {"no", "sin", "ni", "nunca", "tampoco"}
_YES_WORDS = {"si", "con", "tiene", "tienen", "hay", "lleva"}
_NOT_SUBJECT = {"tiene", "de", "del", "el", "la", "los", "las", "o", "u", "y", "un", "una", "en", "con", "sin"}


def _words(text: str) -> List[str]:
    return re.findall(r"\w+", _plain(text))


def _stem(word: str) -> str:
    """Singular, roughly: plazas -> plaza, sillones -> sillon."""
    if len(word) > 4 and word.endswith("es"):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _subject(detail: Detail) -> set:
    """What the detail is called - its label's words: "número de plazas" -> plaza."""
    return {_stem(w) for w in _words(detail.label) if w not in _NOT_SUBJECT}


def _yes_no_about(detail: Detail, text: str) -> Optional[bool]:
    """Yes/no said about the detail's subject: "sin chaise" -> False, "no tiene
    orines" -> False, "con chaise longue" -> True."""
    subject, words = _subject(detail), _words(text)
    for i, word in enumerate(words):
        if _stem(word) in subject:
            before = set(words[max(0, i - 3):i])
            if before & _NO_WORDS:
                return False
            if before & _YES_WORDS:
                return True
            return None
    return None


def stated_value(detail: Detail, text: str) -> Any:
    """A value `text` states outright for `detail`, wherever it says it: one of its
    choices ("de 135", "de lana"), yes/no about it ("sin chaise"), or a number right
    before its own word ("3 plazas", "120 m²"). None otherwise - a bare "3", a "sí"
    or free text only answers a question we asked (answer_value)."""
    if detail.type == "choice":
        return _named_choice(detail, text)
    if detail.type == "boolean":
        return _yes_no_about(detail, text)
    if detail.type in ("integer", "number"):
        subject, words = _subject(detail), _words(text)
        for i in range(1, len(words)):
            if _stem(words[i]) in subject:
                value = clean_value(detail, words[i - 1])
                if value is not None:
                    return value
    return None


def stated_values(service_key: str, text: str) -> Dict[str, Any]:
    """The required details of a service `text` states outright (stated_value)."""
    found = {}
    for detail in SERVICES[service_key].details.values():
        if detail.required:
            value = stated_value(detail, text)
            if value is not None:
                found[detail.key] = value
    return found


def answer_value(detail: Detail, text: str) -> Any:
    """What a reply to our question says for `detail`: what it states outright,
    else a bare number or sí/no, or for a text detail the reply itself. None when
    it says nothing about it - "Este mes" gives no square metres, and raw words
    are never stored as a number, yes/no or choice. For the local reader, which
    only has the words; the AI's values come typed."""
    value = stated_value(detail, text)
    if value is None and detail.type != "choice":
        value = clean_value(detail, text)
    return value


def short_value(detail: Detail, value: Any) -> Optional[str]:
    """How a value reads on the staff card - "3 plazas", "con chaise longue", "150 cm",
    "120 m²" (services.json "short"). A count of one goes without saying (None)."""
    if detail.key == "quantity" and value == 1:
        return None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if detail.type == "boolean" and isinstance(value, bool) and detail.short:
        return detail.short[0] if value else detail.short[1]
    if detail.short and detail.type != "boolean":
        fixed = detail.short.replace("{}", "").strip(" :")
        if fixed and _plain(fixed) in _plain(str(value)):  # "de color gris" already says it: not "color de color gris"
            return str(value)
        return detail.short.format(value)
    shown = ("sí" if value else "no") if isinstance(value, bool) else value  # a yes/no kept as typed stays as typed
    return f"{detail.label}: {shown}"


def summary(service_key: str, values: Dict[str, Any], from_photo: List[str]) -> str:
    """One item's details for the staff card, short: what the customer said, then what
    their photo showed - "3 plazas, sin chaise longue; de la foto: color beige, suciedad alta"."""
    service = SERVICES[service_key]
    said, seen = [], []
    for key, detail in service.details.items():  # in the catalog's order, not the order they came in
        if key in values:
            text = short_value(detail, values[key])
            if text:
                (seen if key in from_photo else said).append(text)
    if seen and not said:
        return "(de la foto): " + ", ".join(seen)
    return ", ".join(said) + (f"; de la foto: {', '.join(seen)}" if seen else "")


def _described(detail: Detail) -> str:
    kind = {"integer": "número entero", "number": "número", "boolean": "true/false",
            "text": "texto"}.get(detail.type, "uno de: " + ", ".join(detail.choices))
    return f"{detail.key} ({kind}): {detail.label}"


def catalog_for_prompt() -> str:
    """The catalog described for the AI extractor."""
    lines = []
    for service in SERVICES.values():
        details = [_described(d) for d in service.details.values() if d.type != "photo"]
        lines.append(f"- {service.key}: {service.label} — " + "; ".join(details))
    return "\n".join(lines)


def photo_catalog_for_prompt() -> str:
    """The catalog described for the AI photo reader: every service (to say what a
    photo shows) with only the details a photo can show."""
    lines = []
    for service in SERVICES.values():
        details = [_described(d) for d in service.details.values() if d.from_photo]
        lines.append(f"- {service.key}: {service.label}" + (" — " + "; ".join(details) if details else ""))
    return "\n".join(lines)
