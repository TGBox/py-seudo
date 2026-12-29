"""Unified PseudoEngine orchestrating cross-file ESOL and Email pseudonymization."""
from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional

from py_seudo.edifact.anonymizer import EsolAnonymizer
from py_seudo.edifact.order_file import OrderFileAnonymizer
from py_seudo.email.anonymizer import EmailAnonymizer
from py_seudo.loaders import looks_like_order
from py_seudo.models import AnonymizationResult, CaseState, MappingEntry, Suspicion
from py_seudo.validators import RejectionInspector
from py_seudo.verify import recheck


class PseudoEngine:
    """Coordinates ESOL and Email anonymization ensuring bidirectional

    consistency and safe audit logging.
    """

    def __init__(self, specified_practice_ik: Optional[str] = None):
        self.specified_practice_ik = specified_practice_ik

    @staticmethod
    def reject_binary(text: str, label: str) -> None:
        """Binaerdateien ablehnen statt sie unverarbeitet durchzureichen.

        Lesbare Binaerformate wandelt :mod:`py_seudo.loaders` vorher in Text um.
        Outlook-.msg (OLE-Container) und andere Binaerformate enthalten den Text
        z. B. in UTF-16 -- kein Erkenner greift, die Datei liefe unveraendert
        durch. Erkennung ueber die OLE-Signatur bzw. NUL-Bytes.
        """
        if not text:
            return
        if text.startswith("\xd0\xcf\x11\xe0") or "\x00" in text[:65536]:
            hint = (
                " Outlook-Nachrichten bitte in Outlook über „Speichern unter“ als "
                "„Nur Text“ oder .eml speichern."
                if label == "E-Mail"
                else ""
            )
            raise ValueError(
                f"Die {label} ist eine Binärdatei (z. B. Outlook-.msg) und kann nicht "
                f"sicher anonymisiert werden.{hint}"
            )

    def process(
        self,
        esol_text: str = "",
        email_text: str = "",
        order_text: str = "",
        prior: Optional[CaseState] = None,
    ) -> AnonymizationResult:
        """Run complete anonymization pipeline across ESOL file and Email.

        *order_text*: Auftragsdatei zur Abrechnung. *prior*: Stand aus der
        Fallakte, damit bekannte Werte dieselben Pseudonyme erhalten.
        """
        if looks_like_order(esol_text):
            raise ValueError("Das ist eine Auftragsdatei, keine Abrechnungsdatei. Bitte in das Feld „Auftragsdatei“ laden.")
        if order_text.strip() and not looks_like_order(order_text):
            raise ValueError("Die Auftragsdatei hat nicht den erwarteten Aufbau (348 Stellen, Beginn 500000).")
        self.reject_binary(esol_text, "ESOL-Datei")
        self.reject_binary(email_text, "E-Mail")
        self.reject_binary(order_text, "Auftragsdatei")
        result = AnonymizationResult(
            original_esol=esol_text,
            original_email=email_text,
            original_order=order_text,
        )

        prior = prior or CaseState()
        shared_mappings: Dict[str, MappingEntry] = {
            m.original: replace(m, count=0) for m in prior.mappings
        }
        practice_iks: List[str] = list(prior.practice_iks)
        kassen_iks: List[str] = list(prior.kassen_iks)
        result.practice_iks, result.kassen_iks = practice_iks, kassen_iks
        result.counters, result.patient_ids = dict(prior.counters), dict(prior.patient_ids)

        # 0. Pre-inspect rejection email to discover reported errors (checksum, status, duplicates)
        known_defects: Dict[str, Dict[str, str]] = {}
        if email_text.strip():
            known_defects = RejectionInspector.inspect(email_text)

        # 1. Process ESOL file (and the order file that belongs to it) first
        if esol_text.strip() or order_text.strip():
            esol_anon = EsolAnonymizer(
                esol_text,
                specified_practice_ik=self.specified_practice_ik,
                known_defects=known_defects,
                prior=prior,
            )
            anon_esol_text, esol_mappings = esol_anon.anonymize()
            result.anonymized_esol = anon_esol_text
            if order_text.strip():
                order_anon = OrderFileAnonymizer(order_text, esol_anon)
                result.anonymized_order = order_anon.anonymize()
                esol_anon.suspicions.extend(order_anon.suspicions)
                esol_mappings = list(esol_anon.detected_entities.values())
            result.practice_iks = list(esol_anon.practice_iks)
            result.kassen_iks = list(esol_anon.kassen_iks)
            result.suspicions.extend(esol_anon.suspicions)
            result.counters = esol_anon.counters()
            result.patient_ids = esol_anon.patient_ids

            practice_iks = result.practice_iks
            kassen_iks = result.kassen_iks

            for m in esol_mappings:
                shared_mappings[m.original] = m

        # 2. Process Email with shared mappings
        if email_text.strip():
            email_anon = EmailAnonymizer(
                raw_email=email_text,
                shared_mappings=shared_mappings,
                practice_iks=practice_iks,
                kassen_iks=kassen_iks,
            )
            anon_email_text, email_mappings = email_anon.anonymize()
            result.anonymized_email = anon_email_text
            result.suspicions.extend(email_anon.suspicions)

            for m in email_mappings:
                if m.original in shared_mappings:
                    shared_mappings[m.original].count += m.count
                    # Preserve error mirroring info if found in email
                    if m.error_mirrored and not shared_mappings[m.original].error_mirrored:
                        shared_mappings[m.original].error_mirrored = True
                        shared_mappings[m.original].diagnostic_note = m.diagnostic_note
                else:
                    shared_mappings[m.original] = m

        # Aggregate unique mappings
        result.mappings = list(shared_mappings.values())

        # Funde der Erkenner festhalten; recheck() baut daraus zusammen mit der
        # Abschlusspruefung die Liste auf, die Export und KI-Versand sperrt.
        result.detector_suspicions = list(result.suspicions)

        # Generate English developer report (100% offline, local generator)
        from py_seudo.translation.local_generator import LocalReportGenerator
        result.english_report = LocalReportGenerator.generate_report(result)

        recheck(result)
        return result

    @staticmethod
    def export_english_report(result: AnonymizationResult, target_path: Path) -> None:
        """Export the English developer handover report to text file."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        from py_seudo.translation.local_generator import LocalReportGenerator
        content = result.english_report or LocalReportGenerator.generate_report(result)
        target_path.write_text(content, encoding="utf-8")

    @staticmethod
    def export_audit_mapping_json(result: AnonymizationResult, target_path: Path) -> None:
        """Export mapping table to JSON file with security header."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "GDPR_NOTICE": (
                "STRENG VERTRAULICH: Diese Zuordnungstabelle enthaelt Klardaten und darf "
                "NIEMALS veroeffentlicht oder in ein Versionskontrollsystem (Git) hochgeladen werden!"
            ),
            "practice_iks": result.practice_iks,
            "kassen_iks": result.kassen_iks,
            "total_replacements": result.total_replacements,
            "total_errors_mirrored": sum(1 for m in result.mappings if m.error_mirrored),
            "total_manual_edits": sum(1 for m in result.mappings if m.is_manual),
            "mappings": [m.to_dict() for m in result.mappings],
        }
        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    @staticmethod
    def export_audit_mapping_csv(result: AnonymizationResult, target_path: Path) -> None:
        """Export mapping table to CSV file.

        Kodierung ist utf-8-sig: Excel unter Windows erkennt UTF-8 nur an der BOM,
        sonst werden Umlaute in Namen und Kategorien falsch dargestellt.
        """
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow([
                "Original",
                "Pseudonym",
                "Kategorie",
                "Anzahl",
                "FehlerGespiegelt",
                "DiagnoseHinweis",
                "ManuellGeaendert",
                "Beschreibung",
            ])
            for m in result.mappings:
                writer.writerow([
                    m.original,
                    m.pseudonym,
                    m.category.value if hasattr(m.category, "value") else str(m.category),
                    m.count,
                    "Ja" if m.error_mirrored else "Nein",
                    m.diagnostic_note,
                    "Ja" if m.is_manual else "Nein",
                    m.description,
                ])
