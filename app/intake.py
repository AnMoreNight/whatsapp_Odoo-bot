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
from app.faq import EVERYDAY_WORDS, is_acknowledgement
from app.faq import normalize_text as _normalize

_MADRID = ZoneInfo("Europe/Madrid")

ITEM_QUESTION = "¿Qué desea lavar?"
CITY_QUESTION = "¿En qué ciudad se encuentra?"
# "En Málaga" - many say the province's city and live in a town far from it (the client:
# "muchos dicen soy de Málaga pero luego son de un pueblo lejano"; the price sheet's prices
# are from its main cities), so they're asked, in the client's words
TOWN_QUESTION = "¿Usted se encuentra en la ciudad o en algún pueblo?"
WHICH_TOWN_QUESTION = "¿En qué pueblo se encuentra?"  # "En un pueblo" - which one
PROVINCE_TOWN_QUESTION = "¿En qué pueblo o ciudad se encuentra?"  # a province with no city of its name: "Asturias"
# "¿Para cuándo lo necesitaría?" isn't asked: "se suele preguntar más adelante cuando ya el
# cliente acepta la propuesta" (client feedback, 2026-11-21) - staff ask it. Said unasked, it's kept.
# client's own wording for "we asked for a photo and it hasn't arrived yet"
# (config/client_reference.json: wording)
WAITING_PHOTO = "Quedamos a la espera de la foto para poderle brindar su presupuesto."
PHOTOS_QUESTION = ("¿Nos podría mandar fotos de lo que desea lavar ({items}), donde se vean bien "
                   "las dimensiones y el nivel de suciedad?")
# no "¡Perfecto!" anywhere - the client: "se usa mucho la palabra perfecto, no poner eso, que sea más natural".
# The personalised quote comes next - the client's own line (2026-12-01): "En breve le daremos su
# presupuesto personalizado", which replaces "Muchas gracias. En breve le confirmamos todo" ("Quitar la frase")
METHOD_OUTRO = "En breve le daremos su presupuesto personalizado."
INTAKE_RECEIVED_MESSAGE = f"Muchas gracias. {METHOD_OUTRO}"
INTAKE_RECEIVED_AFTER_PHOTO = f"Gracias por la foto. {METHOD_OUTRO}"  # the photo was the last thing missing
# when the client's message about their method follows (services.json "process_info"), the
# closing leads into it instead, and METHOD_OUTRO follows the method text - the client: "La
# frase de muchas gracias en breve le confirmamos todo no me gusta. Yo pondría: A
# continuación le dejo la información de nuestro método de trabajo" (2026-12-01)
METHOD_INTRO = "A continuación le dejo la información de nuestro método de trabajo."
METHOD_INTRO_AFTER_PHOTO = f"Gracias por la foto. {METHOD_INTRO}"

# a question that follows another sentence starts a line of its own, and so does a sentence
# that follows a question: "¿Cuántos metros tiene su casa? ¿Cuántas habitaciones tiene?" ->
# two lines; "Muy bien. Vamos a revisar..." stays one (no question in it)
_QUESTION_BREAK = re.compile(r"(?<=[.?!])[ \t]+(?=¿)|(?<=\?)[ \t]+(?=[A-ZÁÉÍÓÚÑ¡])")


class Line(str):
    """A line as the client wrote it - lines() doesn't split it at its questions."""


def lines(*parts: str) -> str:
    """A reply of ours laid out as the client wants it (2026-12-01: "que sea todo con enter
    y no todas las preguntas seguidas"): each part - the greeting, an opener, a question -
    on its own line, and every question on a line of its own, also inside one part
    ("¿Cuántos metros tiene su casa? ¿Cuántas habitaciones tiene? ..."). A part laid out
    already - with line breaks of its own, as the client wrote the bedbug questions ("¿Cuántos
    metros tiene su casa? ¿Y cuántas habitaciones?" on one line) - keeps its lines. Only for
    the bot's own wording: the client's FAQ answers and texts are sent as written."""
    out = []
    for part in parts:
        if not part or not part.strip():
            continue
        if isinstance(part, Line):
            out.append(part.strip())
        elif "\n" in part.strip():
            out.extend(line.strip() for line in part.strip().split("\n") if line.strip())
        else:
            out.extend(piece for piece in _QUESTION_BREAK.split(part.strip()) if piece)
    return "\n".join(out)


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


_PRICE_STEMS |= _stems("cobrar cobrais cobran cobra")  # "¿cuánto me cobráis?"
# "¿cuánto es?", "¿cuánto sería?", "¿cuánto me sale?" - "cuánto" alone could be "¿cuánto tarda?"
_HOW_MUCH_RE = re.compile(r"\bcuanto (?:me |nos |le )?(?:es|seria|sale|saldria|vale|valdria)\b")


# a company asking - the client follows those up in Odoo's CRM ("propuestas de clientes (empresas)")
_BUSINESS_RE = re.compile(r"\b(?:empresas?|negocios?|oficinas?|local(?:es)? comercial(?:es)?|hotel(?:es)?|"
                          r"hostal(?:es)?|restaurantes?|despachos?|clinicas?|comunidad de (?:vecinos|propietarios))\b")


def mentions_business(text: str) -> bool:
    """"Somos una empresa", "la moqueta de la oficina", "un hotel" - a company's request."""
    return bool(_BUSINESS_RE.search(_plain(text)))


# work outside the catalogue, for when the AI can't tell it ("servicio": "other"): a cleaning verb and, right after
# it or further on in its list, something we have no entry for - "limpiar: 6 ventanas, ... y el horno", "el sofá y la
# cocina". Not where an item is ("el sofá de la cocina", "limpieza en casa")
_DETERMINERS = (r"(?:(?:el|la|los|las|un|una|unos|unas|mi|mis|su|sus|nuestra|nuestro|toda|todo|todas|todos|varias|varios|"
                r"\d+|dos|tres|cuatro|cinco|seis|siete|ocho|diez)\s+)*")
_OTHER_THINGS = (r"(?:ventan\w+|cristal(?:es|eras?)?|persianas?|cortinas?|estor(?:es)?|toldos?|muebles|cocinas?|hornos?|"
                 r"neveras?|frigorificos?|campanas?|electrodomesticos|banos?|azulejos|suelos?|parquet|escaleras?|portal(?:es)?|"
                 r"garajes?|trasteros?|fachadas?|piscinas?|jardin(?:es)?|coches?|furgonetas?|autocaravanas?|casas?|pisos?|"
                 r"apartamentos?|viviendas?|chalets?|oficinas?|locales|local|naves?|lamparas?|paredes)\b"
                 r"(?!\s+(?:es|esta|estan|son|tiene|tienen|queda|donde|que)\b)")  # "limpiar el sofá, el piso es un tercero"
_OTHER_CLEANING_RE = re.compile(
    rf"\b(?:limpi(?:ar\w*|en?|an?|ais|amos|eza|ezas)|lav(?:ar\w*|en?|an?|ais|ado))\b(?:(?:\s+(?:a fondo|general|completa|integral|tambien|"
    rf"ademas|de|del))*|[^.?!\n]*?(?:,|:|\by|\be|\bmas))\s*(?P<what>{_DETERMINERS}{_OTHER_THINGS}[^.?!\n]*)")
# other trades, asked of us ("¿tapizan sofás?", "¿cuánto cuesta tapizar...?" - not "antes de tapizarlo me gustaría
# limpiarlo", "queda pintar"), and pests named with none of ours ("¿son chinches o pulgas?" is about bedbugs)
_OTHER_TRADE_RE = re.compile(
    r"(?:\b(?:quiero|queria|quisiera|queremos|necesito|necesitamos|me gustaria|cuesta|costaria|vale|cobran|cobrais|pueden|"
    r"podeis|podrian|podriais|precio|presupuesto)(?: de| por| para)? |\b(?=(?:tapizan|tapizais|pintan|pintais|pulen|pulis|"
    r"fumigan|fumigais)\b))(?P<what>(?:tapiz|retapiz|pint|puli|pule|abrillant|desatasc|fumig)\w+\b[^.?!\n]*)")
_OTHER_PESTS_RE = re.compile(r"\b(?P<what>(?:cucarachas?|pulgas|hormigas|ratones|ratas|termitas|carcoma|avispas|garrapatas)\b[^.?!\n]*)")


