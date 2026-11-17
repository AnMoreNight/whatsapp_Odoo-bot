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


def first_time_seen(message_id: str) -> bool:
    """Records the id; False if it was already recorded (a retried webhook)."""
    cursor = _db.execute("INSERT OR IGNORE INTO seen_messages (id, seen) VALUES (?, ?)", (message_id, time.time()))
    return cursor.rowcount == 1
