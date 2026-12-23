"""Tells staff a quote request is theirs to price. When the intake is complete
(app/main.py _complete_intake) - or the customer adds an item to it - each
STAFF_NOTIFY_NUMBERS gets a WhatsApp message from the business number the customer
wrote to, with the summary card: the client wants those of each number from that number,
in a chat of their own (2026-12-17). The bot keeps answering the customer's other
questions; the price and the appointment are staff's.

WhatsApp only delivers free text within 24 h of the recipient last writing to the
business number. Outside that it takes an approved template: with
STAFF_NOTIFY_TEMPLATE set, the card goes as that template (TEMPLATE_BODY below,
registered in the 360dialog Hub as a Utility template in Spanish); without it, as
plain text - fine for testing, not for production.

The number answered through Odoo sends its own templates, with the same names and bodies, registered
in Odoo (app/odoo_channel.py send_template). While Meta hasn't approved one, or when Odoo can't send it,
staff are told from the number in its "notify_via" (channels.json), and the notice says which number the
customer wrote to: "Ana (+34611222333) - escribió al 644 30 79 35".

The customer's photos go with it (the client's wish): with STAFF_NOTIFY_PHOTO_TEMPLATE
set - the same body under an image header - the notice carries the first photo, and
each further one comes as STAFF_EXTRA_PHOTO_TEMPLATE (an image and EXTRA_PHOTO_BODY).
A template carries one image, so that's one message per photo, up to MAX_PHOTOS. A
photo that can't be fetched or sent leaves the notice as the text-only template:
staff are always told.

A customer who wants it done - accepted the price, asked for a date, or said when they
need it - is a notice of its own: the date is staff's to give ("me debe de avisar a mí
para que yo le diga fecha") (notify_date_request): STAFF_DATE_TEMPLATE
(DATE_TEMPLATE_BODY) once approved; until then the request notice's template, "DARLE
FECHA..." first under "Revisar". And so is one who was told "En breve un comercial se pondrá en
contacto con usted." (notify_waiting): "ESCRIBIRLE..." first under "Revisar" - and one who calls off
their appointment, or gives up on the quote half-way."""

import logging
import re
import time
from functools import partial
from typing import Any, Awaitable, Callable, List, Optional, Sequence, Tuple

from app import budget, odoo_channel, quote
from app.background import run_alongside
from app.channels import Channel, business_numbers, get_channel
from app.config import settings
from app.intake import spain_day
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

DATE_HEADLINE = "Hay que darle fecha al cliente para la limpieza. La fecha la dan ustedes: escríbanle desde su chat."
# The date-request template to register, word for word: {{1}} the customer, {{2}} what they
# wrote, {{3}} what to clean, {{4}} the city, {{5}} the price, {{6}} when they need it.
DATE_TEMPLATE_BODY = """Hay que darle fecha al cliente {{1}} para la limpieza.

Su mensaje: {{2}}
Qué desea lavar: {{3}}
Ciudad: {{4}}
Precio: {{5}}
Para cuándo: {{6}}

La fecha la dan ustedes: escríbanle desde su chat."""

WAITING_HEADLINE = "Un cliente espera que le escriban. Contéstenle desde su chat."
CALLED_OFF_HEADLINE = "Un cliente anula o aplaza lo que tenía acordado con ustedes. Está en su chat."
LEFT_HEADLINE = "Un cliente ha dejado su solicitud a medias: dice que ya no la quiere. Está en su chat."
CALL_HEADLINE = "Un cliente pide que le llamen por teléfono. Se le ha dicho que en breve le llamará un comercial."
DETAIL_HEADLINE = "Un cliente ha dado otro dato de la solicitud que ya tienen ustedes."
SAME_HEADLINE = ("Un cliente que ya les ha mandado su solicitud les ha escrito también al otro número de WhatsApp. Es la misma "
                 "persona: no hace falta otro presupuesto.")
