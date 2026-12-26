"""What the client changes from the admin panel (app/panel.py), kept in data/panel.json next to the database - never in config/ or
faq_data/: a `git pull` updates those, and the client's changes must neither be lost by it nor stop it.

Two kinds of change:
- what the bot reads as it starts - its own phrases, the FAQ, the prices and the zones (RESTART): saved now, in force once the bot
  restarts ("Aplicar cambios" in the panel: apply()). Until then the bot goes on as it was, and the panel says changes are waiting;
- settings it reads as it goes - the reminders, the notices, the staff pause, the method texts, the CV address (the rest): in force at
  once.

Every change is logged in data/panel_log.jsonl (when, which part, what it was before)."""

import copy
import json
import logging
import os
import re
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.config import settings
from app.layout import lines

logger = logging.getLogger("faq-bot")
_MADRID = ZoneInfo("Europe/Madrid")  # the log's times: the client's

PATH = Path(settings.database_path).parent / "panel.json"
LOG_PATH = PATH.with_name("panel_log.jsonl")

# read as the bot starts: changed, they wait for apply()
RESTART = ("phrases", "faq", "prices", "zones")


class _Each:
    """A dict of any keys - each value `shape`."""
    def __init__(self, shape: Any) -> None:
        self.shape = shape


class _Need:
    """A key of a dict that must be there."""
    def __init__(self, shape: Any) -> None:
        self.shape = shape


class _Some:
    """A list with one item at least - each `shape`."""
    def __init__(self, shape: Any) -> None:
        self.shape = shape


_NUMBER = "number"
_TEXT = "text"  # a str with something in it
# each part as the panel saves it: a dict names the keys it checks (others may be there; any may be missing or null, but those
# _Need), an _Each the shape of each value (a null one is left out, as absent), a list the shape of its items (none null), a type
# itself
_SHAPES: Dict[str, Any] = {
    "phrases": _Each(str),
    "phrases_before": _Each([str]),
    "faq": {"changed": _Each({"questions": [str], "answer": str}), "removed": [str],
            # an entry added without a question can't be found: the bot leaves it out (app/faq.py), and so does the panel's list
            "added": [{"id": _Need(str), "topic": _Need(str), "questions": _Need(_Some(_TEXT)), "answer": _Need(str), "category": str}]},
    "prices": {"prices": _Each(dict)},  # each zone's row: its values (a number, "depende", a range) are app/pricing.py's to check
    "zones": _Each({"no_service": bool, "adjustments": [{"municipality": _Need(str), "amount": _Need(_NUMBER), "reason": str}]}),
    "pause": {"minutes": _NUMBER},
    "reminders": _Each({"enabled": bool, "text": str, "days": int, "hour": int, "before": [str]}),
    "notices": [{"id": _Need(str), "text": _Need(str), "start": _Need(str), "end": _Need(str)}],
    "process_info": _Each(str),
    "process_info_before": _Each([str]),
    "cv_email": str,
    "templates": _Each([{"name": _Need(str), "text": _Need(str), "blanks": [str], "at": _NUMBER, "category": str,
                         "sent": _Each(str)}]),
    "version": int,
    "saved_at": _NUMBER,
}


def _fits(value: Any, shape: Any) -> bool:
    if isinstance(shape, _Each):
        return isinstance(value, dict) and all(v is None or _fits(v, shape.shape) for v in value.values())
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(
            _fits(value[key], inner.shape if isinstance(inner, _Need) else inner) if value.get(key) is not None
            else not isinstance(inner, _Need) for key, inner in shape.items())
    if isinstance(shape, list):
        return isinstance(value, list) and all(item is not None and _fits(item, shape[0]) for item in value)
    if isinstance(shape, _Some):
        return _fits(value, [shape.shape]) and bool(value)
    if shape == _NUMBER:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if shape == _TEXT:
        return isinstance(value, str) and bool(value.strip())
    return isinstance(value, shape) and not (shape is int and isinstance(value, bool))


_WRONG = object()  # a value that isn't of its shape itself (_pruned)


