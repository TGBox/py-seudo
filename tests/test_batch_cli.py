"""Stapelverarbeitung und Kommandozeile."""
import subprocess
import sys
from pathlib import Path

import pytest

from binary_samples import build_order
from py_seudo import batch, casefile, cli
from py_seudo.samples import SAMPLE_EMAIL, SAMPLE_EMAIL_REJECTION, SAMPLE_ESOL, SAMPLE_ESOL_WITH_ERRORS
from test_casefile import fake_dpapi  # noqa: F401 -- Fixture


def put(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def names(case):
    return sorted(p.name for p in case.files)


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    root = tmp_path / "eingang"
    put(root, "ESOL0001", SAMPLE_ESOL)
    put(root, "ESOL0001.AUF", build_order())
    put(root, "ESOL0099", SAMPLE_ESOL_WITH_ERRORS)
    put(root, "Max Mustermann abgelehnt.eml", SAMPLE_EMAIL)
    put(root, "rueckweisung.txt", SAMPLE_EMAIL_REJECTION)
    put(root, "allgemein.txt", "Guten Tag, wann ist das Büro besetzt?")
    put(root, "Fall C/daten", SAMPLE_ESOL)
    put(root, "Fall C/antwort.txt", "Guten Tag, die Datei fehlt.")
    return root


def test_grouping(inbox: Path):
    cases = {c.esol.name if c.esol else c.files[0].name: c for c in batch.build_cases(inbox)}
    assert names(cases["ESOL0001"]) == ["ESOL0001", "ESOL0001.AUF", "Max Mustermann abgelehnt.eml"]
    assert names(cases["ESOL0099"]) == ["ESOL0099", "rueckweisung.txt"]
    assert names(cases["daten"]) == ["antwort.txt", "daten"]
    assert "ohne erkennbare" in cases["allgemein.txt"].hint


def test_ambiguous_mail_is_not_guessed(tmp_path: Path):
    put(tmp_path, "ESOL0001", SAMPLE_ESOL)
    put(tmp_path, "ESOL0099", SAMPLE_ESOL_WITH_ERRORS)
    put(tmp_path, "mail.txt", "Zu ESOL0001 und ESOL0099 fehlt etwas.")
    mail_case = [c for c in batch.build_cases(tmp_path) if c.emails]
    assert len(mail_case) == 1 and mail_case[0].esol is None
    assert "mehreren" in mail_case[0].hint


def test_batch_writes_only_clean_cases(inbox: Path, tmp_path: Path):
    cases = batch.build_cases(inbox)
    out = batch.run_batch(cases, tmp_path / "aus")
    for case in cases:
        folder = out / case.name
        assert folder.exists() == (case.status == batch.STATUS_DONE)
        assert (case.findings > 0) == (case.status == batch.STATUS_OPEN)
    assert {batch.STATUS_DONE, batch.STATUS_OPEN} <= {c.status for c in cases}
    protocol = (out / "protokoll.csv").read_text(encoding="utf-8-sig")
    written = " ".join(str(p.relative_to(out)) for p in out.rglob("*"))
    assert "Mustermann" not in protocol and "Mustermann" not in written
    # Zweiter Lauf auf demselben Ordner nimmt eigene Ausgaben nicht als Eingabe
    batch.run_batch(batch.build_cases(inbox), inbox)
    assert len(batch.build_cases(inbox)) == len(cases)


def test_further_mails_share_pseudonyms(tmp_path: Path):
    put(tmp_path, "a/ESOL0001", SAMPLE_ESOL)
    put(tmp_path, "a/1.txt", "Patient: Max Mustermann fehlt.")
    put(tmp_path, "a/2.txt", "Nochmals: Max Mustermann fehlt.")
    case = batch.build_cases(tmp_path)[0]
    results = batch.process_case(case)
    assert len(results) == 2
    assert all("Max_1 Mustermann_1" in r.anonymized_email for r in results)


def test_failing_case_does_not_stop_batch(tmp_path: Path):
    (tmp_path / "a.bin").write_bytes(b"x\0y")
    put(tmp_path, "ESOL0001", SAMPLE_ESOL)
    cases = batch.build_cases(tmp_path)
    batch.run_batch(cases, tmp_path / "aus")
    assert [c.status for c in cases] == [batch.STATUS_FAILED, batch.STATUS_DONE]


# ----------------------------------------------------------------------


def test_cli_anonymize_and_reverse_with_case(fake_dpapi, tmp_path: Path, capsys):  # noqa: F811
    esol = put(tmp_path, "ESOL0001", SAMPLE_ESOL)
    mail = put(tmp_path, "mail.eml", SAMPLE_EMAIL)
    akte, out = tmp_path / "f.pseudofall", tmp_path / "aus"
    args = ["anonymize", "--esol", str(esol), "--email", str(mail), "--out", str(out), "--fall", str(akte)]
    assert cli.main(args) == 0
    assert akte.exists() and (out / "ESOL0001_anonymisiert").exists()
    assert cli.main(args) == 1  # nichts ueberschreiben
    assert cli.main([*args, "--overwrite"]) == 0

    reply = put(tmp_path, "antwort.txt", "Mustermann_1 is fixed.")
    target = tmp_path / "antwort_klartext.txt"
    capsys.readouterr()
    assert cli.main(["reverse", str(reply), "--fall", str(akte), "--out", str(target)]) == 0
    assert target.read_text(encoding="utf-8") == "Mustermann is fixed."
    assert "Klardaten" in capsys.readouterr().out


def test_cli_blocks_on_findings_without_printing_them(tmp_path: Path, capsys):
    mail = put(tmp_path, "mail.txt", "Rückfrage zu 12345678X und B2345 sowie 987654321")
    args = ["anonymize", "--email", str(mail), "--out", str(tmp_path / "aus")]
    assert cli.main(args) == 3
    err = capsys.readouterr().err
    assert "987654321" not in err and not (tmp_path / "aus").exists()
    assert cli.main([*args, "--show-findings"]) == 3
    assert "987654321" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="unter Windows verfuegbar")
def test_cli_case_needs_windows(tmp_path: Path, capsys):
    esol = put(tmp_path, "ESOL0001", SAMPLE_ESOL)
    assert cli.main(["anonymize", "--esol", str(esol), "--out", str(tmp_path / "a"),
                     "--fall", str(tmp_path / "f.pseudofall")]) == 1
    assert "Windows" in capsys.readouterr().err and not (tmp_path / "a").exists()


def test_cli_batch(inbox: Path, tmp_path: Path, capsys):
    assert cli.main(["batch", str(inbox), "--out", str(tmp_path / "aus"), "--dry-run"]) == 0
    assert not (tmp_path / "aus").exists()
    assert cli.main(["batch", str(inbox), "--out", str(tmp_path / "aus")]) == 3
    assert "fall_001" in capsys.readouterr().out


def test_cli_does_not_load_qt():
    code = "import sys, py_seudo.cli; sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
    src = Path(cli.__file__).parents[1]
    assert subprocess.run([sys.executable, "-c", code], cwd=src).returncode == 0


def test_save_cases_goes_to_default_dir(fake_dpapi, tmp_path: Path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(casefile, "default_dir", lambda: tmp_path / "akten")
    put(tmp_path, "ein/ESOL0001", SAMPLE_ESOL)
    cases = batch.build_cases(tmp_path / "ein")
    batch.run_batch(cases, tmp_path / "aus", save_cases=True)
    assert casefile.load(cases[0].case_path).mappings
