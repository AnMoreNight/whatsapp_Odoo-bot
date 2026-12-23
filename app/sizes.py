"""How big something is, in the words customers use: "2x3", "200 × 300 cm", "3 metros de largo por 2 de ancho", "12 m2",
"1,60 de diámetro". One reading for everyone who needs it: the request - is the size told already? (a detail with "answer":
"size" in services.json) - and the price: how many square metres it makes (app/pricing.py)."""

import re
import unicodedata
from typing import Any, Optional

# signs that would be lost with the accents, or join the digits around them: "200 × 300", "2½", "2’5"
_SIGNS = str.maketrans({"×": "x", "✕": "x", "✖": "x", "⨯": "x", "½": ",5", "’": "'", "‘": "'", "´": "'"})


def plain(text: str) -> str:
    """Lower case, no accents: how every pattern of the catalogue reads a text."""
    return unicodedata.normalize("NFKD", text.translate(_SIGNS)).encode("ascii", "ignore").decode("ascii").lower().strip()


_WORDS = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8,
          "nueve": 9, "diez": 10}
_DIGITS = r"\d{1,4}(?:[.,']\d{1,3}|[.,]\s\d\d(?!\d))?"  # "2", "2,5", "1.60", "3, 50"
_SPOKEN = r"\b(?:uno|dos|tres|cuatro|cinco)\s\d\d\b(?!\s*(?:x|\*|por\b|c?m))"  # "ancho uno 90" - not "dos 80x150": two of them
_SEVERAL = rf"(?:{_DIGITS}|\b(?:{'|'.join(w for w, n in _WORDS.items() if n > 1)})\b)"
_NUMBER = rf"(?:{_SPOKEN}|{_DIGITS}|\b(?:{'|'.join(_WORDS)})\b)"
_HALF = r"(?:\s+y\s+medi[oa]\b)?"
_UNIT = r"(?:cms?|centimetros?|mts?|mtrs?|metros?|m)(?=x|\b)(?!\s*cuadrad)"  # "3mx2m"
_LENGTH = rf"(?:{_NUMBER}{_HALF}(?:\s*{_UNIT})?{_HALF}|\bmetro\s+y\s+medio\b)"
_ABOUT = r"(?:\s*\b(?:mas\s+o\s+menos|aprox\w*\.?|o\s+asi)(?!\w))?"
_SIDE = r"(?:de\s+)?(?:largo|largura|longitud|ancho|anchura|alto|fondo)\b"
_SIDED = rf"{_LENGTH}{_ABOUT}\s*{_SIDE}"  # "2,59 de ancho"
_SIDE_FIRST = (r"\b(?:largo|largura|longitud|ancho|anchura)\b"  # "el ancho deben ser unos 3 metros", "Largo: 300 cm"
               rf"(?:\W|\b(?:de|es|son|sera|seran|seria|serian|deben?|ser|mide|tiene|unos|unas|mas|o|menos|aprox\w*)\b)*{_LENGTH}")
_AND = r"(?:\W|\b(?:y|e|de|el|por|con|unos|unas)\b)*"
_TIMES = r"\s*(?:x|\*|(?<![a-z])por\b)\s*(?:de\s+)?(?:unos\s+|unas\s+)?"
_CUADRADOS = r"(?:m|mts?|metros?)\s*(?:2\b|cuadrad[oa]s?\b)"

_AREA = rf"{_SEVERAL}(?:\s*(?:-|/|\b[aouy]\b)\s*{_SEVERAL})?\s*{_CUADRADOS}"  # "12 m2", "entre 6 y 7 metros cuadrados"
_ROUND = (rf"(?!un\s+diametro){_LENGTH}{_ABOUT}\s*(?:de\s+)?diametro\b|\bdiametro\b(?:\W|\b(?:de|es|son|unos|mide|tiene)\b)*{_LENGTH}"
          rf"|\bredond[oa]s?\s+(?:de\s+)?(?:unos\s+)?{_NUMBER}{_HALF}\s*{_UNIT}{_HALF}")
_BY = rf"{_LENGTH}{_ABOUT}(?:\s*{_SIDE})?{_ABOUT}{_TIMES}{_LENGTH}{_ABOUT}(?:\s*{_SIDE})?"  # "2x3", "230 largo x 160"
_SIDES = (rf"{_SIDED}{_AND}(?:{_SIDED}|{_SIDE_FIRST})|{_SIDE_FIRST}{_AND}(?:{_SIDED}|{_SIDE_FIRST})"
          rf"|{_NUMBER}{_HALF}\s*{_UNIT}{_HALF}{_AND}{_SIDED}")  # "3,50 de largo y 2,59 de ancho", "4 metros y 80 de ancho"
