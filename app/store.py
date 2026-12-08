"""SQLite persistence: one JSON record per customer phone number (shared by every
WhatsApp channel), plus seen message ids so a webhook retried after a restart
isn't answered twice."""

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Optional

from app.config import settings

logger = logging.getLogger("faq-bot")

_SEEN_RETENTION_SECONDS = 30 * 24 * 3600

_path = Path(settings.database_path)
_path.parent.mkdir(parents=True, exist_ok=True)
# one connection, used from the event loop only - every call is a quick local read/write
_db = sqlite3.connect(_path, check_same_thread=False, isolation_level=None)
_db.execute("PRAGMA journal_mode=WAL")
_db.execute("CREATE TABLE IF NOT EXISTS conversations (phone TEXT PRIMARY KEY, data TEXT NOT NULL, updated REAL NOT NULL)")
_db.execute("CREATE TABLE IF NOT EXISTS seen_messages (id TEXT PRIMARY KEY, seen REAL NOT NULL)")
# app/odoo_channel.py: how far it has read each Odoo number, and the messages the bot itself posted there
_db.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
_db.execute("CREATE TABLE IF NOT EXISTS own_messages (id TEXT PRIMARY KEY, at REAL NOT NULL)")
_db.execute("DELETE FROM own_messages WHERE at < ?", (time.time() - _SEEN_RETENTION_SECONDS,))
_db.execute("DELETE FROM seen_messages WHERE seen < ?", (time.time() - _SEEN_RETENTION_SECONDS,))
logger.info("Conversation store: %s", _path.resolve())


def load_conversation(phone: str) -> Optional[dict]:
    row = _db.execute("SELECT data FROM conversations WHERE phone = ?", (phone,)).fetchone()
    return json.loads(row[0]) if row else None


def save_conversation(phone: str, data: dict) -> None:
    _db.execute(
        "INSERT INTO conversations (phone, data, updated) VALUES (?, ?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET data = excluded.data, updated = excluded.updated",
        (phone, json.dumps(data, ensure_ascii=False), time.time()),
    )


def phones() -> list:
    """Every customer with a stored conversation (app/odoo_sync.py looks for unsynced requests at startup)."""
    return [row[0] for row in _db.execute("SELECT phone FROM conversations").fetchall()]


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


def first_time_seen(message_id: str) -> bool:
    """Records the id; False if it was already recorded (a retried webhook)."""
    cursor = _db.execute("INSERT OR IGNORE INTO seen_messages (id, seen) VALUES (?, ?)", (message_id, time.time()))
    return cursor.rowcount == 1
