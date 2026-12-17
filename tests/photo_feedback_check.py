"""The client's 2026-12-08 screenshots, and what the photo reading now says about each photo (app/intake.py
photo_need): "dos sofás" and one photo -> "¿Los dos sofás son iguales?"; a photo that cuts the sofa off ->
another, whole; one too dark -> another with more light; "no puedo mandaros fotos" -> to staff without it;
"Me gustaría tener un presupuesto" / "¿Qué necesitáis saber?" -> what to clean and where.
And their feedback of 2026-12-10, on two chats where photo after photo was asked for ("las medidas ya están arriba...
con una foto que se vea el tipo de tejido de la alfombra, y si el cliente ya nos ha dicho las medidas, no es necesario
pedir más fotos"): what they've told counts wherever they told it, another photo is asked for once at most, and then
what they say is enough; a rug's photo shows what it's made of, and told what it's made of and its size, no photo is insisted
on; a sofa whose seats they've told needs no photo of it whole ("solicita la foto varias veces cuando la foto la acaban de
mandar", 2026-12-10). Through the webhook, local rules (no AI): the photo readings are the AI's JSON, faked;
WhatsApp sends patched.
Run: python tests/photo_feedback_check.py"""
import asyncio, itertools, os, sys, tempfile, time

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BOT); sys.path.insert(0, BOT)
DB = os.path.join(tempfile.gettempdir(), "bot_photo_feedback_check.db")
for s in ("", "-wal", "-shm"):
    if os.path.exists(DB + s): os.remove(DB + s)
WAIT = 0.3
os.environ.update(DATABASE_PATH=DB, REPLY_WAIT_SECONDS=str(WAIT), PHOTO_ANALYSIS="true", OPENAI_API_KEY="",
                  STAFF_NOTIFY_NUMBERS="34600000999", STAFF_NOTIFY_TEMPLATE="", STAFF_NOTIFY_PHOTO_TEMPLATE="",
                  STAFF_EXTRA_PHOTO_TEMPLATE="", STAFF_DATE_TEMPLATE="", ODOO_URL="", ODOO_API_KEY="",
                  HUMAN_PAUSE_MINUTES="60", REVIEW_PAUSE_DAYS="1", NEXT_DAY_REMINDER="false")

import logging
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import main, store

logging.getLogger().handlers.clear()
_log = logging.getLogger("faq-bot"); _log.handlers, _log.propagate = [], False
errors = []
class _Err(logging.Handler):
    def emit(self, r):
        if r.levelno >= logging.ERROR and "srcleaner-antiguo-odoo" not in r.getMessage(): errors.append(r.getMessage())
_log.addHandler(_Err())

client, ids, sent, staff_sent = TestClient(main.app), itertools.count(1), [], []
client.__enter__()
phones = (f"3461190{n:04d}" for n in itertools.count(1))


def _sofa(units=1, whole=1, problem=None, seats=3):
    return {"analisis": "...", "resumen": f"{units} sofá(s) de {seats} plazas", "problema": problem,
            "articulos": [{"servicio": "sofa", "enteros": whole,
                           "datos": {"quantity": units, "seats": seats, "chaise_longue": False, "dirt_level": "medio"}}]}


