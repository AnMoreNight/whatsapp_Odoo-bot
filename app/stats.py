"""Statistics for the admin panel - the client (2026-12-22): "Estadísticas". From what the bot keeps, on both numbers:

- who wrote each month (store contacts; before it was kept, the 360dialog numbers' chat_log);
- the quote requests, by the month they were made (in Spain): how many staff priced, and the customer's answer - yes, no, "lo
  pienso", or none yet (the client: "cuántos presupuestos se aceptan, se rechazan o quedan sin respuesta") - as the bot read it
  (app/budget.py); what was accepted, in euros (a range counts as its lower figure). A request the customer answered was priced,
  even if the price itself wasn't read (a PDF, a photo of it): yes + no + "lo pienso" + no answer = priced;
- how many customers asked for each thing (sofá, colchón...), from each town and zone of the price table, on each number - each
  once, those who stopped half-way too (store asked, noted as they say it: note_asked);
- the visits agreed (app/visits.py), by their day; the follow-ups and next day's reminders sent (store sends).

Kept for five minutes: working it out reads every conversation of the period."""

import time
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app import locations, services as catalogue, store
from app.channels import get_channel

_MADRID = ZoneInfo("Europe/Madrid")
_KEEP_SECONDS = 300
_cache: Dict[int, tuple] = {}  # months -> (when, the figures)


