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
    staff_notify_photo_template: Optional[str]
    staff_extra_photo_template: Optional[str]
    staff_date_template: Optional[str]
    odoo_url: Optional[str]
    odoo_db: Optional[str]
    odoo_api_key: Optional[str]
    odoo_review_user: Optional[str]
    odoo_poll_seconds: float
    odoo_staff_chat_days: float
    webhook_shared_secret: Optional[str]
    openai_api_key: Optional[str]
    openai_model: str
    openai_reasoning_effort: Optional[str]
    openai_photo_model: str
    openai_photo_reasoning_effort: Optional[str]
    enable_buttons: bool
    photo_analysis: bool
    reply_wait_seconds: float
    next_day_reminder: bool
    database_path: str
    admin_password: Optional[str] = None
    follow_ups: bool = True


settings = Settings(
    human_pause_minutes=float(os.getenv("HUMAN_PAUSE_MINUTES", "60")),
    # once a request is complete it's with staff (price, the customer's answer, the appointment) - the bot
    # still answers the customer's other questions - until staff type /bot, or the chat has been quiet this long
    review_pause_days=float(os.getenv("REVIEW_PAUSE_DAYS", "14")),
    # staff WhatsApp numbers told when a request is waiting for their price, in
    # international digits; the template reaches them any time - see app/staff.py
    staff_notify_numbers=tuple(re.sub(r"\D", "", n) for n in os.getenv("STAFF_NOTIFY_NUMBERS", "").split(",")
                               if re.sub(r"\D", "", n)),
    staff_notify_template=os.getenv("STAFF_NOTIFY_TEMPLATE") or None,
    # the same notice with the customer's first photo on top (a template with an image header),
    # and one more message per further photo - see app/staff.py; unset = the notice without photos
    staff_notify_photo_template=os.getenv("STAFF_NOTIFY_PHOTO_TEMPLATE") or None,
    staff_extra_photo_template=os.getenv("STAFF_EXTRA_PHOTO_TEMPLATE") or None,
    # a customer asking for a date (app/staff.py notify_date_request) - unset = as the request
    # notice (STAFF_NOTIFY_TEMPLATE) with the date request under "Revisar"
    staff_date_template=os.getenv("STAFF_DATE_TEMPLATE") or None,
    # the client's Odoo (app/odoo.py): each request goes to the customer's contact there. Needs
    # an API key (Odoo's docs reserve the API for the Custom plan; on the client's Standard plan it works
    # as of 2026-11-17 - if Odoo starts refusing it, the sync waits and retries). Unset = no Odoo sync
    odoo_url=(os.getenv("ODOO_URL") or "").rstrip("/") or None,  # https://sr-cleaner.odoo.com
    odoo_db=os.getenv("ODOO_DB") or None,  # sr-cleaner
    odoo_api_key=os.getenv("ODOO_API_KEY") or None,  # Preferencias -> Seguridad de la cuenta -> Nueva clave API
    odoo_review_user=os.getenv("ODOO_REVIEW_USER") or None,  # login of who gets "Revisar presupuesto"
    # a number answered through Odoo (app/odoo_channel.py): how often its new messages are read. And, on any
    # number, how long after staff's last message a conversation is still going on with them (app/history.py)
    odoo_poll_seconds=float(os.getenv("ODOO_POLL_SECONDS", "3")),
    odoo_staff_chat_days=float(os.getenv("ODOO_STAFF_CHAT_DAYS", "7")),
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
    # customers send several messages at once ("Un sofá", "En Córdoba"; an album of photos) and
    # they arrive one by one: what we still need is asked once none has come for this long - one
    # reply to all of them (0 = reply to each message straight away)
    reply_wait_seconds=float(os.getenv("REPLY_WAIT_SECONDS", "3")),
    # who hasn't sent what we asked them for (the photo, the measurements...) is reminded once, the next day (app/reminder.py)
    next_day_reminder=_bool_env("NEXT_DAY_REMINDER", True),
    database_path=os.getenv("DATABASE_PATH", "data/bot.db"),
    # the admin panel (app/panel.py, /admin): its password - without one, there's no panel
    admin_password=os.getenv("ADMIN_PASSWORD") or None,
    # the messages the bot sends on its own day (app/followups.py): each one on or off in the admin panel - this, all of them; and
    # its checks that the numbers deliver (app/whatsapp.py watch_health, app/odoo_channel.py _check_delivery). False: a test copy
    follow_ups=_bool_env("FOLLOW_UPS", True),
)
