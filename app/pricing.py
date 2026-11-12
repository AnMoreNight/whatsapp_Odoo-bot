"""Internal price estimate from config/pricing.json - deterministic rules only, the
AI never sets a price. Each tariff zone (config/zones.json) has its own prices.
Missing prices (null in the config) or unknown details leave the suggested total
empty and say what's missing, for staff to price."""

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import locations, services

_PATH = Path(__file__).resolve().parent.parent / "config" / "pricing.json"
with _PATH.open(encoding="utf-8") as f:
    _PRICING = json.load(f)


def _check_price(where: str, value: Any) -> None:
    """A price is null (not given yet) or one price per zone - never a single
    number, which would quietly charge one zone's price in the others."""
    if value is None:
        return
    zones = set(locations.ZONE_LABELS)
    if not (isinstance(value, dict) and set(value) == zones and all(
            v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)) for v in value.values())):
        example = json.dumps({z: None for z in locations.ZONE_LABELS})
        raise RuntimeError(f"config/pricing.json: {where} must be null or one price per zone, e.g. {example}")


def _validate() -> None:
    rules_by_service = _PRICING["services"]
    unpriced = set(services.SERVICES) - set(rules_by_service)
    if unpriced:
        raise RuntimeError(f"config/pricing.json: no entry for {sorted(unpriced)} (use \"manual\": true)")
    for key, rules in rules_by_service.items():
        if key not in services.SERVICES:
            raise RuntimeError(f"config/pricing.json: unknown service {key!r}")
        base = rules.get("base", {})
        referenced = [base.get("by"), base.get("per_m2_by")] + [s["detail"] for s in rules.get("surcharges", [])]
        for detail in filter(None, referenced + rules.get("check", [])):
            if detail not in services.get(key).details:
                raise RuntimeError(f"config/pricing.json: {key} refers to unknown detail {detail!r}")
        _check_price(f"{key} base price", base.get("price"))
        _check_price(f"{key} price per m²", base.get("per_m2"))
        for value, price in base.get("prices", {}).items():
            _check_price(f"{key} price for {value!r}", price)
        for surcharge in rules.get("surcharges", []):
            _check_price(f"{key} surcharge {surcharge['label']!r}", surcharge["amount"])
        for tier in rules.get("quantity_discounts", []):
            _check_price(f"{key} discount from {tier['min_quantity']} units", tier["amount_per_unit"])
        _check_price(f"{key} minimum", rules.get("minimum"))
    _check_price("multi_item_discount", _PRICING.get("multi_item_discount", {}).get("amount"))


_validate()


def _for_zone(price: Any, zone: Optional[str]) -> Optional[float]:
    """A price at one zone's tariff; None if not given yet, or no zone."""
    return price.get(zone) if isinstance(price, dict) and zone else None


def _plain(value: Any) -> str:
    return unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii").lower().strip()


def _price_key(prices: Dict[str, Any], value: Any) -> Optional[str]:
    """Which price row a detail value falls in: "135 cm" -> "135", "lana virgen" -> "lana"."""
    if value is None:
        return None
    text = _plain(value)
    for key in prices:
        if _plain(key) == text:
            return key
    for number in re.findall(r"\d+", text):
        if number in prices:
            return number
    return next((key for key in prices if _plain(key) in text), None)


def _area_m2(values: Dict[str, Any]) -> Optional[float]:
    """Square metres from "square_metres", or from measurements like "2x3 metros" / "200 x 300 cm"."""
    if isinstance(values.get("square_metres"), (int, float)):
        return float(values["square_metres"])
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:cm|m|metros?)?\s*(?:x|×|\*|por)\s*(\d+(?:[.,]\d+)?)",
                      _plain(values.get("measurements", "")))
    if not match:
        return None
    width, length = (float(n.replace(",", ".")) for n in match.groups())
    if width > 20 and length > 20:  # given in centimetres
        width, length = width / 100, length / 100
    return round(width * length, 2)


def _applies(surcharge: dict, value: Any) -> Optional[bool]:
    """None when the detail is unknown or unreadable - staff then judge it."""
    if value is None:
        return None
    if "equals" in surcharge:
        target = surcharge["equals"]
        if isinstance(target, bool):
            # a yes/no kept as the customer typed it ("no se aprecia bien") isn't a no
            return value == target if isinstance(value, bool) else None
        return _plain(value) == _plain(target)
    return _plain(surcharge["contains"]) in _plain(value)


