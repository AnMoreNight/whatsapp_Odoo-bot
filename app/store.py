"""SQLite persistence: one JSON record per customer phone number (shared by every
WhatsApp channel), the messages that pass on the 360dialog numbers (app/history.py), plus
seen message ids so a webhook retried after a restart isn't answered twice."""

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Iterable, Optional

from app.config import settings

logger = logging.getLogger("faq-bot")

_SEEN_RETENTION_SECONDS = 30 * 24 * 3600
_CHAT_RETENTION_SECONDS = 400 * 24 * 3600  # customers come back months later (app/history.py)
_STATS_RETENTION_SECONDS = 400 * 24 * 3600  # the panel's statistics show 12 months

_path = Path(settings.database_path)
_path.parent.mkdir(parents=True, exist_ok=True)
# one connection, used from the event loop only - every call is a quick local read/write
_db = sqlite3.connect(_path, check_same_thread=False, isolation_level=None)
_db.execute("PRAGMA journal_mode=WAL")
_db.execute("CREATE TABLE IF NOT EXISTS conversations (phone TEXT PRIMARY KEY, data TEXT NOT NULL, updated REAL NOT NULL)")
_db.execute("CREATE INDEX IF NOT EXISTS conversations_updated ON conversations (updated)")  # active_since
_db.execute("CREATE TABLE IF NOT EXISTS seen_messages (id TEXT PRIMARY KEY, seen REAL NOT NULL)")
# app/odoo_channel.py: how far it has read each Odoo number, and the messages the bot itself posted there
_db.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
_db.execute("CREATE TABLE IF NOT EXISTS own_messages (id TEXT PRIMARY KEY, at REAL NOT NULL)")
# app/history.py: what customers, staff and the bot have written on the 360dialog numbers
_db.execute("CREATE TABLE IF NOT EXISTS chat_log (n INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL, id TEXT NOT NULL, "
            "at REAL NOT NULL, who TEXT NOT NULL, text TEXT NOT NULL, media TEXT NOT NULL)")
_db.execute("CREATE INDEX IF NOT EXISTS chat_log_phone ON chat_log (phone, n)")
# app/visits.py: the visits agreed with customers - the reminder of the day before and the message a year after go by their day
_db.execute("CREATE TABLE IF NOT EXISTS visits (id TEXT PRIMARY KEY, phone TEXT NOT NULL, day TEXT NOT NULL, data TEXT NOT NULL, "
            "removed REAL)")
_db.execute("CREATE INDEX IF NOT EXISTS visits_day ON visits (day)")
_db.execute("CREATE INDEX IF NOT EXISTS visits_phone ON visits (phone)")
# app/stats.py: who wrote to which number, each month - both numbers (chat_log has the 360dialog ones only)
_db.execute("CREATE TABLE IF NOT EXISTS contacts (month TEXT NOT NULL, phone TEXT NOT NULL, channel TEXT NOT NULL, "
            "PRIMARY KEY (month, phone))")
# ... what each asked for, and from where, each month - as they say it: one who stops half-way has no request, and finishing
# the intake clears what it had (kind: service, town, zone)
_db.execute("CREATE TABLE IF NOT EXISTS asked (month TEXT NOT NULL, phone TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, "
            "PRIMARY KEY (month, phone, kind, name))")
# ... each next day's reminder and follow-up sent - the conversation keeps only its latest, and a new request clears it
_db.execute("CREATE TABLE IF NOT EXISTS sends (at REAL NOT NULL, phone TEXT NOT NULL, kind TEXT NOT NULL)")
_db.execute("CREATE INDEX IF NOT EXISTS sends_at ON sends (at)")
_db.execute("INSERT OR IGNORE INTO bot_state (key, value) VALUES ('sends_logged_from', ?)", (str(time.time()),))
_db.execute("DELETE FROM sends WHERE at < ?", (time.time() - _STATS_RETENTION_SECONDS,))
_db.execute("DELETE FROM asked WHERE month < ?", (time.strftime("%Y-%m", time.localtime(time.time() - _STATS_RETENTION_SECONDS)),))
_db.execute("DELETE FROM chat_log WHERE at < ?", (time.time() - _CHAT_RETENTION_SECONDS,))
_db.execute("DELETE FROM own_messages WHERE at < ?", (time.time() - _CHAT_RETENTION_SECONDS,))
_db.execute("DELETE FROM seen_messages WHERE seen < ?", (time.time() - _SEEN_RETENTION_SECONDS,))
logger.info("Conversation store: %s", _path.resolve())


