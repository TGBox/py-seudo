"""Fallakte: gleiche Pseudonyme ueber mehrere Lieferungen, nur verschluesselt gespeichert."""
import json
import sys
from pathlib import Path

import pytest

from py_seudo import casefile
from py_seudo.engine import PseudoEngine
from py_seudo.models import MappingEntry
from py_seudo.samples import SAMPLE_EMAIL, SAMPLE_ESOL

SECOND_PATIENT = "NAD+VP+B234567891+++Albers+Nora+Seeweg 2+Kiel++24103+DE'\n"


@pytest.fixture
def fake_dpapi(monkeypatch):
    """Ersetzt DPAPI durch eine umkehrbare Verfremdung -- die Tests laufen auch unter Linux."""
    monkeypatch.setattr(casefile, "is_available", lambda: True)
    monkeypatch.setattr(casefile, "_protect", lambda d: b"K1" + bytes(b ^ 0x5A for b in d))

    def unprotect(data):
        if not data.startswith(b"K1"):
            raise OSError("falsches Konto")
        return bytes(b ^ 0x5A for b in data[2:])

    monkeypatch.setattr(casefile, "_unprotect", unprotect)


def pseudo(result, original):
    return next(m.pseudonym for m in result.mappings if m.original == original)


def test_round_trip_contains_no_plaintext(fake_dpapi, tmp_path: Path):
    state = PseudoEngine().process(SAMPLE_ESOL, SAMPLE_EMAIL).case_state()
    path = casefile.save(state, tmp_path / "fall")
    assert path.suffix == ".pseudofall"
    raw = path.read_text(encoding="ascii")
    assert "Mustermann" not in raw and "A123456789" not in raw
    assert casefile.load(path) == state
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(sys.platform == "win32", reason="unter Windows verfuegbar")
def test_refuses_to_save_unencrypted(tmp_path: Path):
    with pytest.raises(casefile.CaseFileError):
        casefile.save(PseudoEngine().process(SAMPLE_ESOL).case_state(), tmp_path / "fall")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="braucht die Windows-Datenschutz-API")
def test_real_dpapi_round_trip(tmp_path: Path):
    state = PseudoEngine().process(SAMPLE_ESOL).case_state()
    path = casefile.save(state, tmp_path / "fall")
    assert "A123456789" not in path.read_text(encoding="ascii")
    assert casefile.load(path) == state


def test_failed_save_keeps_existing_file(fake_dpapi, monkeypatch, tmp_path: Path):
    state = PseudoEngine().process(SAMPLE_ESOL).case_state()
    path = casefile.save(state, tmp_path / "fall")
    before = path.read_bytes()

    def fail(_data):
        raise OSError("DPAPI")

    monkeypatch.setattr(casefile, "_protect", fail)
    with pytest.raises(casefile.CaseFileError):
        casefile.save(state, path)
    assert path.read_bytes() == before


def test_unreadable_files_give_clear_errors(fake_dpapi, tmp_path: Path):
    other = tmp_path / "x.pseudofall"
    other.write_text("[]", encoding="ascii")
    with pytest.raises(casefile.CaseFileError, match="keine Fallakte"):
        casefile.load(other)
    path = casefile.save(PseudoEngine().process(SAMPLE_ESOL).case_state(), tmp_path / "fall")
    env = json.loads(path.read_text(encoding="ascii"))
    path.write_text(json.dumps({**env, "data": "AAAA"}), encoding="ascii")
    with pytest.raises(casefile.CaseFileError, match="Windows-Konto"):
        casefile.load(path)
    path.write_text(json.dumps({**env, "version": 99}), encoding="ascii")
    with pytest.raises(casefile.CaseFileError, match="neueren Version"):
        casefile.load(path)


