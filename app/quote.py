"""A quote request: everything collected for one customer request (with what
each photo showed), the internal estimate, and the fields the human steps fill
in later. Lifecycle (the client's
process, config/client_reference.json): price is reviewed and approved by
staff before it's sent; the schedule is only looked at once the customer
accepts; a rejection or postponement keeps its reason for follow-up."""

import time
from typing import List, Tuple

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
    it's staff's (the bot stays quiet until they're done with it)."""
    location = locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint)
    estimate = pricing.estimate(conversation, location.zone, location.adjustment)

    review = []
    note = locations.coverage_note(location)
    if note:
        review.append(note)
    blocks = []
    for block in conversation.services:
        service = services.get(block.service)
        if service.human_review:
            review.append(f"{service.label}: revisión obligatoria por el equipo")
        blocks.append({
            "service": service.key,
            "label": service.label,
            "details": {service.details[k].label: v for k, v in block.values.items()},
            "from_photo": [service.details[k].label for k in block.from_photo],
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
            "approved": None,           # set by staff
            "difference": None,         # approved - suggested, kept to calibrate the rules
            "adjustment_reason": None,  # e.g. "suciedad superior a la detectada"
            "approved_at": None,
        },
        "customer_response": {"decision": None, "reason": None, "at": None},
        "appointment": {"date": None, "time": None, "address": None, "confirmed_at": None},
        "faq_interruptions": conversation.faq_interruptions,
    }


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


def _eur(amount: float) -> str:
    return f"{amount:g} €"


def _zone_label(zone: str) -> str:
    return locations.ZONE_LABELS.get(zone, zone)


def card_fields(request: dict) -> List[Tuple[str, str, List[str]]]:
    """What staff see about a request, as (label, value, sub-items) - the owner's
    list (config/client_reference.json: summary_card): customer and phone, city and
    the tariff used, what to clean with its details, when, the photos and what they
    show, the suggested price, and what to check. Always these seven, in this order:
    the WhatsApp template's {{1}}..{{7}} (app/staff.py) follow it."""
    loc, estimate, customer = request["location"], request["estimate"], request["customer"]
    where = ", ".join(filter(None, [loc.get("municipality") or loc.get("city"), loc.get("province")])) or "-"
    zone = estimate.get("zone")

    items = []
    for block in request["services"]:
        seen = set(block.get("from_photo", []))
        details = ", ".join(f"{k}: {_value(v)}" + (" (foto)" if k in seen else "") for k, v in block["details"].items())
        item = block["label"] + (" [lo muestra la foto]" if block.get("named_by_photo") else "")
        item += f" ({details})" if details else ""
        items.append(item + (f" - {'; '.join(block['notes'])}" if block["notes"] else ""))

    readings = [r["summary"] or "no se pudo analizar, verla en el chat" for r in request.get("photo_readings", [])]

    suggested, priced = estimate["suggested_price"], []
    for line in estimate["lines"]:
        extras = f" + {', '.join(line['surcharges'])}" if line["surcharges"] else ""
        if line["amount"] is not None:
            priced.append(f"{line['quantity']} x {line['label']}{extras}: {_eur(line['amount'])}")
        elif line["unit_price"] is not None:
            priced.append(f"{line['quantity']} x {line['label']}{extras}: base {_eur(line['unit_price'])}/ud.")
    priced += [f"{a['label']}: {_eur(a['amount'])}" for a in estimate["adjustments"]]
    if suggested is None:
        priced += [f"falta: {m}" for m in estimate["missing_prices"]]

    check = estimate["to_check"] + request["human_review"]
    return [
        ("Cliente", f"{customer['name'] or '-'} (+{customer['phone']})", []),
        ("Ciudad", f"{where} - " + (f"tarifa {_zone_label(zone)}" if zone else "sin tarifa de zona"), []),
        ("Qué desea lavar", "", items),
        ("Para cuándo", request["when_needed"] or "-", []),
        ("Fotos", f"{request['photos']} recibida(s)" + (", en el chat" if request["photos"] else ""), readings),
        ("Precio sugerido", _eur(suggested) if suggested is not None else "sin calcular", priced),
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
