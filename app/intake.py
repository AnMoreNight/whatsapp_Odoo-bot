"""Greeting + intake: find out what the customer wants cleaned and collect what
each service needs (services.json) before telling them we'll confirm."""

import calendar
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from app import locations, panel_store, services, sizes
from app.conversation import KNOWN_FROM_CHAT, Conversation, ServiceBlock
from app.faq import EVERYDAY_WORDS, PHOTO, SIZE, is_acknowledgement, is_greeting_like
from app.faq import normalize_text as _normalize
from app.layout import Line, lines  # noqa: F401 - imported from here too
from app.panel_store import phrase

_MADRID = ZoneInfo("Europe/Madrid")

# The bot's own phrases can be reworded from the admin panel ("Frases del bot": app/panel_store.py phrase) - read as the bot starts
_OPENING, _PHOTOS, _CLOSING = "Inicio de la conversación", "Fotos", "Cierre de la solicitud"
# the greeting, on a line of its own with a comma after it (greeting_opener) - by Spain's clock, or the customer's own
MORNING = phrase("hello_morning", "Buenos días", _OPENING, "Saludo de 6 a 14 h", "Sin la coma: la pone el bot")
AFTERNOON = phrase("hello_afternoon", "Buenas tardes", _OPENING, "Saludo de 14 a 21 h", "Sin la coma: la pone el bot")
NIGHT = phrase("hello_night", "Buenas noches", _OPENING, "Saludo de 21 a 6 h", "Sin la coma: la pone el bot")
ITEM_QUESTION = phrase("item_question", "¿Qué desea lavar?", _OPENING, "Pregunta qué desea lavar")
CITY_QUESTION = phrase("city_question", "¿En qué ciudad se encuentra?", _OPENING, "Pregunta en qué ciudad se encuentra")
# "En Málaga" - many say the province's city and live in a town far from it (the client:
# "muchos dicen soy de Málaga pero luego son de un pueblo lejano"; the price sheet's prices
# are from its main cities), so they're asked, in the client's words
TOWN_QUESTION = phrase("town_question", "¿Usted se encuentra en la ciudad o en algún pueblo?", _OPENING,
                       "Ciudad o pueblo", "Cuando el cliente dice el nombre de una provincia (\"En Málaga\")")
WHICH_TOWN_QUESTION = phrase("which_town_question", "¿En qué pueblo se encuentra?", _OPENING, "Qué pueblo",
                             "Cuando contesta \"En un pueblo\"")
PROVINCE_TOWN_QUESTION = phrase("province_town_question", "¿En qué pueblo o ciudad se encuentra?", _OPENING,
                                "Pueblo o ciudad", "Una provincia sin ciudad de su nombre (\"Asturias\")")
# "¿Para cuándo lo necesitaría?" isn't asked: "se suele preguntar más adelante cuando ya el
# cliente acepta la propuesta" (client feedback, 2026-11-21) - staff ask it. Said unasked, it's kept.
# client's own wording for "we asked for a photo and it hasn't arrived yet"
# (config/client_reference.json: wording)
WAITING_PHOTO = phrase("waiting_photo", "Quedamos a la espera de la foto para poderle brindar su presupuesto.", _PHOTOS,
                       "Esperando la foto", "Cuando ya se la pedimos y escribe otra cosa")
# ... the day after, to whoever hasn't sent what we asked for, after "Buenos días," or "Buenas tardes," (app/reminder.py) - the
# client's words in v4 of their list (2026-12-22): "Buenos días!, quedamos a la espera de la información solicitada para poder remitirle
# un presupuesto aproximado." The admin panel can change it ("Recordatorios": waiting_info)
WAITING_INFO = "Quedamos a la espera de la información solicitada para poder remitirle un presupuesto aproximado."
# ... as it was until then (2026-12-15): a reminder sent before still reads as one
_WAITING_INFO_BEFORE = ("Quedamos a la espera de la información solicitada para poderle brindar su presupuesto personalizado.",)
PHOTOS_QUESTION = phrase("photos_question", "¿Nos podría mandar fotos de lo que desea lavar ({items}), donde se vean bien "
                                            "las dimensiones y el nivel de suciedad?", _PHOTOS,
                         "Pide fotos de varias cosas", "{items}: lo que ha pedido (\"un sofá y una alfombra\")")
# no "¡Perfecto!" anywhere - the client: "se usa mucho la palabra perfecto, no poner eso, que sea más natural".
# The personalised quote comes next - the client's own line (2026-12-01): "En breve le daremos su
# presupuesto personalizado", which replaces "Muchas gracias. En breve le confirmamos todo" ("Quitar la frase")
METHOD_OUTRO = phrase("method_outro", "En breve le daremos su presupuesto personalizado.", _CLOSING,
                      "El presupuesto llegará", "Cuando ya tenemos todo lo que hace falta")
APPROXIMATE_OUTRO = phrase("approximate_outro", "En breve le daremos un presupuesto aproximado.", _CLOSING,
                           "El presupuesto aproximado llegará", "Cuando no tiene foto y ya ha contestado la lista")
INTAKE_RECEIVED_MESSAGE = f"Muchas gracias. {METHOD_OUTRO}"
INTAKE_RECEIVED_AFTER_PHOTO = f"Gracias por la foto. {METHOD_OUTRO}"  # the photo was the last thing missing
# when the client's message about their method follows (services.json "process_info"), the
# closing leads into it instead, and METHOD_OUTRO follows the method text - the client: "La
# frase de muchas gracias en breve le confirmamos todo no me gusta. Yo pondría: A
# continuación le dejo la información de nuestro método de trabajo" (2026-12-01)
METHOD_INTRO = phrase("method_intro", "A continuación le dejo la información de nuestro método de trabajo.", _CLOSING,
                      "Antes del texto del método", "Va justo antes del Lavado Premium o del tratamiento de chinches")
METHOD_INTRO_AFTER_PHOTO = f"Gracias por la foto. {METHOD_INTRO}"


def waiting_info() -> str:
    """The next day's reminder, after "Buenos días," (app/reminder.py): what the client set in the admin panel ("Recordatorios", in
    force at once), else WAITING_INFO."""
    said = ((panel_store.get("reminders") or {}).get("next_day") or {}).get("text")
    return said.strip() if isinstance(said, str) and said.strip() else WAITING_INFO


def is_reminder(text: str) -> bool:
    """`text` is the next day's reminder - in its wording now, or in one it had before; with the hour's greeting in place of its own,
    if it has one (app/reminder.py text)."""
    rule = (panel_store.get("reminders") or {}).get("next_day") or {}
    versions = (WAITING_INFO, *_WAITING_INFO_BEFORE, rule.get("text") or "", *(rule.get("before") or []))
    said = [" ".join(without_greeting(v.strip()).split()) for v in versions if isinstance(v, str)]
    sent = " ".join((text or "").split())
    return any(v and v in sent for v in said)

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


# a wish said outright: "Quería cita para limpiar mi sofá", "Estoy interesada en la limpieza de moquetas a domicilio"
_WISH_RE = re.compile(
    r"\b(?:quiero|queremos|quer(?:ia|iamos|ria|riamos)|quisier(?:a|amos)|dese(?:o|amos|aria|ariamos)|necesit\w+|"
    r"(?:me|nos) (?:gustaria|interesa|interesaria|vendria bien)|interesad[oa]s?|busc(?:o|amos|aba|abamos|ando)|solicit(?:o|amos|ar))\b")
# ... to know something: "quería saber si las manchas salen" - "preguntar por una limpieza", "consultar disponibilidad y
# presupuesto", "saber el precio", "saber más (información) sobre sus servicios" and "saber para lavar una alfombra" ask for it
_TO_KNOW_RE = re.compile(r"\b(?:saber|preguntar(?:les?|os)?|consultar(?:les?|os)?|(?:una|unas|alguna) (?:dudas?|preguntas?|consultas?))\b"
                         r"(?! (?:por|para (?:limpi|lav)\w+|(?:(?:el|la|los|las|un|una|su|sus|vuestr[oa]s?|mas|algo de) )?"
                         r"(?:informacion|info|disponibilidad|presupuestos?|precios?|tarifas?|citas?)|"
                         r"mas (?:sobre|de|acerca de) (?:el|los|su|sus|vuestr[oa]s?) servicios?)\b)")


# ... right after the wish: "quisiera saber si...", "quería haceros una consulta"
_WISH_TO_KNOW_RE = re.compile(rf"(?: \w+){{0,2}}? {_TO_KNOW_RE.pattern}")


def wants_to_know(text: str) -> bool:
    """A question without "?": "Quisiera saber si la limpieza se hace en el hogar"."""
    said = " ".join(_plain(text).split())
    return any(_WISH_TO_KNOW_RE.match(said, wish.end()) for wish in _WISH_RE.finditer(said))


# "¿Me podéis limpiar un sofá?", "¿Podríais recogerme una alfombra?"
_DO_IT_FOR_ME_RE = re.compile(r"\b(?:me|nos) (?:pod|pued)\w+(?: \w+){0,2} (?:limpiar|lavar|recoger)\b|"
                              r"\b(?:pod|pued)\w+(?: \w+){0,2} (?:limpiar|lavar|recoger)(?:me|nos)(?:l[oa]s?)?\b")


def wants_it(text: str) -> bool:
    """A wish for the thing itself, whatever else they wish to know: "Necesito limpiar varias alfombras y quisiera saber si..." -
    also asked of us: "¿Me podéis limpiar un sofá?"."""
    said = " ".join(_plain(text).split())
    return bool(_DO_IT_FOR_ME_RE.search(said)) or any(not _WISH_TO_KNOW_RE.match(said, wish.end()) for wish in _WISH_RE.finditer(said))


def question_in(text: str) -> str:
    """The question of a message that tells something besides: "Necesito limpiar dos alfombras. ¿Se lavan en casa?" -> "¿Se lavan
    en casa?", "Tengo un sofá y quería saber si el IVA está incluido" -> "si el IVA está incluido". The whole message when it has none."""
    return _told_and_asked(text)[1] or text


def without_questions(text: str) -> str:
    """What they state: "¡Quiero lo mismo en mi casa! ¿Cómo lo hacemos?" -> "¡Quiero lo mismo en mi casa!"."""
    if "¿" in text:
        return re.sub(r"¿[^?]*\?", " ", text)
    return " ".join(sentence for sentence in re.split(r"(?<=[.!?])\s+|\n+", text) if "?" not in sentence)


def _told_and_asked(text: str) -> Tuple[str, str]:
    """A message's question and what it says besides - "" for the question when it has none."""
    asked = re.findall(r"¿[^?]*\?", text) or [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if "?" in s]
    if asked:
        told = text
        for question in asked:
            told = told.replace(question, " ")
        return told, " ".join(asked)
    said = " ".join(_plain(text).split())
    for wish in _WISH_RE.finditer(said):
        to_know = _WISH_TO_KNOW_RE.match(said, wish.end())
        if to_know and said[to_know.end():].strip():
            return said[:wish.start()], said[to_know.end():].strip()
    return text, ""


def looks_like_order_intent(text: str) -> bool:
    """True if `text` names something to clean with no specific question attached - or
    says they want it, whatever else it tells ("Quiero limpiar una alfombra de 2x3, no tiene
    manchas" was taken for a question about stains, and the size was lost). For when the AI
    can't tell (main._asks_for_it). Only meaningful alongside services.detect_services()."""
    if "?" in text:
        return False
    said = _plain(text)
    if _WISH_RE.search(said) and not _TO_KNOW_RE.search(said):
        return True
    return not wants_to_know(text) and not (set(_normalize(text).split()) & _QUESTION_STEMS)


# asking what it costs IS asking for a quote: in the client's real conversations
# ("necesitamos presupuesto para limpieza de sofá", "¿qué precio tendría?") staff
# answer by collecting city/photo/details, not with a general price explanation
# (config/client_reference.json: conversations)
_PRICE_STEMS = _stems("precio precios presupuesto presupuestos cuesta cuestan costaria costo coste tarifa tarifas importe")


_PRICE_STEMS |= _stems("cobrar cobrais cobran cobra cobraria cobrariais cobrarian cobrarias")  # "¿cuánto me cobráis?", "¿qué me cobraríais?"
# "¿cuánto es?", "¿cuánto sería?", "¿cuánto me sale?", "¿cuánto llevan por limpiar un colchón?" - "cuánto" alone could be
# "¿cuánto tarda?"
_HOW_MUCH_RE = re.compile(r"\bcuanto (?:me |nos |le |te )?(?:es|seria|sale|saldria|vale|valdria|llev\w*)\b")
# "¿Podéis pasar a cobrar?": of a job we've done
_TO_BE_PAID_RE = re.compile(r"\b(?:pas|ven|vien)\w* a cobrar\w*\b")
# words of a price that aren't one: that, and "Estoy en la Costa del Sol" (its stem is that of "cuesta")
_NO_PRICE_RE = re.compile(rf"(?<!cuanto )(?<!cuanto me )\bcosta\b|{_TO_BE_PAID_RE.pattern}")


# a company asking - the client follows those up in Odoo's CRM ("propuestas de clientes (empresas)")
_BUSINESS_RE = re.compile(r"\b(?:empresas?|negocios?|oficinas?|local(?:es)? comercial(?:es)?|hotel(?:es)?|"
                          r"hostal(?:es)?|restaurantes?|despachos?|clinicas?|comunidad de (?:vecinos|propietarios))\b")


def mentions_business(text: str) -> bool:
    """"Somos una empresa", "la moqueta de la oficina", "un hotel" - a company's request."""
    return bool(_BUSINESS_RE.search(_plain(text)))