def estimate(conversation, zone: Optional[str] = None, zone_adjustment: float = 0) -> dict:
    """Priced lines per requested service plus what's missing to price them, at the
    tariff of the customer's zone. No zone (outside the service area, or a town we
    couldn't place) means no tariff: staff price it."""
    lines: List[dict] = []
    missing: List[str] = []  # prices the client hasn't defined yet
    to_check: List[str] = []  # details staff should confirm (usually from the photo)
    if zone is None:
        missing.append("ubicación sin zona de tarifa - precio a criterio del equipo")

    def price(value: Any, missing_note: str) -> Optional[float]:
        """This zone's price, or None - noted as missing (with no zone, the line above says it all)."""
        amount = _for_zone(value, zone)
        if amount is None and zone is not None:
            missing.append(missing_note)
        return amount

    for block in conversation.services:
        service = services.get(block.service)
        rules = _PRICING["services"][block.service]
        quantity = block.values.get("quantity") if isinstance(block.values.get("quantity"), int) else 1
        line = {"service": service.key, "label": rules.get("unit", service.label), "quantity": quantity,
                "rule": None, "unit_price": None, "surcharges": [], "amount": None}
        lines.append(line)
        for detail in rules.get("check", []):
            if detail not in block.values:
                to_check.append(f"{service.label}: {service.details[detail].label} (ver foto)")

        if rules.get("manual"):
            line["rule"] = "a criterio del equipo"
            missing.append(f"{service.label}: se presupuesta a mano")
            continue

        base, unit_price, units = rules["base"], None, quantity
        if "price" in base:
            line["rule"] = "precio por unidad"
            unit_price = price(base["price"], f"{service.label}: falta el precio por unidad")
        elif "by" in base:
            detail = service.details[base["by"]]
            value = block.values.get(detail.key)
            key = _price_key(base["prices"], value)
            if key is None:
                missing.append(f"{service.label}: {detail.label} sin indicar" if value is None
                               else f"{service.label}: {detail.label} no reconocido ({value!r})")
            else:
                line["rule"] = f"{detail.label}: {key}"
                unit_price = price(base["prices"][key], f"{service.label}: falta el precio para {detail.label} {key}")
        else:  # per m2
            area = _area_m2(block.values)
            by_detail = "per_m2_by" in base
            key = _price_key(base["prices"], block.values.get(base["per_m2_by"])) if by_detail else None
            if area is None:
                missing.append(f"{service.label}: superficie no reconocida")
            elif by_detail and key is None:
                missing.append(f"{service.label}: {service.details[base['per_m2_by']].label} no reconocido")
            else:
                per_m2 = price(base["prices"][key] if by_detail else base["per_m2"],
                               f"{service.label}: falta el precio por m²" + (f" ({key})" if key else ""))
                if per_m2 is not None:
                    unit_price, units = per_m2, area * quantity
                    line["rule"] = f"{area} m² × {per_m2} €/m²" + (f" ({key})" if key else "")
            if quantity > 1:
                to_check.append(f"{service.label}: {quantity} unidades - comprobar medidas de cada una")

        extra, complete = 0.0, True
        for surcharge in rules.get("surcharges", []):
            value = block.values.get(surcharge["detail"])
            applies = _applies(surcharge, value)
            if applies is None and value is not None:
                check = f"{service.label}: {service.details[surcharge['detail']].label} no reconocido ({value!r})"
                if check not in to_check:
                    to_check.append(check)
            if applies:
                line["surcharges"].append(surcharge["label"])
                amount = price(surcharge["amount"], f"{service.label}: falta el recargo por {surcharge['label']}")
                if amount is None:
                    complete = False
                else:
                    extra += amount

        discount = 0.0
        tiers = [t for t in rules.get("quantity_discounts", []) if quantity >= t["min_quantity"]]
        if tiers:
            tier = max(tiers, key=lambda t: t["min_quantity"])
            per_unit = price(tier["amount_per_unit"],
                             f"{service.label}: falta el descuento por {tier['min_quantity']}+ unidades")
            if per_unit is None:
                complete = False
            else:
                discount = per_unit * quantity

        line["unit_price"] = unit_price  # the base, shown even when a surcharge isn't priced yet
        if unit_price is not None and complete:
            amount = unit_price * units + extra * quantity - discount
            line["amount"] = round(max(amount, _for_zone(rules.get("minimum"), zone) or 0), 2)

    adjustments = []
    if zone_adjustment:
        adjustments.append({"label": "ajuste de zona", "amount": zone_adjustment})
    item_count = sum(line["quantity"] for line in lines)
    multi = _for_zone(_PRICING.get("multi_item_discount", {}).get("amount"), zone)
    if item_count >= 2:
        if multi is None:
            to_check.append("descuento por varios artículos a criterio del equipo (ej.: 190 € -> 170 €, 250 € -> 220 €)")
        else:
            adjustments.append({"label": "descuento por varios artículos", "amount": -multi})

    priced = all(line["amount"] is not None for line in lines) and not missing
    subtotal = round(sum(line["amount"] for line in lines), 2) if priced else None
    return {
        "zone": zone,  # whose tariff the prices are
        "currency": _PRICING.get("currency", "EUR"),
        "lines": lines,
        "subtotal": subtotal,
        "adjustments": adjustments,
        "suggested_price": round(subtotal + sum(a["amount"] for a in adjustments), 2) if priced else None,
        "missing_prices": missing,
        "to_check": to_check,
    }
