"""Customers who come back days later (app/returning.py) - the client: "muchos clientes a los dos o
tres días te escriben para decirte que sí quieren el servicio y no queda bien que le pregunte de nuevo
qué quiere lavar". Through the webhook, local rules (no AI), Odoo's contact lookup faked, WhatsApp
sends patched. Run: python tests/returning_customer_check.py"""
import itertools, os, sys, tempfile, time

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BOT); sys.path.insert(0, BOT)
DB = os.path.join(tempfile.gettempdir(), "bot_returning_check.db")
for s in ("", "-wal", "-shm"):
    if os.path.exists(DB + s): os.remove(DB + s)
WAIT = 0.3
os.environ.update(DATABASE_PATH=DB, REPLY_WAIT_SECONDS=str(WAIT), PHOTO_ANALYSIS="false", OPENAI_API_KEY="",
                  STAFF_NOTIFY_NUMBERS="34600000999", STAFF_NOTIFY_TEMPLATE="", STAFF_NOTIFY_PHOTO_TEMPLATE="",
                  STAFF_EXTRA_PHOTO_TEMPLATE="", STAFF_DATE_TEMPLATE="", ODOO_URL="", ODOO_API_KEY="",
                  HUMAN_PAUSE_MINUTES="60", REVIEW_PAUSE_DAYS="1")

import logging
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import main, odoo, returning, store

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
    m = {"from": phone, "id": f"m{next(ids)}", "timestamp": str(time.time())}
    m.update(type="image", image={"id": f"img{next(ids)}", "mime_type": "image/jpeg"}) if body == "[foto]" \
        else m.update(type="text", text={"body": body})
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "messages", "value": {
        "contacts": [{"profile": {"name": "Ana"}}], "messages": [m]}}]}]})


def customer(phone, *bodies):
    """The customer's messages, sent together (one burst) - what the bot says once they stop."""
    before, staff_before = len(sent), len(staff_sent)
    for body in bodies:
        post(phone, body)
    time.sleep(WAIT * 2.5)
    said = sent[before:]
    print(f"  C: {' + '.join(bodies)}\n  B: {' | '.join(x.replace(chr(10), ' / ')[:150] for x in said) or '(silencio)'}")
    for notice in staff_sent[staff_before:]:
        print(f"     [staff: {notice.splitlines()[0][:70]} ...]")
    return said, staff_sent[staff_before:]


def staff(phone, body):
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "smb_message_echoes", "value": {
        "message_echoes": [{"to": phone, "type": "text", "text": {"body": body}}]}}]}]})
    time.sleep(0.2)
    print(f"  STAFF: {body}")


def later(phone, hours):
    """Move the customer's record back in time: `hours` have gone by."""
    data = store.load_conversation(phone)
    shift = hours * 3600
    data["updated"] -= shift
    for key in ("human_active_at",):
        if data.get(key):
            data[key] -= shift
    if data.get("staff_last"):
        data["staff_last"]["at"] -= shift
    for req in data.get("requests", []):  # when staff were told, when we asked, when it was priced...
        for key in ("date_requested", "when_asked", "date_by_staff"):
            for stamp in ("at", "told_at"):
                if (req.get(key) or {}).get(stamp):
                    req[key][stamp] -= shift
        if req["price"].get("approved_ts"):
            req["price"]["approved_ts"] -= shift
        req["created_at"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                          time.localtime(time.mktime(time.strptime(req["created_at"], "%Y-%m-%d %H:%M:%S")) - shift))
    store.save_conversation(phone, data)
    print(f"  ... {hours} h later ...")


def record(phone):
    return store.load_conversation(phone)


ok = True
def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(f"  {'OK ' if condition else 'FAIL'} {label}")


def text(said):
    return "\n".join(said)


def quoted(phone, price_message="Serían 90 €"):
    """A request through the bot: sofa in Sevilla, photo, staff's price."""
    customer(phone, "Quiero limpiar un sofá de 3 plazas sin chaise en Sevilla capital")
    customer(phone, "[foto]")
    if price_message:
        staff(phone, price_message)


# ---- a fake of the client's Odoo, for the contact lookup only ---------------------------------------
CONTACTS = {}  # phone -> res.partner row


class FakeOdoo:
    OdooError = odoo.OdooError
    e164 = staticmethod(odoo.e164)

    @staticmethod
    def is_configured():
        return True

    @staticmethod
    async def search_read(model, domain, fields, limit=None, order=None):
        assert model == "res.partner"
        if domain[0] == "|":  # by phone: ["|", ["phone_sanitized", "=", "+34..."], ["phone", "ilike", ...]]
            return [row for phone, row in CONTACTS.items() if "+" + phone == domain[1][2]]
        return [row for row in CONTACTS.values() if row["id"] == domain[0][2]]


