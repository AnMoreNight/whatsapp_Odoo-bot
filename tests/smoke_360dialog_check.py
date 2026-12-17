"""Smoke test of the 360dialog number through its webhook (local rules, no AI, Odoo off,
WhatsApp sends patched): intake, photo, the price staff send from the WhatsApp Business App
(an echo), the customer's yes. Run: python tests/smoke_360dialog_check.py"""
import itertools, os, sys, tempfile, time

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BOT); sys.path.insert(0, BOT)
DB = os.path.join(tempfile.gettempdir(), "bot_smoke_360dialog.db")
for s in ("", "-wal", "-shm"):
    if os.path.exists(DB + s): os.remove(DB + s)
os.environ.update(DATABASE_PATH=DB, REPLY_WAIT_SECONDS="0", PHOTO_ANALYSIS="false", OPENAI_API_KEY="",
                  STAFF_NOTIFY_NUMBERS="34600000999", STAFF_NOTIFY_TEMPLATE="", STAFF_NOTIFY_PHOTO_TEMPLATE="",
                  STAFF_EXTRA_PHOTO_TEMPLATE="", STAFF_DATE_TEMPLATE="", ODOO_URL="", ODOO_API_KEY="", NEXT_DAY_REMINDER="false")

import logging
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import main, store

logging.getLogger().handlers.clear()
_log = logging.getLogger("faq-bot"); _log.handlers, _log.propagate = [], False
errors = []
class _Err(logging.Handler):
    def emit(self, r):
        if r.levelno >= logging.ERROR: errors.append(r.getMessage())
_log.addHandler(_Err())

client, ids, sent, staff_sent = TestClient(main.app), itertools.count(1), [], []
client.__enter__()
P = "34611900001"


def customer(body):
    m = {"from": P, "id": f"m{next(ids)}", "timestamp": str(time.time())}
    m.update(type="image", image={"id": f"img{next(ids)}", "mime_type": "image/jpeg"}) if body == "[foto]" \
        else m.update(type="text", text={"body": body})
    before = len(sent)
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "messages", "value": {
        "contacts": [{"profile": {"name": "Ana"}}], "messages": [m]}}]}]})
    time.sleep(0.3)
    print(f"  C: {body}\n  B: {' | '.join(x.replace(chr(10), ' / ')[:90] for x in sent[before:]) or '(silencio)'}")
    return sent[before:]


def staff(body):
    client.post("/webhook/sandbox", json={"entry": [{"changes": [{"field": "smb_message_echoes", "value": {
        "message_echoes": [{"to": P, "type": "text", "text": {"body": body}}]}}]}]})
    time.sleep(0.3)
    print(f"  STAFF: {body}")


ok = True
def check(label, condition):
    global ok
    ok = ok and bool(condition)
    print(f"  {'OK ' if condition else 'FAIL'} {label}")


with patch.object(main, "send_text_message", lambda ch, to, body: sent.append(body) or "wamid.x"), \
     patch("app.staff.send_text_message", lambda ch, to, body: staff_sent.append(body) or "wamid.x"), \
     patch.object(main, "mark_as_read", lambda *a: None):
    r = customer("Quiero limpiar un sofá de 3 plazas sin chaise en Sevilla capital")
    check("the photo question", r and "foto del sofá" in r[0])
    r = customer("[foto]")
    check("closing + method text, staff told", any("método de trabajo" in x for x in r) and staff_sent)
    staff("Serían 90 €")
    req = store.load_conversation(P)["requests"][-1]
    check("staff's price read, bot paused", req["status"] == "price_sent" and store.load_conversation(P)["human_active_at"])
    r = customer("Vale, adelante")
    check("the yes: '¿Para cuándo lo necesitaría?'", r and "¿Para cuándo lo necesitaría?" in r[-1])

print()
print("errors:", errors or "none")
print("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
