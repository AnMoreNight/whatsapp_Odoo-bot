"""Service catalog (config/services.json): which services exist, how they're
spotted in a message, and which details are needed before each one can be quoted."""

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app import panel_store, sizes
from app.panel_store import phrase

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
    answer: Optional["re.Pattern[str]"] = None  # a text detail: what an answer looks like ("gris") - only that is kept
    also: Tuple[str, ...] = ()  # more words customers use for it ("dormitorios" for the rooms)
    # the words that name it, in place of its label's: "sucio por ambos lados" is about the sides, not about dirt ("tiene manchas por
    # arriba" says nothing of both sides)
    words: Tuple[str, ...] = ()
    vague: Tuple[str, ...] = ()  # a choice: answers that say something but name none ("de matrimonio") - asked once, then noted for staff
    # a yes/no about a part of the item, however it's spelled ("chaselong", "cheslón"): naming it says it has it, unless denied
    part: Optional["re.Pattern[str]"] = None
    # a choice: other words for one ("poliéster": sintética), or one not listed; a yes/no: what says it by itself ("iguales", "distintos")
    said_as: Tuple[Tuple[str, "re.Pattern[str]"], ...] = ()
    size: bool = False  # says how big the item is: told in words, its photo needn't show it whole (app/intake.py photo_need)
    instead: Optional[str] = None  # the detail that will do in its place, once both are asked for: a rug's photo or its material


@dataclass(frozen=True)
class AskGroup:
    details: Tuple[str, ...]
    text: Optional[str] = None  # used when every detail in the group is still missing
    text_plural: Optional[str] = None  # ... and they have more than one ("de las alfombras")
    photo_hint: Optional[str] = None  # added to `text` while no photo has come ("Si puede, envíenos también alguna foto.")
    # the client's wording for part of the group, used when only those details are missing:
    # ((("home_m2", "rooms_total"), "¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?"),)
    subtexts: Tuple[Tuple[Tuple[str, ...], str], ...] = ()


@dataclass(frozen=True)
class WithoutPhoto:
    """What's asked about an item they've no photo of, for an approximate price: the client's list (services.json
    "without_photo"), one line per detail."""
    opening: str
    closing: str
    lines: Dict[str, str]  # detail -> its line
    lines_plural: Dict[str, str]  # ... when they have more than one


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
    # the words that place goes by ("casa", "piso"): a number said of it - "La casa tiene 90", "un piso de 90" - is the place's, not
    # an item's size
    place: Tuple[str, ...] = ()
    picked_up: bool = False  # washed at ours and brought back, not where it is
    without_photo: Optional[WithoutPhoto] = None

    def may_ask(self, detail: Detail) -> bool:
        """It's one of the questions about this item: what its quote needs, or an approximate one without a photo."""
        return detail.required or (self.without_photo is not None and detail.key in self.without_photo.lines)

    @property
    def masculine(self) -> bool:
        """"el sofá", "los sillones" - the article the_label opens with says it ("la alfombra", "las sillas": no)."""
        return self.the_label.split(" ")[0] in ("el", "los")


def _without_photo(key: str, spec: Optional[dict], details: Dict[str, Detail]) -> Optional[WithoutPhoto]:
    if spec is None:
        return None
    rule = WithoutPhoto(opening=spec["opening"], closing=spec["closing"], lines=dict(spec["lines"]), lines_plural=dict(spec["lines_plural"]))
    if not any(d.type == "photo" and d.required for d in details.values()):
        raise RuntimeError(f"services.json: {key} 'without_photo' is for an item quoted from a photo")
    if not rule.lines or set(rule.lines) != set(rule.lines_plural):
        raise RuntimeError(f"services.json: {key} 'without_photo' needs the same details in 'lines' and 'lines_plural'")
    for detail in rule.lines:
        if detail not in details or details[detail].type == "photo" or not details[detail].question:
            raise RuntimeError(f"services.json: {key} 'without_photo' asks for {detail!r}: it must be a detail with its own 'question'")
        if details[detail].type == "text" and details[detail].answer is None:
            raise RuntimeError(f"services.json: {key}.{detail} is asked together with others - it needs an 'answer'")
    return rule


def _worded(entry: dict) -> dict:
    """The service's questions as the client words them in the admin panel (app/panel_store.py phrase), else as in services.json - read
    as the bot starts, as the rest of the catalogue."""
    key, group = entry["key"], f"Preguntas: {entry['label']}"
    details = entry["details"]
    several = "si son varias" if entry["the_label"].split()[0] in ("la", "las") else "si son varios"  # "la alfombra": varias
    for detail_key, spec in details.items():
        for field, what in (("question", "pregunta"), ("question_plural", f"pregunta, {several}")):
            if spec.get(field):
                spec[field] = phrase(f"q.{key}.{detail_key}.{field}", spec[field], group, f"{spec['label']} - {what}")
    for n, ask in enumerate(entry.get("ask") or (), 1):
        named = " + ".join(details[d]["label"] for d in ask["details"] if d in details)
        for field, what in (("text", "preguntas juntas"), ("text_plural", f"preguntas juntas, {several}"),
                            ("photo_hint", "nota sobre la foto")):
            if ask.get(field):
                ask[field] = phrase(f"q.{key}.ask{n}.{field}", ask[field], group, f"{named} - {what}")
        for m, sub in enumerate(ask.get("subtexts") or (), 1):
            sub["text"] = phrase(f"q.{key}.ask{n}.sub{m}", sub["text"], group,
                                 " + ".join(details[d]["label"] for d in sub["details"] if d in details) + " - preguntas juntas")
    rule = entry.get("without_photo")
    if rule:
        without = f"Sin foto: {entry['label']}"
        rule["opening"] = phrase(f"q.{key}.sin_foto.opening", rule["opening"], without, "Primera línea")
        for field, what in (("lines", "línea"), ("lines_plural", f"línea, {several}")):
            rule[field] = {d: phrase(f"q.{key}.sin_foto.{field}.{d}", line, without, f"{details[d]['label']} - {what}")
                           for d, line in rule[field].items()}
        rule["closing"] = phrase(f"q.{key}.sin_foto.closing", rule["closing"], without, "Última línea")
    return entry


