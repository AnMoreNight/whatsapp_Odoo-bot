"""Greeting + intake: find out what the customer wants cleaned and collect what
each service needs (services.json) before telling them we'll confirm."""

import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from app import locations, services
from app.conversation import Conversation, ServiceBlock
from app.faq import normalize_text as _normalize

_MADRID = ZoneInfo("Europe/Madrid")

ITEM_QUESTION = "¿Qué desea lavar?"
CITY_QUESTION = "¿En qué ciudad se encuentra?"
# the owner wants it on the summary card: urgent, or planned weeks ahead
WHEN_QUESTION = "¿Para cuándo lo necesitaría?"
# client's own wording for "we asked for a photo and it hasn't arrived yet"
# (config/client_reference.json: wording)
WAITING_PHOTO = "Quedamos a la espera de la foto para poderle brindar su presupuesto."
PHOTOS_QUESTION = ("¿Nos podría mandar fotos de lo que desea lavar ({items}), donde se vean bien "
                   "las dimensiones y el nivel de suciedad?")
# no "¡Perfecto!" anywhere - the client: "se usa mucho la palabra perfecto, no poner eso, que sea más natural"
INTAKE_RECEIVED_MESSAGE = "Muchas gracias. En breve le confirmamos todo."
INTAKE_RECEIVED_AFTER_PHOTO = "Gracias por la foto. En breve le confirmamos todo."  # the photo was the last thing missing


def _stems(words: str) -> frozenset:
    """Keyword sets are written as plain words and stemmed here, so they always
    match the current _normalize() - hand-written stems silently stopped
    matching once already when the stemming changed."""
    return frozenset(_normalize(words).split())


# any of these turns "<service> ..." into a specific question (price, duration,
# method...) for the FAQ to answer, instead of starting the intake
_QUESTION_STEMS = _stems("""
    precio precios presupuesto cuesta cuestan coste costo cuanto cuanta cuantos
    tarifa pago pagar factura iva metodo proceso funciona utilizan usan producto
    productos garantia seguro tiempo dura duracion tarda tardan demora mancha
    manchas olor cita reserva reservar cancelar hora horario domicilio
""")


def looks_like_order_intent(text: str) -> bool:
    """True if `text` names something to clean with no specific question
    attached. Only meaningful alongside services.detect_services()."""
    if "?" in text:
        return False
    return not (set(_normalize(text).split()) & _QUESTION_STEMS)


# asking what it costs IS asking for a quote: in the client's real conversations
# ("necesitamos presupuesto para limpieza de sofá", "¿qué precio tendría?") staff
# answer by collecting city/photo/details, not with a general price explanation
# (config/client_reference.json: conversations)
_PRICE_STEMS = _stems("precio precios presupuesto presupuestos cuesta cuestan costaria costo coste tarifa tarifas")


def asks_for_quote(text: str) -> bool:
    """True if `text` asks for a price/quote. Only meaningful alongside services.detect_services()."""
    return bool(set(_normalize(text).split()) & _PRICE_STEMS)


def spain_salutation() -> str:
    """Buenos días / Buenas tardes / Buenas noches by Spain's local clock."""
    hour = datetime.now(_MADRID).hour
    if 6 <= hour < 14:
        return "Buenos días"
    if 14 <= hour < 21:
        return "Buenas tardes"
    return "Buenas noches"


_SALUTATIONS = {"buenos dias": "Buenos días", "buen dia": "Buenos días",
                "buenas tardes": "Buenas tardes", "buenas noches": "Buenas noches"}


def greeting_opener(text: str = "") -> str:
    """"¡Hola! ¡Buenos días!" - with the customer's own salutation when they gave
    one ("hola, buenas tardes" isn't answered with "buenos días"), else Spain's clock."""
    plain = _plain(text)
    said = next((salutation for words, salutation in _SALUTATIONS.items() if words in plain), None)
    return f"¡Hola! ¡{said or spain_salutation()}!"


def _photo_shows(conversation: Conversation, service: str) -> bool:
    """Whether the customer's photos show this item: yes once a photo arrived -
    unless the photos were read and none of them shows it (a photo of the sofa
    isn't the armchairs', an empty room isn't the sofa). Unread photos count."""
    read = [r for r in conversation.photo_readings if r.get("summary") is not None]
    return conversation.photos > 0 and (not read or any(i["service"] == service for r in read for i in r["items"]))