# why staff are told about a customer (notify_waiting): the headline, and what there is to do
WAITING, CALLED_OFF, LEFT, CALL, DETAIL, SAME = "waiting", "called_off", "left", "call", "detail", "same"
_WHY = {WAITING: (WAITING_HEADLINE, "ESCRIBIRLE, ESPERA RESPUESTA"), CALLED_OFF: (CALLED_OFF_HEADLINE, "ANULA O APLAZA LO ACORDADO"),
        LEFT: (LEFT_HEADLINE, "HA DEJADO LA SOLICITUD A MEDIAS"), CALL: (CALL_HEADLINE, "LLAMARLE POR TELÉFONO"),
        DETAIL: (DETAIL_HEADLINE, "OTRO DATO DEL CLIENTE"),
        SAME: (SAME_HEADLINE, "YA TIENEN SU SOLICITUD, HA ESCRITO AL OTRO NÚMERO")}

# A template message can't run past 1024 characters, fields included (Meta's limit): what the
# fixed text leaves is shared out between the fields. A field shorter than its share hands the
# rest to the others - "Para cuándo: Mañana" leaves room for the item list - and only when the
# whole card can't fit are the longest fields cut, each to its share; the rest is in the chat
_TEMPLATE_LIMIT = 1024
_SHARES = {"Cliente": 8, "Ciudad": 7, "Qué desea lavar": 20, "Para cuándo": 5, "Fotos": 10,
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


def _sender(channel: Channel) -> Optional[Channel]:
    """The number on 360dialog staff are told from: the customer's own - or, for one the bot answers through Odoo, when Odoo can't do it
    from there, the one in its "notify_via"."""
    if channel.provider != "odoo":
        return channel
    sender = get_channel(channel.notify_via) if channel.notify_via else None
    if sender is None or sender.provider == "odoo":
        logger.warning("[%s] no number to tell staff from: set notify_via in channels.json", channel.id)
        return None
    return sender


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


# what a notice says of a request: the template it goes as and its fields - or None and the plain text
Notice = Callable[[dict], Tuple[Optional[str], Any]]


def _send(channel: Channel, number: str, request: dict, notice: Notice) -> None:
    """Tell one of staff, from the number the customer wrote to."""
    if channel.provider == "odoo" and settings.staff_notify_template:
        run_alongside(_send_from_odoo(channel, number, request, notice))
    else:
        _send_from_360dialog(channel, number, request, notice)


async def _send_from_odoo(channel: Channel, number: str, request: dict, notice: Notice) -> None:
    template, said = notice(request)
    if await odoo_channel.send_template(channel, number, template, said) is False:  # None: it may have gone - not sent twice
        _send_from_360dialog(channel, number, request, notice)


def _send_from_360dialog(channel: Channel, number: str, request: dict, notice: Notice) -> None:
    sender = _sender(channel)
    if sender is None:
        return
    template, said = notice(_from(sender, channel, request))
    if template:
        send_template_message(sender, number, template, TEMPLATE_LANGUAGE, said)
    else:
        send_text_message(sender, number, said)


def _from(sender: Channel, channel: Channel, request: dict) -> dict:
    """The request, as a notice from `sender` tells it: which number they wrote to, if it's another."""
    return request if sender.id == channel.id else {**request, "customer": {**request["customer"], "wrote_to": channel.number}}


def _request_notice(request: dict) -> Tuple[Optional[str], Any]:
    if settings.staff_notify_template:
        return settings.staff_notify_template, _parameters(quote.card_fields(request))
    return None, f"{HEADLINE}\n\n{quote.card(request)}\n\n{FOOTER}"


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
        _send(channel, number, request, _request_notice)
    logger.info("[%s] staff told about request %s (%s)", channel.id, request["id"],
                "template " + settings.staff_notify_template if settings.staff_notify_template else "plain text")


async def _image(channel: Channel, media: dict) -> Optional[Tuple[bytes, str]]:
    """The customer's photo, fetched from the number they sent it to, if a message to staff can carry it: a JPEG/PNG of up to 5 MB."""
    downloaded = await download_media(channel, media)
    if downloaded is None:
        return None
    data, mime_type = downloaded
    mime_type = (mime_type or "").split(";")[0].strip()
    if mime_type not in UPLOADABLE_IMAGE_TYPES or len(data) > MAX_IMAGE_BYTES:
        logger.info("[%s] photo %s not forwarded to staff (%s, %d bytes) - it's in the chat",
                    channel.id, media.get("id"), mime_type, len(data))
        return None
    return data, mime_type


async def _send_photo(sender: Channel, number: str, template: str, parameters: List[str], media_id: str) -> Optional[bool]:
    return send_template_message(sender, number, template, TEMPLATE_LANGUAGE, parameters, header_image_id=media_id)


async def _with_photos(request: dict, photos: list, send: Callable[[str, List[str], Any], Awaitable[Optional[bool]]]) -> bool:
    """The notice with the first of `photos`, and the others after it, each with `send(template, parameters, photo)`: True sent,
    False refused, None may have gone. False when the first one was refused: they haven't been told (one that may have gone isn't
    sent twice)."""
    if not photos or await send(settings.staff_notify_photo_template, _parameters(quote.card_fields(request)), photos[0]) is False:
        return False
    if settings.staff_extra_photo_template:
        for index, photo in enumerate(photos[1:], start=2):
            await send(settings.staff_extra_photo_template, [quote.customer_label(request), str(index), str(len(photos))], photo)
    return True


async def _notify_with_photos(channel: Channel, numbers: List[str], request: dict, photos: List[dict]) -> None:
    images = [image for image in [await _image(channel, media) for media in photos] if image]
    sender, uploaded, attached = _sender(channel), None, 0
    for number in numbers:
        if channel.provider == "odoo" and await _with_photos(request, images, partial(odoo_channel.send_template, channel, number)):
            attached = len(images)
            continue
        if uploaded is None:
            uploaded = [media_id for media_id in [await upload_media(sender, *image) for image in images if sender] if media_id]
        if uploaded and await _with_photos(_from(sender, channel, request), uploaded, partial(_send_photo, sender, number)):
            attached = len(uploaded)
            continue
        _send(channel, number, request, _request_notice)  # no photo could be sent (or the photo template isn't approved)
    logger.info("[%s] staff told about request %s (template %s, %d of %d photo(s) attached)", channel.id,
                request["id"], settings.staff_notify_photo_template if attached else settings.staff_notify_template,
                attached, len(photos))


def _price_line(request: dict, suggested: str) -> str:
    """The price staff gave them, as the bot has it."""
    price = request.get("price") or {}
    accepted = " - aceptado" if request.get("status") == "accepted" else ""
    if price.get("approved") is not None or price.get("message"):
        sent = budget.price_label(request) or f"«{price['message']}»"  # "80-90 €" when they gave a range
        on = spain_day(price.get("approved_ts") or time.time())  # days or months ago: staff say if it still stands
        return f"enviado al cliente{'' if on == spain_day(time.time()) else f' el {on}'}: {sent}{accepted}"
    if quote.is_from_chat(request):  # they talked about it with staff before, by hand
        if request.get("chat"):
            return f"no está escrito en el chat (puede ir en un audio, una foto o un PDF){accepted}"
        return f"lo hablaron en el chat, el bot no lo tiene{accepted}"
    if not request["services"]:  # a question from someone who hasn't asked for anything yet
        return "-"
    # not sent yet - or sent where the bot couldn't read it (a voice note, a photo)
    return f"el bot no lo tiene{accepted} (sugerido: {suggested})"


def _date_lines(request: dict, text: str) -> List[Tuple[str, str]]:
    """What staff need to give a date: who, what they wrote, the job, the price, when."""
    fields = {label: _one_line(value, items) for label, value, items in quote.card_fields(request)}
    return [("Cliente", quote.customer_label(request)), ("Su mensaje", f"«{text.strip()}»"),
            ("Qué desea lavar", fields["Qué desea lavar"]), ("Ciudad", fields["Ciudad"]),
            ("Precio", _price_line(request, fields["Precio sugerido"])),
            ("Para cuándo", request.get("when_needed") or "aún no lo ha dicho - el bot se lo pregunta")]


def _waiting_lines(request: dict, text: str) -> List[Tuple[str, str]]:
    lines = dict(_date_lines(request, text))
    lines["Para cuándo"] = request.get("when_needed") or "-"
    lines["Fotos"] = next(_one_line(value, []) for label, value, _ in quote.card_fields(request) if label == "Fotos")
    return list(lines.items())


def notify_date_request(channel: Channel, request: dict, text: str) -> None:
    """The customer asks for a date for the cleaning (or, having accepted, said when they
    need it): staff are told, to give it - as STAFF_DATE_TEMPLATE once that's approved."""
    _tell(channel, request, partial(_date_lines, text=text), DATE_HEADLINE, "DARLE FECHA PARA LA LIMPIEZA",
          settings.staff_date_template)


def notify_waiting(channel: Channel, request: dict, text: str, why: str = WAITING) -> None:
    """The customer has been told that someone will write to them - only staff can answer what they
    say (app/main.py _say_for_staff): staff are told, with what they wrote and what's known of their job.
    Or they don't want the appointment they had, or not yet (CALLED_OFF); or gave up half-way through
    asking for a quote (LEFT): staff can still write to them, as the client did with one (2026-12-10); or
    they ask to be phoned (CALL); or they tell something else of the request staff are pricing - "Es de 4 plazas" (DETAIL); or they ask
    for it again on our other number (SAME): staff had given one 220 € in one chat and 240 € in the other."""
    _tell(channel, request, partial(_waiting_lines, text=text), *_WHY[why])


def _tell(channel: Channel, request: dict, lines_of: Callable[[dict], List[Tuple[str, str]]], headline: str, todo: str,
          template: Optional[str] = None) -> None:
    """A notice about a customer staff have to write to: as its own `template`; without one, as the
    request notice (STAFF_NOTIFY_TEMPLATE) with what there is to do first under "Revisar" and the
    price they were sent in the price field; without either, as plain text."""
    def notice(request: dict) -> Tuple[Optional[str], Any]:
        lines = lines_of(request)
        if template:
            return template, [re.sub(r"\s+", " ", value).strip()[:250] or "-" for _, value in lines]
        if not settings.staff_notify_template:
            return None, f"{headline}\n\n" + "\n".join(f"{label}: {value}" for label, value in lines)
        values, card = dict(lines), []
        for label, value, items in quote.card_fields(request):
            if label == "Revisar":  # its value is "nada" when there's nothing else to check
                value = f"{todo} - su mensaje: {values['Su mensaje']}"
            elif label == "Precio sugerido":
                value, items = values["Precio"], []
            elif label == "Para cuándo":
                value, items = values["Para cuándo"], []
            card.append((label, value, items))
        return settings.staff_notify_template, _parameters(card)

    numbers = _staff_numbers(channel, request)
    if not numbers:
        return
    for number in numbers:
        _send(channel, number, request, notice)
    used = template or settings.staff_notify_template
    logger.info("[%s] staff told about %s: %s (request %s, %s)", channel.id, request["customer"]["phone"], todo.lower(),
                request["id"], f"template {used}" if used else "plain text")


def forward_photo(channel: Channel, request: dict, media: dict) -> None:
    """Another photo of what staff already have, sent while they have the request:
    forwarded on its own (STAFF_EXTRA_PHOTO_TEMPLATE) - it's in the chat either way."""
    template = settings.staff_extra_photo_template
    numbers = _staff_numbers(channel, request) if template else []
    if numbers:
        run_alongside(_forward_photo(channel, numbers, request, media, template))


async def _forward_photo(channel: Channel, numbers: List[str], request: dict, media: dict, template: str) -> None:
    image = await _image(channel, media)
    if image is None:
        return
    count, sender, media_id = str(request["photos"]), _sender(channel), None  # it's the latest of the request's photos
    for number in numbers:
        if channel.provider == "odoo" and await odoo_channel.send_template(
                channel, number, template, [quote.customer_label(request), count, count], image) is not False:
            continue  # sent - or it may have gone: not sent twice
        media_id = media_id or (await upload_media(sender, *image) if sender else None)
        if media_id:
            await _send_photo(sender, number, template, [quote.customer_label(_from(sender, channel, request)), count, count], media_id)
    logger.info("[%s] another photo of request %s forwarded to staff", channel.id, request["id"])
