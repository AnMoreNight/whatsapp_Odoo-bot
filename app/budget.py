"""After the request reaches staff: the price they send, and what the customer says next.

Staff give the price by hand from the WhatsApp Business App; with Coexistence, WhatsApp
sends the bot a copy of each message they send (app/main.py _handle_agent_echo). So staff
need no command: a message of theirs that gives the customer the price of what they asked
for ("Serían 120 €", "El sofá 80 € y la alfombra 40 €") is read, and the request records
it - status "price_sent", the amount and their words - and Odoo gets it
(app/odoo_sync.py).

What the customer writes about their last request after that - also days later, once
the request has closed ("muchos clientes cuando reciben el precio no te dicen que sí al
inicio, sino que te contactan un par de días después para pedirte fecha") - is read in
one go (read_follow_up): their answer to the price (accepted / postponed / rejected -
"Sí, adelante", "Ok", "Lo pienso", "No, es muy caro"), when they need it, and whether
they're asking for a date ("Quisiera confirmar la fecha de la limpieza", "¿Qué día
pueden venir?"). Either is the date step: the bot asks "¿Para cuándo lo necesitaría?"
(unless the when is known) and the date is staff's to give - "me debe de avisar a mí
para que yo le diga fecha": staff are told right away (app/staff.py), and again with the
when once the customer says it. A date request is answered "Vamos a revisar
disponibilidad y en un momento le indicamos."

The AI reads it all (app/ai_match.py) - it reads the price staff wrote, it never sets
one; without it (no key, no credit) the local rules below read the plain cases."""

import re
import time
from dataclasses import dataclass
from typing import Dict, Optional

from app import ai_match, services
from app.faq import is_acknowledgement, thanks_in
from app.intake import lines, mentions_time, month_to_come, only_when, plain, when_with, without_questions
from app.panel_store import phrase

# the statuses (app/quote.py STATUSES) in which a price from staff is read: before they've
# sent one, and while the customer hasn't agreed to it - a new or lowered price replaces it.
# Once accepted, staff's messages (the appointment) aren't read for prices.
_PRICE_OPEN = ("pending_price_review", "price_sent", "postponed", "rejected")
# ... in which the customer's message can be their answer to it
_AWAITING_ANSWER = ("price_sent", "postponed")

ACCEPTED, POSTPONED, REJECTED = "accepted", "postponed", "rejected"
_DECISIONS = {"acepta": ACCEPTED, "lo_pensara": POSTPONED, "rechaza": REJECTED}

# what the bot says (without "equipo": what we'll do, not who does it)
WHEN_QUESTION = phrase("when_question", "¿Para cuándo lo necesitaría?", "Cuando acepta el precio", "Para cuándo lo necesita",
                       "Cuando dice que sí al precio")  # the client's words, asked once they want it done
ASK_WHEN = lines("Muy bien.", WHEN_QUESTION)  # a yes, no when said yet - the question on its own line
# the date step - the client's words: "Tendría que decir algo como: Vamos a revisar
# disponibilidad y en un momento le indicamos" (2026-11-24)
CHECKING_AVAILABILITY = phrase("checking_availability", "Vamos a revisar disponibilidad y en un momento le indicamos.",
                               "Cuando acepta el precio", "Pide fecha", "Cuando pide fecha o cita: la fecha la dan ustedes")
WHEN_NOTED = "Muy bien, lo tendremos en cuenta."  # their when, once we've said we're checking
# to a "lo pienso" and to a no: to the price, to its follow-up (app/followups.py), to the next day's reminder, half-way through the
# request (app/main.py _give_up). The no in the client's words (2026-12-26), on "Entendido, muchas gracias por consultarnos." to
# "de momento no me interesa" after the follow-up: "Buenos días / Entendido. Muchas gracias por su respuesta". In the panel with the
# goodbyes (app/aftercare.py _GOODBYE): it's the last thing said to them
REPLIES = {
    POSTPONED: "De acuerdo, quedamos a la espera.",
    REJECTED: phrase("said_no", "Entendido. Muchas gracias por su respuesta.", "Despedida", "Dice que no",
                     "Al precio o a su seguimiento (\"De momento no me interesa\"), o deja la solicitud a medias",
                     before=("Entendido, muchas gracias por consultarnos.",)),
}
BOT, STAFF = "bot", "staff"  # who asked "¿Para cuándo...?" (request["when_asked"]["by"])


def may_give_price(text: str) -> bool:
    """Cheap check before asking the AI: a price has a number or says euros."""
    return bool(re.search(r"\d|€|\beuro", text, re.IGNORECASE))


def reads_price(request: dict) -> bool:
    return request.get("status") in _PRICE_OPEN


