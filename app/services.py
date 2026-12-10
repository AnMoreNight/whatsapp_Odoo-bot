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
    # a yes/no a number answers too: yes when it's above this - "¿Ha encontrado chinches en más
    # de una habitación?" (true_over 1): "en dos" is yes, "solo en una" no
    true_over: Optional[int] = None
    question_plural: Optional[str] = None  # asked instead when they have more than one ("de los sillones")
    answer: Optional["re.Pattern[str]"] = None  # a text detail: what an answer looks like ("2x3") - only that is kept
    also: Tuple[str, ...] = ()  # more words customers use for it ("dormitorios" for the rooms)
    vague: Tuple[str, ...] = ()  # a choice: answers that say something but name none ("de matrimonio") - noted for staff


@dataclass(frozen=True)
class AskGroup:
    details: Tuple[str, ...]
    text: Optional[str] = None  # used when every detail in the group is still missing
    photo_hint: Optional[str] = None  # added to `text` while no photo has come ("Si puede, envíenos también alguna foto.")
    # the client's wording for part of the group, used when only those details are missing:
    # ((("home_m2", "rooms_total"), "¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?"),)
    subtexts: Tuple[Tuple[Tuple[str, ...], str], ...] = ()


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
    photo_label: str = ""  # what a photo of it shows ("una obra"), when a_label doesn't fit "una foto de ..."
    unit_label: str = ""  # one of them, no article: "sofá", "silla" - "del otro sofá"
    plural_label: str = ""  # several, no article: "sofás", "sillas" - "¿Los dos sofás son iguales?"
    handover: bool = False  # work the bot doesn't handle itself ("otro trabajo": windows, an oven...) - staff take it (OTHER)
    whole_place: bool = False  # the job takes in the whole place: windows or curtains named with it are part of it, not OTHER

    @property
    def masculine(self) -> bool:
        """"el sofá", "los sillones" - the article the_label opens with says it ("la alfombra", "las sillas": no)."""
        return self.the_label.split(" ")[0] in ("el", "los")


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
                            short=spec.get("short"), true_over=spec.get("true_over"),
                            question_plural=spec.get("question_plural"),
                            answer=re.compile(spec["answer"]) if spec.get("answer") else None,
                            also=tuple(spec.get("also", ())), vague=tuple(spec.get("vague", ())))
            if detail.answer is not None and detail.type != "text":
                raise RuntimeError(f"services.json: {key}.{detail_key} 'answer' is for a text detail")
            if detail.true_over is not None and detail.type != "boolean":
                raise RuntimeError(f"services.json: {key}.{detail_key} 'true_over' is for a yes/no")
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

        ask = tuple(AskGroup(details=tuple(group["details"]), text=group.get("text"), photo_hint=group.get("photo_hint"),
                             subtexts=tuple((tuple(sub["details"]), sub["text"]) for sub in group.get("subtexts", ())))
                    for group in entry["ask"])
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
            photo_label=entry.get("photo_label") or entry["a_label"],
            unit_label=entry.get("unit_label") or entry["label"], plural_label=entry.get("plural_label", ""),
            handover=entry.get("handover", False), whole_place=entry.get("whole_place", False),
        )
        if catalog[key].the_label.split(" ")[0] not in ("el", "la", "los", "las"):
            raise RuntimeError(f"services.json: {key}.the_label must open with el/la/los/las - replies agree with it")
        photo = details.get("photo")
        if photo is not None and photo.required and "quantity" in details and not (
                catalog[key].plural_label and "same" in details and details["same"].type == "boolean"):
            # several of them, fewer in the photos: "¿Los dos sofás son iguales?" (app/intake.py photo_need)
            raise RuntimeError(f"services.json: {key} needs a photo and has a quantity - it needs 'plural_label' "
                               f"and a yes/no detail 'same'")
    handed = [s for s in catalog.values() if s.handover]
    if len(handed) != 1 or set(handed[0].details) != {"what"} or handed[0].patterns or handed[0].ask:
        raise RuntimeError("services.json: one entry is 'handover' - with only the detail 'what', no patterns and nothing to ask")
    return catalog


SERVICES = _load()
OTHER = next(key for key, service in SERVICES.items() if service.handover)  # work outside the catalogue


def _load_process_info() -> List[Tuple[str, Tuple[str, ...], str]]:
    """The client's message about the cleaning process (services.json "process_info"):
    (key, the services it's for, the message). "services": "all" - every service, also
    one added to the catalog later."""
    with _PATH.open(encoding="utf-8") as f:
        entries = json.load(f).get("process_info", [])
    loaded = []
    for entry in entries:
        keys = tuple(SERVICES) if entry["services"] == "all" else tuple(entry["services"])
        unknown = set(keys) - SERVICES.keys()
        if unknown:
            raise RuntimeError(f"services.json: process_info {entry['key']!r} names unknown services {unknown}")
        loaded.append((entry["key"], keys, "\n".join(entry["lines"]).strip()))
    return loaded