def test_correction_delivery_keeps_pseudonyms():
    first = PseudoEngine().process(SAMPLE_ESOL, SAMPLE_EMAIL)
    # Korrektur: neuer Patient steht VOR dem bekannten, Diagnose geaendert
    corrected = SAMPLE_ESOL.replace("NAD+VP+A", SECOND_PATIENT + "NAD+VP+A").replace("M54.5", "M54.4")
    second = PseudoEngine().process(corrected, prior=first.case_state())
    for original in ("Mustermann", "A123456789", "Gartenweg 7", "RE202400123", "123456789", "345678901"):
        assert pseudo(second, original) == pseudo(first, original)
    assert pseudo(second, "Albers") == "Mustermann_2"
    assert pseudo(second, "B234567891") != pseudo(first, "A123456789")
    assert second.suspicions == []


def test_rerun_with_case_is_identical():
    first = PseudoEngine().process(SAMPLE_ESOL, SAMPLE_EMAIL)
    again = PseudoEngine().process(SAMPLE_ESOL, SAMPLE_EMAIL, prior=first.case_state())
    assert again.anonymized_esol == first.anonymized_esol
    assert again.anonymized_email == first.anonymized_email
    assert again.counters == first.counters


def test_corrected_kvnr_stays_same_person_with_own_pseudonym():
    first = PseudoEngine().process(SAMPLE_ESOL)
    second = PseudoEngine().process(SAMPLE_ESOL.replace("A123456789", "A123456780"), prior=first.case_state())
    assert pseudo(second, "Mustermann") == pseudo(first, "Mustermann")
    assert pseudo(second, "A123456780") != pseudo(first, "A123456789")


def test_email_first_then_billing_file():
    mail = "Guten Tag,\n\nPatientin Nora Albers, KVNR B234567891, wurde abgelehnt.\n\nMfG\n"
    first = PseudoEngine().process(email_text=mail)
    esol = SAMPLE_ESOL.replace("NAD+VP+A", SECOND_PATIENT + "NAD+VP+A")
    second = PseudoEngine().process(esol, prior=first.case_state())
    number = pseudo(first, "Nora Albers").rsplit("_", 1)[1]
    assert pseudo(second, "Albers") == f"Mustermann_{number}"
    assert pseudo(second, "Mustermann") != pseudo(second, "Albers")
    assert pseudo(second, "B234567891") == pseudo(first, "B234567891")
    kvnrs = [m.pseudonym for m in second.mappings if m.original in ("A123456789", "B234567891")]
    assert len(set(kvnrs)) == 2


def test_contact_person_keeps_replacement_in_next_mail():
    first = PseudoEngine().process(email_text="Sehr geehrte Frau Petersen,\n\nText\n\nMit freundlichen Grüßen\nSimone Kling\n")
    second = PseudoEngine().process(
        email_text="Sehr geehrte Frau Kling,\n\nText\n\nMit freundlichen Grüßen\nHeike Petersen\n",
        prior=first.case_state())
    kling = pseudo(first, "Simone Kling").split()[-1]
    petersen = pseudo(first, "Petersen")
    assert f"Frau {kling}," in second.anonymized_email
    assert second.anonymized_email.rstrip().endswith(petersen)


def test_manual_entry_is_applied_to_next_billing_file():
    first = PseudoEngine().process(SAMPLE_ESOL)
    first.mappings.append(MappingEntry("Haus Birkenhain", "Haus A", "Sonstiges", is_manual=True))
    esol = SAMPLE_ESOL.replace("DIA+M54.5'", "DIA+M54.5+wohnt Haus Birkenhain'")
    second = PseudoEngine().process(esol, prior=first.case_state())
    assert "Birkenhain" not in second.anonymized_esol and "Haus A" in second.anonymized_esol


def test_unused_errors_from_case_do_not_reach_report():
    from py_seudo.samples import SAMPLE_EMAIL_REJECTION, SAMPLE_ESOL_WITH_ERRORS
    from py_seudo.translation.api_client import build_user_prompt

    first = PseudoEngine().process(SAMPLE_ESOL_WITH_ERRORS, SAMPLE_EMAIL_REJECTION)
    assert "MIRRORED" in build_user_prompt(first)
    second = PseudoEngine().process(email_text="Guten Tag, alles in Ordnung.", prior=first.case_state())
    assert "FAULT(S) REPLICATED" not in second.english_report
    assert "MIRRORED" not in build_user_prompt(second)
