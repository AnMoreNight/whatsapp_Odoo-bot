"""Loads FAQ entries from faq_data/*.json and answers a free-text question via fuzzy matching."""

import json
import logging
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Dict, Optional

from nltk.stem.snowball import SnowballStemmer
from rapidfuzz import fuzz, process
from rapidfuzz.distance import Levenshtein

logger = logging.getLogger("faq-bot")

_DATA_DIR = Path(__file__).resolve().parent.parent / "faq_data"
# a confident match can still be wrong, so no discount for topic-scoped search
_MATCH_THRESHOLD = 75
_TOPIC_MATCH_THRESHOLD = 75
_SCORER = fuzz.token_set_ratio  # WRatio scored unrelated short queries too high - see README

_stemmer = SnowballStemmer("spanish")

FALLBACK_MESSAGE = (
    "Disculpe, no le he entendido bien. ¿Me lo podría explicar de otra forma?"
)
# sent instead of guessing when a question is flagged ambiguous and topic isn't known yet
CLARIFY_SERVICE_MESSAGE = (
    "Para darle la respuesta correcta, ¿su pregunta es sobre chinches, "
    "colchones, alfombras/moquetas o sofás?"
)


# Snowball stems some noun/verb pairs differently (limpieza->limpiez,
# limpiar->limpi), so they'd never match as the same root. A blanket
# truncate-to-4-chars used to paper over this, but that coincidentally
# merged unrelated words too (justo/justificante both -> "just",
# despues/desplazamiento both -> "desp" - this is what wrongly cross-wired
# an IVA question with a travel-fee question). Explicit aliases instead -
# only these exact confirmed pairs are affected, nothing else.
_STEM_ALIASES = {
    "limpiez": "limpi",      # limpieza -> limpiar
    "tratamient": "trat",    # tratamiento -> tratar
    "garantiz": "garanti",   # garantizar -> garantía
    "servici": "serv",       # servicio -> servir
}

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
    """Lowercase, strip accents, drop stopwords, stem, then apply
    _STEM_ALIASES for the few known noun/verb pairs Snowball splits apart."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    words = [w for w in re.findall(r"[a-zA-Z]+", text.lower()) if w not in _STOPWORDS]
    stems = (_stemmer.stem(w) for w in words)
    return " ".join(_STEM_ALIASES.get(stem, stem) for stem in stems)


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

    # ids must be globally unique - app/faq.py keeps one global id->entry
    # lookup, so a duplicate silently misroutes whichever one loads last
    # (a real production bug: the AI fallback picked a valid id from one
    # topic's candidate list and got back a different topic's answer)
    seen_ids: Dict[str, str] = {}
    for entry in entries:
        if entry["id"] in seen_ids:
            raise RuntimeError(
                f"Duplicate FAQ id {entry['id']!r} in {entry['source_file']} "
                f"(already used in {seen_ids[entry['id']]}) - ids must be unique across all of faq_data/."
            )
        seen_ids[entry["id"]] = entry["source_file"]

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


# Just above the score of a real false-positive collision found in
# production: "¿El IVA está incluido en el presupuesto?" (alfombras) scored
# 0.462 against chinches' unrelated "¿el desplazamiento está incluido en el
# presupuesto?" - two different financial questions that only share the
# generic words "incluido"/"presupuesto". Below this, the signal gets too
# noisy to separate real collisions from coincidental word overlap.
_AMBIGUOUS_SIMILARITY_THRESHOLD = 0.48


def _build_idf(entries: list) -> Dict[str, float]:
    """Inverse document frequency per stem, over every entry's primary
    question. Lets the ambiguity check below ignore words that recur across
    many unrelated questions regardless of topic ("incluido", "presupuesto",
    "servicio", "factura"...) without having to hand-curate a second
    stopword list - a word used in 200 of 390 questions carries near-zero
    weight automatically, a word used in 2 carries a lot."""
    doc_count = len(entries)
    doc_freq = Counter()
    for entry in entries:
        for stem in set(_normalize(entry["questions"][0]).split()):
            doc_freq[stem] += 1
    return {stem: math.log(doc_count / freq) for stem, freq in doc_freq.items()}


def _tfidf_vector(text: str, idf: Dict[str, float]) -> Dict[str, float]:
    term_freq = Counter(_normalize(text).split())
    return {stem: count * idf.get(stem, 0.0) for stem, count in term_freq.items()}


def _cosine_similarity(a: Dict[str, float], b: Dict[str, float]) -> float:
    shared = a.keys() & b.keys()
    dot_product = sum(a[stem] * b[stem] for stem in shared)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if not norm_a or not norm_b:
        return 0.0
    return dot_product / (norm_a * norm_b)


def _mark_ambiguous_entries(entries: list) -> None:
    """Flag entries whose question collides with a different topic's question
    with a genuinely different answer, so a cold-start match on these asks
    for clarification instead of guessing. Once a topic is known, topic-scoped
    search already avoids the collision.

    Uses IDF-weighted cosine similarity, not a plain fuzzy ratio over
    stemmed text - two questions sharing only generic, domain-wide words
    (every service has a "presupuesto", a "servicio", a "domicilio") used
    to score as a false collision just from that boilerplate overlap.
    """
    idf = _build_idf(entries)
    vectors = [_tfidf_vector(e["questions"][0], idf) for e in entries]

    for entry in entries:
        entry["ambiguous"] = False

    for i, a in enumerate(entries):
        for j in range(i + 1, len(entries)):
            b = entries[j]
            if a["topic"] == b["topic"]:
                continue
            if a["answer"].strip() == b["answer"].strip():
                continue
            score = _cosine_similarity(vectors[i], vectors[j])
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


def _clean_for_greeting(text: str) -> str:
    """Lowercase, strip accents, drop everything but letters/spaces. Not
    stemmed/truncated like _normalize() - greeting words are short, so
    collapsing them further only makes unrelated words look alike."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z ]", "", text.lower()).strip()


