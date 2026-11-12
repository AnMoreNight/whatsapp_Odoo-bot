"""Which FAQ topic a message names - so near-identical cross-file FAQ questions
don't collide. The topic itself is remembered on the Conversation.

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


def detect_topic_mention(text: str) -> Optional[str]:
    """If the text explicitly names a service, return its topic key."""
    lowered = text.lower()
    for topic, patterns in _TOPIC_KEYWORDS.items():
        for pattern in patterns:
            if re.search(pattern, lowered):
                return topic
    return None
