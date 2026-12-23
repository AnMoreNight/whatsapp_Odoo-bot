"""Where a customer is: town or postal code -> municipality -> province -> tariff
zone. Data: config/locations.json (the client's postal-code spreadsheets,
converted) and config/zones.json (the zones of the client's price sheet)."""

import copy
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from app import panel_store

_CONFIG = Path(__file__).resolve().parent.parent / "config"


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("’", "'")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9 ]+", " ", text).strip()


with (_CONFIG / "locations.json").open(encoding="utf-8") as f:
    _LOCATIONS = json.load(f)
with (_CONFIG / "zones.json").open(encoding="utf-8") as f:
    _ZONES = json.load(f)
SHIPPED_ZONES = copy.deepcopy(_ZONES["zones"])  # as config/zones.json has them - the admin panel shows what it changed


def _with_panel_changes(zones: List[dict]) -> None:
    """Where the client says, in the admin panel ("Zonas"), that we serve or not, and the extra euros of a municipality - over
    config/zones.json, which a `git pull` updates."""
    changes = panel_store.at_start("zones") or {}
    for zone in zones:
        change = changes.get(zone["key"])
        if not isinstance(change, dict):
            continue
        if isinstance(change.get("no_service"), bool):
            zone["no_service"] = change["no_service"]
        if isinstance(change.get("adjustments"), list):
            zone["adjustments"] = [{"municipality": str(a["municipality"]).strip(), "amount": float(a["amount"]),
                                    "reason": str(a.get("reason") or "").strip()}
                                   for a in change["adjustments"] if isinstance(a, dict) and str(a.get("municipality") or "").strip()
                                   and isinstance(a.get("amount"), (int, float)) and not isinstance(a.get("amount"), bool)]


_with_panel_changes(_ZONES["zones"])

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
# ... but an article before a name is part of it: the towns that have one are named with it ("La Zubia", "El Ejido", "La Puebla del
# Río"); one a town's name hasn't ("El Arahal") only where something else places them in its province (find_municipality) -
# "La Moraleja", a part of Alcobendas, isn't Moraleja, in Cáceres; "la Alameda" isn't Alameda, in Málaga
_LEADING_ARTICLES = {"el", "la", "los", "las"}

# where the town is certain: a postal code, a town of our files
_KNOWN_TOWN = {"postal_code", "town"}
# where we can trust the place enough to tell a customer we don't go there: those, and a province they named themselves
_RELIABLE = _KNOWN_TOWN | {"province_said"}


@dataclass
class Location:
    municipality: Optional[str] = None
    province: Optional[str] = None
    zone: Optional[str] = None  # tariff zone key, None = no zone on the price sheet
    no_service: bool = False  # the price sheet says "por ahora no damos servicio" there
    main_city: Optional[bool] = None  # one of the zone's main cities; None = can't tell (town unknown)
    main_cities: List[str] = field(default_factory=list)  # the zone's, as the sheet names them
    adjustment: float = 0  # extra euros for this municipality (zones.json)
    source: str = "unresolved"  # postal_code | town | province_said (a town we don't know, in the province named) | ai_province | unresolved
    other_province: Optional[str] = None  # the one they named with a town of ours that isn't its own: "Benidorm, Valencia"
    short_name: Optional[str] = None  # as they wrote the town, when it's the province's one whose name begins so: "Priego" (Córdoba)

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


# what goes between a town and the province named after it, however customers join them: "Priego, Córdoba", "Priego (Córdoba)",
# "Priego - Córdoba", "Priego/Córdoba", "Priego. Córdoba", "Priego Córdoba", "Priego, provincia de Córdoba", "Priego, que es de
# Córdoba", "Priego (de la provincia de Córdoba)"
_TO_PROVINCE = (r"(?:\s*[,(/.\-–—]\s*|\s+)"
                r"(?:(?:que\s+es\s+|en\s+)?(?:de\s+)?(?:la\s+)?provincia\s+de\s+|que\s+es\s+de\s+)?")
_TO_PROVINCE_RE = re.compile(_TO_PROVINCE, re.IGNORECASE)
_BEFORE_PROVINCE_RE = re.compile(_TO_PROVINCE + r"$", re.IGNORECASE)
_PARTICLES = {"de", "del", "la", "las", "los", "el", "y", "e", "en"}  # a town's name doesn't end in one: "Priego de" + "Córdoba" is one name


def _a_province(text: str) -> Optional[str]:
    """The province `text` is the name of, all of it - not words with a full stop or a comma in between ("Priego. Córdoba")."""
    return None if re.search(r"[^\w\s'’-]", text) else canonical_province(text)