def _load() -> Dict[str, Service]:
    with _PATH.open(encoding="utf-8") as f:
        raw = json.load(f)

    catalog: Dict[str, Service] = {}
    for entry in raw["services"]:
        entry = _worded(entry)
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
                            answer=sizes.SIZE_RE if spec.get("answer") == "size" else re.compile(spec["answer"]) if spec.get("answer") else None,
                            also=tuple(spec.get("also", ())), words=tuple(spec.get("words", ())), vague=tuple(spec.get("vague", ())),
                            part=re.compile(spec["part"]) if spec.get("part") else None, size=spec.get("size", False),
                            instead=spec.get("instead"),
                            said_as=tuple((value, re.compile(words)) for value, words in spec.get("said_as", {}).items()))
            if detail.part is not None and detail.type != "boolean":
                raise RuntimeError(f"services.json: {key}.{detail_key} 'part' is for a yes/no")
            if detail.said_as and detail.type != "choice" and not (
                    detail.type == "boolean" and {value for value, _ in detail.said_as} <= {"true", "false"}):
                raise RuntimeError(f"services.json: {key}.{detail_key} 'said_as' is for a choice, or a yes/no's true and false")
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
        for detail in details.values():
            other = details.get(detail.instead) if detail.instead else None
            if detail.instead and (other is None or other is detail or not (detail.required and other.required)):
                raise RuntimeError(f"services.json: {key}.{detail.key} 'instead' must name another detail, both required")

        ask = tuple(AskGroup(details=tuple(group["details"]), text=group.get("text"), text_plural=group.get("text_plural"),
                             photo_hint=group.get("photo_hint"),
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
            place=tuple(sizes.plain(word) for word in entry.get("place", ())),
            without_photo=_without_photo(key, entry.get("without_photo"), details), picked_up=entry.get("picked_up", False),
        )
        if catalog[key].place and not catalog[key].whole_place:
            raise RuntimeError(f"services.json: {key}.place is for a job that takes in the whole place ('whole_place')")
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
# the places the other jobs are done in, by service: "la casa" isn't a mattress's ("La casa tiene 90")
_PLACES = {key: frozenset(word for other in SERVICES.values() if other.key != key for word in other.place) for key in SERVICES}
_OWNER = {id(detail): key for key, service in SERVICES.items() for detail in service.details.values()}  # each detail's service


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


PROCESS_INFO = _load_process_info()  # as services.json has them
PROCESS_INFO_NAMES = {"tapiceria": "Lavado Premium (sofás, colchones, sillas)", "chinches": "Tratamiento de chinches"}


def process_texts() -> List[Tuple[str, Tuple[str, ...], str]]:
    """The client's process messages as they are now: the text they set in the admin panel ("Textos generales", in force at once),
    else services.json's."""
    changed = panel_store.get("process_info") or {}
    return [(key, keys, (changed.get(key) or "").strip() or text) for key, keys, text in PROCESS_INFO]


def process_info_versions(key: str) -> Tuple[str, ...]:
    """Every text a process message has had - services.json's, what the panel set, before and now: the chat before still shows
    whether they've had it."""
    shipped = next((text for k, _, text in PROCESS_INFO if k == key), "")
    changed = panel_store.get("process_info") or {}
    before = (panel_store.get("process_info_before") or {}).get(key) or []
    return tuple(dict.fromkeys(t.strip() for t in [shipped, changed.get(key) or "", *before] if t and t.strip()))


def process_info(service_keys: List[str]) -> List[Tuple[str, str]]:
    """(key, message) of the client's process messages for these services - each once."""
    return [(key, text) for key, keys, text in process_texts() if set(keys) & set(service_keys)]


def get(key: str) -> Service:
    return SERVICES[key]


_ACUTE = str.maketrans("àèìòù", "áéíóú")  # "sofà", in Catalan and Valencian


def _lowered(text: str) -> str:
    return text.lower().translate(_ACUTE)


def detect_services(text: str) -> List[str]:
    """Service keys named in `text`, in catalog order."""
    lowered = _lowered(text)
    return [s.key for s in SERVICES.values() if any(p.search(lowered) for p in s.patterns)]


def without_names(text: str) -> str:
    """What `text` says besides the items it names."""
    said = _lowered(text)
    for service in SERVICES.values():
        for pattern in service.patterns:
            said = pattern.sub(" ", said)
    return said


def done_alike(some: List[str], others: List[str]) -> bool:
    """What's said of `some` can be so of `others`: what we wash at ours and what we clean where it is aren't done alike."""
    return not some or not others or bool({get(key).picked_up for key in some} & {get(key).picked_up for key in others})


def mentions(text: str) -> List[Tuple[int, str]]:
    """(position, service key) of the first mention of each service in `text`, in text order."""
    lowered = _lowered(text)
    found = []
    for service in SERVICES.values():
        starts = [m.start() for p in service.patterns for m in [p.search(lowered)] if m]
        if starts:
            found.append((min(starts), service.key))
    return sorted(found)


# "este colchón", "mi sofá", "el sillón": one
_SINGULAR_BEFORE = {"este", "esta", "ese", "esa", "aquel", "aquella", "mi", "su", "tu", "el", "la", "del", "al"}


_PLURAL_BEFORE = {"varias", "varios", "unas", "unos", "algunas", "algunos", "las", "los", "mis", "nuestras", "nuestros", "estas", "estos",
                  "esas", "esos", "diferentes", "distintas", "distintos"}


def several_named(text: str, service_key: str) -> bool:
    """"varias alfombras", "las alfombras de casa", "mis colchones": more than one, how many not said - not "limpieza de alfombras"."""
    plain = _plain(text)
    return "quantity" in SERVICES[service_key].details and quantity_before(text, service_key) is None and any(
        match.group().endswith("s") and _PLURAL_BEFORE & set(re.findall(r"\w+", plain[:match.start()])[-2:])
        for pattern in SERVICES[service_key].patterns for match in pattern.finditer(plain))


# "La alfombra es de 2x4", "Es una alfombra de 2x4": the one they've told us about
_SAME_ONE_RE = re.compile(r"\b(?:la|el|las|los|mi|mis|su|sus|est[ae]|es[ae]|nuestr[ao]|(?:es|era|seria) una?|del?|al)\s*$")


_ONE_MORE_RE = re.compile(r"\b(?:otr[oa]s?|segund[oa])(?: \w+)?\s*$")  # "otra alfombra", "otras dos alfombras"


def named_anew(text: str, service_key: str, one_more: bool = False) -> bool:
    """The message names the item as if for the first time - "Alfombra 160 x 200", "una alfombra de 1x2": one more, if they've told us
    of another size. `one_more`: only when it says so ("otra alfombra")."""
    plain = _plain(text)
    before = [plain[:match.start()] for pattern in SERVICES[service_key].patterns for match in [pattern.search(plain)] if match]
    return any(_ONE_MORE_RE.search(words) if one_more else not _SAME_ONE_RE.search(words) for words in before)


# "Me pedían 90 €", "entre 90 y 135 euros": a price, not a mattress's width
_MONEY_RE = re.compile(r"(?:\d+(?:[.,]\d+)?\s*(?:€\s*)?(?:y|o|a|-|/)\s*)?\d+(?:[.,]\d+)?\s*(?:€|euros?\b|eur\b)|€\s*\d+(?:[.,]\d+)?", re.IGNORECASE)


def size_detail(service_key: str) -> Optional[Detail]:
    """What says how big each one is, of an item they can have several of: a rug's measurements, a mattress's width, a sofa's seats."""
    details = SERVICES[service_key].details
    return next((d for d in details.values() if d.size), None) if "quantity" in details else None


def sizes_said(service_key: str, text: str) -> List[Dict[str, Any]]:
    """Each one's size, when a text gives several - "una de 2x3 y dos de 1x2", one per line - with how many are like that. Empty when it
    gives one, or isn't sure ("de 135 o de 150")."""
    pieces = _each_size(service_key, text)
    return pieces if len(pieces) > 1 else []


def count_said(service_key: str, text: str) -> Optional[int]:
    """How many of the item a message of one size (or none) speaks of: "y otras dos de 1x2", "son dos, de 135" -> 2, "Alfombra 160 x
    200", "otra alfombra" -> 1. None when it's more than one without saying how many ("otras alfombras", "otras de 1x2") - or it says
    nothing of how many: "colchones, de 135" leaves the count read as it was."""
    told = _sizes_and_counts(service_key, text)
    count = quantity_before(text, service_key) or (told[0][0] if len(told) == 1 else None)
    if count is not None and count > 1:
        return count
    if several_named(text, service_key) or re.search(r"\botr[oa]s\b", _plain(text)):
        return None
    one = count == 1 or re.search(r"\botr[oa]\b", _plain(text)) or any(  # "otra de 1x2"; "Alfombra 160 x 200": one, named so
        not match.group().endswith("s") for pattern in SERVICES[service_key].patterns for match in pattern.finditer(_plain(text)))
    return 1 if one else None


def _each_size(service_key: str, text: str) -> List[Dict[str, Any]]:
    detail = size_detail(service_key)
    return [{"quantity": count or 1, detail.key: value} for count, value in _sizes_and_counts(service_key, text)]


def _sizes_and_counts(service_key: str, text: str) -> List[Tuple[Optional[int], Any]]:
    """(how many, size) of each size a text gives, in the order said - how many None when it doesn't say."""
    detail, plain = size_detail(service_key), _plain(_MONEY_RE.sub(" ", text))
    if detail is None:
        return []
    if detail.type == "text":
        found = [(m.start(), m.end(), m.group().strip()) for m in sizes.SIZE_RE.finditer(plain)  # "un piso de 80 m2": the house's
                 if not _said_of_another(service_key, plain, m.start(), area=sizes.square_metres(m.group()))]
        by_side = [f for f in found if not re.search(r"\d\s*(?:m|mts?|metros?)\s*(?:2\b|cuadrad)", f[2])]
        found = by_side if by_side else found  # "2x3 (6 m2)" is one
    elif detail.type == "choice":
        found = [(m.start(), m.end(), choice) for choice in detail.choices if choice.isdigit()
                 for m in re.finditer(rf"(?<!x){_choice_at(choice)}(?!\s*x\s*{choice})", plain)
                 if not _said_of_another(service_key, plain, m.start())]
        found += [(m.start(), m.end(), value) for value, words in detail.said_as for m in words.finditer(plain)  # "uno de 1,35"
                  if not _said_of_another(service_key, plain, m.start())]
    else:
        found = [(m.start(1), m.end(), clean_value(detail, m.group(1))) for m in re.finditer(r"\b(\w+) (?:plaza|asiento)s?\b", plain)
                 if clean_value(detail, m.group(1)) is not None]
    found.sort()
    between = [plain[a[1]:b[0]] for a, b in zip(found, found[1:])]
    before = [plain[:found[0][0]] if found else "", *between]  # what's said before each
    # one size, not sure which: "de 135 o de 150", "entre 135 y 150"
    if not found or any(re.fullmatch(r"\W*o\b(?: \w+){0,2}\W*", words) for words in between) or any(
            re.search(r"\bentre\W*$", before[i]) and re.fullmatch(r"\W*(?:y|e|a)\W*", words) for i, words in enumerate(between)):
        return []
    told = []
    for i, ((_, _, value), words) in enumerate(zip(found, before)):
        # how many are of that size: said with it, in its own clause ("Dos de 135 y uno de 90") - or in the clause before, when that
        # says only how many and no other size shares them: "son dos, de 135", "Y otras dos, de 1x2", "Dos, de 135, y otro de 90" -
        # not "Dos, de 135 y de 150" nor "Tengo 2: 135 y 90", two in all, one of each
        clauses = re.split(_CLAUSE_END, words)
        count = _count_in(clauses[-1])
        follows = re.split(_CLAUSE_END, between[i])[-1] if i < len(between) else None
        if count is None and len(clauses) > 1 and (follows is None or _count_in(follows) or re.search(r"\botr[oa]s?\b", follows)):
            count = _only_a_count(service_key, clauses[-2])
        told.append((count, value))
    return told


_CLAUSE_END = r"[\n,;:]|(?<!\d)\.|\.(?!\d)"  # a dot between digits is a decimal's: "1.35"


def _count_in(clause: str) -> Optional[int]:
    """The count said with a size, in its own clause: "dos de" -> 2, "y uno de" -> 1."""
    counts = [_NUMBER_WORDS[w] if w in _NUMBER_WORDS else int(w) for w in re.findall(r"\w+", clause)[-3:]
              if w in _NUMBER_WORDS or (w.isdigit() and int(w) < 20)]
    return counts[-1] if counts else None


def _only_a_count(service_key: str, clause: str) -> Optional[int]:
    """A clause that says how many and nothing after it but the item's name: "son dos", "tres", "tengo dos colchones" - not "hace 2
    semanas"."""
    words = re.findall(r"\w+", clause)
    if words and words[-1] not in _NUMBER_WORDS and not words[-1].isdigit() and service_key in detect_services(words[-1]):
        words = words[:-1]
    return (_NUMBER_WORDS.get(words[-1]) or (int(words[-1]) if words[-1].isdigit() and int(words[-1]) < 20 else None)) if words else None


# what joins an item to the one before: "colchón de 135 y sofá" - the 135 is the mattress's
_JOINING = {"y", "e", "o", "u", "ni", "de", "del", "con", "sin", "mas", "por", "para"}


def quantity_before(text: str, service_key: str) -> Optional[int]:
    """"seis sillas", "2 colchones" -> the number right before the service word, if any;
    "este colchón", "mi sofá" -> 1. Not one said of what's before it, in its clause or another: "Colchón de 135 y sofá de 3 plazas",
    "colchón de 150, sofá de 2 plazas" - one sofa, not 135."""
    lowered = text.lower()
    for pattern in SERVICES[service_key].patterns:
        match = pattern.search(lowered)
        if match:
            words = re.findall(r"\w+", re.split(r"[,;:\n]|\.(?!\d)", lowered[:match.start()])[-1])[-2:]
            if len(words) == 2 and _plain(words[1]) in _JOINING:
                words = words[1:]
            for word in reversed(words):
                if word.isdigit():
                    return int(word)
                if word in _NUMBER_WORDS:
                    return _NUMBER_WORDS[word]
            if words and _plain(words[-1]) in _SINGULAR_BEFORE:  # "está butaca" too
                return 1
    return None


_plain = sizes.plain
# "Beige, lo compramos hace 5 años": not how many there are, nor its seats
_TIME_SAID_RE = re.compile(r"\b\w+ (?:anos?|mes(?:es)?|semanas?|dias?|horas?)\b")


def measured(detail: Detail) -> bool:
    """A detail that is a size in metres ("¿Cuántos metros tiene su casa?"), not a count of things."""
    return bool({"metro", "m2"} & _subject(detail))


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
            # a count isn't read from a measurement: "2,10" (its length) to "¿Cuántas plazas tiene el sofá?" isn't two seats
            plain_value = _plain(value) if measured(detail) else sizes.lengths_out(value)
            words = re.findall(r"\w+", _TIME_SAID_RE.sub(" ", plain_value))  # "son seis", "6 sillas"
            # the first number said, digits or words ("Dos, uno de 135 y otro de 150" -> 2) - "un"/"una"
            # only when there's no other: it's usually the article ("es un sofá de 3 plazas" -> 3) - a measurement is
            # one too ("un sofá de 3 metros": no count)
            said = [int(w) if w.isdigit() else _NUMBER_WORDS[w] for w in words
                    if (w.isdigit() and 0 < int(w) < 100000) or _NUMBER_WORDS.get(w, 0) > 1]
            article = [] if plain_value != _plain(value) else [_NUMBER_WORDS[w] for w in words if w in _NUMBER_WORDS]
            return (said or article or [None])[0]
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
        if dont_know(str(value)):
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


def value_read(detail: Detail, value: Any) -> Any:
    """A value the AI read in a message or a photo, checked like any other (clean_value) - but it has understood what was
    said: a text it gives is the answer, worded as the rules know it or not. "12 m²", "turquesa", "veinte" and "se sube por una
    trampilla" were dropped, and the same question asked again. A size needs a number, though: "grande" isn't one, "130 de
    largo, de ancho no lo sé" is."""
    if detail.type != "text" or isinstance(value, bool):
        return clean_value(detail, value)
    text = "" if value is None or isinstance(value, (list, dict)) else " ".join(str(value).split())[:200]
    return text if text and (sizes.has_number(text) if detail.size else not dont_know(text)) else None


def _named_choice(detail: Detail, text: str) -> Optional[str]:
    """The one choice `text` names: "lana" in "es de lana y no tiene orines",
    "135" in "135x190"."""
    named = named_choices(detail, text)
    return named[0] if len(named) == 1 else None


def _choice_at(choice: str) -> str:
    """Where a choice that is a number is said: not inside another number ("1.35 x 1.90" isn't a 90), nor with metres after it -
    "Unos 90 metros" is a house, not a mattress of 90."""
    return rf"(?<![\d.,']){re.escape(choice)}(?!\d|\s*(?:m|mts?|mtrs?|metros?)(?![a-z]))"


# what joins a number to the item it's of: "un sofá de 180", "el sofá mide 210"
_JOINED_RE = re.compile(r"\b(\w+)(?:\s+(?:es|era|son|tiene|tienen|mide|miden|de|del|con|unos|unas|sobre|aprox\w*|mas|menos|o))*\s*:?\s*$")
_SENTENCE_END_RE = re.compile(r"[;!?\n]|(?<!\d)\.|\.(?!\d)")  # a dot between digits is a decimal's: "1.35"
# a place said of an item, not of the job: "el colchón de casa", "el de mi piso", "un colchón en casa"
_OF_AN_ITEM_RE = re.compile(r"\b(\w+)\s+(?:de|del|en)\s+(?:(?:la|el|los|las|mi|mis|su|sus|tu|tus|nuestr[ao]s?|est[ae]|es[ae]|un|una)\s+)?$")
_THE_ONE = {"el", "la", "los", "las", "lo", "uno", "una", "otro", "otra", "otros", "otras"}  # "el de casa": the item spoken of


def _said_of_another(service_key: str, plain: str, start: int, among: Optional[Iterable[str]] = None,
                     area: Optional[float] = None) -> bool:
    """The number at `start` of a plain text is said of something else than the service's item: another item, joined to it ("un
    sofá de 180 y un colchón de 135" - one mattress), or the place of a whole-place job, the first number said after it in its
    sentence with no other item in between: "La casa tendrá 90", "un piso pequeño de 90", "chinches en casa, tendrá unos 90" are the
    house's metres, not a mattress of 90. Not a place said of an item ("el colchón de casa es de 135", "El de mi piso es de 90"), nor
    one of a job not in play - in `among`, the services the conversation is about (any, when not given), or named - nor a size no
    place has (`area`, its square metres: "alfombras en el salón de casa, de 2x3" - less than ten is a thing's)."""
    joined = _JOINED_RE.search(plain[:start])
    if joined and any(key != service_key for key in detect_services(joined.group(1))):
        return True
    if area is not None and area < 10:
        return False
    places = _PLACES[service_key] if among is None else frozenset(
        word for key in {*among, *detect_services(plain)} if key != service_key and key in SERVICES for word in SERVICES[key].place)
    ends = [match.end() for match in _SENTENCE_END_RE.finditer(plain[:start])]
    opens = ends[-1] if ends else 0
    place = next((match for match in reversed(list(re.finditer(r"\w+", plain[opens:start]))) if match.group() in places), None)
    if place is None:
        return False
    between = plain[opens + place.end():start]
    if re.search(r"\d", between) or any(not SERVICES[key].whole_place for key in detect_services(between)):
        return False
    of_item = _OF_AN_ITEM_RE.search(plain[:opens + place.start()])
    return not of_item or (of_item.group(1) not in _THE_ONE and all(SERVICES[key].whole_place for key in detect_services(of_item.group(1))))


def named_choices(detail: Detail, text: str, alone: bool = True, among: Optional[Iterable[str]] = None) -> List[str]:
    """Every choice `text` names, in the order said: "uno de 135 y otro de 150" -> 135, 150. A number with metres after it isn't
    one in centimetres: "Unos 90 metros" is a house, not a mattress of 90 - nor one said of the house or of another item ("La casa
    tiene 90", "Es un piso de 90", "un sofá de 180": _said_of_another, `among` the services in play). Not `alone`, a number is one
    only said as one ("de 135", "135x190", "135 cm", "medida 135") - "135", "Unos 150" or the 90 of "90, 3 y sí" only answer the
    question that offered it."""
    plain = _plain(_MONEY_RE.sub(" ", text))
    owner = _OWNER.get(id(detail))
    found = []
    for choice in detail.choices:
        if choice.isdigit():
            pattern = _choice_at(choice)
        else:
            pattern = rf"(?<!\w){re.escape(_plain(choice))}(?!\w)"
        match = next((m for m in re.finditer(pattern, plain)
                      if not (choice.isdigit() and owner and _said_of_another(owner, plain, m.start(), among))
                      and (alone or not choice.isdigit() or _said_as_one(detail, plain, m))), None)
        if match:
            found.append((match.start(), choice))
    found += [(match.start(), value) for value, words in detail.said_as for match in [words.search(plain)] if match]
    return list(dict.fromkeys(choice for _, choice in sorted(found)))


def _said_as_one(detail: Detail, plain: str, number: "re.Match[str]") -> bool:
    """The number is said as one of the detail's choices: "de 135", "135x190", "135 cm", "medida 135", "matrimonio 150"."""
    before = _words(plain[:number.start()])[-3:]
    return bool(re.search(r"\b(?:de|del)\s*$", plain[:number.start()]) or re.match(r"\s*(?:x|\*|cms?\b|centimetros?\b|por\b)",
                plain[number.end():]) or {_stem(w) for w in before} & (detail_words(detail) - set(detail.choices))
                or set(before) & {_plain(w) for w in detail.vague})


def vague_said(detail: Detail, text: str) -> Optional[str]:
    """An answer that says something about a choice but names none ("es de matrimonio"):
    the word said, for staff - the photo or the visit settles it."""
    words = set(_words(text))
    return next((word for word in detail.vague if _plain(word) in words), None)


def _answer_in(detail: Detail, text: str) -> Optional[str]:
    """The part of `text` that answers a text detail with an "answer" pattern: "2x3" in
    "mide 2x3, es sintética"; None when it has none. Not the sí or no it ends with, another question's: "manchas de sudor y sí"
    is the stains' "manchas de sudor"."""
    match = detail.answer.search(_plain(text))
    if not match:
        return None
    whole = match.start() == 0 and match.end() >= len(_plain(text).rstrip())  # the pattern takes it whole
    said = " ".join((text if whole else match.group()).split())[:200]
    return re.sub(r"(?:\s+[ye]|\s*,)\s+(?:s[ií]|no)\W*$", "", said, flags=re.IGNORECASE) or None


# what a free-text answer may end with before another detail's answer: "manchas de sudor y" por los dos lados
_JOINERS_AT_END_RE = re.compile(r"(?:[\s,;:]|\b(?:y|e|o|pero|aunque|tambien|solo|solamente|por|de|en|a|los|las|el|la)\b)+$", re.IGNORECASE)


def ends_before(value: str, others: Iterable[Detail]) -> str:
    """A free-text answer up to where what states one of `others` begins: "manchas de orina por los dos lados" is the stains'
    "manchas de orina" - "por los dos lados" says both sides."""
    flat = _plain(value)
    cut = min((found.start() for other in others for _, words in other.said_as for found in [words.search(flat)]
               if found and found.start() > 0), default=None)
    if cut is None:
        return value
    return _JOINERS_AT_END_RE.sub("", (value if len(flat) == len(value) else flat)[:cut]).strip() or value


_NO_WORDS = {"no", "sin", "ni", "nunca", "tampoco"}
_YES_WORDS = {"si", "con", "tiene", "tienen", "hay", "lleva"}
_WONT_GO = {"se", "sale", "salen", "salia", "ha", "han", "consigo", "conseguimos", "puedo", "podemos"}  # "La mancha no se quita": there is one
# "¿tienen algún día libre?" isn't about stains "de algún producto", nor "más de 90" (metres) about "chinches en más de una habitación"
_NOT_SUBJECT = {"tiene", "de", "del", "el", "la", "los", "las", "o", "u", "y", "un", "una", "en", "con", "sin",
                "algun", "alguna", "algunos", "algunas", "mas", "menos"}


def says_a_number(text: str) -> bool:
    """A number in it - in digits, or from two up in words ("son cuatro"): "una" alone is one of them, not how many."""
    return bool(re.search(r"\d", text)) or any(_NUMBER_WORDS.get(word, 0) > 1 for word in _words(text))


def _words(text: str) -> List[str]:
    return re.findall(r"\w+", _plain(text))


def _stem(word: str) -> str:
    """Singular, roughly: plazas -> plaza, sillones -> sillon."""
    if len(word) > 4 and word.endswith("es"):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _subject(detail: Detail) -> set:
    """What the detail is called - its label's words (or its own "words"), and those customers use for it
    ("also"): "número de plazas" -> plaza; "total de habitaciones" -> habitacion, dormitorio."""
    named = " ".join(detail.words) if detail.words else detail.label
    return {_stem(w) for w in _words(" ".join((named,) + detail.also)) if w not in _NOT_SUBJECT}


def subject(detail: Detail) -> set:
    return _subject(detail)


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


# a number with its decimals is one word: "2,10" is a length, not a 2 and a 10 - "1,35" isn't one room and 35 more
_TEXT_WORD_RE = re.compile(r"\d+(?:[.,']\d+)+|\w+")


def text_words(text: str) -> List[str]:
    """A text's words, plain (no accents, lower case), as the local reader sees them - a decimal is one ("2,10")."""
    return _TEXT_WORD_RE.findall(_plain(text))


# a place's metres: ten or more, whole, in metres - "unos 90 metros", "90 m2"; not a side ("12 metros de largo", "10 x 12 metros")
_PLACE_METRES_RE = re.compile(r"(?<![\d.,'])(?<![x*])(?<![x*] )(?<!por )[1-9]\d{1,3}\s*(?:m|mts?|mtrs?|metros?)(?:\s*(?:2\b|cuadrad[oa]s?\b))?"
                              r"(?![a-z\d])(?!\s*(?:x|\*|por\b|(?:de\s+)?(?:largo|largura|longitud|ancho|anchura|alto|fondo|diametro)\b))")


def without_measures(text: str, metres: bool = False) -> str:
    """`text`, plain, without what measures a thing - "2,10 de largo", "90 de fondo", "135 x 1,90", "210 cm", "1,35", "2 metros": no
    count is one ("Son 2,10" isn't two). `metres`: a place's metres stay ("unos 90 metros", "90 m2") - less than ten is a thing's."""
    plain = _plain(text)
    if not metres:
        return sizes.lengths_out(plain)
    kept = [match.group() for match in _PLACE_METRES_RE.finditer(plain)]
    rest = sizes.lengths_out(_PLACE_METRES_RE.sub(" \0 ", plain))  # set aside, then put back where each was: "135\n90 metros" keeps its line
    for said in kept:
        rest = rest.replace("\0", said, 1)
    return rest


def names_another(service_key: str, text: str, among: Optional[Iterable[str]] = None) -> bool:
    """`text` speaks of another item, or of what one of its details is about, in words that aren't the service's own: "No tiene
    manchas" to a mattress's list and the house's questions is the stains' no - not one to bedbugs in more than one room. Only
    the details of `among` (the items of the conversation; any, when not given) tell: "150, pis de gato, sí" to a mattress's list
    is the yes to both sides, a rug's urine or not."""
    own, _ = _words_of(service_key)
    others = {word for key in (SERVICES if among is None else among) if key != service_key and key in SERVICES
              for detail in SERVICES[key].details.values() for word in _subject(detail)}
    return any(_stem(word) in others and _stem(word) not in own for word in _words(text)) or any(
        key != service_key for key in detect_services(text))


def without_choices(service_keys: Iterable[str], text: str, among: Optional[Iterable[str]] = None) -> str:
    """`text`, plain, without the numbers said as one of those services' choices - "de 135", "135 cm", "1,35": a mattress's size -
    they aren't another item's to count: "Uno de 135 y otro de 90" leaves none for the house's metres and rooms. Not one said of the
    place of a job in play (`among`): "Una casa antigua de 150" is the house's."""
    plain = _plain(text)
    for key in service_keys:
        for detail in SERVICES[key].details.values():
            if detail.type != "choice":
                continue
            spans = [m.span() for choice in detail.choices if choice.isdigit() for m in re.finditer(_choice_at(choice), plain)
                     if _said_as_one(detail, plain, m) and not _said_of_another(key, plain, m.start(), among)]
            spans += [m.span() for _, words in detail.said_as for m in words.finditer(plain)]
            for start, end in spans:
                plain = plain[:start] + " " * (end - start) + plain[end:]
    return plain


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
    orines sí" - the "no" of the stains isn't the urine's. A part of the item (`part`) only has to be
    named: "un sofá cheslong de 3 plazas"."""
    subject = _subject(detail)
    if detail.part is not None:
        text = detail.part.sub(sorted(subject)[0], _plain(text))
    for clause in re.split(r"[,;.\n]|\by\b(?=\s+(?:no|si|sin|con)\b)", text.replace("+", " más ")):
        words = _words(clause)
        for i, word in enumerate(words):
            if _stem(word) not in subject:
                continue
            before, after = set(words[max(0, i - 3):i]), words[i + 1:i + 3]
            if after and after[0] in ("no", "tampoco") and set(after[1:]) <= _YES_WORDS:
                return False  # "Sí, tres plazas, chaise longue no tiene"
            if re.search(r"\b(?:no|tampoco) (?:tienen?|hay|llevan?)$", " ".join(words[i + 1:])):
                return False  # "Mancha como tal no tiene" - not "una mancha que no tiene arreglo"
            if before & _NO_WORDS:
                return False
            if before & (_YES_WORDS | {"mas", "y"}):
                return True
            if after and after[0] in ("no", "tampoco"):
                return after[1:] != [] and after[1] in _WONT_GO
            if after and after[0] in ("si", "tambien"):
                return True
            return True if detail.part is not None else None
    return None


def _said_by_itself(detail: Detail, text: str) -> Optional[bool]:
    """A yes/no with words of its own ("said_as"): "Son los tres iguales" -> True, "No, son distintos" -> False; denied, the other
    ("no son iguales")."""
    for clause in re.split(r"[,;.:\n]", _plain(text)):
        for value, words in detail.said_as:
            match = words.search(clause)
            if match:
                return (value == "true") != bool(set(re.findall(r"\w+", clause[:match.start()])[-3:]) & _NO_WORDS)
    return None


def mentions_subject(detail: Detail, text: str) -> bool:
    """The reply talks about what the detail is about ("una mancha de vino" - the stains)."""
    return bool({_stem(w) for w in _words(text)} & _subject(detail)) or bool(detail.part and detail.part.search(_plain(text)))


def stated_value(detail: Detail, text: str, alone: bool = True, among: Optional[Iterable[str]] = None) -> Any:
    """A value `text` states outright for `detail`, wherever it says it: one of its
    choices ("de 135", "de lana"), yes/no about it ("sin chaise"), or a number right
    before its own word ("3 plazas", "120 m²"). None otherwise - a bare "3", a "sí"
    or free text only answers a question we asked (answer_value) - nor for what they say
    they don't know ("No sé si tiene manchas"). Not `alone`, a choice that is a number
    counts only said as one (named_choices): "135" by itself is no more than a bare "3". `among`: the services in play
    (named_choices)."""
    if detail.type == "choice":
        named = named_choices(detail, certain(text), alone, among)
        return named[0] if len(named) == 1 else None
    if detail.type == "boolean":
        # a yes/no a number answers ("...en más de una habitación?") is said with a sí, a no or a
        # number - its words mentioned ("tiene 3 habitaciones") aren't a yes
        if detail.true_over is not None:
            return None
        said = _yes_no_about(detail, certain(text))
        return said if said is not None else _said_by_itself(detail, certain(text))
    if detail.type in ("integer", "number"):
        stated = _stated_number(detail, _words(text))
        return _stated_surface(detail, text) or (stated[1] if stated else None)
    owner = SERVICES.get(_OWNER.get(id(detail), ""))
    if detail.type == "text" and detail.answer is not None and (owner.may_ask(detail) if owner else detail.required):
        # "una alfombra de 2x3", "moqueta de color azul" - and what the list for no photo asks: "No tengo foto, tienen manchas de sudor"
        return _answer_in(detail, text)
    return None


def first_stated(detail: Detail, text: str, alone: bool = True, among: Optional[Iterable[str]] = None) -> Any:
    """stated_value - and of a choice named among others, the first one named: "Uno de 135 y otro de 90" states the mattresses'
    size as much as "De 135" does (which one each is, the pieces say: sizes_said)."""
    if detail.type == "choice":
        named = named_choices(detail, certain(text), alone, among)
        return named[0] if named else None
    return stated_value(detail, text, alone, among)


def _stated_number(detail: Detail, words: List[str]) -> Optional[Tuple[int, Any]]:
    """(where, value) of a number right before the detail's own word ("3 plazas") - not one that says where: "en más de una
    habitación", "en 2 habitaciones" are the rooms with bedbugs, not how many the house has."""
    subject = _subject(detail)
    for i in range(1, len(words)):
        if _stem(words[i]) in subject and not re.search(r"\ben(?: (?:mas|menos) de)?$", " ".join(words[max(0, i - 4):i - 1])):
            value = clean_value(detail, words[i - 1])
            if value is not None:
                return i, value
    return None


def _stated_surface(detail: Detail, text: str) -> Any:
    """"10 x 12 metros" for a detail in square metres: 120, not the 12 before its word. Less than 10 is a thing's, not the place's."""
    surface = sizes.square_metres(text) if "m2" in _subject(detail) else None
    return (int(surface) if detail.type == "integer" else surface) if surface and surface >= 10 else None


def stated_surface(detail: Detail, text: str) -> Any:
    return _stated_surface(detail, text)


_TIME_WORD_RE = re.compile(r"(?:anos?|mes(?:es)?|semanas?|dias?|horas?|minutos?)$")


@lru_cache(maxsize=None)
def _words_of(service_key: str) -> Tuple[frozenset, frozenset]:
    """The words a service's details go by (theirs and their questions'), and those the other services' details are named by."""
    own = frozenset(w for d in SERVICES[service_key].details.values() for w in _subject(d) | detail_words(d))
    others = frozenset(w for key, service in SERVICES.items() if key != service_key for d in service.details.values()
                       for w in _subject(d))
    return own, others


def counts_another(word: str, service_key: str) -> bool:
    """`word`, right after a number, says the number is of something else than the service's details: another item ("6 sillas"),
    another item's detail ("3 plazas"), a time ("hace 2 semanas") - not "90 metros" or "3 habitaciones" of the house."""
    if _TIME_WORD_RE.match(word) or any(key != service_key for key in detect_services(word)):
        return True
    own, others = _words_of(service_key)
    return _stem(word) not in own and _stem(word) in others


def stated_values(service_key: str, text: str, alone: bool = True, among: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """The details we may ask about a service that `text` states outright (stated_value) - the required ones, the answers the list
    for no photo asks for, and whether they're all alike. A number before a word two details share states neither: "3 habitaciones" -
    the house's, or those with chinches? `among`: the services in play (named_choices)."""
    found, numbers_at = {}, {}
    words = _words(text)
    service = SERVICES[service_key]
    for detail in service.details.values():
        if not detail.required and not (detail.type == "boolean" and detail.said_as) and not (
                detail.type == "text" and detail.answer is not None and service.may_ask(detail)):
            continue
        if detail.type in ("integer", "number"):
            stated, surface = _stated_number(detail, words), _stated_surface(detail, text)
            if surface:
                found[detail.key] = surface
            elif stated:
                found[detail.key] = stated[1]
                numbers_at.setdefault(stated[0], []).append(detail.key)
            continue
        value = stated_value(detail, text, alone, among)
        if value is not None:
            found[detail.key] = value
    for keys in numbers_at.values():
        if len(keys) > 1:
            for key in keys:
                del found[key]
    for key, value in found.items():  # "manchas de orina por los dos lados": the stains, and both sides
        if service.details[key].type == "text" and isinstance(value, str):
            found[key] = ends_before(value, [service.details[other] for other in found if other != key])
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


def answer_value(detail: Detail, text: str, among: Optional[Iterable[str]] = None) -> Any:
    """What a reply to our question says for `detail`: what it states outright,
    else a bare number or sí/no, or for a text detail the reply itself. None when
    it says nothing about it - "Este mes" gives no square metres, and raw words
    are never stored as a number, yes/no or choice. For the local reader, which
    only has the words; the AI's values come typed. `among`: the services in play (named_choices)."""
    value = stated_value(detail, text, among=among)
    if value is None and detail.type != "choice":
        value = clean_value(detail, text)
    if value is None and detail.type == "choice" and DONT_KNOW in detail.choices and dont_know(text):
        value = DONT_KNOW  # "No lo sé" to "¿Sabe de qué material es...?" - an answer, not asked again
    if value is None and detail.true_over is not None:  # "En dos" to "¿...en más de una habitación?": yes
        value = places_said(text)
    if value is None and detail.true_over is not None:
        words = text_words(text)  # "1,35" isn't a 1
        # "un"/"una" before a word is the article ("es un piso"), not a 1 ("solo en una"); a postal
        # code or the house's metres aren't a count of rooms
        numbers = [(i, n) for i, w in enumerate(words) for n in [number_word(w)] if n is not None and n <= 50
                   and not (w in ("un", "una", "uno") and i + 1 < len(words) and words[i + 1] not in ("y", "o"))]
        if numbers:
            value = above(detail, numbers[0][1], words[:numbers[0][0]])
    return value


def above(detail: Detail, number: int, before: List[str]) -> Optional[bool]:
    """A number as the answer to a yes/no a number answers ("¿...en más de una habitación?"): whether it's over the threshold - "en
    dos" is, "más de una" too; "menos de dos" isn't. None when it can't be told ("menos de cuatro")."""
    if before[-2:] == ["mas", "de"]:
        return number >= detail.true_over
    if before[-2:] == ["menos", "de"]:
        return False if number - 1 <= detail.true_over else None
    return number > detail.true_over


# the rooms of a home by name - where the bedbugs were found: "solo en el dormitorio", "en el salón y
# en el dormitorio" ("habitación" alone is any room: "tiene 3 habitaciones" names none)
_ROOM_RE = re.compile(r"\ben (?:el |la |los |las |mi |mis |un |una )?(dormitorio|salon|comedor|cocina|bano|aseo|estudio|"
                      r"despacho|pasillo|recibidor|terraza|sofa|cama|colchon|cuarto de \w+|habitacion de \w+)")


def places_said(text: str) -> Optional[bool]:
    """More than one room, from where they say the bedbugs are: "en todas", "en varias", "en las
    dos", "en el salón y en el dormitorio", "en el colchón también" (one more) -> True; "solo en el dormitorio", "solo en una", "en
    una" -> False. None when it says no such place ("tiene 3 habitaciones", "piso de 3 dormitorios")."""
    said = " ".join(_words(text))
    if re.search(r"\ben (?:todas|todos|varias|varios|ambas|ambos|toda la casa|las dos|los dos|casi todas|mas de \w+)\b", said):
        return True  # "en más de una", echoing the question, too
    rooms = {_stem(m.group(1)) for m in _ROOM_RE.finditer(said)}
    plain = _plain(text)  # "también en el colchón", "en el colchón también": one more place - not "solo en el colchón, también..."
    more = any(re.search(r"\b(?:tambien|ademas)\s+$", plain[:m.start()]) or re.match(r"\s+(?:tambien|ademas)\b", plain[m.end():])
               for m in _ROOM_RE.finditer(plain))
    if len(rooms) > 1 or more:
        return True
    if rooms or re.search(r"\b(?:solo|solamente|unicamente) en\b|\ben (?:una|uno)\b(?! (?:y|o)\b)", said):
        return False
    return None


def pest_places(text: str, asked: Iterable[str] = ()) -> List[str]:
    """Services named only as where the pest is - "tengo chinches en el colchón", "picaduras
    en la cama", or "Sí, en el colchón y en el sofá" to "¿Ha encontrado chinches en más de una habitación?" (`asked`: the services our
    last message asked about) - not something to clean: [] unless chinches are named, or asked about."""
    plain = _plain(text)
    if "bedbugs" not in detect_services(text) and "bedbugs" not in asked:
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


# "El sofá no", "el sofá no, gracias", "el sofá al final no", "el colchón no hace falta", "el sofá no lo quiero": they don't want it -
# not whatever else is denied of it: "Del sofá no tengo foto" took the sofa out of the request, and so did "no sé cuánto mide"
_DECLINED_AFTER_RE = re.compile(
    r"^\w+ (?:al final |por ahora |de momento )?(?:no|tampoco)(?=\W*$|[,.;:!)\n]| *(?:gracias|por ahora|de momento|al final|solo|que|y|pero)\b"
    r"| (?:(?:me|nos|lo|la|los|las) )*(?:hacen? falta|interesan?|quiero|queremos|quiere|necesito|necesitamos|hay que|es necesari|son necesari"
    r"|necesitan? (?:limp|lav)|(?:voy|vamos) a (?:limp|lav)|limpio|limpiamos))")


def declined(text: str) -> List[str]:
    """Services the customer says they don't want: "no quiero limpiar el colchón", "el sofá no"."""
    plain = _plain(text)
    out = []
    for start, key in mentions(text):
        before, after = plain[max(0, start - 40):start], plain[start:start + 50]
        of_it = re.search(r"\b(?:del|de (?:el|la|los|las|mi|mis))\s+$", before)  # "De la alfombra sí, del sofá no": its photo
        if re.search(r"\bno (?:quiero|queremos|necesito|necesitamos|hace falta|hay que)\b[^,.;]*$", before) or (
                not of_it and _DECLINED_AFTER_RE.search(after)):
            out.append(key)
    return out


DONT_KNOW = "no lo sabe"  # a choice of some details - and what the AI puts for one they say they don't know
# "No lo sé", "Las medidas no las sé", "No sé de qué material es", "No me acuerdo", "No la he medido", "Ni idea" - not
# "la mancha no se quita", "no se ve bien"
_DONT_KNOW_RE = re.compile(
    r"\b(?:no l[oae]s? (?:se|sabria|sabemos|recuerdo|tengo clar[oa]s?|(?:he|hemos) medido)|no (?:sabria|sabemos|recuerdo)|"
    r"no se(?= *(?:$|[.,;:!)\n]|(?:si|que|cual\w*|cuant\w+|como|donde|de|el|la|los|las|su|sus|exact\w+|muy|decir\w*|pero|ahora|porque|y)\b))|"
    r"no (?:me|nos) (?:acuerdo|acordamos)|ni idea|no tengo (?:ni )?idea|no estoy segur[oa]|desconozco)\b")


def dont_know(text: str) -> bool:
    return bool(_DONT_KNOW_RE.search(_plain(text)))


_CLAUSE_RE = re.compile(r"[,;.\n]|\b(?:pero|aunque)\b|\by\b(?=\s+(?:no|si|sin|con)\b)")


def unsure(text: str) -> List[str]:
    """The parts of a message that say they don't know: "Mide 2x3 pero no sé de qué material es" -> the second."""
    return [clause for clause in _CLAUSE_RE.split(text) if dont_know(clause)]


def certain(text: str) -> str:
    """... and the rest of it."""
    return ", ".join(clause.strip() for clause in _CLAUSE_RE.split(text) if not dont_know(clause)) if dont_know(text) else text


def about(detail: Detail, clause: str) -> bool:
    """`clause` is about the detail: it names it, or what it can be ("no sé si es lana o sintética")."""
    return mentions_subject(detail, clause) or (
        detail.type == "choice" and any(choice != DONT_KNOW for choice in named_choices(detail, clause)))


def short_value(detail: Detail, value: Any) -> Optional[str]:
    """How a value reads on the staff card - "3 plazas", "con chaise longue", "150 cm",
    "120 m²" (services.json "short"). A count of one goes without saying (None)."""
    if detail.key == "quantity" and value == 1:
        return None
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if detail.type == "boolean" and isinstance(value, bool) and detail.short:
        return detail.short[0] if value else detail.short[1]
    if value == DONT_KNOW:
        return f"{detail.label}: {value}"
    if detail.short and detail.type != "boolean":
        fixed = detail.short.replace("{}", "").strip(" :")
        if fixed and _plain(fixed) in _plain(str(value)):  # "de color gris" already says it: not "color de color gris"
            return str(value)
        if fixed and detail.type == "choice" and value not in detail.choices and not str(value).isdigit():
            return f"{detail.label}: {value}"  # one of their own: "medida (cm): king size", not "king size cm"
        return detail.short.format(value)
    shown = ("sí" if value else "no") if isinstance(value, bool) else value  # a yes/no kept as typed stays as typed
    return f"{detail.label}: {shown}"


def summary(service_key: str, values: Dict[str, Any], from_photo: List[str]) -> str:
    """One item's details for the staff card, short: what the customer said, then what
    their photo showed - "3 plazas, sin chaise longue; de la foto: color beige, suciedad alta"."""
    service = SERVICES[service_key]
    said, seen = [], []
    several = isinstance(values.get("quantity"), int) and values["quantity"] > 1
    for key, detail in service.details.items():  # in the catalog's order, not the order they came in
        if key in values and (key != "same" or several):  # one rug isn't "todos iguales"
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