def other_work(text: str) -> Optional[str]:
    """The work outside the catalogue a message asks for, in the customer's words, by the words
    above - None when it asks for none. An item of ours named after it isn't part of it."""
    folded = "".join(unicodedata.normalize("NFKD", c)[:1].lower()[:1] or c for c in text)  # as long as `text`
    ours = services.detect_services(text)
    found = None if any(services.get(key).whole_place for key in ours) else _OTHER_CLEANING_RE.search(folded)
    cut = [start for start, _ in services.mentions(text)] if found else []
    if not found:
        found = _OTHER_TRADE_RE.search(folded) or (None if ours else _OTHER_PESTS_RE.search(folded))
    if not found:
        return None
    start = found.start("what")
    end = min([found.end("what")] + [at for at in cut if at > start])
    return re.sub(r"(?:[\s,;:]|\by|\be|\b(?:un|una|unos|unas|el|la|los|las|mi|mis)|\d+)+$", "", text[start:end]).strip()[:200] or None


def settle_other_work(conversation: Conversation, extraction: "Extraction", text: str) -> None:
    """Work outside the catalogue named in a job that takes in the whole place (services.json
    "whole_place": the windows in an end-of-works cleaning, the curtains the bugs are in) is
    part of that job: a note on it, not something for a specialist."""
    what = extraction.services.get(services.OTHER, {}).get("what")
    collecting = [b.service for b in conversation.services] if conversation.is_collecting() else []
    whole = next((key for key in [*extraction.services, *services.detect_services(text), *collecting]
                  if services.get(key).whole_place), None)
    if what and whole:
        del extraction.services[services.OTHER]
        extraction.services.setdefault(whole, {})
        if not services.says_already(extraction.notes.get(whole), what):
            extraction.notes[whole] = "; ".join(filter(None, [extraction.notes.get(whole), what]))[:300]


_START_WORDS = frozenset("""
    hola buenas buenos buen dia dias tardes noches muy que tal queria quisiera quiero queriamos me nos gustaria
    podrian podria pueden puede podeis pedir pedirles solicitar hacer saber consultar preguntar informacion info
    informarme informacio presupuesto presupuestos precio precios tarifa tarifas servicio servicios hacen ofrecen
    teneis tienen un una unos unas el la los las de del sobre para por favor porfa gracias y o a darme dar mas
""".split())
_START_TOPICS = frozenset({"informacion", "info", "informarme", "informacio", "presupuesto", "presupuestos", "precio",
                           "precios", "tarifa", "tarifas", "servicio", "servicios"})


def asks_to_start(text: str) -> bool:
    """A request for information or a quote that names nothing yet ("Buenos días, quería
    información", "Quiero presupuesto", "¿Qué servicios hacen?"): answered as staff do,
    asking what to clean and where - not the FAQ's guess, nor "no le he entendido"."""
    words = set(re.findall(r"[a-z]+", _plain(text)))
    return bool(words & _START_TOPICS) and words <= _START_WORDS and not services.detect_services(text)


# asking what we need to know for the quote: "¿Qué necesitáis saber?", "¿Qué datos os mando?"
_WHAT_NEEDED_RE = re.compile(r"\bque (?:necesit\w+|hace falta|datos|informacion|tengo que (?:mandar|enviar|decir))\b")


def asks_to_start_loosely(text: str) -> bool:
    """The start of a request worded in a way asks_to_start's words don't cover - for when
    nothing else answered the message (no FAQ answer, nothing to clean named) and the AI can't
    judge it (ai_asks_to_start): a word for a quote or information ("Me gustaría tener un
    presupuesto"), or asking what we need to know ("¿Qué necesitáis saber?")."""
    plain_text = _plain(text)
    return bool(set(re.findall(r"[a-z]+", plain_text)) & _START_TOPICS) or bool(_WHAT_NEEDED_RE.search(plain_text))


def asks_for_quote(text: str) -> bool:
    """True if `text` asks for a price/quote. Only meaningful alongside services.detect_services()."""
    return bool(set(_normalize(text).split()) & _PRICE_STEMS) or bool(_HOW_MUCH_RE.search(_plain(text)))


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
    """"Buenas noches," - on a line of its own, as the client writes it (2026-12-01: "Buenas
    noches, / ¿En qué ciudad se encuentra? / ..."; it was "¡Hola! ¡Buenas noches!") - with the
    customer's own salutation when they gave one ("hola, buenas tardes" isn't answered with
    "buenos días"), else Spain's clock."""
    plain = _plain(text)
    said = next((salutation for words, salutation in _SALUTATIONS.items() if words in plain), None)
    return f"{said or spain_salutation()},"


_GREETING_LINE_RE = re.compile(r"^(Buenos días|Buenas tardes|Buenas noches),(\n|$)")


def is_greeting(text: str) -> bool:
    """Whether a reply of ours opens with the greeting (greeting_opener)."""
    return bool(_GREETING_LINE_RE.match(text or ""))


# a message opening with one of these is greeted back, whatever the reply is - as the
# client's staff do ("Hola, ¿hacen factura?" -> "Buenas tardes, / Sí, ...")
_GREETING_OPENINGS = {"hola", "buenas", "buenos dias", "buen dia", "muy buenas", "hey", "hi", "hello"}


def opens_with_greeting(text: str) -> bool:
    words = [re.sub(r"(\w)\1+", r"\1", w) for w in re.findall(r"[a-z]+", _plain(text))]  # "holaaa" -> "hola"
    return any(" ".join(words[:n]) in _GREETING_OPENINGS for n in (1, 2))


def hello_back(text: str) -> str:
    """The greeting to open the reply with - "" unless the customer's message opens with one."""
    return greeting_opener(text) if opens_with_greeting(text) else ""


# what an item's photos still lack (photo_need) - each asked for in its own words (_photo_again)
PHOTO_MISSING = "missing"  # none of their photos shows it: none came yet, or they show something else
PHOTO_UNCLEAR = "unclear"  # it's in them, but none shows it whole and clearly: cut off, covered, a close-up, dark, blurry
PHOTO_SAME = "same"  # shown whole, but fewer of them than they have: whether they're all alike
PHOTO_REST = "rest"  # they aren't all alike: a photo of the others
_PHOTO_PROBLEMS = ("oscura", "borrosa")  # what the AI says of a photo that came out badly (ai_read_photo "problema")

# the client (2026-12-08), on "dos sofás" and one photo: "Hay que preguntar si los dos sofás son iguales o no";
# and on one that cuts the sofa off: "Debe de pedir foto de los dos sofás y que se vea sofá completo para ver las
# dimensiones"
SAME_QUESTION = "¿{items} son iguales?"  # "¿Los dos sofás son iguales?"
PHOTO_AGAIN = ("¿Nos podría mandar otra foto{how} donde se vea {item} {whole}, para ver bien las dimensiones "
               "y el nivel de suciedad?")
PHOTOS_AGAIN = ("¿Nos podría mandar fotos{how} de {items}, donde se vean {whole}, para ver bien las dimensiones "
                "y el nivel de suciedad?")
PHOTO_REST = "¿Nos podría mandar también una foto {other}?"  # "del otro sofá"
PHOTOS_REST = "¿Nos podría mandar también fotos de {others}?"  # "de los otros dos sofás"
_HOW = {"oscura": (" con más luz,", " con más luz"), "borrosa": (" más nítida,", " más nítidas")}
_NUMBER_NAMES = {2: "dos", 3: "tres", 4: "cuatro", 5: "cinco", 6: "seis", 7: "siete", 8: "ocho", 9: "nueve", 10: "diez"}


def _photo_detail(service_key: str) -> Optional[services.Detail]:
    """The item's photo, when it can't be quoted without one."""
    return next((d for d in services.get(service_key).details.values() if d.type == "photo" and d.required), None)


def _photo_count(conversation: Conversation, block: ServiceBlock, as_sent: bool = False) -> Tuple[int, int, Optional[str]]:
    """(how many of the item the customer's photos show, how many of those whole and clear, the
    problem of the latest photo of it - "oscura", "borrosa" or None), from what the AI read in
    each photo. A photo sent after we asked again for one counts as it is - staff judge it -
    unless `as_sent`: what the photos really show, for the card."""
    since = None if as_sent or not block.photo_reasked else block.photos_at_reask
    shown = seen = 0
    problem = None
    for reading in conversation.photo_readings:
        if reading.get("summary") is None:
            continue
        for item in reading["items"]:
            if item["service"] != block.service:
                continue
            units = item.get("units", 1)  # a reading kept before units were: one, whole
            shown += units
            problem = reading.get("problem")
            if since is not None and reading.get("n", 0) > since:
                seen += units
            elif problem is None:
                seen += item.get("whole", units)
    return shown, seen, problem


