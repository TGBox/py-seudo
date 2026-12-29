"""Eingabedateien lesen: Text, Outlook-Nachrichten (.msg) und PDF.

Gemeinsamer Weg fuer Oberflaeche und Kommandozeile. Alles wird zu Text, den die
Erkenner lesen koennen -- was sich nicht lesen laesst, wird abgelehnt statt
unveraendert durchgereicht.
"""
from __future__ import annotations

import base64
import email
import io
import re
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import format_datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

OLE_MAGIC = b"\xd0\xcf\x11\xe0"
MAX_PDF_PAGES = 300

KIND_ESOL = "esol"
KIND_ORDER = "order"
KIND_EMAIL = "email"


class UnreadableInput(ValueError):
    """Datei laesst sich nicht sicher in Text umwandeln."""


@dataclass
class LoadedFile:
    path: Path
    text: str
    kind: str


# --------------------------------------------------------------------------
# Einstieg
# --------------------------------------------------------------------------


def decode_text(raw: bytes) -> str:
    """UTF-8, sonst Latin-1 (uebliche Kodierung aelterer EDIFACT-Exporte)."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_input(path: Path) -> LoadedFile:
    """Datei lesen und ihre Art am Inhalt erkennen."""
    path = Path(path)
    raw = path.read_bytes()
    if raw.startswith(OLE_MAGIC):
        return LoadedFile(path, msg_to_mime(raw), KIND_EMAIL)
    if raw[:1024].lstrip().startswith(b"%PDF"):
        text = pdf_text(raw)
        return LoadedFile(path, f"{pdf_marker()}\n{text}", KIND_EMAIL)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    elif b"\x00" in raw[:65536]:
        raise UnreadableInput(
            f"„{path.name}“ ist eine Binärdatei und kann nicht sicher anonymisiert werden. "
            "Lesbar sind Text, .eml, Outlook-.msg und PDF mit Text."
        )
    else:
        text = decode_text(raw)
    return LoadedFile(path, text, detect_kind(text))


def looks_like_edifact(text: str) -> bool:
    return bool(re.match(r"\s*(?:UNA.{6}\s*UNB|UNB\+|UNH\+)", text))


def looks_like_order(text: str) -> bool:
    """Auftragsdatei: Festsatz mit Kennung 500000, Version und Laenge 348."""
    return bool(re.match(r"500000\d{2}00000348", text))


def detect_kind(text: str) -> str:
    if looks_like_order(text):
        return KIND_ORDER
    return KIND_ESOL if looks_like_edifact(text) else KIND_EMAIL


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

#: Steht vor jedem aus einer PDF gewonnenen Text und wird immer zur Pruefung gemeldet.
PDF_MARKER_RE = re.compile(r"\[py-seudo: Text aus PDF[^\]\n]*\]")


def pdf_marker(number: Optional[int] = None) -> str:
    source = f"PDF-Anhang {number}" if number is not None else "PDF-Datei"
    return f"[py-seudo: Text aus {source}, bitte vollständig auf Namen prüfen]"


def pdf_text(raw: bytes) -> str:
    """Text einer PDF. Bilder und Scans enthalten keinen Text und werden abgelehnt."""
    import logging

    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnreadableInput("Die PDF ist mit einem Passwort geschützt.")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise UnreadableInput(f"Die PDF hat mehr als {MAX_PDF_PAGES} Seiten.")
        pages = [page.extract_text() or "" for page in reader.pages]
    except UnreadableInput:
        raise
    except Exception as exc:  # noqa: BLE001 -- pypdf wirft bei defekten Dateien vieles
        raise UnreadableInput(f"Die PDF konnte nicht gelesen werden ({type(exc).__name__}).") from exc
    text = "\n\n".join(p.strip() for p in pages if p.strip())
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    if len(re.findall(r"[^\W_]", text)) < 10:
        raise UnreadableInput("Die PDF enthält keinen lesbaren Text (vermutlich ein Scan).")
    return text


def is_pdf_part(part: email.message.Message) -> bool:
    if part.is_multipart():
        return False
    name = str(part.get_filename() or part.get_param("name") or "").lower()
    if part.get_content_type() == "application/pdf" or name.endswith(".pdf"):
        return True
    raw = part.get_payload(decode=True)
    return isinstance(raw, bytes) and raw[:1024].lstrip().startswith(b"%PDF")


# --------------------------------------------------------------------------
# Outlook .msg (MS-OXMSG)
# --------------------------------------------------------------------------


class _MsgStorage:
    """Eigenschaften einer Nachricht oder eines Anhangs im OLE-Container."""

    def __init__(self, ole, prefix: List[str], header_size: int, codepage: str = "cp1252"):
        self.ole = ole
        self.prefix = prefix
        self.fixed = self._read_fixed(header_size)
        number = self.fixed.get(0x3FFD)
        self.codepage = _codec(number) if number else codepage

    def _stream(self, name: str) -> Optional[bytes]:
        path = [*self.prefix, name]
        if self.ole.exists(path) and self.ole.get_type(path) == 2:
            return self.ole.openstream(path).read()
        return None

    def _read_fixed(self, header_size: int) -> Dict[int, int]:
        raw = self._stream("__properties_version1.0") or b""
        out: Dict[int, int] = {}
        for pos in range(header_size, len(raw) - 15, 16):
            kind, prop = struct.unpack_from("<HH", raw, pos)
            if kind == 0x0003:
                out[prop] = struct.unpack_from("<I", raw, pos + 8)[0]
            elif kind == 0x0040:
                out[prop] = struct.unpack_from("<Q", raw, pos + 8)[0]
        return out

    def text(self, prop: int) -> str:
        raw = self._stream(f"__substg1.0_{prop:04X}001F")
        if raw is not None:
            return raw.decode("utf-16-le", errors="replace").rstrip("\x00")
        raw = self._stream(f"__substg1.0_{prop:04X}001E")
        if raw is not None:
            return raw.decode(self.codepage, errors="replace").rstrip("\x00")
        return ""

    def binary(self, prop: int) -> Optional[bytes]:
        return self._stream(f"__substg1.0_{prop:04X}0102")


def _codec(number: int) -> str:
    name = {65001: "utf-8", 20127: "ascii", 28591: "latin-1", 28605: "iso8859-15"}.get(number, f"cp{number}")
    try:
        "".encode(name)
    except LookupError:
        return "cp1252"
    return name


def _header(value: str) -> str:
    return re.sub(r"\s*[\r\n\x00]+\s*", " ", value).strip()


def _filetime(value: Optional[int]) -> str:
    if not value:
        return ""
    try:
        moment = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=value // 10)
        return format_datetime(moment)
    except OverflowError:
        return ""


def msg_to_mime(raw: bytes) -> str:
    """Outlook-Nachricht in eine lesbare E-Mail (RFC 822) umwandeln."""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(raw))
    except Exception as exc:  # noqa: BLE001
        raise UnreadableInput("Die Outlook-Nachricht ist beschädigt und nicht lesbar.") from exc
    try:
        if not ole.exists("__properties_version1.0"):
            raise UnreadableInput(
                "Diese Datei ist keine Outlook-Nachricht (z. B. ein altes Word- oder Excel-Dokument) "
                "und kann nicht sicher anonymisiert werden."
            )
        return _msg_to_mime(ole)
    except UnreadableInput:
        raise
    except Exception as exc:  # noqa: BLE001 -- unvollstaendige Container
        raise UnreadableInput(
            f"Die Outlook-Nachricht konnte nicht gelesen werden ({type(exc).__name__})."
        ) from exc
    finally:
        ole.close()


def _msg_to_mime(ole) -> str:
    msg = _MsgStorage(ole, [], 32)
    subtype, body = "plain", msg.text(0x1000)
    if not body.strip():
        html_raw = msg.binary(0x1013)
        if html_raw:
            codec = _codec(msg.fixed.get(0x3FDE, 0)) if msg.fixed.get(0x3FDE) else msg.codepage
            subtype, body = "html", html_raw.decode(codec, errors="replace")
        else:
            subtype, body = "html", msg.text(0x1013)
    if not body.strip():
        if msg.binary(0x1009):
            raise UnreadableInput(
                "Der Text dieser Outlook-Nachricht liegt nur im RTF-Format vor. Bitte in Outlook "
                "über „Speichern unter“ als „Nur Text“ speichern."
            )
        subtype, body = "plain", ""
    body = body.replace("\r\n", "\n").replace("\r", "\n")

    address = _header(msg.text(0x5D01) or msg.text(0x0C1F))
    if "@" not in address:  # interne Exchange-Adresse (/O=...)
        address = ""
    sender = _header(msg.text(0x0C1A)) or "unbekannt"
    headers = [("From", f"{sender} <{address}>" if address else sender)]
    for name, prop in (("To", 0x0E04), ("Cc", 0x0E03)):
        if _header(msg.text(prop)):
            headers.append((name, _header(msg.text(prop))))
    date = _filetime(msg.fixed.get(0x0039) or msg.fixed.get(0x0E06))
    if date:
        headers.append(("Date", date))
    headers.append(("Subject", _header(msg.text(0x0037)) or "(ohne Betreff)"))
    headers.append(("MIME-Version", "1.0"))

    text_part = (f'Content-Type: text/{subtype}; charset="utf-8"\nContent-Transfer-Encoding: 8bit', body)
    attachments = [_msg_attachment(ole, name, msg.codepage) for name in _attachment_names(ole)]
    top = "".join(f"{k}: {v}\n" for k, v in headers)
    if not attachments:
        return f"{top}{text_part[0]}\n\n{body}"

    parts = [text_part, *attachments]
    boundary = "py-seudo-teil"
    while any(boundary in content for _, content in parts):
        boundary += "-x"
    out = [f'{top}Content-Type: multipart/mixed; boundary="{boundary}"\n']
    for head, content in parts:
        out.append(f"--{boundary}\n{head}\n\n{content}\n")
    out.append(f"--{boundary}--\n")
    return "\n".join(out)


def _attachment_names(ole) -> List[str]:
    return sorted({p[0] for p in ole.listdir(streams=True, storages=True)
                   if p[0].lower().startswith("__attach_version1.0_")})


def _msg_attachment(ole, storage: str, codepage: str) -> Tuple[str, str]:
    att = _MsgStorage(ole, [storage], 8, codepage)
    data = att.binary(0x3701)
    if data is None:  # eingebettete Nachricht oder OLE-Objekt
        return ("Content-Type: application/vnd.ms-outlook\nContent-Transfer-Encoding: 8bit",
                "[eingebettete Nachricht]")
    name = _header(att.text(0x3707) or att.text(0x3704)).replace('"', "'")
    ctype = _header(att.text(0x370E)).lower()
    suffix = Path(name).suffix.lower()
    if data[:1024].lstrip().startswith(b"%PDF"):
        ctype = "application/pdf"
    elif suffix in (".txt", ".log", ".csv"):
        ctype = "text/plain"
    elif suffix in (".htm", ".html"):
        ctype = "text/html"
    if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", ctype) or ctype.startswith(("multipart/", "message/")):
        ctype = "application/octet-stream"
    head = f"Content-Type: {ctype}"
    if ctype.startswith("text/"):
        # Als lesbarer Text ablegen, damit Original und Ergebnis vergleichbar sind.
        if b"\x00" not in data:
            return (f'{head}; charset="utf-8"\nContent-Transfer-Encoding: 8bit\n'
                    f'Content-Disposition: attachment; filename="{name}"', decode_text(data))
        head = "Content-Type: application/octet-stream"
    if ctype != "application/pdf":
        # Bilder, Office-Dateien usw. entfernt die Anonymisierung ohnehin. Nur die
        # Groesse merken, statt Megabytes durch die Vorschau zu schieben.
        return (f'Content-Type: {head[14:]}; x-size="{len(data)}"\nContent-Transfer-Encoding: 8bit',
                "[Inhalt nicht übernommen]")
    encoded = base64.encodebytes(data).decode("ascii").rstrip("\n")
    return (f"{head}\nContent-Transfer-Encoding: base64\n"
            f'Content-Disposition: attachment; filename="{name}"', encoded)


# --------------------------------------------------------------------------
# Lesbarer Text einer E-Mail (Rueckuebersetzung, Zuordnung im Stapel)
# --------------------------------------------------------------------------


def readable_text(text: str) -> str:
    """Betreff und Textteile einer E-Mail als reiner Text; anderes unveraendert."""
    from py_seudo.email.anonymizer import EmailAnonymizer, decode_header_text
    from py_seudo.email.html_text import HtmlText, looks_like_html

    def plain(content: str, is_html: bool) -> str:
        return HtmlText(content).plain if is_html else content

    if not EmailAnonymizer("")._is_rfc822_email(text):
        return plain(text, looks_like_html(text))

    msg = email.message_from_string(text, policy=policy.compat32)
    leaves = [p for p in msg.walk() if not p.is_multipart()]
    out: List[str] = []
    if msg["subject"]:
        out.append(f"Betreff: {decode_header_text(msg['subject'])}\n")
    has_plain = any(p.get_content_type() == "text/plain" for p in leaves)
    for part in leaves:
        ctype = part.get_content_type()
        if ctype == "text/plain" or (ctype == "text/html" and not has_plain):
            out.append(plain(EmailAnonymizer._extract_message_text(part), ctype == "text/html"))
        elif is_pdf_part(part):
            try:
                out.append(f"[Text aus PDF-Anhang]\n{pdf_text(part.get_payload(decode=True) or b'')}")
            except UnreadableInput as exc:
                out.append(f"[PDF-Anhang nicht lesbar: {exc}]")
        elif ctype != "text/html":
            out.append(f"[Anhang nicht übernommen: {ctype}]")
    return "\n".join(out)
