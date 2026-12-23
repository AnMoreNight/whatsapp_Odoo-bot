"""The visits agreed in the chat, for the reminder the day before and the message a year after (app/followups.py) - the client
(2026-12-22): "Recordatorio el día de antes: los clientes que ya se han cerrado con fecha", "Mensaje anual: los clientes que ya se
le ha realizado servicio".

The AI reads it from the chat (heard): after a message of staff's or the customer's that may be about the visit - it names a day or
an hour, one was named in the last 3 days, or they have a visit to come - it gets their chat of the last two weeks, a calendar and the
visit noted, and says which visit is agreed then: it's set, moved, or called off. What follows is how a visit gets agreed, and how
the rules here read it when the AI can't be asked (no key, no credit, the chat out of reach) - they read every message all the same,
for the offer they go on from. Until 2026-12-23 only the rules read it: each way of saying it they missed was another rule, and each
rule another way to misread one (the reviews of 2026-12-22 and 23).

Staff give the day and the hour and the customer says "Ok" - so it goes in most chats since November ("Jueves a las 17.00",
"El martes se podría hacer en la mañana", "Se puede recoger el lunes"). The day staff give or propose for the visit is kept as an
offer, and the customer's yes to it makes it the visit; so does staff's own word that it's booked ("Agendado para el viernes",
"Le confirmo la cita para el martes a las 10", "Le esperamos el martes a las 10"). The other way round too: the customer asks for a
day ("¿Podría ser el viernes?") and staff say yes. An offer stands until the other side says yes or no to it: an answer that's
neither ("¿Y la entrega cuándo sería?", "Dame un momento y le confirmo") leaves it standing, then for a yes that names the day or
staff's word that it's booked. A yes with another hour ("Sí, pero a las 11 mejor") offers that hour back - turned down, the hour
it answered stands again; an hour said alone ("¿Y a las 11?", "¿Le va bien a las 12?") is for the day being agreed - the one offered
without its hour too ("¿A qué hora le viene bien el viernes?" + "A las 10"). A yes that puts another time forward that leaves the
day out ("Sí, pero la semana que viene", "Mejor después de Reyes"; not "Así lo tengo limpio para Navidad" to the 24th, "Perfecto, que
en Navidad viene la familia", nor a goodbye or a wish: "Ok, pues hasta mañana", "Felices fiestas") isn't one, nor is an hour of
when they're in or out the
visit's ("Estoy en casa hasta las 14:00", "A las 12 tengo que salir") - unless it leaves the hour offered out: "Estoy en casa desde
las 12" to "a las 10" offers 12 back. A yes with a question of its own after it ("Sí, perfecto. ¿Tengo que quitar los cojines?") is
one - not one asking for another time ("Sí, perfecto. ¿Podrían venir un poco antes?"), nor staff's asking the hour ("Claro. ¿A qué
hora le viene bien?"). A visit moved in the chat ("¿Podríamos cambiar la cita al jueves 24?" + "Sí,
sin problema"; "Le cambio la cita al jueves 24 a las 10"; "Le cambio la cita a las 12") gets the new day or hour. A visit can
also be set, corrected or removed in the admin panel (app/panel.py): one agreed by phone, or one the chat got wrong - the panel
lists them.

What a message says is read here, without the AI, clause by clause: the day - "hoy", "mañana", "el martes", "el martes de la
semana que viene", "el 23", "el día 23", "el 23 de diciembre", "23/12" - and the hour when there is one ("a las 10", "a las
17:30", "a las 5 de la tarde", "a las diez y media"; else "por la mañana" / "en la tarde" as such). Only from what it says for
the visit: a clause that turns a day down, cancels it, or finds it full ("Mañana no podemos", "Tengo que cancelar la cita de
mañana", "Mañana está completo") gives none - one that moves it gives the day it moves to; nor does one about something else that
day or putting the answer off ("Mañana le llamamos", "Mañana le paso el presupuesto", "Lo miramos el martes", "Dame un momento y le
confirmo") - unless it's coming over too ("El jueves a las 10 le llamamos antes de ir", "Mañana le pasamos a recoger la
alfombra"); and a day is the visit's when the message speaks of it - the hour, a slot, coming over, whether it suits ("¿Le viene
bien el jueves?") - not "Lo necesitaría para el viernes", nor "Para el viernes" to "¿Para cuándo lo necesitaría?", nor "Mañana
por la mañana" to "¿Cuándo quiere que le llamemos?". Several days ("¿El martes o el jueves?", "hoy, mañana o el lunes"), none the bot can work out
("la semana que viene", "cuando le venga bien"), a range ("a partir del lunes"), numbers that aren't a date ("3-4 plazas",
"portal 1, 8-2"; nor an hour: "de 7 a 10 días", "2.30 x 1.60") or a day months away set nothing.

Kept in their own table (app/store.py visits), not with the conversation: the reminder looks them up by day. A visit still to come
that gets another day is moved, not doubled."""

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app import ai_match, background, budget, history, store
from app.intake import only_greets, plain, spain_day

logger = logging.getLogger(__name__)

_MADRID = ZoneInfo("Europe/Madrid")
_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre",
           "diciembre")
_WEEKDAYS = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
_WEEKDAY_NAMES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_OFFER_SECONDS = 3 * 86400  # a day offered stands this long, for the yes to it
_TALK_SECONDS = 86400  # a bare day ("Viernes 18", "Lunes 26 entonces") answers what was said of the visit's day this long before
_AHEAD_DAYS = 180  # a day further off than this isn't a visit being agreed

STAFF, CUSTOMER = "staff", "customer"  # who offered the day
CHAT, PANEL = "chat", "panel"  # how the visit was set
_CHAT_DAYS = 14  # of the chat, what the AI reads for the visit: the last two weeks - one agreed before that is the one noted
_locks: Dict[str, asyncio.Lock] = {}  # phone -> the AI's readings of their chat, one after the other: the latest message's last


@dataclass
class Day:
    day: date
    hour: str = ""  # "10:00", "por la mañana" - "" when not said


@dataclass
class Reading:
    """What a message says of the visit."""
    day: Optional[date] = None  # the one day its clauses give - None for none, or several
    hour: str = ""
    about_visit: bool = False  # it gives the day for the visit: the hour, a slot, coming over... - not "Mañana le llamamos"
    booked: bool = False  # staff's word that it's booked: "Agendado para el viernes", "Le esperamos el martes a las 10"
    denies: bool = False  # it turns a day down or cancels it: "Mañana no podemos", "Tengo que cancelar la cita"
    when: bool = False  # it names a day or an hour - one, or several ("¿El martes o el jueves?")
    day_said: bool = False  # `day` is one it names - not the day being agreed, for an hour said alone (_day_from_context)
    several: bool = False  # it names several days
    moves: bool = False  # it moves the visit: "Le cambio la cita al jueves", "¿Podríamos cambiar la hora a las 12?"
    hour_denied: bool = False  # it turns down an hour, not the day: "A las 10 no puedo", "A las 11 no podemos"
    # the other times it speaks of, as the days each allows (from, to - None: open): "la semana que viene", "después de Reyes", "para
    # Navidad" - a yes with one that leaves the day offered out isn't to it (_rules_out)
    elsewhen: List[Tuple[Optional[date], Optional[date]]] = field(default_factory=list)
    proposes: bool = False  # its hour is put forward for the visit: "¿Y a las 11?" - not "A las 12 tengo que salir"
    earliest: str = ""  # the hour they say they can from: "Estoy en casa desde las 12", "a partir de las 11" - "12:00"
    latest: str = ""  # ... and till: "Estoy en casa hasta la 1" - "13:00"


# ---- reading a day ------------------------------------------------------------------------------------------------

_AMOUNT_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:€|euros?\b|eur\b|%)")
# "23/12", "23-12-2026", "el 23-12" - not "3-4 plazas", "2-4 horas", "portal 1, 8-2": with a dash, a range unless it has its year
# or is said as a day
_NUMERIC_RE = re.compile(r"(?<![\d/.,-])([0-3]?\d)([/-])([01]?\d)(?:\2(\d{4}|\d{2}))?(?![\d/-])")
_AS_A_DAY_RE = re.compile(rf"\b(?:el|dia|del|{'|'.join(_WEEKDAYS)})\s*$")
_NAMED_RE = re.compile(rf"\b([0-3]?\d)\s+(?:de\s+)?({'|'.join(_MONTHS)})\b")
# not "un sábado", "cualquier lunes": any of them
_WEEKDAY_RE = re.compile(rf"(?<!\bun )(?<!cualquier )\b({'|'.join(_WEEKDAYS)})\b(?:\s+(?:dia\s+)?([0-3]?\d)\b(?![:.h]\d|\s*h\b))?")
# "el día 23", "el 23" - not "el 2 de las sillas", "el 15 %": followed by nothing but what goes with a day
_DAY_NUMBER_RE = re.compile(r"(?<!medio )\bdia\s+([0-3]?\d)\b|\bel\s+([0-3]?\d)(?=\s*(?:[,.;:!?)]|$|\ba\s+las?\b|\bsobre\b|\bhacia\b|\bentre\b|"
                            r"\bpor\s+la\b|\bde\s+este\s+mes\b|\by\b|\bo\b))")
_NEXT_WEEK_RE = re.compile(r"\b(?:semana\s+que\s+viene|proxima\s+semana|siguiente\s+semana)\b")
_TODAY_RE = re.compile(r"\bhoy\b")
# not "por la mañana", "en horario de mañana", "¡Hasta mañana!"
_TOMORROW_RE = re.compile(r"(?<!la )(?<!esta )(?<!pasado )(?<!las )(?<!hasta )(?<!horario de )(?<!turno de )\bmanana\b")
# "pasado mañana" - and "pasado" alone after "mañana o", "hoy y" ("Mañana o pasado no podemos"), or opening a clause as a day said
# alone ("Mañana no, pasado sí", "Vale, pasado a las 10") - not "pasado el puente", "pasado Reyes", "pasado este finde": after them
_AFTER_TOMORROW_RE = re.compile(r"\bpasado\s+manana\b|(?:(?<=\bo )|(?<=\by ))pasado\b(?!\s+(?:el|la|los|las|de|del|un|una|por|mes|ano|"
                                rf"semana|{'|'.join(_WEEKDAYS)})\b)|"
                                r"(?:^|(?<=, ))pasado\b(?=\s*(?:,|$)|\s+(?:si|no|tampoco|tambien|mejor|a\s+las?|por\s+la|sobre|hacia|entre)\b)")

_WORD_HOURS = {"una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
               "once": 11, "doce": 12}