def _missing(conversation: Conversation, block: ServiceBlock) -> List[str]:
    """Required details still to ask: what neither the customer said nor their photo
    showed (the AI's reading fills block.values first - apply_photo_readings). A photo
    that doesn't show the item is asked for once more, then left to staff."""
    service = services.get(block.service)
    missing = []
    for detail in service.details.values():
        if not detail.required:
            continue
        if detail.type == "photo":
            have = _photo_shows(conversation, block.service) or block.photo_reasked
        else:
            have = detail.key in block.values
        if not have:
            missing.append(detail.key)
    return missing


def next_question(conversation: Conversation) -> Optional[Tuple[str, List[List[str]]]]:
    """The next thing to ask - only what's still missing, one group of details
    per service - and the [service, detail] pairs it asks for. None once
    everything needed to quote is in."""
    parts, asking = [], []
    if not conversation.services:
        parts.append(ITEM_QUESTION)
    if not conversation.city:
        parts.append(CITY_QUESTION)
    waiting_photo = False
    plan = []  # (block, service, group, details to ask now)
    for block in conversation.services:
        service = services.get(block.service)
        missing = set(_missing(conversation, block))
        group = next((g for g in service.ask if missing & set(g.details)), None)
        if group is None:
            continue
        group_missing = [d for d in group.details if d in missing]
        # a photo already asked for isn't asked again while none has come - we just say we're
        # waiting for it; one that came but doesn't show this item is asked for again
        to_ask = [d for d in group_missing
                  if not (service.details[d].type == "photo" and d in block.asked and conversation.photos == 0)]
        waiting_photo = waiting_photo or len(to_ask) < len(group_missing)
        if to_ask:
            plan.append((block, service, group, to_ask))
    # several items needing a photo get one request for all of them, not one each
    photo_items = [s.label for _, s, _, to_ask in plan if any(s.details[d].type == "photo" for d in to_ask)]
    combine = len(photo_items) > 1
    for block, service, group, to_ask in plan:
        questions = [d for d in to_ask if not (combine and service.details[d].type == "photo")]
        if len(questions) < len(to_ask) and photo_items:
            parts.append(PHOTOS_QUESTION.format(items=", ".join(photo_items[:-1]) + " y " + photo_items[-1]))
            photo_items = []
        if group.text and questions == list(group.details):
            parts.append(group.text)
        else:
            parts.extend(service.details[d].question for d in questions)
        asking.extend([block.service, d] for d in to_ask)
    if waiting_photo:
        parts.append(WAITING_PHOTO)
    if not parts and conversation.services and not conversation.when_needed:
        parts.append(WHEN_QUESTION)  # last, once everything about the job itself is in
    return (" ".join(parts), asking) if parts else None


def record_asked(conversation: Conversation, question: str, asking: List[List[str]]) -> None:
    conversation.last_asked = question
    conversation.last_asked_at = time.time()
    conversation.last_asked_details = asking
    for service_key, detail in asking:
        block = conversation.block(service_key)
        if block and detail not in block.asked:
            block.asked.append(detail)
        elif block and detail == "photo" and conversation.photos > 0:
            block.photo_reasked = True  # asked again: their photos didn't show it


def resume_text(question: str) -> str:
    """Re-raises the pending question after an FAQ answer interrupted the intake."""
    if question == WAITING_PHOTO:
        return "Cuando pueda, envíenos la foto para poderle brindar su presupuesto."
    if question.startswith("¿"):
        question = "¿" + question[1].lower() + question[2:]
    return f"Por cierto, {question}"


@dataclass
class Extraction:
    """What one customer message told us."""
    city: Optional[str] = None
    province: Optional[str] = None  # the city's province, as the AI knows it - only a fallback
    postal_code: Optional[str] = None
    when_needed: Optional[str] = None
    services: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # service -> {detail: value}
    notes: Dict[str, str] = field(default_factory=dict)
    question: bool = False


