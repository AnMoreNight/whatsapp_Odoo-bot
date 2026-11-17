"""What the bot says when there's nothing to collect - above all once the request is
with staff. Staff give the price and the appointment; until then the customer may
still write, and gets an answer like a receptionist's, not silence: their question
answered (the FAQ, app/main.py), a thanks or an "ok" with "¿Tiene alguna otra
pregunta?" - "otra": they've already been helped, it isn't a fresh "how can I help?"
- a "no, gracias" to that with a goodbye, a question about their price with "our team
is reviewing it", and anything else - a detail, when they're free - passed on to the
team, who see the whole chat in the WhatsApp Business App."""

import re
from typing import Optional, Tuple

from app.conversation import Conversation
from app.faq import is_acknowledgement
from app.intake import plain, spain_salutation

ANYTHING_ELSE = "¿Tiene alguna otra pregunta?"
GO_AHEAD = "Claro, dígame."
WITH_STAFF = "Nuestro equipo ya está revisando su solicitud. En breve le confirmamos el precio."
PASSED_ON = "De acuerdo, se lo pasamos a nuestro equipo."
QUESTION_PASSED_ON = "Se lo consultamos a nuestro equipo y en breve le respondemos."
THANKS_PASSED_ON = "¡Gracias! Se la pasamos a nuestro equipo."  # a photo or location for staff

# conversation.last_courtesy
OFFERED, SAID_GOODBYE = "offered", "goodbye"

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


def _words(text: str) -> set:
    return {re.sub(r"(\w)\1+", r"\1", w) for w in re.findall(r"\w+", plain(text))}  # "noo", "siii" -> "no", "si"


def goodbye(words: frozenset = frozenset()) -> str:
    """"Que tenga un buen día." - or a good afternoon / night: the customer's own
    ("gracias, buenas noches"), else by Spain's clock."""
    said = {"dias": "Buenos días", "dia": "Buenos días", "tardes": "Buenas tardes", "noches": "Buenas noches"}
    salutation = next((said[w] for w in ("noches", "tardes", "dias", "dia") if w in words), None) or spain_salutation()
    return {"Buenos días": "Que tenga un buen día.", "Buenas tardes": "Que tenga una buena tarde."}.get(
        salutation, "Que pase una buena noche.")


def announces_question(text: str) -> bool:
    words = _words(text)
    return bool(words & _ASKING) and words <= _ANNOUNCING


def go_ahead(hello: str = "") -> str:
    """The reply to "Una pregunta" / "Sí, una cosa": they're about to ask."""
    return f"{hello} Dígame." if hello else GO_AHEAD


def courtesy(conversation: Conversation, text: str) -> Optional[Tuple[str, str]]:
    """The reply to a thanks / ok / bye, or to a bare sí or no after we asked if they
    have any other question. None when the message is more than that (a question, a
    detail). Otherwise (reply, what conversation.last_courtesy becomes) - reply ""
    when nothing needs saying: an emoji, or an "ok" after we already asked or said bye."""
    words = _words(text)
    offered = conversation.last_courtesy == OFFERED
    bare = bool(words) and words <= _FILLER and "?" not in text
    if offered and bare and words & _NO and not words & _YES:
        return ("A usted. " if words & _THANKS else "Muy bien. ") + goodbye(words), SAID_GOODBYE
    if offered and bare and words & _YES and not words & _NO:
        return GO_AHEAD, OFFERED
    if not is_acknowledgement(text):
        return None
    if not words or conversation.last_courtesy:  # a lone emoji; or we already asked / said bye
        return "", conversation.last_courtesy
    thanks = "A usted. " if words & _THANKS else ""
    if words & _BYE:
        return thanks + goodbye(words), SAID_GOODBYE
    return thanks + ANYTHING_ELSE, OFFERED


def passed_on(text: str) -> str:
    """While staff have the request, a message no FAQ answer covers is for them."""
    return QUESTION_PASSED_ON if "?" in text else PASSED_ON