# work outside the catalogue, for when the AI can't tell it ("servicio": "other"): a cleaning verb and, right after
# it or further on in its list, something we have no entry for - "limpiar: 6 ventanas, ... y el horno", "el sofá y la
# cocina". Not where an item is ("el sofá de la cocina", "limpieza en casa")
_DETERMINERS = (r"(?:(?:el|la|los|las|un|una|unos|unas|uno de|una de|un par de|algunos|algunas|mi|mis|su|sus|nuestra|nuestro|toda|todo|todas|todos|varias|varios|"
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
# an upholstered piece we have no entry for, asked for on its own (with a sofa or a mattress it goes with it) - not "los
# cojines los lavamos nosotros"
_OTHER_PIECE_RE = re.compile(r"\b(?P<what>(?:cabeceros?|cabezal(?:es)?|pufs?|puffs?|canapes?|cojines|almohadas?)\b"
                             r"(?![^.,;?!\n]*\bl[oa]s? (?:lavo|lavamos|limpio|limpiamos)\b)[^.?!\n]*)")
_OTHER_PESTS_RE = re.compile(r"\b(?P<what>(?:cucarachas?|pulgas|hormigas|ratones|ratas|termitas|carcoma|avispas|garrapatas)\b[^.?!\n]*)")


_WANTS_CLEANING_RE = re.compile(r"\b(?:limpi|lav)\w+|\b(?:quiero|queria|quisiera|necesito|seria|es para)\b")


def _folded(text: str) -> str:
    """In lower case, without accents - and as long as `text`, to find in it what's found here."""
    return "".join(unicodedata.normalize("NFKD", c)[:1].lower()[:1] or c for c in text)


def other_work(text: str) -> Optional[str]:
    """The work outside the catalogue a message asks for, in the customer's words, by the words
    above - None when it asks for none. An item of ours named after it isn't part of it."""
    folded = _folded(text)
    ours = services.detect_services(text)
    found = None if any(services.get(key).whole_place for key in ours) else _OTHER_CLEANING_RE.search(folded)
    cut = [start for start, _ in services.mentions(text)] if found else []
    if not found:
        found = _OTHER_TRADE_RE.search(folded) or (None if ours else _OTHER_PESTS_RE.search(folded))
    if not found and not ours and (asks_for_quote(text) or _WANTS_CLEANING_RE.search(folded)):
        found = _OTHER_PIECE_RE.search(folded)
    if not found:
        return None
    start = found.start("what")
    end = min([found.end("what")] + [at for at in cut if at > start])
    if end < found.end("what"):  # cut where an item of ours is named: "las ventanas y dos [colchones]"
        return re.sub(r"(?:[\s,;:]|\by|\be|\b(?:un|una|unos|unas|el|la|los|las|mi|mis)|\d+)+$", "", text[start:end]).strip()[:200] or None
    return text[start:end].strip(" ,;:")[:200] or None


# "limpieza a fondo", "un servicio de limpieza profesional" - of what, they haven't said
_ANY_CLEANING = frozenset("limpieza limpiezas limpiar lavado lavados lavar tapiceria tapicerias tapizados domicilio fondo general "
                          "profunda profesional completa integral en".split())


def _names_no_work(what: str) -> bool:
    """"limpieza en Madrid", "lavado de tapicerías a domicilio": no work of its own yet."""
    return set(re.findall(r"[a-z]+", _plain(_without_place(what)))) <= _START_WORDS | _ANY_CLEANING


def settle_other_work(conversation: Conversation, extraction: "Extraction", text: str) -> None:
    """Work outside the catalogue named in a job that takes in the whole place (services.json
    "whole_place": the windows in an end-of-works cleaning, the curtains the bugs are in) is
    part of that job: a note on it, not something for a specialist. Nor is a cleaning of nothing in
    particular ("...información sobre el servicio de limpieza en Madrid", the website's own
    button): they're asked what they'd like cleaned."""
    what = extraction.services.get(services.OTHER, {}).get("what")
    if what and _names_no_work(what):
        del extraction.services[services.OTHER]
        return
    collecting = [b.service for b in conversation.services] if conversation.is_collecting() else []
    whole = next((key for key in [*extraction.services, *services.detect_services(text), *collecting]
                  if services.get(key).whole_place), None)
    if what and whole:
        del extraction.services[services.OTHER]
        extraction.services.setdefault(whole, {})
        if not services.says_already(extraction.notes.get(whole), what):
            extraction.notes[whole] = "; ".join(filter(None, [extraction.notes.get(whole), what]))[:300]


_START_WORDS = frozenset("""
    hola buenas buenos buen dia dias tardes noches muy que tal queria quisiera quiero queriamos deseo me nos gustaria
    vi visto he su sus vuestra vuestro vuestros vuestras anuncio publicidad web pagina mayor tener recibir conseguir necesito esto
    podrian podria pueden puede podeis pedir pedirles solicitar hacer saber consultar preguntar informacion info
    informarme informacio presupuesto presupuestos precio precios tarifa tarifas servicio servicios hacen ofrecen
    teneis tienen un una unos unas el la los las de del sobre para por favor porfa gracias y o a darme dar mas
    sr cleaner srcleaner limpieza limpiezas limpiar lavado lavados lavar tapiceria tapicerias tapizados domicilio domiclo
    como funciona funcionan funcionais trabajan trabajais aproximado aproximada aprox orientativo orientativa estimado
""".split())
_START_TOPICS = frozenset({"informacion", "info", "informarme", "informacio", "presupuesto", "presupuestos", "precio",
                           "precios", "tarifa", "tarifas"})
# what we do, wanted or asked about: "Quiero una limpieza", "¿Qué servicios hacen?" - not "Muy buen servicio, gracias"
_START_WORK = frozenset({"servicio", "servicios", "limpieza", "limpiezas", "limpiar", "lavado", "lavados", "lavar",
                         "tapiceria", "tapicerias", "tapizados"})
_START_WANTS = frozenset({"queria", "quisiera", "quiero", "queriamos", "deseo", "gustaria", "necesito", "pedir", "solicitar",
                          "hacen", "ofrecen", "teneis", "tienen"})


def _without_place(text: str) -> str:
    """The message without the place it names, if it's one we know ("...el servicio de limpieza en Madrid")."""
    city, rest = _find_city(text)
    return rest if city and _place(city) else text


def _without_no_photo(text: str) -> str:
    """The message without what it says of having no photo: "En este momento no tengo foto pero quiero un presupuesto
    aproximado" asks for a quote."""
    if not says_no_photo(text):
        return text
    return " ".join(part for part in re.split(r"[,;.:!?\n]|\b(?:pero|y|asi que)\b", text) if not re.search(r"\bfoto", _plain(part)))


_ASKS_WHAT_RE = re.compile(r"\bque (?!tal\b)(?:\w+ ){0,3}?(?:limpi|lav|hac|ofrec|ten|tien)\w*")  # "¿Qué más limpiáis?"
_WHAT_WE_DO_RE = re.compile(
    r"(?<!\blo )\b(?:que (?:(?:tipos?|clases?|de|cosas?|servicios?|trabajos?|limpiezas?|tapicerias?|superficies) )*"
    r"(?:limpi(?:ais|an)|lav(?:ais|an)|hac(?:eis|en)|ofrec(?:eis|en)|realiz(?:ais|an)|teneis|tienen)|a que (?:os|se) dedic(?:ais|an))"
    r"(?: (?:exactamente|concretamente|normalmente|ustedes|vosotros|en general))*$")


def asks_what_we_do(text: str) -> bool:
    """What we clean or do, in general, and nothing besides: "¿Qué limpiáis exactamente?", "Hola, ¿qué servicios hacéis?", "¿A qué os
    dedicáis?" - not "¿Qué hacéis si no sale la mancha?"."""
    parts = [part.strip() for part in re.split(r"[.,;:!?¡¿\n]+", _plain(_without_place(text))) if part.strip()]
    return any(map(_WHAT_WE_DO_RE.search, parts)) and not services.detect_services(text) and all(
        _WHAT_WE_DO_RE.search(part) or set(part.split()) <= _START_WORDS for part in parts)


def asks_to_start(text: str) -> bool:
    """A request for information or a quote that names nothing yet ("Buenos días, quería
    información", "Quiero presupuesto", "¿Qué servicios hacen?"), in so many words - put any other way, the AI tells it
    (Opening): answered as staff do, asking what to clean and where - not the FAQ's guess, nor "no le he entendido". Also when it says
    where: what the buttons on the client's website write for them ("Hola SR CLEANER! He visto
    vuestra web y quería información sobre el servicio de limpieza en Madrid. ¿Cómo funcionáis?",
    "...vuestra web de Zaragoza y quería un presupuesto.") is how one in twenty chats begins. And when it says they've no
    photo (_without_no_photo)."""
    if asks_what_we_do(text):
        return True
    asked = _without_no_photo(text)
    for said in (asked, _without_place(asked)):
        words = set(re.findall(r"[a-z]+", _plain(said)))
        if words and words <= _START_WORDS:
            return (bool(words & _START_TOPICS) or bool(words & _START_WORK and (words & _START_WANTS or "?" in text))) \
                and not services.detect_services(text)
    return False


# "¿Hablo con SR Cleaner?", "¿Es el WhatsApp de SR Cleaner Costa del Sol?": they've still to say what they want
_IS_IT_US_RE = re.compile(r"\b(?:(?:estoy )?(?:habl\w+|contact\w+) con|es|sois)(?: (?:el|la|los|de|whatsapp|telefono|numero|empresa))*"
                          r" \W*(?:sr|senor|srcleaner)\W*(?:cleaner)?\b")


def without_us(text: str) -> str:
    """The message without its asking whether it's us - and the name of the place after ours ("SR Cleaner Costa del Sol")."""
    folded, kept, at = _folded(text), [], 0
    for found in _IS_IT_US_RE.finditer(folded):
        end = found.end() + re.match(r"(?:[ *]+(?:del?|la|los|las|en|[A-ZÁÉÍÓÚÑ]\w*)\b)*", text[found.end():]).end()
        kept.append(text[at:found.start()])
        at = end
    return "".join(kept) + text[at:] if kept else text


def without_opening(text: str) -> str:
    """The message without the sentences that only open it ("Hola SR CLEANER! He visto vuestra web y quería
    información... ¿Cómo funcionáis?", "¿Hablo con SR Cleaner?"), where they go on to say what they want ("Sería un sofá de 3
    plazas"): as it is when nothing is left, or nothing opens it."""
    own = [sentence for sentence in re.split(r"(?<=[.!?])\s+|\n+", text) if re.search(r"\w", sentence)
           and not set(re.findall(r"[a-z]+", _plain(_without_place(without_us(sentence))))) <= _START_WORDS]
    return " ".join(own) if own else text


def known_place(text: str) -> Tuple[Optional[str], Optional[str]]:
    """The place a message names, when it's one we know, and where in it ("en Madrid, en Chamberí")."""
    city, _, area = _find_city_area(text)
    return (city, area) if city and _place(city) else (None, None)


# whether we work where they are: "¿Trabajáis en Málaga?", "Venís a Coín?", "Quería saber si dais servicio en León" -
# not when, how or for how much ("¿Cuándo vienen a Málaga?")
_GO_THERE_RE = re.compile(r"\b(?:trabaj(?:ais|an|as|a)|servicios?|atend\w+|atiend\w+|est(?:ais|an|as)|desplaz(?:ais|an|as)|encontrais|"
                          r"encuentran|venis|vien(?:en|es)|vais|van|llegais|llegan|cubris|cubren|recog(?:eis|en|ida)|limpi(?:ais|an|as)|"
                          r"lavais|lavan)\b")
_WHICH_AREAS_RE = re.compile(r"\b(?:que|cual|cuales)(?: \w+){0,3}? (?:zonas?|provincias?|ciudad(?:es)?|sitios|localidades|municipios|lugares)\b|"
                             r"\bdonde (?:trabaj\w+|dais|dan|prest\w+|atend\w+|atiend\w+|estais|estan (?:ustedes|ubicad\w+|situad\w+)|os encontrais|"
                             r"se encuentran(?! (?:el|la|los|las|mi|mis)\b))|\btoda espana\b|\bmi zona\b")
_AREA_OF_RE = re.compile(r"^(?:(?:la|el|los|las|un|algun) )?(?:zona|provincia|parte|ciudad|pueblos?|municipios?|localidad|alrededores|cerca)s? del? ")
_SOMETHING_ELSE_RE = re.compile(r"\b(?:cuando|cuant[oa]s?|como|quien|por que|que (?:dias?|horas?|horario))\b")


def area_asked(text: str) -> Optional[str]:
    """The place a message asks whether we go to ("¿Trabajáis en Málaga?", "Hola, venís a Coín?"), as they
    write it; "" when it asks where we work ("¿En qué zonas estáis?"), None when it asks neither."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        folded = _folded(sentence)
        go = _GO_THERE_RE.search(folded)
        if not go or not ("?" in sentence or _TO_KNOW_RE.search(folded)) or _SOMETHING_ELSE_RE.search(folded):
            continue
        for at in re.finditer(r"\b(?:en|a|al|por|hasta)\s+", folded):
            start = at.end() + (_AREA_OF_RE.match(folded[at.end():]) or re.match("", "")).end()  # "por la zona de Padrón"
            words = re.split(r"[,;:()/?]", sentence[start:])[0].split() if at.start() >= go.end() else []
            for n in range(min(len(words), 7), 0, -1):
                name = " ".join(words[:n]).strip(" .!")
                if name and _place(name) and (name[0].isupper() or not _everyday(name)):
                    return name
        if _WHICH_AREAS_RE.search(folded):
            return ""
    return None


# asking what we need to know for the quote: "¿Qué necesitáis saber?", "¿Qué datos os mando?", "Hola, ¿cómo funciona?"
_WHAT_NEEDED_RE = re.compile(r"\bque (?:necesit\w+|hace falta|datos|informacion|tengo que (?:mandar|enviar|decir|hacer))\b|"
                             r"\b(?:me|nos) (?:pod\w+|puede[ns]?) ayudar\b|\bayudar(?:me|nos)\b|\bcomo funciona(?:is|n)?\W*$")


# "...quería saber si hay posibilidad de limpiarlo", "¿La podríais lavar?", "¿Lo podéis hacer?", "¿Podéis limpiar mi sofá?"
_CAN_YOU_RE = re.compile(r"\b(?:posibilidad|posible|pued\w+|pod\w+)(?: \w+){0,2} (?:limpiar|lavar)l[oa]s?\b|"
                         r"\b(?:l[oa]s?|se) (?:pued\w+|pod\w+) (?:limpiar|lavar|hacer)(?=\W*$)|"
                         r"\b(?:pued\w+|pod\w+) (?:limpiar|lavar) (?:mis?|nuestr[oa]s?|est[eao]s?)\b")


# what's asked is when, where or how, not whether: "¿Cuándo podrías venir a limpiarme las sillas?", "¿Qué día me podéis limpiar
# el sofá?"
_ASKS_ELSE_RE = re.compile(r"\b(?:cuando|cuant[oa]s?|donde|como|que (?:dia|dias|hora|fecha)|cual(?:es)?|quien(?:es)?)(?: \w+){0,3}\W*$")


def asks_if_possible(text: str) -> bool:
    """Whether we can clean what they've told us about, or name: that's asking for it - the photo will tell. Not when
    they ask when or how we'd do it."""
    said = " ".join(_plain(text).split())
    return any(not _ASKS_ELSE_RE.search(said[:match.start()])
               for match in [*_CAN_YOU_RE.finditer(said), *_DO_IT_FOR_ME_RE.finditer(said)])


# whether we do it: "¿Limpiáis alfombras?", "¿Hacéis limpieza de sofás a domicilio?", "¿Tenéis servicio de limpieza de colchones?"
_WE_DO_RE = re.compile(r"\b(?:limpi(?:ais|an)|lav(?:ais|an)|hac(?:eis|en)|realiz(?:ais|an)|ofrec(?:eis|en)|trabaj(?:ais|an)|teneis|tienen|dais|dan)\b")
_WE_DO_WORDS = _START_WORDS - _START_TOPICS | frozenset("""limpiais limpian lavais lavan haceis realizais realizan ofreceis dais dan con si
                                                        tambien ustedes vosotros""".split())


def _only_names(sentence: str) -> bool:
    """Nothing but something to clean, with words of wanting or doing it: "¿Hacéis limpieza de sofás en Algeciras?", "Y sofá ?" - not
    "¿Limpiáis sofás de cuero?", "¿Cómo limpiáis los sofás?", nor where a rug is washed ("¿Laváis las alfombras a domicilio?")."""
    said, named = " ".join(_plain(services.without_names(_without_place(sentence))).split()), services.detect_services(sentence)
    return (bool(named) and set(re.findall(r"[a-z]+", said)) <= _WE_DO_WORDS and not _SOMETHING_ELSE_RE.search(said)
            and not _ASKS_WHAT_RE.search(said) and not ("domicilio" in said and any(services.get(key).picked_up for key in named)))


def _sentences(text: str) -> List[str]:
    return [part for part in re.split(r"(?<=[.!?])\s+|\n+", text) if re.search(r"\w", part)]


def asks_if_we_clean(text: str) -> bool:
    """Only whether we clean what they name, and nothing besides, as the AI tells it (ai_match "pregunta_servicio")."""
    return any(_only_names(sentence) and ("?" in sentence or bool(_TO_KNOW_RE.search(_plain(sentence))))
               and bool(_WE_DO_RE.search(_plain(sentence))) for sentence in _sentences(text))


def asks_to_start_loosely(text: str) -> bool:
    """The start of a request worded in a way asks_to_start's words don't cover - for when
    nothing else answered the message (no FAQ answer, nothing to clean named) and the AI can't
    judge it (Opening): a word for a quote or information ("Me gustaría tener un
    presupuesto"), or asking what we need to know ("¿Qué necesitáis saber?")."""
    return bool(set(re.findall(r"[a-z]+", _plain(text))) & _START_TOPICS) or asks_what_we_need(text)


def asks_what_we_need(text: str) -> bool:
    """"¿Qué necesitáis saber?", "¿Qué datos os mando del sofá?": told, also if we've just asked it."""
    return bool(_WHAT_NEEDED_RE.search(_plain(text)))


@dataclass
class Opening:
    """What a message that names nothing to clean asks us for (main._opening). The client (2026-12-17), on the message one of
    their adverts writes for the customer - "Hola, Sr. Cleaner. Quiero consultar disponibilidad y presupuesto para una limpieza a
    domicilio" -, answered with what the FAQ says of travel costs: "No ha contestado bien. No ha preguntado que desea lavar. En q
    ciudad esta". What such a message asks for is read, not looked up in a list of words: each advert, each button and each
    customer puts it their own way."""
    starts: bool = False  # a quote, an appointment, information, a cleaning: answered with what to clean and where
    question: str = ""  # ... and something else they want to know, in their words: answered with them
    returns: bool = False  # it takes up what we talked about another day ("Sí, quiero el servicio", "¿Cuánto era?")
    announces: bool = False  # only that they're about to ask us something ("Quería preguntaros una cosa"): "Dígame."
    maybe: bool = False  # its words may ask for it, and the AI couldn't be asked: only once the FAQ has nothing on it


def opening_from_ai(parsed: dict, text: str) -> Opening:
    """The AI's answer (ai_match.ai_read_opening): the words it gives have to be the message's - a piece of it, or several
    ("pedir presupuesto; dime qué datos te hacen falta")."""
    words = set(re.findall(r"\w+", _plain(text)))

    def said(key: str) -> str:
        quote = parsed.get(key)
        own = re.findall(r"\w+", _plain(quote)) if isinstance(quote, str) else []
        return quote.strip() if own and (words.issuperset(own) or _mentioned_in(quote, text)) else ""
    if parsed.get("anuncia") is True:
        return Opening(announces=True)
    return Opening(bool(said("pide")), said("pregunta"), bool(said("vuelve")))


# what a quote is asked for with: a question of nothing else is the request itself ("¿Cuánto cobráis?", "¿Qué precio tiene?")
_ASKING_STEMS = _stems(" ".join(_START_WORDS) + " cuanto contar contais cuentan decir decis dicen pasar pasais pasan enviar enviais "
                       "mandar mandais mandaros mandarles indicar indicais facilitar dais dan haceis sin compromiso foto fotos aqui "
                       "whatsapp") | _PRICE_STEMS


# "Necesito cambiar la cita", "¿Puedo anular mi cita?", "Tengo cita mañana": the one they have - not "una cita", "¿Cómo se pide la cita?"
_THEIR_APPOINTMENT_RE = re.compile(r"\b(?:mi|nuestra|esa|ten(?:go|emos|ia|iamos)(?: una)?) (?:\w+ )?cita\b|^[^?¿]*\bla cita\b[^?]*$")


def asks_for_us(question: str, asks_date: Callable[[str], bool]) -> bool:
    """A question that asks for a quote, a day (`asks_date`: budget.asks_for_date) or what we need to know, and nothing else - not
    "¿Cobráis el desplazamiento?", "¿Los precios llevan el IVA?" -, or that only names what to clean ("Alfombras? Y sofá? También colchón")."""
    return asks_to_start(question) or asks_what_we_need(question) or asks_date(question) or (
        asks_for_quote(question) and set(_normalize(question).split()) <= _ASKING_STEMS) or (
        bool(_sentences(question)) and all(map(_only_names, _sentences(question))))


def _asks_for_something(text: str, asks_date: Callable[[str], bool]) -> bool:
    """Its words ask for a quote, a day, information or a cleaning - or may."""
    said = _plain(text)
    wants = bool(_WISH_RE.search(said)) and (bool(set(re.findall(r"[a-z]+", said)) & _START_WORK) or "interes" in said)
    return wants or asks_date(text) or asks_to_start_loosely(text) or asks_for_quote(text) or asks_to_start(text)


def opening_from_words(text: str, asks_date: Callable[[str], bool]) -> Opening:
    """The same by its words, for when the AI can't be asked, and for what they wrote another day (history.Chat.opened).
    What it tells, and each of its questions, are judged apart: one that only asks for what it has asked for already - the price, a
    day, what we need (asks_for_us) - is the request itself; any other is something else they want to know ("Me interesa, pero solo
    puedo en fin de semana, ¿trabajáis los sábados?"). `asks_date`: whether a text asks for a day (budget.asks_for_date)."""
    if services.detect_services(text) or other_work(text):
        return Opening()
    told, asked = _told_and_asked(text)
    returns = opens_with_yes(text)
    if asks_to_start(text):
        return Opening(True, "", returns)
    questions = re.findall(r"¿[^?]*\?", asked) or ([asked] if asked else [])
    besides = [question for question in questions if not asks_for_us(question, asks_date)]
    if besides and (_asks_for_something(told, asks_date) or len(besides) < len(questions)
                    or (len(besides) > 1 and any(_asks_for_something(question, asks_date) for question in besides))):
        return Opening(True, " ".join(besides), returns)
    return Opening(bool(asked) and asks_to_start(told), "", returns, maybe=_asks_for_something(text, asks_date))


def asks_for_quote(text: str) -> bool:
    """True if `text` asks for a price/quote. Only meaningful alongside services.detect_services()."""
    return bool(set(_normalize(_NO_PRICE_RE.sub(" ", _plain(text))).split()) & _PRICE_STEMS) or bool(_HOW_MUCH_RE.search(_plain(text)))


def part_of_day(at: Optional[float] = None) -> str:
    """"morning" (6 to 14 h), "afternoon" (14 to 21 h) or "night" by Spain's local clock - now, or `at` that time. What goes by
    it is keyed by it, not by the greeting: the panel may word two greetings alike ("Hola")."""
    hour = datetime.fromtimestamp(time.time() if at is None else at, _MADRID).hour
    return "morning" if 6 <= hour < 14 else "afternoon" if 14 <= hour < 21 else "night"


def spain_salutation(at: Optional[float] = None) -> str:
    """Buenos días / Buenas tardes / Buenas noches by Spain's local clock - now, or `at` that time."""
    return {"morning": MORNING, "afternoon": AFTERNOON, "night": NIGHT}[part_of_day(at)]


# each part of the day's greeting - its phrase, and the word that names it in any wording ("Buenos días", "buenas tardes")
_GREETING_KEYS = {"morning": ("hello_morning", "dia"), "afternoon": ("hello_afternoon", "tarde"), "night": ("hello_night", "noche")}


# between two parts' greetings, of one written for either: the part's word alone after "/", "o" or "u" - "Buenos días/tardes", "Buenos
# días o tardes" -, and a whole greeting after any stop, "y", "o" or "u" too (_HEDGE_TO_GREETING_RE): "Buenos días / Buenas tardes",
# "Buenos días o buenas tardes", "Buenos días, buenas tardes", "Buenos días - Buenas tardes", "Buenos días y buenas tardes" - not
# "Buenos días, tarde o temprano..." nor "Buenos días, buenas noticias"; nor across a bracket: "(o buenas tardes)" would leave its ")"
_HEDGE_RE = re.compile(r"\s*(?:/|\bo\b|\bu\b)\s*")
_HEDGE_TO_GREETING_RE = re.compile(r"[^\w(\[{]*(?:\b[you]\b[^\w(\[{]*)?")
# what may come before a part's greeting at the opening: "Hola, buenas tardes", "Buenas, buenos días", "Hola buenas, buenos días",
# "Muy buenas noches"
_BEFORE_GREETING_RE = re.compile(r"(?:hola|muy|buenas)\b[\W_]*")


def _greetings() -> Dict[str, "re.Pattern[str]"]:
    """Each part of the day's greeting, however it's written: in its own words ("buenos dias"), or in a wording the panel gave it
    that names the part ("Muy buenas tardes") - not one that doesn't ("Hola"): that greets at any hour."""
    found = {}
    for part, (key, word) in _GREETING_KEYS.items():
        wordings = {r"[\W_]+".join(map(re.escape, re.findall(r"[a-z0-9]+", _plain(said)))) for said in panel_store.phrase_versions(key)
                    if re.search(rf"\b{word}s?\b", _plain(said))}
        found[part] = re.compile("|".join(sorted(wordings - {""}, key=len, reverse=True) + [rf"buen[oa]?s?\s+{word}s?"]))
    return found


def opening_greeting(text: str) -> Tuple[Set[str], Optional[Tuple[int, int]]]:
    """The parts of the day ("morning", "afternoon", "night") whose greeting `text` opens with, however it's written - "Buenos días",
    "¡Buenos días!", "Hola, buenos días.", "buenas tardes", "Buenos dias", "Muy buenas noches", "Buenas, buenos días", a wording the
    panel gave it - and where those words are in it. Two parts for one written for either ("Buenos días/tardes", "Buenos días o
    buenas tardes", "Buenos días, buenas tardes"), and the span over all of it. (set(), None) when it opens with none: "Hola" and
    "Buenas" greet at any hour."""
    flat = _same_length_plain(text)
    starts = [re.match(r"[\W_]*", flat).end()]
    while True:  # past "Hola, ", "Buenas, ", "Hola, muy "...: where a part's greeting may begin
        before = _BEFORE_GREETING_RE.match(flat, starts[-1])
        if before is None:
            break
        starts.append(before.end())
    greetings = _greetings()

    def greeted_at(start: int) -> List[Tuple[int, str]]:
        return [(match.end(), part) for part, greeting in greetings.items() for match in [greeting.match(flat, start)]
                if match and not flat[match.end():match.end() + 1].isalnum()]
    found = [(end, start, part) for start in starts for end, part in greeted_at(start)]
    if not found:
        return set(), None
    end = max(found)[0]
    parts, start = {part for at, _, part in found if at == end}, min(start for at, start, _ in found if at == end)
    while True:  # "Buenos días/tardes", "Buenos días / Buenas tardes", "Buenos días, buenas tardes": either
        joint, alone = _HEDGE_TO_GREETING_RE.match(flat, end), _HEDGE_RE.match(flat, end)
        more = [(at, part) for at, part in greeted_at(joint.end()) + ([
            (match.end(), part) for part, (_, word) in _GREETING_KEYS.items() for match in [re.compile(rf"{word}s?\b").match(flat, alone.end())]
            if match] if alone else []) if part not in parts]
        if not more:
            break
        end = max(at for at, _ in more)
        parts |= {part for at, part in more if at == end}
    return parts, (start, end)


def greeting_for(text: str, part: str) -> str:
    """`text` with the greeting it opens with as `part` of the day's, in our words: "Buenos días, ..." in the afternoon is "Buenas
    tardes, ...", "¡Buenos días! ..." "¡Buenas tardes! ...", one written for either ("Buenos días/tardes, ...") the hour's - as it is
    when it opens with that one alone, or with none. The panel's greeting opening with "Hola" or "Muy" ("Hola, buenas tardes") takes
    the place of all of the opener: "Hola, buenos días" isn't "Hola, hola, buenas tardes"."""
    parts, span = opening_greeting(text)
    if not parts or parts == {part}:
        return text
    start, end = span
    said = {"morning": MORNING, "afternoon": AFTERNOON, "night": NIGHT}[part]
    first = re.match(r"[\W_]*", text).end()
    if start > first and re.match(r"(?:hola|muy)\b", _plain(said)):
        start = first
    elif text[start:start + 1].islower():  # "Hola, buenos días"
        said = said[:1].lower() + said[1:]
    return _replaced(text, start, end, said)


def _replaced(text: str, start: int, end: int, said: str) -> str:
    """`text` with `said` in place of what's from `start` to `end`, the "¡" and "!" ("¿", "?") around it still in pairs: an "!" there
    that closed a "¡" before it goes after `said` - "¡Hola! Buenos días, ..." is "¡Hola, buenas tardes!, ...", not "¡Hola, buenas
    tardes, ..." -, a "¡" there closed after it before `said`."""
    before, cut, after = text[:start], text[start:end], text[end:]
    for opening, closing in ("¡!", "¿?"):
        closed = cut.count(closing) - cut.count(opening)
        if closed > 0:
            said += closing * min(closed, max(before.count(opening) - before.count(closing), 0))
        elif closed < 0:
            said = opening * min(-closed, max(after.count(closing) - after.count(opening), 0)) + said
    return before + said + after


# a greeting for any hour: "Hola", "Buenas", "Muy buenas", "Hola, buenas" - not "Buenas tardes". "Buenas" as a greeting: closing
# what it says ("Buenas, ...", "¡Buenas!", "Muy buenas\n...") or in "Hola buenas" - not as in "Buenas noticias: ...", "Muy buenas fotos..."
_NEUTRAL_OPENER_RE = re.compile(r"[\W_]*(?P<all>(?:hola\b[\W_]*)?(?:muy\s+)?(?P<word>hola|(?<=hola\s)buenas|buenas(?=[^\S\n]*(?:[^\w\s]|\n|$))))\b"
                                r"(?![\W_]*(?:dia|tarde|noche)s?\b)")


def with_greeting(text: str, part: str) -> str:
    """`text` greeted as `part` of the day, in our words: the greeting it opens with made that part's (greeting_for); one for any hour
    given the part's words - "Buenas, quedamos..." is "Buenas tardes, quedamos...", "Hola, quedamos..." "Hola, buenas tardes,
    quedamos...": not a second greeting before it -; with none ("Buenas noticias: ..." too), the part's on a line of its own before
    it. The rest as written."""
    if opening_greeting(text)[0]:
        return greeting_for(text, part)
    said = {"morning": MORNING, "afternoon": AFTERNOON, "night": NIGHT}[part]
    neutral = _NEUTRAL_OPENER_RE.match(_same_length_plain(text))
    if neutral is None:
        return f"{said},\n{text}"
    start, end = neutral.span("all")
    if not re.match(r"(?:hola|muy)\b", _plain(said)):  # the panel's greeting doesn't open with them: theirs is kept
        if neutral.group("word") == "hola":
            return text[:end] + ", " + said[:1].lower() + said[1:] + text[end:]  # "Hola" + ", buenas tardes"
        start = neutral.start("word")  # "Muy buenas" + " tardes"
    if text[start:start + 1].islower():
        said = said[:1].lower() + said[1:]
    return _replaced(text, start, end, said)


def without_greeting(text: str) -> str:
    """What `text` says after the greeting it opens with - one for any hour too: "Buenos días!, quedamos a la espera..." and "Buenas,
    quedamos a la espera..." -> "quedamos a la espera..."."""
    _, span = opening_greeting(text)
    neutral = None if span else _NEUTRAL_OPENER_RE.match(_same_length_plain(text))
    end = span[1] if span else neutral.end("all") if neutral else 0
    return text[end:].lstrip(" \n!¡,.;:") if end else text


_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre")


def spain_day(at: float) -> str:
    """"8 de septiembre" - with the year when it isn't this one's."""
    when = datetime.fromtimestamp(at, _MADRID)
    year = "" if when.year == datetime.now(_MADRID).year else f" de {when.year}"
    return f"{when.day} de {_MONTHS[when.month - 1]}{year}"


def month_to_come(when: str, said_at: float) -> bool:
    """"Para finales de enero", "el 20 de febrero", said at `said_at`: that day, or the month they name, isn't over yet."""
    said, today = datetime.fromtimestamp(said_at, _MADRID).date(), datetime.now(_MADRID).date()
    for number, month in enumerate(_MONTHS, 1):
        for named in re.finditer(rf"(?:\b(\d{{1,2}})(?: de)? )?\b{month}\b", _plain(when)):
            year = said.year + (number < said.month)
            last = calendar.monthrange(year, number)[1]
            if today <= date(year, number, min(max(int(named.group(1) or last), 1), last)):
                return True
    return False


_SALUTATIONS = {"dia": MORNING, "tarde": AFTERNOON, "noche": NIGHT}
_SALUTATION_RE = re.compile(r"\bbuen[oa]?s? (dia|tarde|noche)s?\b")  # "bueno días", "buenos tardes" too


def greeting_opener(text: str = "") -> str:
    """"Buenas noches," - on a line of its own, as the client writes it (2026-12-01: "Buenas
    noches, / ¿En qué ciudad se encuentra? / ..."; it was "¡Hola! ¡Buenas noches!") - with the
    customer's own salutation when they gave one ("hola, buenas tardes" isn't answered with
    "buenos días"), else Spain's clock."""
    said = _SALUTATION_RE.search(_plain(text))
    return f"{_SALUTATIONS[said.group(1)] if said else spain_salutation()},"


_GREETING_LINE_RE = re.compile(rf"^({'|'.join(re.escape(said) for said in (MORNING, AFTERNOON, NIGHT))}),(\n|$)")


def is_greeting(text: str) -> bool:
    """Whether a reply of ours opens with the greeting (greeting_opener)."""
    return bool(_GREETING_LINE_RE.match(text or ""))


# a message opening with one of these is greeted back, whatever the reply is - as the
# client's staff do ("Hola, ¿hacen factura?" -> "Buenas tardes, / Sí, ...")
_GREETING_OPENING_RE = re.compile(rf"(?:muy )?(?:(?:h?ola|buenas|hey|hi|hello)\b|{_SALUTATION_RE.pattern})")


def opens_with_greeting(text: str) -> bool:
    words = [re.sub(r"(\w)\1+", r"\1", w) for w in re.findall(r"[a-z]+", _plain(text))]  # "holaaa" -> "hola"
    return bool(words) and (bool(_GREETING_OPENING_RE.match(" ".join(words))) or is_greeting_like(words[0], _GREETING_WORDS))


_GREETING_WORDS = {"hi", "hello", "hey", "hola", "buenas"}  # give or take a typo: "Holii"


def hello_back(text: str) -> str:
    """The greeting to open the reply with - "" unless the customer's message opens with one."""
    return greeting_opener(text) if opens_with_greeting(text) else ""


# a message made only of these words (in any combination, give or take a typo) is a
# greeting: "Hola", "Hola, buenos días", "Muy buenas", "Buenas, ¿qué tal?"
_GREETING_TRIGGERS = {
    "hi", "hello", "hey", "menu", "start", "hola", "buenas", "muy buenas",
    "buenos dias", "buenas tardes", "buenas noches", "buen dia", "que tal", "q tal", "k tal",
}
_HOW_ARE_YOU_RE = re.compile(r"\bcomo (?:le )?(?:esta|estas|estan|estais|va todo)\b")  # "Hola, ¿cómo está?" greets too
_ANYONE_RE = re.compile(r"\b(?:hay alguien|(?:esta|estas|estan|estais|sigue|sigues|siguen|seguis) ahi|me (?:lee|lees|leen|leeis))\b")


def only_greets(text: str) -> bool:
    """"Hola, buenos días", "¿Qué tal?", "Hola, ¿cómo está?" - nothing said yet."""
    said = _SALUTATION_RE.sub("hola", _plain(text))
    rest = _HOW_ARE_YOU_RE.sub(" ", said)
    return is_greeting_like(said, _GREETING_TRIGGERS) or (
        rest != said and (not re.search(r"\w", rest) or is_greeting_like(rest, _GREETING_TRIGGERS)))


# they ask us to phone them: "¿Me pueden llamar?", "Llámenme", "Pueden llamarme al...", "que me llamen", "¿Me llamáis?",
# "Prefiero una llamada", "para hablarlo por teléfono", "¿Os puedo llamar?", "Dadme un toque" - not "No me llamen",
# "Me han llamado", "Me llamaron", "Me llamo Ana", "se llama"
_CALL_ME_RE = re.compile(
    r"\bllam(?:a|e|en|ad)(?:me|nos)\b|\bllamar(?:me|nos)\b|"
    r"\b(?:me|nos) (?:pued\w*|pod\w*|quier\w*|vais a|van a|va a) llamar\b|"
    r"\b(?:me|nos) llam(?:e|en|eis)\b|"
    r"\b(?:prefier\w+|mejor|por|hacer(?:me|nos)?|hagan|haced) (?:una )?llamada\b|"
    r"\b(?:hablar\w*|hablamos|hablemos|comentar\w*|contactar\w*|explicar\w*|concretar\w*) (?:\w+ ){0,3}?por (?:telefono|tlf|tlfno|movil)\b|"
    r"\b(?:os|les|le|te) (?:puedo|podria) llamar\b|\bpuedo llamar(?:os|les|le|te)\b|"
    r"\b(?:me|nos) (?:pued\w+ |pod\w+ )?(?:dar|da|dais|dan|den|deis) un toque\b|\bdar(?:me|nos) un toque\b|\bdad(?:me|nos) un toque\b")
# a question: "¿Me llamáis?", "¿Me llamarán?"
_CALL_ME_ASKED_RE = re.compile(r"\b(?:me|nos) (?:llama|llaman|llamais|llamas|llamar(?:a|an|as|eis|ia|ian|iais))\b")
# "no me llamen", "no hace falta llamarme", "prefiero que no me llamen", "no puedo hablar por teléfono"
_NOT_RE = re.compile(r"\b(?:no|nunca|tampoco)\s+(?:(?:hace falta|es necesario|quiero|queremos|necesito|puedo|podemos)\s+(?:que\s+)?)?$")


def asks_for_call(text: str) -> bool:
    """They ask us to phone them - the client (2026-12-12), on "Me pueden llamar?" answered "Lo consultaremos y en breve
    le responderemos.": "le tendría que contestar: buenos días, en breve un comercial le llamará"."""
    said = _plain(text)
    found = list(_CALL_ME_RE.finditer(said))
    if "?" in text or re.search(r"\bmejor (?:me|nos) llam", said):
        found += list(_CALL_ME_ASKED_RE.finditer(said))
    return any(not _NOT_RE.search(said[:m.start()]) for m in found)


def calls(text: str) -> bool:
    """"¿Hola?", "???", "¿Hay alguien?": they want someone to answer - not "Buenas, ¿qué tal?"."""
    said = _plain(text)
    if "?" not in text:
        return False
    return not re.search(r"\w", said) or bool(_ANYONE_RE.search(said)) or (
        only_greets(text) and not re.search(r"\b(?:tal|como)\b", said))


# what an item's photos still lack (photo_need) - each asked for in its own words (_photo_again)
PHOTO_MISSING = "missing"  # none of their photos shows it: none came yet, or they show something else
PHOTO_UNCLEAR = "unclear"  # it's in them, but every photo of it came out dark or blurry
PHOTO_SAME = "same"  # shown, but fewer of them than they have: whether they're all alike
PHOTO_REST = "rest"  # they aren't all alike: a photo of the others
_PHOTO_PROBLEMS = ("oscura", "borrosa")  # what the AI says of a photo that came out badly (ai_read_photo "problema")

# the client (2026-12-08), on "dos sofás" and one photo: "Hay que preguntar si los dos sofás son iguales o no"
SAME_QUESTION = "¿{items} son iguales?"  # "¿Los dos sofás son iguales?"
OTHER_PHOTO = "¿Nos podría mandar también una foto {other}?"  # "del otro sofá"
OTHER_PHOTOS = "¿Nos podría mandar también fotos de {others}?"  # "de los otros dos sofás"
_HOW = {"oscura": " con más luz", "borrosa": " más nítida"}
PHOTO_CLEARER = "¿Nos podría mandar otra foto {of}{how}, para ver bien el tejido y el nivel de suciedad?"  # "de la alfombra con más luz"
# they ask whether another photo is needed ("¿Más fotos?"): as staff answered it (2026-12-10) - sorry, when we'd asked for one
ENOUGH_PHOTOS = {(one, sorry): f"Con {'esa foto' if one else 'esas fotos'} es suficiente{', disculpe' if sorry else ''}."
                 for one in (True, False) for sorry in (True, False)}
_NUMBER_NAMES = {2: "dos", 3: "tres", 4: "cuatro", 5: "cinco", 6: "seis", 7: "siete", 8: "ocho", 9: "nueve", 10: "diez"}


def _photo_detail(service_key: str) -> Optional[services.Detail]:
    """The item's photo, when it can't be quoted without one."""
    return next((d for d in services.get(service_key).details.values() if d.type == "photo" and d.required), None)


def _size_in_words(block: ServiceBlock) -> bool:
    """How big the item is needn't be seen in its photo: they've told us - a rug's measurements, a mattress's width, a
    sofa's seats (services.json "size") -, or we ask it in words, what a photo can't show; nor does the
    price of an armchair or a chair depend on it. A photo that cuts it off then shows staff all they need (the card says
    nothing of it, photo_shortfall), and one of the rug does in place of what it's made of (_given_instead) - the client
    (2026-12-10): "con una foto que se vea el tipo de tejido de la alfombra y si el cliente ya nos ha dicho las medidas,
    no es necesario pedir más fotos... con eso ya se puede decir precio". Not when they don't know it: the photo is what
    says it - "de matrimonio" (_vague_note) does say it."""
    def in_words(detail: services.Detail) -> bool:
        told = detail.key in block.values and detail.key not in block.from_photo
        vague = (note.startswith(_vague_note(block.service, detail.key, "")) and note.endswith(_UNSETTLED) for note in block.notes)
        return (told or any(vague)  # not "número de plazas: ver en la foto" (mark_in_photo)
                or (not detail.from_photo and detail.key not in block.unknown))
    return all(in_words(detail) for detail in services.get(block.service).details.values() if detail.size)


def given_already(conversation: Conversation) -> Set[str]:
    """What of PHOTO and SIZE they've given us for the request under way - or told us they can't: an FAQ answer doesn't
    ask for it again (faq.without_asking). With staff, all there is. Nothing under way: nothing."""
    if conversation.is_with_staff():
        return {PHOTO, SIZE}
    if not conversation.is_collecting():
        return set()
    known = [(services.get(block.service).details[key]) for block in conversation.services for key in [*block.values, *block.unknown]
             if key in services.get(block.service).details]
    return ({PHOTO} if conversation.photos or any(d.type == "photo" for d in known) else set()) | (
        {SIZE} if any(d.size for d in known) else set())


def _photo_count(conversation: Conversation, block: ServiceBlock, as_sent: bool = False,
                 any_part: Optional[bool] = None) -> Tuple[int, int, Optional[str]]:
    """(how many of the item the customer's photos show, how many of those well enough - clear, and whole
    unless `any_part` of it will do (photo_need; by default when its size is told in words, _size_in_words) -, the
    problem of the latest photo of
    it - "oscura", "borrosa" or None), from what the AI read in each photo. A photo sent after we asked again for one -
    or before this request, in the chat - counts as it is - staff judge it - unless `as_sent`: what the photos
    really show, for the card."""
    since = None if as_sent or not block.photo_reasked else block.photos_at_reask
    any_part = _size_in_words(block) if any_part is None else any_part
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
            number = reading.get("n", 0)
            if (since is not None and number > since) or (not as_sent and 0 < number <= conversation.earlier_photos):
                seen += units
            elif problem is None:
                seen += units if any_part else item.get("whole", units)
    return shown, seen, problem


def photo_need(conversation: Conversation, block: ServiceBlock) -> Optional[str]:
    """What the customer's photos still lack for this item (PHOTO_*), None once they're enough
    to quote it - or it needs none, or they can't send one ("No tengo foto": staff judge
    without it). The AI's reading of each photo says which items it shows, how many of each,
    how many of those whole, and whether it came out dark or blurry. A photo of it that the frame cuts off,
    or that shows part of it, is sent: staff judge it, and the card says so (photo_shortfall) - the client asked on
    2026-12-08 for another "que se vea sofá completo para ver las dimensiones", then three times not to ask again for
    the photo just sent: "solicita la foto varias veces cuando la foto la acaban de mandar" (2026-12-10), "Vuelve a pedir
    la foto cuando ya la ha mandado" (2026-12-12, the customer: "Se ve entero en la que os envié"). One too dark or
    blurry to see it is asked for again once; one sent after that is taken as it is, staff judge it, and so are
    those they've sent when they write something else (app/main.py _handle_intake_reply) - never a
    third request. With several of them, a clear photo of each is enough: "¿...también una foto
    del otro sofá?" to three sofas and their three photos ("ya tenemos las tres fotos", staff, 2026-12-10). With one the
    AI didn't read among them (a video, or no AI), they count as showing all of it: staff look at it."""
    photo = _photo_detail(block.service)
    if photo is None or photo.key in block.unknown:
        return None
    if conversation.photos == 0:
        return PHOTO_MISSING
    if _unread_photos(conversation):
        return None  # "Le mando un vídeo": "Quedamos a la espera de la foto" after it made no sense (2026-12-09)
    resent = block.photo_reasked and conversation.photos > block.photos_at_reask  # sent after we asked again
    shown, seen, _ = _photo_count(conversation, block, any_part=True)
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
    sofás son iguales?"), a photo of the others ("...una foto del otro sofá?"), another one with more light or
    sharper ("...otra foto del sofá con más luz...")."""
    service = services.get(block.service)
    wanted = block.values.get("quantity") if isinstance(block.values.get("quantity"), int) else 1
    article, ending = ("los", "o") if service.masculine else ("las", "a")

    def several(n: int, prefix: str = "") -> str:  # "los dos sofás", "las otras cinco sillas"
        return f"{article} {prefix}{_NUMBER_NAMES.get(n, str(n))} {service.plural_label}"

    if need == PHOTO_SAME:
        items = several(wanted)
        return SAME_QUESTION.format(items=items[0].upper() + items[1:])
    _, seen, problem = _photo_count(conversation, block, any_part=True)
    if need == PHOTO_REST:
        rest = max(wanted - seen, 1)
        if rest > 1:
            return OTHER_PHOTOS.format(others=several(rest, "otr" + ending + "s "))
        return OTHER_PHOTO.format(other=("del otro " if service.masculine else "de la otra ") + service.unit_label)
    of = (f"de {article} {service.plural_label}" if _more_than_one(block)
          else ("del " if service.masculine else "de la ") + service.unit_label)
    return PHOTO_CLEARER.format(of=of, how=_HOW.get(problem, ""))


def photo_shortfall(conversation: Conversation, block: ServiceBlock) -> Optional[str]:
    """For the card: what the photos lack that staff should know - the request went on without
    it: "las fotos no lo muestran completo" (cut off, never asked again - photo_need), "la foto está oscura" (asked
    again once), "las fotos muestran 1 de 2". None when they're enough, or show none of it (said apart)."""
    if _photo_detail(block.service) is None or not any(r.get("summary") is not None for r in conversation.photo_readings):
        return None
    shown, seen, problem = _photo_count(conversation, block, as_sent=True)
    if not shown:
        return None
    if not seen:  # dark or blurry, whole or not: that first
        return (f"la foto está {problem}" if problem else "las fotos no lo muestran completo") + " - ver en el chat"
    wanted, same = block.values.get("quantity"), block.values.get("same")
    if isinstance(wanted, int) and seen < wanted and same is not True:
        each = _photo_count(conversation, block, as_sent=True, any_part=True)[1] >= wanted  # a photo of each, not all of them whole
        return (f"en las fotos solo se ve completo {seen} de {wanted}" if each else f"las fotos muestran {seen} de {wanted}") + (
            "; no son todos iguales" if same is False else "")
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


def _given_instead(conversation: Conversation, block: ServiceBlock, detail: services.Detail) -> bool:
    """They've been asked for it, and gave us what will do in its place (services.json "instead"): a rug's photo shows
    what it's made of, and told what it's made of it's priced without one - the client (2026-12-10): "con una foto que se
    vea el tipo de tejido... con eso ya se puede decir precio", and, of three rugs staff priced from what the customer
    wrote: "tendría que haber dicho en qué ciudad está, de qué medidas son las alfombras y de qué material"."""
    asked = detail.key in block.asked or [block.service, detail.key] in conversation.last_asked_details or (
        detail.type == "photo" and block.service in conversation.photo_asked)
    if not detail.instead or not asked or (detail.type == "photo" and not _size_in_words(block)):
        return False  # "No sé las medidas": the photo is what says them
    other = services.get(block.service).details[detail.instead]
    if other.type == "photo":  # one that shows it, or that staff will look at
        return bool(conversation.photos) and (_unread_photos(conversation) or _photo_count(conversation, block, any_part=True)[1] > 0)
    return other.key in block.values and block.values[other.key] != services.DONT_KNOW


def went_without_photo(conversation: Conversation, block: ServiceBlock) -> bool:
    """We asked for its photo, none came, and what they've told will do (_given_instead) - for the card."""
    photo = _photo_detail(block.service)
    return (photo is not None and not conversation.photos and photo.key not in block.unknown
            and _given_instead(conversation, block, photo))


def _unread_photos(conversation: Conversation) -> bool:
    """Among what they've sent there's something the AI hasn't read: a video, or a photo it couldn't."""
    return conversation.photos > sum(r.get("summary") is not None for r in conversation.photo_readings)


def in_photo(conversation: Conversation, block: ServiceBlock, detail: services.Detail) -> bool:
    """What a photo shows (services.json "from_photo") isn't asked once they've sent one of the item: what the AI reads in it fills
    it (apply_photo_readings), what it can't tell staff see in it (seen_in_photo) - and so while there's one it hasn't read (a
    video, the AI out of reach). The client (2026-12-21), on "¿Cuántas plazas tiene el sofá y tiene chaise longue?" after photos of
    the sofa: "el cliente ya había mandado la foto", "si ya ha mandado la foto, no debe de preguntar cuántas plazas tiene y si
    tiene chaise longue, ya se ve en la foto". Not when the photos the AI read show none of it: then it isn't in them."""
    return detail.from_photo and _in_photos(conversation, block)


def _in_photos(conversation: Conversation, block: ServiceBlock) -> bool:
    """There's a photo of the item: one the AI read shows it, or there's one it hasn't read."""
    return _unread_photos(conversation) or _photo_count(conversation, block, any_part=True)[0] > 0


def seen_in_photo(conversation: Conversation, block: ServiceBlock) -> List[str]:
    """What staff are to see in the photos (in_photo) - the AI couldn't tell it, or hasn't read them -, for the card: "número de
    plazas, tiene chaise longue"."""
    if block.sent or not _in_photos(conversation, block):
        return []
    return [d.label for d in services.get(block.service).details.values()
            if d.required and d.from_photo and d.key not in block.values and d.key not in block.unknown]


def _more_than_one(block: ServiceBlock) -> bool:
    """"dos sofás", "varias alfombras" - also when the photo shows one of them."""
    quantity = block.values.get("quantity")
    told = isinstance(quantity, int) and "quantity" not in block.from_photo
    return quantity > 1 if told else block.several or (isinstance(quantity, int) and quantity > 1)


def without_photo(conversation: Conversation, block: ServiceBlock) -> Optional[services.WithoutPhoto]:
    """What they're asked about an item they've no photo of, for an approximate price (services.json "without_photo") -
    the client (2026-12-14), on "Ahora mismo no te puedo mandar foto" / "Pero un presupuesto aprox es posible?", answered
    "En breve le daremos su presupuesto personalizado." with nothing to price it by: "si no tiene foto, hay que preguntar de
    qué color es, cuántos asientos tiene, y nivel de suciedad". It takes the place of the item's other questions. None for an
    item without such a list, and once a photo shows it - or one staff have yet to look at: the photo says it."""
    rule = services.get(block.service).without_photo
    if rule is None or not block.no_photo or _unread_photos(conversation) or _photo_count(conversation, block, any_part=True)[0]:
        return None
    return rule


def opens_list(conversation: Conversation, question: str) -> bool:
    """`question` has the list for an item without a photo (without_photo)."""
    return any(rule.opening in question for b in conversation.open_blocks() for rule in [services.get(b.service).without_photo] if rule)


def _listed(block: ServiceBlock, to_ask: List[str]) -> Optional[List[str]]:
    """The lines of the client's list for an item without a photo, with what they haven't told - None once they've answered
    part of it: the rest is asked in its own words then (_rest_of_list)."""
    rule = services.get(block.service).without_photo
    if any(d in block.asked and d not in to_ask for d in rule.lines):
        return None
    said = rule.lines_plural if _more_than_one(block) else rule.lines
    return [said[d] for d in to_ask]


def _rest_of_list(block: ServiceBlock, to_ask: List[str]) -> str:
    """What's left of an item's list, in its own words ("¿De qué color es el sofá?")."""
    service, several = services.get(block.service), _more_than_one(block)
    return lines(*((service.details[d].question_plural if several else None) or service.details[d].question for d in to_ask))


def _heading(service: services.Service, several: bool) -> str:
    """"Del sofá:", "De la alfombra:", "De los colchones:" - an item's lines in a list with another's."""
    the = service.the_label or service.label
    article, _, name = the.partition(" ")
    if several and service.plural_label and article in ("el", "la"):
        article, name = {"el": "los", "la": "las"}[article], service.plural_label
    return f"Del {name}:" if article == "el" else f"De {article} {name}:" if name else f"De {article}:"


def _list_of(items: List[Tuple[ServiceBlock, List[str]]], rule: services.WithoutPhoto) -> str:
    """One list for the items without a photo: the opening, each one's lines - under its name, when there's more than one -,
    the closing."""
    body = []
    for block, listed in items:
        if len(items) > 1:
            body.append(_heading(services.get(block.service), _more_than_one(block)))
        body.extend(listed)
    return "\n".join([rule.opening, *body, rule.closing])


def _frames() -> Tuple[set, set, set]:
    """The lists' openings, closings and headings: what frames their lines."""
    rules = [s for s in services.SERVICES.values() if s.without_photo]
    return ({s.without_photo.opening for s in rules}, {s.without_photo.closing for s in rules},
            {_heading(s, several) for s in rules for several in (False, True)})


def is_frame(line: str) -> bool:
    """An opening, closing or heading of a list for items without a photo - not a question of its own."""
    return any(line in found for found in _frames())


def framed(question: str, chosen: List[str]) -> List[str]:
    """`chosen` - lines of `question` to send - with the opening and closing of each list whose lines are among them, and each
    item's heading when the lines of more than one are: a list's lines never go out on their own ("- De qué color es")."""
    openings, closings, headings = _frames()
    keep, out, inside = set(chosen), [], None
    for line in question.split("\n"):
        if inside is None and line in openings:
            inside = (line, [[None, []]])
        elif inside is not None and line in closings:
            groups = [(heading, said) for heading, said in inside[1] if said]
            if groups:
                out.append(inside[0])
                for heading, said in groups:
                    out.extend(([heading] if heading and len(groups) > 1 else []) + said)
                out.append(line)
            inside = None
        elif inside is not None and line in headings:
            inside[1].append([line, []])
        elif line in keep:
            (inside[1][-1][1] if inside is not None else out).append(line)
    return out


def _missing(conversation: Conversation, block: ServiceBlock) -> List[str]:
    """Required details still to ask: what neither the customer said nor their photo
    showed (the AI's reading fills block.values first - apply_photo_readings) - and what a photo shows isn't asked once one of
    it is in: staff see it there (in_photo). The photo
    is missing while what they sent doesn't serve (photo_need) - asked for again once,
    then left to staff. Nor is one missing that something else they've given will do for (_given_instead).
    Of an item they've no photo of, what's on the client's list for it instead (without_photo)."""
    service = services.get(block.service)
    missing = []
    instead = without_photo(conversation, block)
    for detail in service.details.values():
        if not (detail.required if instead is None else detail.key in instead.lines):
            continue
        if detail.type == "photo":  # "No tengo foto": staff judge without it
            have = photo_need(conversation, block) is None
        else:  # "No lo sé": not asked again - staff judge it from the photo or the visit
            have = detail.key in block.values or detail.key in block.unknown or in_photo(conversation, block, detail)
        if not have and not _given_instead(conversation, block, detail):
            missing.append(detail.key)
    return missing


def asked_about(conversation: Conversation) -> List[ServiceBlock]:
    """The items being collected that the bot asks about itself - not work it hands to a
    specialist (services.OTHER)."""
    return [b for b in conversation.open_blocks() if not services.get(b.service).handover]


def handed_over(conversation: Conversation) -> List[ServiceBlock]:
    """The work outside the catalogue they've asked for that staff don't have yet."""
    return [b for b in conversation.open_blocks() if services.get(b.service).handover]


def reminded(conversation: Conversation) -> bool:
    """The last thing we told them is the next day's reminder (app/reminder.py): what they write now is the answer to it."""
    return conversation.is_collecting() and is_reminder(conversation.last_reply)


def next_question(conversation: Conversation, again: bool = False) -> Optional[Tuple[str, List[List[str]]]]:
    """The next thing to ask - only what's still missing, one group of details
    per service - and the [service, detail] pairs it asks for. None once
    everything needed to quote is in - or when all that's open is work the bot doesn't handle
    (services.OTHER): a specialist takes it from there. `again`: a photo we're waiting for is asked for as the first time,
    not "Quedamos a la espera de la foto" - to who answers the reminder, which has just told them that. So it is to who writes to our
    other number now (Conversation.on_another_number): nothing we'd asked is in this chat."""
    again = again or (not conversation.line_counts and any(block.asked for block in conversation.open_blocks()))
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
        instead = without_photo(conversation, block)
        if instead and missing:
            plan.append((block, service, None, [d for d in instead.lines if d in missing]))
            continue
        group = next((g for g in service.ask if missing & set(g.details)), None)
        if group is None:
            continue
        group_missing = [d for d in group.details if d in missing]
        # a photo already asked for - by the bot, or by staff in the message they're answering - isn't asked
        # again while none has come - we just say we're waiting for it; one that came but doesn't show this
        # item is asked for again, once
        photos_before = block.photos_at_reask if block.photo_reasked else 0
        to_ask = [d for d in group_missing
                  if again or not (service.details[d].type == "photo" and conversation.photos <= photos_before
                                   and (d in block.asked or block.service in conversation.photo_asked))]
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
    lists: Dict[tuple, list] = {}  # the items without a photo, in one list: (opening, closing) -> [its place in parts, its items]
    for block, service, group, to_ask in plan:
        if group is None:  # no photo of it
            listed = _listed(block, to_ask)
            if listed is None:
                parts.append(_rest_of_list(block, to_ask))
            else:
                rule = service.without_photo
                lists.setdefault((rule.opening, rule.closing), [len(parts), [], rule])[1].append((block, listed))
                if lists[(rule.opening, rule.closing)][0] == len(parts):
                    parts.append("")  # its place, filled in below
            asking.extend([block.service, d] for d in to_ask)
            continue
        need = needs[id(block)]
        own_words = need in (PHOTO_UNCLEAR, PHOTO_SAME, PHOTO_REST)
        questions = [d for d in to_ask if not ((combine or own_words) and service.details[d].type == "photo")]
        if own_words and len(questions) < len(to_ask):
            parts.append(_photo_again(conversation, block, need))
        elif len(questions) < len(to_ask) and photo_items:
            parts.append(PHOTOS_QUESTION.format(items=", ".join(photo_items[:-1]) + " y " + photo_items[-1]))
            photo_items = []
        several = _more_than_one(block)
        subtext = next((text for details, text in group.subtexts if list(details) == questions), None)
        if subtext:  # "¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?" - the client's own line
            parts.append(Line(subtext))
        elif group.text and questions == list(group.details):
            parts.append((group.text_plural if several else None) or group.text)
            if group.photo_hint and not conversation.photos:  # "Si puede, envíenos también alguna foto." - not once one came
                parts.append(group.photo_hint)
        else:  # "de los sillones" when they have more than one
            parts.extend((service.details[d].question_plural if several else None) or service.details[d].question
                         for d in questions)
        # "¿Los dos sofás son iguales?" is the yes/no "same" - its "sí"/"no" answers that, not the photo
        asking.extend([block.service, "same" if need == PHOTO_SAME and service.details[d].type == "photo" else d]
                      for d in to_ask)
    for at, items, rule in lists.values():
        parts[at] = _list_of(items, rule)
    if waiting_photo:
        parts.append(WAITING_PHOTO)
    return (lines(*parts), asking) if parts else None


def _town_question(conversation: Conversation) -> Optional[str]:
    """Whether they're in the city or a town, when the place they gave is a province's name
    ("En Málaga"); which town, when they said a town without naming it. Not with a postal
    code, a town of its own ("Coín", "Dos Hermanas"), or once they've said they're in the city."""
    if conversation.postal_code or conversation.address or not conversation.city or conversation.in_main_city:
        return None  # an address or a shared location says exactly where
    if conversation.place_from == KNOWN_FROM_CHAT and (conversation.chat_place or {}).get("quoted"):
        return None  # staff have quoted them there before: they know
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
# ... but not as a place's name begins, written as one: "Ciudad Quesada", "Ciudad Jardín" - not "Ciudad / No / No", a line each
_NAME_BEGINS_RE = re.compile(r"\bCiudad(?=[ \t]+[A-ZÁÉÍÓÚÜÑ])")


def _town_asked(conversation: Conversation) -> bool:
    return any(q in conversation.last_asked for q in (TOWN_QUESTION, WHICH_TOWN_QUESTION, PROVINCE_TOWN_QUESTION))


def _outside_names(text: str) -> str:
    """`text`, plain, without the places' names in it: one we know ("Ciudad Real", "Ciudad Rodrigo", "Sevilla"), or one written as a
    name ("Ciudad Quesada (Alicante)") - their words don't say whether they're in the city or a town."""
    spans = [(place.start, place.end) for place in locations.places_named(text)]
    if text != text.upper():  # all in capitals, a capital letter says nothing
        spans += [match.span() for match in _NAME_BEGINS_RE.finditer(text)]
    for start, end in spans:
        text = text[:start] + " " * (end - start) + text[end:]
    return _plain(text)


def _city_or_town(text: str, loose: bool = True) -> Optional[bool]:
    """True for "en la ciudad", "Málaga capital", "en el centro"; False for "en un pueblo",
    "en una urbanización"; None when it says neither - "Ciudad Real" doesn't: it's a name (_outside_names). Not `loose`: only the
    plain words ("la mancha está en el centro" isn't where they live)."""
    plain = _outside_names(text)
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
    if said is not None and not (extraction.area and extraction.in_main_city):  # "Valencia, cerca de la estación": in the city
        extraction.in_main_city = said  # what the reader already knew ("En Málaga" again: the city itself) stays otherwise


def record_asked(conversation: Conversation, question: str, asking: List[List[str]], sent: bool = True) -> None:
    """What we're waiting for an answer to - the whole pending question, also the lines not
    sent again because the customer has them just above (`sent`: some of it went out now)."""
    conversation.last_asked = question
    if sent:
        conversation.last_asked_at = time.time()
    conversation.last_asked_details = asking
    for service_key, detail in asking:
        block = conversation.block(service_key)
        if block is None:
            continue
        first = detail not in block.asked
        if first:
            block.asked.append(detail)
        # asked again: their photos don't show it, or not clearly, or not the others - one sent after this is taken
        # as it is. The first time too, when the photo came before we asked for one: "¿...otra foto...?" is the second
        if detail == "photo" and conversation.photos > (block.photos_at_reask if block.photo_reasked else 0) \
                and not (first and photo_need(conversation, block) == PHOTO_MISSING):
            block.photo_reasked = True
            block.photos_at_reask = conversation.photos


_SAYS_LITTLE = {"numero", "total", "cantidad", "aproximada", "x", "cm", "m", "algun", "producto", "que", "hay"}  # in a detail's name
_HOW_MANY_OF_RE = re.compile(r"\bcuant[oa]s? (?:de )?(\w+)")


def details_asked(conversation: Conversation, ours: str) -> List[List[str]]:
    """What a message written by hand asks about the items in the request - "De qué material es", "Cuántas plazas
    tiene", "¿Es de 135 o de 150?" -, as record_asked notes what the bot asks: the reply is read as its answer, and
    what they don't know isn't asked again."""
    said = {services.stem(w) for w in services.text_words(ours)}
    counted = {services.stem(w) for w in _HOW_MANY_OF_RE.findall(_plain(ours))}

    def asks(detail: services.Detail) -> bool:
        about = services.subject(detail) - _SAYS_LITTLE
        if detail.type in ("integer", "number"):  # "¿Cuántas plazas tiene el sofá?": the seats, not how many sofas
            return bool(about & counted)
        return bool(about & said) or bool(detail.part and detail.part.search(_plain(ours))) or len(services.named_choices(detail, ours)) > 1

    return [[block.service, detail.key] for block in conversation.open_blocks() for detail in services.get(block.service).details.values()
            if detail.required and detail.type != "photo" and detail.key not in block.values and detail.key not in block.unknown
            and asks(detail)]


def _line_details() -> Dict[str, frozenset]:
    """What each question of the catalog asks, by its words: ("rug", "measurements") for "¿Qué medidas
    aproximadas tiene la alfombra...?" - and for "¿Nos podría mandar una foto de la alfombra junto con
    sus medidas...?", every detail that text asks for together."""
    found: Dict[str, frozenset] = {}

    def add(text: Optional[str], service_key: str, details) -> None:
        for line in lines(text or "").split("\n"):
            found[" ".join(_plain(line).split())] = frozenset((service_key, d) for d in details)

    for service in services.SERVICES.values():
        for group in service.ask:
            add(group.text, service.key, group.details)
            add(group.text_plural, service.key, group.details)
            for details, text in group.subtexts:
                add(text, service.key, details)
        for detail in service.details.values():
            add(detail.question, service.key, [detail.key])
            add(detail.question_plural, service.key, [detail.key])
        for said in (service.without_photo.lines, service.without_photo.lines_plural) if service.without_photo else ():
            for detail, line in said.items():
                add(line, service.key, [detail])
    return found


def _list_lines() -> Dict[str, frozenset]:
    """A line of the list for an item without a photo -> the other ways we ask the same: in the plural, or in its own words."""
    found: Dict[str, frozenset] = {}
    for service in services.SERVICES.values():
        rule = service.without_photo
        for detail in rule.lines if rule else ():
            listed, asked = [rule.lines[detail], rule.lines_plural[detail]], service.details[detail]
            ways = {" ".join(_plain(line).split()) for line in filter(None, [*listed, asked.question, asked.question_plural])}
            for line in listed:
                key = " ".join(_plain(line).split())
                found[key] = frozenset(ways - {key})
    return found


def same_asked(line: str) -> frozenset:
    """The other lines that ask what a line of the list for an item without a photo asks: asked there, it's been asked
    once - what they leave out of their answer is asked once more, not twice."""
    return _LIST_LINES.get(line, frozenset())


def asked_in_other_words(conversation: Conversation, line: str, shown: set) -> bool:
    """Whether `line` asks what the lines `shown` (our last message) asked together, with none of it
    answered since: "¿...una foto de la alfombra junto con sus medidas? / ¿...material?", they say where
    they are, and "¿Qué medidas aproximadas tiene la alfombra?" is the same question again. Once they've
    answered part of it ("Es de lana"), what's left is asked in its own words."""
    asks = _LINE_DETAILS.get(line)
    told = {pair for other in shown for pair in _LINE_DETAILS.get(other, ())}
    if not asks or not asks <= told:
        return False
    if line in shown and line in _LIST_LINES:  # goes out again with the rest of its list, or not at all: main._lines_to_send
        return False
    block = conversation.block(next(iter(asks))[0])
    missing = _missing(conversation, block) if block else []
    return all(detail in missing for service_key, detail in told if block and service_key == block.service)


def says_dont_know(text: str) -> bool:
    """They don't know what we asked ("Las medidas no las sé, ¿cuánto tardáis?") - not "¿No sé si hacen
    factura?", a question of its own."""
    return services.dont_know(_told(text) if "?" in text else text)


def mark_in_photo(conversation: Conversation) -> List[str]:
    """They answer what we've just asked by pointing to the photo they sent - "Se ve entero en la que os envié" to "¿Tiene
    chaise longue?" (since 2026-12-21 asked only when none of their photos shows the sofa - in_photo): staff look at it. Not asked again, and
    the card says so ("chaise longue: ver en la foto") - the client (2026-12-12): "Vuelve a pedir la foto cuando ya la ha
    mandado". Only what a photo can show (services.json "from_photo"). What was marked."""
    marked = []
    for service_key, detail_key in conversation.last_asked_details:
        block = conversation.block(service_key)
        detail = services.get(service_key).details.get(detail_key) if block else None
        if (detail is None or detail.type == "photo" or not detail.from_photo or detail_key in block.values
                or detail_key in block.unknown):
            continue
        block.unknown.append(detail_key)
        block.notes.append(f"{detail.label}: ver en la foto")
        marked.append(detail_key)
    return marked


def mark_unknown(conversation: Conversation, text: str, answered: bool = False) -> List[str]:
    """What the customer says they don't know (says_dont_know) and didn't answer isn't asked again - the card
    tells staff ("el cliente no lo sabe"): what they name, asked or not ("No sé de qué material es" - the size
    still is: taken for unknown too, a photo of the whole rug was asked for instead), else all we'd asked
    ("No lo sé") - unless it answers some of it (`answered`): "No sé exactamente, unos 2x3". Not the photo:
    "no tengo foto" is something else."""
    asked = [tuple(pair) for pair in conversation.last_asked_details]
    meant: List[Tuple[str, str]] = []
    for clause in services.unsure(_told(text) if "?" in text else text):
        named = [(b.service, d.key) for b in conversation.open_blocks() for d in services.get(b.service).details.values()
                 if (d.required or (b.service, d.key) in asked) and services.about(d, clause)]
        meant += [pair for pair in named if pair in asked] or named or ([] if answered else asked)
    marked = []
    for service_key, detail_key in dict.fromkeys(meant):
        block = conversation.block(service_key)
        detail = services.get(service_key).details.get(detail_key) if block else None
        if (detail is not None and detail.type != "photo" and detail_key not in block.values
                and detail_key not in block.unknown):
            block.unknown.append(detail_key)
            marked.append(detail_key)
    return marked


# "No tengo foto", "No puedo mandar fotos", "No puedo mandaros fotos", "Ahora mismo no os puedo hacer la foto" -
# the AI's reading says it however it's put ("sin_foto"); this is for when there's no AI
_NO_PHOTO_RE = re.compile(r"\b(no (tengo|tenemos|dispongo de) (ninguna |la |las )?fotos?|sin (\w+ )?fotos?|no (\w+ )?(puedo|podemos|podria|se) "
                          r"(hacer|mandar|enviar|sacar|pasar|ensenar|mostrar)\w* (\w+ )?fotos?)\b")


def says_no_photo(text: str) -> bool:
    return bool(_NO_PHOTO_RE.search(_plain(text)))


_DENIED_PHOTO_RE = re.compile(r"\b(?:no|sin|tampoco|ni)\b.*\bfotos?\b|\bfotos?\b.*\b(?:no|tampoco)\b")


def items_without_photo(text: str) -> List[str]:
    """Of which items they say they've no photo: "De la alfombra no le puedo enseñar fotos, está enrollada. Del sofá le envío
    fotos" - the rug. Those named where they say it ("ni de la alfombra" goes on from it), else those the message names."""
    found, saying = [], False
    for clause in re.split(r"[,;.:!?\n]|\bpero\b", text):
        said = _plain(clause)
        if _DENIED_PHOTO_RE.search(said) or (saying and re.match(r"(?:y )?(?:ni|tampoco)\b", said)):
            saying = True
            found += services.detect_services(clause)
        elif said:
            saying = False
    return list(dict.fromkeys(found or services.detect_services(text)))


# an approximate price: "¿Un presupuesto aprox es posible?", "¿Cuánto costaría más o menos?", "un precio orientativo", "para
# hacerme una idea del precio" - not how big it is: "Mide aproximadamente 2 metros, ¿cuánto sería?"
_APPROXIMATE_RE = re.compile(r"\b(?:aprox\w*|orientativ\w*|estimad[oa]s?|estimativ\w*|estimacion|mas o menos|a ojo|una idea|asi por encima)\b")
_AN_APPROXIMATE_RE = re.compile(r"\b(?:un|uno|alguno|algo) (?:aprox\w*|orientativo|estimado)\b")
_APPROXIMATE_ELSE_RE = re.compile(  # ... nor how long it takes: "¿Cuánto es la duración aproximada?"
    r"\b(?:aprox\w*|mas o menos) (?:de |unos |unas )?\d|\d[\d.,x]* ?(?:\w+ ){0,2}(?:aprox\w*|mas o menos)\b|"
    r"\b(?:duracion|tiempo|fechas?|horas?|dias?|medidas?|tamano|superficie|largo|ancho|metros) (?:aprox\w*|estimad[oa]s?|mas o menos)\b")


def asks_approximate(text: str) -> bool:
    """They ask for an approximate price."""
    said = _APPROXIMATE_ELSE_RE.sub(" ", " ".join(_plain(text).split()))
    return any(_AN_APPROXIMATE_RE.search(part) or (_APPROXIMATE_RE.search(part) and asks_for_quote(part))
               for part in re.split(r"[;.:!]", said))


# said when a photo is being waited for: they've sent it - "Ya te la mandé", "Ya os había mandado", "Os la pasé ayer",
# "Os he enviado la foto", "¿No la tenéis ya?" - not "Ya se la mando", "Ahora la envío" or "¿Quiere que la mande?"
_SEND = r"(?:mand|envi|pas|adjunt)(?!o\b|ar(?!on\b)|ando)\w*"
_PHOTO_SENT_RE = re.compile(
    rf"\bya (?:(?:te|le|les|os|se|la|las|lo|los|he|hemos|habia|habiamos|esta|estan|fue|fueron)\b ?)+(?:\w+ )?{_SEND}|"
    r"\bya (?:mande|envie|pase|mandamos|enviamos)\b|\b(?:he|hemos|habia|habiamos) (?:mandado|enviado|pasado|adjuntado)\b|"
    r"(?<!que )(?<!que te )(?<!que le )(?<!que les )(?<!que os )(?<!que se )\b(?:la|las|lo|los) (?:mande|envie|pase|mandamos|enviamos)\b|"
    r"\bno (?:la|las|lo|los) (?:teneis|tienen|tienes|tiene)\b")
_SENT_FOR_THEM_RE = re.compile(r"\b(?:la|las|lo|los) (?:mandó|envió|pasó)\b")  # "Mi mujer ya os la envió" - not "Ya os la envío"
# ... or point at one sent before: "La tenéis arriba", "La de antes", "Es esa", "Este es el sofá completo", "No tengo otra",
# "Este" alone, "Se ve entero en la que os envié", "En la foto se ve", "Está en la foto"
_PHOTO_POINTED_RE = re.compile(
    r"\b(?:mas |ahi |aqui |teneis |tienen |tienes |tiene |de )arriba\b|\b(?:la|las|lo|los) (?:teneis|tienen|tienes|tiene) (?:ahi|en el chat)\b|"
    r"\bse ven? (?:\w+ ){0,3}en (?:la|las) (?:fotos?|imagen(?:es)?|que)\b|\ben (?:la|las) (?:fotos?|imagen(?:es)?) se ven?\b|"
    r"\b(?:esta|estan|sale|salen|aparece|aparecen) en (?:la|las) (?:fotos?|imagen(?:es)?)\b|"
    r"\b(?:la|las|el|los) de (?:antes|la otra vez|el otro dia)\b|\b(?:es[ae]|est[ae])s? mism[ao]s?\b|"
    r"\b(?:es|son) (?:esa|ese|esas|esos|esta|este|estas|estos)\b|\b(?:esa|ese|esta|este) es\b|\bno tengo (?:otra|mas)\b|"
    r"^\W*(?:es[ae]s?|esos|est[ae]s?|estos|el mismo|la misma)\W*$")


def says_photo_sent(text: str) -> bool:
    """They say we have the photo already, when one is being waited for - or point up at it."""
    said = _plain(text)
    return bool(_PHOTO_SENT_RE.search(said) or _SENT_FOR_THEM_RE.search(text.lower())
                or ("?" not in text and _PHOTO_POINTED_RE.search(said))) or any(sign in text for sign in "👆☝⬆")


# asked for another photo, they ask back: "¿Más fotos?", "¿Otra?", "¿No vale con esas?", "¿No se ve bien?"
_ENOUGH_RE = re.compile(r"\b(?:fotos?|imagen(?:es)?)\b|^\W*(?:(?:y|pero|aun|todavia) )*(?:mas|otras?)\b|\b(?:vale|valen|sirven?|bastan?) (?:con (?:la|las) |(?:con )?(?:es[ae]s?|est[ae]s?)\b)|"
                        r"\bno (?:(?:te|le|les|os) )?(?:vale|valen|sirven?|bastan?|llegan?|(?:ha|han) llegado)\b|\bsuficientes?\b|\bno (?:se|la|las) (?:ven?|veis)\b")


# ... or, having sent them, by themselves: "¿Necesita más fotos?", "¿Con esas fotos vale?", "¿Se ven bien?"
_MORE_PHOTOS = r"(?:mas|otras?|suficientes?|val\w+|sirv\w+|bast\w+|necesit\w+|falta|lleg\w+)"
_IS_IT_ENOUGH_RE = re.compile(rf"\bfotos?\b[^?]*\b{_MORE_PHOTOS}\b|\b{_MORE_PHOTOS}\b[^?]*\bfotos?\b|\bcon es[ao]s? (?:vale|sirve|basta|es suficiente)\b|\bse ven? bien\b")


def asks_if_enough(conversation: Conversation, text: str) -> bool:
    """They've sent photos and ask whether one more is needed, or what's wrong with those."""
    asks = _ENOUGH_RE if photo_asked_again(conversation) else _IS_IT_ENOUGH_RE
    return (bool(conversation.photos) and "?" in text and len(text.split()) <= 12 and bool(asks.search(_plain(text)))
            and not asks_for_quote(text))


# where to send the photo we asked for: "¿La mando por aquí?", "¿Por aquí mismo?", "¿A qué número la envío?" - not "¿Pasáis por aquí?"
SEND_HERE = "Por aquí mismo, gracias."
_I_SEND = r"(?:mand|envi|adjunt)(?:o|ar\w*|e|amos)|pas(?:o|ar(?:la|las|lo|los|le|les|se\w*|os\w*|te\w*)?)"
_WHERE = (r"(?:por (?:aqui|aca|whats\w*|correo|e-?mail|mail)|(?:por|a|en) (?:este|el|un|su|algun|ese) (?:mismo )?(?:numero|chat|whats\w*|medio|correo|e-?mail|mail)|"
          r"(?:a )?donde|a que (?:numero|correo|e-?mail|mail)|como|por donde)")
_WHERE_TO_SEND_RE = re.compile(rf"\b{_WHERE}\b[^?]*\b(?:{_I_SEND})\b|\b(?:{_I_SEND})\b[^?]*\b{_WHERE}\b|^\W*(?:y )?(?:por (?:aqui|aca|whats\w*)|a este numero)(?: mismo)?\W*$")


def asks_where_to_send(conversation: Conversation, text: str) -> bool:
    return "?" in text and awaits_photo(conversation) and bool(_WHERE_TO_SEND_RE.search(_plain(text)))


# the photo we asked for is on its way (NOW): "Aquí están las fotos", "Ahí va", "Le paso foto", "Ahora se la mando" - or will come (LATER)
NOW, LATER = "ahora", "luego"
_SENDING_RE = re.compile(r"^\W*(?:(?:ok|vale|si|mira|mire|mirad)\W+)?(?:(?:aqui|ahi|alli) (?:(?:la|las|lo|los|le|te|os|les) )*(?:esta|estan|va|van|tiene|tienen|tienes|teneis)\b|"
                         r"(?:(?:ahora|ya) (?:mismo )?)?(?:(?:se|te|os|le|les) )?(?:(?:la|las|lo|los) )?(?:mando|envio|paso|adjunto|mandamos|enviamos|pasamos)\b)")
# what we asked them for, later: "Luego la mando", "Cuando llegue a casa os envío la foto", "Tengo que preguntar, no sé las medidas"
_IN_A_WHILE = r"luego|despues|mas tarde|enseguida|esta (?:tarde|noche)|manana|en un (?:rat|moment)\w+"
_WILL_SEND_RE = re.compile(r"\b(?:tengo|tendria|tenemos) que (?:preguntar|mirar|medir|consultar|buscar)\w*|\bvoy a (?:preguntar|mirar|medir|buscar)\w*|"
                           rf"\b(?:{_IN_A_WHILE}|ahora|"
                           r"(?:cuando|en cuanto)(?! (?:me|nos) (?:dig|confirm|avis|mand|envi|pas|contest|respond|llam)\w*))\b"
                           r"[^.?!\n]{0,60}\b(?:(?:mand|envi|pas)(?:o|are|amos|aremos)|hago|hare|haremos)\b|"
                           rf"\b(?:puedo|podria|podemos|podriamos) (?:mandar|enviar|pasar|hacer)\w*[^.?!\n]{{0,40}}\b(?:{_IN_A_WHILE}|cuando)\b|"
                           r"\b(?:se|te|os) (?:la|las|lo|los) (?:(?:mand|envi|pas)(?:o|are|amos|aremos)|hago|hare)\b")
_LATER_RE = re.compile(rf"(?<!para )\b(?:{_IN_A_WHILE}|en cuanto|(?:un|dame un|deme un) (?:moment|segund|minut)\w+|espere?|no estoy en casa|cuando llegue|"
                       r"(?:(?<!por )ahora(?: mismo)?|todavia|aun) no|no (?:puedo|podemos) ahora|no (?:he|hemos) podido)\b")


def says_will_send(text: str) -> bool:
    return bool(_WILL_SEND_RE.search(_plain(text)))


def says_later(text: str) -> bool:
    """In a few words, to what we've just asked them for: "Luego", "En un ratito", "Ahora no puedo", "Todavía no" - not "Para mañana"."""
    return len(text.split()) <= 8 and bool(_LATER_RE.search(_plain(text)))


# made only of these: "No, gracias", "Gracias, pero no", "Ya no", "Al final no", "De momento no me interesa" - not "Todavía no",
# "Ahora no" (says_later)
_DECLINE = frozenset("no nop nada".split())
_DECLINE_WORDS = _DECLINE | frozenset("ya al final pero de momento gracias muchas muchisimas mil muy amable hola buenos buenas dias dia tardes noches "
                                      "lo la me nos le siento sentimos perdon perdone perdona disculpe disculpa interesa hace falta quiero queremos "
                                      "necesito necesitamos".split())
# "No me escriban más", "No he solicitado nada", "Me he equivocado de número", "Era solo curiosidad"
_LEAVE_RE = re.compile(
    r"\bno (?:me|nos) (?:vuelv\w+ a )?(?:escrib|mand|envi|contact)\w+[^.?!\n]{0,20}\bmas\b|\bno (?:me|nos) molest\w+|"
    r"\bdej\w+ de (?:escrib|mand|envi|molest|contact)\w*|\bno (?:he|hemos) (?:pedido|solicitado) (?:nada|ning\w+|presupuesto|informacion)|"
    r"\b(?:se ha|se han|te has|os habeis) (?:equivocado|confundido)\b|\b(?:numero|persona|chat) equivocad[oa]\b|"
    r"\b(?:equivocado|equivoque|confundido|confundi) de (?:numero|telefono|persona|chat|conversacion|grupo)\b|"
    r"^\W*(?:(?:hola|uy|ay|perdon\w*|disculp\w+|lo siento)\W+)*(?:me|nos) (?:he |hemos )?(?:equivocado|equivoque|equivocamos|confundido|confundi)\W*$|"
    r"\b(?:solo|era|fue|por) (?:\w+ ){0,2}curiosidad\b|\bsolo (?:estaba|estoy|estabamos) mirando\b|\bdar(?:me|nos)? de baja\b|^\W*(?:stop|baja)\W*$")


def turns_down(text: str, bare: bool = False) -> bool:
    """They don't want it (any more, or for now), it wasn't for us, or they don't want to be written to: asking again would be
    the worst answer. `bare`: a "no" and nothing else counts too."""
    said = re.sub(r"\bpor (?:ahora|el momento)\b", "de momento", " ".join(_plain(text).split()))
    words = {re.sub(r"(\w)\1+", r"\1", word) for word in re.findall(r"[a-z]+", said)}  # "nooo"
    if "?" in text or re.search(r"\d", text):
        return False
    if words & _DECLINE and words <= _DECLINE_WORDS:
        return bare or len(words) > 1
    return len(said.split()) <= 15 and bool(_LEAVE_RE.search(said))


# "El lunes te la mando", "Este finde mido la alfombra", "Estoy de viaje, a la vuelta os la envío" - not "Mañana lunes..."
_ANOTHER_DAY_RE = re.compile(
    r"(?<!manana )\b(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo|finde|fin(?:es)? de semana|pasado manana)\b|"
    r"\b(?:semana|mes) que viene\b|\bproxim[oa]s? (?:semana|mes|dias?)\b|\b(?:de viaje|de vacaciones|a la vuelta)\b|"
    r"\b(?:dentro de|en) (?:un par de|unos|unas|dos|tres|cuatro|cinco|seis|\d+) (?:dias|semanas)\b|\bcuando (?:vuelv|volv|regres)\w+")
_GET_IT_RE = re.compile(r"\b(?:(?:mand|envi|pas|adjunt)(?:o|are|amos|aremos)|hago|hare|haremos|mido|medire|mediremos|digo|dire|diremos)\b")


def sends_another_day(text: str, promised: bool = False) -> bool:
    """They'll send what we asked for, but neither today nor tomorrow. `promised`: we know they say they'll send it."""
    said = _plain(text)
    return "?" not in text and bool(_ANOTHER_DAY_RE.search(said)) and (promised or bool(_GET_IT_RE.search(said)))


# "Te mando la ubicación de mi casa", "Luego os paso la dirección": not the photo
_SENDS_ELSE_RE = re.compile(r"\b(?:mand|envi|pas|adjunt)\w+ (?:(?:la|las|el|los|mi|mis|un|una|nuestra) )?(?:ubicacion|direccion|localizacion|"
                            r"telefono|movil|numero|correo|e-?mail|datos|nombre|contacto|factura|justificante|comprobante|pago|bizum)\b")


def promises_photo(text: str) -> Optional[str]:
    """Whether they say the photo we're waiting for is coming: NOW, LATER or None - without the AI ("foto_prometida").
    Asked whether they may, later: "¿Se la puedo mandar esta noche?"."""
    if _SENDS_ELSE_RE.search(_plain(text)) and not re.search(r"\b(?:fotos?|videos?|imagen(?:es)?)\b", _plain(text)):
        return None
    if "?" in text:
        return LATER if says_will_send(text) and re.search(rf"\b(?:{_IN_A_WHILE})\b", _plain(text)) else None
    if _SENDING_RE.search(_plain(text)) and not re.search(rf"\b(?:{_IN_A_WHILE}|cuando|en cuanto)\b", _plain(text)):
        return NOW
    return LATER if says_will_send(text) or says_later(text) else None


def awaits_photo(conversation: Conversation) -> bool:
    """A photo was asked for and something is still missing from what came - or none came."""
    return conversation.is_collecting() and any(
        _photo_detail(b.service) is not None and "photo" in b.asked and photo_need(conversation, b) for b in conversation.open_blocks())


def photo_asked_again(conversation: Conversation) -> bool:
    """They've sent photos, we've asked for another - with more light, sharper, or of another item - and
    none has come since."""
    return conversation.is_collecting() and any(
        b.photo_reasked and photo_need(conversation, b) not in (None, PHOTO_SAME) for b in conversation.open_blocks())


def enough_photos(conversation: Conversation, sorry: bool) -> str:
    return ENOUGH_PHOTOS[conversation.photos == 1, sorry]


def mark_no_photo(conversation: Conversation, asked_again: bool = False, have_none: bool = False,
                  approximate: bool = False, items: Iterable[str] = ()) -> List[str]:
    """They can't send the photo - or have sent what there is: the items whose photos still lack
    something go to staff without it ("Quedamos a la espera de la foto" after "No puedo mandaros
    fotos" made no sense - client, 2026-12-08: some things, rugs, are priced without one).
    `asked_again`: only those we've asked another photo of (photo_asked_again). `have_none`: they say they've none to send -
    what we need to know instead is asked (without_photo). `approximate`: they ask for an approximate price while we wait
    for the photo: the items that can have one without it; the others' is still waited for. `items`: those they
    say it of (items_without_photo), when they name any."""
    marked, items = [], set(items)
    for block in conversation.open_blocks():
        photo = _photo_detail(block.service)
        if (asked_again and not block.photo_reasked) or (items and block.service not in items) or (
                approximate and services.get(block.service).without_photo is None):
            continue
        need = photo_need(conversation, block) if photo is not None and photo.key not in block.unknown else None
        if need and not (approximate and need != PHOTO_MISSING):
            block.unknown.append(photo.key)
            block.no_photo = have_none or approximate
            marked.append(block.service)
    return marked


def unanswered_details(conversation: Conversation) -> List[Tuple[str, str]]:
    """(item, what's missing) the customer never answered - for the card, when the request
    goes to staff without them (asked twice, no answer)."""
    missing = [("", "qué desea lavar")] if not conversation.services else []
    if not conversation.city and not conversation.postal_code:
        missing.append(("", "ciudad"))
    if _town_question(conversation):
        missing.append(("", "si está en la ciudad o en un pueblo"))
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
    elif question.startswith("Para "):  # the list for an item without a photo (without_photo)
        question = "p" + question[1:]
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
    asks_area: bool = False  # ... whether we work somewhere, or where we do ("¿trabajáis en Málaga?")
    asks_service: bool = False  # ... just whether we clean what they name ("¿limpiáis alfombras?") - the AI's reading
    said: str = ""  # the message itself (main._read): another day is kept in their words (when_with)
    area: Optional[str] = None  # a neighbourhood or locality with the city ("en Sevilla, en Triana") - for staff
    unknown: Dict[str, List[str]] = field(default_factory=dict)  # service -> details they say they don't know
    vague: Dict[str, Dict[str, str]] = field(default_factory=dict)  # service -> {detail: said but not settled: "matrimonio"}
    declined: List[str] = field(default_factory=list)  # services they say they don't want ("no quiero limpiar el colchón")
    no_photo: bool = False  # they say they can't send a photo ("no puedo mandaros fotos") - the AI's reading
    photo_sent: bool = False  # they say they sent it before ("ya te la mandé", "este") - the AI's reading
    photo_promised: Optional[str] = None  # the photo we're waiting for is coming: NOW ("ahí va") or LATER ("en un ratito la mando")
    gives_up: bool = False  # they don't want the quote any more ("ok, déjelo", "ya he encontrado a otro")
    earlier: bool = False  # they say they've talked with us or had a job done before ("hace un año me limpiasteis...")
    job: bool = False  # they're looking for work with us, not for a cleaning (app/jobs.py)
    ours: bool = False  # about something they have or had with us that only a person can settle: their appointment, a charge, a complaint
    # service -> each one's details, when the message describes several that aren't alike ("una de 2x3 y otra de 1x2")
    pieces: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    several: List[str] = field(default_factory=list)  # services named as more than one, without how many ("varias alfombras")
    another: List[str] = field(default_factory=list)  # services of which it tells one more ("otra de 2x3", "Alfombra 160 x 200")
    # ... those of them only named as if for the first time ("Quiero limpiar un sofá de 3 plazas"): of a size we know, it's told again
    anew: List[str] = field(default_factory=list)
    corrects: bool = False  # it changes what they'd told us ("perdón, es de 2x4", "al final solo una")
    # services the reading gives a size or how many of, though the message says neither ("No", "Son de lana"): what we know, read back
    restated: List[str] = field(default_factory=list)


_ANOTHER_RE = re.compile(
    r"\botr[oa]s?\b(?! (?:fotos?|cosas?|vez|veces|preguntas?|dudas?|consultas?|dias?|persona|empresa|opcion|manera|forma|lado)\b)|"
    r"(?<!\ben un )(?<!\bes un )\b(?:segund|tercer|cuart|quint)[oa]\b(?! (?:mano|vez|piso|planta|(?:sin|con) ascensor)\b)|"
    r"\b(?:y|tambien|ademas|mas)(?: (?:tengo|tenemos|hay|es|seria|quiero))? un[oa]?(?: mas)? de\b")
def says_one_more(text: str) -> bool:
    """"Y otra de 1x2", "También uno de 90", "el segundo es de 2 plazas"."""
    return bool(_ANOTHER_RE.search(" ".join(_plain(text).split())))


_ONE_AND_ANOTHER_RE = re.compile(r"\b(?:un|otr)[oa]?\b.*\botr[oa]\b")  # "una de 2x3 y otra igual"
_BESIDES_RE = re.compile(r"\b(?:tambien|ademas)\b")
_CORRECTS_RE = re.compile(r"\b(?:perdon|perdon[ae]|disculp[ae]|me (?:he )?equivoc\w+|(?:quise|queria) decir|corrijo|rectifico|mejor dicho|"
                          r"en realidad|al final|finalmente)\b")
_ONLY_RE = re.compile(r"\b(?:solo|solamente|unicamente|nada mas)\b")


def read_counts(extraction: Extraction, text: str) -> Extraction:
    """What the words say of how many there are, whoever read the rest (the AI, the local rules): more than one, one more, or
    that they correct themselves."""
    said = " ".join(_plain(text).split())
    sized = {key: size.key for key in extraction.services for size in [services.size_detail(key)] if size is not None}
    told = [key for key, size in sized.items() if size in extraction.services[key]]
    extraction.corrects = bool(_CORRECTS_RE.search(said) or (not told and _ONLY_RE.search(said)))
    extraction.restated = [key for key, size in sized.items() if (size in extraction.services[key] or "quantity" in extraction.services[key])
                           and not services.says_a_number(text) and size not in services.stated_values(key, text)]
    extraction.several = [key for key in sized if services.several_named(text, key)]
    for key in extraction.several:  # "varias alfombras": more than one - not the 1 the AI writes when no number is said
        if extraction.services[key].get("quantity") == 1 and key not in extraction.pieces:
            del extraction.services[key]["quantity"]
    more = bool(_ANOTHER_RE.search(said))
    extraction.another = [] if extraction.corrects else [
        key for key in sized if ((more or services.named_anew(text, key)) if key in told else services.named_anew(text, key, one_more=True))]
    if _ONE_AND_ANOTHER_RE.search(said) or not (more or _BESIDES_RE.search(said)):  # the other of a list's is of that list
        extraction.anew = list(extraction.another)
    for key in extraction.another:  # "Y otra de 1x2" is one, also when it was read as the two there are now
        count = services.count_said(key, text)
        if count is not None and key not in extraction.pieces and not _ONE_AND_ANOTHER_RE.search(said):
            extraction.services[key]["quantity"] = count
    return extraction


def asks_one_more(conversation: Conversation, service_key: str, text: str) -> bool:
    """They want one more of an item staff have already: they say so ("otro sofá"), or name one of another size than they told us as if
    for the first time ("un sofá de 2 plazas", from one whose sofa has 3). Not "un sofá" nor "mi sofá", the one staff have - asked for
    again, on our other number -, nor "perdón, es uno de 2"."""
    theirs = [block for block in conversation.services if block.service == service_key]
    if conversation.is_collecting() and any(not block.sent for block in theirs):
        return False  # it's being told now (read_counts)
    if services.named_anew(text, service_key, one_more=True):
        return True
    size = services.size_detail(service_key)
    told = services.stated_values(service_key, text).get(size.key) if size else None
    known = [piece.get(size.key) for block in theirs if size.key not in block.from_photo
             for piece in block.pieces or [block.values]] if size else []
    return (told is not None and bool(known) and all(known) and services.named_anew(text, service_key)
            and not _all_told([str(told)], known) and not _CORRECTS_RE.search(" ".join(_plain(text).split())))


def only_missing(conversation: Conversation, extraction: Extraction, adds: bool = False) -> Extraction:
    """`extraction` without what they've told us already: what a question mentions fills in what we don't
    know, it doesn't correct it ("¿Y un sofá de 5 plazas tarda más?", "¿Vais también a Ronda?") - nor is it one more, unless
    they want it cleaned too (`adds`): "También quiero limpiar otra de 1x2, ¿cuánto tardáis?"."""
    said = replace(extraction, services={}, when_needed=extraction.when_needed if not conversation.when_needed else None,
                   corrects=False, another=extraction.another if adds else [], several=extraction.several if adds else [])
    if (conversation.city or conversation.postal_code) and not conversation.place_from:
        said = replace(said, city=None, province=None, postal_code=None, area=None, in_main_city=None)
    for key, values in extraction.services.items():
        block = conversation.block(key)
        told = {} if block is None or key in said.another else {d for d in block.values if d not in block.from_photo}
        said.services[key] = {detail: value for detail, value in values.items() if detail not in told}
    said.pieces = {key: pieces for key, pieces in extraction.pieces.items() if said.services.get(key) == extraction.services.get(key)}
    return said


def apply_extraction(conversation: Conversation, extraction: Extraction, add_services: bool = True) -> bool:
    """Record what a message told us. True if any of it is new - a correction
    ("ah no, estoy en Sevilla") counts too, so it reaches the request record. One that asks us something
    (extraction.question, not to clean an item: `add_services`) counts for what it tells besides: "Mide 2x3 y
    es de lana, ¿cuánto tardáis?" - the client, 2026-12-10: "las medidas ya están arriba"."""
    changed = False
    if not add_services:
        extraction = only_missing(conversation, extraction)
    if extraction.city or extraction.postal_code:
        city = None if conversation.place_from else conversation.city  # their town, if it's only its postal code now
        if locations.elsewhere(locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint),
                               locations.resolve(extraction.city or city, extraction.postal_code, extraction.province)):
            # corrected, or a client we knew at another address: that one's postal code and street aren't of this one
            conversation.city = conversation.postal_code = conversation.province_hint = None
            conversation.in_main_city = conversation.address = None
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
        when = when_with(conversation.when_needed, extraction.when_needed, extraction.said)
        changed = changed or when != conversation.when_needed
        conversation.when_needed = when
    for key, values in extraction.services.items():
        block = conversation.block(key)
        if block is None:
            if not add_services:
                continue
            block = ServiceBlock(service=key)
            conversation.services.append(block)
            changed = True
        block.named_by_photo = False
        block.several = block.several or key in extraction.several
        values = _with_pieces(block, values, extraction.pieces.get(key, []), key in extraction.another, extraction.corrects,
                              key in extraction.restated, key in extraction.anew)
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
        for detail in extraction.unknown.get(key, []):  # "No lo sé": not asked again
            if detail not in block.unknown and detail not in block.values:
                block.unknown.append(detail)
                changed = True
        for detail, said in extraction.vague.get(key, {}).items():
            # "de matrimonio", 135 or 150: noted, and asked which - the answer, if that's what they say when asked
            settled = detail in block.asked or [key, detail] in conversation.last_asked_details
            if detail not in block.values and _vague_note(key, detail, said) not in block.notes:
                block.notes.append(_vague_note(key, detail, said))
                changed = True
            if detail not in block.values and detail not in block.unknown and settled:
                block.unknown.append(detail)
                changed = True
        block.notes = [note for note in block.notes if not any(  # "Es de 150": settled now
            note.startswith(_vague_note(key, detail, "")) and note.endswith(_UNSETTLED) for detail in values)]
    for key in extraction.declined:  # "no quiero limpiar el colchón": that item goes
        block = conversation.block(key)
        if block is not None and not block.sent and len(conversation.services) > 1:
            conversation.services.remove(block)
            changed = True
    # a service named after its photo arrived gets what the photo shows
    return apply_photo_readings(conversation) or changed