def photo_need(conversation: Conversation, block: ServiceBlock) -> Optional[str]:
    """What the customer's photos still lack for this item (PHOTO_*), None once they're enough
    to quote it - or it needs none, or they can't send one ("No tengo foto": staff judge
    without it). The AI's reading of each photo says which items it shows, how many of each,
    how many of those whole - nothing cut off by the frame or covered - and whether it came out
    dark or blurry. A photo that doesn't serve is asked for again once; one sent after that is
    taken as it is, staff judge it - never a third request. Photos the AI couldn't read (no
    AI) count as showing all of it."""
    photo = _photo_detail(block.service)
    if photo is None or photo.key in block.unknown:
        return None
    if conversation.photos == 0:
        return PHOTO_MISSING
    if not any(r.get("summary") is not None for r in conversation.photo_readings):
        return None  # none read: staff look at them
    resent = block.photo_reasked and conversation.photos > block.photos_at_reask  # sent after we asked again
    shown, seen, _ = _photo_count(conversation, block)
    if not shown:
        return None if resent else PHOTO_MISSING
    if not seen:
        return None if resent else PHOTO_UNCLEAR
    wanted, same = block.values.get("quantity"), block.values.get("same")
    if not isinstance(wanted, int) or seen >= wanted or same is True:
        return None
    if same is False:
        return None if resent else PHOTO_REST
    return PHOTO_SAME


def _photo_again(conversation: Conversation, block: ServiceBlock, need: str) -> str:
    """The photo question for what the photos still lack: whether they're all alike ("¿Los dos
    sofás son iguales?"), a photo of the others ("...una foto del otro sofá?"), another one that
    shows it whole ("...donde se vea el sofá completo..."), with more light or sharper."""
    service = services.get(block.service)
    wanted = block.values.get("quantity") if isinstance(block.values.get("quantity"), int) else 1
    article, ending = ("los", "o") if service.masculine else ("las", "a")

    def several(n: int, prefix: str = "") -> str:  # "los dos sofás", "las otras cinco sillas"
        return f"{article} {prefix}{_NUMBER_NAMES.get(n, str(n))} {service.plural_label}"

    if need == PHOTO_SAME:
        items = several(wanted)
        return SAME_QUESTION.format(items=items[0].upper() + items[1:])
    _, seen, problem = _photo_count(conversation, block)
    if need == PHOTO_REST:
        rest = max(wanted - seen, 1)
        if rest > 1:
            return PHOTOS_REST.format(others=several(rest, "otr" + ending + "s "))
        return PHOTO_REST.format(other=("del otro " if service.masculine else "de la otra ") + service.unit_label)
    how = _HOW.get(problem, ("", ""))
    if wanted > 1:
        return PHOTOS_AGAIN.format(how=how[1], items=several(wanted), whole=f"complet{ending}s")
    item = ("el " if service.masculine else "la ") + service.unit_label
    return PHOTO_AGAIN.format(how=how[0], item=item, whole=f"complet{ending}")


def photo_shortfall(conversation: Conversation, block: ServiceBlock) -> Optional[str]:
    """For the card: what the photos lack that staff should know - the request went on without
    it (asked again, or they couldn't send it): "las fotos no lo muestran completo", "las
    fotos muestran 1 de 2". None when they're enough, or show none of it (said apart)."""
    if _photo_detail(block.service) is None or not any(r.get("summary") is not None for r in conversation.photo_readings):
        return None
    shown, seen, problem = _photo_count(conversation, block, as_sent=True)
    if not shown:
        return None
    if not seen:
        return "las fotos no lo muestran completo" + (f" (foto {problem})" if problem else "") + " - ver en el chat"
    wanted, same = block.values.get("quantity"), block.values.get("same")
    if isinstance(wanted, int) and seen < wanted and same is not True:
        return f"las fotos muestran {seen} de {wanted}" + ("; no son todos iguales" if same is False else "")
    return None


