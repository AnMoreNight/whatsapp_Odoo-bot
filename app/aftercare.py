"""What the bot says when there's nothing to collect - above all once the request is
with staff. Staff give the price and the appointment; until then the customer may
still write, and gets an answer like a receptionist's, not silence: their question
answered (the FAQ, app/main.py), a thanks or an "ok" with "¿Tiene alguna otra
pregunta?" - "otra": they've already been helped, it isn't a fresh "how can I help?";
once, a thanks after that gets a goodbye - a "no, gracias" to that with a goodbye, a
question about their price with "we'll confirm it shortly", and anything else - a detail,
when they're free - kept in mind:
staff see the whole chat in the WhatsApp Business App. The replies never mention a
team ("nuestro equipo...") - they say what we'll do, in the future tense."""

import re
import time
from typing import Optional, Tuple

from app import jobs
from app.conversation import Conversation
from app.faq import is_acknowledgement
from app.history import OCCASION_SECONDS
from app.intake import lines, part_of_day, plain, without_us
from app.panel_store import phrase

_AFTER, _GOODBYE = "Cuando la solicitud ya la tienen ustedes", "Despedida"

# asked once - the client (2026-12-15), on a customer who was asked again two minutes later, after "No, espero su
# presupuesto" and "En breve le confirmaremos el precio.": "ha preguntado dos veces si tiene alguna otra pregunta, creo que
# con una sola vez sería suficiente"
ANYTHING_ELSE = phrase("anything_else", "¿Tiene alguna otra pregunta?", _GOODBYE, "Si necesita algo más",
                       "Cuando da las gracias o dice \"ok\"; se pregunta una sola vez")
GO_AHEAD = phrase("go_ahead", "Sí, dígame.", "Otros mensajes", "Pregunta si puede preguntar algo",
                  "\"¿Le puedo hacer una pregunta?\"")  # no "claro" (client feedback, 2026-11-21)
TELL_US = phrase("tell_us", "Dígame.", "Otros mensajes", "Solo saluda, o ya se le preguntó si necesita algo más",
                 "También a quien vuelve días después y solo saluda")
# no "equipo" - what we'll do, not who does it (user feedback, 2026-11-22)
WITH_STAFF = phrase("with_staff", "En breve le confirmaremos el precio.", _AFTER, "Pregunta por su precio",
                    "Cuando aún no le han dado el precio")
# they ask for what staff already have to price, as if for the first time - on our other number, or with an advert's text (2026-12-17)
ALREADY_HAVE = phrase("already_have", "Ya tenemos su solicitud. En breve le daremos su presupuesto personalizado.", _AFTER,
                      "Vuelve a pedir lo mismo", "Desde el otro número, o con el texto de un anuncio")
PASSED_ON = phrase("passed_on", "De acuerdo, lo tendremos en cuenta.", _AFTER, "Añade algo para ustedes")
QUESTION_PASSED_ON = phrase("question_passed_on", "Lo consultaremos y en breve le responderemos.", _AFTER,
                            "Pregunta algo que solo ustedes saben")
PRICE_GIVEN = phrase("price_given", "El precio que le indicamos es de {price}.", _AFTER, "Pregunta cuánto era",
                     "{price}: el precio que le dieron")  # "¿Cuánto era?" once staff sent it
# a thanks for the price staff sent, and nothing more ("Vale, perfecto, gracias") - the client (2026-12-24): "no veo bien que pregunte
# para cuándo lo necesitaría, tendría que decir. Muy bien, muchas gracias, para cualquier duda nos indica." It offers help, as
# "¿Tiene alguna otra pregunta?" does (note_said)
THANKS_FOR_PRICE = phrase("thanks_for_price", "Muy bien, muchas gracias. Para cualquier duda nos indica.", _AFTER,
                          "Da las gracias por el precio", "\"Vale, perfecto, gracias\": no se le pregunta para cuándo lo necesita")
THANKS_PASSED_ON = phrase("thanks_passed_on", "¡Gracias! La tendremos en cuenta.", _AFTER, "Manda una foto o su ubicación",
                          "Cuando ya tienen ustedes la solicitud")  # a photo or location for staff
# what only the person dealing with them can answer - the price they were given, their appointment, their job
# (app/history.py). The client (2026-12-10): "le debería de decir, en breve un comercial se pone en contacto (o algo
# así)". The second, when they write again and nobody has written to them since
CONTACT = phrase("contact", "En breve un comercial se pondrá en contacto con usted.", _AFTER, "Le escribirá una persona",
                 "Lo que solo puede contestar quien le atiende: su cita, su precio, un trabajo ya hecho")
SORRY = phrase("sorry", "Disculpe la espera.", _AFTER, "Cuando se le contesta tarde", "Va delante de la respuesta")
CONTACT_AGAIN = f"{SORRY} {CONTACT}"
# they ask us to phone them - the client (2026-12-12): "cuando diga algo así de si podemos llamarlo, le tendría que
# contestar: buenos días, en breve un comercial le llamará"
CALL_SOON = phrase("call_soon", "En breve un comercial le llamará.", _AFTER, "Pide que le llamen")
CONFIRM_SOON = phrase("confirm_soon", "Muy bien. En breve se lo confirmaremos.", _AFTER, "Acepta el día que le proponen",
                      "O da la dirección que le pidieron")