def _with_pieces(block: ServiceBlock, values: Dict[str, Any], told: List[Dict[str, Any]], another: bool, corrects: bool,
                 restated: bool = False, anew: bool = False) -> Dict[str, Any]:
    """Several of the same that aren't alike, told together (`told`) or one message at a time - "Una de 180x220", "Otra de 2x3":
    each one's details are kept (block.pieces), the item's own are the first one's, and how many there are is what they said or
    as many as they've described. Every message replaced the one before: of three rugs staff got the last one's size. Another
    size of the only one they have is a correction (`corrects`: they say so), and so is one when all of them have been
    described. Once they've listed them, only a message that gives a size or how many changes the list, or whether they're
    alike once we know it (`restated`: not this one). One `another` named as if for the first time (`anew`) is one more if it's of a size
    they hadn't told: "Quiero limpiar un sofá de 3 plazas", written again - to our other number, the next day - is the same sofa, and so
    is "un sofá", read with what we know of it. It made two. What's left to keep of `values`."""
    detail = services.size_detail(block.service)
    if detail is None:
        return values
    size = detail.key
    known = {key: value for key, value in block.values.items() if key not in block.from_photo and key != "same"}
    before = block.pieces or ([known] if size in known else [])
    parts = [part.strip() for part in str(values[size]).split(";") if part.strip()] if not told and size in values else []
    total, count = known.get("quantity", 0), values.get("quantity")
    if anew and before and _all_told([piece.get(size) for piece in told] or parts, [piece.get(size) for piece in before]):
        another = False
        if isinstance(count, int) and count < total:  # no fewer of them either: "dos sofás", and then "un sofá de 3 plazas"
            values = {key: value for key, value in values.items() if key != "quantity"}
    # what we know, read back with what they say ("Son de lana", "No" to the stains): the sizes, how many, and whether they're
    # alike once we know it - before that, "Sí, son iguales" is what tells it
    echoed = (size, "quantity", "same") if "same" in block.values else (size, "quantity")
    if restated and len(before) > 1 and not (another or corrects):
        # one size spelled another way made five rugs of three; "todos iguales" with it made three different ones one photo's
        # worth, priced as three of the first. What else it tells goes for all of them
        return {key: value for key, value in values.items() if key not in echoed}
    if len(parts) > 1:  # several sizes in one, the way the card lists them ("180 x 220; 120 de diámetro"): one each
        if _all_told(parts, [piece.get(size) for piece in before]):
            # "Son de lana", read as all three again (quantity 3): the same rugs - the rest is new. Taken as one more rug, it
            # made five, and the last size was lost
            values = {key: value for key, value in values.items() if key not in echoed}
        else:  # the list again, one of them changed
            told, values = [{size: part, "quantity": 1} for part in parts], {key: value for key, value in values.items() if key not in (size, "same")}
    count = values.get("quantity")
    if not (told or size in values) and not (another and before):
        if isinstance(count, int) and count < total:  # "La alfombra es de lana": no fewer of them - "Al final solo una" is
            if not corrects:
                return {key: value for key, value in values.items() if key != "quantity"}
            block.pieces, block.several = [], False
        return values
    new = [{key: value for key, value in piece.items() if key != "same"} for piece in told or [values]]
    if told:  # "tres alfombras, una de 2x3 y otra de 1x2": the three of them
        total = max(total, count or 0)
    room = total >= _units(before) + _units(new) or (block.several and not total)
    sizes_told = [piece.get(size) for piece in before]
    if not before:
        if len(new) == 1 and not block.several and total <= _units(new):
            return values  # the only one, or all of them alike
        pieces = new
    elif not another and all(piece.get(size) in sizes_told or _all_told([piece.get(size)], sizes_told) for piece in new):  # "la de 2x3 es de lana"
        return {key: value for key, value in values.items() if key not in ("quantity", "same")} if len(before) > 1 else values
    elif another or (room and not corrects):
        pieces = before + new
    elif len(before) == 1 and len(new) == 1 and not (block.several or total > _units(new)):
        block.pieces = []
        return values
    else:  # told again: the whole list, or the one they've just told
        pieces = new if len(new) > 1 else before[:-1] + new
    block.pieces = pieces
    merged = {**values, **_one_item(block.service, pieces)[0]}  # and what's said of all of them: "una de 2x3 y otra de 1x2, de lana"
    merged["quantity"] = max(total, _units(pieces))
    if merged["quantity"] < 2:  # the first of "varias"
        del merged["quantity"]
    return merged