# with a bar or a dash, only what can't be a date, an hour or an address: "3,30/2,60", "165-110", "2/3 metros"
_SLASHED = (r"(?<![/-])(?:\d[.,]\d{1,2}\s*/\s*\d[.,]\d{1,2}|\d,\d{1,2}\s*-\s*\d,\d{1,2}|\d{3}\s*[/-]\s*\d{2,3}|"
            rf"\d\s*/\s*\d(?=\s*{_UNIT}))(?![\d/-])(?:\s*{_UNIT})?")

# not inside another number - "1.2x3" isn't "2x3" - but after a comma that ends a word it is: "Mide,2x3"
_STARTS = r"(?<!\d)(?<!\d[.,])"
SIZE_RE = re.compile(rf"{_STARTS}(?:{'|'.join((_AREA, _ROUND, _BY, _SIDES, _SLASHED))})")
_AREA_RE, _ROUND_RE = re.compile(_AREA), re.compile(_ROUND)
_LENGTH_RE = re.compile(rf"(?P<number>{_NUMBER})(?P<half>{_HALF})(?:\s*(?P<unit>{_UNIT}))?(?P<too>{_HALF})|\bmetro\s+y\s+medio\b")


def without(text: str) -> str:
    """The rest of a text, plain: its other numbers count something else ("son 2 de 160x230")."""
    return SIZE_RE.sub(" ", plain(text))


# one length on its own: one side ("uno 80 de largo", "Largo: 300"), a decimal ("2,10", "1.60", "2'10") or a number with its unit
# ("210 cm", "dos metros y medio") - a decimal ends where no digit follows: "2,10, beige" is 2,10 and a comma
_ONE_LENGTH_RE = re.compile(rf"{_STARTS}(?:{_SIDED}|{_SIDE_FIRST}|\d{{1,4}}[.,']\d{{1,3}}(?!\d|[.,']\d)(?:\s*{_UNIT})?"
                            rf"|{_NUMBER}{_HALF}\s*{_UNIT}{_HALF})|\bmetro\s+y\s+medio\b")


def lengths_out(text: str) -> str:
    """without(), and the lengths said on their own too: what's left can count things - "Son 2,10" isn't two, "210 cm" not 210."""
    return _ONE_LENGTH_RE.sub(" ", without(text))


def length_in(text: str) -> Optional[str]:
    """The first measurement a text gives, plain: "2,10", "210 cm", "2,30 x 1,60". None without one."""
    text = plain(text)
    found = SIZE_RE.search(text) or _ONE_LENGTH_RE.search(text)
    return found.group().strip() if found else None


def has_number(text: str) -> bool:
    return bool(re.search(rf"\d|\b(?:{'|'.join(_WORDS)}|medio)\b", plain(text)))


def square_metres(said: Any) -> Optional[float]:
    """The surface of a size as it was said. None when it can't be told - a round one, one side only -: staff work it out."""
    text = plain(str(said or ""))
    size = SIZE_RE.search(text)
    if size is None or _ROUND_RE.search(text):
        return None
    if _AREA_RE.fullmatch(size.group()):
        return max(_value(n) for n in re.findall(_SEVERAL, re.sub(_CUADRADOS, "", size.group())))  # "6-7 m2": the larger
    sides = [_metres(match) for match in _LENGTH_RE.finditer(size.group())]
    return round(sides[0] * sides[1], 2) if len(sides) == 2 and None not in sides else None


def _value(number: str) -> float:
    word, _, cents = number.partition(" ")
    if word in _WORDS:  # "dos", "dos 90"
        return _WORDS[word] + int(cents or 0) / 100
    return float(re.sub(r"[,']\s?|\.\s", ".", number))


def _metres(length: "re.Match[str]") -> Optional[float]:
    """One side in metres. How big the number is says it better than the unit, which they leave out or mix up ("1.45 cms",
    "160 x 230"): no rug is 40 m long, nor 10 cm. In between, the unit - and without one, up to 20 they're metres (a corridor)."""
    if not length.group("number"):
        return 1.5  # "metro y medio"
    number = _value(length.group("number")) + (0.5 if length.group("half") or length.group("too") else 0)
    centimetres = (length.group("unit") or "").startswith("c")
    if number >= 40 or (number >= 10 and centimetres):
        return number / 100
    return number if number <= 20 or length.group("unit") else None
