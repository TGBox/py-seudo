"""Rueckuebersetzung: Eindeutiges ersetzen, Mehrdeutiges melden."""
from py_seudo.engine import PseudoEngine
from py_seudo.models import MappingEntry, ReplacementCategory as C
from py_seudo.reverse import reverse_text
from py_seudo.samples import SAMPLE_EMAIL, SAMPLE_ESOL, SAMPLE_ESOL_WITH_ERRORS


def entry(original, pseudonym, category=C.PATIENT_NAME, **kw):
    return MappingEntry(original, pseudonym, category, **kw)


def test_esol_round_trip():
    for esol in (SAMPLE_ESOL, SAMPLE_ESOL_WITH_ERRORS):
        result = PseudoEngine().process(esol)
        back = reverse_text(result.anonymized_esol, result.mappings)
        assert back.text == esol and back.ambiguous == []


def test_developer_reply_in_english():
    result = PseudoEngine().process(SAMPLE_ESOL, SAMPLE_EMAIL)
    kvnr = next(m.pseudonym for m in result.mappings if m.original == "A123456789")
    back = reverse_text(f"Patient mustermann_1 ({kvnr}) is fine, Mustermann_12 is unknown.", result.mappings)
    assert back.text == "Patient Mustermann (A123456789) is fine, Mustermann_12 is unknown."
    assert back.total == 2


def test_bullet_without_space():
    assert reverse_text("-Mustermann_1", [entry("Kling", "Mustermann_1")]).text == "-Kling"


def test_no_chained_replacement():
    back = reverse_text("Max_1 und Max_2", [entry("Max_2", "Max_1"), entry("Peter", "Max_2")])
    assert back.text == "Max_2 und Peter"


def test_ambiguous_values_stay_and_are_reported():
    maps = [entry("Kiel", "Musterort", C.ADDRESS), entry("Bonn", "Musterort", C.ADDRESS),
            entry("441234567", "999999999", C.PRACTICE_IK)]
    back = reverse_text("Zeile\nMusterort, IK 999999999", maps)
    assert back.text == "Zeile\nMusterort, IK 999999999"
    assert {i.pseudonym: i.lines for i in back.ambiguous} == {"Musterort": [2], "999999999": [2]}


def test_spelling_variants_are_not_ambiguous():
    result = PseudoEngine().process(SAMPLE_ESOL.replace("Mustermann", "Müller"), "Fall MUELLER und Müllers Rezept")
    back = reverse_text("Mustermann_1", result.mappings)
    assert back.text == "Müller"


def test_common_names_are_marked_for_check():
    back = reverse_text("Regards, Schmidt", [entry("Meier", "Schmidt", C.CONTACT_PERSON)])
    assert [i.pseudonym for i in back.to_check] == ["Schmidt"]


def test_dummy_postcode_only_in_address():
    maps = [entry("24103", "00001", C.ADDRESS)]
    assert reverse_text("Segment 00001, 00001 Musterort, PLZ 00001", maps).text == \
        "Segment 00001, 24103 Musterort, PLZ 24103"
    esol = "UNB+UNOC:3+1'UNH+00001+SLLA'NAD+VP+X+++A+B+C+D++00001+DE'UNT+3+00001'"
    assert reverse_text(esol, maps).text == esol.replace("++00001+DE", "++24103+DE")


def test_edifact_separators_are_escaped():
    back = reverse_text("UNB+UNOC:3+1'NAD+VP+X+++Mustermann_1'", [entry("O'Neil+Co", "Mustermann_1")])
    assert "O?'Neil?+Co'" in back.text