def province_after(text: str) -> Optional[Tuple[str, int]]:
    """The province named first thing in `text` - what follows a town -, and how much of `text` it takes up: ", Córdoba",
    " (Córdoba)", " - Córdoba", "/Córdoba", ". Córdoba", " Córdoba", ", provincia de Córdoba", ", que es de Córdoba"."""
    joint = _TO_PROVINCE_RE.match(text)
    rest = text[joint.end():] if joint else ""
    words = list(re.finditer(r"[^\W\d_]+", rest))
    if not words or words[0].start():
        return None
    for n in range(min(4, len(words)), 0, -1):  # "Santa Cruz de Tenerife"
        end = words[n - 1].end()
        province = _a_province(rest[:end])
        if province:
            closing = re.match(r"\s*\)", rest[end:])
            return province, joint.end() + end + (closing.end() if closing else 0)
    return None


def split_province(text: str) -> Optional[Tuple[str, str]]:
    """A town text and the province named after it, however they're joined (province_after): "Priego, Córdoba", "Priego -
    Córdoba", "priego cordoba", "Alcalá de Guadaíra (Sevilla)" -> ("Priego", "Córdoba")... Not a name that ends in a province's:
    "Priego de Córdoba", "Vélez-Málaga", "A Coruña"."""
    if not text or canonical_province(text) or named_exactly(text):
        return None
    body = text[:re.search(r"[\s).!?¡¿]*$", text).start()]
    words = list(re.finditer(r"[^\W\d_]+", body))
    if not words or words[-1].end() != len(body):
        return None
    for n in range(min(4, len(words) - 1), 0, -1):
        province = _a_province(body[words[-n].start():])
        joint = _BEFORE_PROVINCE_RE.search(body, 0, words[-n].start()) if province else None
        town = body[:joint.start()].strip() if joint else ""
        if town and _plain(town).split()[-1:] and _plain(town).split()[-1] not in _PARTICLES:
            return town, province
    return None


def _province_hint(text: str) -> Optional[str]:
    """"Alcalá de Guadaíra (Sevilla)", "Lucena, Córdoba", "Priego - Córdoba" -> the province named after the town."""
    split = split_province(text)
    return split[1] if split else None


province_named = _province_hint


def town_part(text: str) -> str:
    """A town text without the province named after it: "Priego, Córdoba", "Priego - Córdoba" -> "Priego"."""
    split = split_province(text)
    return split[0] if split else text.strip()


def town_key(name: str) -> str:
    """A town's name as it's said, the article in front: "Almunia de Doña Godina (La)" and "La Almunia de Doña Godina" are one."""
    base, _, extra = name.partition("(")
    return " ".join(_plain(f"{_plain(extra)} {base}" if _plain(extra) in _ARTICLES else name).split())


# the town of that very name first, where a name is several entries of one province: "Tacoronte" is Tacoronte, not «San Cristóbal de
# La Laguna / Tacoronte» (a postal code of both) - the one the panel's surcharge for it is under
for _key, _entries in _MUNICIPALITIES.items():
    _entries.sort(key=lambda entry, key=_key: town_key(entry["name"]) != key)


_KEYS_BY_PROVINCE: Dict[str, List[Tuple[str, dict]]] = {}  # province -> (each name its towns are written by, the town)
for _key, _entries in _MUNICIPALITIES.items():
    for _entry in _entries:
        _KEYS_BY_PROVINCE.setdefault(_entry["province"], []).append((_key, _entry))


def _named_beginning(name: str, province: str) -> Optional[dict]:
    """The one town of `province` whose name begins with `name` (plain, whole words): "priego" of Córdoba is Priego de Córdoba, by
    its everyday name - "alhaurin" of Málaga none: there are two."""
    found = {entry["name"]: entry for key, entry in _KEYS_BY_PROVINCE.get(province, []) if name and key.startswith(name + " ")}
    return next(iter(found.values())) if len(found) == 1 else None


def find_municipality(text: str, provinces: Iterable[Optional[str]] = (), province: Optional[str] = None) -> Optional[dict]:
    """The municipality a customer's town text names, if it's in locations.json
    and unambiguous - preferring one with a tariff zone when names repeat.
    Exact names only (accents, case and words like "capital" aside): a near miss is
    no evidence - "Mañana" is one letter from Añana, "Cordova" one from Córdoba -
    so typos are for the AI (it returns the corrected name) or staff to settle.
    Of the province named with it - after it, however it's joined ("Lucena, Córdoba", "Lucena - Córdoba", "Lucena Córdoba":
    split_province), or `province` (their Odoo contact's, the AI's) -, or none. There, the town of that name, or the one whose name
    begins with it: "Priego, Córdoba" is Priego de Córdoba, by its everyday name - not Priego, in Cuenca. With neither, none: one
    of ours only in another province is for resolve to place, and tell staff ("Benidorm, Valencia": Benidorm, in Alicante). A
    town said with an article its name hasn't ("El Arahal", "el Rincón de la Victoria") is that town where something else places
    them in its province: that one, or `provinces` - a postal code's, an answer before, the AI's reading, the panel's zone.
    Nothing else does: "La Moraleja", a part of Alcobendas, isn't Moraleja, in Cáceres - nor Moraleja de Enmedio, in Madrid."""
    found, how = _find(text, provinces, province)
    return None if how == _ELSEWHERE else found


