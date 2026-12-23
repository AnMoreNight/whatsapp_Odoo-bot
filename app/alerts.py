"""What goes wrong, for the admin panel and for staff - the client (2026-12-22): "Aviso si algo falla: número desconectado o IA
sin saldo".

- "ai": OpenAI refuses the bot - no credit left (429, insufficient_quota), the key expired or was revoked (401) - or doesn't
  answer. The bot goes on with its local rules, which read less: the client has to know.
- "number:<channel>": 360dialog refuses the number's key (401/403: revoked, or the number disconnected) or can't be reached.
- "health:<channel>": WhatsApp says the number can't send (its health status, BLOCKED - asked every half hour: app/whatsapp.py
  watch_health), even with nothing to send through it: a number cut off gets no messages, so the bot sends none.
- "delivery:<channel>": WhatsApp takes the number's messages and doesn't deliver them - on 360dialog, a failed status with a code of
  the number's own (account locked, payment...); in Odoo, an account error, or the latest three to two customers or more failed.
- "odoo:<channel>": the number in Odoo can't be read (Odoo down, its key expired).

Each is reported where it happens (app/ai_match.py, app/whatsapp.py, app/odoo_channel.py, app/main.py) and shown in the panel while it
lasts: it's over once it works again (clear), or with no failure for a while (_QUIET_SECONDS) - and stays in the list as over. When
staff were told is kept: one that comes and goes isn't told more than every six hours. Staff are told by WhatsApp when one starts - at most every six hours
for the same one -, as the template "aviso_bot" from whichever working number has it approved (app/templates.py), else in words
from the number they wrote to within the 24 hours (WhatsApp delivers nothing else). One nobody could be told is tried again every
half hour while it lasts. Kept in the database (bot_state "alerts"): a restart doesn't hide them."""

import asyncio
import json
import logging
import time
from typing import Dict, List, Optional

from app import background, store
from app.config import settings

logger = logging.getLogger("faq-bot")

_KEY = "alerts"
_loop: Optional[asyncio.AbstractEventLoop] = None  # the bot's (start): a report from a worker thread is handed to it
_keys: Optional[set] = None  # the keys stored - clearing one that isn't costs nothing: every message sent clears its number's
_QUIET_SECONDS = 3 * 3600  # no failure for this long: over
_TELL_AGAIN_SECONDS = 6 * 3600
_TRY_AGAIN_SECONDS = 1800  # nobody could be told (no template approved, nobody wrote within the 24 hours): tried again this often
_OPEN_SECONDS = 24 * 3600 - 600  # since a staff member's last message to a number: words from it still reach them
TEMPLATE = {"name": "aviso_bot", "text": "Aviso del bot de WhatsApp: {problema}. Puede ver más en el panel de administración."}


def start() -> None:
    """At startup, in the event loop (app/main.py)."""
    global _loop
    _loop = asyncio.get_running_loop()


def _on_loop(function, *args) -> None:
    """The database is the event loop's (app/store.py): a report from any other thread is handed to it."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if _loop is not None and _loop.is_running():
            _loop.call_soon_threadsafe(function, *args)
            return
    function(*args)


def _load() -> Dict[str, dict]:
    global _keys
    try:
        found = json.loads(store.get_state(_KEY) or "{}")
    except ValueError:
        found = {}
    found = found if isinstance(found, dict) else {}
    _keys = {key for key, alert in found.items() if not _over(alert)}
    return found


def _over(alert: dict) -> bool:
    """It worked again after its last failure (clear)."""
    return (alert.get("over_at") or 0) >= (alert.get("last_at") or 0)


def _save(alerts: Dict[str, dict]) -> None:
    global _keys
    store.set_state(_KEY, json.dumps(alerts, ensure_ascii=False))
    _keys = {key for key, alert in alerts.items() if not _over(alert)}


def report(key: str, title: str, detail: str = "") -> None:
    """Something failed: `title` in the client's words ("La IA no tiene saldo"), `detail` what was answered."""
    _on_loop(_report, key, title, detail)


