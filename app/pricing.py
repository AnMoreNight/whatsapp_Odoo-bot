"""Internal price estimate - deterministic rules only, the AI never sets a price.
config/pricing.json says which item of the client's price table a request's
details point to ("3 plazas, con chaise longue" -> sofa_3_chaise); the tariff
zone's row of config/price_list.json gives its price. What the table doesn't
price (a 4-seat sofa, "depende", a zone with no prices yet) or a detail we don't
know leaves the suggested total empty and says what's missing, for staff to
price. A surcharge the client hasn't priced yet doesn't: the base price stands
and the surcharge is listed for staff to add."""

import copy
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app import locations, panel_store, services, sizes

logger = logging.getLogger("faq-bot")

_CONFIG = Path(__file__).resolve().parent.parent / "config"
with (_CONFIG / "pricing.json").open(encoding="utf-8") as f:
    _PRICING = json.load(f)
with (_CONFIG / "price_list.json").open(encoding="utf-8") as f:
    _PRICE_LIST = json.load(f)

ITEMS: Dict[str, str] = {**_PRICE_LIST["items"], **_PRICE_LIST.get("items_not_in_sheet", {})}  # key -> label
SHIPPED_PRICES: Dict[str, Dict[str, Any]] = copy.deepcopy(_PRICE_LIST["prices"])  # as config/price_list.json has them
_PRICES: Dict[str, Dict[str, Any]] = _PRICE_LIST["prices"]  # zone -> item -> value
DEPENDS = "depende"  # the sheet's "Depende": staff price it case by case

Range = Tuple[float, float]  # (from, to) - the same number twice for a single price


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _check_value(where: str, value: Any) -> None:
    if value is None or value == DEPENDS or _is_number(value):
        return
    if isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)) and value[0] <= value[1]:
        return
    raise RuntimeError(f"config/price_list.json: {where} must be a price, [from, to], \"{DEPENDS}\" or left out - got {value!r}")


def _items_used(rules: dict) -> List[str]:
    base = rules.get("base", {})
    used = [base.get("item"), base.get("per_m2"), rules.get("minimum")]
    used += list(base.get("items", {}).values()) + [row["item"] for row in base.get("table", [])]
    used += [s["item"] for s in rules.get("surcharges", [])] + [t["item"] for t in rules.get("quantity_discounts", [])]
    return [item for item in used if item]


def _details_used(rules: dict) -> List[str]:
    base = rules.get("base", {})
    used = [base.get("by"), base.get("per_m2_by")] + [d for row in base.get("table", []) for d in row["when"]]
    return [d for d in used + [s["detail"] for s in rules.get("surcharges", [])] + rules.get("check", []) if d]


def _validate() -> None:
    rules_by_service = _PRICING["services"]
    unpriced = set(services.SERVICES) - set(rules_by_service)
    if unpriced:
        raise RuntimeError(f"config/pricing.json: no entry for {sorted(unpriced)} (use \"manual\": true)")
    multi = _PRICING.get("multi_item_discount", {}).get("item")
    for key, rules in rules_by_service.items():
        if key not in services.SERVICES:
            raise RuntimeError(f"config/pricing.json: unknown service {key!r}")
        for detail in _details_used(rules):
            if detail not in services.get(key).details:
                raise RuntimeError(f"config/pricing.json: {key} refers to unknown detail {detail!r}")
        for item in _items_used(rules):
            if item not in ITEMS:
                raise RuntimeError(f"config/pricing.json: {key} refers to item {item!r}, not in config/price_list.json")
    if multi and multi not in ITEMS:
        raise RuntimeError(f"config/pricing.json: multi_item_discount item {multi!r} not in config/price_list.json")
    for zone, row in _PRICES.items():
        if zone not in locations.ZONES:
            raise RuntimeError(f"config/price_list.json: unknown zone {zone!r} (config/zones.json)")
        if locations.ZONES[zone].get("no_service") and row:
            raise RuntimeError(f"config/price_list.json: {zone!r} has prices, but config/zones.json says no service there")
        for item, value in row.items():
            if item not in ITEMS:
                raise RuntimeError(f"config/price_list.json: {zone}: unknown item {item!r}")
            _check_value(f"{zone}.{item}", value)
    for key in locations.SERVICE_LIMITS:
        if key not in services.SERVICES:
            raise RuntimeError(f"config/zones.json: service_limits names unknown service {key!r}")


