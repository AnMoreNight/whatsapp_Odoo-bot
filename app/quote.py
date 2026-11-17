"""A quote request: everything collected for one customer request (with what
each photo showed), the internal estimate, and the fields the human steps fill
in later. Lifecycle (the client's
process, config/client_reference.json): price is reviewed and approved by
staff before it's sent; the schedule is only looked at once the customer
accepts; a rejection or postponement keeps its reason for follow-up."""

import time
from typing import List, Optional, Tuple

from app import locations, pricing, services
from app.conversation import Conversation

STATUSES = (
    "pending_price_review",  # collected + estimated, waiting for staff to approve the price
    "price_sent",            # approved price sent to the customer
    "accepted",              # customer accepted -> staff check the agenda
    "rejected",              # customer said no (reason kept)
    "postponed",             # customer will do it later (reason kept)
    "scheduled",             # date/time confirmed by staff
    "done",
    "cancelled",
)


def build(conversation: Conversation) -> dict:
    """The request record for the conversation's completed intake - from here on
    the price is staff's (the bot still answers the customer's other questions)."""
    location = locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint)
    estimate = pricing.estimate(conversation, location.zone, location.adjustment)

    review = locations.review_notes(location)
    if location.main_city is False and sum(line["quantity"] for line in estimate["lines"]) == 1:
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
        if needs_photo and read and not block.sent and not any(
                item["service"] == block.service for r in read for item in r["items"]):
            # asked again after a photo of something else, and still not sent: staff judge it
            review.append(f"{service.label}: ninguna foto lo muestra - ver las fotos en el chat")
        blocks.append({
            "service": service.key,
            "label": service.label,
            "details": {service.details[k].label: v for k, v in block.values.items()},
            "from_photo": [service.details[k].label for k in block.from_photo],
            "summary": services.summary(service.key, block.values, block.from_photo),  # as the card shows it
            "named_by_photo": block.named_by_photo,
            "notes": block.notes,
        })
    review.extend(_photo_disagreements(conversation))

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "id": f"{conversation.phone}-{int(time.time())}",
        "status": "pending_price_review",
        "created_at": now,
        "updated_at": now,
        "customer": {"phone": conversation.phone, "name": conversation.name, "channels": conversation.channels},
        "location": {"city": conversation.city, "postal_code": conversation.postal_code, **location.to_dict()},
        "when_needed": conversation.when_needed,
        "services": blocks,
        "photos": conversation.photos,
        "photo_readings": list(conversation.photo_readings),
        "human_review": review,
        "estimate": estimate,
        "price": {
            "suggested": estimate["suggested_price"],
            "suggested_max": estimate["suggested_price_max"],  # the table gives a range ("160/170")
            "approved": None,           # set by staff
            "difference": None,         # approved - suggested, kept to calibrate the rules
            "adjustment_reason": None,  # e.g. "suciedad superior a la detectada"
            "approved_at": None,
        },
        "customer_response": {"decision": None, "reason": None, "at": None},
        "appointment": {"date": None, "time": None, "address": None, "confirmed_at": None},
        "faq_interruptions": conversation.faq_interruptions,
        "business": _is_business(conversation),  # a company's request: a CRM lead in Odoo too
    }


def _is_business(conversation: Conversation) -> bool:
    """A company asking (the client wants those followed up in the CRM): they said so
    ("somos una empresa", "para la oficina"), or what they ask for is a workplace's -
    an office carpet, an end-of-works cleaning of premises or an office."""
    if conversation.business:
        return True
    for block in conversation.services:
        if block.service == "office_carpet":
            return True
        if block.service == "post_construction" and block.values.get("property_type") in ("local", "oficina"):
            return True
    return False


def amend(previous: dict, added: dict) -> dict:
    """The request staff already have, with the item(s) the customer added meanwhile
    (`added` is built from the whole conversation): same id and status, what staff
    filled in kept, the photos of both, and which items are new - the card says so."""
    known = {b["service"] for b in previous["services"]}
    return {
        **added,
        "id": previous["id"],
        "status": previous["status"],
        "created_at": previous["created_at"],
        "photos": previous["photos"] + added["photos"],
        "photo_readings": previous["photo_readings"] + added["photo_readings"],
        "price": {**previous["price"], "suggested": added["price"]["suggested"],
                  "suggested_max": added["price"]["suggested_max"]},
        "customer_response": previous["customer_response"],
        "appointment": previous["appointment"],
        "added": [b["label"] for b in added["services"] if b["service"] not in known],
        **({"odoo": previous["odoo"]} if previous.get("odoo") else {}),  # same contact, same to-do (app/odoo_sync.py)
    }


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
        service = services.get(block.service)
        for reading in conversation.photo_readings:
            for item in reading["items"]:
                if item["service"] != block.service:
                    continue
                for key, seen in item["values"].items():
                    detail, used = service.details[key], block.values.get(key)
                    if detail.type == "text" or used is None or used == seen:
                        continue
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


def card_fields(request: dict) -> List[Tuple[str, str, List[str]]]:
    """What staff see about a request, as (label, value, sub-items) - the owner's
    list (config/client_reference.json: summary_card): customer and phone, city and
    the tariff used, what to clean with its details, when, the photos and what they
    show, the suggested price, and what to check. Always these seven, in this order:
    the WhatsApp template's {{1}}..{{7}} (app/staff.py) follow it."""
    loc, estimate, customer = request["location"], request["estimate"], request["customer"]
    place = loc.get("municipality") or loc.get("city")
    place = place.title() if place and place.islower() else place  # as typed: "mallorca" -> "Mallorca"
    where = ", ".join(filter(None, [place, loc.get("province")])) or "-"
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
    check = ([f"el cliente ha añadido {', '.join(added)} a la solicitud que ya tenían"] if added else [])         + request["human_review"] + estimate["to_check"]
    return [
        ("Cliente", f"{customer['name'] or '-'} (+{customer['phone']})", []),
        ("Ciudad", f"{where} - {_tariff(zone)}", []),
        ("Qué desea lavar", "", items),
        ("Para cuándo", request["when_needed"] or "-", []),
        ("Fotos", f"{request['photos']} recibida(s)" + (", en el chat" if request["photos"] else ""), readings),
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