def _names(keys: List[str], form: str) -> str:
    names = [getattr(services.get(key), form) for key in dict.fromkeys(keys)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y " + names[-1]


def photo_mismatch(conversation: Conversation) -> Optional[str]:
    """What to tell the customer when the photo they just sent shows none of the items
    in their request - they asked for a mattress and sent the sofa: "Parece que nos ha
    enviado una foto de un sofá, pero nos pidió presupuesto para un colchón." - or
    nothing we clean: "Parece que la foto no es del colchón." The photo request that
    follows asks for the right one (once; a second photo that doesn't show it is left
    to staff). None when it shows something in the request, wasn't read (no AI), or
    no photo is still awaited."""
    if not conversation.photo_readings or conversation.photo_readings[-1].get("summary") is None:
        return None
    wanted = [b.service for b in conversation.open_blocks() if photo_need(conversation, b) == PHOTO_MISSING]
    shown = [item["service"] for item in conversation.photo_readings[-1]["items"]]
    if not wanted or set(shown) & {b.service for b in conversation.services}:
        return None
    if shown:
        return (f"Parece que nos ha enviado una foto de {_names(shown, 'photo_label')}, "
                f"pero nos pidió presupuesto para {_names(wanted, 'a_label')}.")
    return re.sub(r"\bde el\b", "del", f"Parece que la foto no es de {_names(wanted, 'the_label')}.")


def _missing(conversation: Conversation, block: ServiceBlock) -> List[str]:
    """Required details still to ask: what neither the customer said nor their photo
    showed (the AI's reading fills block.values first - apply_photo_readings). The photo
    is missing while what they sent doesn't serve (photo_need) - asked for again once,
    then left to staff."""
    service = services.get(block.service)
    missing = []
    for detail in service.details.values():
        if not detail.required:
            continue
        if detail.type == "photo":  # "No tengo foto": staff judge without it
            have = photo_need(conversation, block) is None
        else:  # "No lo sé": not asked again - staff judge it from the photo or the visit
            have = detail.key in block.values or detail.key in block.unknown
        if not have:
            missing.append(detail.key)
    return missing


def asked_about(conversation: Conversation) -> List[ServiceBlock]:
    """The items being collected that the bot asks about itself - not work it hands to a
    specialist (services.OTHER)."""
    return [b for b in conversation.open_blocks() if not services.get(b.service).handover]


def handed_over(conversation: Conversation) -> List[ServiceBlock]:
    """The work outside the catalogue they've asked for that staff don't have yet."""
    return [b for b in conversation.open_blocks() if services.get(b.service).handover]


def next_question(conversation: Conversation) -> Optional[Tuple[str, List[List[str]]]]:
    """The next thing to ask - only what's still missing, one group of details
    per service - and the [service, detail] pairs it asks for. None once
    everything needed to quote is in - or when all that's open is work the bot doesn't handle
    (services.OTHER): a specialist takes it from there."""
    if conversation.open_blocks() and not asked_about(conversation):
        return None
    parts, asking = [], []
    if not conversation.services:
        parts.append(ITEM_QUESTION)
    if not conversation.city and not conversation.postal_code:  # a postal code says where too (its province, its tariff)
        parts.append(CITY_QUESTION)
    town = _town_question(conversation)
    if town:
        parts.append(town)
    waiting_for = []  # items whose photo we asked for and are still waiting for
    plan = []  # (block, service, group, details to ask now)
    for block in conversation.open_blocks():  # what staff already have isn't asked again
        service = services.get(block.service)
        missing = set(_missing(conversation, block))
        group = next((g for g in service.ask if missing & set(g.details)), None)
        if group is None:
            continue
        group_missing = [d for d in group.details if d in missing]
        # a photo already asked for isn't asked again while none has come - we just say we're
        # waiting for it; one that came but doesn't show this item is asked for again, once
        photos_before = block.photos_at_reask if block.photo_reasked else 0
        to_ask = [d for d in group_missing
                  if not (service.details[d].type == "photo" and d in block.asked and conversation.photos <= photos_before)]
        if len(to_ask) < len(group_missing):
            waiting_for.append(service.label)
        if to_ask:
            plan.append((block, service, group, to_ask))
    # several items needing a photo get one request for all of them, not one each - those
    # we're already waiting for included: "fotos de lo que desea lavar (sofá y colchón)",
    # not a photo of the mattress and, separately, "quedamos a la espera de la foto"
    # - a first request for each; what a photo sent still lacks is asked in its own words (_photo_again)
    needs = {id(block): photo_need(conversation, block) for block, _, _, _ in plan}
    photo_items = [s.label for b, s, _, to_ask in plan
                   if needs[id(b)] == PHOTO_MISSING and any(s.details[d].type == "photo" for d in to_ask)]
    if photo_items:
        photo_items, waiting_for = waiting_for + photo_items, []
    waiting_photo = bool(waiting_for)
    combine = len(photo_items) > 1
    for block, service, group, to_ask in plan:
        need = needs[id(block)]
        own_words = need in (PHOTO_UNCLEAR, PHOTO_SAME, PHOTO_REST)
        questions = [d for d in to_ask if not ((combine or own_words) and service.details[d].type == "photo")]
        if own_words and len(questions) < len(to_ask):
            parts.append(_photo_again(conversation, block, need))
        elif len(questions) < len(to_ask) and photo_items:
            parts.append(PHOTOS_QUESTION.format(items=", ".join(photo_items[:-1]) + " y " + photo_items[-1]))
            photo_items = []
        several = isinstance(block.values.get("quantity"), int) and block.values["quantity"] > 1
        subtext = next((text for details, text in group.subtexts if list(details) == questions), None)
        if subtext:  # "¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?" - the client's own line
            parts.append(Line(subtext))
        elif group.text and questions == list(group.details):
            parts.append(group.text)
            if group.photo_hint and not conversation.photos:  # "Si puede, envíenos también alguna foto." - not once one came
                parts.append(group.photo_hint)
        else:  # "de los sillones" when they have more than one
            parts.extend((service.details[d].question_plural if several else None) or service.details[d].question
                         for d in questions)
        # "¿Los dos sofás son iguales?" is the yes/no "same" - its "sí"/"no" answers that, not the photo
        asking.extend([block.service, "same" if need == PHOTO_SAME and service.details[d].type == "photo" else d]
                      for d in to_ask)
    if waiting_photo:
        parts.append(WAITING_PHOTO)
    return (lines(*parts), asking) if parts else None


def _town_question(conversation: Conversation) -> Optional[str]:
    """Whether they're in the city or a town, when the place they gave is a province's name
    ("En Málaga"); which town, when they said a town without naming it. Not with a postal
    code, a town of its own ("Coín", "Dos Hermanas"), or once they've said they're in the city."""
    if conversation.postal_code or conversation.address or not conversation.city or conversation.in_main_city:
        return None  # an address or a shared location says exactly where
    province = locations.canonical_province(conversation.city)
    if province is None:
        return None
    if conversation.in_main_city is False:
        return WHICH_TOWN_QUESTION
    city = locations.find_municipality(conversation.city)
    return TOWN_QUESTION if city and city["province"] == province else PROVINCE_TOWN_QUESTION


# "en la ciudad", "Málaga capital", "en el centro" / "en un pueblo", "en una urbanización" -
# the words in brackets only count as the answer to our question, or with the place named
_IN_TOWN_RE = re.compile(r"\b(pueblo|pueblecito|aldea|urbanizacion|(afueras|alrededores|cerca de))\b")
_IN_CITY_RE = re.compile(r"\b(capital|ciudad|(centro|mismo|misma))\b")


def _town_asked(conversation: Conversation) -> bool:
    return any(q in conversation.last_asked for q in (TOWN_QUESTION, WHICH_TOWN_QUESTION, PROVINCE_TOWN_QUESTION))


def _city_or_town(text: str, loose: bool = True) -> Optional[bool]:
    """True for "en la ciudad", "Málaga capital", "en el centro"; False for "en un pueblo",
    "en una urbanización"; None when it says neither. Not `loose`: only the plain words
    ("la mancha está en el centro" isn't where they live)."""
    plain = _plain(text)
    town, city = _IN_TOWN_RE.search(plain), _IN_CITY_RE.search(plain)
    if town and (loose or not town.group(2)):
        return False
    if city and (loose or not city.group(2)):
        return True
    return None


def read_town_answer(conversation: Conversation, text: str, extraction: "Extraction") -> None:
    """Whether the message says they're in the city itself or in a town - read when it
    names a place, or answers our question about it ("En la ciudad", "En un pueblo") - or
    says so before we asked ("Un sofá", "En Córdoba", "En la ciudad", sent together)."""
    said = None
    if extraction.city or _town_asked(conversation):
        said = _city_or_town(text)
    elif _town_question(conversation):
        said = _city_or_town(text, loose=False)
    if said is not None:  # what the reader already knew ("En Málaga" again: the city itself) stays otherwise
        extraction.in_main_city = said


def record_asked(conversation: Conversation, question: str, asking: List[List[str]], sent: bool = True) -> None:
    """What we're waiting for an answer to - the whole pending question, also the lines not
    sent again because the customer has them just above (`sent`: some of it went out now)."""
    conversation.last_asked = question
    if sent:
        conversation.last_asked_at = time.time()
    conversation.last_asked_details = asking
    for service_key, detail in asking:
        block = conversation.block(service_key)
        if block and detail not in block.asked:
            block.asked.append(detail)
        elif block and detail == "photo" and conversation.photos > (block.photos_at_reask if block.photo_reasked else 0):
            # asked again: their photos don't show it, or not whole, or not the others - one sent after this is taken as it is
            block.photo_reasked = True
            block.photos_at_reask = conversation.photos


# "No lo sé", "Ni idea", "No sabría decirle", "No estoy segura"
_DONT_KNOW_RE = re.compile(r"\b(no (lo )?se|ni idea|no (lo )?sabria|no (lo )?sabemos|no estoy segur[oa]|desconozco|"
                           r"no tengo (ni )?idea|no lo tengo claro|no sabria decir(le|te)?)\b")


def says_dont_know(text: str) -> bool:
    """They don't know what we asked - not "no sé si hacen factura", a question of its own."""
    return bool(_DONT_KNOW_RE.search(_plain(text))) and "?" not in text


def mark_unknown(conversation: Conversation) -> List[str]:
    """The details we asked that the customer says they don't know (says_dont_know) and
    didn't answer: not asked again - the card tells staff ("el cliente no lo sabe"). Not
    the photo: "no tengo foto" is something else."""
    marked = []
    for service_key, detail_key in conversation.last_asked_details:
        block = conversation.block(service_key)
        detail = services.get(service_key).details.get(detail_key) if block else None
        if (detail is not None and detail.type != "photo" and detail_key not in block.values
                and detail_key not in block.unknown):
            block.unknown.append(detail_key)
            marked.append(detail_key)
    return marked


# "No tengo foto", "No puedo mandar fotos", "No puedo mandaros fotos", "Ahora mismo no os puedo hacer la foto" -
# the AI's reading says it however it's put ("sin_foto"); this is for when there's no AI
_NO_PHOTO_RE = re.compile(r"\b(no tengo (ninguna |la |las )?fotos?|sin fotos?|no (\w+ )?(puedo|podemos|podria|se) "
                          r"(hacer|mandar|enviar|sacar|pasar)\w* (\w+ )?fotos?)\b")


def says_no_photo(text: str) -> bool:
    return bool(_NO_PHOTO_RE.search(_plain(text)))


def mark_no_photo(conversation: Conversation) -> List[str]:
    """They can't send the photo: the items whose photos still lack something go to staff
    without it ("Quedamos a la espera de la foto" after "No puedo mandaros fotos" made no
    sense - client, 2026-12-08: some things, rugs, are priced without one)."""
    marked = []
    for block in conversation.open_blocks():
        photo = _photo_detail(block.service)
        if photo is not None and photo.key not in block.unknown and photo_need(conversation, block):
            block.unknown.append(photo.key)
            marked.append(block.service)
    return marked


def unanswered_details(conversation: Conversation) -> List[Tuple[str, str]]:
    """(item, what's missing) the customer never answered - for the card, when the request
    goes to staff without them (asked twice, no answer)."""
    missing = [("", "ciudad")] if not conversation.city and not conversation.postal_code else []
    for block in conversation.open_blocks():
        service = services.get(block.service)
        for key in _missing(conversation, block):
            if service.details[key].type != "photo":
                missing.append((service.label, service.details[key].label))
            else:  # what the photo question asked: the photo, or whether they're all alike
                missing.append((service.label, "si son todos iguales" if photo_need(conversation, block) == PHOTO_SAME
                                else "foto"))
    return missing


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
    in_main_city: Optional[bool] = None  # "en la ciudad" / "en un pueblo" (read_town_answer)
    services: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # service -> {detail: value}
    notes: Dict[str, str] = field(default_factory=dict)
    question: bool = False
    area: Optional[str] = None  # a neighbourhood or locality with the city ("en Sevilla, en Triana") - for staff
    unknown: Dict[str, List[str]] = field(default_factory=dict)  # service -> details said but not settled ("de matrimonio")
    declined: List[str] = field(default_factory=list)  # services they say they don't want ("no quiero limpiar el colchón")
    no_photo: bool = False  # they say they can't send a photo ("no puedo mandaros fotos") - the AI's reading
    job: bool = False  # they're looking for work with us, not for a cleaning (app/jobs.py)


def apply_extraction(conversation: Conversation, extraction: Extraction, add_services: bool = True) -> bool:
    """Record what a message told us. True if any of it is new - a correction
    ("ah no, estoy en Sevilla") counts too, so it reaches the request record."""
    changed = False
    if extraction.city or extraction.postal_code:
        conversation.place_from = None  # they said where: their word, not what we knew of them
    if extraction.city:
        if _plain(extraction.city) != _plain(conversation.city or ""):
            changed = True
            conversation.in_main_city = None  # another place: city or town, asked again if it's a province
        conversation.city = extraction.city
    if extraction.in_main_city is not None and extraction.in_main_city != conversation.in_main_city:
        changed = True
        conversation.in_main_city = extraction.in_main_city
    if extraction.province:
        conversation.province_hint = extraction.province
    if extraction.area and not conversation.address:  # "en Triana": where in the city - it says exactly where
        conversation.address = extraction.area
        changed = True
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
            if key == services.OTHER:  # "6 ventanas", then "y el horno": both
                value = services.add_said(block.values.get(detail), value)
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
        for detail in extraction.unknown.get(key, []):  # "de matrimonio": noted, not asked again
            if detail not in block.unknown and detail not in block.values:
                block.unknown.append(detail)
                changed = True
    for key in extraction.declined:  # "no quiero limpiar el colchón": that item goes
        block = conversation.block(key)
        if block is not None and not block.sent and len(conversation.services) > 1:
            conversation.services.remove(block)
            changed = True
    # a service named after its photo arrived gets what the photo shows
    return apply_photo_readings(conversation) or changed


def apply_photo_readings(conversation: Conversation) -> bool:
    """What the customer's photos show fills in the details they haven't given -
    their own words always win. When they haven't said what they want cleaned and
    their photos show just one thing, that's it - also one thing besides what staff
    already have (a photo of a mattress after the sofa's request). Not when all staff have is
    work for a specialist (services.OTHER): a photo of the kitchen is of that, not of the
    chairs in it. True if anything was added."""
    changed = False
    specialists = bool(conversation.services) and all(services.get(b.service).handover for b in conversation.services)
    if not conversation.open_blocks() and not specialists:
        shown = {item["service"] for reading in conversation.photo_readings for item in reading["items"]}
        shown -= {b.service for b in conversation.services}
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


plain = _plain  # app/aftercare.py reads words the same way


def _mentioned_in(value: str, text: str) -> bool:
    value, text = _plain(value), _plain(text)
    return bool(value) and fuzz.partial_ratio(value, text) >= 80


def extraction_from_ai(parsed: dict, text: str) -> Extraction:
    """The AI's answer, checked against the catalog - unknown services/details,
    badly typed values, and a city the customer didn't actually write are dropped."""
    extraction = Extraction(question=parsed.get("pregunta") is True, no_photo=parsed.get("sin_foto") is True,
                            job=parsed.get("empleo") is True)
    city = parsed.get("ciudad")
    if isinstance(city, str) and _mentioned_in(city, text):
        extraction.city = city.strip()
    postal_code = parsed.get("codigo_postal")
    if isinstance(postal_code, str) and _POSTAL_CODE_RE.fullmatch(postal_code.strip()) and postal_code.strip() in text:
        extraction.postal_code = postal_code.strip()
    if isinstance(parsed.get("provincia"), str):
        extraction.province = locations.canonical_province(parsed["provincia"])  # must be a real province
        if extraction.city is None and extraction.province and _mentioned_in(parsed["provincia"], text):
            # "Vivo en un pueblo de Málaga", "En Asturias": the province is where they are - the town
            # question follows ("¿En qué pueblo se encuentra?"), not "¿En qué ciudad...?" again
            extraction.city = parsed["provincia"].strip()
    when = parsed.get("cuando")
    if isinstance(when, str) and when.strip():
        extraction.when_needed = when.strip()[:120]
    found: Dict[str, List[Dict[str, Any]]] = {}
    for item in parsed.get("servicios") or []:
        if not isinstance(item, dict) or item.get("servicio") not in services.SERVICES:
            continue
        service = services.get(item["servicio"])
        values = {}
        data = item.get("datos") if isinstance(item.get("datos"), dict) else {}
        for key, value in data.items():
            detail = service.details.get(key)
            if detail is None or detail.type == "photo":
                continue
            cleaned = services.clean_value(detail, value)
            if cleaned is not None:
                values[key] = cleaned
        if service.handover and not values:  # the AI didn't put it in words: the customer's message
            values["what"] = text.strip()[:200]
        found.setdefault(service.key, []).append(values)
        if isinstance(item.get("notas"), str) and item["notas"].strip():
            note = item["notas"].strip()[:300]
            extraction.notes[service.key] = "; ".join(filter(None, [extraction.notes.get(service.key), note]))[:300]
    for key, entries in found.items():
        extraction.services[key], note = _one_item(key, entries)
        if note:
            extraction.notes[key] = "; ".join(filter(None, [note, extraction.notes.get(key)]))[:300]
    return extraction


def _one_item(service_key: str, entries: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Optional[str]]:
    """The AI's entries for one service as the request's one item: "dos colchones, uno de 90
    y otro de 135" came as two - the quantity is their sum, and when their details differ the
    card says how ("2 colchones: 90 cm; 135 cm") - staff price each; the first one's details
    are the item's. One entry: as it is."""
    if len(entries) == 1:
        return entries[0], None
    service = services.get(service_key)
    merged: Dict[str, Any] = {}
    if service.handover:  # "las ventanas" and "el horno" as two entries: one piece of work each, all of it theirs
        for entry in entries:
            merged["what"] = services.add_said(merged.get("what"), entry.get("what") or "")
        return merged, None
    for entry in entries:
        for key, value in entry.items():
            merged.setdefault(key, value)
    if "quantity" in service.details:
        merged["quantity"] = sum(e.get("quantity", 1) for e in entries if isinstance(e.get("quantity", 1), int))
    differ = any(e.get(k) != merged.get(k) for e in entries for k in e if k != "quantity")
    if not differ:
        return merged, None
    each = [services.summary(service_key, {k: v for k, v in e.items() if k != "quantity"}, []) or "sin detalles"
            for e in entries]
    return merged, f"{merged.get('quantity', len(entries))} x {service.label}: {'; '.join(each)}"


def photo_reading_from_ai(parsed: Optional[dict]) -> dict:
    """The AI's reading of a photo, checked against the catalog - unknown services,
    details a photo can't show (services.json "from_photo") and values that aren't
    one of the detail's own are dropped. None (no reading) is kept as a photo that
    couldn't be read, so staff know to look at it themselves."""
    if parsed is None:
        return {"summary": None, "analysis": None, "items": [], "problem": None}
    items: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, List[int]] = {}  # service -> [units, of those whole], over its entries
    for item in parsed.get("articulos") or []:
        if not isinstance(item, dict) or item.get("servicio") not in services.SERVICES or item["servicio"] == services.OTHER:
            continue
        service = services.get(item["servicio"])
        values = items.setdefault(service.key, {})
        data = item.get("datos") if isinstance(item.get("datos"), dict) else {}
        own = {}
        for key, value in data.items():
            detail = service.details.get(key)
            if detail is None or not detail.from_photo:
                continue
            cleaned = services.clean_value(detail, value)
            if cleaned is not None and (detail.type != "choice" or cleaned in detail.choices):
                own[key] = cleaned
                values.setdefault(key, cleaned)
        units = own["quantity"] if isinstance(own.get("quantity"), int) and own["quantity"] > 0 else 1
        whole = item.get("enteros")
        # how many of them it shows whole, end to end: not said, all of them
        whole = min(whole, units) if isinstance(whole, int) and not isinstance(whole, bool) and whole >= 0 else units
        total = counts.setdefault(service.key, [0, 0])
        total[0], total[1] = total[0] + units, total[1] + whole
    summary = parsed.get("resumen")
    if not (isinstance(summary, str) and summary.strip()):
        summary = ", ".join(services.get(key).label for key in items) or "sin descripción"
    analysis = parsed.get("analisis") if isinstance(parsed.get("analisis"), str) else None
    problem = parsed.get("problema") if parsed.get("problema") in _PHOTO_PROBLEMS else None
    shown = []
    for key, values in items.items():
        units, whole = counts[key]
        if units > 1 and "quantity" in services.get(key).details:
            values["quantity"] = units  # the same item listed once per unit ("dos sofás": two entries) - how many
        shown.append({"service": key, "values": values, "units": units, "whole": whole})
    return {"summary": summary.strip()[:600],  # on the card
            "analysis": analysis.strip()[:2000] if analysis else None,  # the full look, kept with the request
            "items": shown,
            "problem": problem}  # "oscura" / "borrosa": it doesn't serve - photo_need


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


