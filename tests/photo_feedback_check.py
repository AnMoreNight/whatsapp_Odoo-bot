"""The client's 2026-12-08 screenshots, and what the photo reading now says about each photo (app/intake.py
photo_need): "dos sofás" and one photo -> "¿Los dos sofás son iguales?"; a photo that cuts the sofa off ->
another, whole; one too dark -> another with more light; "no puedo mandaros fotos" -> to staff without it;
"Me gustaría tener un presupuesto" / "¿Qué necesitáis saber?" -> what to clean and where. Through the webhook,
local rules (no AI): the photo readings are the AI's JSON, faked; WhatsApp sends patched.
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
                  HUMAN_PAUSE_MINUTES="60", REVIEW_PAUSE_DAYS="1")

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
    "loveseat": _sofa(seats=2),
    "chair": {"analisis": "...", "resumen": "una silla", "problema": None,
              "articulos": [{"servicio": "chairs", "enteros": 1, "datos": {"quantity": 1, "upholstery": "solo asiento"}}]},
    "rug": {"analisis": "...", "resumen": "una alfombra", "problema": None,
            "articulos": [{"servicio": "rug", "enteros": 1, "datos": {"quantity": 1}}]},
    "mattress": {"analisis": "...", "resumen": "un colchón", "problema": None,
                 "articulos": [{"servicio": "mattress", "enteros": 1, "datos": {"quantity": 1}}]},
    "unread": None,                                   # the AI couldn't read it
}
PHOTOS = {}  # media id -> reading key


def post(phone, body):
    m = {"from": phone, "id": f"m{next(ids)}", "timestamp": str(time.time())}
    if body.startswith("[foto:"):
        media = f"img{next(ids)}"
        PHOTOS[media] = body[6:-1]
        m.update(type="image", image={"id": media, "mime_type": "image/jpeg"})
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


def fake_reading(channel, message):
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

    print("=== 7. one sofa, the photo cuts it off: another, whole - and a second cut one goes to staff as it is")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:sofa_cut]")
    check("'¿Nos podría mandar otra foto donde se vea el sofá completo...?'",
          said and "otra foto donde se vea el sofá completo, para ver bien las dimensiones" in said[-1])
    said, told = customer(p, "[foto:sofa_cut]")
    check("not asked a third time: the closing, staff told", CLOSING in text(said) and told)
    check("the card says the photos don't show it whole", "no lo muestran completo" in review(p))

    print("=== 8. two sofas, the photo cuts one off (the client's 4th screenshot)")
    p = next(phones)
    customer(p, "Deseo lavar 2 sofás y me encuentro en orihuela costa")
    said, _ = customer(p, "[foto:sofa_cut]")
    check("'¿Nos podría mandar fotos de los dos sofás, donde se vean completos...?'",
          said and "fotos de los dos sofás, donde se vean completos, para ver bien las dimensiones" in said[-1])
    said, _ = customer(p, "[foto:sofa]")
    check("one whole now: '¿Los dos sofás son iguales?'", said and said[-1].endswith("¿Los dos sofás son iguales?"))
    said, told = customer(p, "No")
    check("no third photo request: the closing, staff told", CLOSING in text(said) and told)
    check("the card: the photos show 1 of 2, not alike", "las fotos muestran 1 de 2; no son todos iguales" in review(p))

    print("=== 9. a photo too dark")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:sofa_dark]")
    check("'¿Nos podría mandar otra foto con más luz, ...?'", said and "otra foto con más luz, donde se vea el sofá completo" in said[-1])

    print("=== 10. six chairs / two rugs, a photo of one: the wording agrees")
    p = next(phones)
    customer(p, "Quiero limpiar 6 sillas, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:chair]")
    check("'¿Las seis sillas son iguales?'", said and said[-1].endswith("¿Las seis sillas son iguales?"))
    said, _ = customer(p, "No")
    check("'...fotos de las otras cinco sillas?'", said and said[-1].endswith("¿Nos podría mandar también fotos de las otras cinco sillas?"))
    p = next(phones)
    customer(p, "Quiero limpiar dos alfombras de lana de 2x3 sin manchas ni orines, estoy en Sevilla capital")
    said, _ = customer(p, "[foto:rug]")
    check("'¿Las dos alfombras son iguales?'", said and said[-1].endswith("¿Las dos alfombras son iguales?"))
    said, _ = customer(p, "No")
    check("'...una foto de la otra alfombra?'", said and said[-1].endswith("¿Nos podría mandar también una foto de la otra alfombra?"))
    said, told = customer(p, "No puedo mandar foto de la otra")
    check("can't: the closing, staff told", CLOSING in text(said) and told)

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

print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok and not errors else "SOME CHECKS FAILED")
