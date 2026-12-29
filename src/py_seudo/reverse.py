"""Rueckuebersetzung: Pseudonyme in einer Antwort wieder durch echte Werte ersetzen.

Laeuft nur lokal. Ersetzt wird, was eindeutig ist. Steht ein Pseudonym fuer
mehrere Originale ("Musterort", gleicher Geburtsjahrgang) oder ist es ein fester
Platzhalter, bleibt es stehen und wird gemeldet: Ein falscher Patient in einer
Antwort waere schlimmer als eine offene Stelle.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from py_seudo.edifact.tokenizer import EdifactParser, serialize_segments
from py_seudo.loaders import looks_like_edifact, looks_like_order, readable_text
from py_seudo.models import MappingEntry, ReplacementCategory

#: Stehen auch ohne Zutun von py-seudo in Dateien (fehlende LANR, erloschene IK).
_NEVER = {"999999999"}
_ENVELOPE = {"UNA", "UNH", "UNT", "UNZ"}
#: Ersatznamen fuer Kontaktpersonen sind gewoehnliche Namen ("Schmidt") und
#: koennen in einer Antwort auch den Entwickler selbst meinen.
_NATURAL = {ReplacementCategory.CONTACT_PERSON}


@dataclass
class ReverseItem:
    pseudonym: str
    originals: List[str]
    count: int = 0
    lines: List[int] = field(default_factory=list)


@dataclass
class ReverseResult:
    text: str
    replaced: List[ReverseItem] = field(default_factory=list)
    #: Nicht ersetzt, weil nicht eindeutig
    ambiguous: List[ReverseItem] = field(default_factory=list)
    #: Ersetzt, aber ein gewoehnlicher Name -- bitte gegenlesen
    to_check: List[ReverseItem] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(i.count for i in self.replaced)


class ReverseTranslator:
    def __init__(self, mappings: Iterable[MappingEntry]):
        self._items: Dict[str, ReverseItem] = {}
        self._natural: set[str] = set()
        for m in mappings:
            pseudo, original = m.pseudonym.strip(), m.original.strip()
            if not pseudo or not original or pseudo == original:
                continue
            if m.variant_of or pseudo.startswith("[") or original.startswith("["):
                continue  # Schreibvariante bzw. Anhang-Platzhalter
            item = self._items.setdefault(pseudo, ReverseItem(pseudo, []))
            if original not in item.originals:
                item.originals.append(original)
            if m.category in _NATURAL:
                self._natural.add(pseudo)
        for pseudo in _NEVER & self._items.keys():
            self._items[pseudo].originals.append("(fester Platzhalter)")
        self._lower = {p.lower(): p for p in self._items if self._any_case(p)}
        self._found: Dict[str, Tuple[int, List[int]]] = {}
        self._rx = self._build(self._items)

    @staticmethod
    def _any_case(pseudo: str) -> bool:
        """mustermann_1 meint dasselbe -- bei nummerierten Namen ist das eindeutig."""
        return bool(re.search(r"_\d+$", pseudo))

    @staticmethod
    def _short_number(pseudo: str) -> bool:
        return bool(re.fullmatch(r"\d{1,6}", pseudo))

    def _build(self, pseudonyms: Iterable[str]) -> Optional[re.Pattern[str]]:
        parts = []
        for p in sorted(pseudonyms, key=lambda v: (-len(v), v)):
            body = re.sub(r"(?:\\ )+", r"\\s+", re.escape(p))
            if self._any_case(p):
                body = f"(?i:{body})"
            if self._short_number(p):  # Dummy-PLZ 00001: nur als Anschrift
                body = rf"(?:(?<=PLZ )|(?<=PLZ: )){body}|{body}(?=\s+[A-ZÄÖÜ][a-zäöüß])"
            parts.append(body)
        return re.compile(rf"(?<![\w@])(?<!\w[.-])(?:{'|'.join(parts)})(?!\w|@|-\d)") if parts else None

    def _hit(self, pseudo: str, line: int) -> Optional[str]:
        item = self._items[pseudo]
        count, lines = self._found.get(pseudo, (0, []))
        self._found[pseudo] = (count + 1, lines + [line] if line not in lines else lines)
        return item.originals[0] if len(item.originals) == 1 else None

    def _lookup(self, found: str) -> str:
        key = re.sub(r"\s+", " ", found)
        return key if key in self._items else self._lower.get(key.lower(), key)

    def _plain(self, text: str, first_line: int = 1) -> str:
        if self._rx is None or not text:
            return text

        def swap(m: re.Match[str]) -> str:
            pseudo = self._lookup(m.group(0))
            if pseudo not in self._items:
                return m.group(0)
            line = first_line + text.count("\n", 0, m.start())
            return self._hit(pseudo, line) or m.group(0)

        return self._rx.sub(swap, text)

    def _edifact(self, text: str) -> str:
        """Feldweise, damit Trennzeichen im Original ("O'Neil") maskiert werden."""
        segments = EdifactParser(text).parse_segments()
        for line, seg in enumerate(segments, start=1):
            if seg.tag in _ENVELOPE:
                continue
            for elem in seg.elements:
                for c, value in enumerate(elem):
                    v = value.strip()
                    if not v:
                        continue
                    if v in self._items:
                        # Dummy-PLZ nur in Anschriften, sonst ist 00001 ein Zaehler
                        if self._short_number(v) and seg.tag not in ("NAD", "NAM", "KTL", "EHB"):
                            continue
                        original = self._hit(v, line)
                        if original is not None:
                            elem[c] = value.replace(v, original)
                    elif re.search(r"[A-Za-zÄÖÜäöüß]{2,}", value):
                        elem[c] = self._plain(value, line)
        return serialize_segments(segments)

    def _order(self, text: str) -> str:
        """Festsatz: Feldlaengen muessen erhalten bleiben."""
        from py_seudo.edifact import order_file as of

        for start, end in (of.SENDER_OWNER, of.SENDER_PHYSICAL, of.RECEIVER_USER,
                           of.RECEIVER_PHYSICAL, of.FILE_NAME, of.EMAIL):
            value = text[start:end].strip()
            if value in self._items:
                original = self._hit(value, 1)
                if original is not None:
                    text = of.OrderFileAnonymizer._put(text, start, end, original)
        return text

    def translate(self, text: str) -> ReverseResult:
        self._found = {}
        if looks_like_order(text):
            out = self._order(text)
        elif looks_like_edifact(text):
            out = self._edifact(text)
        else:
            out = self._plain(readable_text(text))
        result = ReverseResult(out)
        for pseudo, (count, lines) in self._found.items():
            item = self._items[pseudo]
            found = ReverseItem(pseudo, list(item.originals), count, lines)
            if len(item.originals) > 1:
                result.ambiguous.append(found)
            else:
                result.replaced.append(found)
                if pseudo in self._natural:
                    result.to_check.append(found)
        return result


def reverse_text(text: str, mappings: Sequence[MappingEntry]) -> ReverseResult:
    return ReverseTranslator(mappings).translate(text)