_CITY_OF_RE = re.compile(r"\bde\s+(?P<town>[^\W\d_][^,.;:!?¡¿\n]*)", re.IGNORECASE)


def _catalog_words() -> set:
    words = set()
    for service in services.SERVICES.values():
        for detail in service.details.values():
            for text in [detail.label, detail.question or "", *detail.choices]:
                words |= set(locations.plain(text).split())
    return words


# town names that are everyday words in what the bot itself says (the FAQ, the questions):
# "camas", "tarifa", "feria", "ronda"... - only taken for a town when the customer is
# answering our city question or writes it after "en" / "vivo en"
_EVERYDAY_TOWNS = frozenset(name for name in locations.TOWN_NAMES if name in EVERYDAY_WORDS | _catalog_words())


def _everyday(name: str) -> bool:
    return " ".join(locations.plain(name).split()) in _EVERYDAY_TOWNS


def _place(text: str) -> Optional[str]:
    """The town (as locations.json names it) or the province `text` names, if it names one."""
    match = locations.find_municipality(text)
    if match:
        return match["name"]
    return text.strip() if locations.canonical_province(text) else None


def _find_city(text: str) -> Tuple[Optional[str], str]:
    city, rest, _area = _find_city_area(text)
    return city, rest


def _find_city_area(text: str) -> Tuple[Optional[str], str, Optional[str]]:
    """The town after "en ..."/"vivo en ...", or a known town or province after "de"
    ("somos una empresa de Toledo"), the text without that part - and a neighbourhood or
    locality said with it ("Estoy en Sevilla, en Triana": Sevilla, and Triana for staff).
    A place we know comes before a name we don't, and a town before its province ("en
    Málaga, en Coín": Coín)."""
    found = []  # (match, town, known)
    for match in _CITY_AFTER_RE.finditer(text):
        words = match.group("town").split()
        n = _town_length(words, said=bool(match.group("said")))
        if n:
            known = locations.find_municipality(" ".join(words[:n]))
            town = known["name"] if known else " ".join(words[:n])
            found.append((match, town, bool(known) or bool(locations.canonical_province(town))))
    if found:
        known = [f for f in found if f[2]]
        towns = [f for f in known if not locations.canonical_province(f[1])
                 or (locations.find_municipality(f[1]) or {}).get("name") != f[1]]
        chosen = (towns or known or found)[0] if len(known) != 1 else known[0]
        if towns and len(known) > 1:
            chosen = towns[0]
        others = [f for f in found if f is not chosen]
        rest = text
        for match, _, _ in sorted([chosen] + others, key=lambda f: f[0].start(), reverse=True):
            rest = rest[:match.start()] + rest[match.end():]
        area = ", ".join(town for _, town, _ in others) or None
        return chosen[1], rest, area
    # after "de" only a place we know - "un sofá de piel", "colchón de matrimonio" aren't towns
    for match in reversed(list(_CITY_OF_RE.finditer(text))):
        words = match.group("town").split()
        for n in range(len(words), 0, -1):
            name = " ".join(words[:n])
            place = None if _everyday(name) else _place(name)
            if place:
                end = re.match(r"\s+".join(map(re.escape, words[:n])), text[match.start("town"):]).end()
                return place, text[:match.start()] + text[match.start("town") + end:], None
    return None, text, None


