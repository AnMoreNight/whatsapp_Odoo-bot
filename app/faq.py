"""Loads FAQ entries from faq_data/*.json and answers a free-text question via fuzzy matching."""

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Dict, Optional

from nltk.stem.snowball import SnowballStemmer
from rapidfuzz import fuzz, process

logger = logging.getLogger("faq-bot")

_DATA_DIR = Path(__file__).resolve().parent.parent / "faq_data"
# a confident match can still be wrong, so no discount for topic-scoped search
_MATCH_THRESHOLD = 75
_TOPIC_MATCH_THRESHOLD = 75
_SCORER = fuzz.token_set_ratio  # WRatio scored unrelated short queries too high - see README

_stemmer = SnowballStemmer("spanish")

# greeting itself is built dynamically now - see app/intake.py's build_greeting

FALLBACK_MESSAGE = (
    "Disculpa, no te he entendido bien. ¿Me lo puedes explicar de otra forma?"
)
# sent instead of guessing when a question is flagged ambiguous and topic isn't known yet
CLARIFY_SERVICE_MESSAGE = (
    "Para darte la respuesta correcta, ¿tu pregunta es sobre chinches, "
    "colchones, alfombras/moquetas o sofás?"
)

# superseded by app/intake.py's flow, kept here unused in case it's needed again
_TOPIC_LABELS = {
    "chinches": "la eliminación de chinches",
    "colchones": "la limpieza de colchones",
    "alfombras_moquetas": "la limpieza de alfombras y moquetas",
    "sofas": "la limpieza de sofás",
}

_QUICK_ENTRY_IDS = {
    "chinches": {"price": "cuanto-cuesta-un-servicio-de-eliminacion",
                 "process": "que-metodo-utilizan-para-eliminar-las"},
    "colchones": {"price": "cuanto-cuesta-limpiar-un-colchon-a",
                  "process": "que-metodo-utilizan-para-limpiar-un"},
    "alfombras_moquetas": {"price": "como-calculan-el-precio-para-limpiar",
                            "process": "que-proceso-le-hacen-a-la"},
    "sofas": {"price": "cuanto-cuesta-en-total-limpiar-un",
              "process": "que-metodo-de-limpieza-utilizan-inyeccion"},
}

# stemmed words that just restate "I want this service" with no specific dimension
_GENERIC_INTENT_STEMS = frozenset({
    "elim", "limp", "lav", "info", "serv", "nece", "quie", "quer", "busc",
    "ayud", "favo", "cont", "hol", "buen", "quisi", "gust", "podri",
})
_TOPIC_NAME_STEMS = frozenset({"chin", "colc", "sof", "sill", "tapi", "alfo", "moqu"})


def is_bare_service_mention(text: str) -> bool:
    """True if text just names a service with no real question content."""
    if "?" in text:
        return False
    stems = _normalize(text).split()
    if not stems:
        return False
    remaining = [s for s in stems if s not in _GENERIC_INTENT_STEMS and s not in _TOPIC_NAME_STEMS]
    return len(remaining) == 0


def build_eliciting_message(topic: str) -> str:
    label = _TOPIC_LABELS.get(topic, "este servicio")
    return f"¡Perfecto! Para ayudarte con {label}, ¿qué te gustaría saber?"


def get_quick_entries(topic: str) -> Dict[str, Optional[dict]]:
    """Price/process entries to offer as quick-reply buttons for `topic`."""
    ids = _QUICK_ENTRY_IDS.get(topic, {})
    return {key: _ENTRIES_BY_ID.get(entry_id) for key, entry_id in ids.items()}


_STEM_TRUNCATE_LEN = 4  # see _normalize()

# generic function words filtered out before matching so only content words drive the score
_STOPWORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "al",
    "en", "y", "o", "a", "con", "por", "para", "su", "sus", "mi", "mis", "tu",
    "tus", "es", "son", "lo", "le", "les", "se", "si", "que", "como", "cual",
    "cuales", "quien", "quienes", "este", "esta", "estos", "estas", "ese",
    "esa", "esos", "esas", "eso", "pero", "más", "mas", "muy", "ya", "no",
    "sí", "tambien", "también", "hay", "soy", "eres", "ser", "estar", "hace",
    "nos", "me", "te", "ha", "han", "he",
})


