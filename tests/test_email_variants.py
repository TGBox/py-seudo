"""E-Mail-Luecken: HTML, Schreibweisen, Strasse, IBAN, KVNR. Alle Daten erfunden."""
from __future__ import annotations

import pytest

from py_seudo.email.anonymizer import EmailAnonymizer
from py_seudo.engine import PseudoEngine
from py_seudo.models import AnonymizationResult, MappingEntry, ReplacementCategory
from py_seudo.verify import recheck

ESOL = (
    "UNB+UNOC:3+300000001+660510336+20240612:0930+00001+B+SL000000S06+2'\n"
    "INV+A123456780+10001++B4711'\n"
    "NAD+Müller+Jörg+19820314+Ringweg 3+50667+Koeln'\n"
)


def with_esol(text: str):
    return PseudoEngine().process(esol_text=ESOL, email_text=text)


def html_mail(body: str) -> str:
    return "From: a@b.de\nTo: c@d.de\nSubject: x\nContent-Type: text/html; charset=utf-8\n\n" + body


@pytest.mark.parametrize("text", [
    "MÜLLER", "Mueller", "MUELLER", "Muller", "Müllers", "Mu\u0308ller", "JÖRG", "Joerg", "Müller, Jörg",
    "14.03.1982", "14.3.1982", "14.3.82", "1982-03-14", "Ringweg 3", "RINGWEG 3", "a123456780", "A 123 456 780",
])
def test_known_values_in_other_spelling(text):
    r = with_esol(f"Betrifft {text} bitte\n")
    assert text not in r.anonymized_email
    assert r.anonymized_email.startswith("Betrifft ") and r.anonymized_email.endswith(" bitte\n")
    assert r.suspicions == []


def test_spaced_kvnr_gets_the_same_pseudonym():
    first, second = with_esol("A123456780/A 123 456 780").anonymized_email.split("/")
    assert first == second


def test_lower_case_name_is_reported_not_replaced():
    r = with_esol("herr mueller war da\n")
    assert "mueller" in {s.text for s in r.suspicions}


@pytest.mark.parametrize("body", [
    "<p>Patient: <b>Erika Beispiel</b></p>",
    "<p>Frau&nbsp;Beispiel</p>",
    "<p>Sehr geehrte Frau <span>Bei</span>spiel</p>",
    "<p>Hallo</p><!-- Erika Beispiel -->",
    '<p title="Erika Beispiel">Hallo</p>',
    '<img src="cid:1" alt="Erika Beispiel">',
    "<script>var n='Beispiel'</script>",
])
def test_names_in_html(body):
    out, _ = EmailAnonymizer(html_mail(body)).anonymize()
    assert "Beispiel" not in out and "Bei<" not in out and ">spiel" not in out


def test_html_entities_of_known_names_and_structure():
    r = with_esol(html_mail("<table><tr><td>M&uuml;ller</td><td>3 &lt; 5 &amp; 7</td></tr></table>"))
    assert "<td>Mustermann_1</td><td>3 &lt; 5 &amp; 7</td>" in r.anonymized_email
    assert r.suspicions == []


@pytest.mark.parametrize("street", [
    "Ringweg 3", "Hauptstr. 12a", "Lange Straße 4", "Bahnhofstraße 7-9", "Berliner Allee 12 b",
])
def test_streets_without_esol(street):
    out, _ = EmailAnonymizer(f"Wohnt in {street}, bitte ändern.\n").anonymize()
    assert street not in out
    assert out.endswith(", bitte ändern.\n")


def test_street_without_typical_ending_needs_context():
    out, _ = EmailAnonymizer("Anschrift: Am Markt 5, 50667 Koeln\n").anonymize()
    assert "Am Markt 5" not in out


@pytest.mark.parametrize("text", [
    "Fehler im Segment 3 Zeile 18", "Rechenweg 3 ist falsch", "Position 21201 mit 10 Einheiten",
    "Betrag 1234,55 EUR am 12.03.2024",
])
def test_technical_text_is_not_touched(text):
    r = PseudoEngine().process(email_text=text + "\n")
    assert r.anonymized_email == text + "\n"
    assert r.suspicions == []


@pytest.mark.parametrize("iban", ["DE02120300000000202051", "DE02 1203 0000 0000 2020 51", "AT611904300234573201"])
def test_iban(iban):
    out, _ = EmailAnonymizer(f"Konto {iban}.\n").anonymize()
    assert out == "Konto DE00000000000000000000.\n"


def test_final_check_reports_what_was_typed_in_later():
    r = AnonymizationResult(
        anonymized_email="MUELLER, Ringweg 3, DE02 1203 0000 0000 2020 51, A 123 456 780",
        mappings=[MappingEntry("Müller", "Mustermann_1", ReplacementCategory.PATIENT_NAME)],
    )
    assert {s.text for s in recheck(r)} == {
        "MUELLER", "Ringweg 3", "DE02 1203 0000 0000 2020 51", "A 123 456 780",
    }
