"""HTML-Teile einer E-Mail so zerlegen, dass Namen ueber Tags hinweg erkennbar sind.

``Patient: <b>Erika Beispiel</b>`` ist fuer die Namenserkennung unsichtbar,
solange das Tag dazwischensteht. Hier wird der sichtbare Text zusammengesetzt,
dort ersetzt und das Ergebnis zurueck in die Struktur geschrieben.

Kommentare, Skripte und alle Attribute ausser reiner Formatierung entfallen:
sie sind unsichtbar, koennen aber Namen tragen (title, alt, href, data-*).
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import List, Sequence, Tuple

_BLOCK = frozenset(
    "address article aside blockquote body br center dd div dl dt fieldset footer form h1 h2 h3 h4 h5 h6 "
    "head header hr html li main nav ol option p pre section table tbody td tfoot th thead title tr ul".split()
)
_SAFE_ATTRS = frozenset(
    "align valign width height border cellpadding cellspacing bgcolor color size face colspan rowspan "
    "dir lang charset http-equiv style type start".split()
)
_TAG_NAME = re.compile(r"[a-z][a-z0-9]*(?::[a-z]+)?")
_SKIP = ("script", "noscript", "template")


class _Splitter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[Tuple[bool, str]] = []  # (ist_text, inhalt)
        self._skip = 0
        self._style = False

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self._skip += 1
        if self._skip or not _TAG_NAME.fullmatch(tag):
            return
        self._style = tag == "style"
        kept = "".join(
            f' {k}="{html.escape(v or "")}"' for k, v in attrs
            if k in _SAFE_ATTRS and "url(" not in (v or "").lower()
        )
        if tag == "meta":
            kept += "".join(
                f' content="{html.escape(v)}"' for k, v in attrs
                if k == "content" and v and v.lower().startswith("text/html")
            )
        self.parts.append((False, f"<{tag}{kept}>"))

    def handle_startendtag(self, tag, attrs):
        if tag not in _SKIP:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "style":
            self._style = False
        if not self._skip and _TAG_NAME.fullmatch(tag):
            self.parts.append((False, f"</{tag}>"))

    def handle_data(self, data):
        if self._skip or self._style:  # CSS-Inhalt entfaellt, kann Kommentare tragen
            return
        self.parts.append((True, data))

    def handle_decl(self, decl):
        if decl.lower().startswith("doctype"):
            self.parts.append((False, "<!DOCTYPE html>"))


class HtmlText:
    """Sichtbarer Text eines HTML-Dokuments mit Rueckweg in die Struktur."""

    def __init__(self, source: str):
        splitter = _Splitter()
        splitter.feed(source)
        splitter.close()
        self._parts: List[Tuple[bool, str, int]] = []
        plain: List[str] = []
        pos = 0
        in_pre = False
        for is_text, content in splitter.parts:
            if is_text:
                # Zeilenumbrueche im Quelltext sind in HTML nur Leerzeichen.
                content = content.replace("\u00a0", " ")
                if not in_pre:
                    content = re.sub(r"\s+", " ", content)
                self._parts.append((True, content, pos))
                plain.append(content)
                pos += len(content)
                continue
            self._parts.append((False, content, pos))
            name = re.match(r"</?([a-z0-9:]+)", content)
            tag = name.group(1) if name else ""
            if tag == "pre":
                in_pre = not content.startswith("</")
            if tag in _BLOCK:
                plain.append("\n")
                pos += 1
        self.plain = "".join(plain)

    def rebuild(self, spans: Sequence[Tuple[int, int, str]]) -> str:
        """HTML mit Ersetzungen; *spans* sind ueberschneidungsfrei und sortiert."""
        out: List[str] = []
        for is_text, content, start in self._parts:
            if not is_text:
                out.append(content + ("\n" if content in ("</p>", "</div>", "</tr>", "<br>", "</li>") else ""))
                continue
            end, cursor = start + len(content), start
            for s, e, replacement in spans:
                if e <= start or s >= end:
                    continue
                out.append(html.escape(self.plain[cursor : max(s, start)], quote=False))
                if s >= start:  # Ersatz steht dort, wo die Fundstelle beginnt
                    out.append(html.escape(replacement, quote=False))
                cursor = min(e, end)
            out.append(html.escape(self.plain[cursor:end], quote=False))
        return "".join(out)


def looks_like_html(text: str) -> bool:
    return bool(re.search(r"<(?:!doctype\s+html|html|body)\b", text[:5000], re.IGNORECASE))
