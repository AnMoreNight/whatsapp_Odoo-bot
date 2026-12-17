"""The client's 2026-12-10 screenshots: people looking for work get where to send their CV and are asked nothing
(app/jobs.py); work the bot doesn't handle - windows, an oven, a car - goes to a specialist (services.OTHER), alone
or along with a sofa; a file that isn't a photo doesn't start a request nor answers the photo question. Through the
webhook, local rules (no AI) - in the last scenes the AI's JSON, faked; WhatsApp sends patched.
Run: python tests/job_and_other_work_check.py"""
import itertools, os, sys, tempfile, time

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BOT); sys.path.insert(0, BOT)
DB = os.path.join(tempfile.gettempdir(), "bot_job_and_other_work_check.db")
for s in ("", "-wal", "-shm"):
    if os.path.exists(DB + s): os.remove(DB + s)
WAIT = 0.3
os.environ.update(DATABASE_PATH=DB, REPLY_WAIT_SECONDS=str(WAIT), PHOTO_ANALYSIS="false", OPENAI_API_KEY="",
                  STAFF_NOTIFY_NUMBERS="34600000999", STAFF_NOTIFY_TEMPLATE="", STAFF_NOTIFY_PHOTO_TEMPLATE="",
                  STAFF_EXTRA_PHOTO_TEMPLATE="", STAFF_DATE_TEMPLATE="", ODOO_URL="", ODOO_API_KEY="",
                  HUMAN_PAUSE_MINUTES="60", REVIEW_PAUSE_DAYS="1", NEXT_DAY_REMINDER="false")

import logging
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import jobs, main, store
from app.faq import get_entry_by_id

logging.getLogger().handlers.clear()
_log = logging.getLogger("faq-bot"); _log.handlers, _log.propagate = [], False
errors = []
class _Err(logging.Handler):
    def emit(self, r):
        if r.levelno >= logging.ERROR and "srcleaner-antiguo-odoo" not in r.getMessage(): errors.append(r.getMessage())
_log.addHandler(_Err())

client, ids, sent, staff_sent = TestClient(main.app), itertools.count(1), [], []
client.__enter__()
phones = (f"3461180{n:04d}" for n in itertools.count(1))


def post(phone, body):
    """A text, "[foto]", "[audio]", "[pdf:name]" / "[pdf:name|what they wrote with it]", "[foto como archivo]"."""
    m = {"from": phone, "id": f"m{next(ids)}", "timestamp": str(time.time())}
    media = {"id": f"media{next(ids)}"}
    if body == "[foto]":
        m.update(type="image", image={**media, "mime_type": "image/jpeg"})
    elif body == "[audio]":
        m.update(type="audio", audio={**media, "mime_type": "audio/ogg"})
    elif body == "[foto como archivo]":
        m.update(type="document", document={**media, "mime_type": "image/jpeg", "filename": "IMG_2031.jpg", "caption": "IMG_2031.jpg"})
    elif body.startswith("[pdf:"):
        name, _, caption = body[5:-1].partition("|")
        m.update(type="document", document={**media, "mime_type": "application/pdf", "filename": name,
                                            **({"caption": caption} if caption else {})})
    else:
        m.update(type="text", text={"body": body})
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "messages", "value": {
        "contacts": [{"profile": {"name": "Ana"}}], "messages": [m]}}]}]})


def customer(phone, *bodies):
    """The customer's messages, sent together (one burst) - what the bot says once they stop, and what staff get."""
    before, staff_before = len(sent), len(staff_sent)
    for body in bodies:
        post(phone, body)
    time.sleep(WAIT * 2.5)
    said = sent[before:]
    print(f"  C: {' + '.join(bodies)[:150]}\n  B: {' | '.join(x.replace(chr(10), ' / ')[:170] for x in said) or '(silencio)'}")
    for notice in staff_sent[staff_before:]:
        print(f"     [staff: {notice.splitlines()[0][:70]} ...]")
    return said, staff_sent[staff_before:]