PROCESS_INFO = _load_process_info()


def process_info(service_keys: List[str]) -> List[Tuple[str, str]]:
    """(key, message) of the client's process messages for these services - each once."""
    return [(key, text) for key, keys, text in PROCESS_INFO if set(keys) & set(service_keys)]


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


# "este colchón", "mi sofá", "el sillón": one
_SINGULAR_BEFORE = {"este", "esta", "ese", "esa", "aquel", "aquella", "mi", "su", "tu", "el", "la", "del", "al"}


def quantity_before(text: str, service_key: str) -> Optional[int]:
    """"seis sillas", "2 colchones" -> the number right before the service word, if any;
    "este colchón", "mi sofá" -> 1."""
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
            if words and words[-1] in _SINGULAR_BEFORE:
                return 1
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
            # the first number said, digits or words ("Dos, uno de 135 y otro de 150" -> 2) - "un"/"una"
            # only when there's no other: it's usually the article ("es un sofá de 3 plazas" -> 3)
            said = [int(w) if w.isdigit() else _NUMBER_WORDS[w] for w in words
                    if (w.isdigit() and 0 < int(w) < 100000) or _NUMBER_WORDS.get(w, 0) > 1]
            return (said or [_NUMBER_WORDS[w] for w in words if w in _NUMBER_WORDS] or [None])[0]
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
        if _DONT_KNOW_RE.search(_plain(str(value))):
            return None  # "No lo sé" isn't a no - the detail is left to staff (intake.mark_unknown)
        words = re.findall(r"\w+", _plain(str(value)))  # "no, sin chaise" -> no
        while words and words[0] in {"y", "e", "pues", "bueno", "pero"}:  # "y no, solo en el dormitorio"
            words = words[1:]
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
        if detail.answer is not None:  # "Mide 2x3, es sintética" -> "2x3"; "Es de lana" isn't a measurement
            return _answer_in(detail, text)
        return text
    return None  # photos come from images, never from text


def _named_choice(detail: Detail, text: str) -> Optional[str]:
    """The one choice `text` names: "lana" in "es de lana y no tiene orines",
    "135" in "135x190"."""
    named = named_choices(detail, text)
    return named[0] if len(named) == 1 else None


def named_choices(detail: Detail, text: str) -> List[str]:
    """Every choice `text` names, in the order said: "uno de 135 y otro de 150" -> 135, 150."""
    plain = _plain(text)
    found = []
    for choice in detail.choices:
        edge = r"\d" if choice.isdigit() else r"\w"
        match = re.search(rf"(?<!{edge}){re.escape(_plain(choice))}(?!{edge})", plain)
        if match:
            found.append((match.start(), choice))
    return [choice for _, choice in sorted(found)]


def vague_said(detail: Detail, text: str) -> Optional[str]:
    """An answer that says something about a choice but names none ("es de matrimonio"):
    the word said, for staff - the photo or the visit settles it."""
    words = set(_words(text))
    return next((word for word in detail.vague if _plain(word) in words), None)


def _answer_in(detail: Detail, text: str) -> Optional[str]:
    """The part of `text` that answers a text detail with an "answer" pattern: "2x3" in
    "mide 2x3, es sintética"; None when it has none."""
    match = detail.answer.search(_plain(text))
    if not match:
        return None
    if match.start() == 0 and match.end() >= len(_plain(text).rstrip()):  # the pattern takes it whole
        return text.strip()[:200]
    return match.group().strip()[:200]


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
    """What the detail is called - its label's words, and those customers use for it
    ("also"): "número de plazas" -> plaza; "total de habitaciones" -> habitacion, dormitorio."""
    return {_stem(w) for w in _words(" ".join((detail.label,) + detail.also)) if w not in _NOT_SUBJECT}


# words that say nothing about which of several questions a number answers - "en" is kept:
# "¿Y en cuántas habitaciones...?" / "las he encontrado en 2"
_NOT_TELLING = (_NOT_SUBJECT - {"en"}) | {"cuantos", "cuantas", "cuanto", "cuanta", "que", "su", "sus", "ya", "ha",
                                          "se", "lo", "le", "me", "nos", "es", "son", "hay"}


def detail_words(detail: Detail) -> set:
    """The words a question is about - its label's and its question's, singular: for
    "¿En cuántas habitaciones ya ha encontrado las chinches?" habitacion, encontrado,
    chinch, en. The local reader matches them to the words around a number."""
    said = " ".join((detail.label, detail.question or "") + detail.also)
    return {_stem(w) for w in _words(said) if w not in _NOT_TELLING}