def _all_told(sizes: List[Any], sizes_told: List[Any]) -> bool:
    """Every one of these sizes has been told already: what we know, read back to us."""
    told = {re.sub(r"\s+", "", _plain(str(size))) for size in sizes_told if size}
    return bool(sizes) and all(re.sub(r"\s+", "", _plain(str(size))) in told for size in sizes)


def pieces_note(block: ServiceBlock) -> Optional[str]:
    """For the card, when they aren't all alike: "3 x alfombra: 180 x 220; 120 de diámetro; 200 x 290"."""
    if len(block.pieces) < 2 or all({**piece, "quantity": 1} == {**block.pieces[0], "quantity": 1} for piece in block.pieces):
        return None
    each = [(f"{piece['quantity']} x " if isinstance(piece.get("quantity"), int) and piece["quantity"] > 1 else "")
            + (services.summary(block.service, {k: v for k, v in piece.items() if k != "quantity"}, []) or "sin detalles")
            for piece in block.pieces]
    total = max(block.values.get("quantity") or 0, _units(block.pieces))
    if total > _units(block.pieces):
        each.append(f"{total - _units(block.pieces)} sin detalles")
    return f"{total} x {services.get(block.service).label}: {'; '.join(each)}"


_UNSETTLED = " (sin concretar)"


