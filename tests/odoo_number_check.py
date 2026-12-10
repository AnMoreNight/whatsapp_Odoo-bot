"""The older number answered through Odoo (app/odoo_channel.py), against a fake Odoo 19
(httpx.MockTransport, sync and async): messages in Odoo -> the bot -> replies posted into
the Odoo chat; staff writing from Odoo pause it; notices go out from the 360dialog number.
Nothing reaches the real Odoo or WhatsApp. Run: python tests/odoo_number_check.py"""
import asyncio, base64, itertools, json, os, sys, tempfile, threading, time

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BOT); sys.path.insert(0, BOT)
DB = os.path.join(tempfile.gettempdir(), "bot_odoo_number_check.db")
for s in ("", "-wal", "-shm"):
    if os.path.exists(DB + s): os.remove(DB + s)
WAIT = 0.4
os.environ.update(DATABASE_PATH=DB, REPLY_WAIT_SECONDS=str(WAIT), PHOTO_ANALYSIS="false", OPENAI_API_KEY="",
                  STAFF_NOTIFY_NUMBERS="34600000999", STAFF_NOTIFY_TEMPLATE="", STAFF_NOTIFY_PHOTO_TEMPLATE="",
                  STAFF_EXTRA_PHOTO_TEMPLATE="", STAFF_DATE_TEMPLATE="", ODOO_URL="https://fake-odoo.test",
                  ODOO_DB="sr-cleaner", ODOO_API_KEY="test-key", HUMAN_PAUSE_MINUTES="60", ODOO_STAFF_CHAT_DAYS="7")

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import httpx
from app import channels, main, odoo, odoo_channel, odoo_sync, store
from app.channels import Channel

logging.getLogger().handlers.clear()
_log = logging.getLogger("faq-bot"); _log.handlers, _log.propagate = [], False
errors = []
class _Err(logging.Handler):
    def emit(self, r):
        if r.levelno >= logging.ERROR: errors.append(r.getMessage())
_log.addHandler(_Err())

ACC = 4
OLD = Channel(id="odoo-old", label="Número antiguo (Odoo)", api_key="", phone_number="+34644307935",
              api_base_url="", send_read_receipts=False, provider="odoo", odoo_account_id=ACC, notify_via="new-360")
NEW = Channel(id="new-360", label="Número nuevo", api_key="x", phone_number="+34634016266",
              api_base_url="https://waba-v2.360dialog.io", send_read_receipts=False)
channels._CHANNELS[OLD.id] = OLD
channels._CHANNELS[NEW.id] = NEW

# ---- a fake Odoo -----------------------------------------------------------------------------
ids = itertools.count(1000)
WA, MAIL, ATT, CHAT = {}, {}, {}, {}
BOT_PARTNER, STAFF_PARTNER = 3, 3  # one Odoo user: the bot posts as the same user staff use
posted = []  # (chat id, html) the bot posted


def now_utc(delta_days=0):
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).strftime("%Y-%m-%d %H:%M:%S")


def chat_for(number):
    for c in CHAT.values():
        if c["whatsapp_number"] == number:
            return c["id"]
    i = next(ids); CHAT[i] = {"id": i, "channel_type": "whatsapp", "wa_account_id": ACC, "whatsapp_number": number}
    return i


def customer_writes(number, text="", attachment=None, days=0):
    """`attachment`: True for a photo, or a PDF's name."""
    chat = chat_for(number)
    mail = next(ids)
    att_ids = []
    if attachment:
        a = next(ids); ATT[a] = {"id": a, "mimetype": "image/jpeg" if attachment is True else "application/pdf",
                                 "name": "foto.jpg" if attachment is True else attachment,
                                 "datas": base64.b64encode(b"\xff\xd8photo").decode()}
        att_ids = [a]
    MAIL[mail] = {"id": mail, "body": f"<p>{text}</p>" if text else "", "attachment_ids": att_ids, "res_id": chat,
                  "author_id": [50, "Ana Cliente"]}
    w = next(ids)
    WA[w] = {"id": w, "wa_account_id": ACC, "message_type": "inbound", "mobile_number": "+" + number,
             "mail_message_id": [mail, "x"], "create_date": now_utc(days), "body": MAIL[mail]["body"], "state": "received"}
    return w


