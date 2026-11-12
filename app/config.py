import os
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from dotenv import load_dotenv

load_dotenv()


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    human_pause_minutes: float
    review_pause_days: float
    staff_notify_numbers: Tuple[str, ...]
    staff_notify_template: Optional[str]
    webhook_shared_secret: Optional[str]
    openai_api_key: Optional[str]
    openai_model: str
    openai_reasoning_effort: Optional[str]
    openai_photo_model: str
    openai_photo_reasoning_effort: Optional[str]
    enable_buttons: bool
    photo_analysis: bool
    database_path: str


settings = Settings(
    human_pause_minutes=float(os.getenv("HUMAN_PAUSE_MINUTES", "60")),
    # once a request is complete it's with staff (price, the customer's answer, the appointment) and the
    # bot stays quiet - until staff type /bot, or the chat has been quiet this long
    review_pause_days=float(os.getenv("REVIEW_PAUSE_DAYS", "14")),
    # staff WhatsApp numbers told when a request is theirs (and the bot has gone quiet), in
    # international digits; the template reaches them any time - see app/staff.py
    staff_notify_numbers=tuple(re.sub(r"\D", "", n) for n in os.getenv("STAFF_NOTIFY_NUMBERS", "").split(",")
                               if re.sub(r"\D", "", n)),
    staff_notify_template=os.getenv("STAFF_NOTIFY_TEMPLATE") or None,
    webhook_shared_secret=os.getenv("WEBHOOK_SHARED_SECRET") or None,
    openai_api_key=os.getenv("OPENAI_API_KEY") or None,
    # the flagship - the most capable at reading photos (seats, chaise longue, dirt) and messages
    openai_model=os.getenv("OPENAI_MODEL", "gpt-6-astra"),
    # gpt-6-astra / gpt-6.1-sol need at least "low"; "none" (gpt-6.1-terra / gpt-6-luna only) is faster
    openai_reasoning_effort=os.getenv("OPENAI_REASONING_EFFORT", "low") or None,
    # reading customers' photos - where most of the quote's details come from: the strongest
    # model, thinking hard (defaults to OPENAI_MODEL)
    openai_photo_model=os.getenv("OPENAI_PHOTO_MODEL") or os.getenv("OPENAI_MODEL", "gpt-6-astra"),
    openai_photo_reasoning_effort=os.getenv("OPENAI_PHOTO_REASONING_EFFORT", "high") or None,
    # off by default - a "talk to a human" button is itself a tell it's a bot (client feedback)
    enable_buttons=_bool_env("ENABLE_BUTTONS", False),
    # customers' photos are sent to OpenAI to read what they show (seats, dirt level...) for the
    # price - off: a photo only counts as received, and staff judge it
    photo_analysis=_bool_env("PHOTO_ANALYSIS", True),
    database_path=os.getenv("DATABASE_PATH", "data/bot.db"),
)
