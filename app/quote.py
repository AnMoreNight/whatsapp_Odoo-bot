"""A quote request: everything collected for one customer request (with what
each photo showed), the internal estimate, and the fields the human steps fill
in later. Lifecycle (the client's
process, config/client_reference.json): price is reviewed and approved by
staff before it's sent; the schedule is only looked at once the customer
accepts; a rejection or postponement keeps its reason for follow-up."""

import time
from collections import Counter
from typing import List, Optional, Tuple

from app import intake, locations, pricing, services
from app.conversation import Conversation, ServiceBlock

STATUSES = (
    "pending_price_review",  # collected + estimated, waiting for staff to approve the price
    "price_sent",            # staff sent the price (read from their message: app/budget.py)
    "accepted",              # customer accepted -> staff check the agenda
    "rejected",              # customer said no (reason kept)
    "postponed",             # customer will think about it / do it later (reason kept)
    "scheduled",             # date/time confirmed by staff
    "done",
    "cancelled",
)


def build(conversation: Conversation, unanswered: tuple = (), unclear: tuple = ()) -> dict:
    """The request record for the conversation's completed intake - from here on
    the price is staff's (the bot still answers the customer's other questions).
    `unanswered`: (item, detail) still missing that the customer didn't answer when asked
    twice - the request goes to staff with them noted; `unclear`: what they answered in words the bot couldn't read."""
    location = locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint)
    estimate = pricing.estimate(conversation, location.zone, location.adjustment)

    review = locations.review_notes(location)
    if intake.handed_over(conversation):  # first: what staff have to do about this one
        review.insert(0, f"{services.get(services.OTHER).label}: lo lleva un especialista, no el bot - escríbanle desde su chat")
    if location.main_city is False and sum(line["quantity"] for line in estimate["lines"]) == 1 \
            and not any(services.get(b.service).human_review or services.get(b.service).handover
                        for b in conversation.services):  # a treatment isn't "una cosa a lavar"
        # the price sheet: "a algunas ciudades si es solo una cosa a lavar de poco importe no nos desplazamos"
        review.append("un solo artículo fuera de la ciudad principal - confirmar que se va por una sola cosa")
    blocks = []
    for block in conversation.services:
        service = services.get(block.service)
        if service.human_review:
            review.append(f"{service.label}: revisión obligatoria por el equipo")
        limit = locations.service_limit(service.key, location)
        if limit:
            review.append(f"{service.label}: {limit} - confirmar")
        read = [r for r in conversation.photo_readings if r.get("summary") is not None]
        needs_photo = any(d.type == "photo" and d.required for d in service.details.values())
        approximate = not block.sent and intake.without_photo(conversation, block) is not None
        if approximate:  # they've none to send: asked the client's list instead
            review.append(f"{service.label}: sin foto - presupuesto aproximado, con lo que dice el cliente")
        elif needs_photo and read and not block.sent and not any(
                item["service"] == block.service for r in read for item in r["items"]):
            # asked again after a photo of something else, and still not sent: staff judge it
            review.append(f"{service.label}: ninguna foto lo muestra - ver las fotos en el chat")
        photo_keys = {k for k, d in service.details.items() if d.type == "photo"}
        unknown = [service.details[k].label for k in block.unknown if k not in block.values and k not in photo_keys
                   and not any(note.startswith(service.details[k].label + ":") for note in block.notes)]  # "de matrimonio": noted
        if unknown:  # "No lo sé": staff judge it from the photo or the visit
            review.append(f"{service.label}: {', '.join(unknown)} - el cliente no lo sabe")
        if photo_keys & set(block.unknown) and not conversation.photos and not approximate:
            review.append(f"{service.label}: sin foto - " + ("dice que ya la envió: buscarla en el chat" if conversation.photo_claimed
                                                             else "el cliente no puede enviarla"))
        if block.several and not isinstance(block.values.get("quantity"), int):
            review.append(f"{service.label}: son {'varios' if service.masculine else 'varias'}, no ha dicho {'cuántos' if service.masculine else 'cuántas'}")
        if not block.sent and intake.went_without_photo(conversation, block):  # a rug whose material they've told
            review.append(f"{service.label}: sin foto - no la ha enviado")
        unseen = intake.seen_in_photo(conversation, block)
        if unseen:  # what their photos show that the AI couldn't tell, or hasn't read (a video, the AI out of reach): not asked
            review.append(f"{service.label}: {', '.join(unseen)} - ver en las fotos")
        shortfall = intake.photo_shortfall(conversation, block) if not block.sent else None
        if shortfall:  # asked again and still not as asked, or they can't send more: "las fotos muestran 1 de 2"
            review.append(f"{service.label}: {shortfall}")
        blocks.append({
            "service": service.key,
            "label": service.label,
            "details": {service.details[k].label: v for k, v in block.values.items()},
            "unknown": unknown,
            "from_photo": [service.details[k].label for k in block.from_photo],
            "summary": services.summary(service.key, block.values, block.from_photo),  # as the card shows it
            "named_by_photo": block.named_by_photo,
            "notes": [*filter(None, [intake.pieces_note(block)]), *block.notes],
        })
    review.extend(_photo_disagreements(conversation))
    if unanswered:  # asked twice, never answered: the request came without it
        review.append(_UNANSWERED + ", ".join(f"{item} - {what}" if item else what for item, what in unanswered))
    if unclear:  # they answered it, in words the bot couldn't read
        review.append(_UNCLEAR + ", ".join(f"{item} - {what}" if item else what for item, what in unclear))

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "id": f"{conversation.phone}-{int(time.time())}",
        "status": "pending_price_review",
        "created_at": now,
        "updated_at": now,
        "customer": {"phone": conversation.phone, "name": conversation.name, "channels": conversation.channels},
        "location": _place(conversation, location),
        "when_needed": conversation.when_needed,
        "services": blocks,
        "photos": conversation.photos,
        "photo_readings": list(conversation.photo_readings),
        "files": [f["name"] for f in conversation.files],  # not photos (a PDF): staff open them in the chat
        "human_review": review,
        "estimate": estimate,
        "price": {
            "suggested": estimate["suggested_price"],
            "suggested_max": estimate["suggested_price_max"],  # the table gives a range ("160/170")
            "approved": None,           # what staff sent the customer (app/budget.py), None if no total
            "approved_max": None,       # ... the top of a range or of the options they gave
            "message": None,            # staff's message with the price, as they wrote it
            "difference": None,         # approved - suggested, kept to calibrate the rules
            "adjustment_reason": None,  # e.g. "suciedad superior a la detectada"
            "approved_at": None,
        },
        "customer_response": {"decision": None, "reason": None, "text": None, "at": None},
        "appointment": {"date": None, "time": None, "address": None, "confirmed_at": None},
        "faq_interruptions": conversation.faq_interruptions,
        "business": _is_business(conversation),  # a company's request: a CRM lead in Odoo too
    }