# what the AI would answer for each photo (ai_read_photo's JSON)
READINGS = {
    "sofa": _sofa(),                                  # one sofa, whole
    "two_sofas": _sofa(units=2, whole=2),             # both sofas in one photo, whole
    "sofa_cut": _sofa(whole=0),                       # cut off by the frame / covered
    "sofa_dark": _sofa(problem="oscura"),             # whole, but too dark
    "sofa_cut_end": {"analisis": "...", "resumen": "un sofá de 3 plazas, cortado", "problema": None,  # whether there's a
                     "articulos": [{"servicio": "sofa", "enteros": 0,                                 # chaise longue: not seen
                                    "datos": {"quantity": 1, "seats": 3, "dirt_level": "medio"}}]},
    "sofa_cut_both": {"analisis": "...", "resumen": "un sofá, cortado por los dos lados", "problema": None,  # its size: not seen
                      "articulos": [{"servicio": "sofa", "enteros": 0, "datos": {"quantity": 1, "dirt_level": "medio"}}]},
    "loveseat": _sofa(seats=2),
    "chair": {"analisis": "...", "resumen": "una silla", "problema": None,
              "articulos": [{"servicio": "chairs", "enteros": 1, "datos": {"quantity": 1, "upholstery": "solo asiento"}}]},
    "rug": {"analisis": "...", "resumen": "una alfombra", "problema": None,
            "articulos": [{"servicio": "rug", "enteros": 1, "datos": {"quantity": 1}}]},
    "mattress": {"analisis": "...", "resumen": "un colchón", "problema": None,
                 "articulos": [{"servicio": "mattress", "enteros": 1, "datos": {"quantity": 1}}]},
    "rug_part": {"analisis": "...", "resumen": "parte de una alfombra", "problema": None,
                 "articulos": [{"servicio": "rug", "enteros": 0, "datos": {"quantity": 1}}]},
    "rug_dark": {"analisis": "...", "resumen": "una alfombra", "problema": "oscura",
                 "articulos": [{"servicio": "rug", "enteros": 1, "datos": {"quantity": 1}}]},
    "mattress_part": {"analisis": "...", "resumen": "parte de un colchón", "problema": None,
                      "articulos": [{"servicio": "mattress", "enteros": 0, "datos": {"quantity": 1}}]},
    "armchair_part": {"analisis": "...", "resumen": "parte de un sillón", "problema": None,
                      "articulos": [{"servicio": "armchair", "enteros": 0, "datos": {"quantity": 1}}]},
    "label": {"analisis": "...", "resumen": "una etiqueta", "problema": None, "articulos": []},  # nothing we clean in it
    "unread": None,                                   # the AI couldn't read it
}
PHOTOS = {}  # media id -> reading key


def post(phone, body):
    m = {"from": phone, "id": f"m{next(ids)}", "timestamp": str(time.time())}
    if body.startswith("[foto:"):
        media = f"img{next(ids)}"
        PHOTOS[media] = body[6:-1]
        m.update(type="image", image={"id": media, "mime_type": "image/jpeg"})
    elif body == "[video]":
        m.update(type="video", video={"id": f"vid{next(ids)}", "mime_type": "video/mp4"})
    else:
        m.update(type="text", text={"body": body})
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "messages", "value": {
        "contacts": [{"profile": {"name": "Ana"}}], "messages": [m]}}]}]})


def customer(phone, *bodies):
    """The customer's messages, sent together (one burst) - what the bot says once they stop."""
    before, staff_before = len(sent), len(staff_sent)
    for body in bodies:
        post(phone, body)
    time.sleep(WAIT * 2.5)
    said = sent[before:]
    print(f"  C: {' + '.join(bodies)}\n  B: {' | '.join(x.replace(chr(10), ' / ')[:170] for x in said) or '(silencio)'}")
    for notice in staff_sent[staff_before:]:
        print(f"     [staff: {notice.splitlines()[0][:70]} ...]")
    return said, staff_sent[staff_before:]


def fake_reading(channel, message, wanted=""):
    """main._start_reading_photo, with the AI's answer for the photo instead of the AI."""
    if message.get("type") != "image":
        return None
    async def read():
        return READINGS[PHOTOS[message["image"]["id"]]]
    return asyncio.ensure_future(read())


ok = True
def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(f"  {'OK ' if condition else 'FAIL'} {label}")


def text(said):
    return "\n".join(said)


def review(phone):
    return "\n".join(store.load_conversation(phone)["requests"][-1]["human_review"])


CLOSING = "En breve le daremos su presupuesto"


def done(opening, look=None, card=""):
    """The request is complete: the reply opens like this and ends with the closing, and staff get the card (with
    `card` in it) - with `look` in what it tells them to look at (None: nothing to look at)."""
    return lambda phone, said, told: (
        said and said[0] == opening and CLOSING in text(said) and len(told) == 1 and "Solicitud de presupuesto" in told[0]
        and card in told[0] and (look in review(phone) if look else not review(phone)))


def for_staff(reply, notice):
    """The bot says this, and staff get a notice with `notice`."""
    return lambda phone, said, told: text(said) == reply and len(told) == 1 and notice in told[0]


