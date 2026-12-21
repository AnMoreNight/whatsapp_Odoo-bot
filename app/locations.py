"""Where a customer is: town or postal code -> municipality -> province -> tariff
zone. Data: config/locations.json (the client's postal-code spreadsheets,
converted) and config/zones.json (the zones of the client's price sheet)."""

import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional

_CONFIG = Path(__file__).resolve().parent.parent / "config"


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("’", "'")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9 ]+", " ", text).strip()


with (_CONFIG / "locations.json").open(encoding="utf-8") as f:
    _LOCATIONS = json.load(f)
with (_CONFIG / "zones.json").open(encoding="utf-8") as f:
    _ZONES = json.load(f)

PROVINCES: Dict[str, str] = _LOCATIONS["provinces"]  # postal code prefix -> province
_PROVINCE_BY_PLAIN = {_plain(p): p for p in PROVINCES.values()}
for _alias, _province in _LOCATIONS.get("province_aliases", {}).items():  # "Vizcaya", "Mallorca"
    if _province not in PROVINCES.values():
        raise RuntimeError(f"config/locations.json: province alias {_alias!r} -> unknown province {_province!r}")
    _PROVINCE_BY_PLAIN.setdefault(_plain(_alias), _province)

ZONES: Dict[str, dict] = {z["key"]: z for z in _ZONES["zones"]}
ZONE_LABELS: Dict[str, str] = {key: z["label"] for key, z in ZONES.items()}  # each has its own row of prices
_ZONE_BY_PROVINCE: Dict[str, dict] = {}
for _zone_entry in _ZONES["zones"]:
    for _province in _zone_entry["provinces"]:
        if _province not in PROVINCES.values():
            raise RuntimeError(f"config/zones.json: unknown province {_province!r}")
        if _province in _ZONE_BY_PROVINCE:
            raise RuntimeError(f"config/zones.json: {_province!r} is in two zones")
        _ZONE_BY_PROVINCE[_province] = _zone_entry
SERVICE_LIMITS: Dict[str, List[str]] = {key: limit["provinces"] for key, limit in _ZONES.get("service_limits", {}).items()}
for _key, _provinces in SERVICE_LIMITS.items():
    for _province in _provinces:
        if _province not in PROVINCES.values():
            raise RuntimeError(f"config/zones.json: service_limits.{_key}: unknown province {_province!r}")

_ARTICLES = {"el", "la", "los", "las", "l", "o", "a", "os", "as", "els", "les"}


def _name_keys(name: str) -> set:
    """How customers write a town locations.json spells "Alacant / Alicante"
    or "Albuera (La)": either language's name, and the article in front - and its whole
    name: a place we knew of them is kept as it's spelled there."""
    keys = {" ".join(_plain(name).split())}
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
for _alias, _name in _LOCATIONS.get("town_aliases", {}).items():  # "Santiago", "Vitoria", "Orense"
    _entries = [m for key in _name_keys(_name) for m in _MUNICIPALITIES.get(key, []) if m["name"] == _name]
    if not _entries:
        raise RuntimeError(f"config/locations.json: town alias {_alias!r} -> unknown municipality {_name!r}")
    _MUNICIPALITIES.setdefault(_plain(_alias), _entries)

TOWN_NAMES = frozenset(_MUNICIPALITIES)  # every town name as customers write it, plain (app/intake.py)
plain = _plain

# words customers add around a town name: "Sevilla capital", "el centro de Málaga"
_FILLER = {"capital", "ciudad", "centro", "provincia", "de", "del", "la", "el", "en", "zona", "pueblo"}

# where we can trust the place enough to tell a customer we don't go there
_RELIABLE = {"postal_code", "town"}


@dataclass
class Location:
    municipality: Optional[str] = None
    province: Optional[str] = None
    zone: Optional[str] = None  # tariff zone key, None = no zone on the price sheet
    no_service: bool = False  # the price sheet says "por ahora no damos servicio" there
    main_city: Optional[bool] = None  # one of the zone's main cities; None = can't tell (town unknown)
    main_cities: List[str] = field(default_factory=list)  # the zone's, as the sheet names them
    adjustment: float = 0  # extra euros for this municipality (zones.json)
    source: str = "unresolved"  # postal_code | town | ai_province | unresolved

    def to_dict(self) -> dict:
        return asdict(self)


def province_from_postal_code(postal_code: Optional[str]) -> Optional[str]:
    if postal_code and re.fullmatch(r"\d{5}", postal_code):
        return PROVINCES.get(postal_code[:2])
    return None


def canonical_province(name: Optional[str]) -> Optional[str]:
    """The province a name means - its own name or another customers use ("Vizcaya",
    "Mallorca", "Orense")."""
    return _PROVINCE_BY_PLAIN.get(_plain(name)) if name else None


def _province_hint(text: str) -> Optional[str]:
    """"Alcalá de Guadaíra (Sevilla)", "Lucena, Córdoba" -> the province named after the town."""
    match = re.search(r"[(,]\s*([^()]+?)\s*\)?\s*$", text)
    return canonical_province(match.group(1)) if match else None


def _beside_province(words: List[str]) -> Optional[dict]:
    """"San Fernando Cádiz", "Alcalá del Río Sevilla": a town and its province right after it."""
    for n in range(1, len(words)):
        hint = canonical_province(" ".join(words[n:]))
        found = [e for e in _MUNICIPALITIES.get(" ".join(words[:n]), []) if e["province"] == hint] if hint else []
        if found:
            return found[0]
    return None