_LONGER, _ELSEWHERE = "longer", "elsewhere"


def _find(text: str, provinces: Iterable[Optional[str]], province: Optional[str]) -> Tuple[Optional[dict], str]:
    """find_municipality - and how, when it isn't the town of that very name: _LONGER, the province's town whose name begins
    with the one they wrote ("Priego", Córdoba); _ELSEWHERE, ours of that name only in another than the one said ("Benidorm,
    Valencia"; a name our files don't have is none: "Ciudad Quesada (Alicante)" isn't Quesada, in Jaén)."""
    head = re.sub(r"\(.*?\)|,.*$", " ", text)  # "Sevilla, en Triana": Sevilla
    said = split_province(text) or split_province(head)  # "San Fernando Cádiz, junto a la playa"
    hint = (said[1] if said else None) or canonical_province(province)
    words = _plain(re.sub(r"\(.*?\)|,.*$", " ", said[0]) if said else head).split()
    trimmed = list(words)
    while trimmed and trimmed[-1] in _FILLER:
        trimmed.pop()
    ended = " ".join(trimmed)  # "Ciudad Real capital": a name that begins with one of those words
    # "en Sevilla", "el centro de Málaga", "la capital": what's around it - not the article a name starts with ("en la Puebla del Río")
    while trimmed and trimmed[0] in _FILLER and not (trimmed[0] in _LEADING_ARTICLES and trimmed[1:2] and trimmed[1] not in _FILLER):
        trimmed.pop(0)
    for key in (" ".join(words), ended, " ".join(trimmed)):
        if key in _MUNICIPALITIES:
            found = _pick(_MUNICIPALITIES[key], hint)
            if found or not hint:
                return found, ""
            break  # one of another province than the one they name: theirs by a longer name, or ours where it is (below)
    if trimmed[:1] and trimmed[0] in _LEADING_ARTICLES:  # "El Arahal": Arahal, where they're placed in Sevilla
        placed = {hint, *(canonical_province(p) for p in provinces)} - {None}
        here = [e for e in _MUNICIPALITIES.get(" ".join(trimmed[1:]), []) if e["province"] in placed]
        if here:
            return _pick(here, hint), ""
    longer = _named_beginning(" ".join(trimmed), hint) if hint else None
    if longer or not hint:
        return longer, _LONGER if longer else ""
    # the name as they wrote it, not what's around a name taken off: "Ciudad Quesada" isn't Quesada
    return _pick(_MUNICIPALITIES.get(" ".join(words[1:] if words[:1] == ["en"] else words), []), None), _ELSEWHERE


def named_exactly(text: str) -> List[dict]:
    """The municipalities whose name is all of `text` (accents and case aside) - in every province that has one by that name:
    "Elche" is «Elx / Elche»; "La Moraleja", a part of Alcobendas, is none."""
    return list(_MUNICIPALITIES.get(" ".join(_plain(text).split()), []))


def _pick(entries: List[dict], hint: Optional[str]) -> Optional[dict]:
    if hint:  # one of another province than the one they name isn't theirs: "Priego, Córdoba" isn't Priego, in Cuenca
        entries = [e for e in entries if e["province"] == hint]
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


def places_named(text: str, after_article: bool = False) -> List[Named]:
    """Every place `text` names in so many words, wherever it is: at each word, the longest name that starts there - "Alhaurín de
    la Torre", not the "la Torre" in it. Exact names only, as find_municipality - and not one right after an article that isn't part
    of it: that may be another place ("Vivo en La Moraleja" isn't Moraleja, in Cáceres; "la Alameda" isn't Alameda) - unless
    `after_article`: for one who takes a town only where something else places them in its province ("El Arahal", asked about
    Sevilla: app/intake.py _towns_named)."""
    words = list(re.finditer(r"[^\W\d_]+", text))
    found, i = [], 0
    while i < len(words):
        for n in range(min(_LONGEST_NAME, len(words) - i), 0, -1):
            key = " ".join(_plain(word.group()) for word in words[i:i + n])
            entries, province = _MUNICIPALITIES.get(key), _PROVINCE_BY_PLAIN.get(key)
            if entries or province:
                town = _pick(entries, province) if entries else None
                after = i > 0 and _plain(words[i - 1].group()) in _LEADING_ARTICLES and not text[words[i - 1].end():words[i].start()].strip()
                if (town or province) and (after_article or not after):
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
    if location.main_cities and location.municipality and location.source != "province_said":  # one we don't know may be in the city
        location.main_city = location.municipality in _MAIN_CITY_NAMES[zone["key"]]
    for adjustment in zone.get("adjustments", []):  # however it's spelled: a postal code's "La Almunia de Doña Godina" is the panel's
        # "Almunia de Doña Godina (La)"
        if location.municipality and town_key(adjustment["municipality"]) == town_key(location.municipality):
            location.adjustment = adjustment["amount"]
    return location


