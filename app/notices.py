"""Temporary notices - the client (2026-12-22): "Avisos temporales con fecha de inicio y fin" (closed for the holidays, the
diary full this week...). Set in the admin panel (panel_store "notices": [{"id", "text", "start", "end"}], days as 2026-12-24):
from its first day to its last, in Spain, each customer the bot replies to gets it once, as a message of its own right after
the bot's reply (app/main.py _tell_notices) - not part of the reply, whose question stays the last one asked."""

import time
import uuid
from datetime import date, datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from app import panel_store

_MADRID = ZoneInfo("Europe/Madrid")
MAX_LENGTH = 1000


def _day(value: object) -> Optional[date]:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def all_notices() -> List[dict]:
    """As set in the panel, the latest first - the ones that can't be read left out."""
    found = [n for n in panel_store.get("notices") or [] if isinstance(n, dict) and n.get("id") and str(n.get("text") or "").strip()
             and _day(n.get("start")) and _day(n.get("end"))]
    return sorted(found, key=lambda n: n["start"], reverse=True)


def in_force(now: Optional[float] = None) -> List[dict]:
    today = datetime.fromtimestamp(time.time() if now is None else now, _MADRID).date()
    return [n for n in all_notices() if _day(n["start"]) <= today <= _day(n["end"])]


def to_tell(conversation, now: Optional[float] = None) -> List[dict]:
    """The notices in force they haven't had."""
    return [n for n in in_force(now) if n["id"] not in conversation.notices_told]


def told(conversation, notice: dict) -> None:
    conversation.notices_told[notice["id"]] = time.time()


def problems(text: str, start: str, end: str) -> List[str]:
    """What's wrong with a notice set in the panel - said there."""
    found = []
    if not text.strip():
        found.append("El texto está vacío.")
    if len(text) > MAX_LENGTH:
        found.append(f"El texto tiene más de {MAX_LENGTH} caracteres.")
    first, last = _day(start), _day(end)
    if first is None or last is None:
        found.append("Faltan las fechas de inicio y fin.")
    elif last < first:
        found.append("La fecha de fin es anterior a la de inicio.")
    return found


def save(text: str, start: str, end: str, notice_id: str = "") -> List[str]:
    """A notice added, or changed (`notice_id`) - what's wrong with it instead, if anything."""
    wrong = problems(text, start, end)
    if wrong:
        return wrong
    notices = [n for n in panel_store.get("notices") or [] if isinstance(n, dict)]
    # changed, it's a notice of its own: whoever had the old one gets this one too
    notices = [n for n in notices if n.get("id") != notice_id]
    notices.append({"id": uuid.uuid4().hex[:10], "text": text.strip(), "start": start, "end": end})
    panel_store.save("notices", notices, f"aviso del {start} al {end}")
    return []


def remove(notice_id: str) -> None:
    notices = [n for n in panel_store.get("notices") or [] if isinstance(n, dict) and n.get("id") != notice_id]
    panel_store.save("notices", notices, "aviso quitado")
