"""Kommandozeile: ``py-seudo-cli anonymize | batch | reverse``.

Kommt ohne Qt aus. Es gelten dieselben Sperren wie in der Oberflaeche: Bei
offenen Verdachtsfaellen wird nichts geschrieben (Rueckgabewert 3), freigeben
laesst sich eine Stelle nur in der Oberflaeche.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from py_seudo import batch, casefile
from py_seudo.engine import PseudoEngine
from py_seudo.export_paths import is_synced_location, output_names, planned_outputs, write_outputs
from py_seudo.loaders import read_input
from py_seudo.reverse import reverse_text

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_FINDINGS = 3  # 2 ist bei argparse der Aufruffehler


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="py-seudo-cli",
        description="Abrechnungsdateien und Rückmeldungen anonymisieren und Antworten zurückübersetzen.",
        epilog="Rückgabewerte: 0 fertig, 1 Fehler, 2 falscher Aufruf, 3 offene Verdachtsfälle.",
    )
    sub = p.add_subparsers(dest="command", required=True, metavar="BEFEHL")

    a = sub.add_parser("anonymize", help="einen Fall anonymisieren")
    a.add_argument("--esol", type=Path, metavar="DATEI", help="Abrechnungsdatei")
    a.add_argument("--auftrag", type=Path, metavar="DATEI", help="Auftragsdatei (.AUF)")
    a.add_argument("--email", type=Path, metavar="DATEI", help="Rückmeldung: .eml, .msg, .txt oder .pdf")
    a.add_argument("--out", type=Path, required=True, metavar="ORDNER", help="Zielordner")
    a.add_argument("--fall", type=Path, metavar="AKTE",
                   help="Fallakte (.pseudofall): vorhandene fortführen, sonst neu anlegen")
    a.add_argument("--ik", metavar="IK", help="Praxis-IK, falls sie nicht erkannt wird")
    a.add_argument("--overwrite", action="store_true", help="vorhandene Ausgabedateien ersetzen")
    a.add_argument("--show-findings", action="store_true",
                   help="offene Stellen im Klartext anzeigen (kann Patientendaten enthalten)")

    b = sub.add_parser("batch", help="alle Fälle eines Ordners anonymisieren")
    b.add_argument("folder", type=Path, metavar="ORDNER")
    b.add_argument("--out", type=Path, required=True, metavar="ORDNER", help="Zielordner")
    b.add_argument("--ik", metavar="IK", help="Praxis-IK für alle Fälle")
    b.add_argument("--fallakten", action="store_true", help="zu jedem Fall eine Fallakte speichern")
    b.add_argument("--dry-run", action="store_true", help="nur die Zuordnung der Dateien anzeigen")

    r = sub.add_parser("reverse", help="Antwort mit einer Fallakte zurückübersetzen")
    r.add_argument("input", type=Path, metavar="DATEI")
    r.add_argument("--fall", type=Path, required=True, metavar="AKTE")
    r.add_argument("--out", type=Path, required=True, metavar="DATEI", help="Ergebnis (enthält Klardaten)")
    r.add_argument("--overwrite", action="store_true")
    return p


def _anonymize(args: argparse.Namespace) -> int:
    if not (args.esol or args.email or args.auftrag):
        _err("Bitte mindestens --esol, --auftrag oder --email angeben.")
        return 2
    prior = casefile.load(args.fall) if args.fall and args.fall.exists() else None
    if args.fall and not casefile.is_available():
        raise casefile.CaseFileError("Fallakten lassen sich nur unter Windows speichern.")

    def text(path: Optional[Path]) -> str:
        return read_input(path).text if path else ""

    result = PseudoEngine(specified_practice_ik=args.ik).process(
        text(args.esol), text(args.email), text(args.auftrag), prior=prior)

    if result.suspicions:
        _err(f"{len(result.suspicions)} Stelle(n) mit möglichem Personenbezug offen. Es wurde nichts geschrieben.")
        for s in result.suspicions:
            _err(f"  Zeile {s.line}: {s.reason}" + (f": {s.text}" if args.show_findings else ""))
        _err("Bitte den Fall in der Oberfläche prüfen und dort freigeben.")
        return EXIT_FINDINGS

    names = output_names(args.esol, args.email)
    existing = [p for p in planned_outputs(result, args.out, names) if p.exists()]
    if existing and not args.overwrite:
        _err("Bereits vorhanden, nichts geschrieben (--overwrite ersetzt):")
        for p in existing:
            _err(f"  {p}")
        return EXIT_ERROR
    args.out.mkdir(parents=True, exist_ok=True)
    if args.fall:  # zuerst: Ohne Akte waeren die Ausgaben nicht rueckuebersetzbar
        print(f"Fallakte: {casefile.save(result.case_state(), args.fall)}")
    for p in write_outputs(result, args.out, names):
        print(p)
    return EXIT_OK


def _batch(args: argparse.Namespace) -> int:
    if not args.folder.is_dir():
        _err(f"Kein Ordner: {args.folder}")
        return EXIT_ERROR
    if args.fallakten and not casefile.is_available():
        raise casefile.CaseFileError("Fallakten lassen sich nur unter Windows speichern.")
    cases = batch.build_cases(args.folder)
    if not cases:
        _err("Keine Dateien gefunden.")
        return EXIT_ERROR
    for c in cases:
        files = ", ".join(str(p.relative_to(args.folder)) for p in c.files)
        print(f"{c.name}: {files}" + (f"  ({c.hint})" if c.hint else ""))
    if args.dry_run:
        return EXIT_OK
    print()

    def show(c: batch.BatchCase) -> bool:
        print(f"{c.name}: {c.status}" + (f", {c.message}" if c.message else ""), flush=True)
        return True

    out = batch.run_batch(cases, args.out, args.ik, args.fallakten, show)
    print(f"\nAusgabe: {out}")
    if any(c.status == batch.STATUS_FAILED for c in cases):
        return EXIT_ERROR
    return EXIT_FINDINGS if any(c.status == batch.STATUS_OPEN for c in cases) else EXIT_OK


def _reverse(args: argparse.Namespace) -> int:
    if args.out.exists() and not args.overwrite:
        _err(f"Bereits vorhanden, nichts geschrieben (--overwrite ersetzt): {args.out}")
        return EXIT_ERROR
    state = casefile.load(args.fall)
    result = reverse_text(read_input(args.input).text, state.mappings)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(result.text, encoding="utf-8")
    print(f"{result.total} Stelle(n) zurückübersetzt: {args.out}")
    if result.ambiguous:
        print("Nicht eindeutig, unverändert gelassen:")
        for item in result.ambiguous:
            print(f"  {item.pseudonym} (Zeile {', '.join(map(str, item.lines))})")
    if result.to_check:
        print("Gewöhnliche Namen, bitte gegenlesen: " + ", ".join(i.pseudonym for i in result.to_check))
    print("Achtung: Die Datei enthält Klardaten und darf nicht weitergegeben werden.")
    if is_synced_location(args.out.resolve().parent):
        _err("Warnung: Der Zielordner wird vermutlich mit einer Cloud oder einem Netzlaufwerk synchronisiert.")
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # alte Windows-Konsolen kennen nicht jedes Zeichen
    args = _parser().parse_args(argv)
    try:
        return {"anonymize": _anonymize, "batch": _batch, "reverse": _reverse}[args.command](args)
    except (OSError, ValueError, casefile.CaseFileError) as exc:
        _err(f"Fehler: {exc}")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