with patch.object(main, "send_text_message", lambda ch, to, body: sent.append(body) or "wamid.x"), \
     patch("app.staff.send_text_message", lambda ch, to, body: staff_sent.append(body) or "wamid.x"), \
     patch.object(main, "mark_as_read", lambda *a: None), \
     patch.object(returning, "odoo", FakeOdoo):

    print("=== 1. no record in the bot (talked to staff before it): 'Hola, sí quiero el servicio'")
    p = next(phones)
    said, told = customer(p, "Hola, sí quiero el servicio")
    check("the date step: '¿Para cuándo lo necesitaría?'", said and "¿Para cuándo lo necesitaría?" in said[-1])
    check("not asked what to clean or where", "¿Qué desea lavar?" not in text(said) and "ciudad" not in text(said))
    check("greeted back", said and said[0].startswith("Buenos días") or said[0].startswith("Buenas"))
    check("staff told to give a date, the earlier chat said", told and "darle fecha" in told[-1]
          and "lo hablaron en el chat" in told[-1])
    req = record(p)["requests"][-1]
    check("a request opened for it: origin chat, accepted", req.get("origin") == "chat" and req["status"] == "accepted")
    said, told = customer(p, "Para el viernes")
    check("their when: 'Vamos a revisar disponibilidad...'", said and "revisar disponibilidad" in said[-1])
    check("staff told again, with the when", told and "viernes" in told[-1])

    print("=== 2. no record: '¿Cuándo podrían venir?'")
    said, told = customer(next(phones), "¿Cuándo podrían venir?")
    check("checking availability + when", said and "revisar disponibilidad" in said[-1] and "¿Para cuándo" in said[-1])
    check("staff told", told)

    print("=== 3. no record, refers back with the item: no photo asked")
    p = next(phones)
    said, told = customer(p, "Hola, le escribí la semana pasada por lo del sofá, ya me decidí")
    check("the date step, no photo question", said and "¿Para cuándo" in said[-1] and "foto" not in text(said))
    check("the request has the sofa", [b["service"] for b in record(p)["requests"][-1]["services"]] == ["sofa"])

    print("=== 4. a new customer's first messages are not 'coming back'")
    said, _ = customer(next(phones), "Quiero limpiar un sofá de 3 plazas sin chaise en Sevilla capital")
    check("a new order: the photo question", said and "foto del sofá" in said[-1])
    said, _ = customer(next(phones), "Buenas tardes")
    check("a greeting from someone new: the intake questions", said and "¿Qué desea lavar?" in said[-1])
    said, told = customer(next(phones), "¿Hacen factura?")
    check("a question for the FAQ: no date step, staff not told", "¿Para cuándo" not in text(said) and not told)
    said, told = customer(next(phones), "Vale")
    check("a bare 'vale': no date step", "¿Para cuándo" not in text(said) and not told)
    said, _ = customer(next(phones), "Buenas, quería información")
    check("asking for information: what to clean", said and "¿Qué desea lavar?" in said[-1])

    print("=== 5. a request through the bot, priced, closed - back 3 days later")
    p = next(phones)
    quoted(p)
    later(p, 72)
    said, _ = customer(p, "Buenas tardes")
    check("greeted, 'Dígame.' - not the intake questions", said and said[-1].endswith("Dígame.")
          and "¿Qué desea lavar?" not in text(said))
    said, told = customer(p, "Sí, quiero el servicio")
    check("the date step", said and "¿Para cuándo lo necesitaría?" in said[-1])
    check("staff told, with the price sent", told and "enviado al cliente: 90 €" in told[-1])

    print("=== 6. price staff sent where the bot couldn't read it (a voice note) - back 3 days later")
    p = next(phones)
    quoted(p, "Le mando un audio con el precio")
    later(p, 72)
    said, told = customer(p, "Vale, adelante")
    check("a yes to it: the date step", said and "¿Para cuándo lo necesitaría?" in said[-1])
    check("staff told the bot doesn't have the price", told and "el bot no lo tiene" in told[-1])
    check("recorded as accepted", record(p)["requests"][-1]["status"] == "accepted")

    print("=== 7. back weeks later for something new: the city isn't asked again")
    p = next(phones)
    quoted(p)
    later(p, 20 * 24)
    said, _ = customer(p, "Hola, ahora quiero limpiar un colchón de 135")
    check("no '¿En qué ciudad...?'", said and "ciudad" not in text(said) and "foto del colchón" in said[-1])
    said, told = customer(p, "[foto]")
    check("staff's card: the place we knew, said so", told and "Sevilla" in told[-1] and "(de su solicitud anterior)" in told[-1])

    print("=== 8. ... unless they say another place")
    p = next(phones)
    quoted(p)
    later(p, 20 * 24)
    customer(p, "Quiero limpiar un colchón de 135 en Málaga capital")
    said, told = customer(p, "[foto]")
    check("their new place on the card, not the old one", told and "Málaga" in told[-1]
          and "solicitud anterior" not in told[-1])

    print("=== 9. a client from before the bot, in Odoo (city and address there)")
    p = next(phones)
    CONTACTS[p] = {"id": 501, "city": "Sevilla", "zip": False, "street": "Calle Feria 10", "street2": False,
                   "state_id": [1, "Sevilla (ES)"], "create_date": "2025-04-02 10:00:00"}
    said, _ = customer(p, "Buenas tardes")
    check("known: 'Dígame.'", said and said[-1].endswith("Dígame."))
    said, _ = customer(p, "Quiero limpiar un colchón de 135")
    check("no city question", said and "ciudad" not in text(said) and "foto del colchón" in said[-1])
    said, told = customer(p, "[foto]")
    check("card: from their Odoo contact, with the address", told and "(de su ficha de Odoo)" in told[-1]
          and "Calle Feria 10" in told[-1])

    print("=== 10. a contact Odoo made at their first message (the old number) isn't a client from before")
    p = next(phones)
    CONTACTS[p] = {"id": 502, "city": False, "zip": False, "street": False, "street2": False, "state_id": False,
                   "create_date": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}
    said, _ = customer(p, "Buenas tardes")
    check("new: the intake questions", said and "¿Qué desea lavar?" in said[-1])

    print("=== 11. staff priced it by hand (no request in the bot), the customer says yes hours later")
    p = next(phones)
    staff(p, "Hola Ana, la limpieza del sofá serían 90 €, ¿le parece bien?")
    later(p, 2)
    said, told = customer(p, "Sí")
    check("the date step", said and "¿Para cuándo lo necesitaría?" in said[-1])
    req = record(p)["requests"][-1]
    check("staff's price on the request", req["price"].get("approved") == 90)
    check("staff told: price sent, accepted", told and "enviado al cliente: 90 € - aceptado" in told[-1])

    print("=== 12. staff gave the day by hand: the customer's yes is theirs")
    p = next(phones)
    staff(p, "Perfecto, le esperamos el martes a las 10")
    later(p, 2)
    said, told = customer(p, "Vale, adelante")
    check("no '¿Para cuándo...?', nobody told to give a date", "¿Para cuándo" not in text(said) and not told)

    print("=== 13. staff writing to them right now: the bot stays out")
    p = next(phones)
    staff(p, "Hola, ¿qué tal? Le comento lo del presupuesto")
    said, told = customer(p, "Sí, quiero el servicio")
    check("silence", not said and not told)

    print("=== 14. greeting and the yes sent together: one reply")
    p = next(phones)
    said, _ = customer(p, "Buenas tardes", "Sí, quiero el servicio")
    check("one reply: greeting + date step", len(said) == 1 and said[0].startswith("Buenas tardes")
          and "¿Para cuándo lo necesitaría?" in said[0])
    check("no 'Dígame.', no '¿Qué desea lavar?'", "Dígame" not in text(said) and "¿Qué desea lavar?" not in text(said))

    print("=== 15. a known customer's greeting and a new item together: the item's question, not 'Dígame.'")
    p = next(phones)
    quoted(p)
    later(p, 72)
    said, _ = customer(p, "Buenas tardes", "Quiero limpiar un colchón de 135")
    check("the photo question", said and "foto del colchón" in said[-1] and "Dígame" not in text(said))

    print("=== 16. said yes before, never got a day - back 3 days later")
    p = next(phones)
    quoted(p)
    customer(p, "Vale, adelante")
    later(p, 72)
    said, told = customer(p, "Hola, sigo queriendo el servicio")
    check("the date step again", said and "¿Para cuándo" in said[-1] or "revisar disponibilidad" in text(said))
    check("staff told again", told)

    print("=== 17. turned it down, then changed their mind")
    p = next(phones)
    quoted(p)
    customer(p, "No, me parece caro")
    later(p, 72)
    said, told = customer(p, "Al final sí, adelante")
    check("the date step", said and "¿Para cuándo lo necesitaría?" in said[-1])
    check("recorded as accepted", record(p)["requests"][-1]["status"] == "accepted")

    print("=== 18. 'No quiero el servicio' isn't a yes")
    p = next(phones)
    quoted(p)
    said, told = customer(p, "No quiero el servicio, gracias")
    check("turned down", record(p)["requests"][-1]["status"] == "rejected" and "¿Para cuándo" not in text(said))

print()
print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