def apply_extraction(conversation: Conversation, extraction: Extraction, add_services: bool = True) -> bool:
    """Record what a message told us. True if any of it is new - a correction
    ("ah no, estoy en Sevilla") counts too, so it reaches the request record."""
    changed = False
    if extraction.city:
        changed = changed or _plain(extraction.city) != _plain(conversation.city or "")
        conversation.city = extraction.city
    if extraction.province:
        conversation.province_hint = extraction.province
    if extraction.postal_code:
        changed = changed or extraction.postal_code != conversation.postal_code
        conversation.postal_code = extraction.postal_code
    if extraction.when_needed:
        changed = changed or _plain(extraction.when_needed) != _plain(conversation.when_needed or "")
        conversation.when_needed = extraction.when_needed
    for key, values in extraction.services.items():
        block = conversation.block(key)
        if block is None:
            if not add_services:
                continue
            block = ServiceBlock(service=key)
            conversation.services.append(block)
            changed = True
        block.named_by_photo = False
        for detail, value in values.items():
            if block.values.get(detail) != value:
                block.values[detail] = value
                if detail in block.from_photo:
                    # the customer says otherwise - their word now. The same value
                    # (said again, or the AI repeating what it was told) stays the photo's
                    block.from_photo.remove(detail)
                changed = True
        note = extraction.notes.get(key)
        if note and note not in block.notes:
            block.notes.append(note)
            changed = True
    # a service named after its photo arrived gets what the photo shows
    return apply_photo_readings(conversation) or changed


def apply_photo_readings(conversation: Conversation) -> bool:
    """What the customer's photos show fills in the details they haven't given -
    their own words always win. When they haven't said what they want cleaned and
    their photos show just one thing, that's it. True if anything was added."""
    changed = False
    if not conversation.services:
        shown = {item["service"] for reading in conversation.photo_readings for item in reading["items"]}
        if len(shown) == 1:
            conversation.services.append(ServiceBlock(service=shown.pop(), named_by_photo=True))
            changed = True
    for block in conversation.services:
        for reading in conversation.photo_readings:
            for item in reading["items"]:
                if item["service"] != block.service:
                    continue
                for detail, value in item["values"].items():
                    if detail not in block.values:  # the first photo that shows it
                        block.values[detail] = value
                        block.from_photo.append(detail)
                        changed = True
    return changed


_POSTAL_CODE_RE = re.compile(r"\b(?:0[1-9]|[1-4]\d|5[0-2])\d{3}\b")


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower().strip()


def _mentioned_in(value: str, text: str) -> bool:
    value, text = _plain(value), _plain(text)
    return bool(value) and fuzz.partial_ratio(value, text) >= 80


def extraction_from_ai(parsed: dict, text: str) -> Extraction:
    """The AI's answer, checked against the catalog - unknown services/details,
    badly typed values, and a city the customer didn't actually write are dropped."""
    extraction = Extraction(question=parsed.get("pregunta") is True)
    city = parsed.get("ciudad")
    if isinstance(city, str) and _mentioned_in(city, text):
        extraction.city = city.strip()
    postal_code = parsed.get("codigo_postal")
    if isinstance(postal_code, str) and _POSTAL_CODE_RE.fullmatch(postal_code.strip()) and postal_code.strip() in text:
        extraction.postal_code = postal_code.strip()
    if isinstance(parsed.get("provincia"), str):
        extraction.province = locations.canonical_province(parsed["provincia"])  # must be a real province
    when = parsed.get("cuando")
    if isinstance(when, str) and when.strip():
        extraction.when_needed = when.strip()[:120]
    for item in parsed.get("servicios") or []:
        if not isinstance(item, dict) or item.get("servicio") not in services.SERVICES:
            continue
        service = services.get(item["servicio"])
        values = extraction.services.setdefault(service.key, {})
        data = item.get("datos") if isinstance(item.get("datos"), dict) else {}
        for key, value in data.items():
            detail = service.details.get(key)
            if detail is None or detail.type == "photo":
                continue
            cleaned = services.clean_value(detail, value)
            if cleaned is not None:
                values[key] = cleaned
        if isinstance(item.get("notas"), str) and item["notas"].strip():
            extraction.notes[service.key] = item["notas"].strip()[:300]
    return extraction


