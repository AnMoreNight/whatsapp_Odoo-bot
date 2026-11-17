"""Tells staff a quote request is theirs to price. When the intake is complete
(app/main.py _complete_intake) - or the customer adds an item to it - each
STAFF_NOTIFY_NUMBERS gets a WhatsApp message from the business number the customer
wrote to, with the summary card. The bot keeps answering the customer's other
questions; the price and the appointment are staff's.

WhatsApp only delivers free text within 24 h of the recipient last writing to the
business number. Outside that it takes an approved template: with
STAFF_NOTIFY_TEMPLATE set, the card goes as that template (TEMPLATE_BODY below,
registered in the 360dialog Hub as a Utility template in Spanish); without it, as
plain text - fine for testing, not for production.

The customer's photos go with it (the client's wish): with STAFF_NOTIFY_PHOTO_TEMPLATE
set - the same body under an image header - the notice carries the first photo, and
each further one comes as STAFF_EXTRA_PHOTO_TEMPLATE (an image and EXTRA_PHOTO_BODY).
A template carries one image, so that's one message per photo, up to MAX_PHOTOS. A
photo that can't be fetched or sent leaves the notice as the text-only template:
staff are always told."""

import logging
import re
from typing import List, Optional, Sequence, Tuple

from app import quote
from app.background import run_alongside
from app.channels import Channel, business_numbers
from app.config import settings
from app.whatsapp import (MAX_IMAGE_BYTES, UPLOADABLE_IMAGE_TYPES, download_media, send_template_message,
                          send_text_message, upload_media)

logger = logging.getLogger("faq-bot")

HEADLINE = ("Solicitud de presupuesto para revisar. El precio y la cita los dan ustedes; "
            "el bot sigue respondiendo las demás preguntas del cliente.")
FOOTER = ("Cuando ustedes le escriben, el bot deja de contestarle mientras le atienden. "
          "Al terminar con esta solicitud, escriban /bot en su chat.")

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
# The template each further photo goes as, word for word, under the photo: {{1}} the
# customer (as on the card), {{2}} which photo, {{3}} how many.
EXTRA_PHOTO_BODY = ("Otra foto que el cliente {{1}} ha enviado para su solicitud de presupuesto "
                    "(foto {{2}} de {{3}}). El resto de la conversación está en su chat.")
MAX_PHOTOS = 5  # forwarded per notice - any more are in the chat

# A template message can't run past 1024 characters, fields included (Meta's limit): what the
# fixed text leaves is shared out between the fields. A field shorter than its share hands the
# rest to the others - "Para cuándo: Mañana" leaves room for the item list - and only when the
# whole card can't fit are the longest fields cut, each to its share; the rest is in the chat
_TEMPLATE_LIMIT = 1024
_SHARES = {"Cliente": 6, "Ciudad": 7, "Qué desea lavar": 20, "Para cuándo": 5, "Fotos": 10,
           "Precio sugerido": 10, "Revisar": 11}
_ROOM = _TEMPLATE_LIMIT - len(re.sub(r"\{\{\d+\}\}", "", TEMPLATE_BODY))

if not settings.staff_notify_numbers:
    logger.warning("STAFF_NOTIFY_NUMBERS not set - staff won't be told when a quote request is "
                   "waiting for them (the card is only in this log).")


def _one_line(value: str, items: List[str]) -> str:
    """A template field on one line: WhatsApp refuses line breaks, tabs and long runs of spaces."""
    text = f"{value} - {'; '.join(items)}" if value and items else value or "; ".join(items)
    return re.sub(r"\s+", " ", text).strip() or "-"