def _pruned(value: Any, shape: Any) -> Any:
    """`value` without what isn't as the panel saves it, at the finest level - a phrase, a field, an item of a list, a zone's
    adjustment -; _WRONG when it isn't of its shape itself, or lacks what it must have."""
    if isinstance(shape, _Each):
        if not isinstance(value, dict):
            return _WRONG
        kept = {key: _pruned(v, shape.shape) for key, v in value.items() if v is not None}  # null: as absent
        return {key: v for key, v in kept.items() if v is not _WRONG}
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return _WRONG
        kept = dict(value)
        for key, inner in shape.items():
            need = isinstance(inner, _Need)
            got = _WRONG if value.get(key) is None else _pruned(value[key], inner.shape if need else inner)
            if got is _WRONG and need:
                return _WRONG
            if got is _WRONG:
                kept.pop(key, None)
            else:
                kept[key] = got
        return kept
    if isinstance(shape, list):
        if not isinstance(value, list):
            return _WRONG
        return [item for item in (_pruned(item, shape[0]) for item in value if item is not None) if item is not _WRONG]
    if isinstance(shape, _Some):
        kept = _pruned(value, [shape.shape])
        return kept if kept is not _WRONG and kept else _WRONG
    return value if _fits(value, shape) else _WRONG


def _load() -> dict:
    """The file as it is - parts the bot can't use too: saving another part keeps them (_checked leaves them out of what it reads)."""
    try:
        with PATH.open(encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # a broken file mustn't stop the bot: it starts as shipped, and says so
        logger.error("panel: %s can't be read (%s) - the bot runs without the panel's changes", PATH, exc)
        return {}
    if not isinstance(data, dict):
        logger.error("panel: %s isn't as the panel saves it - the bot runs without the panel's changes", PATH)
        return {}
    return data


def _checked(data: dict) -> dict:
    """`data` without what isn't as the panel saves it (edited by hand: {"pause": 30}, an FAQ answer that isn't text, a notice
    without its dates), at the finest level: the bot goes on as it ships for each of those, and says so - the rest is used."""
    out = {}
    for part, value in data.items():
        kept = _pruned(value, _SHAPES[part]) if value is not None and part in _SHAPES else value
        if kept is _WRONG:
            logger.error("panel: %r in %s isn't as the panel saves it - the bot goes on without it", part, PATH)
            continue
        if kept != value:
            logger.error("panel: some of %r in %s isn't as the panel saves it - the bot goes on without that, with the rest", part, PATH)
        out[part] = kept
    return out


def _read() -> dict:
    return _checked(_load())


_AT_START = _read()  # as it was when the bot started: what RESTART parts are in force
_cache: Dict[str, Any] = {"mtime": None, "data": _AT_START}
_lock = threading.Lock()


def _mtime() -> Optional[float]:
    try:
        return PATH.stat().st_mtime
    except OSError:
        return None


def current() -> dict:
    """The file as it is now (re-read when it changes)."""
    mtime = _mtime()
    if mtime != _cache["mtime"]:
        _cache.update(mtime=mtime, data=_read())
    return _cache["data"]


def at_start(part: str, default: Any = None) -> Any:
    """A RESTART part as the bot started with it."""
    value = _AT_START.get(part)
    return copy.deepcopy(value) if value is not None else default


def get(part: str, default: Any = None) -> Any:
    """A part as it is now - for those in force at once."""
    value = current().get(part)
    return copy.deepcopy(value) if value is not None else default


def save(part: str, value: Any, summary: str) -> None:
    """Set a part (None removes it: back to what the bot ships with), and log it."""
    with _lock:
        data = _load()
        before = data.get(part)
        if value is None:
            data.pop(part, None)
        else:
            data[part] = value
        data["version"] = int(data.get("version") or 0) + 1
        data["saved_at"] = time.time()
        PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = PATH.with_name(PATH.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(temporary, PATH)
        _cache.update(mtime=_mtime(), data=_checked(data))
        _log_line(part, summary, before)
    logger.info("panel: %s - %s", part, summary)


def note(part: str, summary: str) -> None:
    """Something done in the panel that changes no setting - the bot stopped for a customer, a send cancelled: logged."""
    with _lock:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        _log_line(part, summary, None)
    logger.info("panel: %s - %s", part, summary)


def _log_line(part: str, summary: str, before: Any) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now(_MADRID).strftime("%Y-%m-%d %H:%M:%S"), "part": part, "summary": summary, "before": before},
                           ensure_ascii=False) + "\n")