def _vague_note(service_key: str, detail: str, said: str) -> str:
    """"medida (cm): matrimonio (sin concretar)" - with nothing said, how every such note of the detail starts."""
    return f"{services.get(service_key).details[detail].label}: " + (said + _UNSETTLED if said else "")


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
        if block is not conversation.block(block.service):
            continue  # "otro sofá": the photo is of this one, not of the one staff have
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


def asks_for_a_day(text: str, when: Optional[str] = None) -> bool:
    """A day is part of what they ask (`when`: the one the AI read): "¿Limpiáis sofás este fin de semana?" - not "¿Limpiáis sofás? Lo
    necesito para el viernes"."""
    question = question_in(text)
    return mentions_time(question) or bool(when) and _mentioned_in(when, question)


def extraction_from_ai(parsed: dict, text: str, known: Iterable[str] = ()) -> Extraction:
    """The AI's answer, checked against the catalog - unknown services/details,
    badly typed values, and a city the customer didn't actually write are dropped. The AI spells it
    as it's officially called, though: "Jerez" is Jerez de la Frontera, "Sanse" San Sebastián de los Reyes -
    what has to be in the message is how they say it (`lugar`), or they'd be asked where they are again. `known`: the
    services they've told us of before - the AI reads them back with a message that names none."""
    extraction = Extraction(question=parsed.get("pregunta") is True, no_photo=parsed.get("sin_foto") is True,
                            photo_sent=parsed.get("foto_enviada") is True, earlier=parsed.get("cliente_anterior") is True,
                            photo_promised=parsed.get("foto_prometida") if parsed.get("foto_prometida") in (NOW, LATER) else None,
                            gives_up=parsed.get("desiste") is True, job=parsed.get("empleo") is True, ours=parsed.get("ya_tiene") is True,
                            asks_area=parsed.get("pregunta_zona") is True, asks_service=parsed.get("pregunta_servicio") is True)
    city, place = parsed.get("ciudad"), parsed.get("lugar")
    said_where = isinstance(place, str) and _mentioned_in(place, text)
    if isinstance(city, str) and city.strip() and (said_where or _mentioned_in(city, text)):
        extraction.city = city.strip()
    area = parsed.get("zona")  # "el palo, málaga": where in the city - not "¿en la ciudad o en algún pueblo?"
    if extraction.city and isinstance(area, str) and area.strip() and _mentioned_in(area, text) \
            and _plain(area) != _plain(extraction.city):
        extraction.area, extraction.in_main_city = area.strip()[:80], True
    postal_code = parsed.get("codigo_postal")
    if isinstance(postal_code, str) and _POSTAL_CODE_RE.fullmatch(postal_code.strip()) \
            and postal_code.strip() in re.sub(r"(?<=\d)[ .](?=\d)", "", text):  # "28 013"
        extraction.postal_code = postal_code.strip()
    if isinstance(parsed.get("provincia"), str):
        extraction.province = locations.canonical_province(parsed["provincia"])  # must be a real province
        if extraction.city is None and extraction.province and (said_where or _mentioned_in(parsed["provincia"], text)):
            # "Vivo en un pueblo de Málaga", "En Asturias": the province is where they are - the town
            # question follows ("¿En qué pueblo se encuentra?"), not "¿En qué ciudad...?" again
            extraction.city = parsed["provincia"].strip()
    when = parsed.get("cuando")
    if isinstance(when, str) and when.strip():
        extraction.when_needed = when.strip()[:120]
    corrects = parsed.get("corrige")  # "perdón, es un colchón": their words say the sofa isn't wanted - not naming something else
    if isinstance(corrects, str) and corrects.strip() and _mentioned_in(corrects, text):
        extraction.declined = [key for key in parsed.get("quita") or [] if key in services.SERVICES]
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
            if value == services.DONT_KNOW and value not in detail.choices:  # "las medidas no las sé": not asked (again)
                if service.may_ask(detail):
                    extraction.unknown.setdefault(service.key, []).append(key)
                continue
            cleaned = services.value_read(detail, value)
            vague = services.vague_said(detail, cleaned) if detail.vague and cleaned and not re.search(r"\d", cleaned) else None
            vague = vague or (_only_a_length(service.key, detail, cleaned, text) if cleaned is not None else None)
            if vague:  # "de matrimonio"; "2,10" for the seats
                extraction.vague.setdefault(service.key, {})[key] = vague
            elif cleaned is not None:
                values[key] = cleaned
        if service.handover and not values:  # the AI didn't put it in words: the customer's message
            values["what"] = text.strip()[:200]
        found.setdefault(service.key, []).append(values)
        if isinstance(item.get("notas"), str) and item["notas"].strip():
            note = item["notas"].strip()[:300]
            extraction.notes[service.key] = "; ".join(filter(None, [extraction.notes.get(service.key), note]))[:300]
    for key, entries in found.items():
        extraction.services[key], pieces = _one_item(key, entries)
        if pieces:
            extraction.pieces[key] = pieces
    if any("material" in values for values in extraction.services.values()) or any(
            _mentioned_in(note, _told_and_asked(text)[1] or text) for note in extraction.notes.values()):
        extraction.asks_service = False  # "¿Laváis alfombras de seda?", "... de pelo largo?": whether it can be done with that - the FAQ's
    read_back = set(known) - set(services.detect_services(text))
    if set(extraction.services) <= read_back and _ASKS_WHAT_RE.search(_plain(text)):  # what, not whether: "Sí." is no answer to that
        extraction.asks_service = False
    _told_outright(extraction, text)
    if not extraction.pieces and len(text) < 1000:  # "tres alfombras, una de 2x3 y otra de 1x2", read as one entry
        _read_pieces(extraction, text)
    return read_counts(extraction, text)


