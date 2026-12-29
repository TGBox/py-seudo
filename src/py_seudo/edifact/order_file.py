"""Auftragsdatei (Auftragssatz, 348 Byte Festsatz) anonymisieren.

Feldpositionen nach den Gemeinsamen Grundsaetzen Technik, Anlage 2 (Auftragssatz,
Version 01). Ersetzt werden nur Felder mit Praxisbezug; Datumsangaben, Dateigroessen,
Zeichensatz, Verschluesselungsart und Fehlernummern bleiben, denn dort liegt meist
der Grund einer Abweisung. Jedes Feld behaelt seine Laenge.
"""
from __future__ import annotations

import re
from typing import List

from py_seudo.edifact.anonymizer import EsolAnonymizer
from py_seudo.models import ReplacementCategory, Suspicion

RECORD_LENGTH = 348

# Python-Bereiche (0-basiert, Ende exklusiv) zu den 1-basierten Stellen der Spezifikation
SENDER_OWNER = (32, 47)       # 33-47  ABSENDER_EIGNER
SENDER_PHYSICAL = (47, 62)    # 48-62  ABSENDER_PHYSIKALISCH
RECEIVER_USER = (62, 77)      # 63-77  EMPFAENGER_NUTZER
RECEIVER_PHYSICAL = (77, 92)  # 78-92  EMPFAENGER_PHYSIKALISCH
FILE_NAME = (104, 115)        # 105-115 DATEINAME
INFO = (246, 274)             # 247-274 Variables Info-Feld
EMAIL = (274, 344)            # 275-344 E-Mail-Adresse Absender

_IK_LIKE = re.compile(r"[A-Za-z0-9]{6,14}")


class OrderFileAnonymizer:
    """Nutzt Zuordnungen und Zaehler der Abrechnungsdatei (*esol*) mit."""

    def __init__(self, raw: str, esol: EsolAnonymizer):
        self.raw = raw
        self.esol = esol
        self.suspicions: List[Suspicion] = []

    def anonymize(self) -> str:
        record = self.raw
        if len(record.rstrip("\n")) != RECORD_LENGTH:
            self.suspicions.append(Suspicion(
                text=record[:16], line=1,
                reason=f"Auftragsdatei hat {len(record.rstrip(chr(10)))} statt {RECORD_LENGTH} Stellen – bitte prüfen",
            ))

        for start, end in (RECEIVER_USER, RECEIVER_PHYSICAL):
            value = record[start:end].strip()
            if _IK_LIKE.fullmatch(value) and value not in self.esol.practice_iks:
                self.esol.kassen_iks.add(value)

        owner = record[slice(*SENDER_OWNER)].strip()
        for (start, end), label in ((SENDER_OWNER, "Absender (Eigner)"), (SENDER_PHYSICAL, "Absender (physikalisch)"),
                                    (RECEIVER_USER, "Empfänger (Nutzer)"), (RECEIVER_PHYSICAL, "Empfänger (physikalisch)")):
            value = record[start:end].strip()
            if not value or value in self.esol.kassen_iks:
                continue
            self.esol.practice_iks.add(value)
            pseudo = self.esol._id(value, ReplacementCategory.PRACTICE_IK, f"Praxis-IK (Auftragsdatei, {label})")
            record = self._put(record, start, end, pseudo)

        record = self._file_name(record, owner)
        record = self._free_text(record, *INFO, "Info-Feld")
        record = self._free_text(record, *EMAIL, "E-Mail-Adresse Absender")
        if len(record.rstrip("\n")) > RECORD_LENGTH:
            record = self._free_text(record, RECORD_LENGTH, len(record.rstrip("\n")), "Überlänge")
        return record

    @staticmethod
    def _put(record: str, start: int, end: int, value: str) -> str:
        if len(record) <= start:
            return record
        width = min(end, len(record.rstrip("\n"))) - start
        return record[:start] + value[:width].ljust(width) + record[start + width:]

    def _file_name(self, record: str, owner: str) -> str:
        """Logischer Dateiname SLnnnnnnS02: Stellen 3-8 der Absender-IK."""
        start, end = FILE_NAME
        name = record[start:end].strip()
        if not name:
            return record
        known = self.esol.detected_entities.get(name)
        if known:
            return self._put(record, start, end, self._map(name, known.pseudonym))
        owner_entry = self.esol.detected_entities.get(owner)
        core = owner[2:8] if len(owner) == 9 else ""
        if core and core in name:
            pseudo_ik = owner_entry.pseudonym if owner_entry else ""
            new = pseudo_ik[2:8] if len(pseudo_ik) == 9 else "000000"
            return self._put(record, start, end, self._map(name, name.replace(core, new)))
        if not re.fullmatch(r"[A-Z]{1,5}\d{1,4}", name):  # ESOL0001 u. ae. ist unkritisch
            self.suspicions.append(Suspicion(name, 1, "Dateiname in der Auftragsdatei – kann die Praxis-IK enthalten"))
        return record

    def _map(self, original: str, pseudonym: str) -> str:
        return self.esol._set_mapping(original, pseudonym, ReplacementCategory.PRACTICE_IK,
                                      "Logischer Dateiname (enthält Praxis-IK)")

    def _free_text(self, record: str, start: int, end: int, label: str) -> str:
        from py_seudo.email.anonymizer import EmailAnonymizer  # lokal: vermeidet Zyklus

        value = record[start:end].rstrip("\n")
        if not value.strip():
            return record
        anon = EmailAnonymizer(
            raw_email=value,
            shared_mappings=self.esol.detected_entities,
            practice_iks=list(self.esol.practice_iks),
            kassen_iks=list(self.esol.kassen_iks),
        )
        cleaned = anon._apply_replacements(value, section=f"Auftragsdatei, {label}").rstrip()
        for m in anon.email_mappings:
            self.esol.detected_entities.setdefault(m.original, m)
        self.suspicions.extend(anon.suspicions)
        width = min(end, len(record.rstrip("\n"))) - start
        rest = cleaned
        for m in anon.email_mappings:
            rest = rest.replace(m.pseudonym, "")
        rest = rest[:width].strip()
        if re.search(r"[^\W\d_]{2,}", rest):
            self.suspicions.append(Suspicion(rest, 1, f"Freitext in der Auftragsdatei ({label}) – bitte prüfen"))
        return self._put(record, start, end, cleaned)