def _capital_code(postal_code: str) -> bool:
    """A postal code of the province's capital itself, by how Spain's are made: its streets have a third digit 0 (41001-41020 Sevilla,
    29001-29018 Málaga, 07001-07015 Palma), the rest of the province another (41310 Brenes, 29110 Monda) - as every code our files
    have is. For codes they don't have: a few of the capital's outskirts have another digit too (29590 Campanillas, of Málaga's)."""
    return postal_code[2] == "0"


def resolve(city: Optional[str], postal_code: Optional[str], ai_province: Optional[str] = None,
            province: Optional[str] = None) -> Location:
    """Best answer from what the customer told us: postal code first (its prefix is
    the province, always), then the town name, then the province the AI read. `province`: the one said with the town - their Odoo
    contact's -, as one named after it ("Priego, Córdoba"): its town of that name is theirs (Priego de Córdoba), and one we don't
    know is there; a town of ours only in another stays ours, for staff to check ("Benidorm, Valencia"). None said, the AI's - it
    gives one only when sure, the town's own -, or the one we stored with the town, picks the town: "Priego" it places in Córdoba
    isn't ours, in Cuenca."""
    coded = province_from_postal_code(postal_code)
    municipality, how = _find(city, (coded, ai_province), province or ai_province) if city else (None, "")
    said = (_province_hint(city) if city else None) or canonical_province(province)
    if coded:
        town = _LOCATIONS["postal_codes"].get(postal_code)  # the town the code is for, as the client's files have it
        name = municipality["name"] if municipality and municipality["province"] == coded else None
        if name and canonical_province(city) and (town_key(name) != town_key(town) if town else not _capital_code(postal_code)):
            name = None  # "Sevilla" and 41600: the province, not its capital - the code says which town (Arahal); 41310, one our
            # files don't have, isn't the capital's either - 41019 is
        # the town the code is for - or as the customer wrote it, when our files don't have it; the province's name says none
        return _zone(Location(municipality=name or town or (None if municipality or canonical_province(city) else city),
                              province=coded, source="postal_code"))
    if municipality:  # one of ours they name with another province stays ours: told so, where we don't go - staff check it
        return _zone(Location(municipality=municipality["name"], province=municipality["province"], source="town",
                              other_province=said if said and said != municipality["province"] else None,
                              short_name=town_part(city) if how == _LONGER else None))
    if city and canonical_province(city):
        return _zone(Location(province=canonical_province(city), source="town"))
    if said:  # a town our files don't have, in the province they name with it: "Ciudad Quesada (Alicante)", "La Moraleja, Madrid"
        return _zone(Location(municipality=town_part(city) if city else None, province=said, source="province_said"))
    ai = canonical_province(ai_province)
    if ai:
        return _zone(Location(municipality=city, province=ai, source="ai_province"))
    return Location(municipality=city)


def elsewhere(had: Location, says: Location) -> bool:
    """`says` is another place than `had`: another town, if we know them both - "Los Pinos" after a postal code may be a part of its
    town -, or another province."""
    if had.municipality and says.municipality and {had.source, says.source} <= _KNOWN_TOWN:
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
    notes = []
    if location.other_province:  # "Benidorm, Valencia": ours, in Alicante
        notes.append(f"«{location.municipality}» está en la provincia de {location.province} y el cliente dijo {location.other_province}"
                     f" - comprobar dónde es")
    if location.short_name:  # the one there our files have that begins so - they haven't every town: "Alcalá" of Sevilla is Guadaíra's
        notes.append(f"el cliente escribió «{location.short_name}»: se toma como {location.municipality} - comprobar")
    if location.zone is None:
        return notes + [f"{location.province} no está en la tabla de precios - acordar si se va y el desplazamiento"]
    if location.no_service:
        notes.append(f"la tabla de precios dice 'por ahora no damos servicio' en {ZONE_LABELS[location.zone]}")
        return notes
    if location.source == "province_said":  # one we don't know may be a part of the city, or a town of the province
        check = f"comprobar si es {_cities(location.main_cities)} o un pueblo de la provincia" if location.main_cities \
            else "comprobar de qué municipio es"
        notes.append(f"«{location.municipality or 'el municipio'}» no está en los ficheros de códigos postales (provincia de "
                     f"{location.province}, la que dijo el cliente) - {check}")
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