def _parameters(fields: List[Tuple[str, str, List[str]]]) -> List[str]:
    """The seven template fields, fitted into the room the fixed text leaves: fields that fit
    their share stay whole and pass what they don't use on; the rest share what's left, by
    their shares, and are cut with "…" only if they still don't fit."""
    texts = {label: _one_line(value, items) for label, value, items in fields}
    room, limits, open_fields = _ROOM, {}, dict(texts)
    while open_fields:
        total = sum(_SHARES[label] for label in open_fields)
        fitting = {label: t for label, t in open_fields.items() if len(t) <= room * _SHARES[label] // total}
        if not fitting:
            limits.update({label: room * _SHARES[label] // total for label in open_fields})
            break
        for label, text in fitting.items():
            limits[label] = len(text)
            room -= len(text)
            del open_fields[label]
    return [t if len(t) <= limits[label] else t[:limits[label] - 1].rstrip() + "…" for label, t in texts.items()]


def _staff_numbers(channel: Channel, request: dict) -> List[str]:
    if not settings.staff_notify_numbers:
        logger.warning("[%s] request %s is waiting for staff, but STAFF_NOTIFY_NUMBERS is empty - nobody was told",
                       channel.id, request["id"])
    numbers = []
    for number in settings.staff_notify_numbers:
        if number in business_numbers():
            # sending to itself fails; to our other number, that number's bot would answer it - and back again
            logger.warning("[%s] STAFF_NOTIFY_NUMBERS has %s, one of our own business numbers - skipped: "
                           "use a staff member's own WhatsApp", channel.id, number)
        else:
            numbers.append(number)
    return numbers



def notify(channel: Channel, request: dict, photos: Sequence[dict] = ()) -> None:
    """Tell staff this request (new, or with an item added) is waiting for their price -
    with the customer's `photos` of it ({"id", "mime_type"} from the webhook) when the
    photo templates are set."""
    numbers = _staff_numbers(channel, request)
    if not numbers:
        return
    if photos and settings.staff_notify_template and settings.staff_notify_photo_template:
        run_alongside(_notify_with_photos(channel, numbers, request, list(photos)[:MAX_PHOTOS]))
        return
    for number in numbers:
        if settings.staff_notify_template:
            parameters = _parameters(quote.card_fields(request))
            send_template_message(channel, number, settings.staff_notify_template, TEMPLATE_LANGUAGE, parameters)
        else:
            send_text_message(channel, number, f"{HEADLINE}\n\n{quote.card(request)}\n\n{FOOTER}")
    logger.info("[%s] staff told about request %s (%s)", channel.id, request["id"],
                "template " + settings.staff_notify_template if settings.staff_notify_template else "plain text")


async def _sendable(channel: Channel, media: dict) -> Optional[str]:
    """The customer's photo, fetched and uploaded again so a message to staff can carry
    it (a media id) - None if it can't be: not a JPEG/PNG, over 5 MB, or 360dialog refused."""
    downloaded = await download_media(channel, media)
    if downloaded is None:
        return None
    data, mime_type = downloaded
    mime_type = (mime_type or "").split(";")[0].strip()
    if mime_type not in UPLOADABLE_IMAGE_TYPES or len(data) > MAX_IMAGE_BYTES:
        logger.info("[%s] photo %s not forwarded to staff (%s, %d bytes) - it's in the chat",
                    channel.id, media.get("id"), mime_type, len(data))
        return None
    return await upload_media(channel, data, mime_type)


def _customer(request: dict) -> str:
    customer = request["customer"]
    return f"{customer['name'] or '-'} (+{customer['phone']})"


async def _notify_with_photos(channel: Channel, numbers: List[str], request: dict, photos: List[dict]) -> None:
    uploaded = [media_id for media_id in [await _sendable(channel, media) for media in photos] if media_id]
    parameters = _parameters(quote.card_fields(request))
    for number in numbers:
        if not (uploaded and send_template_message(channel, number, settings.staff_notify_photo_template,
                                                   TEMPLATE_LANGUAGE, parameters, header_image_id=uploaded[0])):
            # no photo could be sent (or the photo template isn't approved): the notice without it
            send_template_message(channel, number, settings.staff_notify_template, TEMPLATE_LANGUAGE, parameters)
            continue
        if settings.staff_extra_photo_template:
            for index, media_id in enumerate(uploaded[1:], start=2):
                send_template_message(channel, number, settings.staff_extra_photo_template, TEMPLATE_LANGUAGE,
                                      [_customer(request), str(index), str(len(uploaded))], header_image_id=media_id)
    logger.info("[%s] staff told about request %s (template %s, %d of %d photo(s) attached)", channel.id,
                request["id"], settings.staff_notify_photo_template if uploaded else settings.staff_notify_template,
                len(uploaded), len(photos))


def forward_photo(channel: Channel, request: dict, media: dict) -> None:
    """Another photo of what staff already have, sent while they have the request:
    forwarded on its own (STAFF_EXTRA_PHOTO_TEMPLATE) - it's in the chat either way."""
    if not settings.staff_extra_photo_template:
        return
    numbers = _staff_numbers(channel, request)
    if numbers:
        run_alongside(_forward_photo(channel, numbers, request, media))


async def _forward_photo(channel: Channel, numbers: List[str], request: dict, media: dict) -> None:
    media_id = await _sendable(channel, media)
    if media_id is None:
        return
    count = str(request["photos"])  # it's the latest of the request's photos
    for number in numbers:
        send_template_message(channel, number, settings.staff_extra_photo_template, TEMPLATE_LANGUAGE,
                              [_customer(request), count, count], header_image_id=media_id)
    logger.info("[%s] another photo of request %s forwarded to staff", channel.id, request["id"])