def awaits_answer(request: dict) -> bool:
    return request.get("status") in _AWAITING_ANSWER


def awaits_when(request: dict) -> bool:
    """"¿Para cuándo...?" asked (by us or staff), and not answered yet."""
    return bool(request.get("when_asked")) and not request.get("when_needed")


def mark_when_asked(request: dict, by: str, at: Optional[float] = None) -> None:
    request["when_asked"] = {"by": by, "at": time.time() if at is None else at}


# staff asking it themselves: "¿Para cuándo lo necesita?", "¿Qué día le viene bien?"
_ASKS_WHEN_RE = re.compile(r"\b(para cuando|cuando (lo|la|los|las) (necesita|quiere)|cuando le (viene|va) bien|"
                           r"que dia (le|les) (viene|va)|que dia (prefiere|quiere))\b")


def asks_when(text: str) -> bool:
    return bool(_ASKS_WHEN_RE.search(plain(text)))


# staff giving or proposing the day themselves: "Le esperamos el martes a las 10", "¿Le viene
# bien el jueves por la mañana?", "Le confirmo mañana el día" - "Buenos días" isn't a day
_STAFF_DATE_RE = re.compile(
    r"\b(hoy|manana|lunes|martes|miercoles|jueves|viernes|sabado|domingo|semana que viene|proxima semana|"
    r"esta semana|a las \d{1,2}|(?:[0-2]?\d|3[01])[/-](?:0?[1-9]|1[0-2])|el (dia )?\d{1,2}(?!\s*%)|enero|febrero|"
    r"marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre|(ese|este) dia|esa (fecha|hora)|"
    r"(la|su|esa|esta) cita)\b")  # "¿Le guardamos la cita?"
_SALUTATION_RE = re.compile(r"\b(buenos dias|buen dia|buenas tardes|buenas noches)\b")


def staff_talks_date(text: str) -> bool:
    """Staff's message gives, proposes or asks the day of the cleaning: the date is in
    their hands from then on (staff_moved_on)."""
    said = _AMOUNT_RE.sub(" ", text)  # "las sillas a 10/12 €" is a price, not the 10th of December
    return asks_when(text) or bool(_STAFF_DATE_RE.search(_SALUTATION_RE.sub(" ", plain(said))))


def mark_date_by_staff(request: dict, text: str, at: Optional[float] = None) -> None:
    request["date_by_staff"] = {"at": time.time() if at is None else at, "text": text.strip()[:300]}


_WHEN_STANDS_SECONDS = 7 * 86400


def record_when(request: dict, when: str, text: str, created_at: float) -> None:
    """When they need it (`when`, said in `text`). It goes with what they'd said before (when_with) while that stands
    and staff haven't spoken of the day since: what they say then answers staff."""
    said_at = request.get("when_at") or created_at
    stands = _when_stands(request, created_at) and (request.get("date_by_staff") or {}).get("at", 0) <= said_at
    request["when_needed"] = when_with(request["when_needed"] if stands else None, when, text)
    request["when_at"], request["updated_at"] = time.time(), time.strftime("%Y-%m-%d %H:%M:%S")


def _when_stands(request: dict, created_at: float) -> bool:
    when, said_at = request.get("when_needed"), request.get("when_at") or created_at
    return bool(when) and (time.time() - said_at <= _WHEN_STANDS_SECONDS or month_to_come(when, said_at))


def forget_old_when(request: dict, created_at: float) -> None:
    """They come back to it after a week or more: "mañana" or "el viernes" was another one - asked again. "Para finales de enero", said
    in December, isn't."""
    if request.get("when_needed") and not _when_stands(request, created_at):
        forget_when(request)


def forget_when(request: dict) -> None:
    request["when_needed"] = request["when_asked"] = None


def price_given(request: dict) -> bool:
    """Staff have sent this request's price (whatever the customer said to it)."""
    return request.get("status") in ("price_sent", ACCEPTED, POSTPONED, REJECTED)


# "¿Cuánto era?", "¿Qué precio me dijisteis?" - not "¿Me puedes enviar el presupuesto?" nor "¿Cuánto tarda?"
_ASKS_AMOUNT_RE = re.compile(r"\bcuanto (?:era|es|seria|fue|me|nos|le|cuesta|costaba|costaria|vale|valia|dijo|dijeron|dijiste)\b|"
                             r"\b(?:que|cual (?:es|era|fue)(?: el)?) (?:precio|importe|total)\b")


def asks_amount(text: str) -> bool:
    """They ask how much it was."""
    return bool(_ASKS_AMOUNT_RE.search(plain(text)))


def price_stands(request: dict) -> bool:
    """The price staff sent is recent enough to say it again: months later, it's theirs to confirm."""
    return price_given(request) and time.time() - (request["price"].get("approved_ts") or 0) < 30 * 86400