def check_value(where: str, value: Any) -> Optional[str]:
    """What's wrong with a price the admin panel is given, if anything - in Spanish: the client reads it."""
    try:
        _check_value(where, value)
    except RuntimeError:
        pass
    else:
        return None
    if isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)):  # "170/160"
        low, high = (_written(v) for v in sorted(value))
        return f"{where}: un precio desde-hasta va de menor a mayor: {low}/{high}."
    shown = "/".join(map(_written, value)) if isinstance(value, list) else _written(value)
    return f"{where}: «{shown}» no es un precio. Escriba un número, un desde-hasta (160/170), «{DEPENDS}» o déjelo vacío."


def _written(value: Any) -> str:
    """A price as the panel writes it: 160, 12,5."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else str(value).replace(".", ",")
    return str(value)


# what the admin panel's prices have that the bot doesn't use - a value that isn't a price (data/panel.json edited by hand: the panel
# checks what it saves) - in Spanish, for the panel: listed on Precios, said on its other pages
LEFT_OUT: List[str] = []


def _with_panel_changes() -> None:
    """The zones' prices as the client left them in the admin panel ("Precios"), over config/price_list.json, which a `git pull`
    updates: each zone it has a row for, that row - a value in it that isn't a price as config/price_list.json has it, and said
    (LEFT_OUT), the rest as set. A zone where we don't serve (zones.json, or the panel's "Zonas") has none. Should they still not
    hold, the bot starts with the shipped prices - and says so."""
    rows = copy.deepcopy(SHIPPED_PRICES)
    LEFT_OUT.clear()
    changed = (panel_store.at_start("prices") or {}).get("prices")
    if isinstance(changed, dict):
        for zone, row in changed.items():
            if zone not in locations.ZONES or not isinstance(row, dict):
                continue
            rows[zone] = {}
            for item, value in row.items():
                if item not in ITEMS:
                    continue
                wrong = check_value(f"{locations.ZONES[zone].get('label') or zone} - {ITEMS[item]}", value)
                if wrong is None:
                    rows[zone][item] = value
                    continue
                logger.error("panel: price %s.%s = %r isn't a price - the bot uses config/price_list.json's", zone, item, value)
                LEFT_OUT.append(wrong)
                if item in SHIPPED_PRICES.get(zone, {}):
                    rows[zone][item] = SHIPPED_PRICES[zone][item]
    _use(rows)
    try:
        _validate()
    except RuntimeError as exc:
        logger.error("panel: the prices set in the admin panel don't hold (%s) - the bot uses config/price_list.json's", exc)
        LEFT_OUT[:] = ["Todos los precios del panel: no se pudieron usar"]
        _use(SHIPPED_PRICES)
        _validate()


def _use(rows: Dict[str, Dict[str, Any]]) -> None:
    _PRICES.clear()
    _PRICES.update(copy.deepcopy(rows))
    for zone in _PRICES:
        if zone in locations.ZONES and locations.ZONES[zone].get("no_service"):
            _PRICES[zone] = {}  # where we don't serve (zones.json, or the panel's "Zonas"), no prices


_with_panel_changes()


def has_prices(zone: Optional[str]) -> bool:
    """The zone has a row in the price table (some zones are on the sheet without prices yet)."""
    return bool(zone and _PRICES.get(zone))


def _lookup(zone: Optional[str], item: str) -> Any:
    """An item's value in a zone's row: a number, [from, to], "depende" or None (not given)."""
    return _PRICES.get(zone, {}).get(item) if zone else None


def _as_range(value: Any) -> Optional[Range]:
    if _is_number(value):
        return float(value), float(value)
    if isinstance(value, list):
        return float(value[0]), float(value[1])
    return None


def _plain(value: Any) -> str:
    return unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii").lower().strip()


def _price_key(options: Dict[str, Any], value: Any) -> Optional[str]:
    """Which option a detail value falls in: "135 cm" -> "135", "lana virgen" -> "lana"."""
    if value is None:
        return None
    text = _plain(value)
    for key in options:
        if _plain(key) == text:
            return key
    for number in re.findall(r"(?<![\d.,'])\d+", text):  # "190" and "1.90" aren't the 90
        if number in options:
            return number
    return next((key for key in options if not key.isdigit() and _plain(key) in text), None)


def _fits(wanted: Any, value: Any) -> Optional[bool]:
    """Whether a detail value meets a table row's condition; None = can't tell
    (a yes/no kept as the customer typed it - "no se aprecia bien" - isn't a no)."""
    if isinstance(wanted, bool):
        return value == wanted if isinstance(value, bool) else None
    if isinstance(wanted, dict):  # {"min": n}
        return value >= wanted["min"] if _is_number(value) else None
    if isinstance(wanted, (int, float)):
        return value == wanted if _is_number(value) else None
    return _price_key({wanted: None}, value) is not None


def _table_item(rows: List[dict], values: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
    """The first row whose conditions the details meet - or none, and the details
    that would have decided it but aren't known."""
    unknown: List[str] = []
    for row in rows:
        results = {detail: (_fits(wanted, values.get(detail)) if values.get(detail) is not None else None)
                   for detail, wanted in row["when"].items()}
        if False in results.values():
            continue
        if None in results.values():
            unknown += [d for d, ok in results.items() if ok is None and d not in unknown]
            continue
        return row["item"], []
    return None, unknown


def _area_m2(values: Dict[str, Any]) -> Optional[float]:
    """Square metres from "square_metres", or from measurements in their words: "2x3 metros", "200 x 300 cm", "12 m²"."""
    if isinstance(values.get("square_metres"), (int, float)):
        return float(values["square_metres"])
    return sizes.square_metres(values.get("measurements"))


def _applies(surcharge: dict, value: Any) -> Optional[bool]:
    """None when the detail is unknown or unreadable - staff then judge it."""
    if value is None:
        return None
    if "equals" in surcharge:
        target = surcharge["equals"]
        if isinstance(target, bool):
            return value == target if isinstance(value, bool) else None
        return _plain(value) == _plain(target)
    return _plain(surcharge["contains"]) in _plain(value)


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "sí" if value else "no"
    return str(value)


def estimate(conversation, zone: Optional[str] = None, zone_adjustment: float = 0) -> dict:
    """Priced lines per requested service plus what's missing to price them, at the
    tariff of the customer's zone. No zone (a province not on the price sheet, or a
    town we couldn't place) means no tariff: staff price it."""
    lines: List[dict] = []
    missing: List[str] = []  # what keeps the total from being worked out
    to_check: List[str] = []  # details staff should confirm (usually from the photo)
    zone_label = locations.ZONE_LABELS.get(zone, zone)
    if zone is None:
        missing.append("ubicación sin zona de tarifa - precio a criterio del equipo")
    elif locations.ZONES[zone].get("no_service"):
        missing.append(f"sin precios: por ahora no se da servicio en {zone_label}")
    elif not has_prices(zone):
        missing.append(f"la tabla de precios aún no tiene precios para {zone_label} - precio a criterio del equipo")

    def price(item: str, what: str) -> Optional[Range]:
        """The zone's price for an item, or None - noted as missing (with no zone or no
        prices for it at all, the line above says it all)."""
        value = _lookup(zone, item)
        if value == DEPENDS:
            missing.append(f"{what}: en la tabla pone 'depende' - a criterio del equipo")
        elif value is None and has_prices(zone):
            missing.append(f"{what}: sin precio en la tabla para {zone_label}")
        return _as_range(value)

    for block in conversation.services:
        service = services.get(block.service)
        rules = _PRICING["services"][block.service]
        values = block.values
        if service.handover:  # a specialist's: it isn't in this price, nor keeps the rest from having one
            if len(conversation.services) == 1:
                missing.append(f"{service.label}: se presupuesta a mano")
            continue
        quantity = values.get("quantity") if isinstance(values.get("quantity"), int) else 1
        line = {"service": service.key, "label": rules.get("unit", service.label), "quantity": quantity,
                "item": None, "unit_price": None, "unit_price_max": None, "surcharges": [],
                "surcharges_unpriced": [], "amount": None, "amount_max": None}
        lines.append(line)
        from app import intake  # here: app.intake needs nothing of this module
        instead = intake.without_photo(conversation, block)  # without a photo, what the client's list asks is what's checked
        for detail in rules.get("check", []):
            if instead is not None and detail not in instead.lines:
                continue  # a mattress's dirt level: its list asks for the stains instead
            if detail not in values and detail not in block.unknown:  # what they don't know, the card says already
                seen = conversation.photos or block.sent
                to_check.append(f"{service.label}: {service.details[detail].label} " + ("(ver foto)" if seen else "sin indicar"))

        if rules.get("manual"):
            missing.append(f"{service.label}: se presupuesta a mano")
            continue

        base, item, units, area = rules["base"], None, float(quantity), None
        if "item" in base:
            item = base["item"]
        elif "by" in base:
            detail = service.details[base["by"]]
            key = _price_key(base["items"], values.get(detail.key))
            if key is None:
                missing.append(f"{service.label}: {detail.label} sin indicar" if values.get(detail.key) is None
                               else f"{service.label}: {detail.label} no reconocido ({values[detail.key]!r})")
            else:
                item = base["items"][key]
        elif "table" in base:
            item, unknown = _table_item(base["table"], values)
            if unknown:
                missing.append(f"{service.label}: {', '.join(service.details[d].label for d in unknown)} sin indicar")
            elif item is None:
                said = ", ".join(f"{service.details[d].label}: {_shown(values[d])}"
                                 for d in dict.fromkeys(d for row in base["table"] for d in row["when"]) if d in values)
                missing.append(f"{service.label} ({said}): no está en la tabla de precios - a criterio del equipo")
        else:  # per m2
            area = _area_m2(values)
            by = base.get("per_m2_by")
            key = _price_key(base["items"], values.get(by)) if by else None
            if area is None:
                missing.append(f"{service.label}: superficie no reconocida")
            elif by and key is None:
                missing.append(f"{service.label}: {service.details[by].label} no reconocido")
            else:
                item, units = (base["items"][key] if by else base["per_m2"]), area * quantity
            if quantity > 1 and values.get("same") is not False:
                to_check.append(f"{service.label}: {quantity} unidades - comprobar medidas de cada una")

        unit = price(item, ITEMS[item]) if item else None
        if unit is not None and quantity > 1 and values.get("same") is False:  # "un sofá 3+2": the first one's details are the line's
            to_check.append(f"{service.label}: no son todos iguales - el precio sugerido cuenta los {quantity} como el primero"
                            if service.masculine else
                            f"{service.label}: no son todas iguales - el precio sugerido cuenta las {quantity} como la primera")
        if item:
            line["item"] = item
            line["label"] = ITEMS[item] + (f" ({area} m²)" if area is not None else "")

        extra = 0.0
        for surcharge in rules.get("surcharges", []):
            value = values.get(surcharge["detail"])
            applies = _applies(surcharge, value)
            if applies is None and value is not None:
                check = f"{service.label}: {service.details[surcharge['detail']].label} no reconocido ({value!r})"
                if check not in to_check:
                    to_check.append(check)
            if not applies:
                continue
            amount = _as_range(_lookup(zone, surcharge["item"]))
            if amount is None:  # not priced by the client yet: staff add it, the rest still stands
                line["surcharges_unpriced"].append(surcharge["label"])
            else:
                line["surcharges"].append(surcharge["label"])
                extra += amount[0]

        discount = 0.0
        tiers = [t for t in rules.get("quantity_discounts", []) if quantity >= t["min_quantity"]]
        if tiers:
            tier = max(tiers, key=lambda t: t["min_quantity"])
            per_unit = _as_range(_lookup(zone, tier["item"]))
            if per_unit is None:
                to_check.append(f"{service.label}: descuento por {tier['min_quantity']} o más a criterio del equipo")
            else:
                discount = per_unit[0] * quantity

        if unit is not None:
            line["unit_price"], line["unit_price_max"] = unit[0], (unit[1] if unit[1] != unit[0] else None)
            minimum = _as_range(_lookup(zone, rules["minimum"])) if rules.get("minimum") else None
            if rules.get("minimum") and minimum is None:
                to_check.append(f"{service.label}: tarifa mínima a criterio del equipo")
            low, high = (max(u * units + extra * quantity - discount, minimum[0] if minimum else 0) for u in unit)
            line["amount"], line["amount_max"] = round(low, 2), (round(high, 2) if high != low else None)

    adjustments = []
    if zone_adjustment:
        adjustments.append({"label": "ajuste de zona", "amount": zone_adjustment})
    # an item with its own discount for several (chairs) counts once here
    item_count = sum(1 if _PRICING["services"][line["service"]].get("quantity_discounts") else line["quantity"]
                     for line in lines)
    multi_item = _PRICING.get("multi_item_discount", {}).get("item")
    multi = _as_range(_lookup(zone, multi_item)) if multi_item else None
    if item_count >= 2:
        if multi is None:
            to_check.append("descuento por varios artículos a criterio (ej.: 190 € -> 170 €)")
        else:
            adjustments.append({"label": "descuento por varios artículos", "amount": -multi[0]})

    priced = bool(lines) and all(line["amount"] is not None for line in lines) and not missing
    low = high = None
    if priced:
        adjusted = sum(a["amount"] for a in adjustments)
        low = round(sum(line["amount"] for line in lines) + adjusted, 2)
        high = round(sum(line["amount_max"] or line["amount"] for line in lines) + adjusted, 2)
        if any(block.service == services.OTHER for block in conversation.services):
            to_check.insert(0, f"{services.get(services.OTHER).label}: no está incluido en el precio sugerido")
    return {
        "zone": zone,  # whose tariff the prices are
        "currency": _PRICE_LIST.get("currency", "EUR"),
        "lines": lines,
        "adjustments": adjustments,
        "suggested_price": low,  # the table's price - the low end when it gives a range
        "suggested_price_max": high if priced and high != low else None,
        "surcharges_unpriced": [f"{line['label']}: {label}" for line in lines for label in line["surcharges_unpriced"]],
        "missing_prices": missing,
        "to_check": to_check,
    }
