"""Dialog fuer die Stapelverarbeitung eines Ordners."""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from py_seudo import batch, casefile


class BatchDialog(QDialog):
    """Ordner waehlen, Zuordnung ansehen, verarbeiten, offene Faelle uebernehmen."""

    def __init__(self, practice_ik: Optional[str] = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.practice_ik = practice_ik
        self.folder: Optional[Path] = None
        self.output: Optional[Path] = None
        self.cases: List[batch.BatchCase] = []
        #: Fall, den der Anwender im Hauptfenster pruefen moechte
        self.selected_case: Optional[batch.BatchCase] = None
        self._running = False
        self._cancel = False
        self.setWindowTitle("Stapelverarbeitung")
        self.resize(960, 560)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Verarbeitet alle Fälle eines Ordners. Zusammengehörige Dateien werden über Unterordner, "
            "Dateinamen und Kennungen im Text gefunden. Fälle mit offenen Stellen werden nicht geschrieben, "
            "sondern lassen sich einzeln im Hauptfenster prüfen."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        top = QHBoxLayout()
        self.folder_btn = QPushButton("📁 Ordner wählen...")
        self.folder_btn.clicked.connect(self._choose_folder)
        self.folder_label = QLabel("Kein Ordner gewählt")
        top.addWidget(self.folder_btn)
        top.addWidget(self.folder_label, 1)
        layout.addLayout(top)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Fall", "Dateien", "Ersetzungen", "Status", "Hinweis"])
        header = self.table.horizontalHeader()
        for col in (0, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        for col in (1, 4):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.itemDoubleClicked.connect(lambda _item: self._open_selected())
        layout.addWidget(self.table, 1)

        self.save_cases_box = QCheckBox("Zu jedem Fall eine Fallakte speichern (mit Ihrem Windows-Konto verschlüsselt)")
        self.save_cases_box.setEnabled(casefile.is_available())
        if not casefile.is_available():
            self.save_cases_box.setToolTip("Nur unter Windows verfügbar")
        layout.addWidget(self.save_cases_box)

        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton("✨ Verarbeiten...")
        self.start_btn.setObjectName("PrimaryButton")
        self.start_btn.clicked.connect(self._start)
        self.open_btn = QPushButton("🔎 Im Hauptfenster prüfen")
        self.open_btn.clicked.connect(self._open_selected)
        self.output_btn = QPushButton("📂 Ausgabeordner öffnen")
        self.output_btn.clicked.connect(self._open_output)
        self.close_btn = QPushButton("Schließen")
        self.close_btn.clicked.connect(self.reject)
        for b in (self.start_btn, self.open_btn, self.output_btn):
            buttons.addWidget(b)
        buttons.addStretch()
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)
        self._update_buttons()

    # ------------------------------------------------------------------

    def _update_buttons(self) -> None:
        case = self._current_case()
        self.folder_btn.setEnabled(not self._running)
        self.start_btn.setEnabled(not self._running and any(c.status == batch.STATUS_WAITING for c in self.cases))
        self.open_btn.setEnabled(not self._running and case is not None and case.status != batch.STATUS_FAILED)
        self.output_btn.setEnabled(not self._running and self.output is not None)
        self.close_btn.setText("Abbrechen" if self._running else "Schließen")

    def _current_case(self) -> Optional[batch.BatchCase]:
        row = self.table.currentRow()
        return self.cases[row] if self.table.selectedItems() and 0 <= row < len(self.cases) else None

    def _choose_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Ordner mit Fällen auswählen")
        if name:
            self.load_folder(Path(name))

    def load_folder(self, folder: Path) -> None:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            cases = batch.build_cases(folder)
        except (OSError, ValueError) as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Ordner nicht lesbar", str(exc))
            return
        QApplication.restoreOverrideCursor()
        self.folder, self.cases, self.output = folder, cases, None
        self.folder_label.setText(str(folder))
        self.summary.setText(f"{len(cases)} Fall/Fälle gefunden." if cases else "Keine Dateien gefunden.")
        self.table.setRowCount(len(cases))
        for row in range(len(cases)):
            self._fill_row(row)
        self._update_buttons()

    def _fill_row(self, row: int) -> None:
        c = self.cases[row]
        files = ", ".join(str(p.relative_to(self.folder)) if self.folder else p.name for p in c.files)
        values = (c.name, files, str(c.replacements or ""), c.status, "; ".join(v for v in (c.message, c.hint) if v))
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            self.table.setItem(row, col, item)

    def _start(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Zielordner auswählen")
        if name:
            self.run(Path(name))

    def run(self, target: Path) -> None:
        self._running, self._cancel = True, False
        self._update_buttons()

        def progress(case: batch.BatchCase) -> bool:
            self._fill_row(case.number - 1)
            self.summary.setText(f"{case.number} von {len(self.cases)} verarbeitet …")
            QApplication.processEvents()
            return not self._cancel

        try:
            self.output = batch.run_batch(
                self.cases, target, self.practice_ik, self.save_cases_box.isChecked(), progress)
        except OSError as exc:
            QMessageBox.critical(self, "Fehler", f"Stapel konnte nicht verarbeitet werden:\n{exc}")
        finally:
            self._running = False
        count = {s: sum(c.status == s for c in self.cases)
                 for s in (batch.STATUS_DONE, batch.STATUS_OPEN, batch.STATUS_FAILED, batch.STATUS_WAITING)}
        self.summary.setText(
            ", ".join(f"{n} {s}" for s, n in count.items() if n)
            + ". Namen ohne Anrede oder Bezeichnung erkennt das Programm nicht sicher: "
              "Bitte die E-Mails vor der Weitergabe durchsehen.")
        self._update_buttons()

    def _open_selected(self) -> None:
        case = self._current_case()
        if case is None or self._running or case.status == batch.STATUS_FAILED:
            return
        self.selected_case = case
        self.accept()

    def _open_output(self) -> None:
        if self.output:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output)))

    def reject(self) -> None:
        if self._running:
            self._cancel = True
            return
        super().reject()
