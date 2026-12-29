"""Stapelverarbeitung: ein Ordner mit mehreren Faellen in einem Lauf.

Zusammengehoerige Dateien werden ueber Unterordner, Dateinamen und eindeutige
Kennungen im Text gefunden. Was sich nicht eindeutig zuordnen laesst, wird ein
eigener Fall mit Hinweis. Geschrieben wird nur, was ohne offene Verdachtsfaelle
durchlaeuft -- der Rest geht zur Pruefung in die Oberflaeche.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

from py_seudo import casefile
from py_seudo.edifact.tokenizer import EdifactParser
from py_seudo.engine import PseudoEngine
from py_seudo.export_paths import output_names, write_outputs
from py_seudo.loaders import KIND_EMAIL, KIND_ESOL, KIND_ORDER, LoadedFile, read_input, readable_text
from py_seudo.models import AnonymizationResult, CaseState

MAX_FILES = 2000
_OUTPUT_PREFIX = "py-seudo_stapel_"
_OWN_FILES = re.compile(r"_anonymisiert|_klartext|\.pseudofall$|^protokoll\.csv$", re.IGNORECASE)

STATUS_WAITING = "wartet"
STATUS_DONE = "fertig"
STATUS_OPEN = "Prüfung nötig"
STATUS_FAILED = "Fehler"


@dataclass
class BatchCase:
    number: int
    esol: Optional[Path] = None
    order: Optional[Path] = None
    emails: List[Path] = field(default_factory=list)
    hint: str = ""
    status: str = STATUS_WAITING
    message: str = ""
    findings: int = 0
    replacements: int = 0
    written: List[Path] = field(default_factory=list)
    case_path: Optional[Path] = None

    @property
    def name(self) -> str:
        return f"fall_{self.number:03d}"

    @property
    def files(self) -> List[Path]:
        return [p for p in (self.esol, self.order, *self.emails) if p]


def collect_files(folder: Path) -> List[Path]:
    """Alle Dateien unterhalb von *folder* ausser versteckten und eigenen Ausgaben."""
    files = []
    for path in sorted(Path(folder).rglob("*")):
        parts = path.relative_to(folder).parts
        if any(p.startswith((".", "~$", _OUTPUT_PREFIX)) for p in parts) or _OWN_FILES.search(path.name):
            continue
        if path.is_file():
            files.append(path)
            if len(files) > MAX_FILES:
                raise ValueError(f"Mehr als {MAX_FILES} Dateien im Ordner – bitte einen kleineren Ordner wählen.")
    return files


def _identifiers(esol_text: str) -> Set[str]:
    """Kennungen, an denen eine E-Mail zur Abrechnung erkannt wird."""
    found: Set[str] = set()
    for seg in EdifactParser(esol_text).parse_segments():
        candidates: Iterable[str] = ()
        if seg.tag == "UNB":
            candidates = (seg.get_element(i, 0) for i in range(4, len(seg.elements)))
        elif seg.tag == "REC":
            candidates = (seg.get_element(0, 0), seg.get_element(1, 0))
        elif seg.tag == "INV":
            candidates = (seg.get_element(0, 0), seg.get_element(3, 0))
        elif seg.tag == "EHE" and len(seg.elements[0] if seg.elements else []) == 1:
            candidates = (seg.get_element(0, 0),)
        for value in candidates:
            v = value.strip()
            if len(v) >= 6 and re.search(r"\d{3}", v) and not re.fullmatch(r"(?:19|20)\d{6}", v):
                found.add(v)
    return found


def _mentions(text: str, tokens: Iterable[str]) -> int:
    return sum(1 for t in tokens if t in text and re.search(rf"(?<!\w){re.escape(t)}(?!\w)", text))


def build_cases(folder: Path) -> List[BatchCase]:
    """Dateien lesen und zu Faellen gruppieren."""
    cases: List[BatchCase] = []

    def new_case(**kw) -> BatchCase:
        case = BatchCase(number=len(cases) + 1, **kw)
        cases.append(case)
        return case

    by_dir: Dict[Path, List[LoadedFile]] = {}
    for path in collect_files(folder):
        by_dir.setdefault(path.parent, [])
        try:
            by_dir[path.parent].append(read_input(path))
        except (OSError, ValueError) as exc:
            case = new_case(emails=[path])
            case.status, case.message = STATUS_FAILED, str(exc)

    for directory, files in by_dir.items():
        esols = [f for f in files if f.kind == KIND_ESOL]
        orders = [f for f in files if f.kind == KIND_ORDER]
        mails = [f for f in files if f.kind == KIND_EMAIL]
        local = [new_case(esol=f.path) for f in esols]
        same_folder_is_case = len(esols) == 1 and directory != Path(folder)

        for order in orders:
            match = [c for c in local if c.esol and c.esol.stem.lower() == order.path.stem.lower()]
            if not match and len(local) == 1 and len(orders) == 1:
                match = local
            if len(match) == 1 and match[0].order is None:
                match[0].order = order.path
            else:
                new_case(order=order.path, hint="Auftragsdatei ohne eindeutige Abrechnungsdatei")

        # Kennungen, die mehrere Abrechnungen teilen (Praxis-IK), unterscheiden nichts.
        ids = [_identifiers(f.text) | {f.path.stem} for f in esols]
        shared = {t for i, s in enumerate(ids) for t in s if any(t in o for j, o in enumerate(ids) if j != i)}
        for mail in mails:
            match = [c for c in local if c.esol and c.esol.stem.lower() == mail.path.stem.lower()]
            if not match and same_folder_is_case:
                match = local
            if not match and local:
                content = readable_text(mail.text)
                match = [c for c, tokens in zip(local, ids) if _mentions(content, tokens - shared)]
            if len(match) == 1:
                match[0].emails.append(mail.path)
            else:
                new_case(emails=[mail.path], hint=(
                    "E-Mail passt zu mehreren Abrechnungen" if match else
                    "E-Mail ohne erkennbare Abrechnung" if esols else ""))
    return cases


def process_case(
    case: BatchCase, practice_ik: Optional[str] = None, prior: Optional[CaseState] = None
) -> List[AnonymizationResult]:
    """Alle Dateien eines Falls anonymisieren; weitere E-Mails bauen auf der ersten auf."""
    engine = PseudoEngine(specified_practice_ik=practice_ik)

    def text(path: Optional[Path]) -> str:
        return read_input(path).text if path else ""

    first_mail = case.emails[0] if case.emails else None
    results = [engine.process(text(case.esol), text(first_mail), text(case.order), prior=prior)]
    for mail in case.emails[1:]:
        results.append(engine.process(email_text=text(mail), prior=results[-1].case_state()))
    case.findings = sum(len(r.suspicions) for r in results)
    case.replacements = sum(r.total_replacements for r in results)
    return results


def write_case(case: BatchCase, results: List[AnonymizationResult], dest: Path) -> List[Path]:
    dest.mkdir(parents=True, exist_ok=False)
    written: List[Path] = []
    for i, result in enumerate(results, start=1):
        names = output_names(case.esol if i == 1 else None, case.emails[i - 1] if case.emails else None)
        if i > 1:
            names = {k: f"{i}_{v}" for k, v in names.items()}
        written += write_outputs(result, dest, names)
    return written


def new_output_dir(target: Path) -> Path:
    """Eigener Unterordner je Lauf -- ein Stapel ueberschreibt nie etwas."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path, n = Path(target) / f"{_OUTPUT_PREFIX}{stamp}", 2
    while path.exists():
        path, n = Path(target) / f"{_OUTPUT_PREFIX}{stamp}_{n}", n + 1
    return path