def staff_writes(number, text, days=0):
    chat = chat_for(number)
    mail = next(ids); MAIL[mail] = {"id": mail, "body": f"<p>{text}</p>", "attachment_ids": [], "res_id": chat,
                                    "author_id": [STAFF_PARTNER, "Sr Cleaner"]}
    w = next(ids)
    WA[w] = {"id": w, "wa_account_id": ACC, "message_type": "outbound", "mobile_number": "+" + number,
             "mail_message_id": [mail, "x"], "create_date": now_utc(days), "body": f"<p>{text}</p>", "state": "sent"}


def matches(rec, domain):
    for field, op, value in domain:
        have = rec.get(field)
        if isinstance(have, list) and have and isinstance(have[0], int) and field != "attachment_ids":
            have = have[0]
        if op == "=" and have != value: return False
        if op == ">" and not (have or 0) > value: return False
        if op == ">=" and not (have or "") >= value: return False
    return True


TABLES = {"whatsapp.message": WA, "mail.message": MAIL, "ir.attachment": ATT, "discuss.channel": CHAT}


def handler(request: httpx.Request) -> httpx.Response:
    model, method = request.url.path.split("/")[3:5]
    body = json.loads(request.content or b"{}")
    assert request.headers["authorization"] == "bearer test-key"
    table = TABLES.get(model, {})
    if method == "search_read":
        found = sorted((r for r in table.values() if matches(r, body["domain"])), key=lambda r: r["id"],
                       reverse=body.get("order", "").endswith("desc"))
        found = found[:body.get("limit") or None]
        return httpx.Response(200, json=[{f: r.get(f) for f in body["fields"]} | {"id": r["id"]} for r in found])
    if method == "search_count":
        return httpx.Response(200, json=sum(matches(r, body["domain"]) for r in table.values()))
    if method == "read":
        return httpx.Response(200, json=[{f: table[i].get(f) for f in body["fields"]} | {"id": i} for i in body["ids"] if i in table])
    if model == "discuss.channel" and method == "message_post":
        assert body["body_is_html"] is True and body["message_type"] == "whatsapp_message"
        chat = body["ids"][0]
        mail = next(ids); MAIL[mail] = {"id": mail, "body": body["body"], "attachment_ids": [], "res_id": chat,
                                        "author_id": [BOT_PARTNER, "Sr Cleaner"]}
        w = next(ids)
        WA[w] = {"id": w, "wa_account_id": ACC, "message_type": "outbound", "mobile_number": "+" + CHAT[chat]["whatsapp_number"],
                 "mail_message_id": [mail, "x"], "create_date": now_utc(), "body": body["body"], "state": "sent"}
        posted.append((chat, body["body"]))
        return httpx.Response(200, json=mail)
    return httpx.Response(400, json={"message": f"unexpected {model}.{method}"})


odoo._transport = httpx.MockTransport(handler)
odoo._sync_transport = httpx.MockTransport(handler)

# ---- the bot, on a loop of its own (the app's, in production) --------------------------------
loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
staff_sent = []


def poll():
    before = len(posted)
    asyncio.run_coroutine_threadsafe(odoo_channel.poll_once(OLD, main._handle_customer_message, main._handle_agent_echo), loop).result()
    time.sleep(WAIT + 0.6)
    return [html for _, html in posted[before:]]


def text(html):
    return odoo_channel.text_of(html)


def conv(number):
    return store.load_conversation(number) or {}


ok = True
def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(f"  {'OK ' if condition else 'FAIL'} {label}")