def staff_write(phone, body):
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "smb_message_echoes", "value": {
        "message_echoes": [{"to": phone, "type": "text", "text": {"body": body}}]}}]}]})
    time.sleep(0.2)
    print(f"  STAFF: {body}")


def pause_over(phone):
    store.save_conversation(phone, {**stored(phone), "human_active_at": None})


def stored(phone):
    return store.load_conversation(phone) or {}


ok = True
def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(f"  {'OK ' if condition else 'FAIL'} {label}")


def text(said):
    return "\n".join(said)


def asks_nothing(said):
    return "?" not in text(said)


GREETINGS = ("Buenos días,", "Buenas tardes,", "Buenas noches,")
SPECIALIST = "Disculpe, le paso con un especialista para que le comente al respecto."
FOR_THE_REST = "Para lo demás, le paso con un especialista para que le comente al respecto."
CLOSING = "En breve le daremos su presupuesto personalizado."
SOFA = "Hola, quiero limpiar un sofá de 3 plazas sin chaise longue, estoy en Córdoba capital"

with patch.object(main, "send_text_message", lambda ch, to, body: sent.append(body) or f"wamid.{len(sent)}"), \
     patch("app.staff.send_text_message", lambda ch, to, body: staff_sent.append(body) or "wamid.x"), \
     patch.object(main, "mark_as_read", lambda *a: None):

    print("=== 1. the first screenshot: 'por acá envío mi currículum...' and the CV, sent together")
    p = next(phones)
    said, told = customer(p, "Hola 👋 por acá envío mi currículum por si existe alguna vacante empleo disponible",
                          "[pdf:CV Laura Pérez 2026.pdf]")
    check("one reply: the greeting and where to send the CV", len(said) == 1 and said[0].split("\n")[0] in GREETINGS
          and said[0].split("\n")[1:] == ["Por favor, remítanos su CV a info@srcleaner.com."])
    check("no request, staff not told", not told and not stored(p)["requests"] and stored(p)["stage"] == "idle")
    said, _ = customer(p, "Muchas gracias")
    check("their thanks: a goodbye, nothing asked", said and said[0].startswith("A usted. Que") and asks_nothing(said))

    print("=== 2. a PDF whose name says nothing, then that they look for work - and the other way round")
    said, _ = customer(next(phones), "[pdf:scan0012.pdf]", "Hola, busco trabajo")
    check("one reply, where to send it", len(said) == 1 and jobs.SEND_CV in said[0] and asks_nothing(said))
    p = next(phones)
    customer(p, "Hola, busco trabajo")
    said, _ = customer(p, "[pdf:scan0012.pdf]")
    check("the PDF on its own later: not 'no puedo abrir el archivo' - nothing, they know where to send it",
          said == [])
    said, _ = customer(next(phones), "[pdf:LauraCV.pdf]")
    check("just the CV, nothing written", said == [jobs.SEND_CV])

    print("=== 3. the third screenshot: 'Hola', 'Yo busca trabajo' and what followed")
    p = next(phones)
    customer(p, "Hola")
    said, _ = customer(p, "Yo busca trabajo")
    check("where to send the CV", said == [jobs.SEND_CV])
    said, _ = customer(p, "Ah vale, como te tienes trabajar solo me dices vale")
    check("not '¿Qué desea lavar?', nor the CV line again (2026-12-12: 'Repite dos veces')", said == [])
    said, _ = customer(p, "[foto]")
    check("a photo (a certificate): nothing to clean in it, nothing said", said == [] and not stored(p)["services"])
    said, _ = customer(p, "Hola")
    check("a greeting later: 'Dígame.'", said and said[0].endswith("Dígame.") and "lavar" not in said[0])

    print("=== 4. they turn out to want a sofa cleaned too: a customer like any other")
    said, _ = customer(p, "Quiero limpiar un sofá")
    check("the usual questions", "¿En qué ciudad se encuentra?" in text(said) and "foto del sofá" in text(said))
    said, _ = customer(p, "[foto]")
    check("the photo is the sofa's", stored(p)["photos"] == 1 and "¡Gracias!" in text(said))

    print("=== 4b. the client's 2026-12-12 screenshot: two questions about a job, then three photos - the CV line once a day")
    p = next(phones)
    said, _ = customer(p, "¿Puedo mandarle mi CV?", "¿Puedo mandarle mi publicidad?")
    check("where to send the CV", said == [jobs.SEND_CV])
    for n in range(3):
        said, told = customer(p, "[foto]")
        check(f"photo {n + 1}: nothing more", said == [] and not told and not stored(p)["services"])
    said, _ = customer(p, "Buenos días, ¿lo han recibido?")
    check("a question about it: not the line again", "CV" not in text(said) and "lavar" not in text(said))
    store.save_conversation(p, {**stored(p), "cv_asked_at": time.time() - 25 * 3600, "job_seeker_at": time.time() - 25 * 3600})
    said, _ = customer(p, "Hola, sigo buscando trabajo")
    check("a day later: told again", said and said[-1].endswith(jobs.SEND_CV))

    print("=== 5. customers whose words look like it")
    for message in ("¿Trabajan los sábados?", "Necesito un trabajo de limpieza de un sofá", "¿Con qué productos trabajan?"):
        said, _ = customer(next(phones), message)
        check(f"no CV: {message}", said and "CV" not in text(said))
    p = next(phones)
    customer(p, "Quiero limpiar un sofá en Córdoba capital")
    said, _ = customer(p, "Estoy en mi puesto de trabajo, luego le mando la foto")
    check("no CV: at work, the photo later", "CV" not in text(said) and stored(p)["stage"] == "collecting")

    print("=== 6. with a request open, they ask about a job for someone else: the request stays")
    said, _ = customer(p, "Por cierto, ¿tienen trabajo? Mi hijo busca empleo")
    check("where to send the CV", jobs.SEND_CV in text(said))
    check("the sofa still being collected", stored(p)["stage"] == "collecting" and stored(p)["services"][0]["service"] == "sofa")
    said, told = customer(p, "Es de 3 plazas sin chaise longue", "[foto]")
    check("and it goes to staff", CLOSING in text(said) and told)

    print("=== 7. the second screenshot: windows, kitchen units, the oven and the fridge")
    p = next(phones)
    said, told = customer(p, "Hola, vivo en Basauri. Me gustaría pedir presupuesto para limpiar: 6 ventanas, los muebles de la "
                             "cocina por fuera, el horno y la nevera. (Nota: Hablo inglés, así que disculpe los errores)")
    check("greeted, and passed on to a specialist - nothing asked",
          len(said) == 1 and said[0].split("\n")[0] in GREETINGS and said[0].split("\n")[1:] == [SPECIALIST])
    check("staff get what they asked for, and where", len(told) == 1 and "Basauri" in told[0]
          and "otro trabajo: 6 ventanas, los muebles de la cocina por fuera, el horno y la nevera" in told[0])
    said, told = customer(p, "Basauri")
    check("not '¿Qué desea lavar?'", said == ["De acuerdo, lo tendremos en cuenta."] and not told)
    said, _ = customer(p, "Can I text you in English? I don't know Spanish")
    check("their question: staff's", said == ["Lo consultaremos y en breve le responderemos."])

    print("=== 8. more of it once staff have it, its price, another photo")
    p = next(phones)
    customer(p, "Hola")
    said, told = customer(p, "Quiero limpiar las ventanas")
    check("a specialist, staff told", said == [SPECIALIST] and len(told) == 1)
    said, told = customer(p, "Y quería limpiar también el horno")
    check("kept with the rest - staff not told twice", said == ["De acuerdo, lo tendremos en cuenta."] and not told
          and stored(p)["services"][0]["values"]["what"] == "las ventanas; el horno")
    said, _ = customer(p, "¿Cuánto me costaría?")
    check("its price is the specialist's: not 'En breve le confirmaremos el precio'",
          said == ["Lo consultaremos y en breve le responderemos."])
    said, _ = customer(p, "[foto]")
    check("a photo: passed on", said == ["¡Gracias! La tendremos en cuenta."] and stored(p)["requests"][-1]["photos"] == 1)
    said, _ = customer(p, "¿Cuánto tarda en secarse?")
    check("a question the FAQ has for sofas, mattresses...: it's about the windows", said == ["Lo consultaremos y en breve le responderemos."])
    said, _ = customer(p, "¿Qué métodos de pago aceptan?")
    check("a general one: the FAQ's answer", "Bizum" in text(said))
    said, _ = customer(p, "¿Tienen servicio de limpieza de sofás de piel?")
    check("one that names a sofa: the FAQ's answer", "piel" in text(said) and "consultaremos" not in text(said))
    said, _ = customer(p, "Estoy en Córdoba capital")
    check("where they are, which wasn't asked: kept with the request", said == ["De acuerdo, lo tendremos en cuenta."]
          and stored(p)["requests"][-1]["location"]["city"] == "Córdoba")
    said, _ = customer(p, "También quiero limpiar un sofá")
    check("a sofa added then: its photo, not the city", "foto del sofá" in text(said) and "ciudad" not in text(said))

    print("=== 9. a sofa and the windows: the sofa asked about, the windows to a specialist at once")
    p = next(phones)
    said, told = customer(p, "Hola, quiero limpiar un sofá y las ventanas")
    check("one reply: the sofa's questions, then the specialist", len(said) == 1 and "foto del sofá" in said[0]
          and "¿En qué ciudad se encuentra?" in said[0] and said[0].split("\n")[-1] == FOR_THE_REST)
    check("staff told of the windows now", len(told) == 1 and "otro trabajo: las ventanas" in told[0] and "sofá:" not in told[0])
    said, told = customer(p, "En Córdoba capital", "Es de 3 plazas sin chaise longue")
    check("the sofa goes on: its photo, nothing more about the specialist", "especialista" not in text(said) and not told
          and "foto" in text(said))
    said, told = customer(p, "[foto]")
    check("complete: the usual closing", said[-1] == CLOSING)
    check("the same request, with both - its price without the windows",
          len(told) == 1 and len(stored(p)["requests"]) == 1 and "sofá: 3 plazas" in told[0] and "otro trabajo: las ventanas" in told[0]
          and "el cliente ha añadido sofá" in told[0] and "Precio sugerido: 120 €" in told[0] and "no está incluido en el precio" in told[0])

    print("=== 10. the same with everything in one go: the closing, then the specialist")
    p = next(phones)
    said, told = customer(p, f"{SOFA}, y también limpiar las ventanas", "[foto]")
    check("the closing and the method text, then 'Para lo demás...'", CLOSING in said and said[-1] == FOR_THE_REST)
    check("one notice, with both", len(told) == 1 and "sofá: 3 plazas" in told[0] and "otro trabajo: las ventanas" in told[0])

    print("=== 11. asked for once staff have the sofa - and its price was sent")
    p = next(phones)
    customer(p, SOFA, "[foto]")
    staff_write(p, "El precio de la limpieza del sofá sería de 120 €")
    pause_over(p)
    said, told = customer(p, "¿Y limpian ventanas?")
    check("a specialist; added to the request, staff told", said == [SPECIALIST] and len(told) == 1 and len(stored(p)["requests"]) == 1)
    check("the price they were sent still stands", stored(p)["requests"][-1]["status"] == "price_sent"
          and stored(p)["requests"][-1]["price"]["approved"] == 120)
    said, _ = customer(p, "Vale, adelante con el sofá")
    check("their yes is the sofa's: when", "¿Para cuándo lo necesitaría?" in text(said)
          and stored(p)["requests"][-1]["status"] == "accepted")

    p = next(phones)
    customer(p, SOFA, "[foto]")
    staff_write(p, "El precio de la limpieza del sofá sería de 120 €")
    staff_write(p, "/bot")
    said, told = customer(p, "¿Y limpian ventanas?")
    check("the sofa's request closed, its price not answered: one of their own for the windows", said == [SPECIALIST]
          and len(told) == 1 and len(stored(p)["requests"]) == 2 and "sofá:" not in told[0])
    said, told = customer(p, "Vale, adelante con el sofá")
    check("the yes is still the sofa's, not a new sofa", said == ["Muy bien.\n¿Para cuándo lo necesitaría?"]
          and [r["status"] for r in stored(p)["requests"]] == ["accepted", "pending_price_review"] and "sofá" in told[0])
    said, told = customer(p, "Para el viernes")
    check("and so is the day", "Vamos a revisar disponibilidad" in text(said) and "viernes" in stored(p)["requests"][0]["when_needed"]
          and not stored(p)["requests"][1]["when_needed"] and "sofá" in told[0])
    said, _ = customer(p, "¿Qué día pueden venir?")
    check("asked about the day again: neither '¿Para cuándo...?' nor 'Vamos a revisar disponibilidad' once more",
          said == ["Lo consultaremos y en breve le responderemos."])
    staff_write(p, "Le esperamos el viernes a las 10")
    said, told = customer(p, "Vale, de acuerdo")
    check("the day staff give is the sofa's: an ok to it is theirs", not said and not told and stored(p)["requests"][0].get("date_by_staff")
          and not stored(p)["requests"][1].get("date_by_staff"))

    print("=== 12. asked for right after our photo question: not asked again")
    p = next(phones)
    customer(p, "Quiero limpiar un sofá en Córdoba capital")
    said, told = customer(p, "Y también quiero limpiar las ventanas")
    check("the specialist only", said == [SPECIALIST] and len(told) == 1 and stored(p)["stage"] == "collecting")

    print("=== 13. other trades")
    p = next(phones)
    said, told = customer(p, "¿Cuánto cuesta tapizar un sofá?")
    check("tapizar isn't cleaning: no photo asked for", said == [SPECIALIST] and "otro trabajo: tapizar un sofá" in told[0]
          and [b["service"] for b in stored(p)["services"]] == ["other"])

    print("=== 14. a job that takes in the whole place: its windows, the curtains the bugs are in")
    p = next(phones)
    said, told = customer(p, "Necesito una limpieza de fin de obra de un piso, con las ventanas y el suelo")
    check("the windows of an end-of-works cleaning are part of it", said and "especialista" not in text(said) and not told
          and [b["service"] for b in stored(p)["services"]] == ["post_construction"])
    customer(p, "Hay que limpiar también los cristales y la cocina")
    check("also when they're told later: a note on it", not [b for b in stored(p)["services"] if b["service"] == "other"]
          and "los cristales y la cocina" in stored(p)["services"][0]["notes"])

    print("=== 15. staff writing: the bot says nothing, and the windows go with the sofa, once")
    p = next(phones)
    customer(p, "Hola")
    staff_write(p, "Buenas tardes, ¿en qué le ayudo?")
    said, told = customer(p, "Quiero limpiar un sofá en Córdoba capital y las ventanas")
    check("silence, no notice yet", not said and not told)
    said, told = customer(p, "Es de 3 plazas sin chaise longue", "[foto]")
    check("one notice with both", not said and len(told) == 1 and "sofá: 3 plazas" in told[0] and "otro trabajo: las ventanas" in told[0])
    p = next(phones)
    customer(p, "Hola")
    staff_write(p, "Buenas tardes, ¿en qué le ayudo?")
    said, told = customer(p, "Busco trabajo")
    check("a job: silence, noted", not said and not told and stored(p)["job_seeker_at"])

    print("=== 16. a file that isn't a photo")
    p = next(phones)
    said, _ = customer(p, "[pdf:plano.pdf]")
    check("nothing known: can't open it, what do they need", said == ["Disculpe, en este momento no puedo abrir el archivo.\n"
                                                                        "¿Me podría escribir qué necesita, por favor?"])
    said, _ = customer(p, SOFA)
    check("what they write then: the request, still waiting for the photo", "foto del sofá" in text(said))
    said, _ = customer(p, "[pdf:medidas.pdf]")
    check("mid-request: it isn't the photo", stored(p)["photos"] == 0 and "no puedo abrir el archivo" in text(said)
          and stored(p)["stage"] == "collecting")
    said, told = customer(p, "[foto]")
    check("the card names them - and has its price", told and "sin abrir, en el chat: plano.pdf, medidas.pdf" in told[0]
          and "Precio sugerido: 120 €" in told[0])
    said, told = customer(p, "[pdf:factura.pdf]")
    check("with staff: passed on", said == ["¡Gracias! Lo tendremos en cuenta."] and not told
          and stored(p)["requests"][-1]["files"] == ["plano.pdf", "medidas.pdf", "factura.pdf"])
    said, _ = customer(next(phones), "[pdf:sofa.pdf|¿Cuánto me costaría limpiar este sofá?]")
    check("what they wrote with it is the message", "foto del sofá" in text(said))
    p = next(phones)
    customer(p, SOFA)
    said, told = customer(p, "[foto como archivo]")
    check("a photo sent as a file is the photo", told and CLOSING in text(said) and stored(p)["requests"][-1]["photos"] == 1)

    print("=== 17. the last photo and a question, sent together: answered, and the request goes to staff")
    p = next(phones)
    customer(p, SOFA)
    said, told = customer(p, "[foto]", "¿Qué métodos de pago aceptan?")
    check("the answer first, then the closing", "pago" in said[0] and said[-1] == CLOSING)
    check("staff told", len(told) == 1 and stored(p)["stage"] == "ready")

    # ---- the AI's readings, faked (ai_extract's JSON) - its other calls stay off
    asked = []
    ANSWERS = {
        "Soy Laura y me dedico a las tapicerías, me encantaría formar parte de SR Cleaner": {"empleo": True, "servicios": []},
        "De sofás y colchones sé bastante": {"empleo": True, "servicios": []},
        "¿Y me limpiaríais las sillas del coche?": {"pregunta": True, "servicios": [
            {"servicio": "other", "datos": {"what": "las sillas del coche"}, "notas": None}]},
        "¿Os encargáis de escaparates?": {"pregunta": True, "servicios": [{"servicio": "other", "datos": {}, "notas": None}]},
        "¿Y los cojines sueltos del sofá también se limpian?": {"pregunta": True, "servicios": [
            {"servicio": "other", "datos": {"what": "los cojines sueltos del sofá"}, "notas": None}]},
        "¿Limpian locales comerciales?": {"pregunta": True, "servicios": [
            {"servicio": "other", "datos": {"what": "locales comerciales"}, "notas": None}]},
        "Tengo chinches en la cama y en las cortinas": {"servicios": [
            {"servicio": "bedbugs", "datos": {}, "notas": None}, {"servicio": "other", "datos": {"what": "las cortinas"}, "notas": None}]},
        "Un sofá de 3 plazas en Bilbao": {"ciudad": "Bilbao", "provincia": "Bizkaia", "servicios": [
            {"servicio": "sofa", "datos": {"quantity": 1, "seats": 3}, "notas": None}]},
        "Y las ventanas, y el horno": {"servicios": [{"servicio": "other", "datos": {"what": "las ventanas"}, "notas": None},
                                                     {"servicio": "other", "datos": {"what": "el horno"}, "notas": None}]},
    }

    async def fake_extract(user_text, known, last_asked):
        asked.append((user_text, known, last_asked))
        return ANSWERS.get(user_text)

    picks = []

    async def fake_pick(user_text, topic, strict, about="", quoting=False):
        """The AI's choice of an FAQ entry: the cushions' - none for anything else."""
        picks.append(about)
        return get_entry_by_id("los-cojines-y-respaldos-sueltos-tambien") if "cojines" in about else None

    with patch.object(main.ai_match, "ai_extract", fake_extract):
        print("=== 18. the AI tells a job from a customer, whatever the words - told they've written about one before")
        p = next(phones)
        said, _ = customer(p, "Soy Laura y me dedico a las tapicerías, me encantaría formar parte de SR Cleaner")
        check("where to send the CV", said == [jobs.SEND_CV])
        said, _ = customer(p, "De sofás y colchones sé bastante")
        check("no sofa or mattress to clean, nothing said again", said == [] and not stored(p)["services"])
        check("the AI knew they're looking for work", jobs.CONTEXT.strip() in asked[-1][1] and jobs.CONTEXT.strip() not in asked[0][1])

        print("=== 19. the AI's 'other': car seats aren't chairs, two entries are one job")
        p = next(phones)
        said, told = customer(p, "¿Y me limpiaríais las sillas del coche?")
        check("a specialist - no chairs to ask about", said == [SPECIALIST] and "otro trabajo: las sillas del coche" in told[0]
              and [b["service"] for b in stored(p)["services"]] == ["other"])
        said, told = customer(next(phones), "¿Os encargáis de escaparates?")
        check("not put into words: their message", said == [SPECIALIST] and "otro trabajo: ¿Os encargáis de escaparates?" in told[0])
        with patch.object(main, "_ai_fallback_entry", fake_pick), patch.object(main.ai_match, "is_configured", lambda: True):
            said, told = customer(next(phones), "¿Y los cojines sueltos del sofá también se limpian?")
            check("a question the FAQ answers: the client's own answer - looked for once", "Desmontamos todos los cojines" in text(said)
                  and "especialista" not in text(said) and not told and picks == ["los cojines sueltos del sofá"])
            said, told = customer(next(phones), "¿Limpian locales comerciales?")
            check("not one about the sofas of such a place, whose words it has", said == [SPECIALIST]
                  and "otro trabajo: locales comerciales" in told[0])
        p = next(phones)
        said, told = customer(p, "Tengo chinches en la cama y en las cortinas")
        check("where the bugs are isn't another job", "especialista" not in text(said) and not told
              and [b["service"] for b in stored(p)["services"]] == ["bedbugs"])
        p = next(phones)
        said, told = customer(p, "Un sofá de 3 plazas en Bilbao", "Y las ventanas, y el horno")
        check("the sofa's photo, and the specialist for the rest", len(said) == 1 and "foto del sofá" in said[0]
              and said[0].endswith(FOR_THE_REST) and "otro trabajo: las ventanas; el horno" in told[0])

        print("=== 20. each message is read once")
        asked.clear()
        p = next(phones)
        customer(p, "Un sofá de 3 plazas en Bilbao")
        check("a first message", len(asked) == 1)
        customer(p, "Y las ventanas, y el horno")
        check("mid-request", len(asked) == 2)
        asked.clear()
        customer(next(phones), "Hola")
        customer(next(phones), "Hola, una consulta")
        customer(next(phones), "Quería información")
        check("a greeting, a question announced, 'quería información': not read", not asked)
        customer(next(phones), "Algo que la IA no contesta, un colchón en Bilbao")
        check("the AI down: asked once, the local rules then", len(asked) == 1)

print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok and not errors else "SOME CHECKS FAILED")