def text_words(text: str) -> List[str]:
    """A text's words, plain (no accents, lower case), as the local reader sees them."""
    return _words(text)


def stem(word: str) -> str:
    return _stem(word)


def number_word(word: str) -> Optional[int]:
    """The number a word is - "3", "tres" - or None ("un"/"una" are 1: the caller decides
    whether it's the article)."""
    if word.isdigit():
        return int(word) if int(word) > 0 else None
    return _NUMBER_WORDS.get(word)


def _yes_no_about(detail: Detail, text: str) -> Optional[bool]:
    """Yes/no said about the detail's subject, within its own clause: "sin chaise" ->
    False, "no tiene orines" -> False, "con chaise longue", "3 plazas más chaise",
    "3 plazas + chaise", "y una chaise longue" -> True; and after it: "Manchas no,
    orines sí" - the "no" of the stains isn't the urine's."""
    subject = _subject(detail)
    for clause in re.split(r"[,;.\n]|\by\b(?=\s+(?:no|si|sin|con)\b)", text.replace("+", " más ")):
        words = _words(clause)
        for i, word in enumerate(words):
            if _stem(word) not in subject:
                continue
            before, after = set(words[max(0, i - 3):i]), words[i + 1:i + 2]
            if before & _NO_WORDS:
                return False
            if before & (_YES_WORDS | {"mas", "y"}):
                return True
            if after and after[0] in ("no", "tampoco"):
                return False
            if after and after[0] in ("si", "tambien"):
                return True
            return None
    return None


def mentions_subject(detail: Detail, text: str) -> bool:
    """The reply talks about what the detail is about ("una mancha de vino" - the stains)."""
    return bool({_stem(w) for w in _words(text)} & _subject(detail))


def stated_value(detail: Detail, text: str) -> Any:
    """A value `text` states outright for `detail`, wherever it says it: one of its
    choices ("de 135", "de lana"), yes/no about it ("sin chaise"), or a number right
    before its own word ("3 plazas", "120 m²"). None otherwise - a bare "3", a "sí"
    or free text only answers a question we asked (answer_value)."""
    if detail.type == "choice":
        return _named_choice(detail, text)
    if detail.type == "boolean":
        # a yes/no a number answers ("...en más de una habitación?") is said with a sí, a no or a
        # number - its words mentioned ("tiene 3 habitaciones") aren't a yes
        return None if detail.true_over is not None else _yes_no_about(detail, text)
    if detail.type in ("integer", "number"):
        stated = _stated_number(detail, _words(text))
        return stated[1] if stated else None
    if detail.type == "text" and detail.answer is not None and detail.required:
        return _answer_in(detail, text)  # "una alfombra de 2x3", "moqueta de color azul"
    return None


def _stated_number(detail: Detail, words: List[str]) -> Optional[Tuple[int, Any]]:
    """(where, value) of a number right before the detail's own word ("3 plazas")."""
    subject = _subject(detail)
    for i in range(1, len(words)):
        if _stem(words[i]) in subject:
            value = clean_value(detail, words[i - 1])
            if value is not None:
                return i, value
    return None


def stated_values(service_key: str, text: str) -> Dict[str, Any]:
    """The required details of a service `text` states outright (stated_value). A number
    before a word two details share states neither: "3 habitaciones" - the house's, or
    those with chinches?"""
    found, numbers_at = {}, {}
    words = _words(text)
    for detail in SERVICES[service_key].details.values():
        if not detail.required:
            continue
        if detail.type in ("integer", "number"):
            stated = _stated_number(detail, words)
            if stated:
                found[detail.key] = stated[1]
                numbers_at.setdefault(stated[0], []).append(detail.key)
            continue
        value = stated_value(detail, text)
        if value is not None:
            found[detail.key] = value
    for keys in numbers_at.values():
        if len(keys) > 1:
            for key in keys:
                del found[key]
    return found


_SMALL_WORDS = {"el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "y", "e", "mi", "mis", "su", "sus", "a",
                "al", "en", "con", "para", "por", "tambien", "ademas", "limpiar", "limpieza", "lavar", "lavado"}


def says_already(known: Optional[str], said: str) -> bool:
    """`known` has everything `said` says: "las ventanas" after "6 ventanas, el horno y la nevera".
    A "limpieza" alone says nothing new."""
    return {_stem(w) for w in _words(said) if w not in _SMALL_WORDS} <= {_stem(w) for w in _words(known or "")}


def add_said(known: Optional[str], said: str) -> str:
    """Work outside the catalogue (OTHER "what"), told in pieces: "6 ventanas", then "y el horno"
    -> "6 ventanas; el horno" - what was said before isn't replaced, nor said twice."""
    if not known or says_already(said, known):
        return said
    if says_already(known, said):
        return known
    return f"{known}; {re.sub(r'^(?:y|e|tambi[eé]n|adem[aá]s)[ ,]+', '', said, flags=re.IGNORECASE)}"[:400]