def is_recent(request: dict) -> bool:
    """Asked for, or priced, in the last month: what staff write of a price now may be its."""
    created = time.mktime(time.strptime(request["created_at"], "%Y-%m-%d %H:%M:%S")) if request.get("created_at") else 0
    return time.time() - max(created, (request.get("price") or {}).get("approved_ts") or 0) < 30 * 86400


def price_label(request: dict) -> str:
    """"120 €", "120-150 €", or "" when the message gave no total."""
    price = request.get("price") or {}
    amount, up_to = price.get("approved"), price.get("approved_max")
    if amount is None:
        return ""
    return f"{amount:g}-{up_to:g} €" if up_to is not None else f"{amount:g} €"


def asks_something(text: str) -> bool:
    """A question in it - not a link's "?" ("...?igsh=")."""
    return "?" in re.sub(r"https?://\S+", " ", text or "")


def thanks_for_price(text: str, asked: bool = False) -> bool:
    """They thank us for the price staff sent, and that's all: "Vale, perfecto, gracias", "Ok, muchas gracias", "Gracias". It
    decides nothing - it isn't a yes, so "¿Para cuándo lo necesitaría?" isn't asked: the client (2026-12-24), "cuando nos dicen,
    vale perfecto gracias, no veo bien que pregunte para cuándo lo necesitaría". A bare "Vale" or "Ok" still is a yes
    (read_answer_locally). `asked`: what they answer asked them something ("¿Qué tal 110?", "¿Le parece bien?") - "Vale, gracias"
    may say yes to it: not this."""
    return not asked and is_acknowledgement(text) and thanks_in(text)


def thanked(request: dict) -> bool:
    """We've answered their thanks for the price they have now (aftercare.THANKS_FOR_PRICE): once for each price."""
    return (request.get("thanked_at") or 0) >= ((request.get("price") or {}).get("approved_ts") or 0) > 0


def mark_thanked(request: dict) -> None:
    request["thanked_at"] = time.time()


# ---- staff's price ---------------------------------------------------------------------

async def read_price(text: str, request: dict) -> Optional[Dict]:
    """{"amount", "amount_max"} when staff's message gives the customer the price (amount
    None when it gives one but no total can be told - a price per m²), else None. A
    message pricing another item of the same request after a first one ("El sofá serían
    90 €", then "Y la alfombra 40 €") gives the total of both."""
    before = request.get("price") or {}
    earlier = before.get("message") if request.get("status") == "price_sent" else None
    if ai_match.is_configured():
        try:
            read = await ai_match.ai_read_staff_price(text, _items(request), earlier)
        except ai_match.Unavailable:
            read = None
        else:
            if not read or read.get("presupuesto") is not True:
                return None
            amount, up_to = _number(read.get("precio")), _number(read.get("precio_max"))
            if amount is None or (up_to is not None and up_to <= amount):
                up_to = None
            return {"amount": amount, "amount_max": up_to}
    price = read_price_locally(text)
    if price and price.get("amount") is not None and earlier and before.get("approved") is not None \
            and plain(text).startswith(("y ", "mas ", "ademas")):  # "Y la alfombra 40 €": added to the earlier price
        price = {"amount": before["approved"] + price["amount"], "amount_max": None}
    return price


def _items(request: dict) -> str:
    return "; ".join(f"{b['label']} ({b['summary']})" if b.get("summary") else b["label"]
                     for b in request.get("services", [])) or "(sin detalles)"


