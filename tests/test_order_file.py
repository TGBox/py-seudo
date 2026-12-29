"""Auftragsdatei: Praxisbezug ersetzen, Festsatz erhalten."""
import pytest

from binary_samples import build_order
from py_seudo.engine import PseudoEngine
from py_seudo.reverse import reverse_text
from py_seudo.samples import SAMPLE_ESOL


def test_order_uses_same_pseudonym_as_billing_file():
    order = build_order(email="abrechnung@sonnenschein-therapie.de", packages="01")
    result = PseudoEngine().process(SAMPLE_ESOL, order_text=order)
    out = result.anonymized_order
    ik = next(m.pseudonym for m in result.mappings if m.original == "123456789")
    assert len(out) == 348
    assert out[32:47].strip() == out[47:62].strip() == ik
    assert out[62:92] == order[62:92]  # Kasse bleibt
    assert out[104:115] == f"SL{ik[2:8]}S02"
    assert out[274:344].strip() == "kontakt@beispiel.invalid"
    assert out[115:246] == order[115:246] and out[346:] == "01"  # technische Angaben
    assert result.suspicions == []
    assert reverse_text(out, result.mappings).text == order


def test_order_alone_and_trailing_newline():
    order = build_order() + "\n"
    out = PseudoEngine().process(order_text=order).anonymized_order
    assert len(out) == 349 and out.endswith("\n")
    assert "123456789" not in out and "345678" not in out[104:115]


def test_order_info_field_with_name_is_reported():
    result = PseudoEngine().process(SAMPLE_ESOL, order_text=build_order(info="Rueckfrage Blumenthal"))
    assert len(result.anonymized_order) == 348
    assert any("Blumenthal" in s.text for s in result.suspicions)


def test_unusual_file_name_and_wrong_length_are_reported():
    result = PseudoEngine().process(order_text=build_order(file_name="BLUMENTHAL"))
    assert any(s.text == "BLUMENTHAL" for s in result.suspicions)
    short = build_order()[:300]
    result = PseudoEngine().process(order_text=short)
    assert len(result.anonymized_order) == 300
    assert any("300 statt 348" in s.reason for s in result.suspicions)


def test_leftover_between_fixed_fields_is_found():
    order = build_order()
    order = order[:115] + "0123456789" + order[125:]  # IK ohne Wortgrenze in einem Datumsfeld
    result = PseudoEngine().process(SAMPLE_ESOL, order_text=order)
    assert any("Auftragsdatei" in s.reason for s in result.suspicions)


def test_mixed_up_files_are_rejected():
    with pytest.raises(ValueError, match="Auftragsdatei"):
        PseudoEngine().process(esol_text=build_order())
    with pytest.raises(ValueError, match="Aufbau"):
        PseudoEngine().process(order_text="irgendwas")
