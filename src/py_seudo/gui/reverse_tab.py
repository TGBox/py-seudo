"""Reiter: Antworten der Entwickler auf echte Werte zurueckfuehren (nur lokal)."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from py_seudo.export_paths import is_synced_location
from py_seudo.loaders import read_input
from py_seudo.models import MappingEntry
from py_seudo.reverse import ReverseResult, reverse_text


class ReverseTabWidget(QWidget):
    """Links die Antwort mit Pseudonymen, rechts der Text mit Klardaten."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        #: Vom Hauptfenster gesetzt: liefert die Zuordnungen des aktuellen Falls.
        self.mapping_source: Callable[[], List[MappingEntry]] = lambda: []
        self.last_result: Optional[ReverseResult] = None
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        self.load_btn = QPushButton("📁 Antwort laden...")
        self.load_btn.setToolTip("E-Mail (.eml, .msg), Text, PDF oder korrigierte Abrechnungsdatei")
        self.load_btn.clicked.connect(self._browse)
        self.translate_btn = QPushButton("↩️ Zurückübersetzen")
        self.translate_btn.setObjectName("PrimaryButton")
        self.translate_btn.clicked.connect(self.translate)
        self.copy_btn = QPushButton("📋 Klartext kopieren")
        self.copy_btn.clicked.connect(self._copy)
        self.save_btn = QPushButton("💾 Klartext speichern...")
        self.save_btn.clicked.connect(self._save)
        bar.addWidget(self.load_btn)
        bar.addWidget(self.translate_btn)
        bar.addStretch()
        bar.addWidget(self.copy_btn)
        bar.addWidget(self.save_btn)
        layout.addLayout(bar)

        self.info_label = QLabel()
        self.info_label.setObjectName("SecurityBanner")
        self.info_label.setWordWrap(True)
        layout.addWidget(self.info_label)

        panes = QHBoxLayout()
        self.input_edit = QPlainTextEdit()
        self.input_edit.setPlaceholderText("Antwort der Entwickler hier einfügen oder laden")
        self.input_edit.textChanged.connect(self._invalidate)
        self.output_edit = QPlainTextEdit()
        self.output_edit.setReadOnly(True)
        for title, edit in (("Antwort (mit Pseudonymen)", self.input_edit),
                            ("⚠️ Klartext – enthält echte Daten, nicht weitergeben", self.output_edit)):
            column = QVBoxLayout()
            column.addWidget(QLabel(title))
            column.addWidget(edit)
            panes.addLayout(column, 1)
        layout.addLayout(panes, 1)
        self.clear()

    def clear(self) -> None:
        self.input_edit.clear()
        self._invalidate()

    def _invalidate(self) -> None:
        """Rechts darf nie das Ergebnis eines anderen Textes oder Falls stehen."""
        self.last_result = None
        self.output_edit.clear()
        self.copy_btn.setEnabled(False)
        self.save_btn.setEnabled(False)
        self.info_label.setText(
            "🔒 Die Rückübersetzung läuft nur auf diesem PC. Sie nutzt die Zuordnungen des aktuellen "
            "Falls oder der geöffneten Fallakte."
        )

    def _browse(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, "Antwort auswählen", "", "Alle Dateien (*);;E-Mails (*.eml *.msg *.txt);;PDF (*.pdf)")
        if name:
            self.load_file(Path(name))

    def load_file(self, path: Path) -> None:
        try:
            self.input_edit.setPlainText(read_input(path).text)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Datei nicht lesbar", str(exc))

    def translate(self) -> None:
        mappings = self.mapping_source()
        if not mappings:
            QMessageBox.information(
                self, "Kein Fall geöffnet",
                "Bitte zuerst die Fallakte öffnen oder den Fall anonymisieren.\n"
                "Ohne Zuordnungen lassen sich Pseudonyme nicht zurückführen.")
            return
        text = self.input_edit.toPlainText()
        if not text.strip():
            return
        result = reverse_text(text, mappings)
        self.last_result = result
        self.output_edit.setPlainText(result.text)
        self.copy_btn.setEnabled(True)
        self.save_btn.setEnabled(True)
        lines = [f"✓ {result.total} Stelle(n) zurückübersetzt."]
        if result.ambiguous:
            lines.append("⚠️ Nicht eindeutig, unverändert gelassen: " + "; ".join(
                f"{i.pseudonym} (Zeile {', '.join(map(str, i.lines[:5]))})" for i in result.ambiguous[:8]))
        if result.to_check:
            lines.append("🔎 Gewöhnliche Namen, bitte gegenlesen: " + "; ".join(
                f"{i.pseudonym} → {i.originals[0]}" for i in result.to_check[:8]))
        self.info_label.setText("\n".join(lines))

    def _copy(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard and self.last_result:
            clipboard.setText(self.last_result.text)

    def _save(self) -> None:
        if not self.last_result:
            return
        name, _ = QFileDialog.getSaveFileName(
            self, "Klartext speichern", "antwort_klartext.txt", "Textdatei (*.txt);;Alle Dateien (*)")
        if not name:
            return
        path = Path(name)
        if is_synced_location(path.parent):
            reply = QMessageBox.warning(
                self, "⚠️ Synchronisierter Speicherort",
                "Der gewählte Ordner wird vermutlich mit einer Cloud oder einem Netzlaufwerk synchronisiert. "
                "Die Datei enthält Klardaten und würde damit das Gerät verlassen.\n\nTrotzdem dort speichern?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if reply != QMessageBox.StandardButton.Yes:
                return
        try:
            path.write_text(self.last_result.text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Fehler beim Speichern", str(exc))