def _number(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 100000 else None


_NUM = r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_CURRENCY = r"(?:€|euros?\b|eur\b)"
# "120 €", "120,50 euros", "120/150 €", "entre 120 y 150 €", "€120"
_AMOUNT_RE = re.compile(rf"(?:({_NUM})\s*(?:(?:-|/|a|y)\s*({_NUM})\s*)?{_CURRENCY}|€\s*({_NUM}))", re.IGNORECASE)


def _to_float(number: str) -> float:
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", number):
        number = number.replace(".", "")  # 1.200 -> 1200
    return float(number.replace(",", "."))


# a bare amount, the way staff write it in the chat: "¿Qué tal 110?", "Serían 90", "Se lo dejo en 80"
# - not a count ("3 plazas"), a time ("a las 10") or a day ("el jueves 10")
_BARE_AMOUNT_RE = re.compile(
    r"\b(?:que tal|serian|seria|son|sale|saldria|saldra|quedaria|queda|dejo|dejamos|precio(?: de| es| seria)?|"
    r"total(?: de| es| serian| seria)?|por|en)\s+(\d{2,5}(?:[.,]\d{1,2})?)(?![\d.,]*\s*(?:%|x\b|m\b|m2|metros?|cm|"
    r"plazas?|fotos?|min|minutos?|horas?|h\b|dias?|semanas?|personas?|unidades?|sillas?|colchon|alfombras?))")


def read_price_locally(text: str) -> Optional[Dict]:
    """The plain cases: one amount in euros ("Serían 120 €", "entre 120 y 150 €"), or the
    one after "total". Several without a total: a price, but no total told. Without the
    euro sign, a bare amount said as a price ("¿Qué tal 110?" - the client's own test
    chat, which went unanswered without the AI)."""
    found = []
    for match in _AMOUNT_RE.finditer(text):
        low = _to_float(match.group(1) or match.group(3))
        high = _to_float(match.group(2)) if match.group(2) else None
        found.append((match.start(), low, high if high and high > low else None))
    if not found:
        bare = {_to_float(m.group(1)) for m in _BARE_AMOUNT_RE.finditer(plain(text))}
        return {"amount": bare.pop(), "amount_max": None} if len(bare) == 1 else None
    total_at = plain(text).rfind("total")
    after_total = [f for f in found if total_at >= 0 and f[0] > total_at]
    if after_total:
        chosen = after_total[0]
    elif len({(low, high) for _, low, high in found}) == 1:
        chosen = found[0]
    elif "=" in text:
        chosen = found[-1]
    else:
        return {"amount": None, "amount_max": None}
    return {"amount": chosen[1], "amount_max": chosen[2]}


def record_price(request: dict, price: Dict, text: str, at: Optional[float] = None) -> None:
    """Staff sent the price: the request records it; a new one (lowered) replaces it. `at`: when they
    did, if it was before now (read back in the chat: app/history.py)."""
    now, at = time.strftime("%Y-%m-%d %H:%M:%S"), at or time.time()
    amount, suggested = price.get("amount"), request["price"].get("suggested")
    request["price"].update(
        approved=amount, approved_max=price.get("amount_max"), approved_ts=at,
        approved_at=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)),
        message=text.strip()[:1000],
        difference=round(amount - suggested, 2) if amount is not None and suggested is not None else None)
    request["status"] = "price_sent"
    request["customer_response"] = {"decision": None, "reason": None, "text": None, "at": None}
    request["updated_at"] = now


# ---- what the customer says next -------------------------------------------------------

@dataclass
class FollowUp:
    """What a customer's message says about their last request."""
    decision: Optional[str] = None  # accepted / postponed / rejected - only while the price awaits an answer
    reason: Optional[str] = None    # the reason they give for it
    when: Optional[str] = None      # when they need it, in their words
    wants_date: bool = False        # they ask for a date / an appointment / availability
    about_price: bool = False       # they comment on the price they were sent without deciding ("es muy caro",
                                    # "¿me lo dejan en 80?") - staff's to answer
    wants: bool = False             # they say they want it done ("Sí, quiero el servicio") - whatever the price's state
    earlier: bool = False           # it comes back to something talked about before (app/returning.py)
    thanks: bool = False            # they thank us for the price, and that's all (thanks_for_price)


def _situation(request: dict, when_asked: bool, in_chat: bool = False, staff_said: str = "") -> str:
    """Where the request stands, for the AI. `in_chat`: staff gave the price by hand in a way
    the bot didn't read (a voice note, a photo) - `staff_said`, the last thing they wrote."""
    status = request.get("status")
    said = request["price"].get("message") or price_label(request)
    if in_chat:
        lines = ["Le dimos el precio por el chat, pero no lo tenemos anotado."]
    else:
        lines = [{
            "price_sent": f"Le mandamos el precio: {said!r}.",
            "postponed": f"Le mandamos el precio: {said!r}. Dijo que lo pensaría.",
            ACCEPTED: "Ya aceptó el precio.",
            REJECTED: "Le mandamos el precio y dijo que no.",
        }.get(status, "Aún no le hemos mandado el precio.")]
    if request.get("date_by_staff"):
        lines.append(f"Después le escribimos: {request['date_by_staff']['text']!r}.")
    elif staff_said:
        lines.append(f"Lo último que le escribimos a mano: {staff_said!r}.")
    if when_asked:
        lines.append("Le preguntamos: ¿Para cuándo lo necesitaría?")
    return " ".join(lines)