def _proper_name(text: str) -> bool:
    """Written as a place's name - "Villanueva de Algaidas", "Triana" - not a sentence
    ("Es bastante viejo", "Ahora se la mando", "3 plazas sin chaise")."""
    words = re.findall(r"[^\W\d_]+", text)
    if not words or len(words) > 5 or re.search(r"\d", text) or is_acknowledgement(text):
        return False
    return words[0][0].isupper() and all(w[0].isupper() or w.lower() in _NAME_PARTICLES for w in words)


def _known_town(text: str, asked: bool = True) -> Tuple[Optional[str], str]:
    """A town or province written without "en": the whole message ("Alcalá de
    Guadaira (Sevilla)") or one part of it ("Un sofá, Córdoba", "Sofá 2 plazas,
    Huesca"). A part naming a service is never read as a town - there's a Silla in
    Valencia. Unless we `asked` for the city, only a short part counts, and not a
    town whose name is an everyday word."""
    for part in [text] + re.split(r"[,;.\n]", text):
        part = part.strip(" ¿?¡!")
        if not part or services.detect_services(part):
            continue
        if not asked and (len(part.split()) > 4 or _everyday(part)):
            continue
        place = _place(part)
        if place:
            return place, text.replace(part, " ", 1)
    return None, text


def place_only(text: str) -> Optional[str]:
    """The known town or province a message gives, if that's all it says ("Estoy en
    Sevilla", "Hola, somos de Lucena") - where the job is, the start of a request."""
    city, rest = _find_city(text)
    if city is None:
        city, rest = _known_town(text, asked=False)
    if city is None or _place(city) is None:
        return None
    rest = rest.strip(" ,.;:!¡-")
    return city if not rest or is_acknowledgement(rest) else None


def _segments(sentence: str) -> List[Tuple[str, str]]:
    """A sentence split at each service it names, each part about that service:
    "un sofá de tres plazas y dos sillones de una plaza" -> sofa: "un sofá de tres
    plazas y dos", armchair: "sillones de una plaza"."""
    found = services.mentions(sentence)
    cuts = [0] + [start for start, _ in found[1:]] + [len(sentence)]
    return [(key, sentence[cuts[i]:cuts[i + 1]]) for i, (_, key) in enumerate(found)]


