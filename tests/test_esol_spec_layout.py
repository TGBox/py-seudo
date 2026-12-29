"""Feldbelegung nach Technischer Anlage 1 (§ 302 SGB V), alle Daten erfunden."""
from __future__ import annotations

from pathlib import Path

import pytest

from py_seudo.edifact.anonymizer import EsolAnonymizer
from py_seudo.engine import PseudoEngine

FIXTURE = Path(__file__).parent / "data" / "slla21_ta1_synthetic.txt"
HEAD = "UNB+UNOC:3+300000001+660510336+20240612:0930+00001+B+SL000000S06+2'\n"


def run(body: str):
    anon = EsolAnonymizer(HEAD + body)
    out, mappings = anon.anonymize()
    return out, mappings, anon.suspicions


def line(out: str, tag: str) -> str:
    return next(l for l in out.splitlines() if l.startswith(tag + "+"))


@pytest.fixture
def spec_out() -> str:
    return EsolAnonymizer(FIXTURE.read_text(encoding="utf-8")).anonymize()[0]


def test_no_personal_data_left(spec_out):
    for leak in ("Testperson", "Theodor", "19820118", "Probeweg", "55555", "Probehausen", "T999888777",
                 "RG240611", "B4711", "GEN-2024-0815", "444555666", "111222333", "300000001", "SL000000S06"):
        assert leak not in spec_out, leak


def test_diagnostic_fields_are_kept_exactly(spec_out):
    assert line(spec_out, "BES") == "BES+1234,55+12,30+2,30+10,00'"
    assert line(spec_out, "EHE") == "EHE+22:00000+54103+1,00+31,55+20240520+3,16'"
    assert line(spec_out, "REC").endswith(":0+20240611+1'")
    assert line(spec_out, "SKZ").endswith("+20240501+B1'")
    assert line(spec_out, "NAD").endswith("+D'")
    assert "660510336" in spec_out and "104080005" in spec_out


def test_second_run_changes_nothing(spec_out):
    assert EsolAnonymizer(spec_out).anonymize()[0] == spec_out


def test_free_text_must_be_released_before_export():
    r = PseudoEngine().process(esol_text=FIXTURE.read_text(encoding="utf-8"))
    assert {s.text.split("+")[0] for s in r.suspicions} == {"TXT", "ZHE", "DIA"}


def test_texts_with_same_beginning_are_reported_separately():
    """Sonst gaebe die Freigabe des einen Texts den anderen unbesehen mit frei."""
    r = PseudoEngine().process(esol_text=HEAD + "TXT+Besuch?: Paula Probe da'\nTXT+Besuch?: Sabine Probe da'\n")
    assert len([s for s in r.suspicions if s.text.startswith("TXT")]) == 2


def test_original_invoice_in_correction_segment():
    out, _, _ = run("URI+300000001+RG240501:123456+20240501+BEL4700'\n")
    for leak in ("300000001", "RG240501", "123456", "BEL4700"):
        assert leak not in line(out, "URI")
    assert "+20240501+" in line(out, "URI")


def test_receipt_number_keeps_allowed_length():
    out, _, _ = run("INV+T999888777+10001++BELEG12345'\n")
    assert "BELEG12345" not in out
    assert len(line(out, "INV").rstrip("'").split("+")[4]) == 10


def test_upper_case_name_like_a_qualifier_is_a_patient():
    out, _, _ = run("INV+T999888777+10001++B4711'\nNAD+LE+Van+19820118+Probeweg 3+55555+Probehausen'\n")
    assert line(out, "NAD") == "NAD+Mustermann_1+Max_1+19820615+Musterweg 11+00001+Musterort'"


def test_broken_birthdate_does_not_leak():
    out, _, suspicions = run("INV+T999888777+10001++B4711'\nNAD+LE+Van+18.01.82+Probeweg 3+55555+Probehausen'\n")
    for leak in ("+LE+", "18.01.82", "Probeweg", "55555", "Probehausen"):
        assert leak not in out
    assert any("Geburtsdatum" in s.reason for s in suspicions)


@pytest.mark.parametrize("tag", ["ZHE", "ZHI", "ZHK", "ZKT", "ZSP", "ZHH", "ZHB", "ZUV"])
def test_prescription_segments(tag):
    out, _, _ = run(f"{tag}+444555666+111222333+20240509'\n")
    assert "444555666" not in out and "111222333" not in out


def test_missing_doctor_number_stays_visible():
    r = PseudoEngine().process(esol_text=HEAD + "ZHE+999999999+999999999+20240509+1'\n")
    assert "ZHE+999999999+999999999+" in r.anonymized_esol
    assert r.suspicions == []


def test_transport_addresses_and_employee_numbers():
    out, _, _ = run(
        "KTL+1+Hauptstr. 5+50667+D+Koeln+Klinikweg 9+50931++Bonn'\n"
        "EHK+31:00000+0123456+1,00+20,00+12+123456789'\n"
    )
    for leak in ("Hauptstr", "50667", "Koeln", "Klinikweg", "50931", "Bonn", "123456789"):
        assert leak not in out
    assert "EHK+31:00000+0123456+1,00+20,00+12+" in out


def test_unknown_segment_is_reported():
    r = PseudoEngine().process(esol_text=HEAD + "XYZ+Probe+Sabine+987654321'\n")
    assert "987654321" not in r.anonymized_esol
    assert any(s.text.startswith("XYZ+Probe+Sabine") for s in r.suspicions)