async def read_follow_up(text: str, request: dict, when_asked: bool, just_asked: bool = False,
                         in_chat: bool = False, staff_said: str = "") -> FollowUp:
    """What the message says about the request: their answer to the price (only while it
    awaits one; a bare "ok" / "vale" / "sí" to it is a yes, and asking for a date is too),
    when they need it, whether they ask for a date, and whether they comment on the price
    without deciding. A thanks for the price and nothing more is `thanks`: "Vale, perfecto,
    gracias" read here, before the AI, which took it for a yes and asked when (thanks_for_price);
    in other words ("..., y feliz Navidad"), the AI's "agradece". All
    empty for anything else (a question, a thanks for something else) - the usual replies
    take it. `just_asked`: "¿Para cuándo lo necesitaría?" is the last thing we
    said - a short reply is its answer even without a day in it ("Me da igual").
    `in_chat`: the price was given by hand where the bot couldn't read it - it awaits their
    answer all the same, but only a yes said in words counts ("Vale, adelante"), not a bare
    "sí", which may answer something else staff asked. A no can change too: "al final sí,
    adelante" after turning it down is a yes - said in words, not a bare "vale" to our
    goodbye."""
    awaiting, priced = awaits_answer(request) or in_chat, price_given(request)
    asked = asks_something((request.get("price") or {}).get("message"))  # "¿Le parece bien?": their "Vale, gracias" says yes
    if awaiting and thanks_for_price(text, asked):
        return FollowUp(thanks=True)
    changing_mind = request.get("status") == REJECTED
    if ai_match.is_configured():
        try:
            read = await ai_match.ai_read_follow_up(text, _situation(request, when_asked, in_chat, staff_said))
        except ai_match.Unavailable:
            read = None
        else:
            read = read or {}
            if (awaiting and read.get("decision") == "agradece" and not asked and not asks_something(text)
                    and read.get("pide_fecha") is not True and not _said(read.get("cuando"), 120)):
                return FollowUp(thanks=True)  # the same thanks in other words: "Vale, perfecto, gracias y feliz Navidad"
            wants = read.get("decision") == "acepta"
            decision = _DECISIONS.get(read.get("decision")) if awaiting else None
            if (in_chat or changing_mind) and wants and is_acknowledgement(text):
                decision = None  # a bare "sí" / "vale" - not a yes to a price we didn't see
            elif changing_mind and wants:
                decision = ACCEPTED
            return FollowUp(decision, _said(read.get("motivo"), 200) if decision else None,
                            _said(read.get("cuando"), 120), read.get("pide_fecha") is True,
                            priced and not decision and read.get("sobre_precio") is True,
                            wants and not is_acknowledgement(text), read.get("ya_hablado") is True)
    said = plain(text)
    wants_date = bool(_DATE_RE.search(said))
    explicit = _yes_in_words(said)  # a yes said in words, not a bare "ok"
    decision = read_answer_locally(text) if awaiting else None
    if (in_chat or changing_mind) and not explicit and decision == ACCEPTED and not wants_date:
        decision = None
    elif changing_mind and explicit:
        decision = ACCEPTED
    if when_asked or wants_date or decision == ACCEPTED:  # the day they want, if they name one
        when = read_when_locally(text, just_asked and not wants_date)  # "Quisiera confirmar la fecha" names none
    else:
        when = text.strip()[:120] if only_when(text) else None
    about_price = priced and not decision and bool(_PRICEY_RE.search(said) or _HAGGLE_RE.search(said))
    return FollowUp(decision, None, when, wants_date, about_price, explicit, explicit or wants_date)


async def read_return(text: str, situation: str, staff_priced: bool = False) -> FollowUp:
    """For a customer with no request in the bot (app/returning.py): whether their message
    comes back to something they talked about with us before - to go ahead with it ("Sí,
    quiero el servicio", "Al final sí lo hacemos") or to ask for a date ("¿Cuándo podrían
    venir?") - as opposed to a first enquiry ("Quería información", "¿Hacen factura?").
    decision ACCEPTED when it does. `situation`: what we know of them, for the AI. Without
    the AI, a yes said in words or asking for a date; a bare "sí" / "vale" only as the
    answer to a price staff wrote them (`staff_priced`)."""
    if ai_match.is_configured():
        try:
            read = await ai_match.ai_read_follow_up(text, situation)
        except ai_match.Unavailable:
            read = None
        else:
            read = read or {}
            wants_date = read.get("pide_fecha") is True
            comes_back = (read.get("decision") == "acepta" or wants_date) and read.get("ya_hablado") is True
            return FollowUp(ACCEPTED if comes_back else None, None,
                            _said(read.get("cuando"), 120) if comes_back else None, wants_date and comes_back,
                            wants=comes_back, earlier=comes_back)
    said = plain(text)
    wants_date = bool(_DATE_RE.search(said))
    yes = read_answer_locally(text) == ACCEPTED
    comes_back = wants_date or _yes_in_words(said) or (yes and staff_priced)
    when = read_when_locally(text) if comes_back else None
    return FollowUp(ACCEPTED if comes_back else None, None, when, wants_date and comes_back,
                    wants=comes_back, earlier=comes_back)