def find_municipality(text: str) -> Optional[dict]:
    """The municipality a customer's town text names, if it's in locations.json
    and unambiguous - preferring one with a tariff zone when names repeat.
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
    return _beside_province(words) if len(words) <= 6 else None


def _pick(entries: List[dict], hint: Optional[str]) -> Optional[dict]:
    if hint:
        entries = [e for e in entries if e["province"] == hint] or entries
    by_province = {e["province"]: e for e in reversed(entries)}  # "Peñíscola / Peníscola" twice is one town
    if len(by_province) > 1:
        by_province = {p: e for p, e in by_province.items()
                       if p in _ZONE_BY_PROVINCE and not _ZONE_BY_PROVINCE[p].get("no_service")} or by_province
    return next(iter(by_province.values())) if len(by_province) == 1 else None


class Named(NamedTuple):
    """A place a message names: where its words are in it, the municipality they name (None for a province with no town of its
    name, or a name in several provinces) and the province, when they're a province's own name ("Sevilla", "Asturias")."""
    start: int
    end: int
    town: Optional[dict]
    province: Optional[str]


_LONGEST_NAME = max(len(key.split()) for key in _MUNICIPALITIES)


def places_named(text: str) -> List[Named]:
    """Every place `text` names in so many words, wherever it is: at each word, the longest name that starts there - "Alhaurín de
    la Torre", not the "la Torre" in it. Exact names only, as find_municipality."""
    words = list(re.finditer(r"[^\W\d_]+", text))
    found, i = [], 0
    while i < len(words):
        for n in range(min(_LONGEST_NAME, len(words) - i), 0, -1):
            key = " ".join(_plain(word.group()) for word in words[i:i + n])
            entries, province = _MUNICIPALITIES.get(key), _PROVINCE_BY_PLAIN.get(key)
            if entries or province:
                town = _pick(entries, province) if entries else None
                if town or province:
                    found.append(Named(words[i].start(), words[i + n - 1].end(), town, province))
                i += n
                break
        else:
            i += 1
    return found


# each zone's main cities, as locations.json names them - checked at startup
_MAIN_CITY_NAMES: Dict[str, set] = {}
for _zone_entry in _ZONES["zones"]:
    _names = set()
    for _city in _zone_entry.get("main_cities", []):
        _found = find_municipality(_city)
        if not _found or _found["province"] not in _zone_entry["provinces"]:
            raise RuntimeError(f"config/zones.json: main city {_city!r} of {_zone_entry['key']!r} "
                               f"isn't a municipality of {_zone_entry['provinces']} in config/locations.json")
        _names.add(_found["name"])
    _MAIN_CITY_NAMES[_zone_entry["key"]] = _names


def _zone(location: Location) -> Location:
    zone = _ZONE_BY_PROVINCE.get(location.province)
    if not zone:
        return location
    location.zone = zone["key"]
    location.no_service = bool(zone.get("no_service"))
    location.main_cities = list(zone.get("main_cities", []))
    if location.main_cities and location.municipality:
        location.main_city = location.municipality in _MAIN_CITY_NAMES[zone["key"]]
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
        # the town the code is for - or as the customer wrote it, when our files don't have it
        name = municipality["name"] if municipality and municipality["province"] == province else \
            _LOCATIONS["postal_codes"].get(postal_code) or (None if municipality else city)
        return _zone(Location(municipality=name, province=province, source="postal_code"))
    if municipality:
        return _zone(Location(municipality=municipality["name"], province=municipality["province"], source="town"))
    if city and canonical_province(city):
        return _zone(Location(province=canonical_province(city), source="town"))
    province = canonical_province(ai_province)
    if province:
        return _zone(Location(municipality=city, province=province, source="ai_province"))
    return Location(municipality=city)


def elsewhere(had: Location, says: Location) -> bool:
    """`says` is another place than `had`: another town, if we know them both - "Los Pinos" after a postal code may be a part of its
    town -, or another province."""
    if had.municipality and says.municipality and {had.source, says.source} <= _RELIABLE:
        return _plain(had.municipality) != _plain(says.municipality)
    return bool(had.province and says.province and had.province != says.province)


def not_served(location: Location) -> Optional[str]:
    """Where we don't go - the price sheet's "por ahora no damos servicio" - when the
    place is certain enough to tell the customer (a postal code, a known town); a
    province only the AI guessed goes to staff instead."""
    if location.no_service and location.source in _RELIABLE:
        return ZONE_LABELS[location.zone]
    return None


def _cities(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " o " + names[-1]


def review_notes(location: Location) -> List[str]:
    """What staff should look at about the location."""
    if location.source == "unresolved":
        return ["ubicación no reconocida - comprobar ciudad y zona"]
    if location.zone is None:
        return [f"{location.province} no está en la tabla de precios - acordar si se va y el desplazamiento"]
    notes = []
    if location.no_service:
        notes.append(f"la tabla de precios dice 'por ahora no damos servicio' en {ZONE_LABELS[location.zone]}")
        return notes
    if location.source == "ai_province":
        notes.append("municipio no está en los ficheros de códigos postales - provincia indicada por la IA, comprobar")
    if location.main_cities and not location.main_city:
        place = location.municipality if location.main_city is False else "el municipio no se sabe"
        notes.append(f"{place}: fuera de {_cities(location.main_cities)} - el precio puede subir por la distancia")
    return notes


def service_limit(service: str, location: Location) -> Optional[str]:
    """The provinces a service is only offered in (zones.json 'service_limits'), when
    the customer's isn't one of them."""
    provinces = SERVICE_LIMITS.get(service)
    if provinces and location.province and location.province not in provinces:
        return "solo se presta en " + _cities(provinces)
    return None