def _place(conversation: Conversation, location: locations.Location) -> dict:
    """Where they are, as the record has it - "from": it's what we knew of them (their last
    request, their Odoo contact), not asked."""
    return {"city": conversation.city, "postal_code": conversation.postal_code,
            "in_main_city": conversation.in_main_city, "address": conversation.address,
            "from": conversation.place_from, **location.to_dict()}


def place_given(request: dict, conversation: Conversation) -> None:
    """Where they are, said once staff have the request: work for a specialist goes to them
    without it being asked."""
    request["location"] = _place(conversation, locations.resolve(conversation.city, conversation.postal_code,
                                                                 conversation.province_hint))
    request["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


CHAT_ORIGIN = "chat"
_UNANSWERED = "sin respuesta del cliente: "
_UNCLEAR = "sin respuesta clara del cliente - ver el chat: "


def from_chat(conversation: Conversation, text: str, seen: Optional[dict] = None) -> dict:
    """The request of a customer coming back to a job they talked about with staff before -
    by hand, or before the bot was there - and now want done ("Sí, quiero el servicio"). Built
    like any other - what they said they wanted cleaned, then or now, the place we know of them -
    so the date step, staff's notice and Odoo take it as they take the rest; origin "chat".
    `seen`: what that chat has, when it could be read (history.Chat.seen): {"when": "el 8 de
    septiembre", "photos": 2, "photos_when": "el 7 de septiembre"} - None when what they talked
    about is only in staff's chat."""
    record = build(conversation)
    record["origin"], record["chat"] = CHAT_ORIGIN, seen
    record["human_review"] = [_chat_review(record)] + record["human_review"]
    record["first_message"] = text.strip()[:500]
    return record


def is_from_chat(request: dict) -> bool:
    return request.get("origin") == CHAT_ORIGIN


def _chat_review(request: dict) -> str:
    if request.get("chat"):
        return f"vuelve por lo que habló con ustedes {request['chat']['when']} - ver el chat"
    return "vuelve por lo que habló antes con ustedes en el chat (el bot no tiene esa conversación) - ver el chat"


def items_of(request: dict) -> List[ServiceBlock]:
    """The items of a request as the intake had them, from what it keeps of them (build): all there is once it has closed."""
    blocks = []
    for item in request["services"]:
        labels = {detail.label: key for key, detail in services.get(item["service"]).details.items()}
        blocks.append(ServiceBlock(service=item["service"],
                                   values={labels[label]: value for label, value in item["details"].items() if label in labels},
                                   from_photo=[labels[label] for label in item.get("from_photo") or [] if label in labels]))
    return blocks


def is_specialists(request: dict) -> bool:
    """Only work the bot doesn't handle (services.OTHER): the customer was told a specialist
    would write to them - nothing here to say its price from."""
    return bool(request["services"]) and all(block["service"] == services.OTHER for block in request["services"])


def _is_business(conversation: Conversation) -> bool:
    """A company asking (the client wants those followed up in the CRM): they said so
    ("somos una empresa", "para la oficina", a hotel), or what they ask for is a
    workplace's - an end-of-works cleaning of premises or an office. A moqueta alone isn't:
    "la moqueta de mi casa" is a home's."""
    if conversation.business:
        return True
    for block in conversation.services:
        if block.service == "post_construction" and block.values.get("property_type") in ("local", "oficina"):
            return True
    return False


def amend(previous: dict, added: dict, adding_since: Optional[float] = None) -> dict:
    """The request staff already have, with the item(s) the customer added meanwhile
    (`added` is built from the whole conversation): same id and status, what staff
    filled in kept, the photos of both, and which items are new - the card says so.
    An item added after staff sent the price needs a new price: back to price review -
    unless staff priced it already while it was being added ("Con el colchón serían 190 €
    en total"), or it's work a specialist takes apart (services.OTHER): the price they were
    sent still stands. What was asked or said about the date (when_asked, date_requested, the
    day staff gave) stays, and which of our numbers it came from."""
    known, new = {b["service"] for b in previous["services"]}, []
    had = Counter(b["service"] for b in previous["services"])
    for block in added["services"]:  # those staff had come first: a second sofa is "otro sofá"
        if had[block["service"]]:
            had[block["service"]] -= 1
        else:
            new.append(block)
    new_items = [b["label"] for b in new]
    priced_since = bool(adding_since and (previous["price"].get("approved_ts") or 0) > adding_since)
    repriced = any(b["service"] != services.OTHER for b in new) \
        and previous["status"] != "pending_price_review" and not priced_since
    if is_from_chat(previous):  # what they talked about before is still in the chat
        added = {**added, "origin": CHAT_ORIGIN, "chat": previous.get("chat"), "first_message": previous.get("first_message"),
                 "human_review": [_chat_review(previous)] + added["human_review"]}
    return {
        **added,
        "id": previous["id"],
        "status": "pending_price_review" if repriced else previous["status"],
        "created_at": previous["created_at"],
        "photos": (previous["photos"] if known else 0) + added["photos"],  # with nothing named in it, they're in `added` (add_to_request)
        "photo_readings": (previous["photo_readings"] if known else []) + added["photo_readings"],
        "files": previous.get("files", []) + added["files"],
        "price": {**previous["price"], "suggested": added["price"]["suggested"],
                  "suggested_max": added["price"]["suggested_max"]},
        "customer_response": dict(added["customer_response"]) if repriced else previous["customer_response"],
        "appointment": previous["appointment"],
        **{key: previous[key] for key in ("when_at", "when_asked", "date_requested", "closed_by_staff", "date_by_staff", "channel",
                                          "same_told") if previous.get(key)},
        "added": new_items,
        "process_info_sent": list(previous.get("process_info_sent", [])),  # the process message isn't sent twice
        **({"odoo": previous["odoo"]} if previous.get("odoo") else {}),  # same contact, same to-do (app/odoo_sync.py)
    }


def told_more(previous: dict, conversation: Conversation) -> dict:
    """The request staff have, with what the customer has told of it since ("Es de 4 plazas", "En Mijas"): its items, the price
    suggested and what's to check are worked out again; its photos, its price and what was said of the date stay."""
    missing = intake.unanswered_details(conversation) if any(line.startswith(_UNANSWERED) for line in previous["human_review"]) else ()
    unclear = intake.unanswered_details(conversation) if any(line.startswith(_UNCLEAR) for line in previous["human_review"]) else ()
    return amend(previous, {**build(conversation, tuple(missing), tuple(unclear)), "photos": 0, "photo_readings": [], "files": []})


def add_file(request: dict, name: str) -> None:
    """A file that isn't a photo, sent once staff have the request - they open it in the chat."""
    request.setdefault("files", []).append(name)
    request["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def add_photo(request: dict, reading: dict) -> None:
    """Another photo of what staff already have - kept with the request; staff see it in the chat."""
    request["photos"] += 1
    if reading:
        request["photo_readings"].append(reading)
    request["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def _photo_disagreements(conversation: Conversation) -> List[str]:
    """Where a photo shows something other than what the request uses - the
    customer's word, or an earlier photo's - for staff to settle. Free-text details
    (a colour) are worded differently every time, so only typed ones are compared."""
    found = []
    for block in conversation.services:
        if block is not conversation.block(block.service):
            continue  # staff have that one: the photos are of the other
        service = services.get(block.service)
        for reading in conversation.photo_readings:
            for item in reading["items"]:
                if item["service"] != block.service:
                    continue
                for key, seen in item["values"].items():
                    detail, used = service.details[key], block.values.get(key)
                    if detail.type == "text" or used is None or used == seen:
                        continue
                    if key == "quantity" and isinstance(used, int) and isinstance(seen, int) and seen < used:
                        continue  # a photo of one of the two sofas isn't another count (intake.photo_shortfall says it)
                    source = "otra foto" if key in block.from_photo else "el cliente"
                    note = f"{service.label}: {detail.label} - {source}: {_value(used)}, la foto: {_value(seen)}"
                    if note not in found:
                        found.append(note)
    return found


def _value(value) -> str:
    if isinstance(value, bool):
        return "sí" if value else "no"
    return str(value)


def _eur(amount: float, up_to: Optional[float] = None) -> str:
    return f"{amount:g}-{up_to:g} €" if up_to is not None else f"{amount:g} €"


def _tariff(zone: Optional[str]) -> str:
    """Which row of the price table the request is priced at."""
    if not zone:
        return "sin tarifa de zona"
    label = f"tarifa {locations.ZONE_LABELS.get(zone, zone)}"
    if locations.ZONES.get(zone, {}).get("no_service"):
        return label + " (sin servicio por ahora)"
    return label if pricing.has_prices(zone) else label + " (sin precios aún)"


def customer_label(request: dict) -> str:
    """Who it is, for staff: "Ana (+34611222333)" - and, told from our other number, which one they wrote to (app/staff.py)."""
    customer = request["customer"]
    return f"{customer['name'] or '-'} (+{customer['phone']})" + (f" - escribió al {customer['wrote_to']}" if customer.get("wrote_to") else "")


def card_fields(request: dict) -> List[Tuple[str, str, List[str]]]:
    """What staff see about a request, as (label, value, sub-items) - the owner's
    list (config/client_reference.json: summary_card): customer and phone, city and
    the tariff used, what to clean with its details, when, the photos and what they
    show, the suggested price, and what to check. Always these seven, in this order:
    the WhatsApp template's {{1}}..{{7}} (app/staff.py) follow it."""
    loc, estimate = request["location"], request["estimate"]
    chat = is_from_chat(request)
    place = loc.get("municipality") or loc.get("city")
    place = place.title() if place and place.islower() else place  # as typed: "mallorca" -> "Mallorca"
    where = ", ".join(filter(None, [place, loc.get("province")])) or "-"
    if loc.get("from") and where != "-":  # not asked: what we knew of them - for staff to confirm
        where += f" (de {loc['from']})"
    address = f"; dirección: {loc['address']}" if loc.get("address") else ""
    zone = estimate.get("zone")

    items = []
    for block in request["services"]:
        # "sofá: 3 plazas, sin chaise longue; de la foto: color beige" - short, so it fits the template
        details = block.get("summary")
        if details is None:  # a request recorded before summaries existed
            seen = set(block.get("from_photo", []))
            details = ", ".join(f"{k}: {_value(v)}" + (" (foto)" if k in seen else "") for k, v in block["details"].items())
        item = block["label"] + (" [lo muestra la foto]" if block.get("named_by_photo") else "")
        item += (" " if details.startswith("(") else ": ") + details if details else ""
        items.append(item + (f" - {'; '.join(block['notes'])}" if block["notes"] else ""))

    readings = [r["summary"] or "no se pudo analizar, verla en el chat" for r in request.get("photo_readings", [])]

    suggested, priced = estimate["suggested_price"], []
    for line in estimate["lines"]:
        included = f" (con {', '.join(line['surcharges'])})" if line["surcharges"] else ""
        unpriced = f" (+ {', '.join(line['surcharges_unpriced'])})" if line["surcharges_unpriced"] else ""
        if line["amount"] is not None:
            priced.append(f"{line['quantity']} x {line['label']}{included}: {_eur(line['amount'], line['amount_max'])}{unpriced}")
        elif line["unit_price"] is not None:
            priced.append(f"{line['quantity']} x {line['label']}: {_eur(line['unit_price'], line['unit_price_max'])}/ud.{unpriced}")
    priced += [f"{a['label']}: {_eur(a['amount'])}" for a in estimate["adjustments"]]
    if suggested is None:
        priced += [f"falta: {m}" for m in estimate["missing_prices"]]
    price = "sin calcular"
    if suggested is not None:
        price = _eur(suggested, estimate.get("suggested_price_max"))
        extras = [label for line in estimate["lines"] for label in line.get("surcharges_unpriced", [])]
        if extras:  # the table's price is the floor: staff add what it doesn't price
            price += f" + {', '.join(dict.fromkeys(extras))} (sin precio en la tabla)"

    added = request.get("added")
    # what needs a decision (where it is, what was added) before what the photo should confirm -
    # the template has room for the first few only
    check = [f"el cliente ha añadido {', '.join(added)} a la solicitud que ya tenían"] if added else []
    check += request["human_review"] + estimate["to_check"]
    photos = f"{request['photos']} recibida(s)" + (", en el chat" if request["photos"] else "")
    if chat:  # what they talked about before is in the chat, not here: no details, photos or estimate
        items = items or ["lo que hablaron antes en el chat"]
        before = request.get("chat") or {}
        if not request["photos"]:
            photos = f"{before['photos']} en el chat, {before.get('photos_when')}" if before.get("photos") else \
                "ninguna en el chat" if before.get("photos") == 0 else "las del chat, si las mandó"
        if not added:  # an item added since was collected as usual: its estimate counts
            price, priced = "no calculado - lo hablaron en el chat", []
    if request.get("files"):  # not photos: the bot didn't open them
        photos += f"; sin abrir, en el chat: {', '.join(request['files'])}"
    return [
        ("Cliente", customer_label(request), []),
        ("Ciudad", (f"{where} - {_tariff(zone)}" if where != "-" else where) + address, []),
        ("Qué desea lavar", "", items),
        ("Para cuándo", request["when_needed"] or "-", []),
        ("Fotos", photos, readings),
        ("Precio sugerido", price, priced),
        ("Revisar", "" if check else "nada", check),
    ]


def card(request: dict) -> str:
    """The summary card staff review before approving a price - one line per field,
    details as bullets underneath, short enough to read on a phone."""
    lines = []
    for label, value, items in card_fields(request):
        lines.append(f"{label}: {value}".rstrip() if value or not items else f"{label}:")
        lines.extend(f"  - {item}" for item in items)
    return "\n".join(lines)
