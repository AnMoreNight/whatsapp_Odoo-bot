"""Loads FAQ entries from faq_data/*.json and answers a free-text question via fuzzy matching."""

import json
import logging
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Dict, Optional, Set

from nltk.stem.snowball import SnowballStemmer
from rapidfuzz import fuzz, process
from rapidfuzz.distance import Levenshtein

from app import panel_store
from app.panel_store import phrase

logger = logging.getLogger("faq-bot")

_DATA_DIR = Path(__file__).resolve().parent.parent / "faq_data"
# a confident match can still be wrong, so no discount for topic-scoped search
_MATCH_THRESHOLD = 75
_TOPIC_MATCH_THRESHOLD = 75
_SCORER = fuzz.token_set_ratio  # WRatio scored unrelated short queries too high - see README

_stemmer = SnowballStemmer("spanish")

FALLBACK_MESSAGE = "\n".join((  # the question on its own line, as all the bot's own replies (client, 2026-12-01)
    phrase("fallback_opener", "Disculpe, no le he entendido bien.", "Otros mensajes", "No le entiende: disculpa"),
    phrase("fallback_question", "¿Me lo podría explicar de otra forma?", "Otros mensajes", "No le entiende: pregunta"),
))
# sent instead of guessing when a question is flagged ambiguous and topic isn't known yet
# which FAQ topic a question that fits several is about - said naturally (the slash read like a form)
CLARIFY_SERVICE_MESSAGE = "Para responderle bien, ¿sobre qué es su pregunta: sofás y sillas, colchones, alfombras y moquetas, o chinches?"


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
    # greetings, thanks and "quería saber si..." frame a question, they aren't what it's about:
    # "Hola buenas, quería saber si el IVA está incluido, gracias" is "¿el IVA está incluido?"
    "hola", "buenas", "buenos", "gracias", "queria", "quisiera", "saber", "gustaria", "favor",
})
# "buenas tardes" isn't about time: "tardes" and "tarda" ("¿cuánto tarda?") share a stem, so a
# request opening with "Buenas tardes" read as a question about how long something takes
_SALUTATION_RE = re.compile(r"\b(?:buen[oa]s?\s+(?:dias?|tardes?|noches?)|buen\s+dia)\b")


# "trabajais", "haceis": the stemmer takes that ending off only with its accent, and the accents are gone by then
_VOSOTROS_RE = re.compile(r"(?<=[a-z]{3})([ae])is$")


def _stem(word: str) -> str:
    stem = _stemmer.stem(word)  # "cobrabais", "limpiasteis" have no accent to lose
    return _stemmer.stem(_VOSOTROS_RE.sub(lambda m: {"a": "áis", "e": "éis"}[m.group(1)], word)) if stem == word else stem