def _lead(sentence: str) -> str:
    """What a sentence says before the first item it names, when that's a clause of its own:
    "3 plazas sin chaise, colchón de 150" - the "3 plazas sin chaise" isn't the mattress's."""
    found = services.mentions(sentence)
    if not found:
        return ""
    head = sentence[:found[0][0]]
    return head.strip(" ,;") if re.search(r"[,;]\s*(?:y\s+)?(?:el|la|los|las|un|una|del|de)?\s*$", head) else ""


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
    # nothing asked about it yet - their first message ("tengo chinches, la casa tiene 70 metros y 2
    # habitaciones, en más de una"): the numbers it needs
    pool = asked or [d for d in services.get(service_key).details.values() if d.required]
    numeric = [d for d in pool if d.type in ("integer", "number")]
    counted = [d for d in pool if d.true_over is not None]  # a yes/no a number answers ("en dos")
    # several numbers asked together - or one and the yes/no a number answers ("¿Cuántas habitaciones?
    # / ¿...en más de una?" - a bare "4" is the rooms, not both): _assign_numbers reads them
    several = len(numeric) > 1 or bool(numeric and counted)
    service = services.get(service_key)
    if "quantity" in service.details and "quantity" not in values:
        count = re.search(r"\b(?:son|serian|seran|tengo|tenemos|hay)\s+(\w+)\b", _plain(text))  # "las sillas, son 6"
        number = services.number_word(count.group(1)) if count else None
        if number and number < 100 and not re.search(rf"\b{count.group(1)}\s+(?:plazas?|cm|m2|metros?)\b", _plain(text)):
            values["quantity"] = number
    for detail in pool:  # a choice said vaguely ("de matrimonio") or two of them ("uno de 135 y otro de 150")
        if detail.type != "choice" or values.get(detail.key) is not None:
            continue
        named = services.named_choices(detail, text)
        if len(named) > 1:
            values[detail.key] = named[0]
            extraction.notes[service_key] = f"{detail.label}: {' y '.join(named)}"
        elif not named and services.vague_said(detail, text):
            extraction.unknown.setdefault(service_key, []).append(detail.key)
            extraction.notes[service_key] = f"{detail.label}: {services.vague_said(detail, text)} (sin concretar)"
    for key, value in stated.items():
        if not (several and any(d.key == key for d in numeric)):
            values.setdefault(key, value)
    # a number that states one detail doesn't answer another as well: "De 135" to
    # "¿Cuántos colchones serían y qué medida tienen?" is the size, not 135 mattresses
    # - nor does the part of the reply that said it: "Son unos 120 metros cuadrados, de
    # color gris" answers the colour with "de color gris", not with the whole reply
    numbers = [str(int(v)) if isinstance(v, (int, float)) and v == int(v) else str(v)
               for v in stated.values() if not isinstance(v, bool) and isinstance(v, (int, float, str))]
    numbers = [n for n in numbers if n.isdigit()]
    clauses = [c for c in re.split(r"[,;]", text)
               if not any(re.search(rf"(?<!\d){n}(?!\d)", c) for n in numbers)]
    rest = ",".join(clauses) if len(clauses) < len(re.split(r"[,;]", text)) and clauses else text
    for number in numbers:
        rest = re.sub(rf"(?<!\d){number}(?!\d)", " ", rest)
    answered = False
    if several:
        open_ones = [d for d in pool if (d in numeric or d in counted) and values.get(d.key) is None]
        answered = _assign_numbers(open_ones, values, text) or answered
        asked = [d for d in asked if d not in numeric and not (d in counted and values.get(d.key) is not None)]
    yes_no_asked = [d for d in asked if d.type == "boolean"]
    # several yes/no asked together: a sí or no at the start is for the one(s) the reply talks about
    # ("Sí, tiene una mancha de vino" - the stains; urine still asked), else for the first asked
    # ("Sí"); a lone "no" is no to each
    leading = _leading_yes_no(text) if len(yes_no_asked) > 1 else None
    talked_about = [d for d in yes_no_asked if services.mentions_subject(d, text)]
    for detail in asked:
        value = values.get(detail.key)
        if value is None and detail.type == "boolean" and len(yes_no_asked) > 1:
            value = services.stated_value(detail, rest)
            if value is None and leading is False:
                value = False  # "No, no tiene orines": no stains either - a "no" leaves none of them open
            elif value is None and leading and (detail in talked_about or (not talked_about and detail is yes_no_asked[0])):
                value = True  # "Sí, tiene una mancha de vino": the stains - urine still asked
        elif value is None and several and detail in counted:
            # the numbers answered the counts ("4" to "¿Cuántas habitaciones? / ¿...en más de una?"): the
            # yes/no only from where they say the bedbugs are, or a sí/no
            value = services.places_said(text)
        elif value is None:
            value = services.answer_value(detail, rest)
        if value is None and detail.type == "boolean" and len(yes_no_asked) == 1:
            value = _lone_yes_no(text) if _lone_yes_no(text) is not None else _trailing_yes_no(text)
        if value is not None:
            values[detail.key] = value
            answered = True
    if remark and not stated and not answered:
        extraction.notes[service_key] = text.strip(" ,.;:-")[:300]


def _leading_yes_no(text: str) -> Optional[bool]:
    """The sí/no a reply opens with: "Sí, tiene una mancha de vino" -> True. "No sé" isn't one."""
    words = re.findall(r"\w+", _plain(text))
    if not words or says_dont_know(text):
        return None
    return True if words[0] in _YES_WORDS else False if words[0] in _NO_WORDS else None


def _trailing_yes_no(text: str) -> Optional[bool]:
    """The sí/no a reply ends with, after its numbers: "Tiene 100 metros, 4 habitaciones y sí"."""
    match = re.search(r"(?:,|\by)\s+(si|no)\s*[.!]*$", _plain(text))
    return None if not match else match.group(1) == "si"


def _number_answer(detail: services.Detail, number: int):
    """A number as the answer to `detail` - for a yes/no a number answers ("¿Ha encontrado
    chinches en más de una habitación?" - "en dos"), whether it's above its threshold."""
    return number > detail.true_over if detail.true_over is not None else services.clean_value(detail, number)


def _assign_numbers(open_numeric: List[services.Detail], values: dict, text: str) -> bool:
    """Several numbers asked together ("¿Cuántos metros tiene su casa? ¿Y cuántas
    habitaciones? ¿Ha encontrado chinches en más de una habitación?"), read without the AI:
    each number in the reply answers the open question whose words are around it ("90
    metros" the metres, "3 habitaciones" the rooms, "las he encontrado en 2" the yes/no about
    more than one room: yes), the first asked of those it fits equally. Numbers with nothing
    around them that tells ("90, 3, 2") answer in the order asked when there are as many as
    are open, or the last open one when only one is. "un"/"una" is a number only with such
    words around it ("en una habitación"), else the article ("es un piso"). A partial answer
    fills what it can and the rest is asked again - not all of it. True when it answered
    something."""
    pending = list(open_numeric)
    untold = []  # numbers with no telling words around them
    # the words around a number are those of its own line or clause: "Son 3 habitaciones\nY en
    # dos" - the "en" of the next line doesn't make the 3 the rooms with bedbugs
    for clause in re.split(r"\n|;|,\s|\.\s", text):
        words = services.text_words(clause)
        for i, word in enumerate(words):
            number = services.number_word(word)
            if number is None or not pending or (word.isdigit() and (len(word) == 5 or number > 5000)):
                continue  # a postal code ("Sevilla 41010") or a phone isn't a count
            around = {services.stem(w) for w in words[max(0, i - 3):i] + words[i + 1:i + 4]}
            scores = [len(around & services.detail_words(d)) for d in pending]
            best = max(scores)
            if word in ("un", "una", "uno") and best == 0 and i + 1 < len(words) and words[i + 1] not in ("y", "o"):
                continue  # the article: "es un piso", "una casa" - but "Tres y una" ends with a number
            if best == 0:
                untold.append(number)
                continue
            detail = pending[scores.index(best)]  # ties go to the first asked
            values[detail.key] = _number_answer(detail, number)
            pending.remove(detail)
    if untold and (len(untold) == len(pending) or len(pending) == 1):
        for detail, number in zip(pending, untold):
            values[detail.key] = _number_answer(detail, number)
        pending = pending[len(untold):]
    elif untold:
        # fewer bare numbers than open questions: the counts asked first ("70" to "¿Cuántos metros...?
        # ¿Y cuántas habitaciones? ¿...en más de una?" is the metres) - never the yes/no a number answers
        counts = [d for d in pending if d.true_over is None]
        for detail, number in zip(counts, untold):
            values[detail.key] = _number_answer(detail, number)
            pending.remove(detail)
    return len(pending) < len(open_numeric)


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


# "15/12", "el 20", "en dos semanas" - a date that can be one (not "80/90", a price range)
_DATE_RE = re.compile(r"\b(?:[0-2]?\d|3[01])[/-](?:0?[1-9]|1[0-2])\b|\b(?:el|dia)\s+\d{1,2}\b(?!\s*%)|"
                      r"\ben (?:\d{1,2}|un|una|dos|tres|cuatro|cinco|unos|unas|pocos|un par de) (?:dias|semanas|meses)\b")


# "Buenos días, quisiera confirmar la fecha": a greeting names no day
_SALUTATION_WORDS_RE = re.compile(r"\b(?:buenos dias|buen dia|buenas tardes|buenas noches)\b")


def mentions_time(text: str) -> bool:
    """A time said in so many words - a day, a date, "urgente", "la semana que viene", "lo
    antes posible" - not just "ya", "cuando" or "día" ("¿Ya tienen fecha?", "¿Qué día pueden
    venir?" name none: budget.read_when_locally), nor "buenos días"."""
    plain = _SALUTATION_WORDS_RE.sub(" ", _plain(text))
    return bool(set(re.findall(r"\w+", plain)) & (_TIME_WORDS - _VAGUE_TIME) or _DATE_RE.search(plain)
                or _WHENEVER_RE.search(plain))


def _mentions_time(text: str) -> bool:
    """"el lunes", "lo antes posible", "el 20", "15/12" - a when, not a detail."""
    plain = _SALUTATION_WORDS_RE.sub(" ", _plain(text))
    return bool(set(re.findall(r"\w+", plain)) & _TIME_WORDS or _DATE_RE.search(plain))