def _said(value, limit: int) -> Optional[str]:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


_REJECT_RE = re.compile(r"\b(no me (interesa|compensa|convence)|no nos (interesa|compensa|convence)|"
                        r"lo (dejo|dejamos)(?= *([.,;!\n]|$)| (estar|asi|de momento|por ahora|por el momento|entonces|ya|gracias|porque|que|y)\b)|"
                        r"no hace falta que (me |nos |le |les )?(envi|mand|veng|hag)\w*|otra empresa|"
                        r"(dej|olvid)(elo|alo|adlo|enlo)(?= *([.,;!\n]|$)| (estar|entonces|ya|gracias)\b)|prefiero dejarlo|"  # "Ok, déjelo" - not "déjelo en 100"
                        r"(ya|finalmente|al final) ((lo|la|los|las) )?(he|hemos) (encontrado|hecho|limpiado|lavado|contratado)|(he|hemos) encontrado (a )?otr[oa]s?(?= *([.,;!\n]|$)| (empresa|persona|sitio|opcion|mas)\b)|"
                        r"ya no (lo |la |los |las )?(necesito|necesitamos|necesitaria|hace falta|me interesa|nos interesa)|"
                        r"no (quiero|queremos|queria|quisiera) (el|este|ese) servicio|no (lo|la) (quiero|queremos)|"
                        r"no (quiero|queremos) (hacerlo|hacerla|contratarlo|contratarla|que vengan)|"
                        r"no (lo |la )?(hare|haremos|realizare|realizaremos|contratare|contrataremos)|"
                        r"no (lo |la )?(voy|vamos) a (hacer|realizar|contratar)(lo|la)?)\b")
# "es caro" alone may be the start of a haggle - staff's to answer; with a "no", it's a no
_PRICEY_RE = re.compile(r"\b(caro|cara)\b")
_NO_RE = re.compile(r"\bno\b(?! (?:hay|tengo|tenemos|pasa|te|se) (?:ningun )?(?:problema|inconveniente|nada|preocup\w+))")  # "No hay problema" isn't one
_NOT_PRICEY_RE = re.compile(r"\bno (es|esta) (tan |muy )?car")
_POSTPONE_RE = re.compile(r"\b(lo (pienso|consulto|hablo|miro|valoro|estudio|reviso|(pens|consult|habl|mir|valor|estudi|revis)(amos|are|aremos)|"
                          r"vere|veremos)|pensarlo|"
                          r"lo (?:estoy|estamos|sigo|seguimos) (?:pensando|consultando|hablando|mirando|valorando|estudiando|revisando)|"
                          r"lo (voy|vamos) a (pensar|hablar|consultar|mirar|ver|valorar|revisar)|"
                          r"(le|te|les|os) (contacto|escribo)(?= *([.,;!\n]|$))|"  # "lo voy a revisar y os contacto" - not "Os contacto para..."
                          r"(le|te|les|os) (escribir|contactar)(e|emos)|"
                          r"le (doy|damos) una vuelta|lo (dejo|dejamos) para|lo tengo que (pensar|hablar|consultar|mirar|valorar)|"
                          r"(ya )?(le|te|les|os) (digo|dire|aviso|avisare|comento|confirmo(?! (para|que|el|la|mi)\b))( algo| mas adelante)?|"
                          r"mas adelante|ya (le|te) (digo|aviso|confirmo)|"
                          r"(le|te|les|os) (vuelvo|volvere|volvemos|volveremos) a (escribir|contactar|llamar)|"  # "Cualquier cosa le vuelvo a escribir"
                          r"cualquier cosa (ya )?(le|te|les|os) (escrib|contact|llam|avis|dig|dir)\w*|"
                          r"pendiente (de )?que (le|te|les|os) (confirm|dig|avis)\w+)\b")
# a yes said in words - also days later, coming back to it (the client, 2026-12-08: "a los dos o tres
# días te escriben para decirte que sí quieren el servicio"): "Sí, quiero el servicio", "Al final sí",
# "Ya me he decidido", "Queremos que vengan", "Me gustaría contratarlo" - not "No me parece bien"
_ACCEPT_RE = re.compile(r"(?<!\bno )(?<!\btampoco )\b(adelante|me interesa|nos interesa|lo hacemos|acepto|aceptamos|me parece bien|"
                        r"reservar|reservamos|reservelo|lo quiero(?! \w+[aei]r\b)|si,? por favor|"
                        r"(quiero|queremos|queria|queriamos|quisiera|quisieramos) (el|este|ese) servicio|"
                        r"(quiero|queremos|queria|queriamos|quisiera) (hacerlo|hacerla|contratarlo|contratarla|"
                        r"que (vengan|venga|vengais))|(lo|la) (quiero|queremos) hacer|(?<!no )lo haremos|lo vamos a hacer|vamos a hacerlo|"
                        r"contratar(lo|la|los)?(?! un(a|os|as)?\b)|contratamos|(me|nos) (he |hemos )?decidi(do)?|al final si|"
                        r"sigo queriendo|seguimos queriendo|sigo interesad[oa]|seguimos interesad[oa]s|"
                        r"si (que )?(estoy|estamos|estaria|estariamos) interesad[oa]s?)\b")