def _normalize(text: str) -> str:
    """Lowercase, strip accents, drop stopwords, stem, truncate each stem to
    4 chars - truncation unifies noun/verb pairs Snowball stems differently
    (limpieza/limpiar, tratamiento/tratar, etc)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    words = [w for w in re.findall(r"[a-zA-Z]+", text.lower()) if w not in _STOPWORDS]
    return " ".join(_stemmer.stem(w)[:_STEM_TRUNCATE_LEN] for w in words)


# app/intake.py reuses this same normalization
normalize_text = _normalize


def _load_entries() -> list:
    if not _DATA_DIR.exists():
        raise RuntimeError(f"FAQ data directory not found: {_DATA_DIR}")

    entries: list = []
    files = sorted(_DATA_DIR.glob("*.json"))
    for path in files:
        with path.open(encoding="utf-8") as f:
            file_entries = json.load(f)
        for entry in file_entries:
            entry["source_file"] = path.name
            entry["topic"] = path.stem  # must match app/topic.py's keyword keys
        entries.extend(file_entries)

    if not entries:
        raise RuntimeError(f"No FAQ entries found in {_DATA_DIR} (expected one or more *.json files).")

    logger.info("Loaded %d FAQ entries from %d file(s) in %s", len(entries), len(files), _DATA_DIR)
    return entries


def _build_phrase_index(entries: list) -> Dict[str, dict]:
    """Keys are normalized (stemmed) phrases, not raw text."""
    index: Dict[str, dict] = {}
    for entry in entries:
        for phrase in entry["questions"]:
            key = _normalize(phrase)
            if key in index and index[key] is not entry:
                logger.warning(
                    "Duplicate FAQ question (after stemming) across files - %r (%s) shadows %r (%s)",
                    phrase, entry.get("source_file"), phrase, index[key].get("source_file"),
                )
            index[key] = entry
    return index


def _build_topic_indexes(entries: list) -> Dict[str, Dict[str, dict]]:
    by_topic: Dict[str, list] = {}
    for entry in entries:
        by_topic.setdefault(entry["topic"], []).append(entry)
    return {topic: _build_phrase_index(topic_entries) for topic, topic_entries in by_topic.items()}


_AMBIGUOUS_SIMILARITY_THRESHOLD = 70


def _mark_ambiguous_entries(entries: list) -> None:
    """Flag entries whose question collides with a different topic's question
    with a genuinely different answer, so a cold-start match on these asks
    for clarification instead of guessing. Once a topic is known, topic-scoped
    search already avoids the collision."""
    normalized_q = [_normalize(e["questions"][0]) for e in entries]

    for entry in entries:
        entry["ambiguous"] = False

    for i, a in enumerate(entries):
        for j in range(i + 1, len(entries)):
            b = entries[j]
            if a["topic"] == b["topic"]:
                continue
            if a["answer"].strip() == b["answer"].strip():
                continue
            score = fuzz.token_set_ratio(normalized_q[i], normalized_q[j])
            if score >= _AMBIGUOUS_SIMILARITY_THRESHOLD:
                a["ambiguous"] = True
                b["ambiguous"] = True


_ENTRIES = _load_entries()
_mark_ambiguous_entries(_ENTRIES)
_PHRASE_TO_ENTRY = _build_phrase_index(_ENTRIES)
_TOPIC_PHRASE_TO_ENTRY = _build_topic_indexes(_ENTRIES)
_ENTRIES_BY_ID = {e["id"]: e for e in _ENTRIES}
_ENTRIES_BY_TOPIC: Dict[str, list] = {}
for _e in _ENTRIES:
    _ENTRIES_BY_TOPIC.setdefault(_e["topic"], []).append(_e)

logger.info("Flagged %d entries as cross-topic ambiguous (cold-start matches on these ask first)",
            sum(1 for e in _ENTRIES if e["ambiguous"]))

for _topic, _ids in _QUICK_ENTRY_IDS.items():
    for _key, _entry_id in _ids.items():
        if _entry_id not in _ENTRIES_BY_ID:
            raise RuntimeError(f"_QUICK_ENTRY_IDS misconfigured: {_entry_id!r} ({_topic}/{_key}) "
                                f"doesn't match any loaded entry id")


def get_entry_by_id(entry_id: str) -> Optional[dict]:
    return _ENTRIES_BY_ID.get(entry_id)


def get_candidates(topic: Optional[str] = None) -> list:
    """All entries for `topic`, or every entry if topic is None/unknown.
    Used for the AI fallback's candidate list (app/ai_match.py)."""
    if topic and topic in _ENTRIES_BY_TOPIC:
        return _ENTRIES_BY_TOPIC[topic]
    return _ENTRIES