def log(limit: int = 50) -> List[dict]:
    """The latest changes, newest first."""
    try:
        with LOG_PATH.open(encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return []
    return list(reversed(rows))[:limit]


def waiting() -> List[str]:
    """The RESTART parts changed since the bot started - in force once it restarts."""
    now = current()
    return [part for part in RESTART if now.get(part) != _AT_START.get(part)]


_EXIT_AFTER_SECONDS = 90  # still running this long after: something under way didn't end (a request held open) - out


def apply(delay: float = 1.5) -> None:
    """Restart the bot, so what's waiting comes into force: it stops as for an update - what's under way ends first
    (app/main.py _lifespan) - and the server starts it again (systemd: Restart=always). Not ended _EXIT_AFTER_SECONDS later
    (systemd didn't send the stop, so it won't force it): it exits there."""
    logger.info("panel: restarting the bot to apply %s", ", ".join(waiting()) or "the changes")
    threading.Timer(delay, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    backstop = threading.Timer(delay + _EXIT_AFTER_SECONDS, lambda: os._exit(1))
    backstop.daemon = True  # a stop that ends doesn't wait for it
    backstop.start()


# ---- the bot's own phrases ------------------------------------------------------------------------------------------

PHRASES: Dict[str, dict] = {}  # key -> {"default", "group", "label", "note", "order"}
_NOW: Dict[str, str] = {}  # an earlier wording of a phrase -> its wording now, both as sent (laid out: app/layout.py lines)
_CURRENT: Dict[str, str] = {}  # each phrase's wording now, as sent (none with a blank to fill in) - read as itself (as_now)


def phrase(key: str, default: str, group: str, label: str, note: str = "", before: tuple = ()) -> str:
    """One of the bot's own phrases (the greeting's questions, the closings...): what the client set in the panel, if anything,
    else `default`. Read as the bot starts (RESTART): the modules keep it as a constant - laid out as the bot sends it, so a
    phrase reworded into a question and a sentence ("¿En qué ciudad se encuentra? Si lo prefiere, su código postal.") is found
    in what the bot said ("CITY_QUESTION in conversation.last_asked") as it went out: on two lines. `before`: what an earlier
    version of the bot said instead of `default` - a message it sent then still reads as this phrase."""
    PHRASES[key] = {"default": default, "group": group, "label": label, "note": note, "order": len(PHRASES), "before": before}
    said = (_AT_START.get("phrases") or {}).get(key)
    now = lines(said.strip() if isinstance(said, str) and said.strip() else default)
    if "{" not in now:  # one with a blank to fill in ({items}) is never sent as written
        _CURRENT[key] = now
        _NOW.update((lines(old), now) for old in phrase_versions(key) if lines(old) != now and "{" not in old)
    return now


def phrase_versions(key: str) -> tuple:
    """Every wording a phrase has had - what the bot ships with, now and in earlier versions, what the panel set, before and now: a
    message the bot sent before a change still reads as that phrase."""
    info = PHRASES.get(key) or {}
    versions = [info.get("default"), *(info.get("before") or ()), (_AT_START.get("phrases") or {}).get(key),
                *((_AT_START.get("phrases_before") or {}).get(key) or [])]
    return tuple(dict.fromkeys(v for v in versions if isinstance(v, str) and v.strip()))


def _lowered(text: str) -> str:
    """A phrase quoted mid-sentence ("Por cierto, ¿qué desea lavar?")."""
    i = 1 if text[:1] in "¿¡" else 0
    return text[:i] + text[i:i + 1].lower() + text[i + 1:]


_compiled: Dict[str, Any] = {"size": None, "pattern": None, "pairs": {}}


def _pairs() -> Dict[str, str]:
    """What as_now replaces, and with what: each earlier wording -> the wording now - and each phrase's wording now -> itself.
    So a message already worded as now is read as it is: one where a phrase was lengthened ("Buenos días" -> "Muy buenos días"
    holds the earlier wording, "¿En qué ciudad se encuentra?\nSi lo prefiere, su código postal." the question it had before),
    or where a phrase that didn't change holds one that did ("Ya tenemos su solicitud. En breve le daremos su presupuesto
    personalizado." holds the closing): the longest wording found is the one read. Each as the bot sends it (laid out) and,
    for a message laid out otherwise, on one line."""
    pairs: Dict[str, str] = {}
    for now in _CURRENT.values():
        for form in (now, " ".join(now.split("\n"))):
            pairs.setdefault(form, now if form == now else form)
            pairs.setdefault(_lowered(form), _lowered(now) if form == now else _lowered(form))
    for old, now in _NOW.items():
        for form in (old, " ".join(old.split("\n"))):
            pairs.setdefault(form, now)
            pairs.setdefault(_lowered(form), _lowered(now))
    return pairs


def as_now(text: str) -> str:
    """A message the bot sent before one of its phrases was changed, worded as the bot words it now - what reads its earlier
    messages by those phrases (asked once only, which question it was) then still knows them. Applied where they are read
    back: app/conversation.py load() and app/history.py Turn. Read again, a text comes out the same (_pairs)."""
    if not text or not _NOW:
        return text
    size = (len(_NOW), len(_CURRENT))
    if _compiled["size"] != size:
        pairs = _pairs()
        _compiled.update(size=size, pairs=pairs,
                         pattern=re.compile("|".join(re.escape(old) for old in sorted(pairs, key=len, reverse=True))))
    return _compiled["pattern"].sub(lambda found: _compiled["pairs"][found.group(0)], text)


def as_now_counts(counts: Dict[str, int], key_of: Callable[[str], str]) -> Dict[str, int]:
    """How many times each line was asked, kept by the line's key (`key_of`: app/main.py _line_key - plain, without accents or
    "¿"), carried to the lines of the wording now: a question asked twice is still asked twice once it's reworded, and hands
    over to staff as before - on every line it has now ("¿En qué ciudad se encuentra?" asked once is "¿En qué ciudad se
    encuentra?" and "Si lo prefiere, su código postal." asked once: neither goes out as new). Counts of both wordings add up;
    a line both have counted both already. A line that is a wording now keeps its count. Read again, the counts come out the
    same."""
    if not _NOW or not counts:
        return counts

    def keys(text: str) -> List[str]:
        return list(dict.fromkeys(key_of(line) for line in text.split("\n") if line.strip()))

    current = {key for now in _CURRENT.values() for key in keys(now)}
    out = dict(counts)
    for old, now in _NOW.items():
        old_keys, now_keys = keys(old), keys(now)
        both = [key for key in old_keys if key in now_keys]
        gone = [key for key in old_keys if key not in now_keys and key not in current]
        if both:  # each time either wording went out, these lines went with it
            times = max(out.get(key, 0) for key in both)
        else:
            times = max([out.get(key, 0) for key in gone] or [0]) + max([out.get(key, 0) for key in now_keys] or [0])
        for key in gone:
            out.pop(key, None)
        if times:
            out.update((key, max(out.get(key, 0), times)) for key in now_keys)
    return out


def save_phrases(changed: Dict[str, Optional[str]]) -> None:
    """New wordings (None or the default: back to the default); the ones they replace are kept, to read old messages by."""
    data = current()
    phrases = dict(data.get("phrases") or {})
    before = {k: list(v or []) for k, v in (data.get("phrases_before") or {}).items()}
    for key, text in changed.items():
        old = phrases.get(key) or (PHRASES.get(key) or {}).get("default")
        text = (text or "").strip()
        if not text or text == (PHRASES.get(key) or {}).get("default"):
            phrases.pop(key, None)
        else:
            phrases[key] = text
        if old and old != (phrases.get(key) or (PHRASES.get(key) or {}).get("default")) and old not in before.get(key, []):
            before.setdefault(key, []).append(old)
    if before != (data.get("phrases_before") or {}):
        save("phrases_before", before or None, "redacción anterior guardada, para reconocerla en los chats de antes")
    save("phrases", phrases or None, f"{len(changed)} frase(s)")