def is_greeting_like(text: str, triggers) -> bool:
    """True if `text` is a typo/punctuation variant of one of `triggers`
    and nothing else - "hello." or "holaa" match, "chinches" or a real
    question starting with "hola" don't.

    Uses plain Levenshtein distance capped relative to the trigger's own
    length, not a ratio: a ratio over short strings swings wildly (e.g.
    "chin" vs "hi" scored 67% on token_sort_ratio - closer to a match than
    a typo of "hola" would). An absolute cap doesn't have that problem - a
    word that's actually longer or shorter than the trigger just fails on
    distance alone, no per-case threshold needed as more triggers are added.
    One typo per four letters: "hola"/"buenas" allow one, a 2-3 letter trigger
    ("hi", "hey") none - "si" is one letter from "hi", and a "sí" answering our
    question was greeted back as a new conversation.
    """
    cleaned = _clean_for_greeting(text)
    if not cleaned:
        return False
    for trigger in triggers:
        cleaned_trigger = _clean_for_greeting(trigger)
        if cleaned == cleaned_trigger:
            return True
        max_distance = len(cleaned_trigger) // 4
        if Levenshtein.distance(cleaned, cleaned_trigger) <= max_distance:
            return True
    return False


# a message made only of these words is just an acknowledgement ("vale, muchas gracias")
_ACK_WORDS = frozenset("""
    ok okey okay oki vale gracias muchas muchisimas mil perfecto perfecta genial
    estupendo de acuerdo entendido claro si listo bueno muy bien por la el
    informacion info todo a usted ti igualmente hasta luego pronto adios saludos
    un saludo venga dale super jaja jajaja jeje
""".split())


def is_acknowledgement(text: str) -> bool:
    """True for a pure acknowledgement - "vale", "ok gracias", "de acuerdo",
    a lone emoji. There's nothing to answer, so the bot must not reply
    "no te he entendido". Words of 5+ letters may have one typo
    ("grasias"); any word outside the list makes it a real message."""
    if not re.search(r"[^\W_]", text):  # no letters or digits at all: emoji/punctuation only
        return True
    if re.search(r"\d", text):
        return False
    words = _clean_for_greeting(text).split()
    return bool(words) and all(_is_ack_word(word) for word in words)


def _is_ack_word(word: str) -> bool:
    if word in _ACK_WORDS:
        return True
    return len(word) >= 5 and any(
        len(ack) >= 5 and Levenshtein.distance(word, ack) <= 1 for ack in _ACK_WORDS
    )