ALSO_PASSED_ON = phrase("also_passed_on", "También lo consultaremos.", _AFTER, "Otra pregunta justo después")
FILE_PASSED_ON = phrase("file_passed_on", "¡Gracias! Lo tendremos en cuenta.", _AFTER, "Manda un archivo (PDF...)")

# conversation.last_courtesy
OFFERED, SAID_GOODBYE = "offered", "goodbye"

# by the part of the day (intake.part_of_day) - not by its greeting, which the panel may word as another's
_GOODBYES = {"morning": phrase("goodbye_morning", "Que tenga un buen día.", _GOODBYE, "Despedida por la mañana"),
             "afternoon": phrase("goodbye_afternoon", "Que tenga una buena tarde.", _GOODBYE, "Despedida por la tarde"),
             "night": phrase("goodbye_night", "Que pase una buena noche.", _GOODBYE, "Despedida por la noche")}

_THANKS = {"gracias"}
# "hasta luego", "un saludo", "gracias, buenas noches", "que tenga un buen día"
_BYE = {"adios", "luego", "pronto", "saludo", "saludos", "noches", "tenga", "tengas", "tengan"}
_YES = {"si", "sip", "claro"}
_NO = {"no", "nop", "nope", "nada", "ninguna", "ninguno", "todo"}  # "nada más", "eso es todo"
# what a bare sí or no is made of ("Sí, una cosa", "No, eso es todo, muchas gracias") -
# a word outside this makes it a message with content ("No, quería saber si hacen
# factura"), for the FAQ to answer, not a yes or no to our question
_FILLER = set("""
    si claro no nada mas ninguna ninguno eso es esto todo de momento por ahora ya esta
    gracias muchas muchisimas mil muy amable usted a le pues mire oiga bueno vale ok okey
    okay perfecto perfecta genial estupendo bien entendido acuerdo venga una cosa otra
    pregunta preguntas duda dudas tengo igualmente sip nop nope hola buenas buenos buen dia
    que tenga tengas tengan feliz vaya
    dias tardes noches hasta luego adios saludo saludos un
""".split())
# "Hola, una consulta", "Tengo una pregunta" - a question announced, not asked yet
_ASKING = {"pregunta", "preguntas", "consulta", "consultas", "duda", "dudas", "preguntar", "consultar"}
_ANNOUNCING = _FILLER | _ASKING | set("""
    hola buenas buenos buen dia dias tardes noches que tal queria quisiera hacer hacerle
    hacerles saber un rapida rapidita pequena
""".split())


# "No he tenido respuesta", "No me habéis enviado el presupuesto", "Sigo esperando", "Estoy a la espera de su respuesta" - not
# "Estoy a la espera de otros presupuestos"
_STILL_WAITING_RE = re.compile(
    r"\b(?:no (?:he|hemos) (?:tenido|recibido|obtenido) (?:ninguna |su |vuestra )?(?:respuesta|contestacion|noticias|nada|el presupuesto)|"
    r"no (?:me|nos) (?:han|habeis|has|ha) (?:contestado|respondido|enviado|mandado|pasado|dicho (?:nada|la|el|cuando))|"
    r"(?:aun|todavia) no (?:tengo|tenemos) (?:respuesta|noticias|nada)|(?:sigo|seguimos) (?:aun |todavia )?(?:esperando|a la espera)|"
    r"(?:estoy|estamos) (?:aun |todavia )?(?:esperando|a la espera|pendientes?) (?:de )?(?:(?:su|sus|vuestr[oa]s?|tu|la|el) )?"
    r"(?:respuesta|noticias|confirmacion|disponibilidad|presupuesto))\b")


def says_waiting(text: str) -> bool:
    """They tell us we haven't answered them."""
    return bool(_STILL_WAITING_RE.search(plain(text)))


# "No, espero su presupuesto", "Quedo a la espera": what they wait for they've asked us for already
_AWAITING_RE = re.compile(r"\b(?:(?:quedo|quedamos|estoy|estamos|sigo|seguimos) )?(?:espero|esperamos|esperando|a la espera|pendientes?)\b"
                          r"(?: del?)?(?: (?:su|sus|vuestr[oa]s?|tu|tus|el|la))?(?: (?:presupuesto|precio|respuesta|contestacion|noticias|"
                          r"confirmacion)\b)?")


def only_awaits(text: str) -> bool:
    """All they tell us is that they're waiting for it."""
    said = plain(text)
    rest = _AWAITING_RE.sub(" ", said)
    return rest != said and _words(rest) <= _FILLER


def _words(text: str) -> set:
    return {re.sub(r"(\w)\1+", r"\1", w) for w in re.findall(r"\w+", plain(text))}  # "noo", "siii" -> "no", "si"