# the small words a "when" is put together with: "para el viernes", "a finales de mes",
# "la semana que viene si puede ser", "cuando tengáis hueco"
_WHEN_GRAMMAR = frozenset("""
    para el la lo los las de del al a en que viene proxima proximo esta este estos estas finales
    principios mediados posible cuanto cuando puedan pueda podais podamos sea tengais tengan tenga
    hueco antes si puede ser por favor porfa mejor otra otro tarde tardes noche noches primera hora
    hacia sobre mas menos o y como dos tres cuatro una un uno ya mismo misma
    es necesito necesitaria necesitamos necesitariamos me nos corre tengo tenemos no usted ustedes
""".split())
_VAGUE_TIME = {"ya", "cuando", "antes", "dia", "dias", "momento", "hueco"}  # time-ish on their own, not a date
# "lo antes posible", "cuanto antes", "cuando puedan / tengáis hueco / sea"
# - "cuando puedan" (whenever), not "¿cuándo pueden venir?" (asking when)
_WHENEVER_RE = re.compile(r"\bantes posible\b|\bcuanto antes\b|"
                          r"\bcuando (?:usted(?:es)? )?(?:puedan?|podais|podamos|tengan?|tengais|quieran?|querais|sea|vean?)\b")


def only_when(text: str) -> bool:
    """A message that's nothing but when they need it ("Es urgente", "Para el viernes")."""
    return _only_when(text)


def _only_when(text: str) -> bool:
    """A message that's nothing but a when: "Para el viernes", "Urgente", "A finales de
    mes", "Lo antes posible porfa" - every word a time word or the small words around
    one, a real time word among them. "Mañana le mando la foto" isn't: it's about the photo."""
    plain = _plain(text)
    words = set(re.findall(r"[a-z]+", plain))
    if not words or not words <= (_TIME_WORDS | _WHEN_GRAMMAR):
        return False
    return bool(words & (_TIME_WORDS - _VAGUE_TIME) or _WHENEVER_RE.search(plain) or _DATE_RE.search(plain))


def _item_words(conversation: Conversation) -> set:
    """What the details of the items in the request are called - labels and choices
    ("asiento", "tapizada", "chaise", "suciedad"): a reply using them is about the item."""
    words = set()
    for block in conversation.services:
        for detail in services.get(block.service).details.values():
            for text in [detail.label, *detail.choices]:
                words |= {w for w in re.findall(r"[a-z]+", _plain(text)) if len(w) >= 5}
    return words - _TIME_WORDS - _WHEN_GRAMMAR


def _not_a_town(text: str) -> bool:
    """A short reply to "¿En qué ciudad se encuentra?" that answers something else:
    a when ("Urgente", "A finales de mes"), a sí/no, a thanks, a price question."""
    return _mentions_time(text) or is_acknowledgement(text) or asks_for_quote(text) or _lone_yes_no(text) is not None


def read_locally(text: str, conversation: Conversation) -> Extraction:
    """Rule-based reading, for when the AI isn't available: services and counts
    by keyword, the town, details stated outright anywhere ("sofá de 3 plazas sin
    chaise"), and the reply as the answer to the details we just asked for. Only
    values that fit a detail are stored - raw words never go into a number, yes/no
    or choice; a reply that answers nothing leaves the question open."""
    extraction = Extraction(question="?" in text)
    other = other_work(text)  # "limpiar 6 ventanas": a specialist's - and so is the sofa in "tapizar un sofá"
    named = [key for key in services.detect_services(text)
             if key not in services.pest_places(text) and key not in services.detect_services(other or "")]
    extraction.declined = services.declined(text)
    for key in named:
        values = extraction.services.setdefault(key, {})
        quantity = services.quantity_before(text, key)
        if quantity and "quantity" in services.get(key).details:
            values["quantity"] = quantity
    if other:
        extraction.services[services.OTHER] = {"what": other}

    city, rest = None, text
    town_asked = _town_asked(conversation)
    which_town = any(q in conversation.last_asked for q in (WHICH_TOWN_QUESTION, PROVINCE_TOWN_QUESTION))
    # only a place is a city: a town or province we know, a postal code - or, asked where, a name
    # written as one ("Villanueva de Algaidas"). Never "Es bastante viejo", nor over a city they gave
    # a place we knew of them (their last request, their Odoo contact - place_from) wasn't said: one they say now counts
    said_none = conversation.city is None or bool(conversation.place_from)
    if said_none or town_asked:
        place_asked = (CITY_QUESTION in conversation.last_asked or town_asked) and not extraction.question
        area = None
        city, rest = _known_town(text, asked=True) if place_asked else (None, text)  # "Jerez de la Frontera"
        if city is None:
            city, rest, area = _find_city_area(text)
            if city and not _place(city):  # "en Triana, Sevilla": the place we know, the other for staff
                known, rest2 = _known_town(rest, asked=True)
                if known:
                    city, rest, area = known, rest2, ", ".join(filter(None, [city, area]))
        if city is None:
            city, rest = _known_town(text, asked=place_asked)
        if (city is None and place_asked and _proper_name(text) and not named and not _not_a_town(text)
                and (said_none or which_town)):
            city, rest = text.strip(" .,;:!"), ""  # a town we don't know, written as its name
        if conversation.city and town_asked and city:
            if _plain(_place(city) or city) == _plain(_place(conversation.city) or conversation.city):
                city, extraction.in_main_city = None, True  # "En Málaga" again: the city itself
            elif not _place(city) and not which_town:
                # a neighbourhood to "¿ciudad o pueblo?" ("En Teatinos"): in the city - the name for staff
                city, area, extraction.in_main_city = None, city, True
            elif not _place(city):
                extraction.province = locations.canonical_province(conversation.city)  # a town we don't know, in that province
        if area and city is None and conversation.city:
            extraction.in_main_city = True if extraction.in_main_city is None and not which_town else extraction.in_main_city
        extraction.area = area
    extraction.city = city
    postal_code = _POSTAL_CODE_RE.search(text)
    extraction.postal_code = postal_code.group() if postal_code else None
    if town_asked and not extraction.question and _city_or_town(text) is not None and len(text.split()) <= 6:
        return extraction  # "En la ciudad", "En un pueblo": where they are (read_town_answer) - not a detail

    words = set(re.findall(r"[a-z]+", _plain(text)))
    about_item = bool(named) or bool(words & _item_words(conversation)) or any(
        services.stated_values(b.service, text) for b in conversation.services)
    if (conversation.services and not conversation.when_needed and not extraction.question
            and not about_item and _only_when(rest)):
        # a when we don't ask for - "Para el viernes", "Urgente" to the city question - is kept
        extraction.when_needed = rest.strip(" ,.;:-")[:120]
        return extraction

    answer = rest.strip(" ,.;:-")
    if extraction.question:
        # a question still states what it's about: "¿cuánto cuesta un sofá de 4 plazas sin chaise?"
        for service_key, segment in _segments(answer):
            for key, value in services.stated_values(service_key, segment).items():
                extraction.services.setdefault(service_key, {}).setdefault(key, value)
        return extraction
    if not re.search(r"\w", answer):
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
        lead = _lead(sentence) if segments else ""
        if lead:  # "3 plazas sin chaise, colchón de 150": the lead answers what we asked, not the mattress
            unnamed.append(lead)
            sentence = sentence[sentence.index(lead) + len(lead):]
            segments = _segments(sentence)
        if not segments and not asks_for_quote(sentence):  # "dime el precio ya" answers nothing we asked
            unnamed.append(sentence)
        for service_key, segment in segments:
            _read_about(extraction, service_key, segment, open_details.get(service_key, []),
                        remark=conversation.block(service_key) is not None)
    items = list(dict.fromkeys([b.service for b in conversation.open_blocks()] + named))
    if unnamed and not open_details and len(items) == 1:
        # nothing asked about the item, but there's only one - in the request, or named in this very
        # message ("quiero limpiar mi sofá. Es de 3 plazas y no tiene chaise"): what the reply states is
        # about it - and a remark in its terms ("solo tienen tela en el asiento") is a note
        _read_about(extraction, items[0], "\n".join(unnamed), [],
                    remark=bool(set(re.findall(r"[a-z]+", _plain(" ".join(unnamed)))) & _item_words(conversation)))
        return extraction
    if not unnamed or not open_details:
        return extraction
    reply = "\n".join(unnamed)  # each line or clause its own: "La casa tiene 90 metros\nSon 3 habitaciones\nY en dos"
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
    # the same before and after their message starts a request (Conversation.start_intake): it's read once
    known = None if conversation.city or conversation.postal_code else conversation.known_place()
    city = conversation.city or (known or {}).get("city")
    when = conversation.when_needed if conversation.stage != "idle" else None
    return (f"Servicios en curso: {services_text}. Ciudad: {city or 'desconocida'}. "
            f"Para cuándo: {when or 'desconocido'}.")