# a comment on the price that decides nothing: "¿hay descuento?", "¿me lo dejan en 80?"
_HAGGLE_RE = re.compile(r"\b(descuento|rebaja|rebajar|mas barato|dejar(lo|la)? en|lo dejan en|lo dejais en|"
                        r"me lo deja|nos lo deja|un poco menos)\b")
# a bare yes to the price: "Ok", "Vale", "Sí", "Perfecto", "De acuerdo" - with a thanks
# ("Vale, gracias") it's closing the chat, not a decision
_YES_WORDS = {"ok", "oke", "okei", "okis", "okey", "okay", "oki", "oks", "okok", "vale", "si", "sisi", "sip", "perfecto", "perfecta",
              "acuerdo", "genial", "estupendo", "fenomenal", "venga", "claro", "bien", "confirmado", "confirmada", "confirmo", "confirmamos"}
# "Hola, vale": a greeting with it is still a bare yes
_YES_FILLER = _YES_WORDS | {"de", "muy", "pues", "bueno", "entonces", "eso", "esta", "me", "parece", "ah",
                            "hola", "buenas", "buenos", "buen", "dia", "dias", "tardes", "noches"}
# asking for a date: "Quisiera confirmar la fecha", "¿Qué día pueden venir?", "¿Tienen hueco el jueves?",
# "¿Pueden venir mañana?", "¿Cuándo vendrían?", "¿Cuándo podría ser?", "¿Cuándo me lo podríais hacer?"
# - not "¿Me podrías pasar su contacto?", "¿Cuándo me podrían dar el precio?" nor "¿Cuándo pueden devolverme la alfombra?"
_IT = r"(?:(?:me |nos |os )?(?:lo|la|los|las|se) )?"
_DATE_RE = re.compile(r"\b(fecha|cita|disponibil\w+|hueco|que dia|"
                      r"(?<!me )(?<!nos )(pueden?|puedes|podeis|podria[ns]?|podriais) (venir|pasar|pasarse|pasaros|hacerlo|hacerla)|"
                      r"(pueden|podeis|podrian|podriais) ir|"
                      rf"cuando {_IT}(?:pueden?|puedes|podeis|podemos|podria[ns]?|podriais|podriamos|pudieran?)\b"
                      r"(?! (?:(?:me|nos|se|le|les|os) )?(?:dar|dec|env|mand|confirm|indic|inform|contest|respond|llam|cost|pagar|"
                      r"devolv|entreg|tra[ei]))|"
                      rf"cuando {_IT}(?:(?:vienen?|vienes|venis|vendr\w+)(?! (?:la|las|mi|mis|nuestras?) alfombras?)|pasan|pasarian?|pasariais|harian?|hariais|harias|"
                      r"recogen|recogeis|recogerian?|recogeriais)|"
                      r"cuando (?:seria|es posible)(?! (?:el|un|su) (?:presupuesto|precio|importe))|"
                      r"cuando (?:est(?:an|ais|as|arian?|ariais|arias)|t(?:ienen?|ienes|eneis|endrian?|endriais|endrias)) (?:disponibles?|tiempo|libre))\b")


def asks_for_date(text: str) -> bool:
    """"¿Cuándo podrían venir?", "Quería pedir cita", "¿Tienen hueco el jueves?"."""
    return bool(_DATE_RE.search(plain(text)))


def says_yes_in_words(text: str) -> bool:
    """In what they state: "¿Cómo lo hacemos?" asks."""
    return _yes_in_words(plain(without_questions(text)))


def _words(text: str) -> list:
    return [re.sub(r"(\w)\1+", r"\1", w) for w in re.findall(r"[a-z]+", plain(text))]  # "okk", "siii"


def only_says_yes(text: str) -> bool:
    """"Ok", "Vale, perfecto", "Confirmo" - and nothing else."""
    words = set(_words(text))
    return bool(words & _YES_WORDS) and words <= _YES_FILLER


def _yes_in_words(said: str) -> bool:
    """A yes said in words ("Sí, quiero el servicio", "Vale, adelante") - not a bare "ok", nor
    "no quiero el servicio"."""
    return bool(_ACCEPT_RE.search(said)) and not _REJECT_RE.search(said)