_WORD_HOUR_RE = re.compile(rf"\b(a|sobre|hacia|para|desde|entre|y|de)\s+(las?)\s+({'|'.join(_WORD_HOURS)})\b")
# what follows a number that isn't of the clock: "de 7 a 10 días", "2.30 x 1.60", "1.40 m", "de 7 a 10 horas", "2.10 de largo"
_UNIT = (r"(?:h(?:oras?|rs)|dias?|semanas?|mes(?:es)?|minutos?|min|cm|mm|m|m2|metros?|mts?|plazas?|personas?|anos?|kg|kilos?)\b|[x*]\s*\d|"
         r"por\s+\d|de\s+(?:largo|ancho|alto|fondo|diametro)\b")
_HOUR_RE = re.compile(
    r"\b(?:a\s+partir\s+de|a|sobre|hacia|para|desde|entre)\s+las?\s+(\d{1,2})(?:[:.h,](\d{2}))?(?:\s*h(?:oras|rs)?\b)?"
    r"(?:\s+y\s+(media|cuarto)|\s+menos\s+(cuarto))?(?:\s+(?:de\s+la\s+)?(manana|tarde|noche)|\s*([ap])\.?m\b\.?)?"
    rf"|(?<![x*]\s)(?<![x*])\b(\d{{1,2}})[:.](\d{{2}})(?!\d|[.,]\d)\s*(?:h\b|horas\b)?(?!\s*(?:{_UNIT}))|\b(\d{{1,2}})\s*h\b")
_PART_RE = re.compile(r"\b(?:(?:por|de|a|en)\s+la|horario\s+de|turno\s+de)\s+(manana|tarde)\b|\b(?:a|sobre|hacia)\s+(?:el\s+)?(medio\s?dia)\b|\bpor\s+la\s+(noche)\b|"
                      r"\ba\s+(primera\s+hora)\b")


def _year_for(said_on: date, month: int, day: int) -> int:
    return said_on.year + ((month, day) < (said_on.month, said_on.day))