def numbers_in(text: str) -> List[int]:
    """The numbers a reply gives, in order - digits and number words, not "un"/"una"
    (the article): "Unos 90 metros, tres habitaciones, en 2" -> [90, 3, 2]."""
    found = []
    for word in _words(text):
        if word.isdigit() and int(word) > 0:
            found.append(int(word))
        elif _NUMBER_WORDS.get(word, 0) > 1:
            found.append(_NUMBER_WORDS[word])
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
    if value is None and detail.type == "choice" and _DONT_KNOW in detail.choices and _DONT_KNOW_RE.search(_plain(text)):
        value = _DONT_KNOW  # "No lo sé" to "¿Sabe de qué material es...?" - an answer, not asked again
    if value is None and detail.true_over is not None:  # "En dos" to "¿...en más de una habitación?": yes
        value = places_said(text)
    if value is None and detail.true_over is not None:
        words = _words(text)
        # "un"/"una" before a word is the article ("es un piso"), not a 1 ("solo en una"); a postal
        # code or the house's metres aren't a count of rooms
        numbers = [n for i, w in enumerate(words) for n in [number_word(w)] if n is not None and n <= 50
                   and not (w in ("un", "una", "uno") and i + 1 < len(words) and words[i + 1] not in ("y", "o"))]
        if numbers:
            value = numbers[0] > detail.true_over
    return value


# the rooms of a home by name - where the bedbugs were found: "solo en el dormitorio", "en el salón y
# en el dormitorio" ("habitación" alone is any room: "tiene 3 habitaciones" names none)
_ROOM_RE = re.compile(r"\ben (?:el |la |los |las |mi |mis |un |una )?(dormitorio|salon|comedor|cocina|bano|aseo|estudio|"
                      r"despacho|pasillo|recibidor|terraza|sofa|cama|colchon|cuarto de \w+|habitacion de \w+)")


def places_said(text: str) -> Optional[bool]:
    """More than one room, from where they say the bedbugs are: "en todas", "en varias", "en las
    dos", "en el salón y en el dormitorio" -> True; "solo en el dormitorio", "solo en una", "en
    una" -> False. None when it says no such place ("tiene 3 habitaciones", "piso de 3 dormitorios")."""
    said = " ".join(_words(text))
    if re.search(r"\ben (?:todas|todos|varias|varios|ambas|ambos|toda la casa|las dos|los dos|casi todas)\b", said):
        return True
    rooms = {_stem(m.group(1)) for m in _ROOM_RE.finditer(said)}
    if len(rooms) > 1:
        return True
    if rooms or re.search(r"\b(?:solo|solamente|unicamente) en\b|\ben (?:una|uno)\b(?! (?:y|o)\b)", said):
        return False
    return None


def pest_places(text: str) -> List[str]:
    """Services named only as where the pest is - "tengo chinches en el colchón", "picaduras
    en la cama" - not something to clean: [] unless chinches are named."""
    plain = _plain(text)
    if "bedbugs" not in detect_services(text):
        return []
    places = []
    for start, key in mentions(text):
        if key == "bedbugs":
            continue
        before = plain[max(0, start - 20):start]
        if re.search(r"\b(?:en|de|del|por) (?:el |la |los |las |mi |mis |su |sus |toda la |todo el )?$", before) and not re.search(
                rf"\b(?:limpiar|lavar|desinfectar|higienizar)\b[^.]*{re.escape(plain[start:start + 4])}", plain):
            places.append(key)
    return places


def declined(text: str) -> List[str]:
    """Services the customer says they don't want: "no quiero limpiar el colchón", "el sofá no"."""
    plain = _plain(text)
    out = []
    for start, key in mentions(text):
        before, after = plain[max(0, start - 40):start], plain[start:start + 30]
        if re.search(r"\bno (?:quiero|queremos|necesito|necesitamos|hace falta|hay que)\b[^,.;]*$", before) or re.search(
                r"^\w+ (?:no|tampoco)\b(?! (?:tiene|lleva|esta|es)\b)", after):
            out.append(key)
    return out


_DONT_KNOW = "no lo sabe"
_DONT_KNOW_RE = re.compile(r"\b(no (lo )?se|ni idea|no (lo )?sabria|no estoy segur[oa]|desconozco)\b")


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
        if service.handover:  # what a photo shows that isn't on the list isn't an item
            continue
        details = [_described(d) for d in service.details.values() if d.from_photo]
        lines.append(f"- {service.key}: {service.label}" + (" — " + "; ".join(details) if details else ""))
    return "\n".join(lines)