def goodbye(words: frozenset = frozenset()) -> str:
    """"Que tenga un buen día." - or a good afternoon / night: the customer's own
    ("gracias, buenas noches"), else by Spain's clock."""
    said = {"dias": "morning", "dia": "morning", "tardes": "afternoon", "noches": "night"}
    return _GOODBYES[next((said[w] for w in ("noches", "tardes", "dias", "dia") if w in words), None) or part_of_day()]


def note_said(conversation: Conversation, body: str) -> None:
    """What we've just sent them asks if they've any other question, or says goodbye: when, as neither is for saying
    again after every thanks (courtesy)."""
    if ANYTHING_ELSE in body or THANKS_FOR_PRICE in body:
        conversation.offered_at = time.time()
    if any(bye in body for bye in _GOODBYES.values()):
        conversation.goodbye_at = time.time()


def announces_question(text: str) -> bool:
    """Only that they're about to ask us something - or whether it's us they're writing to."""
    words = _words(without_us(text))
    return words <= _ANNOUNCING and (bool(words & _ASKING) or ("?" in text and without_us(text) != text))


def go_ahead(hello: str = "") -> str:
    """The reply to "Una pregunta" / "Sí, una cosa": they're about to ask."""
    return lines(hello, TELL_US) if hello else GO_AHEAD  # the greeting on its own line


def after_greeting(conversation: Conversation) -> str:
    """What goes with our greeting to one who greets us again while staff have their request: whether they've any other
    question - once, "Dígame." from then on - or nothing, if that's the last thing we said."""
    if conversation.last_courtesy == OFFERED:
        return ""
    return ANYTHING_ELSE if conversation.offered_at is None else TELL_US


def answers_offer(conversation: Conversation, text: str) -> bool:
    """A bare sí or no right after "¿Tiene alguna otra pregunta?" - it answers that, not
    the price they were sent ("No, gracias" isn't turning the price down; "Sí" is about to
    ask something). A "vale" or "perfecto" isn't a sí or no to that question."""
    words = _words(text)
    return (conversation.last_courtesy == OFFERED and bool(words & (_YES | _NO)) and words <= _FILLER
            and "?" not in text)


def courtesy(conversation: Conversation, text: str) -> Optional[Tuple[str, str]]:
    """The reply to a thanks / ok / bye, or to a bare sí or no after we asked if they
    have any other question. None when the message is more than that (a question, a
    detail). Otherwise (reply, what conversation.last_courtesy becomes) - reply ""
    when nothing needs saying: an emoji, or an "ok" after we already asked or said bye.
    Each thing is said once, whatever came in between: the first thanks has them asked if there's
    any other question, the next gets a goodbye, and after that one "A usted."."""
    words = _words(text)
    offered = conversation.last_courtesy == OFFERED
    bare = bool(words) and words <= _FILLER and "?" not in text
    says_no, says_yes = bare and words & _NO and not words & _YES, bare and words & _YES and not words & _NO
    signs_off = {"nada", "mas"} <= words or "todo" in words  # "No, nada más" / "Eso es todo" - unprompted too
    if says_no and conversation.last_courtesy == SAID_GOODBYE:
        return "", SAID_GOODBYE  # we've just said goodbye to them
    if says_no and (offered or signs_off):
        return ("A usted. " if words & _THANKS else "Muy bien. ") + goodbye(words), SAID_GOODBYE
    if says_yes and offered:
        return GO_AHEAD, OFFERED
    if not is_acknowledgement(text):
        return None
    if not words or conversation.last_courtesy:  # a lone emoji; or we already asked / said bye
        return "", conversation.last_courtesy
    thanks, bye = "A usted. " if words & _THANKS else "", bool(words & _BYE)
    asked = conversation.offered_at is not None
    told = CONTACT in conversation.last_reply or CALL_SOON in conversation.last_reply  # someone will write to them, or call
    job = jobs.looking(conversation)  # they know where to write
    if not (asked or told or job or bye):
        return lines(thanks, ANYTHING_ELSE), OFFERED  # the question on its own line
    if not (thanks or job or bye):
        return "", conversation.last_courtesy  # an "ok", with nothing else to offer
    reply = thanks + goodbye(words) if bye or not _said_goodbye(conversation) else thanks.strip()
    return reply, SAID_GOODBYE


def _said_goodbye(conversation: Conversation) -> bool:
    """We've said goodbye to them on this occasion - a question of theirs ago, or a few."""
    return conversation.goodbye_at is not None and time.time() - conversation.goodbye_at < OCCASION_SECONDS


def thanks_back(text: str) -> str:
    """"A usted. Que tenga un buen día." to a thanks for what staff told them - "" to anything else."""
    words = _words(text)
    return "A usted. " + goodbye(words) if words & _THANKS else ""


def passed_on(text: str) -> str:
    """While staff have the request, a message no FAQ answer covers is for them."""
    return QUESTION_PASSED_ON if "?" in text else PASSED_ON