with patch("app.staff.send_text_message", lambda ch, to, body: staff_sent.append((ch.id, to, body)) or "wamid.x"), \
     patch("app.staff.send_template_message", lambda ch, to, *a, **k: staff_sent.append((ch.id, to, "template")) or True), \
     patch.object(odoo_sync, "_queue", lambda *a, **k: None):

    print("=== 1. what was in Odoo before the bot started reading isn't answered")
    customer_writes("34611000001", "Hola, ¿tienen hueco mañana?")
    r = poll()
    check("nothing posted", r == [])

    print("=== 2. a new customer: the bot answers in the Odoo chat")
    P = "34611000002"
    customer_writes(P, "Quiero limpiar un sofá de 3 plazas sin chaise en Sevilla capital")
    r = poll()
    print("   bot:", [text(x) for x in r])
    check("the photo question posted into their chat", r and "foto del sofá" in text(r[0]))
    check("line breaks as <br/>, *bold* as HTML bold (Odoo's window shows asterisks as typed)",
          odoo_channel.html_of("a\n*b* 3*2") == "a<br/><b>b</b> 3*2")
    check("Odoo's bold read back as WhatsApp's *bold*", text("<p>🚨 <b>Lavado Premium</b>✨</p>") == "🚨 *Lavado Premium*✨")
    r = poll()
    check("its own reply isn't taken for staff writing (no pause)", conv(P).get("human_active_at") is None and r == [])

    print("=== 3. the photo, from Odoo's attachment: the request reaches staff - from the 360dialog number")
    customer_writes(P, attachment=True)
    r = poll()
    print("   bot:", [text(x)[:70] for x in r])
    check("the closing and the method text posted", r and any("método de trabajo" in text(x) for x in r))
    check("staff told from the new number", any(ch == "new-360" and to == "34600000999" for ch, to, _ in staff_sent))
    check("request with staff", conv(P).get("stage") == "ready" and conv(P)["requests"])

    print("=== 4. staff send the price from Odoo: the bot pauses and reads it")
    staff_writes(P, "Serían 90 €")
    poll()
    req = conv(P)["requests"][-1]
    check("paused, price recorded", conv(P).get("human_active_at") and req["status"] == "price_sent" and req["price"]["approved"] == 90)
    customer_writes(P, "Vale, adelante")
    r = poll()
    print("   bot:", [text(x) for x in r])
    check("the yes: '¿Para cuándo lo necesitaría?' (also while staff are writing)", r and "¿Para cuándo lo necesitaría?" in text(r[-1]))
    check("staff told to give a date, from the new number", any(ch == "new-360" and "fecha" in body.lower() for ch, _, body in staff_sent))

    print("=== 5. staff write in Odoo mid-chat: the bot keeps quiet")
    P2 = "34611000003"
    customer_writes(P2, "Hola")
    poll()
    staff_writes(P2, "Buenas, ¿qué necesita?")
    poll()
    customer_writes(P2, "Es para un colchón")
    r = poll()
    check("quiet while staff write", r == [])
    staff_writes(P2, "Le paso con el asistente /bot")
    poll()
    check("/bot hands it back", conv(P2).get("human_active_at") is None)

    print("=== 6. a chat staff already have (wrote this week) isn't the bot's")
    P3 = "34611000004"
    staff_writes(P3, "Le confirmo la cita del jueves", days=-2)
    poll()
    customer_writes(P3, "Perfecto, gracias")
    r = poll()
    check("left to staff", r == [])

    print("=== 7. the client's screenshots (2026-12-10): a CV, a PDF, and work the bot doesn't handle")
    customer_writes("34611000005", "Hola 👋 por acá envío mi currículum por si existe alguna vacante empleo disponible")
    customer_writes("34611000005", attachment="CV Laura Pérez 2026.pdf")
    r = poll()
    print("   bot:", [text(x) for x in r])
    check("one reply: where to send the CV, nothing asked", len(r) == 1 and "remítanos su CV a info@srcleaner.com" in text(r[0])
          and "?" not in text(r[0]) and not conv("34611000005")["requests"])
    customer_writes("34611000006", attachment="CV Laura Pérez 2026.pdf")
    r = poll()
    check("the CV alone: known by the name Odoo gives the file", len(r) == 1 and "remítanos su CV" in text(r[0]))
    customer_writes("34611000007", attachment="plano.pdf")
    r = poll()
    check("another PDF: not a photo", len(r) == 1 and "no puedo abrir el archivo" in text(r[0]) and not conv("34611000007")["photos"])
    told = len(staff_sent)
    customer_writes("34611000008", "Hola, vivo en Basauri. Me gustaría pedir presupuesto para limpiar: 6 ventanas, los muebles de "
                                   "la cocina por fuera, el horno y la nevera.")
    r = poll()
    print("   bot:", [text(x) for x in r])
    check("a specialist", len(r) == 1 and text(r[0]).endswith("le paso con un especialista para que le comente al respecto."))
    check("staff told from the new number", any(ch == "new-360" and "6 ventanas" in body for ch, _, body in staff_sent[told:]))

    print("=== 8. Odoo's HTML read as text")
    check("paragraphs and links", text('<p>Hola</p><p>¿Qué tal?<br/>Bien</p>') == "Hola\n¿Qué tal?\nBien"
          and text('<a href="https://x">https://x</a>') == "https://x")

print()
print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