# a decimal on its own, whole part first: "2,10", "1.60", "2'10" - not inside another number
_DECIMAL_RE = re.compile(r"(?<![\d.,'])(\d{1,4})[.,']\d{1,3}(?!\d|[.,']\d)")


def _only_a_length(service_key: str, detail: services.Detail, value: Any, text: str) -> Optional[str]:
    """The length a count the AI read is all there is of in the text, if it is: "2,10, beige, poco sucio" to the sofa's list is its
    length, 2,10 m - not the 2 seats the AI wrote -, noted for staff as the local rules note it (read_locally). None when the text
    says that number on its own too - a count of one in words as well ("Uno de 1,35") -, or names what it counts ("biplaza", "2
    plazas"), or the detail is a size in metres; nor is a decimal that says the item's size a count: "1,35" is a mattress of 135,
    "1,60 x 2,30" a rug's measurements."""
    if detail.type != "integer" or not isinstance(value, int) or isinstance(value, bool) or services.measured(detail):
        return None
    if any(name in word for word in services.text_words(text) for name in services.subject(detail)):
        return None
    rest = sizes.lengths_out(text)
    if value in services.numbers_in(rest) or (value == 1 and detail.key == "quantity" and {"un", "una", "uno"} & set(services.text_words(rest))):
        return None
    plain, size = sizes.plain(text), services.size_detail(service_key)
    told = [m.span() for m in sizes.SIZE_RE.finditer(plain)] + [m.span() for _, words in (size.said_as if size else ()) for m in words.finditer(plain)]
    return next((found.group() for found in _DECIMAL_RE.finditer(plain) if int(found.group(1)) == value
                 and not any(start <= found.start() < end for start, end in told)), None)


def _told_outright(extraction: Extraction, text: str) -> None:
    """What the message says in so many words of the one item it's about, when the AI left it out: "una de 2x3 y otra de 1x2, de
    lana" came once in a dozen readings without the wool - and it was asked."""
    if len(extraction.services) != 1 or extraction.question or "?" in text or len(text) > 1000:
        return
    key = next(iter(extraction.services))
    if set(services.detect_services(text)) - {key} or services.get(key).handover:
        return
    for detail, value in services.stated_values(key, text).items():
        if detail not in extraction.unknown.get(key, []) and detail not in extraction.vague.get(key, {}):
            extraction.services[key].setdefault(detail, value)


def answers_left_out(extraction: Extraction, conversation: Conversation, text: str) -> None:
    """The answer to what we've just asked, when the AI's reading left it out: a bare "No" to "¿Tienen algún tipo de mancha...? /
    ¿U orín de perro o gato?" came in 2 readings of 10 as the three rugs read back and nothing else - the request then waited
    for an answer it had ("De acuerdo."), and staff never got it. The rules read a reply to our own question exactly, as without
    the AI (read_locally), in what the AI's reading leaves of it (_numbers_read); the AI's reading counts wherever it gives an answer.
    Not for a reply the AI read as something else: a question, no photo, a photo to come, giving up, a job - nor one that says what
    they don't want cleaned."""
    if not (conversation.is_collecting() and conversation.last_asked_details) or len(text) > 1000 or "?" in text \
            or extraction.question or extraction.no_photo or extraction.photo_promised or extraction.gives_up \
            or extraction.job or services.declined(text):
        return
    local = read_locally(_numbers_read(extraction, text), conversation)
    for service_key, detail_key in conversation.last_asked_details:
        value = local.services.get(service_key, {}).get(detail_key)
        if value is not None and detail_key not in extraction.unknown.get(service_key, []) \
                and detail_key not in extraction.vague.get(service_key, {}):
            extraction.services.setdefault(service_key, {}).setdefault(detail_key, value)


def _number(value: Any) -> Optional[float]:
    """A value as the number it is - 90, "135" - or None (yes/no, words)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return float(value) if isinstance(value, str) and value.isdigit() else None


def _numbers_read(extraction: Extraction, text: str) -> str:
    """`text` without the numbers the AI's reading has, each once - where first said as its item's: one number answers one question.
    "2, 135 y 90" read as two mattresses of 135 and 90 leaves no house of 2 m², nor bedbugs in more than one room; "Los dos de 135.
    La casa tiene 80 metros y 2 habitaciones", read without the rooms, still has their 2 - as "La casa tiene 2 habitaciones" has,
    with the mattresses' 2 read back ("2 habitaciones" is the rooms', not the mattresses' 2). A size goes whole: "135/190" read as a
    mattress of 135 leaves no 190 to count them."""
    for key, values in extraction.services.items():
        numbers = {int(number) for entry in [values, *extraction.pieces.get(key, [])] for value in entry.values()
                   for number in [_number(value)] if number is not None and number == int(number) and number > 0}
        for number in sorted(numbers):
            told = [found.span() for found in sizes.SIZE_RE.finditer(_same_length_plain(text))]
            for match in re.finditer(r"\d+(?:[.,'’‘´]\d+)*|[^\W\d_]+", text):  # "2,10" and "2’10" are one, and no 2
                word = sizes.plain(match.group())
                said = int(word) if word.isdigit() else services.number_word(word) if word not in ("un", "una", "uno") else None
                after = re.findall(r"\w+", _plain(text[match.end():]))[:1]
                if said == number and not (after and services.counts_another(after[0], key)):
                    start, end = next(((a, b) for a, b in told if a <= match.start() < b), match.span())
                    text = text[:start] + " " * (end - start) + text[end:]
                    break
    return text


def _one_item(service_key: str, entries: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The entries for one service as the request's one item: "dos colchones, uno de 90
    y otro de 135" came as two - the quantity is their sum, or that of the entry that is all of them
    (_the_lot) - and, when their details differ, each one's: the card says how ("3 x colchón: 2 x 90 cm; 135 cm":
    pieces_note) - staff price each; the first one's details are the item's. One entry: as it is."""
    if len(entries) == 1:
        return entries[0], []
    service = services.get(service_key)
    merged: Dict[str, Any] = {}
    if service.handover:  # "las ventanas" and "el horno" as two entries: one piece of work each, all of it theirs
        for entry in entries:
            merged["what"] = services.add_said(merged.get("what"), entry.get("what") or "")
        return merged, []
    for entry in entries:
        for key, value in entry.items():
            merged.setdefault(key, value)
    lot = _the_lot(entries)
    if lot is not None:
        entries = [e for e in entries if e is not lot]
        merged["quantity"] = lot["quantity"]
    elif "quantity" in service.details:
        merged["quantity"] = _units(entries)
    differ = any(e.get(k) != merged.get(k) for e in entries for k in e if k != "quantity")
    if not differ:
        return merged, []
    if "same" in service.details:  # "una de 2x3 y otra de 1x2": not asked whether they're alike
        merged["same"] = False
    return merged, entries


def _units(entries: List[Dict[str, Any]]) -> int:
    return sum(e.get("quantity", 1) for e in entries if isinstance(e.get("quantity", 1), int))