def scene(label, *turns):
    """A new customer's chat, word for word. Each turn: what they send (a list: all at once) and what the bot
    answers - a text ("": nothing), or done(...) / for_staff(...)."""
    print(f"--- {label}")
    phone, right = next(phones), True
    for sends, want in turns:
        said, told = customer(phone, *([sends] if isinstance(sends, str) else sends))
        fits = want(phone, said, told) if callable(want) else said == ([want] if want else []) and not told
        if not fits and not callable(want):
            print(f"  >> wanted: {want!r}")
        right = right and fits
    check(label, right)


with patch.object(main, "send_text_message", lambda ch, to, body: sent.append(body) or f"wamid.{len(sent)}"), \
     patch("app.staff.send_text_message", lambda ch, to, body: staff_sent.append(body) or "wamid.x"), \
     patch.object(main, "mark_as_read", lambda *a: None), \
     patch.object(main, "_start_reading_photo", fake_reading):

    print("=== 1. two rugs, 'no puedo mandaros fotos' (the client: in breve se le dará su presupuesto)")
    p = next(phones)
    said, _ = customer(p, "Buenas tardes, quisiera informarme para la limpieza de 2 alfombras en Tarifa. "
                          "Las medidas son de 1,80 x 2,00 metros")
    check("asked for the photo and the material", "foto" in text(said) and "material" in text(said))
    said, _ = customer(p, "Son de lana pero enrolladas asi que no puedo mandaros fotos")
    check("not 'Quedamos a la espera de la foto'", "espera de la foto" not in text(said))
    check("'De acuerdo.' and what's still needed (the rug's stains / urine)",
          said and said[0].startswith("De acuerdo.") and "mancha" in text(said))
    said, told = customer(p, "No tienen manchas ni orines")
    check("then: 'Muchas gracias. En breve le daremos su presupuesto personalizado.'",
          said and said[-1] == "Muchas gracias. En breve le daremos su presupuesto personalizado.")
    check("staff get it, noted without a photo", told and "sin foto" in review(p))

    print("=== 2. 'Hola, me gustaría tener un presupuesto' + 'Que necesitáis saber?' (one burst)")
    said, _ = customer(next(phones), "Hola, me gustaría tener un presupuesto", "Que necesitáis saber?")
    check("one reply", len(said) == 1)
    check("greeting, what to clean and where - not 'no le he entendido' / 'lo consultaremos'",
          said and said[0].split("\n")[0] in ("Buenos días,", "Buenas tardes,", "Buenas noches,")
          and "¿Qué desea lavar?" in said[0] and "¿En qué ciudad se encuentra?" in said[0]
          and "entendido" not in said[0] and "consultaremos" not in said[0])

    print("=== 3. asked on its own, then 'Que necesitáis saber?' once they've read the questions")
    p = next(phones)
    said, _ = customer(p, "Hola, me gustaría tener un presupuesto")
    check("what to clean and where", said and "¿Qué desea lavar?" in said[-1] and "¿En qué ciudad" in said[-1])
    said, _ = customer(p, "Que necesitáis saber?")
    check("told again, not 'Lo consultaremos'", said and "¿Qué desea lavar?" in said[-1] and "consultaremos" not in text(said))

    print("=== 4. two sofas, a photo of one, whole: '¿Los dos sofás son iguales?' - yes")
    p = next(phones)
    customer(p, "Quiero limpiar dos sofás, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:sofa]")
    check("'¿Los dos sofás son iguales?' - not the method text yet", said and said[-1].endswith("¿Los dos sofás son iguales?")
          and "método" not in text(said))
    said, told = customer(p, "Sí, son iguales")
    check("then the closing and the method text", "A continuación le dejo la información" in text(said) and CLOSING in text(said))
    check("staff get it: 2 sofas, all alike", told and "todos iguales" in told[-1])

    print("=== 5. two sofas, a photo of one - not alike: a photo of the other")
    p = next(phones)
    customer(p, "Quiero limpiar dos sofás, estoy en Sevilla capital")
    customer(p, "[foto:sofa]")
    said, _ = customer(p, "No")
    check("'¿Nos podría mandar también una foto del otro sofá?'",
          said and said[-1].endswith("¿Nos podría mandar también una foto del otro sofá?"))
    said, told = customer(p, "[foto:loveseat]")
    check("its photo: the closing, staff told", CLOSING in text(said) and told)

    print("=== 6. two sofas, both whole in one photo: nothing more to ask")
    p = next(phones)
    customer(p, "Quiero limpiar dos sofás, estoy en Sevilla capital")
    said, told = customer(p, "[foto:two_sofas]")
    check("the closing at once", "Gracias por la foto" in text(said) and told)

    print("=== 7. one sofa, the photo cuts it off: it's sent, staff judge it (2026-12-12: 'Vuelve a pedir la foto cuando ya la ha mandado')")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá, estoy en Sevilla capital")
    said, told = customer(p, "[foto:sofa_cut]")
    check("no other photo asked for: the closing, staff told", CLOSING in text(said) and "otra foto" not in text(said) and told)
    check("the card says the photos don't show it whole", "no lo muestran completo" in review(p))
    said, told = customer(p, "Se ve entero en la que os envié")
    check("nothing to say sorry for", "disculpe" not in text(said).lower() and "foto" not in text(said))

    print("=== 8. two sofas, the photo cuts one off (the client's 4th screenshot): whether they're alike, as with a whole one")
    p = next(phones)
    customer(p, "Deseo lavar 2 sofás y me encuentro en orihuela costa")
    said, _ = customer(p, "[foto:sofa_cut]")
    check("'¿Los dos sofás son iguales?' - not another photo of the same sofa", said and said[-1].endswith("¿Los dos sofás son iguales?")
          and "completo" not in text(said))
    said, _ = customer(p, "No")
    check("not alike: a photo of the other", said and said[-1].endswith("¿Nos podría mandar también una foto del otro sofá?"))
    said, told = customer(p, "[foto:sofa]")
    check("its photo: the closing, staff told", CLOSING in text(said) and told)
    check("the card: the photos show 1 of 2 whole, not alike", "en las fotos solo se ve completo 1 de 2; no son todos iguales" in review(p))

    print("=== 9. a photo too dark: asked once, in other words - a second dark one goes to staff as it is")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:sofa_dark]")
    check("'¿Nos podría mandar otra foto del sofá con más luz, ...?'",
          said and said[-1] == "¡Gracias!\n¿Nos podría mandar otra foto del sofá con más luz, para ver bien el tejido y el nivel de suciedad?")
    said, told = customer(p, "[foto:sofa_dark]")
    check("not asked again: the closing, staff told", CLOSING in text(said) and told)
    check("the card: the photo is dark", "la foto está oscura - ver en el chat" in review(p))

    print("=== 10. six chairs / two rugs, a photo of one: the wording agrees")
    p = next(phones)
    customer(p, "Quiero limpiar 6 sillas, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:chair]")
    check("'¿Las seis sillas son iguales?'", said and said[-1].endswith("¿Las seis sillas son iguales?"))
    said, _ = customer(p, "No")
    check("'...fotos de las otras cinco sillas?'", said and said[-1].endswith("¿Nos podría mandar también fotos de las otras cinco sillas?"))
    p = next(phones)
    customer(p, "Quiero limpiar dos alfombras de 2x3 sin manchas ni orines, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:rug]")
    check("'¿Las dos alfombras son iguales?' - the photo shows what they're made of", said and said[-1].endswith("¿Las dos alfombras son iguales?")
          and "material" not in text(said))
    said, _ = customer(p, "No")
    check("'...una foto de la otra alfombra?'", said and said[-1].endswith("¿Nos podría mandar también una foto de la otra alfombra?"))
    said, told = customer(p, "No puedo mandar foto de la otra")
    check("can't: the closing, staff told", CLOSING in text(said) and told)
    p = next(phones)
    customer(p, "Quiero limpiar dos alfombras de lana de 2x3 sin manchas ni orines, estoy en Sevilla capital")
    said, told = customer(p, "[foto:rug]")
    check("their size and material told: the closing at once, no other photo", said == ["Gracias por la foto. " + CLOSING + " personalizado."] and told)

    print("=== 11. a photo the AI couldn't read: as before, staff look at it")
    p = next(phones)
    customer(p, "Quiero limpiar dos sofás de 3 plazas sin chaise, estoy en Sevilla capital")
    said, told = customer(p, "[foto:unread]")
    check("no extra question: the closing", CLOSING in text(said) and told)

    print("=== 12. a mattress photo for the sofa: the right one asked for, as before")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:mattress]")
    check("'Parece que nos ha enviado una foto de un colchón...'", said and "foto de un colchón" in said[-1])

    HELLO = f"{main.spain_salutation()},\n"
    WHAT, CITY, TOWN = "¿Qué desea lavar?", "¿En qué ciudad se encuentra?", "¿Usted se encuentra en la ciudad o en algún pueblo?"
    RUG_PHOTO, SIZE = "¿Nos podría mandar una foto de la alfombra?", "¿Qué medidas aproximadas tiene la alfombra (ancho x largo)?"
    RUG_PHOTO_SIZE = "¿Nos podría mandar una foto de la alfombra junto con sus medidas aproximadas (ancho x largo)?"
    MATERIAL = "¿Sabe de qué material es (sintética, lana, seda, persa...)?"
    STAINS = "¿Tiene algún tipo de mancha de algún producto a tener en cuenta?\n¿U orín de perro o gato?"
    SOFA_PHOTO = "¿Nos podría mandar una foto del sofá, donde se vean bien las dimensiones y el nivel de suciedad?"
    SOFA_LIGHT = "¡Gracias!\n¿Nos podría mandar otra foto del sofá con más luz, para ver bien el tejido y el nivel de suciedad?"
    WAITING = "Quedamos a la espera de la foto para poderle brindar su presupuesto."
    THANKS = "Muchas gracias. En breve le daremos su presupuesto personalizado."
    PHOTO_IN = "Gracias por la foto. En breve le daremos su presupuesto personalizado."
    METHOD = "A continuación le dejo la información de nuestro método de trabajo."
    ASKED, TO_ANSWER = "Lo consultaremos y en breve le responderemos.", "espera que le escriban"
    A_RUG = ("Hola, quiero limpiar una alfombra en Sevilla capital", f"{HELLO}{RUG_PHOTO_SIZE}\n{MATERIAL}")
    A_RUG_ALL_TOLD = ("Hola, quiero limpiar una alfombra de lana de 2x3 en Sevilla capital, no tiene manchas ni orines", HELLO + RUG_PHOTO)
    A_SOFA = ("Hola, quiero limpiar un sofá en Sevilla capital", HELLO + SOFA_PHOTO)  # its photo says how big it is

    print("=== 13. the client's two chats of 2026-12-10: the size told, the photos sent - nothing of it asked again")
    scene("the size in the first message, the photo promised, then three of parts of the rug",
          ("Hola, quería saber el precio de limpiar una alfombra de 2x3 en Cáceres", f"{HELLO}{TOWN}\n{RUG_PHOTO}\n{MATERIAL}"),
          ("En un ratito la mando", f"De acuerdo.\n{WAITING}"),  # the photos show the weave: the material isn't asked again
          (["Aquí están las fotos"] + 3 * ["[foto:rug_part]"], f"¡Gracias!\n{TOWN}\n{STAINS}"),
          ("Es de lana, sin manchas ni orines", done(THANKS, "si está en la ciudad o en un pueblo")))
    scene("... in the city, as they said",
          ("Hola, quería saber el precio de limpiar una alfombra de 2x3 en Cáceres capital", f"{HELLO}{RUG_PHOTO}\n{MATERIAL}"),
          (["Aquí están las fotos", "[foto:rug_part]", "[foto:rug_part]"], f"¡Gracias!\n{STAINS}"),
          ("Es de lana, sin manchas ni orines", done(THANKS)))
    ROLLED_UP = "la tengo en casa enrollada, esta es la foto de cuando la compré. las medidas son 200x300cm"
    scene("rolled up: the photo from when they bought it, and its size", A_RUG,
          ([ROLLED_UP, "[foto:rug]"], f"¡Gracias!\n{STAINS}"), ("De lana, sin manchas ni orines", done(THANKS)))
    scene("... the photo a while after the text", A_RUG,
          (ROLLED_UP, "De acuerdo."), ("[foto:rug_part]", f"¡Gracias!\n{STAINS}"), ("De lana", "De acuerdo."), ("No, nada", done(THANKS)))
    scene("... the material and the size in words, no photo: not insisted on", A_RUG,
          ("Mide 2x3 y es de lana", STAINS), ("No", done(THANKS, "sin foto - no la ha enviado")))

    print("=== 14. how big it is, told in words: any photo of it is enough")
    scene("a rug", A_RUG_ALL_TOLD, ("[foto:rug_part]", done(PHOTO_IN)))
    scene("a mattress", ("Hola, quiero limpiar un colchón de 150 en Sevilla capital", f"{HELLO}¿Nos podría mandar una foto del colchón para ver su estado?"),
          ("[foto:mattress_part]", done(f"Gracias por la foto. {METHOD}")))
    scene("a sofa, its seats and no chaise longue", ("Hola, quiero limpiar un sofá de 3 plazas sin chaise longue en Sevilla capital", HELLO + SOFA_PHOTO),
          ("[foto:sofa_cut]", done(f"Gracias por la foto. {METHOD}")))
    scene("a sofa of 3 seats, the photo cuts it off (2026-12-10: 'solicita la foto varias veces cuando la foto la acaban de mandar')",
          ("Hola, quiero limpiar un sofá de 3 plazas en Sevilla capital", HELLO + SOFA_PHOTO), ("[foto:sofa_cut]", done(f"Gracias por la foto. {METHOD}")))
    scene("three sofas, their seats told, a photo of each - two cut off",
          ("Quiero limpiar 3 sofás, uno de 3 plazas y dos de 2 plazas, en Sevilla capital", SOFA_PHOTO.replace("del sofá", "de los sofás")),
          (["[foto:sofa_cut]", "[foto:sofa_cut]", "[foto:sofa]"], done(f"Gracias por la foto. {METHOD}", card="3 x sofá: 3 plazas; 2 x 2 plazas")))
    scene("two sofas, a photo of each, one cut off: enough",
          ("Quiero limpiar dos sofás en Sevilla capital", SOFA_PHOTO.replace("del sofá", "de los sofás")),
          (["[foto:sofa_cut]", "[foto:sofa]"], done(f"Gracias por la foto. {METHOD}", "en las fotos solo se ve completo 1 de 2")))
    scene("nothing told of its size, the photo cuts it off: sent as it is (2026-12-12, 'Se ve entero en la que os envié')",
          ("Hola, quiero limpiar un sofá en Sevilla capital", HELLO + SOFA_PHOTO),
          ("[foto:sofa_cut]", done(f"Gracias por la foto. {METHOD}", "las fotos no lo muestran completo")),
          ("Es de 3 plazas y no tiene chaise longue", "De acuerdo, lo tendremos en cuenta."))
    scene("... the photo doesn't show whether it has a chaise longue: asked in words; 'se ve en la foto': staff look at it",
          ("Hola, quiero limpiar un sofá en Sevilla capital", HELLO + SOFA_PHOTO),
          ("[foto:sofa_cut_end]", "¡Gracias!\n¿Tiene chaise longue?"),
          ("Se ve entero en la que os envié", done(METHOD, "las fotos no lo muestran completo", card="chaise longue: ver en la foto")))
    scene("... nor how many seats it has",
          ("Hola, quiero limpiar un sofá en Sevilla capital", HELLO + SOFA_PHOTO),
          ("[foto:sofa_cut_both]", "¡Gracias!\n¿Cuántas plazas tiene el sofá y tiene chaise longue?"),
          ("En la foto se ve", done(METHOD, "las fotos no lo muestran completo", card="número de plazas: ver en la foto")))
    scene("an armchair: one price whatever its size", ("Hola, quiero limpiar un sillón en Sevilla capital",
          f"{HELLO}¿Nos podría mandar una foto del sillón, donde se vean bien las dimensiones y el nivel de suciedad?"),
          ("[foto:armchair_part]", done("Gracias por la foto. En breve le daremos su presupuesto personalizado.")))
    scene("'No sé' to the material: that only - the size is still asked, not a photo of the whole rug", A_RUG,
          ("No sé de qué material es", f"{SIZE}\n{WAITING}"), ("2x3", "De acuerdo."), ("[foto:rug_part]", f"¡Gracias!\n{STAINS}"),
          ("No tiene manchas ni orines", done(THANKS, card="alfombra: 2x3, material: no lo sabe, sin manchas")))
    scene("they don't know the size, the photo shows part of the rug: sent, staff judge it",
          ("Hola, quiero limpiar una alfombra de lana en Sevilla capital, sin manchas ni orines", f"{HELLO}{RUG_PHOTO}\n{SIZE}"),
          ("No sé las medidas", WAITING),
          ("[foto:rug_part]", done(PHOTO_IN, "las fotos no lo muestran completo")))

    print("=== 15. another photo is asked for once at most: after that, what they say is enough")
    scene("'¿Más fotos?'", A_SOFA, ("[foto:sofa_dark]", SOFA_LIGHT),
          ("Más fotos?", done(f"Con esa foto es suficiente, disculpe.\n{METHOD}", "la foto está oscura")))
    scene("they can't take a better one", A_SOFA, ("[foto:sofa_dark]", SOFA_LIGHT),
          ("No tengo más luz aquí", done(METHOD, "la foto está oscura")))
    scene("they don't want to send another: the request goes on with the one there is", A_SOFA, ("[foto:sofa_dark]", SOFA_LIGHT),
          ("No, gracias", done(METHOD, "la foto está oscura")))
    scene("they'll send another: awaited without insisting", A_SOFA, ("[foto:sofa_dark]", SOFA_LIGHT), ("Luego le mando otra", "De acuerdo."),
          ("[foto:sofa_dark]", done(f"Gracias por la foto. {METHOD}", "la foto está oscura")))
    scene("they give up: staff are told, who can still write to them", A_SOFA, ("[foto:sofa_dark]", SOFA_LIGHT),
          ("Ok, déjelo", for_staff("Entendido, muchas gracias por consultarnos.", "ha dejado su solicitud a medias")))
    A_RUG_SIZE = ("Hola, quiero limpiar una alfombra de 2x3 en Sevilla capital, no tiene manchas ni orines", f"{HELLO}{RUG_PHOTO}\n{MATERIAL}")
    scene("too dark to see the weave", A_RUG_SIZE,
          ("[foto:rug_dark]", "¡Gracias!\n¿Nos podría mandar otra foto de la alfombra con más luz, para ver bien el tejido y el nivel de suciedad?"),  # the material, in other words
          ("[foto:rug_dark]", done(PHOTO_IN, "la foto está oscura")))
    scene("... what it's made of told: the dark photo goes to staff as it is", A_RUG_ALL_TOLD, ("[foto:rug_dark]", done(PHOTO_IN, "la foto está oscura")))
    scene("a photo of something else, and they say what it is", A_RUG_SIZE,
          ("[foto:label]", f"¡Gracias! Parece que la foto no es de la alfombra.\n{RUG_PHOTO}\n{MATERIAL}"),
          ("Es la etiqueta, para que vean el material", done(THANKS, "ninguna foto lo muestra")))
    scene("a video with the photo: no other is asked for, staff watch it", A_SOFA,
          (["[foto:sofa_cut]", "[video]"], done(f"Gracias por la foto. {METHOD}", "ver en el chat")))
    scene("they ask whether more are needed", ("Hola, quiero limpiar una alfombra de lana de 2x3 en Sevilla capital", HELLO + RUG_PHOTO),
          ("[foto:rug_part]", f"¡Gracias!\n{STAINS}"), ("¿Necesita más fotos?", "Con esa foto es suficiente."))
    scene("'Quedamos a la espera de la foto' is said once", A_SOFA, ("Depende del precio", WAITING), ("Es de color gris", "De acuerdo."),
          ("[foto:sofa]", done(f"Gracias por la foto. {METHOD}")))
    scene("it's on its way: nothing to say", A_SOFA, ("Ahora se la mando", ""), ("[foto:sofa]", done(f"Gracias por la foto. {METHOD}")))
    scene("the photo before anything was asked", (["[foto:sofa]", "Quería limpiar este sofá"], f"¡Gracias!\n{CITY}"),
          ("En Sevilla capital", done(METHOD)))

    print("=== 16. what they tell along with a question is kept")
    scene("the size", A_RUG, ("Mide 2x3, ¿hacéis factura?", for_staff(ASKED, TO_ANSWER)), ("[foto:rug_part]", f"¡Gracias!\n{STAINS}"))
    scene("the size and the material", A_RUG, ("Es de lana y mide 2x3, ¿la recogéis en casa?",
                                               for_staff(f"{ASKED}\n\nPor cierto, ¿t{STAINS[2:]}", TO_ANSWER)),
          ("[foto:rug_part]", "¡Gracias!"), ("No tiene manchas ni orines", done(THANKS)))
    scene("where they are", ("Hola, quiero limpiar un sofá", f"{HELLO}{CITY}\n{SOFA_PHOTO}"),
          ("Estoy en Sevilla capital, ¿cuánto tarda en secarse?", lambda phone, said, told: "El tiempo de secado" in text(said) and not told),
          ("[foto:sofa]", done(f"Gracias por la foto. {METHOD}")))
    scene("... asking whether we go there", ("Hola, quiero limpiar un sofá", f"{HELLO}{CITY}\n{SOFA_PHOTO}"),
          ("¿Venís a Dos Hermanas?", f"Sí.\n{WAITING}"), ("[foto:sofa]", done(f"Gracias por la foto. {METHOD}", "Dos Hermanas")))
    scene("a question about another one changes nothing",
          ("Hola, quiero limpiar un colchón de 150 en Sevilla capital", f"{HELLO}¿Nos podría mandar una foto del colchón para ver su estado?"),
          ("¿Y un colchón de 180 tarda más en secarse?", lambda phone, said, told: "El tiempo de secado" in text(said) and not told),
          ("[foto:mattress]", lambda phone, said, told: told and "colchón: 150 cm" in told[0]))
    scene("an FAQ answer doesn't ask for what they've given",
          A_RUG, ("Mide 2x3", WAITING),
          ("¿Cómo calculan el precio para limpiar una alfombra?",  # its "Nos pasas las medidas (ancho por largo) y te damos..." left out
           f"Se calcula principalmente por metro cuadrado de superficie.\n\nPor cierto, {MATERIAL[0]}{MATERIAL[1].lower()}{MATERIAL[2:]}"))
    scene("how to send the photo", A_RUG, ("¿La foto la mando por aquí?", "Por aquí mismo, gracias."))
    scene("when they'll send it", A_SOFA, ("¿Se la puedo mandar esta noche?", f"De acuerdo.\n{WAITING}"), ("ok", ""))
    scene("the price without a photo", ("Hola, quiero limpiar un colchón de 150 en Sevilla capital", f"{HELLO}¿Nos podría mandar una foto del colchón para ver su estado?"),
          ("No tengo foto, ¿me pueden decir el precio igual?", done(METHOD, "sin foto")))

    print("=== 17. first messages: the website's and the adverts' own texts, and the area")
    BOTH = f"{HELLO}{WHAT}\n{CITY}"
    for first, want in (
            ("Hola SR CLEANER! He visto vuestra web y quería información sobre el servicio de limpieza en Madrid. ¿Cómo funcionáis?", f"{HELLO}{WHAT}\n{TOWN}"),
            ("Hola SR CLEANER! He visto vuestra web de Zaragoza y quería un presupuesto.", f"{HELLO}{WHAT}\n{TOWN}"),
            ("Hola! Vi su anuncio. Me gustaría tener mayor informacion sobre su servicio", BOTH),
            ("Hola! Deseo información Sobre su Servicio de Lavado de Tapicerias a Domiclo", BOTH),
            ("Hola, ¿en qué zonas trabajáis?", BOTH),
            ("Buenos días, ¿trabajáis en Málaga?", f"Buenos días,\nSí.\n{WHAT}\n{TOWN}"),
            ("Hola, ¿venís a Dos Hermanas? Sería para una alfombra de 2x3", f"{HELLO}Sí.\n{RUG_PHOTO}\n{MATERIAL}"),
            ("Hola, ¿trabajáis en Teruel?", f"{HELLO}Lo sentimos, por ahora no damos servicio en Teruel."),
            # a question nobody here answers: staff will - and what's needed is asked all the same
            ("Tengo una alfombra de 2x3 con una mancha de café en Sevilla capital, ¿sale?", for_staff(f"{ASKED}\n\n{RUG_PHOTO}\n{MATERIAL}", TO_ANSWER)),
            ("Tengo un sofá con manchas amarillentas y me gustaría saber si hay posibilidad de limpiarlo", f"{CITY}\n{SOFA_PHOTO}"),
            ("Buenas, ¿me podríais limpiar una alfombra?", f"{HELLO}Sí.\n{CITY}\n{RUG_PHOTO_SIZE}\n{MATERIAL}")):
        scene(first, (first, want))

print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok and not errors else "SOME CHECKS FAILED")