def read_answer_locally(text: str) -> Optional[str]:
    """Only what's said outright - "gracias" alone decides nothing, nor does "es un poco
    caro" without a no; a bare "ok" / "vale" / "sí" is a yes."""
    said = plain(text)
    pricey_no = _PRICEY_RE.search(said) and _NO_RE.search(said) and not _NOT_PRICEY_RE.search(said)
    if _REJECT_RE.search(said) or pricey_no:
        return REJECTED
    if _POSTPONE_RE.search(said):
        return POSTPONED
    if _ACCEPT_RE.search(said) or _DATE_RE.search(said) or only_says_yes(text):
        return ACCEPTED
    # "Genial, el sábado me viene bien", "Vale, para el lunes", "El jueves por la mañana, perfecto": a yes that says the day too
    words = _words(text)
    says_yes = bool(words) and not _NO_RE.search(said) and (  # "Vale, pero el sábado no puedo"
        words[0] in _YES_WORDS or words[:2] == ["de", "acuerdo"] or words[-1] in _YES_WORDS - {"si", "claro"})
    if says_yes and mentions_time(text) and len(set(words)) <= 12:
        return ACCEPTED
    return None


def read_when_locally(text: str, just_asked: bool = False) -> Optional[str]:
    """When they need it, from a reply about the date: a time and nothing else ("La semana
    que viene"), or a short reply that names one ("El viernes por la tarde mejor", "Cuando
    puedan, sin prisa", "¿Podría ser el martes?"). Right after we asked "¿Para cuándo lo
    necesitaría?" (`just_asked`), any short reply that isn't a question, a thanks or
    something to clean answers it too ("Me da igual", "Cuando ustedes digan") - unanswered,
    that was the client's complaint: "lo necesitaría dependiendo del precio y no ha
    contestado". Not "¿Ya tienen fecha?": "ya" and "cuando" alone name no time."""
    if only_when(text):
        return text.strip()[:120]
    if services.detect_services(text) or len(text.split()) > 12:
        return None
    if mentions_time(text):
        return text.strip()[:120]
    if just_asked and "?" not in text and not is_acknowledgement(text) and len(text.split()) <= 8:
        return text.strip()[:120]
    return None


def record_answer(request: dict, decision: str, reason: Optional[str], text: str) -> None:
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    request["status"] = decision
    request["customer_response"] = {"decision": decision, "reason": reason, "text": text.strip()[:500], "at": now}
    request["updated_at"] = now


def record_date_request(request: dict, text: str) -> None:
    """The date step: they want it done - accepted the price, or asked for a date."""
    previous = request.get("date_requested") or {}
    request["date_requested"] = {**previous, "at": time.time(), "text": text.strip()[:500]}


def should_tell_staff(request: dict, staff_wrote_at: Optional[float], came_back: bool = False) -> bool:
    """Staff are told that a customer wants a date - not again for a second "¿ya tienen
    fecha?" while they haven't written to them since, unless it brings the when the
    last notice didn't have (none, or another day), or the customer came back to it after
    the request had closed (`came_back`: days later, the first notice is old news)."""
    told = request.get("date_requested") or {}
    if not told.get("told_at") or (staff_wrote_at or 0) > told["told_at"]:
        return True
    if came_back and time.time() - told["told_at"] > 3600:
        return True
    when = request.get("when_needed")
    return bool(when) and told.get("told_when") not in (when, True)  # True: recorded before the day itself was kept


def staff_moved_on(request: dict) -> bool:
    """Staff gave, proposed or asked the day themselves ("Le esperamos el martes a las
    10", "¿Le viene bien el jueves?" - with the price or after it): the customer's "ok"
    answers them, not the price - no "¿Para cuándo...?" and no "give them a date" notice
    for it. Their other messages ("Un saludo", "/bot" on its own) don't: the "ok" is
    still the yes to the price ("¿Qué tal 110?" / "ok" - and nothing followed)."""
    return bool(request.get("date_by_staff"))


def mark_staff_told(request: dict) -> None:
    told = request.setdefault("date_requested", {})
    told.update(told_at=time.time(), told_when=request.get("when_needed"))


def checking_said(request: dict) -> bool:
    """We've told them "Vamos a revisar disponibilidad..." for this request already."""
    return bool((request.get("date_requested") or {}).get("checking_said"))


def mark_checking_said(request: dict) -> None:
    request.setdefault("date_requested", {})["checking_said"] = time.time()


def still_checking(request: dict, staff_wrote_at: Optional[float]) -> bool:
    """... and staff haven't written to them since: they're still waiting for the day."""
    return checking_said(request) and (staff_wrote_at or 0) <= (request["date_requested"]["checking_said"] or 0)