def _date(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _this_or_next_month(said_on: date, day: int) -> Optional[date]:
    """"El 23", said on the 20th: this month's; on the 25th: next month's."""
    if day >= said_on.day:
        return _date(said_on.year, said_on.month, day)
    month = said_on.month % 12 + 1
    return _date(said_on.year + (month == 1), month, day)


def _days(said_on: date, said: str) -> List[date]:
    days = set()
    for found in _NUMERIC_RE.finditer(said):
        day, month, year = int(found.group(1)), int(found.group(3)), found.group(4)
        if found.group(2) == "-" and not year and not _AS_A_DAY_RE.search(said[:found.start()]):
            continue  # "3-4 plazas"
        if 1 <= month <= 12:
            days.add(_date((2000 + int(year) if len(year) == 2 else int(year)) if year else _year_for(said_on, month, day), month, day))
    for found in _NAMED_RE.finditer(said):
        day, month = int(found.group(1)), _MONTHS.index(found.group(2)) + 1
        days.add(_date(_year_for(said_on, month, day), month, day))
    if not days:  # "el martes 23", "el día 23", "el 23"
        numbers = [int(found.group(2)) for found in _WEEKDAY_RE.finditer(said) if found.group(2)]
        numbers += [int(found.group(1) or found.group(2)) for found in _DAY_NUMBER_RE.finditer(said)]
        days.update(_this_or_next_month(said_on, number) for number in numbers)
    if not days:  # "mañana", "el martes", "hoy" - each of them: "hoy, mañana o el lunes" is no one day; "mañana lunes" is
        if _AFTER_TOMORROW_RE.search(said):
            days.add(said_on + timedelta(days=2))
        if _TOMORROW_RE.search(said):
            days.add(said_on + timedelta(days=1))
        if _TODAY_RE.search(said):
            days.add(said_on)
        near = {day.weekday() for day in days}  # "hoy martes", "mañana miércoles": that day named twice
        next_week = bool(_NEXT_WEEK_RE.search(said))
        for found in _WEEKDAY_RE.finditer(said):
            weekday = _WEEKDAYS.index(found.group(1))
            if weekday in near and not next_week:
                continue
            if next_week:  # "el martes de la semana que viene": that week's, Monday to Sunday
                days.add(said_on + timedelta(days=7 - said_on.weekday() + weekday))
            else:  # "el martes": the coming one - next week's, said on a Tuesday
                days.add(said_on + timedelta(days=(weekday - said_on.weekday()) % 7 or 7))
    return sorted(d for d in days if d is not None and said_on <= d <= said_on + timedelta(days=_AHEAD_DAYS))


# a bound, not an hour: "Estoy en casa hasta las 14:00", "posiblemente hasta las 17h", "antes de las 12"
_BOUND_RE = re.compile(r"\b(?:hasta|antes\s+de)\s+(?:las?\s+)?(?:\d{1,2}(?:[:.h]\d{2})?(?:\s*h(?:oras|rs)?)?|" + "|".join(_WORD_HOURS) + r")\b")


# a window of the clock - "de 9 a 13.00", "de 10:00 a 12:00", "de 4 a 6 de la tarde" - from its start, as "entre las 9 y las 11";
# not "de 2 a 3 plazas", "de 2 a 4 horas", "de 7 a 10 días"
_WINDOW_RE = re.compile(r"\bde\s+(\d{1,2}(?:[:.h]\d{2})?)\s*(?:a|hasta)\s+(?:las?\s+)?(?:\d{1,2}[:.h]\d{2}|(?:[7-9]|1\d|2[0-3])(?:\s*h\b)?|"
                        rf"\d{{1,2}}(?=\s+de\s+la\s+(?:manana|tarde|noche)))(?!\d|[.,]\d)(?!\s*(?:{_UNIT}))")
# a length, not an hour: "La alfombra mide 2.30", "Medidas: 1.40"
_MEASURED_RE = re.compile(r"\b(?:mide|miden|mido|medimos|medida|medidas|tamano|largo|ancho|alto|fondo)\b\D{0,12}$")
# how long something takes, not an hour: "El secado tarda unas 4h", "Secado: 4-6h", "Lo tiene en 2h", "dura 3h"
_LASTS_RE = re.compile(r"(?:\b(?:tard\w*|dur\w*|lleva\w*|secado|lavado|limpieza|unas?|unos|aprox\w*|alrededor\s+de|en|cada)\W*)"
                       r"(?:\d{1,2}\s*(?:-|a)\s*)?$")


def _hour(said: str) -> str:
    said = _BOUND_RE.sub(" ", _WINDOW_RE.sub(lambda found: f"a las {found.group(1)}", said))
    said = _WORD_HOUR_RE.sub(lambda found: f"{found.group(1)} {found.group(2)} {_WORD_HOURS[found.group(3)]}", said)
    hours = []
    for found in _HOUR_RE.finditer(said):
        if found.group(7) and _MEASURED_RE.search(said, 0, found.start()):
            continue  # "La alfombra mide 2.30": a length
        if found.group(9) and _LASTS_RE.search(said, 0, found.start()):
            continue  # "El secado tarda unas 4h": how long it takes
        hour = int(found.group(1) or found.group(7) or found.group(9))
        minute = int(found.group(2) or found.group(8) or 0)
        if found.group(3) == "media":
            minute = 30
        elif found.group(3) == "cuarto":
            minute = 15
        elif found.group(4):  # "a las 11 menos cuarto"
            hour, minute = hour - 1, 45
        part, meridian = found.group(5), found.group(6)
        if hour < 12 and (part in ("tarde", "noche") or meridian == "p" or (1 <= hour <= 7 and part != "manana" and meridian != "a")):
            hour += 12  # "a las 5": a cleaning at five is in the afternoon
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            hours.append(f"{hour:02d}:{minute:02d}")
    if hours:
        return hours[0]  # "entre las 9 y las 11": from 9
    part = _PART_RE.search(said)
    if part:
        said_part = " ".join(next(group for group in part.groups() if group).split())
        return {"manana": "por la mañana", "tarde": "por la tarde", "mediodia": "a mediodía", "medio dia": "a mediodía",
                "noche": "por la noche", "primera hora": "a primera hora"}[said_part]
    return ""


def _without_hours(said: str) -> str:
    """`said` without its hours: "el jueves a las diez" - "el jueves"."""
    said = _WORD_HOUR_RE.sub(lambda found: f"{found.group(1)} {found.group(2)} {_WORD_HOURS[found.group(3)]}", said)
    return _PART_RE.sub(" ", _HOUR_RE.sub(" ", said))


_WEEKDAY_ALT = "|".join(_WEEKDAYS)
# a message's sentences - not the dot of "a las 9.30" - and their clauses ("Mañana no podemos, ¿le viene bien el jueves?")
_SENTENCE_RE = re.compile(r"(?<!\d)\.|\.(?!\d)|[!?¡¿;…\n]")
_CLAUSE_RE = re.compile(r"(?<!\d),|,(?!\d)|\b(?:pero|aunque|sino|salvo|excepto)\b")  # not the comma in "a las 10,30", "2,30"
# a deferral joined on with "y" to a visit said for sure - "Nos vemos el jueves y le confirmo la hora", "Iremos el jueves y ya le
# confirmo la hora", "El jueves pasamos y la hora se la confirmo mañana": the day stands, only the hour is put off; joined to anything
# else ("Mañana miro la agenda y le digo", "Hoy hablo con los chicos y le confirmo") it puts it all off
_AND_DEFERS_RE = re.compile(r"\by\s+(?=(?:\w+\s+){0,4}?(?:(?:le|les|te|os|se)\s+(?:l[oa]s?\s+)?)?(?:digo|decimos|dire|diremos|comento|"
                            r"comentamos|confirmo|confirmamos|confirmare|confirmaremos)\b)")
# ... said for sure with the day: "El jueves pasamos", "Vamos el jueves" - not "El jueves vamos a mirarlo"
_FOR_SURE_RE = re.compile(r"\b(?:pasamos|vamos|venimos|estamos\s+(?:alli|ahi))\b(?!\s+a\s+(?!las?\b)\w)")
# a yes, as a reply opens: "Sí, perfecto", "Vale", "Ok, bien", "Hola buenas tardes.. vale perfecto", "Me parece muy bien", "Si está bien"
_YES = (r"(?:s[i]+|vale|ok\w*|oki\w*|perfect[oa]|de acuerdo|genial|estupendo|fenomenal|muy bien|bien|claro|por supuesto|sin problema|"
        r"no hay problema|ningun problema|hecho|confirmad[oa]|(?:me|nos) (?:parece|viene|va) (?:muy )?(?:bien|perfecto|genial|estupendo)|"
        r"esta (?:muy )?bien|esta perfecto)")
# a clause that turns the day down, cancels it, or finds it full: "Mañana no podemos", "Tengo que cancelar la cita de mañana",
# "hasta el viernes no tenemos disponibilidad", "Mañana está completo", "el lunes es festivo" - not "No hay problema"
_NO = r"\b(?:no|nunca|tampoco|ni)\b(?! (?:hay|habra|habria|pasa|tengo|tenemos|te|se|le) (?:ningun )?(?:problema|inconveniente|nada|preocup\w+))"
_NO_GO = (r"\b(?:cancel|anul)\w*|\bimposible\b|\bfestiv[oa]s?\b|"
          r"\b(?:esta|estamos|estan|estara|estaremos)\s+(?:ya\s+)?(?:complet|llen|cerrad|ocupad)[oa]s?\b|\botr[oa]\s+(?:dia|fecha|momento|semana)\b")
_DENIES_RE = re.compile(f"{_NO}|{_NO_GO}")
# in a clause read for its day, the "no" of a condition or a purpose doesn't turn it down: "Le esperamos el jueves a las 10 si no hay
# ningún cambio", "si no puede, nos avisa", "coménteme la hora para no salir" - a reply that opens with it isn't a yes ("Si no me
# dicen cómo hacerlo...": _says_yes)
_CLAUSE_DENIES_RE = re.compile(rf"(?<!\bsi )(?<!\bpara ){_NO}|{_NO_GO}")
_NO_GO_RE = re.compile(_NO_GO)


# the alternative closing an offer - "¿Le viene bien el jueves a las 10 o no?", "... o no puede?", "... o prefiere otro día?", "... u
# otro día?", "... o cuando le venga mejor?" - asks, it doesn't turn the day down; not "Mañana o pasado no podemos"
_OR_ELSE_RE = re.compile(r"(?:^|\s)[ou]\s+(?:no\b(?:\s+\w+){0,4}|(?:\w+\s+){0,3}?otr[oa]s?\s+(?:dias?|fecha|hora|momento|semana)\b.*|"
                         r"(?:cuando|como|lo\s+que)\s+\w.*)$")


# ... in a question, any - the last "o ...": "¿Le viene bien el jueves a las 10 o le vendría mejor en otro momento?", "¿Podemos pasar
# el jueves o preferiría que lo hiciéramos otro día?"
_ASKED_OR_ELSE_RE = re.compile(r".*(?:^|\s)([ou]\s+\w.*)$")


def _or_else_cut(clause: str, said_on: date, asks: bool = False) -> str:
    """`clause` without the alternative closing it when that names no day or hour of its own: in a question (`asks`) any, in a
    statement those of _OR_ELSE_RE - "Mañana o pasado no podemos" keeps its "o pasado". "¿El martes o el jueves?" keeps both: two
    days."""
    found = _ASKED_OR_ELSE_RE.match(clause) if asks else _OR_ELSE_RE.search(clause)
    start = (found.start(1) if asks else found.start()) if found else 0
    if found and not _days(said_on, clause[start:]) and not _hour(clause[start:]):
        return clause[:start]
    return clause


def _sentences(text: str) -> List[Tuple[str, bool]]:
    """The sentences of `text` (_SENTENCE_RE), each with whether it asks: "¿...?", "...?"."""
    parts, sentences, opened = re.split(f"({_SENTENCE_RE.pattern})", text or ""), [], False
    for at in range(0, len(parts), 2):
        end = parts[at + 1] if at + 1 < len(parts) else ""
        sentences.append((parts[at], opened or end == "?"))
        opened = end == "¿"
    return sentences


# a clause that moves the visit: "¿Podríamos cambiar la cita al jueves 24?", "Le cambio la cita al jueves 24 a las 10", "Tenemos que
# mover su cita al jueves", "¿Podemos aplazarlo al lunes 4 de enero?", "Le pasamos la cita al jueves", "Lo pasamos a mañana" - the
# day after "al", "a", "para", "hasta" is the one it moves to ("cambiar la cita del lunes al jueves": the jueves); one that names
# none only turns down the day it had. Not "si no hay ningún cambio", "disculpe el retraso", "Vale, adelante"
_MOVES_RE = re.compile(
    r"(?<!ningun )(?<!algun )(?<!un )(?<!el )(?<!cualquier )(?<!sin )\b(?:cambi|aplaz|pospon|pospus|retras|adelant(?!e\b)|traslad)\w*|"
    r"\b(?:mover|moverl[oa]s?|movemos|muevo|movamos|movernos)\b|"
    r"\bpas\w*\s+(?:la|su|esa|esta)\s+(?:cita|visita|limpieza|recogida)\b|\b(?:lo|la|los|las)\s+pas\w*(?=\s+(?:a|al|para)\b)")
_NEW_DAY_RE = re.compile(r"\b(?:al|a|para|hasta)\b")
# a clause that gives a range, not a day: "a partir del lunes", "después del 30", "desde el miércoles por la mañana", "antes del
# viernes" - not "hasta la 1", "desde la mañana": hours
_RANGE_RE = re.compile(rf"\b(?P<how>despues|antes|a\s+partir|desde|hasta)\s+(?:de\s+)?(?:(?:del|el|los)\s+)?(?:dia\s+)?(?:proxim[oa]\s+)?"
                       rf"(?:\d|hoy\b|manana\b|pasado\b|(?:{_WEEKDAY_ALT})\b)")
_THANKS = r"(?:muchas\s+)?gracias|un\s+saludo|saludos"
# a goodbye till the day - after a yes, a thanks, "pues", "entonces", a wish: "Perfecto, hasta el jueves", "Ok, pues hasta mañana",
# "Vale, entonces hasta el jueves a las diez", "¡Felices fiestas y hasta el lunes!" - or one that names none: "Gracias, hasta la próxima"
_GOODBYE_RE = re.compile(rf"(?:(?:{_YES}|{_THANKS}|pues|entonces|bueno|nada|venga|y)\s+)*hasta\s+(.+)")
_SEE_YOU_RE = re.compile(r"(?:luego|pronto|ahora|despues|otra|entonces|siempre|la\s+proxima(?:\s+vez)?)(?:\s+(?:entonces|pues))?")
# a time of the year - in a wish it's no time: "Feliz Navidad", "Que pasen unas felices fiestas", "Buen fin de semana", "Disfrute del
# puente"
_SEASONS = (r"navidad(?:es)?|noche\s?buena|noche\s?vieja|reyes|fiestas|vacaciones|puente|verano|semana\s+santa|pascua|"
            r"fin\s+de\s+semana|finde|fin\s+de\s+ano")
_WISH_RE = re.compile(rf"\b(?:feliz|felices|buen|buena|buenos|buenas|prosper\w*|que\s+(?:pas|teng|disfrut)\w*|disfrut\w*(?:\s+del?)?)"
                      rf"(?:\s+(?:las|los|el|la|sus|su|un|una|unos|unas|muy))*\s+(?:{_SEASONS}|ano(?:\s+nuevo)?)\b")
# other times - "la semana que viene", "en enero", "después de Reyes", "para Navidad", "más adelante" - each read as the days it allows
_TIME_RE = re.compile(
    r"\b(?:(?P<weekend>fin(?:al)?\s+de\s+semana|finde)|(?P<nextweek>semana\s+que\s+viene|(?:proxima|siguiente)\s+semana)|"
    r"(?P<nextmonth>mes\s+que\s+viene|(?:proximo|siguiente)\s+mes)|(?P<nextyear>ano\s+que\s+viene|(?:proximo|siguiente)\s+ano)|"
    rf"(?P<month>{'|'.join(_MONTHS)})|(?P<yearly>navidades|navidad|noche\s?buena|noche\s?vieja|fin\s+de\s+ano|ano\s+nuevo|reyes|verano)|"
    r"(?P<holidays>fiestas)|(?P<vague>mas\s+adelante|dentro\s+de\s+(?:\w+\s+){0,2}(?:dias|semanas|meses)|vacaciones|puente|"
    r"semana\s+santa|pascua))\b")
# how it's said: by then, before it, after it, from it, till it - else within it
_HOW_RE = re.compile(r"\b(?:(?P<by>para)|(?P<before>antes\s+de)|(?P<after>despues\s+de|pasad[oa]s?|tras)|(?P<since>a\s+partir\s+de|desde)|"
                     r"(?P<till>hasta))\s+(?:(?:el|la|los|las|del|de|este|esta|estas|estos)\s+)*$")
_RANGE_HOW = {"despues": "after", "antes": "before", "a partir": "since", "desde": "since", "hasta": "till"}
# the days each time of the year covers, from - to: (month, day)
_YEARLY = {"navidad": ((12, 25), (12, 25)), "navidades": ((12, 24), (1, 6)), "nochebuena": ((12, 24), (12, 24)),
           "nochevieja": ((12, 31), (12, 31)), "fin de ano": ((12, 31), (12, 31)), "ano nuevo": ((1, 1), (1, 1)),
           "reyes": ((1, 6), (1, 6)), "fiestas": ((12, 24), (1, 6)), "verano": ((6, 21), (9, 22))}
Span = Tuple[Optional[date], Optional[date]]
NEVER: Span = (date.max, date.min)  # a time the bot can't place - "más adelante", "en vacaciones": it allows no day offered


def _goodbye(clause: str) -> bool:
    """`clause` is a goodbye: "Perfecto, hasta el jueves", "Ok, pues hasta mañana", "Hasta el jueves a las diez", "¡Felices fiestas y
    hasta el lunes!", "Gracias, hasta la próxima" - not a range ("a partir del lunes"), nor a no ("hasta el jueves no tenemos hueco",
    read before)."""
    found = _GOODBYE_RE.fullmatch(" ".join(_WISH_RE.sub(" ", clause).split()))
    return bool(found) and (bool(_SEE_YOU_RE.fullmatch(found.group(1))) or _only_a_day(_without_hours(found.group(1))))


def _month_end(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _yearly(said_on: date, start: Tuple[int, int], end: Tuple[int, int]) -> Span:
    """The coming - or current - time of the year from `start` to `end` (month, day): Christmas, the summer."""
    for year in (said_on.year - 1, said_on.year, said_on.year + 1):
        last = date(year + (end < start), *end)
        if last >= said_on:
            return date(year, *start), last
    return NEVER


def _time(found, said_on: date) -> Span:
    """The days a time (_TIME_RE) covers, from - to."""
    kind, said = found.lastgroup, re.sub(r"noche\s*", "noche", " ".join(found.group().split()))
    if kind == "weekend":  # the coming one - today's, on a Sunday
        saturday = said_on - timedelta(days=1) if said_on.weekday() == 6 else said_on + timedelta(days=(5 - said_on.weekday()) % 7)
        return saturday, saturday + timedelta(days=1)
    if kind == "nextweek":  # Monday to Sunday
        monday = said_on + timedelta(days=7 - said_on.weekday())
        return monday, monday + timedelta(days=6)
    if kind == "nextmonth":
        first = date(said_on.year + (said_on.month == 12), said_on.month % 12 + 1, 1)
        return first, _month_end(first)
    if kind == "nextyear":
        return date(said_on.year + 1, 1, 1), date(said_on.year + 1, 12, 31)
    if kind == "month":
        month = _MONTHS.index(said) + 1
        first = date(said_on.year + (month < said_on.month), month, 1)
        return first, _month_end(first)
    if kind == "yearly" or (kind == "holidays" and (said_on.month >= 11 or (said_on.month, said_on.day) <= (1, 6))):
        return _yearly(said_on, *_YEARLY[said])  # "las fiestas" from November to Reyes: Christmas's
    return NEVER  # "más adelante", "dentro de unos días", "en vacaciones"


def _span(how: str, start: date, end: date) -> Span:
    """The days a time from `start` to `end` allows, said `how` (_HOW_RE): "para Navidad" up to it, "después de Reyes" after it."""
    if (start, end) == NEVER:
        return (None, None) if how == "by" else NEVER  # "para las vacaciones": by a time it can't place - any day before it
    if how == "by":
        return None, end
    if how == "before":
        return None, start - timedelta(days=1)
    if how == "after":
        return end + timedelta(days=1), None
    if how == "since":
        return start, None
    if how == "till":
        return NEVER  # "hasta Navidad": till they can't, or till they can
    return start, end


# "para" a time is by then when something is to be ready or is needed by then - "Así lo tengo limpio para Navidad", "Lo necesito para
# enero" -, else it's within it: "Sí, pero para la semana que viene", "Mejor para enero", "¿Tendríais hueco para la semana que viene?"
_READY_BY_RE = re.compile(r"\b(?:(?:lo|la|los|las)\s+(?:teng|tien|tendr|tuvier|quier|quisier)\w*|tener(?:l[oa]s?)?|necesit\w*|precis\w*|"
                          r"hace\s+falta|list[oa]s?|limpi[oa]s?)\b")


def _spans(clause: str, said_on: date) -> List[Span]:
    """The other times `clause` speaks of (_TIME_RE), as the days each allows - not the month of a date ("el 4 de enero")."""
    clause, spans = _NAMED_RE.sub(" ", clause), []
    for found in _TIME_RE.finditer(clause):
        how = _HOW_RE.search(clause[:found.start()])
        said = how.lastgroup if how else ""
        if said == "by" and not _READY_BY_RE.search(clause[:how.start()]):
            said = ""
        spans.append(_span(said, *_time(found, said_on)))
    return spans


def _range_spans(clause: str, said_on: date) -> List[Span]:
    """The days the ranges in `clause` allow: "a partir del lunes" from it, "después del 30" after it."""
    spans = []
    for found in _RANGE_RE.finditer(clause):
        days = _days(said_on, clause[found.start():])
        spans.append(_span(_RANGE_HOW[" ".join(found.group("how").split())], days[0], days[0]) if days else NEVER)
    return spans + _spans(clause, said_on)
# a clause that cancels: "Tengo que cancelar la cita de las 10" - the visit, not only its hour
_CANCELS_RE = re.compile(r"\b(?:cancel|anul)\w*")
# staff's word that the day is booked: "Le confirmo la cita para el martes", "Lo pongo para el lunes", "Agendado para el viernes",
# "Queda para el jueves", "Le esperamos el jueves a las 10" - not "Mañana le confirmo la hora", "Le confirmo que día vamos"
_BOOKED_RE = re.compile(
    r"\b(?:le|les|os|te|lo|la|se lo|se la)\s+(?:confirmo|confirmamos|agendo|agendamos|apunto|apuntamos|reservo|reservamos|anoto|anotamos|"
    r"pongo|ponemos|dejo|dejamos)\s+(?:la (?:cita|visita|limpieza|fecha|recogida|entrega)\b|el (?:servicio|lavado|tratamiento|trabajo|dia|"
    rf"{_WEEKDAY_ALT})\b|para (?!que\b|cuando\b))|\b(?:le|les|os|te)\s+(?:confirmo|confirmamos)\s*(?::|que\s+(?!(?:dia|hora|fecha|cuando)\b))|"
    r"\b(?:confirmad|agendad|reservad|apuntad|anotad|programad|fijad)[oa]s?\b|"
    rf"\bqueda(?:n|mos)?\s+(?:para|el\s+(?:dia|{_WEEKDAY_ALT}|\d))|"
    r"\b(?:le|les|os|te)\s+esperamos\b|\bhemos\s+(?:dicho|quedado|acordado)\b")
# so is the bare future - "Pasaremos el jueves a las 10", "Nos vemos el lunes" - unless the answer is put off: "Le confirmo si
# pasaremos el jueves", "Esta tarde le digo si iremos" (_DEFERS_RE, read before it)
_SURE_RE = re.compile(r"\bnos\s+vemos\b|\bpasaremos\b|\biremos\b|\bestaremos\s+(?:alli|ahi)\b")
# putting the answer off: "Dame un momento y le confirmo", "Lo miramos el martes", "Consulto a mi pareja y le digo", "Lo veo", "Le
# llamamos el lunes para ver qué día podemos ir" - not "Le confirmo que el jueves a las 10 pasamos", "Le confirmo: el jueves..."
_DEFERS = (r"\b(?:le|les|te|os|se lo|se la|se los|se las)\s+(?:digo|decimos|dire|diremos|comento|comentamos)\b|"
           r"\b(?:le|les|te|os|se lo|se la|se los|se las)\s+(?:confirmo|confirmamos|confirmare|confirmaremos)\b(?!\s*:|\s+que\s+(?!(?:dia|hora|fecha|cuando)\b))|"
           r"\b(?:reviso|revisamos|revisar|consulto|consultamos|consultar|compruebo|comprobamos|comprobar)\b|"
           r"\b(?:lo|la|los|las)\s+(?:miro|miramos|vemos|veo|pienso|pensamos|hablo|hablamos)\b|\bun momento\b|\ben cuenta\b|"
           r"\b(?:para|a)\s+ver\s+(?:que|cuando|si|como)\b")
_DEFERS_RE = re.compile(_DEFERS)
# coming over to see - "Pasamos a ver qué se puede hacer con la mancha" - isn't putting the answer off ("para ver qué día podemos ir")
_GOES_TO_SEE_RE = re.compile(r"\b(?:pas\w*|iremos|vendremos|venimos|ir|venir|acerc\w*)\s+a\s+ver\b|"
                             r"\bvamos\s+a\s+ver\b(?!\s+(?:si|como|cuando|cual|que\s+(?:dia|hora|fecha))\b)")  # not "Vamos a ver si podemos"
# the things passed on, not the visit: the quote, a photo, the address...
_ELSE_THINGS_RE = re.compile(r"\b(?:presupuesto|precio|precios|foto|fotos|video|videos|direccion|ubicacion|factura|descuento)\b")
# a clause about something else done that day - a call, a message, the quote, a photo, the address: "Mañana le llamamos", "Mañana le
# paso el presupuesto" - not "Mañana le pasamos a recoger la alfombra", "Nos pasamos el jueves"
_ELSE_RE = re.compile(
    r"\b(?:llam|escrib|mand|envi|contest|respond|avis|indic)\w*|"
    r"\b(?:le|les|te|os)(?: l[oa]s?)? pas\w*\s+(?:el|la|los|las|un|una|unos|unas|su|sus|mi|mis|nuestr\w*|con|esto|eso|todo|toda)\b"
    r"(?!\s+(?:cita|visita|limpieza|recogida|entrega)\b)|"
    r"\bse l[oa]s? pas\w*|\bpasa(?:me|nos|rle|rles|rselo|rsela|rselos|rselas)\b|"
    r"\b(?:presupuesto|precio|precios|foto|fotos|video|videos|direccion|ubicacion|factura|descuento)\b|"
    r"\b(?:calle|c/|avenida|avda|plaza|paseo|portal|piso|planta|puerta|escalera|bloque|urbanizacion)\b")
# passing something on - the quote, the photos, a call: "Mañana le pasaremos el presupuesto", "Le pasaremos presupuesto mañana", "Se lo
# pasamos el lunes", with the day or the way between: "Le pasaremos mañana el presupuesto", "Les pasaremos el lunes las fotos", "Le
# pasaremos por WhatsApp el presupuesto" - not coming over: "Le pasaremos a recoger la alfombra", "Le pasaremos el jueves a las 10"
# (_SURE_RE, _COMING_RE)
_PASSES_RE = re.compile(
    r"\b(?:le|les|te|os)(?:\s+l[oa]s?)?\s+pas\w*\s+"
    rf"(?:(?:hoy|manana|esta\s+(?:tarde|manana|noche)|el\s+(?:{_WEEKDAY_ALT})|por\s+(?:whatsapp|wasap|correo|email|mail|aqui|este\s+medio))\s+)?"
    r"(?:(?:el|la|los|las|un|una|unos|unas|su|sus|mi|mis|nuestr\w*|con|esto|eso|todo|toda)\b"
    rf"(?!\s+(?:cita|visita|limpieza|recogida|entrega|dia|proxim\w*|{_WEEKDAY_ALT})\b|\s+\d)|"
    r"(?:presupuesto|precio|precios|foto|fotos|video|videos|direccion|ubicacion|factura|descuento|informacion)\b)|"
    r"\bse\s+l[oa]s?\s+pas\w*|\bpasa(?:me|nos|rle|rles|rselo|rsela|rselos|rselas)\b")
# coming over, picking up, delivering, said so: a clause that says it is the visit's, whatever else it speaks of - "El jueves 24 a
# las 10 le llamamos antes de ir", "El jueves a las 10 pasamos a por el sofá y le damos el presupuesto allí" - not "Se lo mando
# mañana por la mañana, que necesito ir a ver las alfombras"
_COMING_RE = re.compile(
    r"\bpas\w*\s+(?:a\s+(?:recoger|buscar|por|ver|limpiar|lavar)|por\s+(?:su|la|el|tu|vuestra|casa|alli|ahi))\b|"
    r"\bnos\s+pas(?:amos|aremos|ariamos)\b|\bme\s+pas(?:o|are|aria)\b|\b(?:antes|despues)\s+de\s+(?:ir|venir|pasar|llegar|salir)\b|"
    r"\b(?:iremos|vendremos|pasaremos|llegaremos|recoger(?:l[oa]s?)?|recogemos|recogeremos|entregar(?:l[oa]s?)?|entregamos|entregaremos)\b")
# a message that's only a day - "Viernes 18", "Lunes 26 entonces", "Pues el viernes", "Miércoles día 9", "¿Sería entonces para el
# lunes 4?" - the visit's when the chat had just spoken of it (_TALK_SECONDS)
_DAY_WORDS = set(_WEEKDAYS) | {"hoy", "manana", "pasado"} | set(_MONTHS)
_FILLERS = {"el", "la", "dia", "de", "del", "para", "y", "pues", "entonces", "vale", "si", "ok", "seria", "sera", "es", "este", "esta",
            "proximo", "que", "viene", "semana", "por", "favor", "gracias", "bueno", "venga", "mejor", "pero"}  # "Sí, pero el lunes"


def _only_a_day(text: str) -> bool:
    words = re.findall(r"[a-z]+|\d+", plain(text or ""))
    return any(w in _DAY_WORDS or w.isdigit() for w in words) and all(
        w in _DAY_WORDS or w in _FILLERS or (w.isdigit() and int(w) <= 31) for w in words)
# what makes it the visit's day: "¿Le viene bien el jueves?", "El martes se podría hacer", "Se puede recoger el lunes", "Tenemos
# hueco el jueves", "Mañana están por allí los chicos", "¿Podéis venir este viernes?", "Vale, me interesa el 16" - or the hour
# ("Jueves a las 17.00", "lunes en la mañana") - not "Lo necesitaría para el viernes", "Como mucho para el martes"
_ABOUT_VISIT_RE = re.compile(
    r"\b(?:cita|visita|limpieza|lavado|servicio|tratamiento|el trabajo|recogida|entrega|hueco|huecos|disponib\w+|libre|agenda\w*)\b|"
    r"\bse\s+(?:puede|pueden|podria|podrian|podra|podran|podriamos|podeis|podemos)\b|"
    r"\b(?:puede|podria|podrian|pueden|podra|podran|pudiera|pueda)\s+ser\b|"
    r"\bpod\w*\s+(?:hacer|ir|venir|pasar|recoger|entregar|limpiar|lavar|realizar|estar|tratar)\w*|"
    rf"\b(?:puedo|podemos|podria|podriamos|puede|pueden|podrian|podeis|podriais)\s+(?:el|la|este|esta|hoy|manana|{_WEEKDAY_ALT})\b|"
    rf"\b(?:hoy|manana|{_WEEKDAY_ALT})\s+(?:puedo|podemos|podria|podriamos|puede|pueden|podrian|podeis|podriais)\b|"
    r"\b(?:recog|entreg|realiz)\w*|"
    r"\b(?:pasar|pasamos|pasariamos|pasaremos|pasaria|pasarian|pasan|pasais|ir|iriamos|iremos|iran|ira|vamos|venir|vienen|venis|vengan|"
    r"vengais|vendrian|vendriais|vendria|vendrias|vendran|llegamos|llegariamos|llegaremos|llegan|llegaran)\b|"
    r"\b(?:en casa|por alli|por ahi|por la zona)\b|\b(?:los|nuestros|unos|dos) chicos\b|\b(?:el|los|nuestro|nuestros) (?:tecnico|tecnicos|operario|operarios)\b|"
    r"\b(?:hacer|limpiar|lavar|tratar)(?:l[oa]s?|se)?\b|"
    r"\b(?:le|les|me|nos|te|os)\s+(?:viene|vendria|va|iria|cuadra|cuadraria|parece|pareceria|conviene|convendria|interesa|interesaria)\b|"
    r"\b(?:esta|estaria|seria|es)\s+(?:bien|perfecto|genial)\b|"
    rf"\bmejor\s+(?:el|la|por|a|este|esta|hoy|manana|{_WEEKDAY_ALT})\b")


# being out: "A las 12 tengo que salir", "Salgo de trabajar a las 3", "Vuelvo a las 6", "Estoy fuera hasta las 12"
_AWAY_RE = re.compile(
    r"\b(?:tengo|tenemos|tendre|tendremos)\s+que\b|\b(?:salgo|saldre|salimos|saldremos|trabajo|trabajamos|vuelvo|volvere|volvemos|termino|"
    r"terminamos|entro|entramos)\b|\b(?:llego|llegamos)\s+a\s+casa\b|\b(?:me|nos)\s+(?:voy|vamos|marcho|marchamos)\b|"
    r"\b(?:estoy|estare|estaria|estamos|estaremos|estariamos)\s+(?:fuera|trabajando|de\s+viaje|de\s+vacaciones|ocupad[oa]s?|en\s+el\s+trabajo)\b")
# an hour said of when they're in or out, not of the visit: "A las 12 tengo que salir", "Estaré en casa desde las 9", "Yo por la
# mañana estoy en casa", "Salgo de trabajar a las 3", "Vuelvo a las 6" - not "A las 11 estoy disponible"
_IN_OR_OUT_RE = re.compile(_AWAY_RE.pattern + r"|\b(?:estoy|estare|estaria|estamos|estaremos|estariamos)\b"
                           r"(?!\s+(?:de\s+acuerdo|libres?|disponibles?)\b)")
# the hour they can from, or till: "Estoy en casa desde las 12", "Sí, pero a partir de las 11", "Estoy en casa hasta la 1"
_FROM_TILL_RE = re.compile(rf"\b(?P<how>desde|a\s+partir\s+de|hasta|antes\s+de)\s+(?P<at>las?\s+(?:\d{{1,2}}(?:[:.h]\d{{2}})?|"
                           rf"{'|'.join(_WORD_HOURS)})\b|\d{{1,2}}(?:[:.h]\d{{2}}|\s*h\b))")
# ... unless it's put forward all the same: "Mejor a las 11, que a las 10 tengo que salir", "¿Podría ser a las 11?", "Les espero allí
# el viernes a las 9:30, estaré por allí"
_PUTS_FORWARD_RE = re.compile(
    r"\b(?:mejor|prefer\w*|(?:podria|puede|pudiera)\s+ser|(?:tiene|tendria|tendra|deberia|debe|habria)\s+(?:que\s+|de\s+)?ser|"
    r"seria\s+posible|es\s+posible|en\s+vez|en\s+lugar|que\s+sea|"
    r"mas\s+(?:tarde|temprano)|(?:me|nos)\s+(?:viene|vendria|va|iria|cuadra|cuadraria|conviene|convendria)|"
    r"(?:le|les|os|te)\s+(?:espero|esperamos)|nos\s+vemos|quedamos)\b")


def _puts_forward(clause: str) -> bool:
    """The hour in `clause` is put forward for the visit: "¿Y a las 11?", "el jueves a las 11 entonces", "Me paso el jueves a las
    10", "mejor a las 11" - not one said of when they're in or out."""
    return bool(_PUTS_FORWARD_RE.search(clause)) or not _IN_OR_OUT_RE.search(clause)


def _bounds(clause: str) -> Tuple[str, str]:
    """The earliest and the latest hour `clause` says they can - "Estoy en casa desde las 12": ("12:00", ""), "Estoy en casa hasta la
    1": ("", "13:00"); out, the other way round: "Trabajo hasta las 3": ("15:00", "") - but "antes de" is by then either way: "Tengo
    que salir antes de las 12": ("", "12:00")."""
    earliest = latest = ""
    away = bool(_AWAY_RE.search(clause))
    for found in _FROM_TILL_RE.finditer(clause):
        at = found.group("at")
        hour = _hour(f"a {at}" if at.startswith("la") else f"a las {at}")
        if found.group("how").startswith("antes"):
            latest = latest or hour
        elif (found.group("how") in ("desde", "a partir de")) != away:
            earliest = earliest or hour
        else:
            latest = latest or hour
    return earliest, latest


# what's left of a clause that's only another time: "la semana que viene", "pues después de Reyes entonces", "pasado este finde"
_TIME_FILLERS = _FILLERS | {"en", "a", "despues", "antes", "pasado", "pasada", "pasados", "pasadas", "tras", "partir", "desde", "hasta",
                            "durante", "los", "las", "estos", "estas", "ya", "mas", "bien", "okey", "perfecto", "genial", "claro"}


def _puts_time_forward(clause: str) -> bool:
    """The other time `clause` speaks of is put forward for the visit - "la semana que viene", "mejor después de Reyes", "pasado Reyes
    me viene mejor" - not said of something else: "que en Navidad viene la familia", "así lo estreno en Año Nuevo", "antes de irme de
    vacaciones"."""
    words = re.findall(r"[a-z]+|\d+", _TIME_RE.sub(" ", _without_hours(clause)))
    return all(w in _TIME_FILLERS for w in words) or bool(_PUTS_FORWARD_RE.search(clause))


def read(text: str, said_at: Optional[float] = None) -> Reading:
    """What `text` (said at `said_at`, now if None) says of the visit, clause by clause."""
    said_on = datetime.fromtimestamp(time.time() if said_at is None else said_at, _MADRID).date()
    kept, booked, denies, moves, hour_denied, spans, earliest, latest = [], False, False, False, False, [], "", ""
    for sentence, asks in _sentences(text):
        for clause in _CLAUSE_RE.split(" ".join(_AMOUNT_RE.sub(" ", plain(sentence)).split())):
            clause = _or_else_cut(clause, said_on, asks).strip()
            tail = _AND_DEFERS_RE.search(clause)
            head = clause[:tail.start()] if tail else ""
            if tail and _days(said_on, head) and not _DEFERS_RE.search(head) and (
                    _SURE_RE.search(head) or _BOOKED_RE.search(head) or _COMING_RE.search(head) or _FOR_SURE_RE.search(head)):
                clause = head.strip()  # "Nos vemos el jueves y le confirmo la hora": the day stands, only the hour is put off
            bare = _PASSES_RE.sub(" ", clause)  # without what's passed on: "Mañana le pasaremos el presupuesto" isn't coming over
            move, keep = _MOVES_RE.search(clause), False
            to = _NEW_DAY_RE.search(clause, move.end()) if move else None
            if move:  # the day or the hour it moves to, if it names one: "al jueves 24", "a las 12"
                new = clause[to.start():] if to else ""
                if _days(said_on, new) or _hour(new):
                    moves = True
                    kept.append(new)
                else:
                    denies = True
            elif _CLAUSE_DENIES_RE.search(clause) and not (asks and not _NO_GO_RE.search(clause) and not _days(said_on, clause)
                                                           and not _hour(clause)):  # not "¿No hace falta que esté en casa?"
                if _hour(clause) and not _days(said_on, clause) and not _CANCELS_RE.search(clause):
                    hour_denied = True  # "A las 10 no puedo", "A las 11 no podemos": that hour, not the day
                else:
                    denies = True
            elif _RANGE_RE.search(clause) and not _goodbye(clause):
                spans += _range_spans(clause, said_on)  # "a partir del lunes" - not "Perfecto, hasta el jueves", "¡Hasta mañana!"
            elif _BOOKED_RE.search(clause):
                booked = keep = True
            elif _DEFERS_RE.search(_GOES_TO_SEE_RE.sub(" ", clause)):
                pass  # "Dame un momento y le confirmo", "Le confirmo si pasaremos el jueves"
            elif _SURE_RE.search(bare):
                booked = keep = True
            elif not _ELSE_RE.search(clause) or _COMING_RE.search(bare):
                keep = True
            if keep:
                kept.append(clause)
                low, high = _bounds(clause)
                earliest, latest = earliest or low, latest or high
                # "Sí, pero la semana que viene", "Vale, pero después de Reyes" - not "Feliz Navidad", "que en Navidad viene la familia"
                if not _days(said_on, clause) and _puts_time_forward(clause):
                    spans += _spans(_WISH_RE.sub(" ", clause), said_on)
    said = ", ".join(kept)  # apart, as said: "¿Cómo está?, mañana..." isn't "esta mañana"
    days, hour = _days(said_on, said), _hour(said)
    return Reading(day=days[0] if len(days) == 1 else None, hour=hour, denies=denies, when=bool(days or hour),
                   booked=(booked or moves) and "?" not in (text or ""),  # "Le cambio la cita al jueves 24": staff's word
                   about_visit=bool(hour) or booked or moves or bool(_ABOUT_VISIT_RE.search(_PASSES_RE.sub(" ", said))),
                   day_said=len(days) == 1, several=len(days) > 1, moves=moves, hour_denied=hour_denied, elsewhen=spans,
                   proposes=bool(hour) and next((_puts_forward(clause) for clause in kept if _hour(clause) == hour), False),
                   earliest=earliest, latest=latest)


def read_day(text: str, said_at: Optional[float] = None) -> Optional[Day]:
    """The one day `text` gives (said at `said_at`, now if None) and its hour - None for none, or for several."""
    reading = read(text, said_at)
    return Day(reading.day, reading.hour) if reading.day else None


def label(day: str, hour: str = "", today: Optional[date] = None) -> str:
    """"el martes 23 de diciembre a las 10:00" - with the year when it isn't this one's."""
    when = date.fromisoformat(day)
    today = today or datetime.now(_MADRID).date()
    year = "" if when.year == today.year else f" de {when.year}"
    said = f"el {_WEEKDAY_NAMES[when.weekday()]} {when.day} de {_MONTHS[when.month - 1]}{year}"
    if re.fullmatch(r"\d{2}:\d{2}", hour or ""):
        return f"{said} a las {hour}"
    return f"{said} {hour}".strip()


# ---- what staff and the customer say -------------------------------------------------------------------------------

# "mejor el jueves", "no puedo ese día", "¿podría ser otro día?": not a yes to the day offered
_OTHER_DAY_RE = re.compile(r"\b(?:no\s+(?:puedo|podemos|me\s+viene|nos\s+viene|me\s+va|nos\s+va|estoy|estamos)|mejor\s+(?:el|otro|la|a|por)|otro\s+dia|"
                           r"cambiar|imposible|no\s+me\s+cuadra|no\s+nos\s+cuadra)\b")
_OPENING = r"(?:(?:hola|buen[oa]s?|dias|tardes|noches|pues|ah|bueno|gracias|muchas gracias)\W+)*"
_YES_RE = re.compile(rf"^\W*{_OPENING}{_YES}\b")
# a yes and nothing else: "Oki", "Sí, sin problema", "Buenas tardes, sii", "Perfecto, gracias", "Perfecto, hasta mañana"
_ONLY_YES_RE = re.compile(rf"\W*(?:(?:{_YES}|entonces|pues|gracias|muchas gracias|hola|buen[oa]s?|dias|tardes|noches|un saludo|saludos|"
                          r"hasta (?:manana|luego|pronto|entonces)|nos vemos)\b\W*)+")
# a yes that settles it even after an answer that wasn't one: "Confirmado", "Nos vemos el martes", "Allí estaré", "Les espero"
_CONFIRMS_RE = re.compile(r"\bconfirmad[oa]\b|\bnos vemos\b|\b(?:alli|aqui) (?:estare|estaremos)\b|\b(?:le|les|os|te) espero\b")
_ASKS_HOUR_RE = re.compile(r"\b(?:que|a que|sobre que|para que) hora\b|\bla hora\b|\bhorario\b")


# where a sentence ends - not the dot of "a las 9.30"
_SENTENCE_END_RE = re.compile(r"(?<!\d)\.|\.(?!\d)|[!…\n]")


# a question asking for another time: "¿Podríais venir un poco antes?", "¿Puede ser algo más tarde?", "¿Puede ser a otra hora?"
_OTHER_TIME_RE = re.compile(r"\b(?:un\s+poco|algo|mas)\s+(?:antes|despues|tarde|temprano|pronto)\b|\botr[oa]\s+(?:hora|dia|fecha|momento)\b")


def _yes_part(text: str) -> Optional[str]:
    """What `text` says before its question - "Sí, perfecto." of "Sí, perfecto. ¿Tengo que quitar los cojines?", "Sí perfecto" of "Sí
    perfecto ¿Tengo que quitar los cojines?" - all of it when there's no question. None when the question goes on from it ("Vale, ¿y
    cuánto sería?", "Perfecto. ¿Y si fuera por la tarde?"), or asks for another time ("Sí, perfecto. ¿Podríais venir un poco antes?"):
    that's no yes to the one offered."""
    text = text or ""
    asks = [at for at in (text.find("¿"), text.find("?")) if at >= 0]
    if not asks:
        return text
    opens = text[min(asks)] == "¿"
    head = text[:min(asks)]
    if not opens:  # "Ok, me parece bien. A qué hora?": the question from the sentence it's in - or the clause: "Vale perfecto, hay que
        # dejar el sofá libre?"
        ends = list(_SENTENCE_END_RE.finditer(head))
        head = head[:ends[-1].end()] if ends else head[:head.rfind(",") + 1]
    asked = " ".join(plain(text[len(head):]).split())
    head = head.rstrip(" \t")
    if not head or head[-1] in ":;" or re.match(r"y\b", asked) or _OTHER_DAY_RE.search(asked) or _OTHER_TIME_RE.search(asked):
        return None
    return head


def _asks_the_hour(text: str, part: Optional[str]) -> bool:
    """The question after staff's yes (`part`, of `text`) asks the hour, or offers one: "Claro. ¿A qué hora le viene bien?", "Sí. ¿Le
    viene bien a las 10?" - their yes to the day, its hour still to agree."""
    asked = " ".join(plain((text or "")[len(part):]).split()) if part is not None else ""
    return bool(asked) and (bool(_ASKS_HOUR_RE.search(asked)) or bool(_hour(asked)))


def _rules_out(spans: List[Span], day: date) -> bool:
    """A time of `spans` leaves `day` out: "la semana que viene" the jueves 24 - not "para Navidad"."""
    return any(not ((start is None or start <= day) and (end is None or day <= end)) for start, end in spans)


def _says_yes(text: str, reading: Reading, day: date) -> bool:
    """A yes to the day offered (`day`): "Ok", "Sí, perfecto", "Perfecto, el martes a las 10 entonces", "Me parece muy bien", "Ok, me
    parece bien. ¿A qué hora?", "Sí, perfecto. ¿Tengo que quitar los cojines?", "Perfecto, así lo tengo limpio para Navidad" - not
    "¿Y la entrega cuándo sería?", "Vale, ¿y cuánto sería?", "No puedo ese día, mejor el martes", "Vale, lo consulto y le digo", "Sí,
    pero la semana que viene" (`reading`, the message read)."""
    part = _yes_part(text)
    if part is None:
        if not _ASKS_HOUR_RE.search(" ".join(plain(text).split())):
            return False
        part = text  # "Vale, ¿a qué hora?"
    said = " ".join(plain(part).split())
    if reading.denies or _rules_out(reading.elsewhen, day):
        return False
    if _OTHER_DAY_RE.search(said) or _DENIES_RE.search(said) or _DEFERS_RE.search(said) or \
            _answered(part, budget.REJECTED, budget.POSTPONED):
        return False
    return budget.only_says_yes(part) or bool(_YES_RE.search(said))


def _answered(text: str, *answers: str) -> bool:
    """A clause of `text` reads as one of `answers` the way the quote's answer is read (app/budget.py) - "Vale, lo dejamos para más
    adelante": put off - one about something else aside: "Sí, perfecto. Más adelante les pediré presupuesto para el sillón"."""
    return any(budget.read_answer_locally(clause) in answers for sentence, _ in _sentences(text)
               for clause in _CLAUSE_RE.split(plain(sentence)) if clause.strip() and not _ELSE_THINGS_RE.search(clause))


_PARTS = {"por la mañana": (6, 14), "a primera hora": (6, 11), "a mediodía": (12, 15), "por la tarde": (14, 21), "por la noche": (20, 24)}


_EXACT_RE = re.compile(r"\d{2}:\d{2}")


def _within(exact: str, part: str) -> bool:
    """"10:00" is in "por la mañana"."""
    low, high = _PARTS.get(part, (None, None))
    return low is not None and bool(_EXACT_RE.fullmatch(exact)) and low <= int(exact[:2]) < high


def _other_hour(offered: str, said: str) -> bool:
    """`said` isn't the hour offered: "a las 11" to "a las 10" - not "a las 10" to "por la mañana", nor "por la mañana" to "a las
    10": one says when in the other."""
    if not said or not offered or said == offered:
        return False
    return not (_within(said, offered) or _within(offered, said))


def _finer(offered: str, said: str) -> str:
    """Of an hour offered and one said that agree, the one that says more: "a las 10" over "por la mañana", either way round."""
    if not said or _within(offered, said):
        return offered
    return said


def _turns_down(text: str, reading: Reading, day: date) -> bool:
    """"Mejor el jueves", "No puedo ese día", "No, gracias", "Sí, pero la semana que viene": the day offered (`day`) isn't the visit."""
    return (reading.denies or _rules_out(reading.elsewhen, day) or bool(_OTHER_DAY_RE.search(plain(text)))
            or _answered(text, budget.REJECTED))


def _offer(reading: Reading, text: str, at: float, by: str, before: Optional[dict] = None) -> dict:
    """The day offered - and `before`, the other side's offer it answers with another hour: turned down, that one stands again."""
    made = {"day": reading.day.isoformat(), "hour": reading.hour, "said": text.strip()[:300], "at": at, "by": by}
    if before:
        made["before"] = {key: value for key, value in before.items() if key != "before"}
    return made


def _standing(offer: Optional[dict], at: float) -> Optional[dict]:
    """The offer, while it stands for a yes (_OFFER_SECONDS)."""
    return offer if offer and at - offer["at"] < _OFFER_SECONDS else None


def _day_from_context(conversation, reading: Reading, offer: Optional[dict]) -> None:
    """An hour said with no day - "¿Y a las 11?", "¿Le va bien a las 12?", "Le cambio la cita a las 12" - is for the day being
    agreed (`offer`), or, moving the visit, the coming one's."""
    if reading.day is not None or reading.several or not reading.hour:
        return
    if offer is not None:
        reading.day = date.fromisoformat(offer["day"])
    elif reading.moves:
        visit = coming(conversation.phone)
        if visit is not None:
            reading.day = date.fromisoformat(visit["day"])


# coming over, picking up, cleaning: the verbs after "¿Cuándo quiere que...?" that make it ask the visit's day
_COMING_VERBS = r"(?:(?:le|les|te|os|lo|la|los|las|se\s+l[oa]s?)\s+)?(?:pas|vay|veng|recoj|entreg|limpi|lav|hag|realic|trat|acerqu|qued)\w*"
# asking which day suits, or speaking of the visit's day without one: "¿Qué día le viene bien?", "¿Cuándo podrían venir?", "¿Tienen
# hueco?", "Quería pedir cita", "¿Cuándo quiere que pasemos?", "¿Qué día le mando a los chicos?", "¿Cuándo le enviamos al técnico?" - not
# when it's needed by: "¿Para cuándo lo necesita?", "¿Para qué día lo quiere?", "¿Para cuándo quiere que esté lista?"
_SCHEDULING_RE = re.compile(
    r"(?<!para )\bque (?:dia|fecha)\b(?! (?:lo|la|los|las) (?:necesit|quier))|"
    r"\bcuando (?:le|les|te|os|me|nos) (?:viene|va|vendria|iria|cuadra|cuadraria|conviene|convendria)\b|"
    r"\bcuando (?:pod\w+|pued\w+) (?:venir|pasar\w*|ir|hacer\w*|limpiar\w*|recoger\w*|realizar\w*)\b|"
    rf"\b(?:hueco|huecos|disponib\w+|cita|visita|agenda)\b|\bcuando\s+(?:quier\w*|prefier\w*|desea\w*)\s+que\s+{_COMING_VERBS}|"
    r"\b(?:los|nuestros|unos|dos)\s+chicos\b|\b(?:al|el|los|nuestro|nuestros)\s+(?:tecnico|tecnicos|operario|operarios)\b")
# ... the visit named - its, even asking when to send or confirm: "¿Qué día le mando a los chicos?", "¿Para cuándo quiere la cita?"
_VISIT_WORDS_RE = re.compile(r"\b(?:hueco|huecos|disponib\w+|cita|visita|agenda)\b|\b(?:los|nuestros|unos|dos)\s+chicos\b|"
                             r"\b(?:al|el|los|nuestro|nuestros)\s+(?:tecnico|tecnicos|operario|operarios)\b")
# asking when it's needed by: "¿Para cuándo lo necesitaría?", "¿Para qué día lo quiere?", "¿Cuándo le hace falta?", "¿Para cuándo
# quiere que esté lista?"
_NEED_BY_RE = re.compile(r"\b(?:para\s+)?(?:cuando|que\s+(?:dia|fecha))\s+(?:(?:lo|la|los|las|le|les)\s+)?"
                         r"(?:necesit|quier(?!\w*\s+que\s+(?!(?:este|esten|tenga|tengan)\b))|precis|hace\s+falta)")
# asking when to do something else - call, write, send: "¿Cuándo quiere que le llamemos?", "¿A qué hora le podemos llamar?",
# "¿Cuándo le viene bien que le escribamos?"
_WHEN_ASKED_RE = re.compile(r"\b(?:cuando|que\s+(?:dia|fecha|hora))\b")
# ... the verb asked about, a few words on - not one joined on with "y", or said what for: "Dígame qué día le viene bien y le
# confirmo", "¿Qué día podéis venir para confirmárselo a mi marido?"
_FOR_ELSE_RE = re.compile(r"(?:\s+(?!(?:y|para)\b)\w+){0,5}?\s+(?:llam|escrib|mand|envi|contest|respond|avis|indiqu|confirm|habl)\w*")


def _asks_else(said: str) -> bool:
    """`said` (plain) asks when for something else than the visit - a call, a message: "¿Cuándo le viene bien que le llamemos?", "¿A
    qué hora le podemos llamar?" - or when it's needed by. Not "¿Qué día le viene bien? Cuando lo sepa me avisa": what's asked is the
    visit's day."""
    if _NEED_BY_RE.search(said):
        return True
    for sentence in re.findall(r"[^.?!\n]*\?", said):  # the questions
        asked = _WHEN_ASKED_RE.search(sentence)
        if asked and _FOR_ELSE_RE.match(sentence, asked.end()):
            return True
    return False


# coming over, said so: the answer to "¿Cuándo quiere que le llamemos?" that speaks of it is the visit's ("Mañana, si pueden venir")
_COMING_OVER_RE = re.compile(r"\b(?:cita|visita|limpieza|recogida|entrega|venir|veng\w+|vendr\w+|pas(?:ar|en|eis|amos|ais)\w*|recog\w+|"
                             r"entreg\w+|(?:limpi|lav)(?:ar|en|eis|emos|amos)\w*)\b")


def _reading(conversation, text: str, at: float, who: str) -> Reading:
    """The message of `who` (STAFF, CUSTOMER) read - a bare day ("Viernes 18") the visit's when the chat had just spoken of its day -
    noting that it speaks of it: a day or an hour for the visit, or which day suits. Not "Quiero limpiar mi sofá"; nor "¿Para cuándo
    lo necesita?", "¿Cuándo quiere que le llamemos?": the day or the hour in the other side's reply to them ("Para el viernes",
    "Mañana sobre las 10 o así") is for that, unless it speaks of coming over - their first reply: "Viernes a las 10" of staff's after
    the bot's "¿Para cuándo lo necesitaría?", or after the customer's answer to it, is the visit's."""
    reading, talked, other = read(text, at), conversation.visit_talk_at, conversation.else_talk_at
    said = _PASSES_RE.sub(" ", plain(text or ""))
    answers = (other is not None and other <= at and at - other < _TALK_SECONDS and (not talked or other > talked)
               and getattr(conversation, "else_talk_by", STAFF) != who)
    if answers:
        conversation.else_talk_at = None  # answered: what's said after it is the chat's again
    if answers and reading.when and not _COMING_OVER_RE.search(said):
        reading = Reading()  # "Mañana por la mañana" to "¿Cuándo quiere que le llamemos?": the call's
    elif reading.day is not None and not reading.about_visit and talked and at - talked < _TALK_SECONDS and (
            _only_a_day(text) or any(asks and _only_a_day(sentence) for sentence, asks in _sentences(text))):
        reading.about_visit = True  # "Viernes 18", "El jueves no puedo, ¿y el lunes?"
    if (reading.about_visit and reading.when) or _VISIT_WORDS_RE.search(said):  # "¿Para cuándo quiere la cita?": the visit's
        conversation.visit_talk_at = at
    elif _asks_else(said):  # "¿Cuándo le viene bien que le llamemos?": the call's
        need_by_asked(conversation, at, who)
    elif _SCHEDULING_RE.search(said):  # "¿Qué día le viene bien?"
        conversation.visit_talk_at = at
    return reading


def need_by_asked(conversation, at: Optional[float] = None, by: str = STAFF) -> None:
    """"¿Para cuándo lo necesitaría?" asked - by the bot (app/main.py), staff (`by` STAFF) or the customer (CUSTOMER) - or when to call
    or write them: the day or the hour the other side says in reply ("Para el viernes", "Mañana por la mañana") is for that, not the
    visit's - even if the chat had just asked when they could come."""
    conversation.visit_talk_at = None
    conversation.else_talk_at = time.time() if at is None else at
    conversation.else_talk_by = by


def on_staff(conversation, text: str, at: Optional[float] = None) -> Optional[dict]:
    """A message staff wrote them by hand, read by the rules: the visit it sets, if any (_staff_found)."""
    at = time.time() if at is None else at
    found = _staff_found(conversation, text, at)
    return _set(conversation.phone, *found, at) if found else None


def _staff_found(conversation, text: str, at: float) -> Optional[Tuple[Day, str]]:
    """A message staff wrote them by hand: the day it gives or proposes for the visit - booked, if they say so - or their yes to the
    day the customer asked for; an hour said alone is for the day being agreed ("¿Le va bien a las 12?"). The visit it sets, if any:
    its day, and what was said of it."""
    offer, reading = _standing(conversation.visit_offer, at), _reading(conversation, text, at, STAFF)
    _day_from_context(conversation, reading, offer)
    asked = Day(date.fromisoformat(offer["day"]), offer["hour"]) if offer and offer["by"] == CUSTOMER else None
    part = _yes_part(text)  # a yes of theirs before a question of its own: "Sí, sin problema. ¿Me pasa la dirección?"
    if _asks_the_hour(text, part):
        part = None  # "Sí. ¿Le viene bien a las 10?": an hour offered for their day - their yes to it makes it the visit
    if reading.day is not None and (reading.booked or (asked and reading.day == asked.day and part is not None
                                                       and _says_yes(text, reading, asked.day))):
        conversation.visit_offer = None  # "Agendado para el viernes"; "Sí, el viernes a las 10" to their "¿Podría ser el viernes?"
        return Day(reading.day, reading.hour or (asked.hour if asked and asked.day == reading.day else "")), text
    if reading.day is not None and reading.about_visit:
        # the day staff propose - or an hour for the day being agreed: "¿A las 10 le va bien?", "A las 11 no podemos, a las 10"
        conversation.visit_offer = _offer(reading, text, at, STAFF)
        return None
    if asked is None:
        return None
    # staff's word on the day the customer asked for: booked; a yes - and nothing else, or the hour (read from what it says of the
    # visit: "Sí, a las 10. Le mando la dirección del local") - as their answer to it
    first = not offer.get("answered")
    yes = part is not None and _says_yes(text, reading, asked.day) and (bool(_ONLY_YES_RE.fullmatch(" ".join(plain(part).split())))
                                                                        or bool(reading.hour))
    if reading.booked or (first and yes):  # "Vale, llegamos a las 9": the hour is staff's
        conversation.visit_offer = None
        return Day(asked.day, reading.hour or asked.hour), offer["said"]
    if reading.hour_denied and not reading.denies:
        # "A las 11 no podemos": the hour they asked for - the offer of staff's it answered stands again, or their day, its hour to agree
        conversation.visit_offer = offer.get("before") or {**offer, "hour": "", "answered": True}
        return None
    if _turns_down(text, reading, asked.day):
        conversation.visit_offer = None
    else:  # "Muy bien. Vamos a revisar disponibilidad y en un momento le indicamos": it stands, for their word that it's booked
        conversation.visit_offer = {**offer, "answered": True}
    return None


def on_customer(conversation, text: str, at: Optional[float] = None) -> Optional[dict]:
    """What the customer writes, read by the rules: the visit it sets, if any (_customer_found)."""
    at = time.time() if at is None else at
    found = _customer_found(conversation, text, at)
    return _set(conversation.phone, *found, at) if found else None


def _customer_found(conversation, text: str, at: float) -> Optional[Tuple[Day, str]]:
    """What the customer writes: their yes to the day staff offered, another hour for it, or the day they ask for. The visit it sets,
    if any: its day, and what was said of it."""
    if not (text or "").strip() or only_greets(text):
        return None  # "Hola" before the answer
    offer, reading = _standing(conversation.visit_offer, at), _reading(conversation, text, at, CUSTOMER)
    _day_from_context(conversation, reading, offer)
    # theirs for the visit when put forward - not "A las 12 tengo que salir", nor a bound ("Sí, desde las 9": below)
    hour = reading.hour if reading.proposes and reading.hour != reading.earliest else ""
    if offer and offer["by"] == STAFF:
        offered = Day(date.fromisoformat(offer["day"]), offer["hour"])
        same_day = reading.day is None or reading.day == offered.day
        if same_day and _EXACT_RE.fullmatch(offered.hour or ""):
            if reading.earliest > offered.hour:
                hour = reading.earliest  # "Sí, pero estoy en casa desde las 12" to "a las 10": 12, offered back
            elif reading.latest and reading.latest <= offered.hour and not hour:
                conversation.visit_offer = {**offer, "hour": "", "answered": True}  # "Estoy en casa hasta las 9": its hour to agree
                return None
        if same_day and _other_hour(offered.hour, hour):
            # "Sí, pero a las 11 mejor", "¿Y a las 11?", "A las 10 no puedo, mejor a las 11" to "el jueves a las 10": that hour, offered
            # back - staff's yes makes it the visit; their no ("A las 11 no podemos"), the hour they offered stands again
            conversation.visit_offer = _offer(Reading(day=offered.day, hour=hour), text, at, CUSTOMER, before=offer)
            return None
        # their first answer: a yes ("Ok", "Perfecto, el martes a las 10 entonces"); after one that wasn't: a yes that names the day or
        # the hour, or confirms it ("Confirmado", "Nos vemos")
        settles = _says_yes(text, reading, offered.day) and (not offer.get("answered") or (reading.day_said and reading.day == offered.day)
                                                             or bool(hour) or bool(_CONFIRMS_RE.search(plain(text))))
        if same_day and settles:
            conversation.visit_offer = None
            return Day(offered.day, _finer(offered.hour, hour)), offer["said"]
        if same_day and hour and not offered.hour:
            # "A las 10" to "¿A qué hora le viene bien el viernes?": the day offered at that hour - staff's yes makes it the visit
            conversation.visit_offer = _offer(Reading(day=offered.day, hour=hour), text, at, CUSTOMER, before=offer)
            return None
        if same_day and reading.hour_denied and not reading.denies:
            conversation.visit_offer = {**offer, "hour": "", "answered": True}  # "A las 10 no puedo": the day stands, its hour to agree
            return None
        if _turns_down(text, reading, offered.day) or (reading.day_said and reading.day != offered.day and reading.about_visit):
            conversation.visit_offer = None  # turned down, or another day asked for - below
        else:  # "¿Y la entrega cuándo sería?": it stands
            conversation.visit_offer = {**offer, "answered": True}
    if reading.day is not None and reading.about_visit and (reading.day_said or reading.moves or (offer and offer["by"] == CUSTOMER and hour)):
        # the day they ask for ("¿Podría ser el viernes?", "Mejor el jueves"), another hour for the coming visit ("¿Podríamos cambiar la
        # hora a las 12?"), or for the day they asked for ("Mejor a las 11")
        conversation.visit_offer = _offer(Reading(day=reading.day, hour=hour), text, at, CUSTOMER)
    return None


# ---- read by the AI ------------------------------------------------------------------------------------------------

def heard(channel, conversation, who: str, text: str, at: Optional[float] = None) -> None:
    """A message of staff's (`who` STAFF) or the customer's (CUSTOMER), said at `at`: the visit the chat has agreed with it. Read by
    the AI from the chat as it is then (_check) when it may be about the visit - it names a day or an hour, one was named in the last
    3 days, or they have a visit to come; by the rules when the AI can't be asked. The rules read it all the same: the offer they keep
    is what they go on from."""
    at = time.time() if at is None else at
    found = (_staff_found if who == STAFF else _customer_found)(conversation, text, at)
    if read(text, at).when:
        conversation.day_said_at = at
    talked = conversation.day_said_at is not None and at - conversation.day_said_at < _OFFER_SECONDS
    if ai_match.is_configured() and (text or "").strip() and not only_greets(text) and (found or talked or coming(conversation.phone)):
        background.run_alongside(_check(channel, conversation, found, at))
    elif found:
        _set(conversation.phone, *found, at)


async def _check(channel, conversation, found: Optional[Tuple[Day, str]], at: float) -> None:
    """The visit the chat has agreed, read by the AI after the message said at `at` - or the rules' (`found`) when the AI can't be
    asked, or the chat can't be read. One reading of their chat at a time: a later message's comes after it, and reads it too."""
    phone = conversation.phone
    async with _locks.setdefault(phone, asyncio.Lock()):
        try:
            reading = await _read_by_ai(channel, conversation)
        except ai_match.Unavailable as exc:
            logger.warning("the visit of %s read by the rules: the AI couldn't read their chat (%s)", phone, exc)
            if found:
                _set(phone, *found, at)
            return
        _apply(phone, reading, at)


async def _read_by_ai(channel, conversation) -> dict:
    """The AI's reading of the visit in their chat of the last _CHAT_DAYS: {"cita", "fecha", "hora", "dicho"}. Raises
    ai_match.Unavailable when it can't be asked, or the chat can't be read (the number is in Odoo, and Odoo doesn't answer)."""
    chat = await history.read(channel, conversation, {})
    if chat is None:
        raise ai_match.Unavailable("their chat isn't in reach")
    now = _now()
    turns = [turn for turn in chat.turns if turn.at >= now.timestamp() - _CHAT_DAYS * 86400]
    noted = coming(conversation.phone)
    return await ai_match.ai_read_visit(history.transcript(turns, _dated), f"{_dated(now.timestamp())}, {now:%H:%M}",
                                        _calendar(now.date()), _noted(noted) if noted else "")


def _dated(at: float) -> str:
    """"martes 2026-12-22": the day of `at` as the AI's calendar writes it, for "el viernes" said that day to be counted from it."""
    day = datetime.fromtimestamp(at, _MADRID).date()
    return f"{_WEEKDAY_NAMES[day.weekday()]} {day.isoformat()}"


def _apply(phone: str, reading: dict, at: float) -> Optional[dict]:
    """The AI's reading kept: the visit agreed set - the one to come moved there -, or the one to come removed when it's called off.
    "ninguna" (the chat doesn't say), or a reading that isn't one, changes nothing. The visit it sets, if any."""
    noted, said = coming(phone), reading.get("dicho") if isinstance(reading.get("dicho"), str) else ""
    if reading.get("cita") == "acordada":
        day, hour = _ai_day(reading.get("fecha")), _ai_hour(reading.get("hora"))
        if day is None or (noted and noted["day"] == day.isoformat() and (not hour or noted["hour"] == hour)):
            return None  # not a day to keep, or as it's noted
        logger.info("the visit of %s, read by the AI: %s", phone, label(day.isoformat(), hour))
        return _set(phone, Day(day, hour), said or "(leído por la IA en la conversación)", at)
    if reading.get("cita") == "anulada" and noted:
        logger.info("the visit of %s called off, read by the AI: %s", phone, label(noted["day"], noted["hour"]))
        store.remove_visit(noted["id"])
    return None


def _ai_day(value) -> Optional[date]:
    """The AI's "fecha": a day to come, not further off than _AHEAD_DAYS - None for anything else."""
    said = value.strip() if isinstance(value, str) else ""
    try:
        day = date.fromisoformat(said) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", said) else None
    except ValueError:
        return None
    return day if day and _today() <= day <= _today() + timedelta(days=_AHEAD_DAYS) else None


def _ai_hour(value) -> str:
    """The AI's "hora": "10:00", or the part of the day agreed ("por la tarde") - "" for none, or anything else."""
    said = " ".join(value.split()).lower() if isinstance(value, str) else ""
    clock = re.fullmatch(r"(\d{1,2})[:.](\d{2})", said)
    if clock:
        return f"{int(clock.group(1)):02d}:{clock.group(2)}" if int(clock.group(1)) <= 23 and int(clock.group(2)) <= 59 else ""
    return said if said in _PARTS else ""


def _calendar(today: date) -> str:
    """The weeks around `today`, one a line ("lunes 2026-12-21, martes 2026-12-22, ..."): for the AI to tell which day "el jueves" or
    "el 30" was, from when it was said."""
    monday = today - timedelta(days=today.weekday() + 14)
    weeks = ([monday + timedelta(days=7 * week + day) for day in range(7)] for week in range(11))
    return "\n".join(", ".join(f"{_WEEKDAY_NAMES[day.weekday()]} {day.isoformat()}" for day in days) for days in weeks)


def _noted(visit: dict) -> str:
    """The visit to come, for the AI: "el jueves 24 de diciembre a las 10:00 (2026-12-24), apuntada por nosotros el 22 de diciembre a
    las 18:05"."""
    by = "por nosotros" if visit.get("by") == PANEL else "de la conversación"
    return (f"{label(visit['day'], visit.get('hour', ''))} ({visit['day']}), apuntada {by} el {spain_day(visit['at'])} a las "
            f"{datetime.fromtimestamp(visit['at'], _MADRID):%H:%M}")


# ---- the visits ----------------------------------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(_MADRID)


def _today() -> date:
    return _now().date()


def _set(phone: str, day: Day, said: str, at: float, by: str = CHAT) -> dict:
    """The visit on `day`: the one still to come moved there, if they have one - else a new one."""
    coming = next((v for v in store.visits_of(phone) if v["day"] >= _today().isoformat()), None)
    if coming is not None:
        same_day = coming["day"] == day.day.isoformat()
        hour = day.hour or (coming["hour"] if same_day else "")  # "Ok" to the day it has: its hour stays
        moved = not same_day or coming["hour"] != hour
        visit = {**coming, "day": day.day.isoformat(), "hour": hour, "said": said.strip()[:300], "by": by, "at": at}
        if moved:  # the reminder of the day before is the new day's
            visit["sent"] = {k: v for k, v in coming["sent"].items() if k != "visit"}
    else:
        visit = {"id": uuid.uuid4().hex[:12], "phone": phone, "day": day.day.isoformat(), "hour": day.hour, "said": said.strip()[:300],
                 "by": by, "at": at, "sent": {}, "off": {}}
    store.save_visit(visit)
    return visit


def set_by_panel(phone: str, day: date, hour: str = "", visit_id: Optional[str] = None) -> dict:
    """A visit set or corrected in the admin panel."""
    if visit_id:
        visit = next((v for v in store.visits_of(phone) if v["id"] == visit_id), None)
        if visit is not None:
            moved = visit["day"] != day.isoformat() or visit["hour"] != hour
            visit.update(day=day.isoformat(), hour=hour, by=PANEL, at=time.time())
            if moved:
                visit["sent"] = {k: v for k, v in visit["sent"].items() if k != "visit"}
            store.save_visit(visit)
            return visit
    return _set(phone, Day(day, hour), "(panel)", time.time(), by=PANEL)


def remove(visit_id: str) -> None:
    store.remove_visit(visit_id)


def coming(phone: str) -> Optional[dict]:
    """Their visit still to come, if any."""
    return next((v for v in store.visits_of(phone) if v["day"] >= _today().isoformat()), None)