_TIE_MARGIN = 1  # candidates within this many points of the top score are tied


def _best_match(user_text: str, phrase_index: Dict[str, dict], threshold: int) -> "tuple[Optional[dict], float]":
    if not phrase_index:
        return None, 0.0

    normalized_query = _normalize(user_text)
    candidates = process.extract(
        normalized_query, phrase_index.keys(), scorer=_SCORER, score_cutoff=threshold, limit=5,
    )
    if not candidates:
        return None, 0.0

    # token_set_ratio scores a short candidate as 100 whenever all its words
    # appear in a longer query - break ties with token_sort_ratio so the
    # truly-complete match wins instead of a subset
    top_score = candidates[0][1]
    tied = [c for c in candidates if top_score - c[1] <= _TIE_MARGIN]
    phrase, score, _ = max(tied, key=lambda c: fuzz.token_sort_ratio(normalized_query, c[0])) \
        if len(tied) > 1 else candidates[0]

    entry = phrase_index[phrase]
    logger.info(
        "Matched %r (score=%.0f, source=%s, id=%s)",
        user_text, score, entry.get("source_file"), entry.get("id"),
    )
    return entry, score


def find_entry(
    user_text: str, topic: Optional[str] = None, allow_fallback: bool = True,
) -> "tuple[Optional[dict], float]":
    """Best-matching FAQ entry and score (0-100), or (None, 0).

    Searches `topic` first if given. Falls back to the full pool if nothing
    confident is found in-topic, unless allow_fallback=False - use that right
    after the customer named the service explicitly, so we don't silently
    jump to a different one.
    """
    if topic and topic in _TOPIC_PHRASE_TO_ENTRY:
        entry, score = _best_match(user_text, _TOPIC_PHRASE_TO_ENTRY[topic], _TOPIC_MATCH_THRESHOLD)
        if entry or not allow_fallback:
            return entry, score

    if not allow_fallback:
        return None, 0.0

    return _best_match(user_text, _PHRASE_TO_ENTRY, _MATCH_THRESHOLD)


def find_answer(user_text: str, topic: Optional[str] = None) -> Optional[str]:
    """Best-matching FAQ answer, or None if nothing scores above threshold."""
    entry, _ = find_entry(user_text, topic=topic)
    return entry["answer"] if entry else None


_GREETING_MATCH_THRESHOLD = 65


def is_greeting_like(text: str, triggers) -> bool:
    """Fuzzy-check whether `text` is essentially just one of `triggers`, so a
    trailing period or typo doesn't skip the greeting.

    Uses token_sort_ratio, not token_set_ratio: set_ratio scored "hola,
    cuánto cuesta eliminar chinches?" as 100 against "hola" alone, which
    would wrongly swallow a real question into the greeting. sort_ratio
    penalizes extra content, which is exactly what should disqualify it.
    """
    normalized_text = _normalize(text)
    if not normalized_text:
        return False
    return any(
        fuzz.token_sort_ratio(normalized_text, _normalize(trigger)) >= _GREETING_MATCH_THRESHOLD
        for trigger in triggers
    )