def photo_reading_from_ai(parsed: Optional[dict]) -> dict:
    """The AI's reading of a photo, checked against the catalog - unknown services,
    details a photo can't show (services.json "from_photo") and values that aren't
    one of the detail's own are dropped. None (no reading) is kept as a photo that
    couldn't be read, so staff know to look at it themselves."""
    if parsed is None:
        return {"summary": None, "analysis": None, "items": []}
    items: Dict[str, Dict[str, Any]] = {}
    for item in parsed.get("articulos") or []:
        if not isinstance(item, dict) or item.get("servicio") not in services.SERVICES:
            continue
        service = services.get(item["servicio"])
        values = items.setdefault(service.key, {})
        data = item.get("datos") if isinstance(item.get("datos"), dict) else {}
        for key, value in data.items():
            detail = service.details.get(key)
            if detail is None or not detail.from_photo:
                continue
            cleaned = services.clean_value(detail, value)
            if cleaned is not None and (detail.type != "choice" or cleaned in detail.choices):
                values.setdefault(key, cleaned)
    summary = parsed.get("resumen")
    if not (isinstance(summary, str) and summary.strip()):
        summary = ", ".join(services.get(key).label for key in items) or "sin descripción"
    analysis = parsed.get("analisis") if isinstance(parsed.get("analisis"), str) else None
    return {"summary": summary.strip()[:600],  # on the card
            "analysis": analysis.strip()[:2000] if analysis else None,  # the full look, kept with the request
            "items": [{"service": k, "values": v} for k, v in items.items()]}


_CITY_AFTER_RE = re.compile(
    r"\b(?:(?P<said>estoy en|estamos en|vivo en|vivimos en|resido en|soy de|somos de)|en)\s+"
    r"(?P<town>[^\W\d_][^,.;:!?¡¿\n]*)", re.IGNORECASE,
)
# "en el tejado", "en la cama", "en mi casa" - a place, but not a town
_NOT_A_TOWN = {"el", "la", "los", "las", "un", "una", "unos", "unas", "mi", "mis", "su", "sus", "casa"}
_NAME_PARTICLES = {"de", "del", "la", "las", "los", "el", "y"}  # "Villanueva de la Reina", "Villanueva del Río y Minas"


def _town_length(words: List[str], said: bool) -> int:
    """How many of `words` (what follows "en") name the town: the longest run
    that's a town in locations.json, however it's written ("cordoba para el
    lunes"); otherwise a capitalised name ("Villanueva de Algaidas para el
    sábado"), or all of it after "vivo en"/"estoy en". 0 if no town: "en dos
    semanas", "en la cama"."""
    for n in range(len(words), 0, -1):
        if locations.find_municipality(" ".join(words[:n])):
            return n
    if words[0][0].isupper():  # a proper name, article included: "La Rinconada", "El Viso"
        n = 1
        while n < len(words):
            after = n
            while after < len(words) and words[after].lower() in _NAME_PARTICLES:
                after += 1
            if after == len(words) or not words[after][0].isupper():
                break
            n = after + 1
        return 0 if n == 1 and words[0].lower() in _NOT_A_TOWN else n
    if words[0] in _NOT_A_TOWN:
        return 0
    return len(words) if said else 0


def _find_city(text: str) -> Tuple[Optional[str], str]:
    """The town after "en ..."/"vivo en ...", and the text without that part."""
    for match in reversed(list(_CITY_AFTER_RE.finditer(text))):
        words = match.group("town").split()
        n = _town_length(words, said=bool(match.group("said")))
        if n:
            known = locations.find_municipality(" ".join(words[:n]))
            town = known["name"] if known else " ".join(words[:n])
            return town, text[:match.start()] + text[match.end():]
    return None, text


def _known_town(text: str) -> Tuple[Optional[str], str]:
    """A town from locations.json written without "en", in a reply to our city
    question: the whole reply ("Alcalá de Guadaira (Sevilla)") or one part of it
    ("Un sofá, Córdoba"). A part naming a service is never read as a town -
    there's a Silla in Valencia."""
    for part in [text] + re.split(r"[,;.\n]", text):
        part = part.strip()
        if not part or services.detect_services(part):
            continue
        match = locations.find_municipality(part)
        if match:
            return match["name"], text.replace(part, " ", 1)
    return None, text


