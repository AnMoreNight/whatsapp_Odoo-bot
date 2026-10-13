"""Per-contact topic memory - lets the bot know which service a conversation
is about, so near-identical cross-file FAQ questions don't collide.

Topic keys MUST match faq_data/*.json filenames (minus .json) - app/faq.py
derives each entry's topic from its source file.
"""

import re
from typing import Optional

_TOPIC_KEYWORDS = {
    "chinches": [r"\bchinche"],
    "colchones": [r"\bcolch[oó]n"],
    "alfombras_moquetas": [r"\balfombra", r"\bmoqueta"],
    "sofas": [r"\bsof[aá]", r"\bsill[oó]n", r"\btapicer"],
}

_current_topic: dict = {}  # (channel_id, contact) -> topic key

# holds the customer's original question while we've asked "which service do you mean?"
_pending_question: dict = {}  # (channel_id, contact) -> original question text


def detect_topic_mention(text: str) -> Optional[str]:
    """If the text explicitly names a service, return its topic key."""
    lowered = text.lower()
    for topic, patterns in _TOPIC_KEYWORDS.items():
        for pattern in patterns:
            if re.search(pattern, lowered):
                return topic
    return None


def get_topic(channel_id: str, contact: str) -> Optional[str]:
    return _current_topic.get((channel_id, contact))


def set_topic(channel_id: str, contact: str, topic: str) -> None:
    _current_topic[(channel_id, contact)] = topic


def get_pending_question(channel_id: str, contact: str) -> Optional[str]:
    return _pending_question.get((channel_id, contact))


def set_pending_question(channel_id: str, contact: str, question: str) -> None:
    _pending_question[(channel_id, contact)] = question


def clear_pending_question(channel_id: str, contact: str) -> None:
    _pending_question.pop((channel_id, contact), None)
