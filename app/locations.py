"""Where a customer is: town or postal code -> municipality -> province -> tariff
zone. Data: config/locations.json (the client's postal-code spreadsheets,
converted) and config/zones.json."""

import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional

_CONFIG = Path(__file__).resolve().parent.parent / "config"


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9 ]+", " ", text).strip()


with (_CONFIG / "locations.json").open(encoding="utf-8") as f:
    _LOCATIONS = json.load(f)
with (_CONFIG / "zones.json").open(encoding="utf-8") as f:
    _ZONES = json.load(f)

PROVINCES: Dict[str, str] = _LOCATIONS["provinces"]  # postal code prefix -> province
_PROVINCE_BY_PLAIN = {_plain(p): p for p in PROVINCES.values()}
ZONE_LABELS: Dict[str, str] = {z["key"]: z["label"] for z in _ZONES["zones"]}  # each has its own tariff
_ZONE_BY_PROVINCE = {p: z for z in _ZONES["zones"] for p in z["provinces"]}
for _province in _ZONE_BY_PROVINCE:
    if _province not in PROVINCES.values():
        raise RuntimeError(f"config/zones.json: unknown province {_province!r}")

_ARTICLES = {"el", "la", "los", "las", "l", "o", "a", "os", "as", "els", "les"}


def _name_keys(name: str) -> set:
    """How customers write a town locations.json spells "Alacant / Alicante"
    or "Albuera (La)": either language's name, and the article in front."""
    keys = set()
    for alternative in name.split("/"):
        base, _, extra = alternative.partition("(")
        base, extra = " ".join(_plain(base).split()), _plain(extra)
        keys.add(base)
        if extra in _ARTICLES:
            keys.add(f"{extra} {base}")
    return keys - {""}


_MUNICIPALITIES: Dict[str, List[dict]] = {}  # plain name -> entries (a name can exist in several provinces)
for _m in _LOCATIONS["municipalities"]:
    for _key in _name_keys(_m["name"]):
        _MUNICIPALITIES.setdefault(_key, []).append(_m)

# words customers add around a town name: "Sevilla capital", "el centro de Málaga"
_FILLER = {"capital", "ciudad", "centro", "provincia", "de", "del", "la", "el", "en", "zona", "pueblo"}


@dataclass
class Location:
    municipality: Optional[str] = None
    province: Optional[str] = None
    zone: Optional[str] = None  # tariff zone key, None = outside the usual service area
    adjustment: float = 0  # extra euros for this municipality (zones.json)
    source: str = "unresolved"  # postal_code | town | ai_province | unresolved

    def to_dict(self) -> dict:
        return asdict(self)


def province_from_postal_code(postal_code: Optional[str]) -> Optional[str]:
    if postal_code and re.fullmatch(r"\d{5}", postal_code):
        return PROVINCES.get(postal_code[:2])
    return None


def canonical_province(name: Optional[str]) -> Optional[str]:
    return _PROVINCE_BY_PLAIN.get(_plain(name)) if name else None


def _province_hint(text: str) -> Optional[str]:
    """"Alcalá de Guadaíra (Sevilla)", "Lucena, Córdoba" -> the province named after the town."""
    match = re.search(r"[(,]\s*([^()]+?)\s*\)?\s*$", text)
    return canonical_province(match.group(1)) if match else None


def find_municipality(text: str) -> Optional[dict]:
    """The municipality a customer's town text names, if it's in locations.json
    and unambiguous - preferring one inside the service area when names repeat.
    Exact names only (accents, case and words like "capital" aside): a near miss is
    no evidence - "Mañana" is one letter from Añana, "Cordova" one from Córdoba -
    so typos are for the AI (it returns the corrected name) or staff to settle."""
    hint = _province_hint(text)
    words = _plain(re.sub(r"\(.*?\)|,.*$", " ", text)).split()
    trimmed = list(words)
    while trimmed and trimmed[0] in _FILLER:
        trimmed.pop(0)
    while trimmed and trimmed[-1] in _FILLER:
        trimmed.pop()
    for key in (" ".join(words), " ".join(trimmed)):
        if key in _MUNICIPALITIES:
            return _pick(_MUNICIPALITIES[key], hint)
    return None


def _pick(entries: List[dict], hint: Optional[str]) -> Optional[dict]:
    if hint:
        entries = [e for e in entries if e["province"] == hint] or entries
    by_province = {e["province"]: e for e in reversed(entries)}  # "Peñíscola / Peníscola" twice is one town
    if len(by_province) > 1:
        by_province = {p: e for p, e in by_province.items() if p in _ZONE_BY_PROVINCE} or by_province
    return next(iter(by_province.values())) if len(by_province) == 1 else None


def _zone(location: Location) -> Location:
    zone = _ZONE_BY_PROVINCE.get(location.province)
    if zone:
        location.zone = zone["key"]
        for adjustment in zone.get("adjustments", []):
            if location.municipality and _plain(adjustment["municipality"]) == _plain(location.municipality):
                location.adjustment = adjustment["amount"]
    return location


def resolve(city: Optional[str], postal_code: Optional[str], ai_province: Optional[str] = None) -> Location:
    """Best answer from what the customer told us: postal code first (its prefix is
    the province, always), then the town name, then the province the AI read."""
    municipality = find_municipality(city) if city else None
    province = province_from_postal_code(postal_code)
    if province:
        name = municipality["name"] if municipality and municipality["province"] == province else \
            _LOCATIONS["postal_codes"].get(postal_code)
        return _zone(Location(municipality=name, province=province, source="postal_code"))
    if municipality:
        return _zone(Location(municipality=municipality["name"], province=municipality["province"], source="town"))
    if city and canonical_province(city):
        return _zone(Location(province=canonical_province(city), source="town"))
    province = canonical_province(ai_province)
    if province:
        return _zone(Location(municipality=city, province=province, source="ai_province"))
    return Location(municipality=city)


def coverage_note(location: Location) -> Optional[str]:
    """Why staff should look at the location, if they should."""
    if location.source == "unresolved":
        return "ubicación no reconocida - comprobar ciudad y zona"
    if location.zone is None:
        return f"fuera de la zona habitual ({location.province}) - acordar desplazamiento"
    if location.source == "ai_province":
        return "municipio no está en los ficheros de códigos postales - provincia indicada por la IA, comprobar"
    return None