def _report(key: str, title: str, detail: str) -> None:
    now = time.time()
    alerts = _load()
    alert = alerts.get(key) or {}
    starts = not alert or _over(alert) or now - alert.get("last_at", 0) > _QUIET_SECONDS
    alert = {"title": title, "detail": detail[:300], "first_at": now if starts else alert.get("first_at", now), "last_at": now,
             "count": 1 if starts else alert.get("count", 0) + 1, "told_at": alert.get("told_at"), "tried_at": alert.get("tried_at")}
    try:
        asyncio.get_running_loop()
        running = True
    except RuntimeError:  # no loop running (a script): the panel shows it - nobody is told, nor tried
        running = False
    # told_at: when staff got it; tried_at: when it was last tried - it may reach nobody
    tell = running and now - (alert.get("told_at") or 0) > _TELL_AGAIN_SECONDS and now - (alert.get("tried_at") or 0) > _TRY_AGAIN_SECONDS
    if tell:
        alert["tried_at"] = now
    alerts[key] = alert
    _save(alerts)
    if starts:
        logger.error("ALERT %s: %s - %s", key, title, detail[:300])
    if tell:
        background.run_alongside(_tell_staff(key, title))  # kept there until sent


def clear(key: str) -> None:
    """It works again."""
    if _keys is None or key in _keys:
        _on_loop(_clear, key)


def _clear(key: str) -> None:
    alerts = _load()
    alert = alerts.get(key)
    if alert is not None and not _over(alert):
        alert["over_at"] = time.time()  # kept: when staff were told still counts if it fails again
        _save(alerts)
        logger.info("alert %s over", key)


def active(now: Optional[float] = None) -> List[dict]:
    """What's failing now, the latest first."""
    now = time.time() if now is None else now
    return sorted(({"key": key, **alert} for key, alert in _load().items()
                   if not _over(alert) and now - alert.get("last_at", 0) <= _QUIET_SECONDS), key=lambda alert: -alert["last_at"])


def history(limit: int = 20) -> List[dict]:
    return sorted(({"key": key, **alert} for key, alert in _load().items()), key=lambda alert: -alert["last_at"])[:limit]


async def _tell_staff(key: str, title: str) -> None:
    """The alert to staff's numbers, from a number that works: its approved template from any of them first; else in words, from
    the number the staff member wrote to within the 24 hours - from any other, WhatsApp takes the words and never delivers them."""
    from app import conversation as conversations, templates
    from app.channels import all_channels
    from app.whatsapp import send_text_message
    numbers = [n for n in settings.staff_notify_numbers if n]
    working = [c for c in all_channels() if c.enabled and not c.is_sandbox and not key.endswith(f":{c.id}")]
    told = False
    for number in numbers:
        sent = False
        for channel in working:
            try:
                sent = bool((await templates.send(channel, number, "alert", {"problema": title}, TEMPLATE))[0])
            except Exception:  # noqa: BLE001 - telling staff mustn't break what reported it
                logger.exception("alert %s: template not sent to staff %s", key, number)
            if sent:
                break
        if not sent:
            them = conversations.load(number)
            wrote = them.last_message_sent_at and time.time() - them.last_message_sent_at < _OPEN_SECONDS
            channel = next((c for c in working if wrote and c.id == them.last_channel), None)
            if channel is None:
                logger.warning("alert %s: staff %s not told - no template approved, and no message from them in the 24 hours", key, number)
                continue
            try:
                sent = send_text_message(channel, number, templates.fill(TEMPLATE["text"], {"problema": title})) is not None
            except Exception:  # noqa: BLE001
                logger.exception("alert %s not sent to staff %s", key, number)
        told = told or sent
    if told:
        _on_loop(_told, key)


def _told(key: str) -> None:
    alerts = _load()
    if key in alerts:
        alerts[key]["told_at"] = time.time()
        _save(alerts)