def _segments(sentence: str) -> List[Tuple[str, str]]:
    """A sentence split at each service it names, each part about that service:
    "un sofá de tres plazas y dos sillones de una plaza" -> sofa: "un sofá de tres
    plazas y dos", armchair: "sillones de una plaza"."""
    found = services.mentions(sentence)
    cuts = [0] + [start for start, _ in found[1:]] + [len(sentence)]
    return [(key, sentence[cuts[i]:cuts[i + 1]]) for i, (_, key) in enumerate(found)]


_YES_WORDS, _NO_WORDS = {"si", "claro"}, {"no"}


def _lone_yes_no(text: str) -> Optional[bool]:
    """The one sí/no in a short reply that answers several questions at once:
    "3 y sí" to "¿Cuántas plazas tiene y tiene chaise longue?". "No sé" isn't a no."""
    words = re.findall(r"\w+", _plain(text))
    if len(words) > 6 or ("no" in words and ({"se", "sabe", "seguro"} & set(words))):
        return None
    yes, no = bool(_YES_WORDS & set(words)), bool(_NO_WORDS & set(words))
    return True if yes and not no else False if no and not yes else None


def answers_yes_no(conversation: Conversation, text: str) -> bool:
    """A "sí" / "claro" / "no" right after we asked a yes/no question is its answer -
    not an acknowledgement to let pass ("sí" is one, said to anything else)."""
    if not conversation.is_collecting() or _lone_yes_no(text) is None:
        return False
    for service_key, detail_key in conversation.last_asked_details:
        block = conversation.block(service_key)
        if (services.get(service_key).details[detail_key].type == "boolean"
                and block is not None and detail_key not in block.values):
            return True
    return False


def _read_about(extraction: Extraction, service_key: str, text: str,
                asked: List[services.Detail], remark: bool) -> None:
    """What `text` says about one service: the details it states outright ("3
    plazas", "sin chaise", "de 135") and the asked ones it answers ("3", "no",
    "gris", "3 y sí"). Saying none of that, it's a `remark` if it names an item already in
    the request ("el sofá no se aprecia bien") - a note, and the question stays open."""
    values = extraction.services.setdefault(service_key, {})
    stated = services.stated_values(service_key, text)
    for key, value in stated.items():
        values.setdefault(key, value)
    answered = False
    yes_no_asked = [d for d in asked if d.type == "boolean"]
    for detail in asked:
        value = values.get(detail.key)
        if value is None:
            value = services.answer_value(detail, text)
        if value is None and detail.type == "boolean" and len(yes_no_asked) == 1:
            value = _lone_yes_no(text)
        if value is not None:
            values[detail.key] = value
            answered = True
    if remark and not stated and not answered:
        extraction.notes[service_key] = text.strip(" ,.;:-")[:300]


def _only_service(open_details: Dict[str, List[services.Detail]], reply: str, read) -> Optional[Tuple[str, dict]]:
    """The one asked-about service `read` finds values for in `reply`, if exactly one."""
    hits = {}
    for key, details in open_details.items():
        values = {d.key: v for d in details for v in [read(d, reply)] if v is not None}
        if values:
            hits[key] = values
    return next(iter(hits.items())) if len(hits) == 1 else None


_TIME_WORDS = frozenset("""
    hoy manana pasado lunes martes miercoles jueves viernes sabado domingo finde semana semanas mes meses
    urgente urgencia prisa antes pronto ya cuando hueco dia dias momento enero febrero marzo abril mayo junio
    julio agosto septiembre octubre noviembre diciembre today tomorrow week asap
""".split())


def _mentions_time(text: str) -> bool:
    """"el lunes", "lo antes posible", "el 20", "15/12" - a when, not a detail."""
    plain = _plain(text)
    return bool(set(re.findall(r"\w+", plain)) & _TIME_WORDS
                or re.search(r"\b\d{1,2}[/-]\d{1,2}\b|\b(?:el|dia)\s+\d{1,2}\b", plain))