def _flat(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()


def _normalize(text: str) -> str:
    """Lowercase, strip accents, drop salutations and stopwords, stem, then apply
    _STEM_ALIASES for the few known noun/verb pairs Snowball splits apart."""
    words = [w for w in re.findall(r"[a-z]+", _SALUTATION_RE.sub(" ", _flat(text))) if w not in _STOPWORDS]
    stems = (_flat(_stem(w)) for w in words)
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
    entries = _with_panel_changes(entries)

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


# entries taken out in the admin panel: not matched any more - still there for the steps that name one by its id
_REMOVED: Dict[str, dict] = {}
PANEL_SOURCE = "panel"  # source_file of an entry added in the admin panel


def _with_panel_changes(entries: list) -> list:
    """The FAQ as the client left it in the admin panel ("Respuestas a las preguntas frecuentes", app/panel.py): an answer or its
    questions changed, an entry added or taken out - over faq_data/, which a `git pull` updates. What can't be used is left out,
    and said: the bot starts with the rest."""
    changes = panel_store.at_start("faq") or {}
    changed, removed = changes.get("changed") or {}, set(changes.get("removed") or [])
    topics = {entry["topic"] for entry in entries}
    kept = []
    for entry in entries:
        change = changed.get(entry["id"]) or {}
        questions = [q.strip() for q in change.get("questions") or [] if isinstance(q, str) and q.strip()]
        answer = change.get("answer").strip() if isinstance(change.get("answer"), str) else ""
        entry["questions"], entry["answer"] = questions or entry["questions"], answer or entry["answer"]
        if entry["id"] in removed:
            _REMOVED[entry["id"]] = entry
        else:
            kept.append(entry)
    ids = {entry["id"] for entry in entries}
    for added in changes.get("added") or []:
        questions = [q.strip() for q in added.get("questions") or [] if isinstance(q, str) and q.strip()]
        answer = added.get("answer").strip() if isinstance(added.get("answer"), str) else ""
        if not (isinstance(added.get("id"), str) and added["id"] not in ids and added.get("topic") in topics and questions and answer):
            logger.error("panel: FAQ entry %r left out - it needs an id of its own, a topic of faq_data/, questions and an answer",
                         added.get("id"))
            continue
        ids.add(added["id"])
        kept.append({"id": added["id"], "category": (added.get("category") or "").strip() or "Añadida en el panel",
                     "questions": questions, "answer": answer, "source_file": PANEL_SOURCE, "topic": added["topic"]})
    if changed or removed or changes.get("added"):
        logger.info("panel: FAQ - %d changed, %d added, %d taken out", len(changed), len(changes.get("added") or []), len(removed))
    return kept


def shipped_entries() -> list:
    """The FAQ as faq_data/ has it, without the panel's changes - for the panel to show what an entry was."""
    entries = []
    for path in sorted(_DATA_DIR.glob("*.json")):
        with path.open(encoding="utf-8") as f:
            entries.extend({**entry, "topic": path.stem} for entry in json.load(f))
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


# faq_data/general.json's topic - questions that apply to every service (IVA, travel fee, invoices...)
GENERAL_TOPIC = "general"


def _mark_ambiguous_entries(entries: list) -> None:
    """Flag entries whose question collides with a different topic's question
    with a genuinely different answer, so a cold-start match on these asks
    for clarification instead of guessing. Once a topic is known, topic-scoped
    search already avoids the collision. Not a general entry: its answer is for every
    service, there's nothing to ask - but where a topic has its own, that one is used
    ("like": get_candidates).

    Uses IDF-weighted cosine similarity, not a plain fuzzy ratio over
    stemmed text - two questions sharing only generic, domain-wide words
    (every service has a "presupuesto", a "servicio", a "domicilio") used
    to score as a false collision just from that boilerplate overlap.
    """
    idf = _build_idf(entries)
    vectors = [_tfidf_vector(e["questions"][0], idf) for e in entries]

    for entry in entries:
        entry["ambiguous"], entry["like"] = False, set()

    for i, a in enumerate(entries):
        for j in range(i + 1, len(entries)):
            b = entries[j]
            if a["topic"] == b["topic"]:
                continue
            if a["answer"].strip() == b["answer"].strip():
                continue
            score = _cosine_similarity(vectors[i], vectors[j])
            if score >= _AMBIGUOUS_SIMILARITY_THRESHOLD:
                a["ambiguous"], b["ambiguous"] = a["topic"] != GENERAL_TOPIC, b["topic"] != GENERAL_TOPIC
                a["like"].add(b["topic"])
                b["like"].add(a["topic"])


_ENTRIES = _load_entries()
_mark_ambiguous_entries(_ENTRIES)
_PHRASE_TO_ENTRY = _build_phrase_index(_ENTRIES)
_TOPIC_PHRASE_TO_ENTRY = _build_topic_indexes(_ENTRIES)
_ENTRIES_BY_ID = {e["id"]: e for e in _ENTRIES}
# words the FAQ writes in lowercase - everyday words, not names ("camas", "tarifa", "feria"
# are towns too; "Sevilla" is always written capitalised): app/intake.py doesn't take them
# for a town unless the customer was answering our city question
EVERYDAY_WORDS = frozenset(
    word for entry in _ENTRIES for text in entry["questions"] + [entry["answer"]]
    for word in re.findall(r"[A-Za-z]+", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii"))
    if word.islower())
# how telling each stem is, over every question phrasing: "iva" (in a handful) says far
# more than "precio" or "incluye" (in dozens) - _best_match ranks its candidates by it
_PHRASE_IDF = {stem: math.log(len(_PHRASE_TO_ENTRY) / count) for stem, count in
               Counter(stem for phrase in _PHRASE_TO_ENTRY for stem in set(phrase.split())).items()}
_ENTRIES_BY_TOPIC: Dict[str, list] = {}
for _e in _ENTRIES:
    _ENTRIES_BY_TOPIC.setdefault(_e["topic"], []).append(_e)

logger.info("Flagged %d entries as cross-topic ambiguous (cold-start matches on these ask first)",
            sum(1 for e in _ENTRIES if e["ambiguous"]))


def get_entry_by_id(entry_id: str) -> Optional[dict]:
    return _ENTRIES_BY_ID.get(entry_id) or _REMOVED.get(entry_id)


def get_candidates(topic: Optional[str] = None) -> list:
    """The entries for `topic` and the general ones (IVA, travel fee... - they apply to
    every service), or every entry if topic is None/unknown. Used for the AI's
    candidate list (app/ai_match.py): without the general ones, "¿el IVA está
    incluido?" asked about a sofa could only be matched to a sofa entry - the AI
    picked the sofa price one. Not a general one the topic has its own of: where rugs are
    washed, not where everything is - nor, with no topic, a topic's own of a general one, which
    answers for all of them: "¿Vais a domicilio?" was asked which service it was about."""
    if topic and topic in _ENTRIES_BY_TOPIC:
        general = _ENTRIES_BY_TOPIC.get(GENERAL_TOPIC, []) if topic != GENERAL_TOPIC else []
        return _ENTRIES_BY_TOPIC[topic] + [entry for entry in general if topic not in entry["like"]]
    return [entry for entry in _ENTRIES if GENERAL_TOPIC not in entry["like"]]


def _idf_vector(normalized: str) -> Dict[str, float]:
    counts = Counter(normalized.split())
    return {stem: count * _PHRASE_IDF.get(stem, 0.0) for stem, count in counts.items()}


def _best_match(user_text: str, phrase_index: Dict[str, dict], threshold: int) -> "tuple[Optional[dict], float]":
    if not phrase_index:
        return None, 0.0

    normalized_query = _normalize(user_text)
    candidates = process.extract(
        normalized_query, phrase_index.keys(), scorer=_SCORER, score_cutoff=threshold, limit=5,
    )
    if not candidates:
        return None, 0.0

    # Every candidate here shares enough words with the message; which one it's about is
    # decided by the words that tell questions apart. token_set_ratio rates them alike -
    # "¿El precio incluye el IVA?" scored the chinches "¿El precio incluye una sola
    # visita...?" as high as the IVA question, and the chinches answer was sent. Ranked by
    # IDF-weighted overlap instead; then the score, then completeness (token_sort_ratio:
    # a question covering only part of the message doesn't beat one covering all of it).
    query_vector = _idf_vector(normalized_query)
    phrase, score, _ = max(candidates, key=lambda c: (
        round(_cosine_similarity(query_vector, _idf_vector(c[0])), 3), c[1],
        fuzz.token_sort_ratio(normalized_query, c[0])))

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


def as_written(user_text: str, entry: dict) -> bool:
    """The message is one of the entry's questions, word for word ("Hola, ¿trabajan a domicilio?"): nobody has to judge that
    match. Any other is only a candidate: the AI decides, and the two below tell only when it can't be asked (app/main.py)."""
    said = set(_normalize(user_text).split())
    return bool(said) and any(said == set(_normalize(q).split()) for q in entry["questions"])


def matches_both_ways(user_text: str, entry: dict) -> bool:
    """True when the message and one of the entry's questions have the same content
    words, give or take a typo or one word. find_entry's score (token_set_ratio)
    rates a match one way only: a message whose words are all inside a question
    scores 100 however much of the question is missing - "esta semana" against
    "¿Hacen recogida de alfombras los fines de semana?", "el fin de semana no
    puedo" 78. The same items aren't the same question: "¿Alfombras? ¿Y sofá? También colchón" isn't "¿Por qué es más importante
    limpiar el colchón que un sofá?"."""
    said = _normalize(user_text).split()
    for question in (_normalize(q).split() for q in entry["questions"]):
        telling = [word for word in question if word not in COMMON_STEMS]
        if _alike(said, question) >= _MATCH_THRESHOLD and (not telling or _alike(said, telling)):
            return True
    return False


def _alike(said: list, question: list) -> float:
    """How much of two questions is the same, 0-100, by whole words: letter by letter, "...disponibilidad y presupuesto para una
    limpieza a domicilio" was 75 like "¿El desplazamiento a domicilio está incluido en el presupuesto?", and a customer who
    asked for a quote was told about travel costs (the client, 2026-12-17: "No ha contestado bien")."""
    left = list(question)
    for word in said:
        same = next((w for w in left if w == word or (min(len(w), len(word)) >= 4 and Levenshtein.distance(w, word) <= 1)), None)
        if same is not None:
            left.remove(same)
    return 200 * (len(question) - len(left)) / (len(said) + len(question)) if said else 0


_PRICE_WORDS = frozenset(_normalize("precio precios presupuesto presupuestos cuesta cuestan costaria coste costo tarifa importe").split())
_HAVING = frozenset(_normalize("tengo tenemos").split())  # "Tengo un sofá, ¿lo recogéis?" isn't "¿Qué ocurre si llueve el día que tengo que recoger...?"


def fits(user_text: str, entry: dict) -> bool:
    """One of the entry's questions has most of the message's words - at least two, more
    than half of them, not counting words that many questions share ("¿Hacen factura?" /
    "¿Me pueden hacer una factura o justificante...?"; "Vivo en un tercero sin ascensor" /
    "¿Qué pasa si vivo en un piso sin ascensor?"; "precio" and "presupuesto" both name the
    price). Not one word in common: "en dos" isn't the second visit, "La casa tiene 90
    metros" isn't a 4x5 rug, "¿Puedo estar presente durante la limpieza?" isn't keeping the
    rug bagged. find_entry's score rates a match one way only (one shared word can give
    100) - without the AI, only a match that fits is used (app/main.py). Nor only what follows "si": "¿La recogéis en casa?"
    isn't "¿Hacen descuentos si recogen varias alfombras en la misma casa...?". What it costs, asked, is only in one about a price:
    "¿Cuál es el costo del servicio a domicilio?" isn't "¿Hacen servicio a domicilio?"."""
    said = set(_normalize(user_text).split())
    words = said - _PRICE_WORDS - COMMON_STEMS - _HAVING
    for question in entry["questions"]:
        stems = set(_normalize(question).split())
        shared, asked = words & stems, _asked(question)
        if len(shared) >= 2 and 2 * len(shared) > len(words) and (not asked or shared & asked) and (stems & _PRICE_WORDS or not said & _PRICE_WORDS):
            return True
    return False


_WHAT_IF = frozenset(_normalize("pasa ocurre hago hacen hacer debo").split())


def _asked(question: str) -> Set[str]:
    """What a question with a condition is about: "¿Hacen descuentos si...?" discounts. Empty when only the condition tells ("¿Qué pasa si...?"),
    or it has none."""
    main, condition, _ = re.split(r"(\bsi\b|$)", question, maxsplit=1, flags=re.I)
    return set(_normalize(main).split()) - COMMON_STEMS - _WHAT_IF if condition else set()


# words in more than one FAQ question out of ten ("puedo", "limpieza", "sofá"): sharing them says
# nothing about which question it is
COMMON_STEMS = frozenset(stem for stem, idf in _PHRASE_IDF.items() if math.exp(-idf) > 0.10)


_WHERE_RE = re.compile(r"\ba domicilio\b|\ben (?!seco\b)[^,;]*?(?=\s*(?:[,;]|\b[ye]\b|$))", re.I)


def names(what: str, entry: dict) -> bool:
    """One of the entry's questions is about `what` they ask us to do ("las almohadas") - not where: "toldos a domicilio", "el toldo en mi
    local" are about awnings."""
    said = set(_normalize(_WHERE_RE.sub(" ", what)).split()) - COMMON_STEMS
    return any(said & set(_normalize(question).split()) for question in entry["questions"])


# what some answers ask the customer for: "Nos pasas las medidas (ancho por largo) y te damos presupuesto", "...en cuanto nos
# envíes una foto", "Con las medidas aproximadas y una foto..."
PHOTO, SIZE = "photo", "size"
_ASKED_FOR_RE = {PHOTO: re.compile(r"\bfotos?\b"), SIZE: re.compile(r"\bmedidas?\b")}
_ASKS_THEM_RE = re.compile(
    r"\b(?:(?:nos|me) (?:pas|mand|envi|indi|dig|facilit|confirm)\w*|(?:pas|mand|envi|indic|facilit|confirm)\w*(?:nos|me)|"
    r"con (?:las|tus|sus|una|unas) (?:medidas|fotos?))\b")


def asked_for(text: str) -> Set[str]:
    """Which of PHOTO and SIZE a question of ours, or a sentence that asks for something, is about."""
    said = _flat(text)
    return {what for what, words in _ASKED_FOR_RE.items() if words.search(said)}


def without_asking(answer: str, given: Set[str]) -> str:
    """An answer without the sentences that ask for what the customer has given us already (`given`: PHOTO, SIZE) - the
    client, 2026-12-10, on a rug whose size was asked again: "las medidas ya están arriba" -, or is asked for right after it.
    "" when it says nothing else."""
    def asks_again(sentence: str) -> bool:
        return bool(_ASKS_THEM_RE.search(_flat(sentence)) and asked_for(sentence) & given)
    return "".join(s for s in re.split(r"(?<=[.!?])(?=\s)", answer) if not asks_again(s)).strip()


def asks_them(answer: str) -> bool:
    """The answer asks the customer for a photo or the measurements."""
    return without_asking(answer, {PHOTO, SIZE}) != answer.strip()


def find_answer(user_text: str, topic: Optional[str] = None) -> Optional[str]:
    """Best-matching FAQ answer, or None if nothing scores above threshold."""
    entry, _ = find_entry(user_text, topic=topic)
    return entry["answer"] if entry else None


def _clean_for_greeting(text: str) -> str:
    """Lowercase, strip accents, drop everything but letters/spaces. Not
    stemmed/truncated like _normalize() - greeting words are short, so
    collapsing them further only makes unrelated words look alike. A line break or a comma
    separates two words ("Ok / Gracias", "Hola,buenas tardes")."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z]+", " ", text.lower()).strip()


def is_greeting_like(text: str, triggers) -> bool:
    """True if `text` is only greeting words - every word one of the words in
    `triggers`, give or take a typo: "hola", "holaa", "Hola, buenos días",
    "Muy buenas", "Buenas, ¿qué tal?" match; "chinches" or a real question
    starting with "hola" don't. Word by word, not the whole message against each
    trigger: people combine greetings freely, and "Hola, buenos días" - the most
    common way to open a chat in Spain - matched none of the triggers whole, so
    it got "no le he entendido".

    Uses plain Levenshtein distance capped relative to the word's own length,
    not a ratio: a ratio over short strings swings wildly (e.g. "chin" vs "hi"
    scored 67% on token_sort_ratio - closer to a match than a typo of "hola"
    would). One typo per four letters: "hola"/"buenas" allow one, a 2-3 letter
    word ("hi", "hey", "dia") none - "si" is one letter from "hi", and a "sí"
    answering our question was greeted back as a new conversation.
    """
    def words_of(phrase: str) -> list:  # "holaaa" -> "hola": a drawn-out greeting isn't a typo
        return [re.sub(r"(\w)\1+", r"\1", word) for word in _clean_for_greeting(phrase).split()]

    def greeting_word(word: str) -> bool:
        if word in vocabulary:
            return True
        if word in _ACK_WORDS:  # a word of its own ("bueno", "vale") isn't a typo of a greeting ("buenos")
            return False
        return any(Levenshtein.distance(word, known) <= len(known) // 4 for known in vocabulary)

    words = words_of(text)
    if not words:
        return False
    vocabulary = {word for trigger in triggers for word in words_of(trigger)}
    return all(greeting_word(word) for word in words)


# a message made only of these words is just an acknowledgement ("vale, muchas gracias",
# "hola, gracias", "gracias, buenas noches")
_ACK_WORDS = frozenset("""
    ok oke okei okey okay oki okis vale gracias muchas muchisimas mil perfecto perfecta genial
    estupendo de acuerdo entendido claro si listo bueno muy bien por la el
    informacion info todo a usted ti igualmente hasta luego pronto adios saludos
    un saludo venga dale super jaja jajaja jeje hola buenas buenos buen dia dias
    tardes noches vaya que tenga tengas tengan feliz
    oks okok sisi ah fenomenal confirmado confirmada amable ustedes vosotros vosotras
""".split())


# "gracias por todo", "gracias por la info": on its own, "todo" answers "¿Qué desea lavar?", and "info" asks for it
_NOT_ALONE = frozenset({"todo", "informacion", "info"})


def is_acknowledgement(text: str) -> bool:
    """True for a pure acknowledgement - "vale", "ok gracias", "de acuerdo",
    a lone emoji. There's nothing to answer, so the bot must not reply
    "no te he entendido". Words of 5+ letters may have one typo
    ("grasias"); any word outside the list makes it a real message."""
    if not re.search(r"[^\W_]", text):  # no letters or digits at all: emoji/punctuation only
        return True
    if re.search(r"\d", text) or "?" in text:  # "¿qué?" expects an answer
        return False
    words = [re.sub(r"(\w)\1+", r"\1", word) for word in _clean_for_greeting(text).split()]  # "graciasss"
    return bool(words) and all(_is_ack_word(word) for word in words) and not _NOT_ALONE.issuperset(words)


def thanks_in(text: str) -> bool:
    """It thanks us: "gracias" - "muchas gracias", "mil gracias", "grasias" too (a typo, as is_acknowledgement takes it)."""
    words = [re.sub(r"(\w)\1+", r"\1", word) for word in _clean_for_greeting(text).split()]
    return any(word == "gracias" or (len(word) >= 5 and Levenshtein.distance(word, "gracias") <= 1) for word in words)


def _is_ack_word(word: str) -> bool:
    if word in _ACK_WORDS:
        return True
    return len(word) >= 5 and any(
        len(ack) >= 5 and Levenshtein.distance(word, ack) <= 1 for ack in _ACK_WORDS
    )
