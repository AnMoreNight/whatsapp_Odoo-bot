"""Registry of WhatsApp channels (one per business number), backed by channels.json.
Each number is a separate 360dialog channel with its own API key and webhook
URL (/webhook/{id}) - this is the only place that knows "which number". A number
connected to the client's Odoo (its own WhatsApp app) is a channel with "provider":
"odoo": the bot reads and answers it through Odoo (app/odoo_channel.py)."""

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("faq-bot")

_CONFIG_PATH = Path(__file__).resolve().parent.parent / "channels.json"

# prod base; Sandbox uses https://waba-sandbox.360dialog.io/v1 - override per-channel in channels.json
_DEFAULT_API_BASE_URL = "https://waba-v2.360dialog.io"


@dataclass(frozen=True)
class Channel:
    id: str                   # used in the webhook path: /webhook/{id} - keep it long & unguessable
    label: str                 # human-readable, for logs only
    api_key: str                # 360dialog D360-API-KEY for this number/sandbox
    phone_number: str           # for logs only, not used to route anything
    api_base_url: str           # prod or sandbox base URL
    send_read_receipts: bool    # off for sandbox to save its 200-message quota
    provider: str = "360dialog"  # "odoo": a number connected to Odoo's WhatsApp app, answered through Odoo
    odoo_account_id: Optional[int] = None  # that number's WhatsApp account in Odoo (whatsapp.account id)
    notify_via: Optional[str] = None  # the channel staff notices go out from (Odoo can't send them for the bot)
    enabled: bool = True  # an Odoo channel is only read and answered when on


def _load_channels() -> dict:
    if not _CONFIG_PATH.exists():
        raise RuntimeError(
            "channels.json not found. Copy channels.example.json to channels.json "
            "and fill in one entry per WhatsApp number / 360dialog channel."
        )
    with _CONFIG_PATH.open(encoding="utf-8") as f:
        raw = json.load(f)

    channels = {}
    for entry in raw.get("channels", []):
        provider = entry.get("provider", "360dialog")
        channel = Channel(
            id=entry["id"],
            label=entry.get("label", entry["id"]),
            api_key=entry.get("d360_api_key", ""),
            phone_number=entry.get("phone_number", ""),
            api_base_url=entry.get("api_base_url", _DEFAULT_API_BASE_URL),
            send_read_receipts=entry.get("send_read_receipts", True) and provider != "odoo",
            provider=provider,
            odoo_account_id=entry.get("odoo_account_id"),
            notify_via=entry.get("notify_via"),
            enabled=entry.get("enabled", True),
        )
        if provider not in ("360dialog", "odoo"):
            raise RuntimeError(f"channels.json: {channel.id} has unknown provider {provider!r}")
        if provider == "odoo" and not isinstance(channel.odoo_account_id, int):
            raise RuntimeError(f"channels.json: {channel.id} is an Odoo channel without odoo_account_id")
        if provider == "360dialog" and not channel.api_key:
            raise RuntimeError(f"channels.json: {channel.id} has no d360_api_key")
        channels[channel.id] = channel

    if not channels:
        raise RuntimeError("channels.json has no channels configured.")

    logger.info(
        "Loaded %d WhatsApp channel(s): %s",
        len(channels),
        ", ".join(f"{c.label} ({c.id})" for c in channels.values()),
    )
    return channels


_CHANNELS = _load_channels()


def get_channel(channel_id: str) -> Optional[Channel]:
    return _CHANNELS.get(channel_id)


def all_channels() -> list:
    return list(_CHANNELS.values())


def business_numbers() -> set:
    """Our own WhatsApp numbers, digits only."""
    return {re.sub(r"\D", "", c.phone_number) for c in _CHANNELS.values() if c.phone_number}