def read_locally(text: str, conversation: Conversation) -> Extraction:
    """Rule-based reading, for when the AI isn't available: services and counts
    by keyword, the town, details stated outright anywhere ("sofá de 3 plazas sin
    chaise"), and the reply as the answer to the details we just asked for. Only
    values that fit a detail are stored - raw words never go into a number, yes/no
    or choice; a reply that answers nothing leaves the question open."""
    extraction = Extraction(question="?" in text)
    named = services.detect_services(text)
    for key in named:
        values = extraction.services.setdefault(key, {})
        quantity = services.quantity_before(text, key)
        if quantity and "quantity" in services.get(key).details:
            values["quantity"] = quantity

    city, rest = None, text
    if conversation.city is None:  # a regex guess never overwrites a known city
        city, rest = _find_city(text)
        if city is None and CITY_QUESTION in conversation.last_asked and not extraction.question:
            city, rest = _known_town(text)
        if city is None and conversation.last_asked == CITY_QUESTION and len(text.split()) <= 4 and not extraction.question:
            city, rest = text.strip(), ""  # we only asked for the city, so a short answer is the city
    extraction.city = city
    postal_code = _POSTAL_CODE_RE.search(text)
    extraction.postal_code = postal_code.group() if postal_code else None

    new_services = [key for key in named if conversation.block(key) is None]
    if conversation.last_asked == WHEN_QUESTION and not extraction.question and not new_services:
        # we only asked when, so the reply is the answer - unless it's about the item
        # ("son 6 plazas", "el sofá no se aprecia bien") and says no time: that's a detail
        # or a remark, read below, and the question stays open. A new request isn't one either
        about_item = bool(named) or any(services.stated_values(b.service, text) for b in conversation.services)
        if not about_item or _mentions_time(text):
            extraction.when_needed = text.strip()[:120]
            return extraction

    answer = rest.strip(" ,.;:-")
    if extraction.question or not re.search(r"\w", answer):
        return extraction
    open_details: Dict[str, List[services.Detail]] = {}  # asked and still missing, per service
    for service_key, detail_key in conversation.last_asked_details:
        detail = services.get(service_key).details[detail_key]
        block = conversation.block(service_key)
        if detail.type != "photo" and block is not None and detail_key not in block.values:
            open_details.setdefault(service_key, []).append(detail)

    # each sentence is about the services it names; the ones naming none answer what we asked
    unnamed = []
    for sentence in filter(None, (s.strip(" ,") for s in re.split(r"[.;!\n]+", answer))):
        segments = _segments(sentence)
        if not segments:
            unnamed.append(sentence)
        for service_key, segment in segments:
            _read_about(extraction, service_key, segment, open_details.get(service_key, []),
                        remark=conversation.block(service_key) is not None)
    if unnamed and not open_details and len(conversation.services) == 1:
        # nothing asked about the item, but there's only one: what the reply states is about it ("son 6 plazas")
        _read_about(extraction, conversation.services[0].service, " ".join(unnamed), [], remark=False)
        return extraction
    if not unnamed or not open_details:
        return extraction
    reply = " ".join(unnamed)
    if len(open_details) == 1:
        service_key, asked = next(iter(open_details.items()))
        _read_about(extraction, service_key, reply, asked, remark=False)
        return extraction
    # asked about several services: the one the reply can only be about - by what it
    # states outright ("de 135" is a mattress size), else by the kind of answer ("sí")
    found = _only_service(open_details, reply, services.stated_value) or _only_service(
        open_details, reply, lambda d, t: services.answer_value(d, t) if d.type != "text" else None)
    if found:
        extraction.services.setdefault(found[0], {}).update(found[1])
    return extraction


def describe_for_ai(conversation: Conversation) -> str:
    """What's already known, so the AI attaches answers to the right service."""
    parts = []
    for block in conversation.services:
        known = ", ".join(f"{k}={v}" for k, v in block.values.items()) or "sin datos aún"
        parts.append(f"{block.service} ({known})")
    services_text = "; ".join(parts) or "ninguno"
    return (f"Servicios en curso: {services_text}. Ciudad: {conversation.city or 'desconocida'}. "
            f"Para cuándo: {conversation.when_needed or 'desconocido'}.")