def load_conversation(phone: str) -> Optional[dict]:
    row = _db.execute("SELECT data FROM conversations WHERE phone = ?", (phone,)).fetchone()
    return json.loads(row[0]) if row else None


def save_conversation(phone: str, data: dict, updated: Optional[float] = None) -> None:
    """`updated`: when something was last said in it, if it isn't now."""
    _db.execute(
        "INSERT INTO conversations (phone, data, updated) VALUES (?, ?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET data = excluded.data, updated = excluded.updated",
        (phone, json.dumps(data, ensure_ascii=False), updated or time.time()),
    )


def phones() -> list:
    """Every customer with a stored conversation (app/odoo_sync.py looks for what isn't in Odoo yet at startup)."""
    return [row[0] for row in _db.execute("SELECT phone FROM conversations").fetchall()]


def active_since(at: float) -> list:
    """Those whose conversation has changed since `at` (app/reminder.py looks at them every minute)."""
    return [row[0] for row in _db.execute("SELECT phone FROM conversations WHERE updated >= ?", (at,)).fetchall()]


def get_state(key: str) -> Optional[str]:
    row = _db.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(key: str, value: str) -> None:
    _db.execute("INSERT INTO bot_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def remember_own(message_id: str) -> None:
    """A message the bot itself sent where staff send too (an Odoo chat): not theirs."""
    _db.execute("INSERT OR IGNORE INTO own_messages (id, at) VALUES (?, ?)", (message_id, time.time()))


def is_own(message_id: str) -> bool:
    return _db.execute("SELECT 1 FROM own_messages WHERE id = ?", (message_id,)).fetchone() is not None


def log_message(phone: str, message_id: Optional[str], at: float, who: str, text: str, media: list,
                received: bool = True) -> None:
    """A message that passed on a 360dialog number - one that came in a webhook (`received`) once,
    however many times WhatsApp sends it."""
    if received and message_id and _db.execute("SELECT 1 FROM chat_log WHERE phone = ? AND id = ? AND who = ?",
                                               (phone, message_id, who)).fetchone():
        return
    _db.execute("INSERT INTO chat_log (phone, id, at, who, text, media) VALUES (?, ?, ?, ?, ?, ?)",
                (phone, message_id or "", at, who, text, json.dumps(media, ensure_ascii=False)))


def logged_messages(phone: str, before_id: Optional[str], limit: int) -> list:
    """The customer's last `limit` logged messages, oldest first: {"id", "at", "who", "text", "media"} -
    those before the message `before_id`, if it's logged."""
    before = _db.execute("SELECT n FROM chat_log WHERE phone = ? AND id = ? ORDER BY n DESC LIMIT 1",
                         (phone, before_id)).fetchone() if before_id else None
    rows = _db.execute("SELECT id, at, who, text, media FROM chat_log WHERE phone = ? AND n < ? ORDER BY n DESC LIMIT ?",
                       (phone, before[0] if before else 1 << 60, limit)).fetchall()
    return [{"id": r[0], "at": r[1], "who": r[2], "text": r[3], "media": json.loads(r[4])} for r in reversed(rows)]


def save_visit(visit: dict) -> None:
    """A visit (app/visits.py): {"id", "phone", "day": "2026-12-23", "hour", "said", "by", "at", "sent": {kind: when}, "off": {kind: when}}."""
    _db.execute("INSERT INTO visits (id, phone, day, data) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET phone = excluded.phone, "
                "day = excluded.day, data = excluded.data", (visit["id"], visit["phone"], visit["day"], json.dumps(visit, ensure_ascii=False)))


def visits_of(phone: str) -> list:
    """A customer's visits, the earliest first - not those removed."""
    rows = _db.execute("SELECT data FROM visits WHERE phone = ? AND removed IS NULL ORDER BY day", (phone,)).fetchall()
    return [json.loads(row[0]) for row in rows]


def visits_between(first: str, last: str) -> list:
    """The visits from day `first` to day `last` ("2026-12-23"), both included - not those removed."""
    rows = _db.execute("SELECT data FROM visits WHERE day >= ? AND day <= ? AND removed IS NULL ORDER BY day, phone",
                       (first, last)).fetchall()
    return [json.loads(row[0]) for row in rows]


def remove_visit(visit_id: str) -> None:
    _db.execute("UPDATE visits SET removed = ? WHERE id = ?", (time.time(), visit_id))


def note_contact(phone: str, channel_id: str, at: float) -> None:
    """The customer wrote to us this month (`at`, Spain's month), on that number - the first number they wrote to that month."""
    month = _month(at)
    _db.execute("INSERT OR IGNORE INTO contacts (month, phone, channel) VALUES (?, ?, ?)", (month, phone, channel_id))


def _month(at: float) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(at, ZoneInfo("Europe/Madrid")).strftime("%Y-%m")


def note_asked(phone: str, at: float, kind: str, names: Iterable[str]) -> None:
    """What they asked for (kind "service"), or where they are ("town", "zone"), this month (`at`, Spain's month)."""
    month = _month(at)
    _db.executemany("INSERT OR IGNORE INTO asked (month, phone, kind, name) VALUES (?, ?, ?, ?)",
                    [(month, phone, kind, name) for name in names if name])


def asked_since(first_month: str) -> list:
    """(month, phone, kind, name), from `first_month` ("2026-01") on."""
    return _db.execute("SELECT month, phone, kind, name FROM asked WHERE month >= ?", (first_month,)).fetchall()


def note_send(phone: str, kind: str) -> None:
    """A next day's reminder or a follow-up ("next_day", "three_day", "visit", "yearly", "bedbug_prep") went to them."""
    _db.execute("INSERT INTO sends (at, phone, kind) VALUES (?, ?, ?)", (time.time(), phone, kind))


def sends_since(at: float) -> list:
    """(when, phone, kind) of each one sent since `at`."""
    return _db.execute("SELECT at, phone, kind FROM sends WHERE at >= ?", (at,)).fetchall()


def sends_logged_from() -> float:
    """Since when they're noted (note_send) - before it, only each conversation's latest is known."""
    row = _db.execute("SELECT value FROM bot_state WHERE key = 'sends_logged_from'").fetchone()
    return float(row[0]) if row else 0.0


def contacts_since(first_month: str) -> list:
    """(month, phone, channel) of who wrote, from `first_month` ("2026-01") on."""
    return _db.execute("SELECT month, phone, channel FROM contacts WHERE month >= ?", (first_month,)).fetchall()


def customers_logged_since(at: float) -> list:
    """(phone, when) of each customer's message on the 360dialog numbers since `at` - before contacts was kept."""
    return _db.execute("SELECT phone, at FROM chat_log WHERE who = 'customer' AND at >= ?", (at,)).fetchall()


def conversations_since(at: float) -> list:
    """(phone, record) of each conversation changed since `at`."""
    rows = _db.execute("SELECT phone, data, updated FROM conversations WHERE updated >= ?", (at,)).fetchall()
    return [(row[0], {**json.loads(row[1]), "updated": row[2]}) for row in rows]


def first_time_seen(message_id: str) -> bool:
    """Records the id; False if it was already recorded (a retried webhook)."""
    cursor = _db.execute("INSERT OR IGNORE INTO seen_messages (id, seen) VALUES (?, ?)", (message_id, time.time()))
    return cursor.rowcount == 1
