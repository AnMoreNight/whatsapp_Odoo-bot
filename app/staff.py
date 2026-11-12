"""Tells staff a quote request is theirs. When the intake is complete the bot stops
answering that customer (app/main.py _complete_intake) - this is how staff know:
a WhatsApp message to each STAFF_NOTIFY_NUMBERS, from the business number the
customer wrote to, with the summary card and how to hand the customer back.

WhatsApp only delivers free text within 24 h of the recipient last writing to the
business number. Outside that it takes an approved template: with
STAFF_NOTIFY_TEMPLATE set, the card goes as that template (TEMPLATE_BODY below,
registered in the 360dialog Hub as a Utility template in Spanish); without it, as
plain text - fine for testing, not for production."""

import logging
import re
from typing import List

from app import quote
from app.channels import Channel, business_numbers
from app.config import settings
from app.whatsapp import send_template_message, send_text_message

logger = logging.getLogger("faq-bot")

HEADLINE = "Nueva solicitud de presupuesto. El bot ha dejado de contestar a este cliente hasta que ustedes terminen."
FOOTER = "Cuando terminen con este cliente, escriban /bot en su chat y el bot volverá a atenderle."

# The template to register, word for word - {{1}}..{{7}} are quote.card_fields() in order.
TEMPLATE_BODY = f"""{HEADLINE}

Cliente: {{{{1}}}}
Ciudad: {{{{2}}}}
Qué desea lavar: {{{{3}}}}
Para cuándo: {{{{4}}}}
Fotos: {{{{5}}}}
Precio sugerido: {{{{6}}}}
Revisar: {{{{7}}}}

{FOOTER}"""
TEMPLATE_LANGUAGE = "es"

# a template message can't run past 1024 characters - each field gets its share, the rest is in the chat
_MAX_PARAMETER = {"Cliente": 60, "Ciudad": 70, "Qué desea lavar": 200, "Para cuándo": 50,
                  "Fotos": 100, "Precio sugerido": 100, "Revisar": 110}

if not settings.staff_notify_numbers:
    logger.warning("STAFF_NOTIFY_NUMBERS not set - staff won't be told when a quote request is "
                   "waiting for them (the card is only in this log).")


def _parameter(label: str, value: str, items: List[str]) -> str:
    """One template field on one line: WhatsApp refuses line breaks, tabs and long runs of spaces."""
    text = f"{value} - {'; '.join(items)}" if value and items else value or "; ".join(items)
    text = re.sub(r"\s+", " ", text).strip() or "-"
    limit = _MAX_PARAMETER[label]
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def notify(channel: Channel, request: dict) -> None:
    """Tell staff this request is waiting for them and the bot has gone quiet for the customer."""
    if not settings.staff_notify_numbers:
        logger.warning("[%s] request %s is waiting for staff, but STAFF_NOTIFY_NUMBERS is empty - nobody was told",
                       channel.id, request["id"])
        return
    for number in settings.staff_notify_numbers:
        if number in business_numbers():
            # sending to itself fails; to our other number, that number's bot would answer it - and back again
            logger.warning("[%s] STAFF_NOTIFY_NUMBERS has %s, one of our own business numbers - skipped: "
                           "use a staff member's own WhatsApp", channel.id, number)
            continue
        if settings.staff_notify_template:
            parameters = [_parameter(*field) for field in quote.card_fields(request)]
            send_template_message(channel, number, settings.staff_notify_template, TEMPLATE_LANGUAGE, parameters)
        else:
            send_text_message(channel, number, f"{HEADLINE}\n\n{quote.card(request)}\n\n{FOOTER}")
    logger.info("[%s] staff told about request %s (%s)", channel.id, request["id"],
                "template " + settings.staff_notify_template if settings.staff_notify_template else "plain text")
