"""Human-takeover tracking, per (channel, customer).

A human agent replying from the Business App, or the customer tapping
"talk to a human", pauses the bot for HUMAN_PAUSE_MINUTES (or until the
agent types the resume keyword - see main.py).

In-memory only, per process - move to Redis/a DB table if ever scaled to
multiple workers.
"""

import time

from app.config import settings

_last_human_activity: dict = {}  # (channel_id, contact_wa_id) -> unix timestamp


def mark_human_active(channel_id: str, contact: str) -> None:
    _last_human_activity[(channel_id, contact)] = time.time()


def resume_bot(channel_id: str, contact: str) -> None:
    """Clear the pause immediately - the human agent explicitly handed back to the bot."""
    _last_human_activity.pop((channel_id, contact), None)


def is_bot_paused(channel_id: str, contact: str) -> bool:
    last = _last_human_activity.get((channel_id, contact))
    if last is None:
        return False
    elapsed_minutes = (time.time() - last) / 60
    return elapsed_minutes < settings.human_pause_minutes