def _the_lot(entries: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The entry that is all of them, the others saying how each one is: "dos alfombras de lana, una de 2x3 y otra de 1x2"
    came as three. Not "dos colchones de 90, uno de 135 y uno de 150": what they say is of other ones."""
    for lot in entries:
        pieces = [e for e in entries if e is not lot]
        said = [(key, value) for piece in pieces for key, value in piece.items() if key != "quantity"]
        if (len(pieces) > 1 and isinstance(lot.get("quantity"), int) and lot["quantity"] >= _units(pieces)
                and all(lot.get(key, value) == value for key, value in said) and any(key not in lot for key, _ in said)):
            return lot
    return None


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
            cleaned = services.value_read(detail, value)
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


# what follows is only looked at: "el sofá que tengo en casa en Coín" has two
_CITY_AFTER_RE = re.compile(
    r"\b(?:(?P<said>estoy en|estamos en|vivo en|vivimos en|resido en|soy de|somos de)|en)\s+"
    r"(?=(?P<town>[^\W\d_][^,.;:!?¡¿/\n]*))", re.IGNORECASE,
)
# ... and what's right before a name we don't know, when it's where they saw us or got something: "os he visto en Facebook", "me salió su
# anuncio en Google", "lo compré en Ikea" - any other is where they are: "un sofá en Aguadulce"
_SEEN_THERE_RE = re.compile(
    r"\b(?:(?:vi|vimos|vist[oa]s?|acab\w+ de ver|encontre|encontrado|sali(?:o|do|steis|eron)|aparec\w+|compr(?:e|amos|ad[oa]s?))(?: (?!que\b)\w+){0,3}|"
    r"(?:busque|buscado|buscando|poner|puse|hech[oa]s?)|(?:anuncios?|publicidad|pagina|web|perfil|cuenta)(?: de(?: \w+){1,6})?)\W*$")
# where a town we don't know ends: "vivo en triana y tengo un sofá", "... cerca del puente"
_AFTER_TOWN = {"y", "e", "en", "para", "que", "con", "pero", "cerca", "junto", "al", "a", "tengo", "quiero", "necesito", "por"}
# "en el tejado", "en la cama", "en mi casa" - a place, but not a town
_NOT_A_TOWN = {"el", "la", "los", "las", "un", "una", "unos", "unas", "mi", "mis", "su", "sus", "casa"}
_NAME_PARTICLES = {"de", "del", "la", "las", "los", "el", "y"}  # "Villanueva de la Reina", "Villanueva del Río y Minas"


def _town_length(words: List[str], said: bool) -> int:
    """How many of `words` (what follows "en") name the town: the longest run
    that's a town in locations.json, however it's written ("cordoba para el
    lunes"); otherwise a capitalised name ("Villanueva de Algaidas para el
    sábado"), or all of it after "vivo en"/"estoy en". 0 if no town: "en dos
    semanas", "en la cama", "un sofá en L", "en Mayo"."""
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
        first, name = words[0].lower(), " ".join(words[:n])
        if first in _NOT_A_TOWN and (n == 1 or first not in _NAME_PARTICLES) or len(re.findall(r"[^\W\d_]", name)) < 3 or _only_when(name):
            return 0
        return n
    if words[0] in _NOT_A_TOWN:
        return 0
    return next((i for i, word in enumerate(words) if word.lower() in _AFTER_TOWN), len(words)) if said else 0


_CITY_OF_RE = re.compile(r"\bde\s+(?P<town>[^\W\d_][^,.;:!?¡¿/\n]*)", re.IGNORECASE)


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


def _towns_named(text: str, conversation: Conversation, asked: bool) -> List[Tuple[str, int, int]]:
    """The towns the message names among other words, wherever they are - "Tomares- pueblo de Sevilla", "Málaga Mijas", "En Huelva.
    Isla Cristina" - (the name as locations.json has it, where it is). Only with their province: one the message names, the town
    written as it is - both capitalised or neither ("una alfombra blanca, estoy en Murcia" isn't Blanca; a sentence's first word
    is either) - or, when we `asked` where they are, the one they told us ("Sevilla", then "¿ciudad o pueblo?"). And only said as
    where they are (_said_as_place) - "Murcia. La blanca tiene manchas de café" isn't Blanca -, in a message that doesn't say
    they're in the city itself ("En la ciudad, vivo en el quinto" isn't Quinto). Words like "paso", "blanca" or "haría" are towns
    too: never on their own ("le paso la foto"). Not a province's capital ("Sevilla"), nor a town whose name is an everyday word
    or has three letters ("camas", "Ea"): those only as a message, or a part of one, of their own (_known_town). One of ours with
    another province right after it is a place of that name there: "Estoy en Priego, Córdoba" (_named_elsewhere)."""
    if _city_or_town(text, loose=False):
        return []
    places = locations.places_named(text, after_article=True)  # "el Arahal" too: only with its province, as every town here
    named = [place for place in places if place.province]
    provinces = {place.province for place in named}
    if not provinces and asked and conversation.city:
        provinces = {locations.canonical_province(conversation.city)} - {None}
    towns = []
    for place in places:
        words = text[place.start:place.end]
        if place.town is None or place.province or locations.canonical_province(place.town["name"]) or _everyday(words) \
                or len(re.findall(r"[^\W\d_]", words)) <= 3 or services.detect_services(words) or not _said_as_place(text, place, named):
            continue
        if place.town["province"] not in provinces:
            article = re.search(r"\b(?:el|la|los|las)\s+$", text[:place.start], re.IGNORECASE)
            start = article.start() if article else place.start  # "La Moraleja, Madrid": the name as they wrote it, not Moraleja's
            after = _province_after(text[place.end:])
            elsewhere = _named_elsewhere(text[start:place.end + after]) if after else None
            if elsewhere:
                towns.append((elsewhere, start, place.end + after))
            continue
        theirs = [other for other in named if other.province == place.town["province"]]
        if theirs and not any(_written_alike(text, place.start, other.start) for other in theirs):
            continue
        towns.append((place.town["name"], place.start, place.end))
    return towns


# what a part of a message that only says where they are has besides the town and its province: "Estoy en el Arahal", "tomares
# pueblo de sevilla", "Vivo en un pueblo que se llama bormujos", "Es un pueblo, se llama Gines"
_PLACE_NOUNS = {"pueblo", "pueblecito", "aldea", "municipio", "localidad", "urbanizacion", "zona", "provincia"}
_PLACE_WORDS = _PLACE_NOUNS | {"en", "de", "del", "el", "la", "los", "las", "estoy", "estamos", "vivo", "vivimos", "resido", "soy",
                               "somos", "es", "esta", "que", "se", "llama", "llamado", "llamada"}
_BEFORE_PLACE_NOUN = {"un", "una", "mi", "nuestro", "nuestra"}  # only right before one: "un pueblo" - not "un quinto", "mi gata"
_CLAUSE_RE = re.compile(r"[,;:.()/!?¡¿\n]|\s[-–—]+\s*|[-–—]+\s")  # where a part of a message ends - not the dash in "Vitoria-Gasteiz"


def _said_as_place(text: str, place: locations.Named, provinces: List[locations.Named]) -> bool:
    """`place`, a town `text` names, said as where they are: written as a name - capitalised, not as a sentence's first word ("En
    un pueblo, el Arahal") -, or all that its part of the message says, with the province (`provinces`, the ones it names): "El
    Arahal", "Estoy en el padul", "el arahal sevilla", "tomares pueblo de sevilla", "Vivo en un pueblo que se llama bormujos". Not
    a word of a sentence about something else: "La blanca tiene manchas de café", "vivo en el quinto sin ascensor", "me pican los
    ojos", "mi gata se ha hecho pis" (Blanca, Quinto, Ojós, Gata)."""
    before = text[:place.start].rstrip(" ")
    if text != text.upper() and text[place.start].isupper() and before and before[-1] not in ".!?¡¿\n":
        return True
    greeting = len(text) - len(without_greeting(text))  # "hola estoy en el arahal": the greeting isn't the part
    start = min(place.start, max([greeting] + [stop.end() for stop in _CLAUSE_RE.finditer(text, 0, place.start)]))
    stop = _CLAUSE_RE.search(text, place.end)
    end = stop.start() if stop else len(text)
    part = text
    for name in [place] + [p for p in provinces if start <= p.start < end]:
        part = part[:name.start] + " " * (name.end - name.start) + part[name.end:]
    words = _plain(_POSTAL_CODE_RE.sub(" ", part[start:end])).split()
    return all(word in _PLACE_WORDS or word in _BEFORE_PLACE_NOUN and words[i + 1:i + 2] and words[i + 1] in _PLACE_NOUNS
               for i, word in enumerate(words))


def _written_alike(text: str, one: int, other: int) -> bool:
    """Two names in `text`, starting at `one` and `other`, written alike: both capitalised or neither - a sentence's first word, as
    phones capitalise it, either."""
    def capitalised(at: int) -> Optional[bool]:
        before = text[:at].rstrip(" ")
        return None if not before or before[-1] in ".!?¡¿\n" else text[at].isupper()
    one_is, other_is = capitalised(one), capitalised(other)
    return one_is is None or other_is is None or one_is == other_is


def _named_town(text: str, conversation: Conversation, asked: bool, city: Optional[str]) -> Optional[Tuple[str, str]]:
    """The first town the message names (_towns_named) that says better where they are than `city`, the place read so far: none,
    the province or its capital ("Sevilla", unless they say they're in the city itself: "Sevilla capital, al lado de Tomares"),
    or a name inside its own ("La Torre", of "Alhaurín de la Torre") - or a name we don't know with it inside: "El Padul" (Padul,
    with an article its name hasn't), "La Cala de Mijas", not a neighbourhood of the city. Its name, and the message without it."""
    for name, start, end in _towns_named(text, conversation, asked):
        if city is None or locations.canonical_province(city) and _city_or_town(text) is not True or _inside(city, name):
            return name, f"{text[:start]} {text[end:]}"
        if not _place(city) and _inside(name, city):
            return name, text.replace(city, " ", 1) if city in text else f"{text[:start]} {text[end:]}"
    return None


def _town_of(name: str, province_city: str) -> bool:
    """`name` is a town of the province `province_city` names, not its capital: "Sanlúcar la Mayor" of "Sevilla"."""
    town, province = locations.find_municipality(name), locations.canonical_province(province_city)
    return bool(town and province and town["province"] == province and _plain(town["name"]) != _plain(province_city))


def _inside(part: str, name: str) -> bool:
    """`part` is some of the words of `name`, not all: "La Torre" of "Alhaurín de la Torre"."""
    inner, whole = locations.plain(part).split(), locations.plain(name).split()
    return inner != whole and any(whole[i:i + len(inner)] == inner for i in range(len(whole) - len(inner) + 1))


def _place(text: str) -> Optional[str]:
    """The town (as locations.json names it) or the province `text` names, if it names one - a town said with the province that
    says which it is, as written (_named_elsewhere)."""
    said = _named_elsewhere(text)
    if said:
        return said
    match = locations.find_municipality(text)
    if match:
        return match["name"]
    return text.strip() if locations.canonical_province(text) else None


def _named_elsewhere(text: str) -> Optional[str]:
    """`text`, as written, when it's a town with a province after it (however it's joined: locations.split_province) that isn't
    that province's town of that name - one of ours there by a longer name ("Priego, Córdoba": Priego de Córdoba, not Priego, in
    Cuenca), one of ours only in another ("Benidorm, Valencia"), or a place we don't know with one of ours in its name ("Ciudad
    Quesada (Alicante)", "La Moraleja, Madrid"): for locations.resolve to place it, and to tell staff what they wrote."""
    lead = _CITY_AFTER_RE.match(text)  # "En Ciudad Quesada (Alicante)", "Estoy en Priego, Córdoba": the name after it
    text = text[lead.end():] if lead else text
    split = locations.split_province(text)
    if not split:
        return None
    name, province = split
    # written as a name, or a town's whole name however it's written ("priego, córdoba") - not a sentence ("es bastante viejo,
    # córdoba"), nor that province's own town ("Mijas, Málaga")
    if not (_proper_name(name) or locations.named_exactly(name)) or locations.canonical_province(name) \
            or any(town["province"] == province for town in locations.named_exactly(name)):
        return None
    ours = any(place.town for place in locations.places_named(name, after_article=True)) or locations.find_municipality(text)
    return text.strip(" ¿?¡!,;.") if ours else None  # not "Hola, Sevilla"


def _province_after(text: str) -> Optional[int]:
    """How much of `text` - what follows a town - a province named right after it takes up, however it's joined: ", Córdoba",
    " (Córdoba)", " - Córdoba", " Córdoba", ", provincia de Córdoba" (locations.province_after); None without one."""
    found = locations.province_after(text)
    return found[1] if found else None


def _find_city(text: str) -> Tuple[Optional[str], str]:
    city, rest, _area = _find_city_area(text)
    return city, rest


def _find_city_area(text: str) -> Tuple[Optional[str], str, Optional[str]]:
    """The town after "en ..."/"vivo en ...", or a known town or province after "de"
    ("somos una empresa de Toledo"), the text without that part - and a neighbourhood or
    locality said with it ("Estoy en Sevilla, en Triana": Sevilla, and Triana for staff).
    A place we know comes before a name we don't, and a town before its province ("en
    Málaga, en Coín": Coín)."""
    found = []  # (where it's said, the town, whether we know it) - only its name goes: "Estoy en Coín y tengo un sofá de 3 plazas"
    for match in _CITY_AFTER_RE.finditer(text):
        words = match.group("town").split()
        n = _town_length(words, said=bool(match.group("said")))
        if n:
            known = locations.find_municipality(" ".join(words[:n]))
            town = known["name"] if known else " ".join(words[:n])
            is_known = bool(known) or bool(locations.canonical_province(town))
            if not (is_known or match.group("said")) and _SEEN_THERE_RE.search(_plain(re.split(r"[,.;:!?¡¿\n]", text[:match.start()])[-1])):
                continue
            end = match.start("town") + _length_of(words[:n], match.group("town"))
            after = _province_after(text[end:]) if known else None  # "en Priego, Córdoba": Priego de Córdoba
            if after and _named_elsewhere(text[match.start("town"):end + after]):
                town, end = text[match.start("town"):end + after].strip(), end + after
            found.append(((match.start(), end), town, is_known))
    if found:
        known = [f for f in found if f[2]]
        towns = [f for f in known if not locations.canonical_province(f[1])
                 or (locations.find_municipality(f[1]) or {}).get("name") != f[1]]
        chosen = (towns or known or found)[0] if len(known) != 1 else known[0]
        if towns and len(known) > 1:
            chosen = towns[0]
        others = [f for f in found if f is not chosen]
        rest = text
        for (start, end), _, _ in sorted([chosen] + others, key=lambda f: f[0], reverse=True):
            rest = rest[:start] + rest[end:]
        area = ", ".join(town for _, town, _ in others) or None
        return chosen[1], rest, area
    # after "de" only a place we know - "un sofá de piel", "colchón de matrimonio" aren't towns
    for match in reversed(list(_CITY_OF_RE.finditer(text))):
        words = match.group("town").split()
        for n in range(len(words), 0, -1):
            name = " ".join(words[:n])
            place = None if _everyday(name) else _place(name)
            if place:
                return place, text[:match.start()] + text[match.start("town") + _length_of(words[:n], match.group("town")):], None
    return None, text, None


def _length_of(words: List[str], text: str) -> int:
    """How much of `text` its first `words` take up, as it's written."""
    return re.match(r"\s*" + r"\s+".join(map(re.escape, words)), text).end()


def _proper_name(text: str) -> bool:
    """Written as a place's name - "Villanueva de Algaidas", "Triana" - not a sentence
    ("Es bastante viejo", "Ahora se la mando", "3 plazas sin chaise")."""
    words = re.findall(r"[^\W\d_]+", text)
    if not words or len(words) > 5 or re.search(r"\d", text) or is_acknowledgement(text):
        return False
    return words[0][0].isupper() and all(w[0].isupper() or w.lower() in _NAME_PARTICLES for w in words)


_PARTS_RE = re.compile(r"[,;.()/\n]|\s[-–—]+\s*|[-–—]+\s")  # not the one in a name: "Vitoria-Gasteiz"


def _known_town(text: str, asked: bool = True) -> Tuple[Optional[str], str]:
    """A town or province written without "en": the whole message ("Alcalá de
    Guadaira (Sevilla)") or one part of it ("Un sofá, Córdoba", "Sofá 2 plazas,
    Huesca"). A part naming a service is never read as a town - there's a Silla in
    Valencia. Unless we `asked` for the city, only a short part counts, and not a
    town whose name is an everyday word."""
    province = locations.province_named(text)  # "priego, córdoba": Priego isn't Priego, in Cuenca
    for part in [text] + _PARTS_RE.split(text):  # "... dos sofás y un sillón (Zaragoza)", "Marbella/Sierra Blanca", "Camas - Sevilla" too
        whole = part is text
        part = part.strip(" ¿?¡!,;.")
        if not part or services.detect_services(part):
            continue
        if whole and any(_says_more(rest) for rest in re.split(r"[,;.()\n]", part)[1:]):
            continue  # "Málaga, medida 195*133": the town is one part of it - the size isn't lost with it
        if not asked and (len(part.split()) > 4 or _everyday(part)):
            continue
        place = _place(part)
        town = None if whole or not province else locations.find_municipality(part)
        if place and not (town and town["province"] != province):
            return place, text.replace(part, " ", 1)
    return None, text


def _says_more(text: str) -> bool:
    """Something besides where they are: a number that isn't a postal code ("medida 195*133"), or a detail of something we
    clean ("de lana", "sin manchas") - not "Triana", "en el centro", "España"."""
    said = _POSTAL_CODE_RE.sub(" ", text)
    return bool(re.search(r"\d", said)) or any(services.stated_values(key, said) for key in services.SERVICES if key != services.OTHER)


def place_only(text: str) -> Optional[str]:
    """The known town or province a message gives, if that's all it says ("Estoy en
    Sevilla", "Hola, somos de Lucena") - where the job is, the start of a request."""
    city, rest = _find_city(text)
    if city is None:
        city, rest = _known_town(text, asked=False)
    if city is None or _place(city) is None:
        return None
    rest = rest.strip(" ,.;:!¡-")
    return city if not rest or is_acknowledgement(rest) or _only_when(rest) else None


# what goes with an item before its name: its article and its count - "y quiero limpiar 2 colchones", "y los dos sillones"
_BEFORE_ITEM_RE = re.compile(r"(?:\b(?:un[oa]?s?|el|la|los|las|del|al|mis?|tus?|sus?|nuestr[oa]s?|est[aeo]s?|es[aeo]s?|aquel(?:l[oa]s?)?|"
                             r"otr[oa]s?)\s+){0,2}(?:\b(?:\d+|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce)\s+)?$",
                             re.IGNORECASE)


def _segments(sentence: str) -> List[Tuple[str, str]]:
    """A sentence split at each service it names, each part about that service, with the article and the count before its name:
    "un sofá de tres plazas y dos sillones de una plaza" -> sofa: "un sofá de tres plazas y ", armchair: "dos sillones de una
    plaza"; "Tengo chinches y quiero limpiar 2 colchones" -> the 2 is the mattresses', not the house's metres."""
    found = services.mentions(sentence)
    cuts = [0] + [_BEFORE_ITEM_RE.search(sentence[:start]).start() for start, _ in found[1:]] + [len(sentence)]
    return [(key, sentence[cuts[i]:cuts[i + 1]]) for i, (_, key) in enumerate(found)]


def _lead(sentence: str) -> str:
    """What a sentence says before the first item it names, when that's a clause of its own:
    "3 plazas sin chaise, colchón de 150" - the "3 plazas sin chaise" isn't the mattress's."""
    found = services.mentions(sentence)
    if not found:
        return ""
    head = sentence[:found[0][0]]
    return head.strip(" ,;") if re.search(r"[,;]\s*(?:y\s+)?(?:el|la|los|las|un|una|del|de)?\s*$", head) else ""


_YES_WORDS, _NO_WORDS = {"si", "claro"}, {"no", "nada", "ninguna", "ninguno"}  # "Nada, gracias" to "¿Tiene alguna mancha?"


def _echoed(lead: str, rest: str) -> bool:
    """A lead that is only a sí or a no, said again by the rest of its sentence of the item it names: "No, el sofá no tiene chaise",
    "Sí, el sofá tiene chaise" - its opening, not an answer of its own to what we asked ("Sí, el colchón es de 135": that one is)."""
    said = _lone_yes_no(lead)
    return said is not None and len(re.findall(r"\w+", lead)) <= 2 and any(
        isinstance(value, bool) and value == said for key, segment in _segments(rest) for value in services.stated_values(key, segment).values())


def _lone_yes_no(text: str) -> Optional[bool]:
    """The one sí/no in a short reply that answers several questions at once:
    "3 y sí" to "¿Cuántas plazas tiene y tiene chaise longue?". "No sé" isn't a no."""
    words = re.findall(r"\w+", re.sub(r"\bde nada\b", " ", _plain(text)))  # "De nada", to our thanks, answers nothing
    if len(words) > 6 or ("no" in words and ({"se", "sabe", "seguro"} & set(words))):
        return None
    yes, no = bool(_YES_WORDS & set(words)), bool(_NO_WORDS & set(words))
    return True if yes and not no else False if no and not yes else None


_OPENS_WITH_YES_RE = re.compile(r"^\W*(?:(?:hola|buen[oa]s?|dias|tardes|noches|ah|pues)\W+)*(?:si|claro|vale|ok|okey|de acuerdo|perfecto)\b")


def opens_with_yes(text: str) -> bool:
    """"Sí, y también una alfombra", "Vale, es de 3 plazas"."""
    return bool(_OPENS_WITH_YES_RE.search(_plain(text)))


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


# "las sillas, son 6", "son dos grandes" - of something else, it's not how many of these: "serían 4 taburetes", "son 3 plazas"
_HOW_MANY_RE = re.compile(
    r"\b(?:son|serian|seran|tengo|tenemos|hay)\s+(?P<number>\w+)\b"
    r"(?:\s+(?!(?:y|o|en|de|del|mas|menos|que|el|la|los|las|por|pero|muy|con|sin|para|unidades|piezas|iguales|distint\w+|"
    r"diferentes|grandes|pequen\w+|median\w+|junt\w+|complet\w+|total|solo|gracias)\b)(?P<what>\w+))?")


def _read_about(extraction: Extraction, service_key: str, text: str,
                asked: List[services.Detail], remark: bool, others: Iterable[str] = (), among: Iterable[str] = ()) -> None:
    """What `text` says about one service: the details it states outright ("3
    plazas", "sin chaise", "de 135") and the asked ones it answers ("3", "no",
    "gris", "3 y sí"). Saying none of that, it's a `remark` if it names an item already in
    the request ("el sofá no se aprecia bien") - a note, and the question stays open. `others`: the other items asked about with it
    - a number said as one of their choices isn't one of this one's ("Uno de 135 y otro de 90": mattresses, not the house). `among`:
    the conversation's items besides - only theirs say a number is a place's ("La casa tiene 90" with bedbugs; "El de casa es de
    135" with none) or a reply another item's ("pis de gato" isn't a rug's to a request with no rug)."""
    request = list(dict.fromkeys([service_key, *others, *among]))
    values = extraction.services.setdefault(service_key, {})
    stated = services.stated_values(service_key, text, among=request)
    for clause in services.unsure(text):  # "las medidas no las sé": not asked (again)
        named = [d for d in services.get(service_key).details.values()
                 if (d.required or d in asked) and d.type != "photo" and services.about(d, clause)]
        for detail in named:
            if detail.key not in stated and services.DONT_KNOW in detail.choices:
                values.setdefault(detail.key, services.DONT_KNOW)
            elif detail.key not in stated:
                extraction.unknown.setdefault(service_key, []).append(detail.key)
        if named or stated:  # "No sé si tiene manchas", "No sé exactamente, unos 2x3": nothing of the material we asked about
            text = text.replace(clause, " ")
    if not re.search(r"\w", text):
        return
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
        count = _HOW_MANY_RE.search(sizes.lengths_out(text))  # "Son 2,30 x 1,60", "Son 2,10": not two
        number = services.number_word(count.group("number")) if count else None
        if number and number < 100 and (not count.group("what") or service_key in services.detect_services(count.group("what"))):
            values["quantity"] = number
    choices_said = []  # "150 y 90": the mattresses' sizes - neither is how many there are
    for detail in pool:  # a choice said vaguely ("de matrimonio") or two of them ("uno de 135 y otro de 150")
        if detail.type != "choice" or values.get(detail.key) is not None:
            continue
        named = services.named_choices(detail, text, among=request)
        choices_said += [choice for choice in named if choice.isdigit()]
        if len(named) > 1:
            values[detail.key] = named[0]
            extraction.notes[service_key] = f"{detail.label}: {' y '.join(named)}"
        elif not named and services.vague_said(detail, text):
            extraction.vague.setdefault(service_key, {})[detail.key] = services.vague_said(detail, text)
    for key, value in stated.items():
        if not (several and any(d.key == key for d in numeric)):
            values.setdefault(key, value)
    # a number that states one detail doesn't answer another as well: "De 135" to
    # "¿Cuántos colchones serían y qué medida tienen?" is the size, not 135 mattresses
    # - nor does the part of the reply that said it: "Son unos 120 metros cuadrados, de
    # color gris" answers the colour with "de color gris", not with the whole reply
    numbers = [str(int(v)) if isinstance(v, (int, float)) and v == int(v) else str(v)
               for v in stated.values() if not isinstance(v, bool) and isinstance(v, (int, float, str))]
    numbers = list(dict.fromkeys([n for n in numbers if n.isdigit()] + choices_said))
    split = r";|(?<!\d),|,(?!\d)"  # "135 x 1,90" is one clause: its 90 isn't left for the count
    clauses = [c for c in re.split(split, text)
               if not any(re.search(rf"(?<!\d){n}(?!\d)", c) for n in numbers)]
    rest = ",".join(clauses) if len(clauses) < len(re.split(split, text)) and clauses else text
    rest = _without_told(rest, service_key, stated, numbers)
    for number in numbers:
        rest = re.sub(rf"(?<!\d){number}(?!\d)", " ", rest)
    answered = False
    # "2, 135 y 90" with the mattresses' sizes asked, "135 o 150" with the sofa's seats too: theirs, not a count of this one
    their_sizes = {int(choice) for key in others for d in services.get(key).details.values() if d.size and d.type == "choice"
                   for choice in d.choices if choice.isdigit()}
    if several:
        counted_text = text
        for detail in numeric:  # "90m2", "10 x 12 metros": the house's surface said as one - its numbers aren't the rooms
            surface = services.stated_surface(detail, text)
            if surface is not None and values.get(detail.key) is None:
                values[detail.key] = surface
                counted_text, answered = sizes.without(text), True
        if others:
            counted_text = services.without_choices(others, counted_text, among=request)
        open_ones = [d for d in pool if (d in numeric or d in counted) and values.get(d.key) is None]
        answered = _assign_numbers(open_ones, values, counted_text, service_key, their_sizes) or answered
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
            if value is None and _names_it(detail, rest):
                value = True  # "No tiene manchas, solo pis del gato": the urine, named where nothing denies it
            elif value is None and leading is False:
                value = False  # "No, no tiene orines": no stains either - a "no" leaves none of them open
            elif value is None and leading and (detail in talked_about or (not talked_about and detail is yes_no_asked[0])):
                value = True  # "Sí, tiene una mancha de vino": the stains - urine still asked
        elif value is None and several and detail in counted:
            # the numbers answered the counts ("4" to "¿Cuántas habitaciones? / ¿...en más de una?"): the
            # yes/no only from where they say the bedbugs are, or a sí/no - the one it opens with first, with where they are, as when
            # it's asked alone: "Sí, y también en el colchón" is a yes, not one place
            value = services.places_said(text)
            if value is not None and services.clean_value(detail, text) is not None:
                value = services.clean_value(detail, text)
        elif value is None and detail.type == "boolean" and _no_of_another(detail, asked, rest):
            value = services.stated_value(detail, rest)  # "No tiene manchas": the stains' no, not this one's
        elif value is None:
            a_count = detail.type in ("integer", "number") and others
            value = services.answer_value(detail, services.without_choices(others, rest, among=request) if a_count else rest, among=request)
            if a_count and not services.measured(detail) and value in their_sizes:
                value = None
        # a sí or no by itself, when it names nothing of another item of theirs: "No tiene manchas" is the mattress's stains, not a no
        # to bedbugs in more than one room - "150, pis de gato, sí" to a mattress's list, with no rug, is the yes to both sides
        if value is None and detail.type == "boolean" and len(yes_no_asked) == 1 and not _no_of_another(detail, asked, text) \
                and not services.names_another(service_key, text, among=request):
            value = _lone_yes_no(text) if _lone_yes_no(text) is not None else _trailing_yes_no(text)
        if value is None and detail.type == "boolean" and detail.true_over is None and _names_it(detail, rest):
            value = True  # "Pis de gato" to "¿U orín de perro o gato?": what we asked about, named and not denied
        if value is None and detail.type == "integer" and not services.measured(detail) and sizes.length_in(rest):
            # "2,10" to "¿Cuántas plazas tiene el sofá?": its length, not two seats - noted for staff, not asked again
            extraction.vague.setdefault(service_key, {})[detail.key] = sizes.length_in(rest)
        if value is not None:
            values[detail.key] = value
            answered = True
    _cut_at_others(values, asked)
    if remark and not stated and not answered:
        extraction.notes[service_key] = text.strip(" ,.;:-")[:300]


# signs read as the letter they stand for, one for one: "135 × 190", "2’10"
_ONE_FOR_ONE = str.maketrans({"×": "x", "✕": "x", "✖": "x", "⨯": "x", "’": "'", "‘": "'", "´": "'"})


def _same_length_plain(text: str) -> str:
    """`text` lower-case and without accents, each character where it was."""
    return "".join(unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode("ascii").lower()[:1] or (" " if ch.isspace() else "?")
                   for ch in text.translate(_ONE_FOR_ONE))


def _without_told(rest: str, service_key: str, stated: dict, numbers: List[str]) -> str:
    """`rest` without the size that told a choice stated: "135 x 190" told the mattress's 135 - its 190 is the other side, not 190
    mattresses -, and "1,35" told it as well: no length left to note as the count."""
    flat, details = _same_length_plain(rest), services.get(service_key).details
    spans = [m.span() for key, value in stated.items() for said, words in details[key].said_as if said == value for m in words.finditer(flat)]
    spans += [m.span() for m in sizes.SIZE_RE.finditer(flat) if any(re.search(rf"(?<!\d){n}(?!\d)", m.group()) for n in numbers)
              or any(start < m.end() and m.start() < end for start, end in spans)]
    for start, end in spans:
        rest = rest[:start] + " " * (end - start) + rest[end:]
    return rest


def _cut_at_others(values: dict, asked: List[services.Detail]) -> None:
    """A free-text answer ends where the answer to another detail asked with it begins: "Manchas de sudor y por los dos lados" to
    the mattress's list is "Manchas de sudor" for the stains - "por los dos lados" is the yes to both sides."""
    for detail in asked:
        value = values.get(detail.key)
        if detail.type != "text" or not isinstance(value, str):
            continue
        flat = _same_length_plain(value)
        cut = min((found.start() for other in asked if other is not detail and values.get(other.key) is not None
                   for _, words in other.said_as for found in [words.search(flat)] if found and found.start() > 0), default=None)
        kept = re.sub(r"(?:[\s,;:]|\b(?:y|e|o|pero|aunque|tambien|solo|solamente|por|de|en|a|los|las|el|la)\b)+$", "",
                      value[:cut], flags=re.IGNORECASE) if cut is not None else value  # "... y por" los dos lados
        if kept.strip():
            values[detail.key] = kept.strip()


_DENIED = _NO_WORDS | {"sin", "ni", "tampoco", "nunca", "jamas"}


def _no_of_another(detail: services.Detail, asked: List[services.Detail], text: str) -> bool:
    """The sí or no the reply opens with is part of what answers another detail asked with this yes/no: "No tiene manchas" to the
    list for a mattress without a photo ("Nivel de suciedad (qué tipo de manchas tiene: sudor, orina)" / "¿Tiene suciedad por ambos
    lados?") answers the stains - whether both sides are dirty is still to be said."""
    said = _plain(text).lstrip(" ¡¿-")
    if not re.match(r"(?:no|si|sin)\b", said):
        return False
    for other in asked:
        if other is detail or other.type != "text" or other.answer is None:
            continue
        match = other.answer.search(said)
        if match is not None and match.start() == 0:
            return True
    return False


def _names_it(detail: services.Detail, text: str) -> bool:
    """A reply to a yes/no we asked that names what it's about, where it doesn't deny it: "Pis de gato", "Manchas de vino", "Orina y
    caca de perro", "Manchas de rotulador. Orines no" - there is. Not "Mancha no", "Sin manchas ni orines", nor "No sé si tiene
    manchas"."""
    if says_dont_know(text):
        return False
    return any(services.mentions_subject(detail, clause) and not set(re.findall(r"\w+", clause)) & _DENIED
               for clause in re.split(r"[,;.:\n]|\b(?:y|pero|aunque)\b", _plain(text)))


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


def _number_answer(detail: services.Detail, number: int, before: List[str] = ()):
    """A number as the answer to `detail` - for a yes/no a number answers ("¿Ha encontrado
    chinches en más de una habitación?" - "en dos", "en más de una"), whether it's above its threshold (services.above, the words
    `before` it saying "más de")."""
    return services.above(detail, number, list(before)) if detail.true_over is not None else services.clean_value(detail, number)


_GLUED_UNIT_RE = re.compile(r"(\d+)((?:m|mts?|mtrs?|metros?)2?)$")  # "90m2", "90mts2", "120metros"
# answers listed without spaces: "90,3,si" is 90 metres and 3 rooms - no house has 90,3 metres; "2,10", "1,35" and "12,5 m2" are one
_LISTED_RE = re.compile(r"(?<![\d.,'])(\d{2,4}),(\d{1,3})(?!\d|[.,']\d|\s*(?:m|mts?|mtrs?|metros?|cms?|centimetros?)\b|"
                        r"\s*(?:de\s+)?(?:largo|ancho|alto|fondo)\b)")


def _unglued(words: List[str]) -> List[str]:
    """A number and its unit written together, apart: "90m2" -> "90", "m2"."""
    return [part for word in words for part in (_GLUED_UNIT_RE.match(word).groups() if _GLUED_UNIT_RE.match(word) else (word,))]


def _assign_numbers(open_numeric: List[services.Detail], values: dict, text: str, service_key: str,
                    sizes_of_others: Iterable[int] = ()) -> bool:
    """Several numbers asked together ("¿Cuántos metros tiene su casa? ¿Y cuántas
    habitaciones? ¿Ha encontrado chinches en más de una habitación?"), read without the AI:
    each number in the reply answers the open question whose words are around it ("90
    metros" the metres, "3 habitaciones" the rooms, "las he encontrado en 2" the yes/no about
    more than one room: yes), the first asked of those it fits equally. Numbers with nothing
    around them that tells ("90, 3, 2") answer in the order asked when there are as many as
    are open, or the last open one when only one is - each where it fits, or none. "un"/"una" is a number only with such
    words around it ("en una habitación"), else the article ("es un piso"). A number with a
    word of its own that names something else ("3 plazas", "6 sillas", "hace 2 semanas") is
    that thing's, none of these - and so is a measure ("2,10 de largo", "90 de fondo", "mide 2 metros": a sofa's). A count never
    is another item's size asked with it (`sizes_of_others`: "2, 135 y 90" are two mattresses, of 135 and 90 - not 135 rooms), and a
    place's metres are ten or more: in "metros y 2 habitaciones" the 2 is the rooms'. A partial answer fills what it can and the rest
    is asked again - not all of it. True when it answered something."""
    pending = list(open_numeric)
    untold = []  # (number, the words before it) with no telling words around them
    # read as the catalogue reads it ("2’10" is "2'10", a length - not 210)
    text = services.without_measures(_LISTED_RE.sub(r"\1, \2", sizes.plain(text)), metres=any(services.measured(d) for d in open_numeric))

    def fits(detail: services.Detail, number: int) -> bool:
        return number >= 10 if services.measured(detail) else number not in set(sizes_of_others)

    def answer(detail: services.Detail, number: int, before: List[str]) -> bool:
        value = _number_answer(detail, number, before)
        if value is not None:
            values[detail.key] = value
        return value is not None

    # the words around a number are those of its own line or clause: "Son 3 habitaciones\nY en
    # dos" - the "en" of the next line doesn't make the 3 the rooms with bedbugs, nor in "100,4,en todas"
    for clause in re.split(r"\n|;|(?<!\d),|,(?!\d)|\.\s", text):
        words = _unglued(services.text_words(clause))
        for i, word in enumerate(words):
            number = services.number_word(word)
            if number is None or not pending or (word.isdigit() and (len(word) == 5 or number > 5000)):
                continue  # a postal code ("Sevilla 41010") or a phone isn't a count
            if i + 1 < len(words) and services.counts_another(words[i + 1], service_key):
                continue  # "3 plazas, gris": the sofa's seats, not the house's metres; "chinches desde hace 2 semanas": a time
            around = {services.stem(w) for w in words[max(0, i - 3):i] + words[i + 1:i + 4]}
            scores = [len(around & services.detail_words(d)) for d in pending]
            best = max(scores)
            if word in ("un", "una", "uno") and best == 0 and i + 1 < len(words) and words[i + 1] not in ("y", "o"):
                continue  # the article: "es un piso", "una casa" - but "Tres y una" ends with a number
            if word in ("un", "una", "uno") and i + 1 < len(words) and words[i + 1] in services.get(service_key).place:
                continue  # "tengo chinches en un piso": the place, not one room
            if best == 0:
                untold.append((number, words[:i]))
                continue
            detail = next((d for d, score in zip(pending, scores) if score == best and fits(d, number)), None)  # ties: the first asked
            if detail and answer(detail, number, words[:i]):
                pending.remove(detail)
    if untold and (len(untold) == len(pending) or len(pending) == 1):
        pairs = list(zip(pending, untold))
        if all(fits(detail, number) for detail, (number, _) in pairs):
            pending = [detail for detail, (number, before) in pairs if not answer(detail, number, before)] + pending[len(untold):]
    elif untold:
        # fewer bare numbers than open questions: the counts asked first ("70" to "¿Cuántos metros...?
        # ¿Y cuántas habitaciones? ¿...en más de una?" is the metres) - never the yes/no a number answers
        pairs = list(zip([d for d in pending if d.true_over is None], untold))
        if all(fits(detail, number) for detail, (number, _) in pairs):
            for detail, (number, before) in pairs:
                if answer(detail, number, before):
                    pending.remove(detail)
    return len(pending) < len(open_numeric)


def _only_service(open_details: Dict[str, List[services.Detail]], reply: str, read) -> Optional[Tuple[str, dict]]:
    """The one asked-about service `read` (service, detail, text) finds values for in `reply`, if exactly one."""
    hits = {}
    for key, details in open_details.items():
        values = {d.key: v for d in details for v in [read(key, d, reply)] if v is not None}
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


# "Le escribí la semana pasada", "hace dos semanas": a time gone by isn't when they need it
_GONE_BY_RE = re.compile(r"\b(?:semana|mes|dia|lunes|martes|miercoles|jueves|viernes|sabado|domingo) pasad[oa]\b|"
                         r"\bhace (?:\w+ ){1,3}?(?:dias?|semanas?|mes|meses|anos?)\b")
# "Ya me dice cuando pueda", "Cuando puedan me pasan el precio": when we write to them, not when they need it
_TELL_ME = r"(?:me|nos) (?:dic|dig|dec|avis|coment|contest|respond|confirm|escrib|llam|mand|envi|pas|inform|indic)\w+"
_WHEN_YOU_CAN = r"cuando (?:usted(?:es)? )?(?:pued[ae][ns]?|podais|sepan?|sepais)\b"
_TELL_ME_WHEN_RE = re.compile(rf"\b{_TELL_ME}[^.?!\n]{{0,25}}\b{_WHEN_YOU_CAN}|\b{_WHEN_YOU_CAN},? {_TELL_ME}")


def mentions_time(text: str) -> bool:
    """A time said in so many words - a day, a date, "urgente", "la semana que viene", "lo
    antes posible" - not just "ya", "cuando" or "día" ("¿Ya tienen fecha?", "¿Qué día pueden
    venir?" name none: budget.read_when_locally), nor "buenos días", "la semana pasada" or "ya me dice
    cuando pueda"."""
    plain = _TELL_ME_WHEN_RE.sub(" ", _GONE_BY_RE.sub(" ", _SALUTATION_RE.sub(" ", _plain(text))))
    return bool(set(re.findall(r"\w+", plain)) & (_TIME_WORDS - _VAGUE_TIME) or _DATE_RE.search(plain)
                or _WHENEVER_RE.search(plain))


def _mentions_time(text: str) -> bool:
    """"el lunes", "lo antes posible", "el 20", "15/12" - a when, not a detail."""
    plain = _SALUTATION_RE.sub(" ", _plain(text))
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


_THEN = " / "  # between what they said of it and what they add


_FROM_TODAY_RE = re.compile(r"\b(?:hoy|ahora|(?<!la )manana|esta (?:misma )?(?:tarde|noche)|(?:en|dentro de) (?:\w+ ){1,3}dias)\b")


def counts_from_today(when: str) -> bool:
    """"Mañana", "esta tarde", "en dos días" - another day by the next one. Not "el viernes" nor "el jueves por la mañana"."""
    return bool(_FROM_TODAY_RE.search(_plain(when)))


def when_with(before: Optional[str], when: str, text: str = "") -> str:
    """When they need it, with what they say of it now (`when`, in their message `text`): "el jueves / Sobre las 12",
    "el viernes / Mejor el sábado". An hour doesn't take the place of the day they'd said, and staff read what
    changed in the customer's own words - the AI's reading leaves out "mejor" and "o". The day we know, read back with a message that
    doesn't name it, isn't said again."""
    when, said = when.strip(), before.split(_THEN) if before else []
    if said:
        last, now, own = (set(re.findall(r"\w+", _plain(words))) for words in (said[-1], when, text))
        if last in (now, own) or (now <= last and not now <= own):
            return before
        if last <= now:  # the same, said in full: "el jueves por la tarde"
            said.pop()
    own_words = " ".join(text.split())
    said.append(own_words if said and 0 < len(own_words) <= 60 else when)
    while len(said) > 1 and len(_THEN.join(said)) > 120:
        said.pop(0)
    return _THEN.join(said)[:120]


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


def _told(text: str) -> str:
    """What a message that asks something tells besides: "Mide 2x3 y es de lana, ¿cuánto tardáis en
    devolverla?" -> "Mide 2x3 y es de lana" - "" when it only asks."""
    told = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if "?" in sentence:
            asked_from = sentence.find("¿") if "¿" in sentence else sentence.rfind(",", 0, sentence.index("?"))
            told += [sentence[:max(asked_from, 0)], sentence[sentence.rindex("?") + 1:]]
        else:
            told.append(sentence)
    return ". ".join(filter(None, (t.strip(" .,;:") for t in told)))


def only_asks(text: str) -> bool:
    return "?" in text and not _told(text)


def names_item(text: str) -> bool:
    """What a message tells, besides what it asks, names something we clean: "Un sofá de 3 plazas en Coín, ¿hacéis factura?" -
    not "¿Un sofá de 5 plazas tarda más?"."""
    return bool(services.detect_services(_told(text) if "?" in text else _told_and_asked(text)[0]))


# something of theirs: "Tengo un sofá con una mancha...", "¿Mi alfombra de yute se puede lavar?" - not "Tengo una duda" -, or told of it:
# "...si hay que estar en casa, es un sofá de 3 plazas", "es para dos colchones"
_OWN_RE = re.compile(r"\b(?:mi|mis|nuestr[oa]s?|(?:tengo|tenemos|tenia|teniamos)(?! (?:una|unas|alguna|otra) (?:dudas?|preguntas?|consultas?)\b))\b")
_IT_IS_RE = re.compile(r"(?:^|[.,;!\n]|\by)\s*(?:es|son|seria|serian) (?:(?:para|de) )?(?:un|una|unos|unas|dos|tres|cuatro|\d+)\b"
                       r"(?! (?:dudas?|preguntas?|consultas?)\b)")


def speaks_of_own(text: str) -> bool:
    """Of something they have, or want cleaned - whatever else they ask: "Necesito limpiar varias alfombras y quisiera saber
    si la limpieza se hace en el hogar" is a request (the client, 2026-12-10: "tendría que haber dicho en qué ciudad está, de
    qué medidas son las alfombras y de qué material"); "Quisiera saber si limpian alfombras de lana" isn't."""
    return bool(_OWN_RE.search(_plain(text))) or wants_it(text) or bool(_IT_IS_RE.search(_plain(without_questions(text))))


def read_locally(text: str, conversation: Conversation) -> Extraction:
    """Rule-based reading, for when the AI isn't available (_read_words) - and, of one that asks
    something, what it tells besides (_told) as if it were all."""
    extraction = _read_words(text, conversation)
    told = _told(text) if extraction.question else ""
    if not told:
        return _line_by_line(read_counts(_read_pieces(extraction, text), text), text, conversation)
    said = _read_words(told, conversation)
    for key, values in said.services.items():
        details = services.get(key).details
        extraction.services.setdefault(key, {}).update(  # free text isn't told from a question it's a part of
            {d: v for d, v in values.items() if details[d].type != "text" or details[d].answer is not None})
        extraction.unknown.setdefault(key, []).extend(said.unknown.get(key, []))
        extraction.vague.setdefault(key, {}).update(said.vague.get(key, {}))
    if said.city or said.postal_code or said.in_main_city is not None:
        extraction.city, extraction.province, extraction.area = said.city, said.province, said.area
        extraction.postal_code, extraction.in_main_city = said.postal_code, said.in_main_city
    extraction.when_needed = extraction.when_needed or said.when_needed
    return read_counts(_read_pieces(extraction, told), text)


def _answer_lines(text: str, conversation: Conversation) -> List[Tuple[str, str, List[List[str]]]]:
    """[(their line, our question, what of it we asked)] when the reply has a line for each question of our last message - one per
    line, as WhatsApp customers answer a list -, else []."""
    ours = [line for line in conversation.last_asked.split("\n") if line.strip().endswith("?")]
    theirs = [line.strip() for line in text.split("\n") if line.strip()]
    if len(ours) < 2 or len(theirs) != len(ours) or "?" in text or any(len(line.split()) > 8 for line in theirs):
        return []  # a line each, short: "Ciudad / No / No" - not sentences that happen to be as many
    asked = conversation.last_asked_details
    return [(said, question, [pair for pair in details_asked(conversation, question) if pair in asked])
            for said, question in zip(theirs, ours)]


def _line_by_line(extraction: Extraction, text: str, conversation: Conversation) -> Extraction:
    """A reply that answers our questions one per line, in the order we asked them: each line is the answer to its own question -
    "Ciudad / No / No" to "¿Usted se encuentra en la ciudad o en algún pueblo? / ¿Tiene algún tipo de mancha...? / ¿U orín de perro
    o gato?" was read as where they are and the noes as nothing ("De acuerdo.", and the request waited: the client, 2026-12-21), "No
    / Sí" to the last two as no to both. What a line says of another of the questions counts too, if its own line says nothing of it;
    what the reply says as a whole of anything else stays as read. Only when each line answers its own question: "Buenas tardes /
    Sí, sin problema", or measurements on the first line, aren't the answers to the stains and the urine."""
    read = [(details, _read_words(said, replace(conversation, last_asked=question, last_asked_details=details)))
            for said, question, details in _answer_lines(text, conversation) if details]
    if any(all(line.services.get(service_key, {}).get(detail_key) is None for service_key, detail_key in details)
           for details, line in read):
        return extraction
    for service_key, detail_key in conversation.last_asked_details:
        said = [line.services.get(service_key, {}).get(detail_key) for details, line in read if [service_key, detail_key] in details]
        said += [line.services.get(service_key, {}).get(detail_key) for _, line in read]
        value = next((value for value in said if value is not None), None)
        if value is not None:
            extraction.services.setdefault(service_key, {})[detail_key] = value
    return extraction


def _read_pieces(extraction: Extraction, text: str) -> Extraction:
    """Several sizes of the one item it's about: "una de 2x3 y otra de 1x2"."""
    about = [key for key in extraction.services if services.size_detail(key) is not None]
    pieces = services.sizes_said(about[0], text) if len(about) == 1 else []
    if not pieces or services.size_detail(about[0]).key not in extraction.services[about[0]]:
        return extraction
    key = about[0]
    merged, each = _one_item(key, pieces)
    if each:
        count = max(merged["quantity"], services.quantity_before(text, key) or 0)
        extraction.services[key] = {**extraction.services[key], **merged, "quantity": count}
        extraction.pieces[key] = each
    return extraction


def _read_words(text: str, conversation: Conversation) -> Extraction:
    """Services and counts by keyword, the town, details stated outright anywhere ("sofá de 3 plazas sin
    chaise"), and the reply as the answer to the details we just asked for. Only
    values that fit a detail are stored - raw words never go into a number, yes/no
    or choice; a reply that answers nothing leaves the question open."""
    extraction = Extraction(question="?" in text, asks_area=area_asked(text) is not None, ours=bool(_THEIR_APPOINTMENT_RE.search(_plain(text)) or _TO_BE_PAID_RE.search(_plain(text))))
    # "¿Me podéis limpiar un sofá?", "¿Limpiáis sofás?" - of what it names (main). With a day in it, it's when, not whether
    extraction.asks_service = "?" in text and asks_if_possible(text) and not mentions_time(text) or asks_if_we_clean(text)
    other = other_work(text)  # "limpiar 6 ventanas": a specialist's - and so is the sofa in "tapizar un sofá"
    # where the bedbugs are - "Sí, en el colchón y en el sofá" to "¿Ha encontrado chinches en más de una habitación?" too
    pests = services.pest_places(text, [key for key, _ in conversation.last_asked_details])
    named = [key for key in services.detect_services(text)
             if key not in pests and key not in services.detect_services(other or "")]
    request = list(dict.fromkeys([b.service for b in conversation.services] + named))  # the items in play: _read_about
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
    # "Una alfombra de salón en sevilla" + "Sanlúcar la mayor", sent together: the town the question we haven't sent yet asks for
    town_due = not (said_none or town_asked) and _town_question(conversation) == TOWN_QUESTION
    if said_none or town_asked or town_due:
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
        better = _named_town(text, conversation, place_asked, city)  # "Tomares- pueblo de Sevilla": not "de Sevilla"
        if better:
            city, rest = better
        if conversation.city and town_asked and city:
            if _plain(_place(city) or city) == _plain(_place(conversation.city) or conversation.city):
                city, extraction.in_main_city = None, True  # "En Málaga" again: the city itself
            elif not _place(city) and not which_town:
                # a neighbourhood to "¿ciudad o pueblo?" ("En Teatinos"): in the city - the name for staff
                city, area, extraction.in_main_city = None, city, True
            elif not _place(city):
                extraction.province = locations.canonical_province(conversation.city)  # a town we don't know, in that province
        if town_due and city and not _town_of(city, conversation.city):
            city, area = None, None  # only a town of that province: not "Sevilla" again, a street or a neighbourhood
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
        services.stated_values(b.service, text, among=request) for b in conversation.services)
    if (conversation.services and not conversation.when_needed and not extraction.question
            and not about_item and _only_when(rest)):
        # a when we don't ask for - "Para el viernes", "Urgente" to the city question - is kept
        extraction.when_needed = rest.strip(" ,.;:-")[:120]
        return extraction

    answer = rest.strip(" ,.;:-")
    if extraction.question:
        # a question still states what it's about: "¿cuánto cuesta un sofá de 4 plazas sin chaise?"
        for service_key, segment in _segments(answer):
            if service_key in pests and conversation.block(service_key) is None:
                continue  # "¿Qué hago con las chinches del colchón?": where they are, not something to clean
            for key, value in services.stated_values(service_key, segment, among=request).items():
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
    # a dot between digits is a decimal's, not a sentence's end: "2.10" isn't "2" and "10"
    for sentence in filter(None, (s.strip(" ,") for s in re.split(r"(?:[;!\n]|(?<!\d)\.|\.(?!\d))+", answer))):
        segments = _segments(sentence)
        lead = _lead(sentence) if segments else ""
        if lead and _echoed(lead, sentence[sentence.index(lead) + len(lead):]):
            lead = ""  # "No, el sofá no tiene chaise": the sofa's no, said again - not an answer to what we asked
        if lead:  # "3 plazas sin chaise, colchón de 150": the lead answers what we asked, not the mattress
            unnamed.append(lead)
            sentence = sentence[sentence.index(lead) + len(lead):]
            segments = _segments(sentence)
        # naming only where the bedbugs are ("Sí, en el colchón y en el sofá") it answers what we asked, as one naming nothing
        places_only = bool(segments) and all(key in pests for key, _ in segments)
        if (not segments or places_only) and not asks_for_quote(sentence):  # "dime el precio ya" answers nothing we asked
            unnamed.append(sentence)
        for service_key, segment in [] if places_only else segments:
            if service_key in pests and conversation.block(service_key) is None:
                continue  # "tengo chinches en el colchón de 135": where they are, not something to clean
            _read_about(extraction, service_key, segment, open_details.get(service_key, []),
                        remark=conversation.block(service_key) is not None and not asks_for_quote(segment), among=request)
    items = list(dict.fromkeys([b.service for b in conversation.open_blocks()] + named))
    if unnamed and not open_details and len(items) == 1:
        # nothing asked about the item, but there's only one - in the request, or named in this very
        # message ("quiero limpiar mi sofá. Es de 3 plazas y no tiene chaise"): what the reply states is
        # about it - and a remark in its terms ("solo tienen tela en el asiento") is a note
        _read_about(extraction, items[0], "\n".join(unnamed), [],
                    remark=bool(set(re.findall(r"[a-z]+", _plain(" ".join(unnamed)))) & _item_words(conversation)), among=request)
        return extraction
    if not unnamed or not open_details:
        return extraction
    reply = "\n".join(unnamed)  # each line or clause its own: "La casa tiene 90 metros\nSon 3 habitaciones\nY en dos"
    shown = {pair[0] for line in conversation.last_reply.split("\n") for pair in _LINE_DETAILS.get(" ".join(_plain(line).split()), ())}
    photo_of = next(iter(shown)) if len(shown) == 1 and not shown & set(open_details) else None
    if photo_of and conversation.block(photo_of) is not None and _photo_item_told(extraction, conversation, photo_of, reply, open_details):
        return extraction
    if len(open_details) == 1:
        service_key, asked = next(iter(open_details.items()))
        _read_about(extraction, service_key, reply, asked, remark=False, among=request)
        return extraction
    latest = shown & set(open_details)
    if not _read_as_answer(extraction, reply, open_details, latest, request, most=len(unnamed) == 1) and len(unnamed) > 1:
        # one list for the sofa and the mattress, answered a line each without naming them ("3 plazas, gris, normal\n135, sudor,
        # sí"): the reply as a whole is about both - each line is about the one it can only be
        for piece in unnamed:
            _read_as_answer(extraction, piece, open_details, latest, request, most=True)
    return extraction


def _answers_taken(service_key: str, text: str, asked: List[services.Detail], others: Iterable[str] = (),
                   among: Iterable[str] = ()) -> int:
    """How many of the questions asked about a service `text` answers, read as their answer (_read_about) - not counting those
    answered in free text, which could be any item's ("manchas de comida": the sofa's, or the mattress's). One number answers one
    question: "Son 6" is the chairs' count or the house's metres, not the house's metres, its rooms and whether the bedbugs are in
    more than one. `others`: the other items asked about, `among` the conversation's (_read_about)."""
    read = Extraction()
    _read_about(read, service_key, text, asked, remark=False, others=others, among=among)
    values = read.services.get(service_key, {})
    return sum(1 for detail in asked if detail.type != "text" and values.get(detail.key) is not None)


def _photo_item_told(extraction: Extraction, conversation: Conversation, photo_of: str, reply: str,
                     open_details: Dict[str, List[services.Detail]]) -> bool:
    """Our last message asked only for a photo of the item they've just added, another's questions still above it: what the reply
    states outright of that item ("3 plazas, gris, manchas de comida" - the sofa's), when the rest of it answers none of those
    questions - read into `extraction`. Never what it has already: told "un colchón de 135", "Unos 150" is the house's metres, not
    another size - nor whether they're alike, of one; nor a number by itself, which answers the questions asked ("90, 3 y sí")."""
    block = conversation.block(photo_of)
    several = block.several or (isinstance(block.values.get("quantity"), int) and block.values["quantity"] > 1)
    request = [b.service for b in conversation.services]

    def own(text: str) -> dict:
        return {key: value for key, value in services.stated_values(photo_of, text, alone=False, among=request).items()
                if key not in block.values and (key != "same" or several)}

    told = own(reply)
    if not told:
        return False
    rest = ", ".join(clause for clause in re.split(r"[;\n]|(?<!\d),|,(?!\d)|\s+y\s+", reply) if not own(clause))  # "2,10" is one
    if any(_answers_taken(key, rest, asked, [other for other in open_details if other != key] + [photo_of], request)
           for key, asked in open_details.items()):
        return False  # "3 plazas, y la casa tiene 90 metros": the house's questions answered too - read as such
    read = Extraction()
    _read_about(read, photo_of, reply, [], remark=False, among=request)
    values = extraction.services.setdefault(photo_of, {})
    for key, value in told.items():
        values.setdefault(key, value)
    for key, value in read.vague.get(photo_of, {}).items():
        if key not in block.values:
            extraction.vague.setdefault(photo_of, {}).setdefault(key, value)
    return True


def _read_as_answer(extraction: Extraction, reply: str, open_details: Dict[str, List[services.Detail]], latest: set,
                    among: Iterable[str] = (), most: bool = False) -> bool:
    """A reply to what we asked about several services, read as the answer about the one it can only be about - into `extraction`.
    False when that can't be told: the AI reads it; the rules read nothing. `among`: the conversation's items (_read_about). `most`:
    the reply is one piece - one line or clause -, about the item whose questions it answers more of; not a reply of several
    lines, each of which may be about another ("Los dos de 135.\nLa casa tiene 80 metros y 2 habitaciones, y sí")."""
    request = list(dict.fromkeys([*open_details, *among]))
    # the one it states something of outright ("de 135" is a mattress size - a bare "135" only to the question that offered it,
    # when that's the last we asked), else the one the kind of answer fits ("sí")
    last = next(iter(latest)) if len(latest) == 1 else None
    found = _only_service(open_details, reply, lambda key, d, t: services.first_stated(d, t, alone=last in (None, key), among=request)) or \
        _only_service(open_details, reply, lambda key, d, t: services.answer_value(d, t, among=request) if d.type != "text" else None)
    besides = {key: [other for other in open_details if other != key] for key in open_details}  # the other items asked about
    taken = {key: _answers_taken(key, reply, asked, besides[key], among) for key, asked in open_details.items()}

    def read_for(service_key: str) -> bool:
        read = Extraction()  # read apart: only what it says of that item is kept
        _read_about(read, service_key, reply, open_details[service_key], remark=False, others=besides[service_key], among=among)
        if not (read.services.get(service_key) or read.unknown.get(service_key) or read.vague.get(service_key)):
            return False
        extraction.services.setdefault(service_key, {}).update(read.services.get(service_key, {}))
        unknown = extraction.unknown.setdefault(service_key, [])
        unknown.extend(key for key in read.unknown.get(service_key, []) if key not in unknown)
        if not unknown:
            del extraction.unknown[service_key]
        if read.vague.get(service_key):
            extraction.vague.setdefault(service_key, {}).update(read.vague[service_key])
        if service_key in read.notes:
            extraction.notes.setdefault(service_key, read.notes[service_key])
        return True

    # our last message asked about one of them - the list of the sofa they've just added, the mattress's still above it: a reply
    # that settles none of them that way, or only that one, is about that one, read in full ("no sé", a vague size, free text).
    # Not if it states outright something of another: "Unos 80 metros, 2 habitaciones" is the house's, not two mattresses - nor if
    # it answers more of another one's questions, or as many without stating anything of that one: "En dos", "Unos 80", "Solo en
    # una" to "¿Cuántos colchones...?" with the house's metres and rooms still asked above it may be either
    if last is not None and (found is None or found[0] == last):
        others = max((n for key, n in taken.items() if key != last), default=0)
        if (not others or taken[last] > others or (found is not None and taken[last] == others)) and not any(
                services.first_stated(detail, reply, alone=False, among=request) is not None
                for key, asked in open_details.items() if key != last for detail in asked) and read_for(last):
            return True
    # read as a reply to its own questions, as when it's the only one ("Unos 80" is the house's metres, not its rooms too) - unless
    # another one's take more of it: "90, 3 y sí" isn't a mattress of 90
    if found and taken[found[0]] >= max((n for key, n in taken.items() if key != found[0]), default=0):
        return read_for(found[0])
    # else, one piece, about the one whose questions it answers more of than any other's: "2, 135 y 90" to "¿Cuántos colchones
    # serían y qué medida tienen?", the house's asked last, is two mattresses of 135 and 90 (no house has 2 m²); "90, 3 y sí" the house.
    # Never a single number: one number answers one question, any item's - "Dos" is two mattresses or the house's two rooms
    numbers = [word for word in services.text_words(reply) if word[0].isdigit() or (services.number_word(word) or 0) > 1]
    best = max(taken.values(), default=0)
    top = [key for key, n in taken.items() if n == best]
    return most and len(numbers) > 1 and bool(best) and len(top) == 1 and read_for(top[0])


# what their photos show, while they haven't said which of it they want cleaned ("¿Qué desea lavar?" - "los dos")
_IN_PHOTOS = (' En ellas se ve: {items}. Aún no ha dicho cuál de esas cosas quiere limpiar: si contesta sin nombrarlas ("los dos", "todo", '
              '"lo de la foto"), ponlas en servicios.')


def describe_for_ai(conversation: Conversation) -> str:
    """What's already known, so the AI attaches answers to the right service."""
    parts = []
    for block in conversation.services:
        if block.sent and not conversation.block(block.service).sent:
            continue  # "otro sofá": the one staff have isn't what they're telling us about - it was read back as one of two
        known = ", ".join(f"{k}={v}" for k, v in block.values.items()) or ("varios, sin datos aún" if block.several else "sin datos aún")
        known = "; ".join(filter(None, [known, pieces_note(block)]))
        parts.append(f"{block.service} ({known})")
    services_text = "; ".join(parts) or "ninguno"
    # the same before and after their message starts a request (Conversation.start_intake): it's read once
    known = None if conversation.city or conversation.postal_code else conversation.known_place()
    city = conversation.city or (known or {}).get("city")
    when = conversation.when_needed if conversation.stage != "idle" else None
    photos = f" Fotos que ha mandado: {conversation.photos}." if conversation.is_collecting() and conversation.photos else ""
    shown = dict.fromkeys(item["service"] for reading in conversation.photo_readings for item in reading["items"])
    if photos and shown and not conversation.services:
        photos += _IN_PHOTOS.format(items=", ".join(f"{services.get(key).a_label} ({key})" for key in shown))
    reminder = f" No nos contestó, y al día siguiente le hemos escrito: {waiting_info()!r}" if reminded(conversation) else ""
    return (f"Servicios en curso: {services_text}. Ciudad: {city or 'desconocida'}. "
            f"Para cuándo: {when or 'desconocido'}.{photos}{reminder}")


_LINE_DETAILS = _line_details()
_LIST_LINES = _list_lines()