def run_batch(
    cases: List[BatchCase],
    target: Path,
    practice_ik: Optional[str] = None,
    save_cases: bool = False,
    on_progress: Optional[Callable[[BatchCase], bool]] = None,
) -> Path:
    """Faelle verarbeiten und das Protokoll schreiben.

    *on_progress* wird nach jedem Fall aufgerufen; ``False`` bricht den Lauf ab.
    """
    out = new_output_dir(target)
    out.mkdir(parents=True)
    for case in cases:
        if case.status == STATUS_WAITING:
            try:
                results = process_case(case, practice_ik)
                if save_cases:
                    case.case_path = casefile.save(
                        results[-1].case_state(),
                        casefile.free_name(casefile.default_dir(), f"{out.name}_{case.name}"))
                if case.findings:
                    case.status = STATUS_OPEN
                    case.message = f"{case.findings} Stelle(n) offen, nichts geschrieben"
                else:
                    case.written = write_case(case, results, out / case.name)
                    case.status = STATUS_DONE
            except Exception as exc:  # noqa: BLE001 -- ein Fall darf den Stapel nicht abbrechen
                case.status, case.message = STATUS_FAILED, f"{type(exc).__name__}: {exc}"
        if on_progress is not None and on_progress(case) is False:
            break
    write_protocol(cases, out / "protokoll.csv")
    return out


def write_protocol(cases: List[BatchCase], path: Path) -> None:
    """Protokoll ohne Eingabenamen und Fehlertexte -- beide koennen Patientennamen tragen."""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(["Fall", "Status", "Abrechnung", "Auftragsdatei", "E-Mails",
                         "Ersetzungen", "OffeneStellen", "Hinweis"])
        for c in cases:
            writer.writerow([c.name, c.status, "Ja" if c.esol else "Nein", "Ja" if c.order else "Nein",
                             len(c.emails), c.replacements, c.findings, c.hint])
