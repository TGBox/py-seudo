"""Email parser and sanitizer for clearing sensitive headers, contacts, and text references."""
from __future__ import annotations

import email
from email import policy
from email.errors import HeaderParseError
from email.header import decode_header, make_header
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from py_seudo.email.html_text import HtmlText, looks_like_html
from py_seudo.email.names import NameDetector, NameHit, NameRole
from py_seudo.loaders import PDF_MARKER_RE, UnreadableInput, is_pdf_part, pdf_marker, pdf_text
from py_seudo.models import MappingEntry, ReplacementCategory, Suspicion
from py_seudo.patterns import (
    IBAN_PLACEHOLDER,
    IBAN_RE,
    KVNR_LOOSE_RE,
    compact,
    find_streets,
    find_variants,
)
from py_seudo.validators import generate_mirrored_kvnr


@dataclass(frozen=True)
class _Span:
    """Eine geplante Ersetzung an einer konkreten Textstelle."""

    start: int
    end: int
    original: str
    replacement: str
    category: ReplacementCategory
    description: str
    #: Hoehere Prioritaet gewinnt bei Ueberschneidung.
    priority: int
    error_mirrored: bool = False
    diagnostic_note: str = ""
    variant_of: str = ""


# Prioritaeten: was aus der ESOL-Datei bekannt ist, schlaegt jede Heuristik.
_PRIO_MAPPING = 40
_PRIO_VARIANT = 35
_PRIO_NAME = 30
_PRIO_EMAIL = 20
_PRIO_IBAN = 18
_PRIO_KVNR = 16
_PRIO_IK = 15
_PRIO_BIRTHDATE = 12
_PRIO_STREET = 11
_PRIO_PHONE = 10

# Geburtsdatum nur mit Kontext -- ein nacktes Datum ist meist Rechnungs- oder
# Leistungsdatum und gehoert zu den Diagnosedaten.
_BIRTHDATE_RE = re.compile(
    r"(?:\bgeb\.?|\bgeboren(?:\s+am)?|\bGeburtsdatum|\bGeb\.-?Dat(?:um|\.)?)\s*:?\s*"
    r"(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})",
    re.IGNORECASE,
)

_ROLE_CATEGORY = {
    NameRole.PATIENT: ReplacementCategory.PATIENT_NAME,
    NameRole.DOCTOR: ReplacementCategory.DOCTOR_NAME,
    NameRole.CONTACT: ReplacementCategory.CONTACT_PERSON,
}

_FEMALE_FIRST_NAMES_SET = frozenset({
    "anna", "andrea", "anja", "angelika", "barbara", "birgit", "brigitte",
    "christa", "christina", "christine", "claudia", "daniela", "elke", "emma",
    "erika", "hannah", "heike", "helga", "ingrid", "julia", "karin",
    "katharina", "kerstin", "laura", "lea", "lena", "lisa", "maria", "marion",
    "martina", "melanie", "mia", "monika", "nicole", "petra", "renate",
    "sabine", "sarah", "silke", "simone", "sophie", "stefanie", "steffi",
    "susanne", "tanja", "ulla", "ursula", "ute"
})

_MALE_FIRST_NAMES_SET = frozenset({
    "alexander", "andreas", "bernd", "carsten", "christian", "daniel", "david",
    "dieter", "dirk", "felix", "florian", "frank", "hans", "holger", "jan",
    "jens", "joerg", "johannes", "jonas", "juergen", "jürgen", "karsten",
    "klaus", "leon", "lukas", "manfred", "markus", "martin", "matthias",
    "maximilian", "michael", "oliver", "paul", "peter", "philipp", "ralf",
    "ralph", "sebastian", "stefan", "stephan", "sven", "thomas", "thorsten",
    "tim", "tobias", "torsten", "ulrich", "uwe", "wolfgang"
})

_PREFERRED_SURNAMES: Dict[str, str] = {
    "müller": "Schmidt",
    "mueller": "Schmidt",
    "sonnenschein": "Winkler",
    "ulrichs": "Schuhmann",
    "meier": "Schmidt",
}

_PREFERRED_FIRST_NAMES: Dict[str, str] = {
    "simone": "Ulla",
}

_FEMALE_FIRST_NAMES_POOL: Sequence[str] = (
    "Ulla", "Sabine", "Claudia", "Susanne", "Petra", "Andrea", "Monika",
    "Birgit", "Renate", "Erika", "Brigitte", "Christa", "Elke", "Julia",
    "Maria", "Stefanie", "Melanie", "Christina", "Katharina", "Nicole"
)

_MALE_FIRST_NAMES_POOL: Sequence[str] = (
    "Michael", "Thomas", "Stefan", "Andreas", "Christian", "Peter",
    "Klaus", "Wolfgang", "Hans", "Jürgen", "Dieter", "Manfred",
    "Uwe", "Frank", "Bernd", "Markus", "Martin", "Jan", "Daniel"
)

_SURNAMES_POOL: Sequence[str] = (
    "Schmidt", "Winkler", "Schuhmann", "Weber", "Fischer", "Schneider",
    "Bauer", "Hoffmann", "Wagner", "Becker", "Schulz", "Koch", "Richter",
    "Klein", "Wolf", "Schröder", "Neumann", "Schwarz", "Zimmermann", "Braun",
    "Krüger", "Hartmann", "Lange", "Schmitt", "Werner", "Krause", "Lehmann",
    "Huber", "Herrmann", "Köhler"
)