def _month_of(at: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(at, _MADRID).strftime("%Y-%m") if at else None


def _created_month(stamp: Optional[str]) -> Optional[str]:
    """A request's created_at - "2026-12-22 10:15:00", the server's local time (app/quote.py) - as its month in Spain: on a server
    in UTC, 00:30 on 1 March in Spain is still February there."""
    try:
        return _month_of(time.mktime(time.strptime(stamp or "", "%Y-%m-%d %H:%M:%S")))
    except (TypeError, ValueError, OverflowError):
        return None


def _place_names(place: dict) -> Tuple[str, str]:
    """(town, zone of the price table) of a place as a request keeps it (app/quote.py _place): the zone marked if we don't go."""
    town = (place.get("municipality") or place.get("city") or "").strip()
    zone = locations.ZONE_LABELS.get(place.get("zone") or "") or place.get("province") or ""
    return town[:1].upper() + town[1:], zone + (" (sin servicio)" if zone and place.get("no_service") else "")


def note_asked(conversation, at: Optional[float] = None) -> None:
    """What they're asking for and where they are, as they've said it so far - each customer counts once a month for each
    (app/main.py, after each message of theirs)."""
    at = time.time() if at is None else at
    labels = [catalogue.get(block.service).label for block in conversation.services if catalogue.SERVICES.get(block.service)]
    if labels:
        store.note_asked(conversation.phone, at, "service", labels)
    if conversation.city or conversation.postal_code:
        location = locations.resolve(conversation.city, conversation.postal_code, conversation.province_hint)
        town, zone = _place_names({"city": conversation.city, **location.to_dict()})
        store.note_asked(conversation.phone, at, "town", [town])
        store.note_asked(conversation.phone, at, "zone", [zone])


_SEND_COLUMNS = {"next_day": "reminders", "three_day": "follow_ups"}


def _months(count: int, today: date) -> List[str]:
    """The last `count` months, the oldest first, this one last."""
    year, month = today.year, today.month
    out = []
    for _ in range(count):
        out.append(f"{year:04d}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return list(reversed(out))


def _label(channel_id: Optional[str]) -> str:
    channel = get_channel(channel_id or "")
    return channel.label if channel is not None else (channel_id or "sin número")


def figures(months: int = 12, now: Optional[float] = None) -> dict:
    """{"months": [{"month", "customers", "requests", "priced", "accepted", "rejected", "postponed", "unanswered", "accepted_euros",
    "visits", "follow_ups", "reminders"}], "services", "zones", "towns", "numbers" (lists of (name, count)), "totals"}."""
    now = time.time() if now is None else now
    kept = _cache.get(months)
    if kept and now - kept[0] < _KEEP_SECONDS:
        return kept[1]
    names = _months(months, datetime.fromtimestamp(now, _MADRID).date())
    first = names[0]
    since = datetime.fromisoformat(first + "-01").replace(tzinfo=_MADRID).timestamp()
    rows: Dict[str, dict] = {m: dict(month=m, customers=0, requests=0, priced=0, accepted=0, rejected=0, postponed=0, unanswered=0,
                                     accepted_euros=0.0, visits=0, follow_ups=0, reminders=0) for m in names}

    who: Dict[str, set] = defaultdict(set)
    for month, phone, _channel in store.contacts_since(first):
        who[month].add(phone)
    for phone, at in store.customers_logged_since(since):
        who[_month_of(at)].add(phone)
    for month, phones in who.items():
        if month in rows:
            rows[month]["customers"] = len(phones)

    logged_from = store.sends_logged_from()
    for at, _phone, kind in store.sends_since(since):
        month = _month_of(at)
        if month in rows and kind in _SEND_COLUMNS:
            rows[month][_SEND_COLUMNS[kind]] += 1

    # each customer once for each thing, town, zone and number of the period
    named: Dict[str, Dict[str, set]] = defaultdict(lambda: {"service": set(), "town": set(), "zone": set(), "number": set()})
    for _month, phone, kind, name in store.asked_since(first):
        if kind in ("service", "town", "zone"):
            named[phone][kind].add(name)
    for month, phone, channel in store.contacts_since(first):
        named[phone]["number"].add(_label(channel))
    for phone, record in store.conversations_since(since):
        before_logged = record.get("reminded_at") and record["reminded_at"] < logged_from  # only the latest is known of then
        reminded = _month_of(record.get("reminded_at")) if before_logged else None
        if reminded in rows:
            rows[reminded]["reminders"] += 1
        for request in record.get("requests") or []:
            followed = request.get("followed_up_at")
            if followed and followed < logged_from and _month_of(followed) in rows:
                rows[_month_of(followed)]["follow_ups"] += 1
            month = _created_month(request.get("created_at"))
            if month not in rows:
                continue
            row = rows[month]
            row["requests"] += 1
            price = request.get("price") or {}
            decision = (request.get("customer_response") or {}).get("decision") or request.get("status")
            decided = decision in ("accepted", "rejected", "postponed")
            if price.get("approved_ts") or decided:  # answered, it was priced - the price in a PDF or a photo isn't read
                row["priced"] += 1
                row[decision if decided else "unanswered"] += 1
                if decision == "accepted" and isinstance(price.get("approved"), (int, float)):
                    row["accepted_euros"] += float(price["approved"])
            named[phone]["service"].update(block.get("label") or block.get("service") or "?" for block in request.get("services") or [])
            town, zone = _place_names(request.get("location") or {})
            named[phone]["town"].add(town)
            named[phone]["zone"].add(zone)
            named[phone]["number"].add(_label(request.get("channel")))
    services, zones, towns, numbers = Counter(), Counter(), Counter(), Counter()
    for found in named.values():
        services.update({name[:1].upper() + name[1:] for name in found["service"] if name})  # "sofá" as the catalogue has it
        towns.update(name for name in found["town"] if name)
        zones.update(name for name in found["zone"] if name)
        numbers.update(found["number"])

    today = datetime.fromtimestamp(now, _MADRID).date().isoformat()
    for visit in store.visits_between(first + "-01", names[-1] + "-31"):
        month = visit["day"][:7]
        if month in rows and visit["day"] <= today:  # the ones still to come aren't done yet
            rows[month]["visits"] += 1

    table = [rows[m] for m in names]
    totals = {key: sum(r[key] for r in table) for key in ("customers", "requests", "priced", "accepted", "rejected", "postponed",
                                                          "unanswered", "accepted_euros", "visits", "follow_ups", "reminders")}
    totals["conversion"] = round(100 * totals["accepted"] / totals["priced"]) if totals["priced"] else None
    found = {"months": table, "services": services.most_common(), "zones": zones.most_common(15), "towns": towns.most_common(15),
             "numbers": numbers.most_common(),
             "totals": totals, "at": now}
    _cache[months] = (now, found)
    return found
