"""Gemeinsame Muster fuer Erkennung (``email``) und Abschlusspruefung (``verify``).

Beide Seiten muessen dasselbe unter "gleicher Name", "Strasse" oder "IBAN"
verstehen -- sonst meldet die Pruefung nicht, was die Ersetzung uebersieht.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Iterator, Optional, Tuple

from py_seudo.models import MappingEntry, ReplacementCategory

# --------------------------------------------------------------------------
# Kennungen
# --------------------------------------------------------------------------

#: KVNR auch klein geschrieben oder gruppiert ("A 123 456 789").
KVNR_LOOSE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Z][ \t\u00a0]?|[a-z])\d(?:[ \t\u00a0]?\d){8}(?![A-Za-z0-9_])"
)
IBAN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:DE\d{2}(?:[ \u00a0]?\d){18}"
    r"|(?!DE)[A-Z]{2}\d{2}(?:[ \u00a0]?[A-Z0-9]{4}){2,7}(?:[ \u00a0]?[A-Z0-9]{1,3})?)(?![A-Za-z0-9])"
)
IBAN_PLACEHOLDER = "DE00000000000000000000"


def compact(value: str) -> str:
    """Leerzeichen entfernen, gross schreiben -- Vergleichsform fuer Kennungen."""
    return re.sub(r"\s", "", value).upper()


# --------------------------------------------------------------------------
# Strassen
# --------------------------------------------------------------------------

_HOUSE_NO = r"\d{1,4}(?:[ ]?[a-zA-Z](?![A-Za-zÄÖÜäöüß]))?(?:[ ]?[-/][ ]?\d{1,4}[a-zA-Z]?)?(?![\d.,]*\d)"
_STREET_RES = (
    # Ringweg 3, Haupt-Str. 12a
    re.compile(
        r"(?<![\w-])(?P<s>[A-ZÄÖÜ][\wäöüß-]*(?:straße|strasse|str\.|weg|platz|allee|gasse|damm|ufer|"
        r"chaussee|promenade|steig|stieg|pfad|ring)[ \u00a0]?" + _HOUSE_NO + r")"
    ),
    # Lange Straße 4, Berliner Allee 7
    re.compile(
        r"(?<![\w-])(?P<s>[A-ZÄÖÜ][a-zäöüß-]+(?:[ -][A-ZÄÖÜ][a-zäöüß-]+)?[ -]"
        r"(?:Straße|Strasse|Str\.|Weg|Platz|Allee|Gasse|Damm|Ufer|Chaussee|Ring)[ \u00a0]" + _HOUSE_NO + r")"
    ),
    # Am Markt 5, 50667 ... -- nur mit folgender PLZ, sonst waere "Im Segment 3" ein Treffer
    re.compile(
        r"(?<![\w-])(?P<s>[A-ZÄÖÜ][\wäöüß.-]*(?:[ ][\wäöüß.-]+){0,3}[ ]" + _HOUSE_NO + r")(?=,?\s+(?:D-)?\d{5}\s+[A-ZÄÖÜ])"
    ),
    # Anschrift: Am Markt 5 / wohnhaft Am Markt 5
    re.compile(
        r"\b(?:Anschrift|Adresse|[Ww]ohnhaft(?:[ ]in)?)[ \t]*:?[ \t]*"
        r"(?P<s>[A-ZÄÖÜ][^,;:\n\d]{2,40}[ ]" + _HOUSE_NO + r")"
    ),
)
_NOT_A_STREET = re.compile(
    r"^(?:Muster(?:weg|praxisweg|stra(?:ss|ß)e)\b|Rechen|Arbeits|Übertragung|Uebertragung|Liefer|Verfahren|"
    r"Daten|Rechts|Zahlung|Melde|Speicher|Behandlung|Abrechnung|Versand)",
)


def find_streets(text: str) -> Iterator[Tuple[int, int]]:
    """Strasse mit Hausnummer."""
    for rx in _STREET_RES:
        for m in rx.finditer(text):
            if not _NOT_A_STREET.match(m.group("s")):
                yield m.span("s")


# --------------------------------------------------------------------------
# Schreibvarianten bekannter Werte
# --------------------------------------------------------------------------

_NAME_CATEGORIES = {
    ReplacementCategory.PATIENT_NAME,
    ReplacementCategory.DOCTOR_NAME,
    ReplacementCategory.CONTACT_PERSON,
}
_TEXT_CATEGORIES = _NAME_CATEGORIES | {ReplacementCategory.ADDRESS, ReplacementCategory.PRACTICE_NAME}

_FOLD = (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"))
_UNFOLD = {
    "ae": "(?:ä|ae|a)", "oe": "(?:ö|oe|o)", "ue": "(?:ü|ue|u)", "ss": "(?:ß|ss)",
}


def _flexible(value: str) -> str:
    v = value.lower()
    for umlaut, pair in _FOLD:
        v = v.replace(umlaut, pair)
    out, i = [], 0
    while i < len(v):
        if v[i : i + 2] in _UNFOLD:
            out.append(_UNFOLD[v[i : i + 2]])
            i += 2
        elif v[i].isspace() or v[i] == "-":
            out.append(r"[\s-]+")
            while i < len(v) and (v[i].isspace() or v[i] == "-"):
                i += 1
        elif v[i] == ",":
            out.append(",?")
            i += 1
        else:
            out.append(re.escape(v[i]))
            i += 1
    return "".join(out)


_SKELETON = {"ä": "a", "ae": "a", "ö": "o", "oe": "o", "ü": "u", "ue": "u", "ß": "ss"}


def _skeleton(value: str) -> str:
    """Grobform, die allen Schreibvarianten gemeinsam ist -- schneller Vorfilter."""
    v = re.sub(r"[\s,-]+", " ", value.lower())
    v = re.sub(r"ä|ae|ö|oe|ü|ue|ß", lambda m: _SKELETON[m.group(0)], v)
    return re.sub(r"strasse|str\.", "str", v)


_original_skeleton = lru_cache(maxsize=16384)(_skeleton)
_text_skeleton = lru_cache(maxsize=8)(_skeleton)


@lru_cache(maxsize=16384)
def _variant_regex(original: str, category: ReplacementCategory) -> Optional[re.Pattern[str]]:
    if category == ReplacementCategory.BIRTHDATE:
        m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{2})(\d{2})", original)
        if not m:
            return None
        d, mo, cent, yy = m.groups()
        day, month = rf"0?{int(d)}", rf"0?{int(mo)}"
        return re.compile(
            rf"(?<![\d.])(?:{day}\.\s?{month}\.\s?(?:{cent})?{yy}|{day}/{month}/{cent}{yy}|{cent}{yy}-{mo}-{d})(?![\d-]|\.\d)"
        )
    if category not in _TEXT_CATEGORIES or len(original) < 3 or not re.search(r"[^\W\d_]", original):
        return None
    body = _flexible(original)
    if category == ReplacementCategory.ADDRESS:
        body = re.sub(r"str(?:a\(\?:ß\|ss\)e|\\\.)", r"str(?:a(?:ß|ss)e|\\.)", body)
    # Genitiv: "Müllers Rezept", "Müller's"
    genitive = "(?:['’]?s)?" if category in _NAME_CATEGORIES else ""
    return re.compile(rf"(?<![\w@]){body}{genitive}(?!\w)", re.IGNORECASE)


def find_variants(text: str, entry: MappingEntry) -> Iterator[Tuple[int, int]]:
    """Fundstellen eines bekannten Werts in abweichender Schreibweise.

    Gross-/Kleinschreibung, Umlaute (Müller/Mueller/MULLER), Genitiv-s,
    Bindestrich statt Leerzeichen, Datumsformate. Klein geschriebene Treffer
    liefert die Funktion mit -- ob "kurz" ein Name ist, entscheidet der Aufrufer.
    """
    original = entry.original.strip()
    if entry.category == ReplacementCategory.BIRTHDATE:
        if original[-2:] not in text:
            return
    elif entry.category not in _TEXT_CATEGORIES or _original_skeleton(original) not in _text_skeleton(text):
        return
    rx = _variant_regex(original, entry.category)
    if rx is not None:
        for m in rx.finditer(text):
            yield m.span()