def decode_header_text(value: object) -> str:
    """``=?utf-8?B?...?=`` lesbar machen, damit Namen darin erkannt werden."""
    text = str(value)
    if "=?" in text:
        try:
            text = str(make_header(decode_header(text)))
        except (HeaderParseError, LookupError, UnicodeError, ValueError):
            # Nicht lesbar heisst nicht pruefbar -- dann lieber ohne Betreff.
            return "[py-seudo: Betreff nicht lesbar, entfernt]"
    return re.sub(r"\s*[\r\n]+\s*", " ", text)


class EmailAnonymizer:
    """Sanitizes email headers, contact signatures, and harmonizes body text

    with the pseudonyms established during ESOL anonymization.

    Namen, die nur in der E-Mail vorkommen und daher aus der ESOL-Datei nicht
    bekannt sind, werden ueber ihren Kontext erkannt (siehe
    :mod:`py_seudo.email.names`). Was dabei unklar bleibt, landet in
    :attr:`suspicions` und wird dem Anwender gemeldet.
    """

    PHONE_REGEX = re.compile(
        r"(?:(?:(?:\+|00)49\s*[\d\s\/\(\)-]{7,})|(?:\b0[1-9][\d\s\/\(\)-]{6,}\b))"
    )
    # Steht eine dieser Bezeichnungen kurz vor der Ziffernkette, ist es eine
    # Kennnummer (IK, Belegnummer ...) und keine Telefonnummer. Die Diagnosedaten
    # bleiben dann erhalten; Personenbezug faengt die Abschlusspruefung ab.
    _NUMBER_CONTEXT = re.compile(
        r"(?:\bIK|Institutionskennzeichen|Beleg|Rechnung|Verordnung|Rezept|KVNR|"
        r"Versichertennummer|LANR|BSNR|Arztnummer|Betriebsst|Datei|Nr\.?|Nummer|Position)"
        r"[^\n]{0,25}$",
        re.IGNORECASE,
    )
    _PHONE_CONTEXT = re.compile(
        r"(?:\bTel(?:efon)?|\bFax|Telefax|Mobil|Handy|Durchwahl|Phone|\b[TFM]\s*:)[^\n]{0,12}$",
        re.IGNORECASE,
    )

    # Header, die eine anonymisierte E-Mail behalten darf. Alles andere
    # (Return-Path, Reply-To, Delivered-To, X-*, References ...) wird entfernt.
    HEADER_ALLOWLIST = frozenset({
        "from", "to", "cc", "date", "subject",
        "mime-version", "content-type", "content-transfer-encoding",
    })
    PART_HEADER_ALLOWLIST = frozenset({"content-type", "content-transfer-encoding"})
    EMAIL_REGEX = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
    KVNR_REGEX = KVNR_LOOSE_RE
    IK_REGEX = re.compile(r"\b\d{9}\b")

    # Domains, die von py-seudo selbst erzeugt werden und daher nicht erneut
    # ersetzt werden duerfen. RFC 2606 / RFC 6761 reservieren .invalid und .example
    # ausdruecklich fuer solche Zwecke.
    PLACEHOLDER_DOMAINS = frozenset({"beispiel.invalid", "kasse.invalid", "example.com"})
    PLACEHOLDER_TLDS = (".invalid", ".example", ".test", ".localhost")

    def __init__(
        self,
        raw_email: str,
        shared_mappings: Optional[Dict[str, MappingEntry]] = None,
        practice_iks: Optional[List[str]] = None,
        kassen_iks: Optional[List[str]] = None,
    ):
        # NFC: "ü" aus Mac-Mailprogrammen kommt oft als u + Trema an.
        self.raw_email = unicodedata.normalize("NFC", raw_email)
        self.shared_mappings = dict(shared_mappings) if shared_mappings else {}
        self.practice_iks = set(practice_iks or [])
        self.kassen_iks = set(kassen_iks or [])
        self.email_mappings: List[MappingEntry] = []
        self.suspicions: List[Suspicion] = []
        self._kvnr_pseudos: Dict[str, Tuple[str, bool, str]] = {}

        # Personen, die erst in der E-Mail auftauchen.
        self._person_index: Dict[Tuple[NameRole, str], int] = {}
        self._person_gender: Dict[Tuple[NameRole, str], str] = {}
        self._person_data: Dict[Tuple[NameRole, str], Dict[str, Any]] = {}
        self._used_surnames: Set[str] = set()
        self._used_female_first: Set[str] = set()
        self._used_male_first: Set[str] = set()
        self._surname_pool_idx = 0
        self._female_first_pool_idx = 0
        self._male_first_pool_idx = 0
        self._person_counter = self._highest_used_index()
        self._load_known_contacts()

    # ------------------------------------------------------------------
    # Einstieg
    # ------------------------------------------------------------------

    def anonymize(self) -> Tuple[str, List[MappingEntry]]:
        """Anonymize the email (either RFC 822 .eml format or plain text)."""
        if not self.raw_email.strip():
            return "", []

        if self._is_rfc822_email(self.raw_email):
            return self._anonymize_rfc822()
        return self._anonymize_plain_text()

    def _is_rfc822_email(self, text: str) -> bool:
        """Determines whether input is an RFC 822 email file with leading headers."""
        if not text.strip():
            return False
        lines = text.splitlines()
        header_lines: List[str] = []
        for line in lines:
            if not line.strip():
                break
            header_lines.append(line)

        if not header_lines:
            return False

        header_field_pattern = re.compile(r"^[A-Za-z0-9_-]+:\s*")
        header_keys = {"from:", "to:", "subject:", "date:", "message-id:", "content-type:", "received:", "cc:", "bcc:"}
        found_headers = 0

        for line in header_lines:
            if line.startswith(" ") or line.startswith("\t"):
                # Continuation line
                continue
            if not header_field_pattern.match(line):
                return False
            line_lower = line.lower().strip()
            for h in header_keys:
                if line_lower.startswith(h):
                    found_headers += 1
                    break

        return found_headers >= 2

    def _anonymize_rfc822(self) -> Tuple[str, List[MappingEntry]]:
        """Parse, sanitize headers, and replace text in RFC 822 email."""
        msg = email.message_from_string(self.raw_email, policy=policy.compat32)

        # Sanitize headers
        if "from" in msg:
            orig_from = msg["from"]
            msg.replace_header("from", "Abrechnungsstelle <abrechnung@kasse.invalid>")
            self._record_mapping(
                orig_from,
                "Abrechnungsstelle <abrechnung@kasse.invalid>",
                ReplacementCategory.CONTACT_INFO,
                "E-Mail Header: Von",
            )

        if "to" in msg:
            orig_to = msg["to"]
            msg.replace_header("to", "Praxisleitung <praxis@beispiel.invalid>")
            self._record_mapping(
                orig_to,
                "Praxisleitung <praxis@beispiel.invalid>",
                ReplacementCategory.CONTACT_INFO,
                "E-Mail Header: An",
            )

        if "cc" in msg:
            msg.replace_header("cc", "anonymisiert@beispiel.invalid")

        # Allowlist statt Denylist: Unbekannte Header koennen jederzeit Namen
        # oder Adressen tragen (Reply-To, Return-Path, X-Sender-Name ...).
        for h in {k.lower() for k in msg.keys()} - self.HEADER_ALLOWLIST:
            del msg[h]
        if msg.get_content_maintype() != "multipart":
            self._strip_content_type_params(msg)

        sanitized_subj: Optional[str] = None
        if "subject" in msg:
            orig_subj = decode_header_text(msg["subject"])
            sanitized_subj = self._apply_replacements(orig_subj, section="Betreff")
            msg.replace_header("subject", self._SUBJECT_MARK)

        # Process payload
        if msg.is_multipart():
            for idx, part in enumerate(msg.walk(), start=1):
                if part is msg:
                    continue
                self._sanitize_part(part, idx)
        else:
            self._sanitize_part(msg, 0, top_level=True)

        text = msg.as_string()
        if sanitized_subj is not None:
            # Lesbar statt kodiert: Sonst koennte weder die Abschlusspruefung noch
            # der Anwender einen uebrig gebliebenen Namen im Betreff sehen.
            text = text.replace(self._SUBJECT_MARK, sanitized_subj, 1)
        return text, self.email_mappings

    # ------------------------------------------------------------------
    # MIME-Teile
    # ------------------------------------------------------------------

    _SUBJECT_MARK = "py-seudo-betreff-0f3a"
    _TEXT_TYPES = ("text/plain", "text/html")

    @staticmethod
    def _strip_content_type_params(part: email.message.Message) -> None:
        """name=/filename=-Parameter entfernen -- sie tragen oft Patientennamen."""
        for param in ("name", "filename"):
            if part.get_param(param, header="content-type") is not None:
                part.del_param(param, header="content-type")

    def _replace_with_placeholder(self, part: email.message.Message, note: str) -> None:
        """Teil vollstaendig durch einen sichtbaren Text-Platzhalter ersetzen."""
        for h in list(part.keys()):
            del part[h]
        part["Content-Type"] = 'text/plain; charset="utf-8"'
        part["Content-Transfer-Encoding"] = "8bit"
        part.set_payload(f"[{note}]\n")

    @staticmethod
    def _payload_size(part: email.message.Message) -> str:
        raw = part.get_payload(decode=True)
        noted = str(part.get_param("x-size") or "")
        size = int(noted) if noted.isdigit() else len(raw) if isinstance(raw, (bytes, bytearray)) else len(str(part.get_payload()))
        return f"{size / 1024:.0f} KB" if size >= 1024 else f"{size} Byte"

    def _pdf_to_text(self, part: email.message.Message, idx: int) -> None:
        """PDF-Anhang (Fehlerprotokoll) in einen Textanhang umwandeln.

        Ohne lesbaren Text (Scan, Passwort, defekt) bleibt die PDF ein Anhang
        wie jeder andere und wird durch einen Platzhalter ersetzt.
        """
        if not is_pdf_part(part):
            return
        try:
            text = pdf_text(part.get_payload(decode=True) or b"")
        except UnreadableInput:
            return
        for h in list(part.keys()):
            del part[h]
        part["Content-Type"] = 'text/plain; charset="utf-8"'
        part["Content-Transfer-Encoding"] = "8bit"
        part["Content-Disposition"] = "attachment"
        part.set_payload(f"{pdf_marker(idx)}\n{text}\n")

    def _sanitize_part(
        self, part: email.message.Message, idx: int, top_level: bool = False
    ) -> None:
        """Einen MIME-Teil anonymisieren -- oder entfernen, wenn das nicht sicher geht.

        * Container (multipart/*): nur unkritische Header behalten.
        * Text (text/plain, text/html), auch als Anhang: durch die Ersetzung.
        * PDF mit lesbarem Text: als Textanhang, immer zur Pruefung gemeldet.
        * Alles andere (Bilder, Scans, angehaengte E-Mails ...): durch einen
          Platzhalter ersetzt. Der Inhalt laesst sich nicht pruefen.
        * Schlaegt die Ersetzung fehl, wird der Teil entfernt statt im
          Klartext stehen zu bleiben, und als Verdachtsfall gemeldet.
        """
        self._pdf_to_text(part, idx)
        ctype = part.get_content_type()
        label = "Nachrichtentext" if top_level else f"Teil {idx}"

        if not top_level:
            for h in {k.lower() for k in part.keys()} - self.PART_HEADER_ALLOWLIST - {"content-disposition"}:
                del part[h]

        if part.get_content_maintype() == "multipart":
            if "content-disposition" in part:
                del part["content-disposition"]
            return

        is_attachment = "attachment" in str(part.get("content-disposition", "")).lower()

        if ctype not in self._TEXT_TYPES:
            note = f"py-seudo: Anhang entfernt ({ctype}, {self._payload_size(part)})"
            self._replace_with_placeholder(part, note)
            self._record_mapping(
                f"[Anhang {idx}: {ctype}]", note, ReplacementCategory.OTHER, "Anhang entfernt"
            )
            return

        try:
            text = self._extract_message_text(part)
            if ctype == "text/html":
                sanitized = self._apply_html(text, section=label)
            else:
                sanitized = self._apply_replacements(text, section=label)
        except Exception as exc:  # noqa: BLE001 -- jeder Fehler fuehrt zum Entfernen
            note = f"py-seudo: {label} entfernt, konnte nicht sicher verarbeitet werden ({type(exc).__name__})"
            self._replace_with_placeholder(part, note)
            self._add_suspicion(
                Suspicion(text=note, line=0, reason="Textteil nicht verarbeitbar – entfernt"),
                label,
            )
            return

        if "content-disposition" in part:
            del part["content-disposition"]
        if is_attachment:
            # Text-Anhaenge (z. B. Abweisungsprotokolle) bleiben als Anhang
            # erhalten, aber mit neutralem Dateinamen.
            ext = ".html" if ctype == "text/html" else ".txt"
            part["Content-Disposition"] = f'attachment; filename="anhang_{idx}{ext}"'
        self._strip_content_type_params(part)
        part.set_payload(sanitized)
        if "content-transfer-encoding" in part:
            del part["content-transfer-encoding"]
        part["Content-Transfer-Encoding"] = "8bit"
        part.set_param("charset", "utf-8")

    @staticmethod
    def _extract_message_text(part: email.message.Message) -> str:
        """Safely extract decoded text without corrupting German special characters."""
        cte = str(part.get("content-transfer-encoding", "")).strip().lower()
        charset = part.get_content_charset() or "utf-8"

        if cte in ("quoted-printable", "base64"):
            try:
                payload_bytes = part.get_payload(decode=True)
                if isinstance(payload_bytes, bytes):
                    for enc in (charset, "utf-8", "latin-1", "cp1252"):
                        try:
                            return payload_bytes.decode(enc)
                        except (UnicodeDecodeError, LookupError):
                            continue
                    return payload_bytes.decode("utf-8", errors="replace")
            except Exception:
                pass

        raw_payload = part.get_payload()
        if isinstance(raw_payload, str):
            return raw_payload
        if isinstance(raw_payload, bytes):
            for enc in (charset, "utf-8", "latin-1", "cp1252"):
                try:
                    return raw_payload.decode(enc)
                except (UnicodeDecodeError, LookupError):
                    continue
            return raw_payload.decode("utf-8", errors="replace")
        return ""

    def _anonymize_plain_text(self) -> Tuple[str, List[MappingEntry]]:
        """Sanitize plain text email content."""
        if looks_like_html(self.raw_email):
            sanitized = self._apply_html(self.raw_email, section="Text")
        else:
            sanitized = self._apply_replacements(self.raw_email, section="Text")
        return sanitized, self.email_mappings

    # ------------------------------------------------------------------
    # Ersetzung: ein Durchlauf ueber ueberschneidungsfreie Bereiche
    # ------------------------------------------------------------------

    def _apply_html(self, source: str, section: str = "") -> str:
        """Wie :meth:`_apply_replacements`, aber auf dem sichtbaren Text von HTML."""
        doc = HtmlText(unicodedata.normalize("NFC", source))
        spans = self._plan_replacements(doc.plain, section)
        return doc.rebuild([(s.start, s.end, s.replacement) for s in spans])

    def _apply_replacements(self, text: str, section: str = "") -> str:
        if not text:
            return text
        text = unicodedata.normalize("NFC", text)
        return self._rebuild(text, self._plan_replacements(text, section))

    def _plan_replacements(self, text: str, section: str = "") -> List[_Span]:
        """Alle Ersetzungen in EINEM Durchlauf.

        Frueher lief pro Mapping ein eigenes ``re.sub`` ueber den bereits
        veraenderten Text. Dabei konnte ein eingesetztes Pseudonym von einer
        spaeteren Regel erneut getroffen werden -- ESOL-Datei und E-Mail
        widersprachen sich dann. Hier werden erst alle Fundstellen auf dem
        Originaltext gesammelt, Ueberschneidungen aufgeloest und dann genau
        einmal ersetzt.
        """
        mapping_spans = self._mapping_spans(text)
        email_spans = self._email_spans(text)

        protected = [(s.start, s.end) for s in mapping_spans + email_spans]
        for entry in self.shared_mappings.values():
            if entry.pseudonym and len(entry.pseudonym) >= 2 and entry.pseudonym in text:
                for m in re.finditer(rf"\b{re.escape(entry.pseudonym)}\b", text):
                    protected.append((m.start(), m.end()))

        detector = NameDetector(protected)
        name_spans = self._name_spans(text, detector)

        spans = mapping_spans + email_spans + name_spans
        spans += self._ik_spans(text)
        spans += self._kvnr_spans(text)
        spans += self._birthdate_spans(text)
        spans += self._iban_spans(text)
        spans += self._street_spans(text)
        spans += self._phone_spans(text)

        accepted = self._resolve_overlaps(spans)

        for span in accepted:
            self._record_mapping(
                span.original,
                span.replacement,
                span.category,
                span.description,
                error_mirrored=span.error_mirrored,
                diagnostic_note=span.diagnostic_note,
                variant_of=span.variant_of,
            )

        for marker in PDF_MARKER_RE.finditer(text):
            # Tabellen und Formulare verlieren in der PDF ihren Zusammenhang; Namen
            # ohne Anrede sind dann nicht sicher erkennbar.
            self._add_suspicion(
                Suspicion(marker.group(0), text.count("\n", 0, marker.start()) + 1,
                          "Text aus einer PDF – bitte vollständig auf Namen prüfen"),
                section,
            )

        for suspicion in detector.suspicions(text, [(s.start, s.end) for s in accepted]):
            self._add_suspicion(suspicion, section)

        return accepted

    @staticmethod
    def _resolve_overlaps(spans: Sequence[_Span]) -> List[_Span]:
        """Hoechste Prioritaet gewinnt, bei Gleichstand der laengere Bereich."""
        ordered = sorted(spans, key=lambda s: (-s.priority, -(s.end - s.start), s.start))
        kept: List[_Span] = []
        for span in ordered:
            if span.start >= span.end:
                continue
            if any(span.start < k.end and span.end > k.start for k in kept):
                continue
            kept.append(span)
        return sorted(kept, key=lambda s: s.start)

    @staticmethod
    def _rebuild(text: str, spans: Sequence[_Span]) -> str:
        out: List[str] = []
        cursor = 0
        for span in spans:
            out.append(text[cursor : span.start])
            out.append(span.replacement)
            cursor = span.end
        out.append(text[cursor:])
        return "".join(out)

    # ------------------------------------------------------------------
    # Quellen fuer Ersetzungen
    # ------------------------------------------------------------------

    def _mapping_spans(self, text: str) -> List[_Span]:
        """Fundstellen der aus der ESOL-Datei bekannten Werte."""
        spans: List[_Span] = []
        # Laengste zuerst, damit "Max Mustermann" vor "Mustermann" greift
        for orig_key, entry in sorted(
            self.shared_mappings.items(), key=lambda item: len(item[0]), reverse=True
        ):
            if not orig_key or len(orig_key) < 2:
                continue
            if orig_key == entry.pseudonym:
                # Pseudonym gleicht dem Original -- eine Ersetzung waere ein No-Op
                continue

            pattern = rf"\b{re.escape(orig_key)}\b" if re.match(r"^\w+$", orig_key) else re.escape(orig_key)
            for m in re.finditer(pattern, text) if orig_key in text else ():
                spans.append(
                    _Span(
                        start=m.start(),
                        end=m.end(),
                        original=orig_key,
                        replacement=entry.pseudonym,
                        category=entry.category,
                        description=f"E-Mail Ersetzung: {entry.description or orig_key}",
                        priority=_PRIO_MAPPING,
                        error_mirrored=entry.error_mirrored,
                        diagnostic_note=entry.diagnostic_note,
                    )
                )
            for start, end in find_variants(text, entry):
                found = text[start:end]
                if not (found[:1].isupper() or found[:1].isdigit()):
                    continue  # "kurz" muss kein Name sein -- meldet die Abschlusspruefung
                spans.append(
                    _Span(
                        start=start,
                        end=end,
                        original=found,
                        replacement=entry.pseudonym,
                        category=entry.category,
                        description=f"Andere Schreibweise von: {orig_key}",
                        priority=_PRIO_VARIANT if found != orig_key else _PRIO_MAPPING,
                        variant_of=orig_key if found != orig_key else "",
                    )
                )
        return spans

    def _iban_spans(self, text: str) -> List[_Span]:
        return [
            _Span(m.start(), m.end(), m.group(0), IBAN_PLACEHOLDER,
                  ReplacementCategory.OTHER, "IBAN", _PRIO_IBAN)
            for m in IBAN_RE.finditer(text)
            if compact(m.group(0)) != IBAN_PLACEHOLDER
        ]

    def _street_spans(self, text: str) -> List[_Span]:
        return [
            _Span(start, end, text[start:end], "Musterstrasse 42",
                  ReplacementCategory.ADDRESS, "Straße im Text", _PRIO_STREET)
            for start, end in find_streets(text)
        ]

    def _name_spans(self, text: str, detector: NameDetector) -> List[_Span]:
        """Personennamen, die nur in der E-Mail vorkommen."""
        hits = detector.find(text)
        if not hits:
            return []

        # Erst Personen registrieren und Pseudonyme zuweisen -- damit dieselbe Person
        # in Anrede und Signatur denselben Nachnamen und konsistente Daten erhaelt.
        for hit in hits:
            self._ensure_person_registered(hit)

        spans = []
        for hit in hits:
            spans.append(
                _Span(
                    start=hit.start,
                    end=hit.end,
                    original=hit.text,
                    replacement=self._pseudonym_for(hit),
                    category=_ROLE_CATEGORY[hit.role],
                    description=f"Name aus der E-Mail ({hit.trigger})",
                    priority=_PRIO_NAME,
                )
            )
        return spans

    def _email_spans(self, text: str) -> List[_Span]:
        spans = []
        for m in self.EMAIL_REGEX.finditer(text):
            address = m.group(0)
            if self._is_placeholder_address(address):
                continue
            spans.append(
                _Span(
                    start=m.start(),
                    end=m.end(),
                    original=address,
                    replacement="kontakt@beispiel.invalid",
                    category=ReplacementCategory.CONTACT_INFO,
                    description="E-Mail-Adresse",
                    priority=_PRIO_EMAIL,
                )
            )
        return spans

    def _phone_spans(self, text: str) -> List[_Span]:
        spans = []
        for m in self.PHONE_REGEX.finditer(text):
            raw = m.group(0)
            stripped = raw.strip()
            if re.fullmatch(r"\d{9}", stripped) or re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", stripped):
                continue
            before = text[max(0, m.start() - 40) : m.start()]
            international = stripped.startswith(("+", "00"))
            if (
                not international
                and not self._PHONE_CONTEXT.search(before)
                and self._NUMBER_CONTEXT.search(before)
            ):
                continue  # Kennnummer (IK, Beleg ...), keine Telefonnummer
            # Nur den getrimmten Teil ersetzen, damit umgebender Whitespace bleibt
            offset = m.start() + (len(raw) - len(raw.lstrip()))
            spans.append(
                _Span(
                    start=offset,
                    end=offset + len(stripped),
                    original=stripped,
                    replacement="+49 000 0000000",
                    category=ReplacementCategory.CONTACT_INFO,
                    description="Telefon-/Faxnummer",
                    priority=_PRIO_PHONE,
                )
            )
        return spans

    def _kvnr_spans(self, text: str) -> List[_Span]:
        """Versichertennummern, die nicht aus der ESOL-Datei bekannt sind."""
        spans = []
        for m in self.KVNR_REGEX.finditer(text):
            raw = m.group(0)
            kvnr = compact(raw)
            if kvnr in self._own_pseudonyms():
                continue
            entry = self.shared_mappings.get(kvnr) or next(
                (e for e in self.email_mappings if e.original == kvnr), None
            )
            if entry:
                pseudo, mirrored, note = entry.pseudonym, entry.error_mirrored, entry.diagnostic_note
            elif kvnr in self._kvnr_pseudos:
                pseudo, mirrored, note = self._kvnr_pseudos[kvnr]
            else:
                pseudo, mirrored, note = generate_mirrored_kvnr(kvnr, self._next_kvnr_counter())
                self._kvnr_pseudos[kvnr] = (pseudo, mirrored, note)
            spans.append(
                _Span(
                    start=m.start(),
                    end=m.end(),
                    original=raw,
                    replacement=pseudo,
                    category=ReplacementCategory.KVNR,
                    description="Versichertennummer im Text",
                    variant_of=kvnr if raw != kvnr else "",
                    priority=_PRIO_KVNR,
                    error_mirrored=mirrored,
                    diagnostic_note=note,
                )
            )
        return spans

    def _next_kvnr_counter(self) -> int:
        """Naechste freie Nummer oberhalb aller schon vergebenen KVNR-Pseudonyme."""
        highest = 0
        for pseudo in list(self._own_pseudonyms()) + [v[0] for v in self._kvnr_pseudos.values()]:
            if re.fullmatch(r"[A-Z]\d{9}", pseudo):
                highest = max(highest, int(pseudo[1:9]) + 1)
        return highest + 1

    def _own_pseudonyms(self) -> Set[str]:
        return {e.pseudonym for e in self.shared_mappings.values()} | {
            e.pseudonym for e in self.email_mappings
        }

    def _birthdate_spans(self, text: str) -> List[_Span]:
        """Geburtsdaten mit Kontext: Jahr bleibt, Tag/Monat werden 15.06."""
        spans = []
        for m in _BIRTHDATE_RE.finditer(text):
            original = text[m.start(1) : m.end(3)]
            pseudo = f"15.06.{m.group(3)}"
            if original == pseudo:
                continue
            spans.append(
                _Span(
                    start=m.start(1),
                    end=m.end(3),
                    original=original,
                    replacement=pseudo,
                    category=ReplacementCategory.BIRTHDATE,
                    description="Geburtsdatum im Text",
                    priority=_PRIO_BIRTHDATE,
                )
            )
        return spans

    def _ik_spans(self, text: str) -> List[_Span]:
        """Praxis-IKs, die im Text stehen, aber kein eigenes Mapping haben."""
        spans = []
        for p_ik in self.practice_iks:
            entry = self.shared_mappings.get(p_ik)
            pseudo = entry.pseudonym if entry else "999000001"
            # Auch gruppiert geschrieben: "12 34 56 789"
            spaced = r"[ \u00a0]?".join(re.escape(ch) for ch in p_ik)
            for m in re.finditer(rf"\b{spaced}\b", text):
                spans.append(
                    _Span(
                        start=m.start(),
                        end=m.end(),
                        original=m.group(0),
                        replacement=pseudo,
                        category=ReplacementCategory.PRACTICE_IK,
                        description="Praxis-IK im Text",
                        variant_of=p_ik if m.group(0) != p_ik else "",
                        priority=_PRIO_IK,
                    )
                )
        return spans

    # ------------------------------------------------------------------
    # Pseudonyme fuer Namen aus der E-Mail
    # ------------------------------------------------------------------

    @staticmethod
    def _surname_key(name: str) -> str:
        tokens = [t for t in re.split(r"\s+", name.strip()) if t]
        return tokens[-1].rstrip(".").casefold() if tokens else name.casefold()

    def _highest_used_index(self) -> int:
        """Hoechste bereits von der ESOL-Seite vergebene Nummer.

        Die E-Mail-Seite zaehlt darueber weiter, damit ``Mustermann_2`` aus der
        ESOL-Datei und ein neuer Name in der E-Mail nicht dieselbe Nummer
        bekommen und so zwei Personen zu einer verschmelzen.
        """
        highest = 0
        for entry in self.shared_mappings.values():
            for match in re.finditer(r"_(\d+)\b", entry.pseudonym):
                highest = max(highest, int(match.group(1)))
        return highest

    def _load_known_contacts(self) -> None:
        """Kontaktpersonen aus frueheren E-Mails des Falls: gleicher Name, gleicher Ersatz."""
        for orig, entry in self.shared_mappings.items():
            if entry.category != ReplacementCategory.CONTACT_PERSON:
                continue
            tokens = entry.pseudonym.split()
            if not tokens:
                continue
            surname = tokens[-1]
            self._used_surnames.add(surname)
            first = tokens[0] if len(tokens) > 1 and tokens[0][:1].isupper() else ""
            gender = "f" if first in _FEMALE_FIRST_NAMES_POOL else "m"
            if first:
                (self._used_female_first if gender == "f" else self._used_male_first).add(first)
            key = (NameRole.CONTACT, self._surname_key(orig))
            if first or key not in self._person_data:
                self._person_data[key] = {
                    "gender": gender, "salutation_known": bool(first),
                    "first_name": first or (_FEMALE_FIRST_NAMES_POOL if gender == "f" else _MALE_FIRST_NAMES_POOL)[-1],
                    "surname": surname, "idx": 0,
                }

    def _claim_index(self, hit: NameHit) -> int:
        """Nummer aus einem bestehenden ESOL-Mapping uebernehmen, sonst neue vergeben."""
        surname = self._surname_key(hit.text)
        for orig, entry in self.shared_mappings.items():
            if self._surname_key(orig) == surname:
                match = re.search(r"_(\d+)\b", entry.pseudonym)
                if match:
                    return int(match.group(1))
        self._person_counter += 1
        return self._person_counter

    def _ensure_person_registered(self, hit: NameHit) -> None:
        tokens = [t for t in re.split(r"\s+", hit.text.strip()) if t]
        raw_surname = self._surname_key(hit.text)
        key = (hit.role, raw_surname)

        if key in self._person_data:
            if hit.salutation and not self._person_data[key].get("salutation_known"):
                self._person_data[key]["gender"] = hit.salutation
                self._person_data[key]["salutation_known"] = True
                self._person_gender[key] = hit.salutation
            return

        gender = hit.salutation
        salutation_known = bool(gender)
        if not gender and len(tokens) >= 2:
            first_lower = tokens[0].lower()
            if first_lower in _FEMALE_FIRST_NAMES_SET:
                gender = "f"
            elif first_lower in _MALE_FIRST_NAMES_SET:
                gender = "m"
        if not gender:
            gender = "m"

        idx = self._claim_index(hit)
        self._person_index[key] = idx
        self._person_gender[key] = gender

        # Preferred or pool surname
        if raw_surname in _PREFERRED_SURNAMES and _PREFERRED_SURNAMES[raw_surname] not in self._used_surnames:
            surname = _PREFERRED_SURNAMES[raw_surname]
        else:
            surname = ""
            while self._surname_pool_idx < len(_SURNAMES_POOL):
                cand = _SURNAMES_POOL[self._surname_pool_idx]
                self._surname_pool_idx += 1
                if cand not in self._used_surnames and cand.casefold() != raw_surname:
                    surname = cand
                    break
            if not surname:
                surname = f"Muster_{idx}"

        self._used_surnames.add(surname)

        # Preferred or pool first name
        first_lower = tokens[0].lower() if len(tokens) >= 2 else ""
        if first_lower in _PREFERRED_FIRST_NAMES:
            first_name = _PREFERRED_FIRST_NAMES[first_lower]
        elif gender == "f":
            first_name = ""
            while self._female_first_pool_idx < len(_FEMALE_FIRST_NAMES_POOL):
                cand = _FEMALE_FIRST_NAMES_POOL[self._female_first_pool_idx]
                self._female_first_pool_idx += 1
                if cand not in self._used_female_first:
                    first_name = cand
                    break
            if not first_name:
                first_name = _FEMALE_FIRST_NAMES_POOL[idx % len(_FEMALE_FIRST_NAMES_POOL)]
            self._used_female_first.add(first_name)
        else:
            first_name = ""
            while self._male_first_pool_idx < len(_MALE_FIRST_NAMES_POOL):
                cand = _MALE_FIRST_NAMES_POOL[self._male_first_pool_idx]
                self._male_first_pool_idx += 1
                if cand not in self._used_male_first:
                    first_name = cand
                    break
            if not first_name:
                first_name = _MALE_FIRST_NAMES_POOL[idx % len(_MALE_FIRST_NAMES_POOL)]
            self._used_male_first.add(first_name)

        self._person_data[key] = {
            "gender": gender,
            "salutation_known": salutation_known,
            "first_name": first_name,
            "surname": surname,
            "idx": idx,
        }

    def _pseudonym_for(self, hit: NameHit) -> str:
        self._ensure_person_registered(hit)
        key = (hit.role, self._surname_key(hit.text))
        person = self._person_data[key]
        idx = person["idx"]
        tokens = [t for t in re.split(r"\s+", hit.text.strip()) if t]

        if hit.role is NameRole.PATIENT:
            if len(tokens) >= 2:
                return f"Max_{idx} Mustermann_{idx}"
            return f"Mustermann_{idx}"

        if hit.role is NameRole.DOCTOR:
            return f"Musterarzt_{idx}"

        # Contact person: generate natural name in the exact same style as original
        fake_surname = person["surname"]
        fake_first = person["first_name"]

        # Check for particle (e.g. "von Kettenburg")
        if len(tokens) >= 2 and tokens[0].lower() in ("von", "vom", "van", "zu", "zur", "de", "del", "di"):
            particle = tokens[0]
            return f"{particle} {fake_surname}"

        # Check for hyphenated surname without first name (e.g. "Meier-Schulz")
        if "-" in self._surname_key(hit.text) and len(tokens) == 1:
            second_cand = "Bauer" if fake_surname != "Bauer" else "Weber"
            return f"{fake_surname}-{second_cand}"

        if len(tokens) == 1:
            # Just surname: "Müller" -> "Schmidt", "Ulrichs" -> "Schuhmann", "Meier" -> "Schmidt"
            return fake_surname

        # Full name: "Simone Sonnenschein" -> "Ulla Winkler", "Alexander Testperson" -> "Michael Schuhmann"
        return f"{fake_first} {fake_surname}"

    # ------------------------------------------------------------------
    # Hilfsfunktionen
    # ------------------------------------------------------------------

    @classmethod
    def _is_placeholder_address(cls, address: str) -> bool:
        """True, wenn die Adresse bereits ein Platzhalter ist.

        Prueft den Domain-Teil, nicht die ganze Zeichenkette: eine echte Adresse wie
        ``info@invalid-praxis-mueller.de`` enthaelt zwar das Wort "invalid", ist aber
        kein Platzhalter und muss ersetzt werden.
        """
        _, _, domain = address.rpartition("@")
        domain = domain.lower().rstrip(".")
        if not domain:
            return False
        if domain in cls.PLACEHOLDER_DOMAINS:
            return True
        return any(domain == tld.lstrip(".") or domain.endswith(tld) for tld in cls.PLACEHOLDER_TLDS)

    def _add_suspicion(self, suspicion: Suspicion, section: str) -> None:
        if section:
            suspicion = Suspicion(
                text=suspicion.text,
                line=suspicion.line,
                reason=f"{suspicion.reason} ({section})",
            )
        if not any(s.text == suspicion.text and s.reason == suspicion.reason for s in self.suspicions):
            self.suspicions.append(suspicion)

    def _record_mapping(
        self,
        original: str,
        pseudonym: str,
        category: ReplacementCategory,
        description: str = "",
        count: int = 1,
        error_mirrored: bool = False,
        diagnostic_note: str = "",
        variant_of: str = "",
    ) -> None:
        """Add to list of mappings detected/applied in this email."""
        for existing in self.email_mappings:
            if existing.original == original:
                existing.count += count
                if error_mirrored:
                    existing.error_mirrored = True
                if diagnostic_note and not existing.diagnostic_note:
                    existing.diagnostic_note = diagnostic_note
                return

        self.email_mappings.append(
            MappingEntry(
                original=original,
                pseudonym=pseudonym,
                category=category,
                count=count,
                description=description,
                error_mirrored=error_mirrored,
                diagnostic_note=diagnostic_note,
                variant_of=variant_of,
            )
        )
