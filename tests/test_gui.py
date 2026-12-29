"""Headless tests for PySide6 GUI components."""
import ctypes
import os
import sys
from types import SimpleNamespace
import pytest
from PySide6.QtWidgets import QApplication

from py_seudo.gui.app import MainWindow, app_icon_path, load_app_icon
from py_seudo.gui.diff_widget import DiffWidget
from py_seudo.gui.mapping_widget import MappingWidget
from py_seudo.engine import PseudoEngine
from py_seudo.main import _set_windows_app_id
from py_seudo.samples import SAMPLE_EMAIL, SAMPLE_ESOL


@pytest.fixture(scope="session")
def qapp():
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_main_window_creation(qapp):
    window = MainWindow()
    assert window.windowTitle().startswith("py-seudo")
    assert window.is_dark_mode is True
    assert window.esol_box is not None
    assert window.email_box is not None


def test_theme_toggle(qapp):
    window = MainWindow()
    assert window.is_dark_mode is True
    assert "Light Mode" in window.theme_btn.text()

    window._toggle_theme()
    assert window.is_dark_mode is False
    assert "Dark Mode" in window.theme_btn.text()

    window._toggle_theme()
    assert window.is_dark_mode is True


def test_load_demo_data_and_anonymize(qapp):
    window = MainWindow()
    window._load_demo_data()

    assert "demo_ESOL0001.txt" in window.esol_box.path_label.text()
    assert "demo_rueckmeldung.eml" in window.email_box.path_label.text()

    # Trigger anonymization
    window._run_anonymization()

    assert window.current_result is not None
    assert window.current_result.total_replacements > 0
    assert window.save_files_btn.isEnabled() is True

    # Check that diff widgets received content
    assert len(window.esol_diff.left_edit.toPlainText()) > 0
    assert len(window.esol_diff.right_edit.toPlainText()) > 0
    assert len(window.email_diff.left_edit.toPlainText()) > 0
    assert len(window.email_diff.right_edit.toPlainText()) > 0

    # Check that mapping table is populated
    assert window.mapping_widget.table.rowCount() > 0


def test_mapping_search_filter(qapp):
    window = MainWindow()
    window._load_demo_data()
    window._run_anonymization()

    total_rows = window.mapping_widget.table.rowCount()
    assert total_rows > 0

    # Filter for non-existent text
    window.mapping_widget._filter_mappings("NON_EXISTENT_QUERY_12345")
    assert window.mapping_widget.table.rowCount() == 0

    # Clear filter
    window.mapping_widget._filter_mappings("")
    assert window.mapping_widget.table.rowCount() == total_rows


def test_reset_all(qapp):
    window = MainWindow()
    window._load_demo_data()
    window._run_anonymization()

    assert window.current_result is not None
    window._reset_all()

    assert window.current_result is None
    assert window.esol_box.file_content == ""
    assert window.email_box.file_content == ""
    assert window.save_files_btn.isEnabled() is False
    assert window.mapping_widget.table.rowCount() == 0


def test_diff_widget_copy(qapp):
    diff = DiffWidget("Test")
    diff.set_content("Line 1\nLine 2", "Line 1\nLine 2 Modified")
    assert "1 geänderte" in diff.stats_label.text()
    diff._copy_anonymized()
    clipboard = QApplication.clipboard()
    if clipboard:
        assert clipboard.text() == "Line 1\nLine 2 Modified"


def test_app_icon_discovery_and_window_icon(qapp):
    icon_path = app_icon_path()
    assert icon_path is not None
    assert icon_path.is_file()
    assert icon_path.name == "py-seudo.ico"

    icon = load_app_icon()
    assert icon.isNull() is False

    window = MainWindow()
    assert window.windowIcon().isNull() is False


def test_app_icon_path_prefers_meipass(monkeypatch, tmp_path):
    meipass_icon = tmp_path / "assets" / "py-seudo.ico"
    meipass_icon.parent.mkdir(parents=True)
    meipass_icon.write_bytes(b"ico")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert app_icon_path() == meipass_icon


def test_set_windows_app_id(monkeypatch):
    calls: list[str] = []

    def fake_set(app_id: str) -> None:
        calls.append(app_id)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            shell32=SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=fake_set)
        ),
        raising=False,
    )

    _set_windows_app_id()
    assert calls == ["py-seudo.py-seudo"]

    def failing_set(app_id: str) -> None:
        raise OSError("boom")

    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            shell32=SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=failing_set)
        ),
        raising=False,
    )

    _set_windows_app_id()

