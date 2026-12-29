"""Oberflaeche: Fallakte, Rueckuebersetzung, Auftragsdatei, Stapel."""
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from binary_samples import build_msg, build_order
from py_seudo import batch, casefile
from py_seudo.gui.app import MainWindow
from py_seudo.gui.batch_dialog import BatchDialog
from py_seudo.samples import SAMPLE_ESOL
from test_casefile import fake_dpapi  # noqa: F401 -- Fixture
from test_gui import qapp  # noqa: F401 -- Fixture


@pytest.fixture
def window(qapp):  # noqa: F811
    return MainWindow()


def test_case_round_trip_and_reverse(window, fake_dpapi, tmp_path: Path):  # noqa: F811
    window._load_demo_data()
    window._run_anonymization()
    before = window.current_result.anonymized_esol
    assert window._store_case(tmp_path / "fall")
    path = window.case_path
    window._reset_all()
    assert window.case_path is None and window._current_mappings() == []

    assert window.load_case(path)
    window.reverse_tab.input_edit.setPlainText("Fixed for Mustermann_1")
    window.reverse_tab.translate()
    assert window.reverse_tab.output_edit.toPlainText() == "Fixed for Mustermann"
    # Neuer Text: altes Ergebnis darf nicht stehen bleiben
    window.reverse_tab.input_edit.setPlainText("anders")
    assert window.reverse_tab.output_edit.toPlainText() == "" and not window.reverse_tab.save_btn.isEnabled()

    window._load_demo_data()
    window._run_anonymization()
    window._run_anonymization()  # zaehlt nicht weiter
    assert window.current_result.anonymized_esol == before


def test_unsaved_case_asks_before_reset(window, fake_dpapi, tmp_path: Path, monkeypatch):  # noqa: F811
    window._load_demo_data()
    window._run_anonymization()
    window._store_case(tmp_path / "fall")
    window._run_anonymization()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Cancel)
    assert window._reset_all() is False and window.current_result is not None
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    assert window._reset_all() is True


def test_order_file_is_routed_shown_and_exported(window, tmp_path: Path, monkeypatch):
    order = tmp_path / "ESOL0001.AUF"
    order.write_text(build_order(), encoding="latin-1")
    esol = tmp_path / "ESOL0001"
    esol.write_text(SAMPLE_ESOL, encoding="latin-1")
    window.esol_box.load_file(order)
    assert window.esol_box.file_content == "" and window.order_box.file_path == order
    window.esol_box.load_file(esol)
    window._run_anonymization()
    assert window.tabs.isTabVisible(window.tabs.indexOf(window.order_diff))

    # Pseudonym von Hand aendern: Satzlaenge bleibt
    old = next(m for m in window.current_result.mappings if m.original == "123456789").pseudonym
    window._on_mapping_updated("123456789", old, "99")
    assert len(window.current_result.anonymized_order) == 348

    out = tmp_path / "aus"
    out.mkdir()
    monkeypatch.setattr("py_seudo.gui.app.QFileDialog.getExistingDirectory", lambda *a, **k: str(out))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(window, "ensure_export_allowed", lambda: True)
    window._save_anonymized_files()
    assert len((out / "ESOL0001_anonymisiert.auf").read_bytes()) == 348


def test_wrong_file_in_order_box_is_rejected(window, tmp_path: Path, monkeypatch):
    seen = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: seen.append(a[2]))
    path = tmp_path / "x.txt"
    path.write_text("Hallo", encoding="utf-8")
    window.order_box.load_file(path)
    assert seen and window.order_box.file_content == ""


def test_msg_loads_into_email_box(window, tmp_path: Path):
    path = tmp_path / "a.msg"
    path.write_bytes(build_msg(subject="Test", body="Patient: Karl Lehnert"))
    window.email_box.load_file(path)
    window._run_anonymization()
    assert "Lehnert" not in window.current_result.anonymized_email


def test_batch_dialog(window, tmp_path: Path, monkeypatch):
    source = tmp_path / "ein"
    source.mkdir()
    (source / "ESOL0001").write_text(SAMPLE_ESOL, encoding="utf-8")
    (source / "mail.txt").write_text("Nummer 987654322 ist offen", encoding="utf-8")
    dialog = BatchDialog(parent=window)
    dialog.load_folder(source)
    assert dialog.table.rowCount() == 2 and dialog.start_btn.isEnabled()
    dialog.run(tmp_path / "aus")
    assert [c.status for c in dialog.cases] == [batch.STATUS_DONE, batch.STATUS_OPEN]
    dialog.table.selectRow(1)
    dialog._open_selected()
    window.open_batch_case(dialog.selected_case)
    assert window.current_result.suspicions
    assert casefile.SUFFIX == ".pseudofall"
