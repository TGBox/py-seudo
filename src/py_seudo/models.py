"""Data models for py-seudo anonymization."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Dict, List, Set


class ReplacementCategory(str, Enum):
    PATIENT_NAME = "Patientenname"
    KVNR = "Krankenversichertennummer (KVNR)"
    BIRTHDATE = "Geburtsdatum"
    ADDRESS = "Adresse / Wohnort"
    PRACTICE_IK = "Praxis-IK (Institutionskennzeichen)"
    PRACTICE_NAME = "Praxisname"
    DOCTOR_NAME = "Arztname"
    DOCTOR_LANR = "Arztnummer (LANR)"
    DOCTOR_BSNR = "Betriebsstättennummer (BSNR)"
    INVOICE_NUMBER = "Rechnungs-/Belegnummer"
    CONTACT_INFO = "Kontaktdaten / Signatur"
    CONTACT_PERSON = "Kontaktperson (Anrede / Signatur)"
    OTHER = "Sonstiges"


@dataclass
class MappingEntry:
    original: str
    pseudonym: str
    category: ReplacementCategory
    count: int = 1
    description: str = ""
    error_mirrored: bool = False
    diagnostic_note: str = ""
    is_manual: bool = False
    #: Bei abweichender Schreibweise ("MUELLER"): der eigentliche Wert ("Müller").
    variant_of: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.category, ReplacementCategory):
            if isinstance(self.category, str):
                try:
                    self.category = ReplacementCategory(self.category)
                except ValueError:
                    try:
                        self.category = ReplacementCategory[self.category]
                    except KeyError:
                        self.category = ReplacementCategory.OTHER
            else:
                self.category = ReplacementCategory.OTHER

    def to_dict(self) -> Dict[str, Any]:
        cat_val = self.category.value if isinstance(self.category, ReplacementCategory) else str(self.category)
        return {
            "original": self.original,
            "pseudonym": self.pseudonym,
            "category": cat_val,
            "count": self.count,
            "description": self.description,
            "error_mirrored": self.error_mirrored,
            "diagnostic_note": self.diagnostic_note,
            "is_manual": self.is_manual,
            "variant_of": self.variant_of,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MappingEntry":
        return cls(
            original=str(data["original"]),
            pseudonym=str(data["pseudonym"]),
            category=data.get("category", ReplacementCategory.OTHER),
            count=int(data.get("count", 0)),
            description=str(data.get("description", "")),
            error_mirrored=bool(data.get("error_mirrored", False)),
            diagnostic_note=str(data.get("diagnostic_note", "")),
            is_manual=bool(data.get("is_manual", False)),
            variant_of=str(data.get("variant_of", "")),
        )


@dataclass
class Suspicion:
    """Eine Stelle, die nach Personenbezug aussieht, aber nicht ersetzt wurde.

    Verdachtsfaelle werden gemeldet statt still uebergangen: der Anwender soll
    sehen, was das Programm nicht sicher zuordnen konnte, bevor er die Datei
    aus der Hand gibt.
    """

    text: str
    line: int
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {"text": self.text, "line": self.line, "reason": self.reason}


@dataclass
class CaseState:
    """Was ein Fall ueber eine Lieferung hinaus wissen muss.

    Mit diesem Stand als Ausgangspunkt bekommen dieselben Patienten, Rechnungen
    und Aerzte in der naechsten Datei dieselben Pseudonyme, und neue erhalten
    Nummern, die noch nicht vergeben sind. Enthaelt Klardaten.
    """

    mappings: List[MappingEntry] = field(default_factory=list)
    practice_iks: List[str] = field(default_factory=list)
    kassen_iks: List[str] = field(default_factory=list)
    counters: Dict[str, int] = field(default_factory=dict)
    patient_ids: Dict[str, int] = field(default_factory=dict)


@dataclass
class AnonymizationResult:
    original_esol: str = ""
    anonymized_esol: str = ""
    original_email: str = ""
    anonymized_email: str = ""
    original_order: str = ""  # Auftragsdatei (.AUF)
    anonymized_order: str = ""
    mappings: List[MappingEntry] = field(default_factory=list)
    practice_iks: List[str] = field(default_factory=list)
    kassen_iks: List[str] = field(default_factory=list)
    suspicions: List[Suspicion] = field(default_factory=list)
    english_report: str = ""
    # Funde der Erkenner (ESOL/E-Mail), unabhaengig von der Abschlusspruefung.
    # ``suspicions`` wird daraus plus aus py_seudo.verify.recheck() aufgebaut.
    detector_suspicions: List[Suspicion] = field(default_factory=list)
    # Vom Anwender ausdruecklich als unkritisch freigegebene Textstellen.
    acknowledged: Set[str] = field(default_factory=set)
    # Zaehlerstand fuer die Fallakte (siehe CaseState).
    counters: Dict[str, int] = field(default_factory=dict)
    patient_ids: Dict[str, int] = field(default_factory=dict)

    @property
    def used_mappings(self) -> List[MappingEntry]:
        """Ersetzungen, die in diesen Dateien vorkommen (ohne Vorrat aus der Fallakte)."""
        return [m for m in self.mappings if m.count > 0]

    def case_state(self) -> CaseState:
        """Stand fuer die Fallakte. Freigaben gelten nur fuer diese Dateien und fehlen."""
        return CaseState(
            mappings=[replace(m) for m in self.mappings],
            practice_iks=list(self.practice_iks),
            kassen_iks=list(self.kassen_iks),
            counters=dict(self.counters),
            patient_ids=dict(self.patient_ids),
        )

    @property
    def total_replacements(self) -> int:
        return sum(m.count for m in self.mappings)

    @property
    def is_clean(self) -> bool:
        """True, wenn kein Verdachtsfall offen ist."""
        return not self.suspicions

    def get_mappings_by_category(self) -> Dict[str, List[MappingEntry]]:
        result: Dict[str, List[MappingEntry]] = {}
        for m in self.mappings:
            cat = m.category.value if isinstance(m.category, ReplacementCategory) else str(m.category)
            if cat not in result:
                result[cat] = []
            result[cat].append(m)
        return result
