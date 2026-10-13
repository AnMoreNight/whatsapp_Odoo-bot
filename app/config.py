import os
from dataclasses import dataclass
from typing import Optional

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
    webhook_shared_secret: Optional[str]
    openai_api_key: Optional[str]
    openai_model: str
    enable_buttons: bool


settings = Settings(
    human_pause_minutes=float(os.getenv("HUMAN_PAUSE_MINUTES", "60")),
    webhook_shared_secret=os.getenv("WEBHOOK_SHARED_SECRET") or None,
    openai_api_key=os.getenv("OPENAI_API_KEY") or None,
    openai_model=os.getenv("OPENAI_MODEL", "gpt-6-luna"),
    # off by default - a "talk to a human" button is itself a tell it's a bot (client feedback)
    enable_buttons=_bool_env("ENABLE_BUTTONS", False),
)
