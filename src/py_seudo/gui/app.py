"""Main Application Window for py-seudo with Light/Dark mode, drag & drop, and tabs."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent, QIcon
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from py_seudo import casefile
from py_seudo.batch import BatchCase
from py_seudo.engine import PseudoEngine
from py_seudo.export_paths import output_names, planned_outputs, write_outputs
from py_seudo.gui.batch_dialog import BatchDialog
from py_seudo.gui.diff_widget import DiffWidget
from py_seudo.gui.english_tab import EnglishTabWidget
from py_seudo.gui.mapping_widget import MappingWidget
from py_seudo.gui.reverse_tab import ReverseTabWidget
from py_seudo.gui.theme import DARK_THEME, LIGHT_THEME
from py_seudo.loaders import KIND_ORDER, LoadedFile, UnreadableInput, read_input
from py_seudo.models import AnonymizationResult, CaseState, MappingEntry
from py_seudo.verify import recheck
from py_seudo.samples import (
    SAMPLE_EMAIL,
    SAMPLE_EMAIL_REJECTION,
    SAMPLE_ESOL,
    SAMPLE_ESOL_WITH_ERRORS,
)


def app_icon_path() -> Optional[Path]:
    """Return the first existing path to py-seudo.ico (frozen, wheel, source, cwd)."""
    candidates: list[Path] = []
    if meipass := getattr(sys, "_MEIPASS", None):
        candidates.append(Path(meipass) / "assets" / "py-seudo.ico")
    here = Path(__file__).resolve()
    candidates.append(here.parents[1] / "assets" / "py-seudo.ico")
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "assets" / "py-seudo.ico")
    candidates.append(Path.cwd() / "assets" / "py-seudo.ico")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_app_icon() -> QIcon:
    """Load the application QIcon, or return a null QIcon if unavailable."""
    icon_path = app_icon_path()
    return QIcon(str(icon_path)) if icon_path is not None else QIcon()


class FileDropBox(QGroupBox):
    """File selection card with drag and drop support."""

    def __init__(self, title: str, file_filters: str, parent: QWidget | None = None):
        super().__init__(title, parent)
        self.file_filters = file_filters
        self.file_path: Optional[Path] = None
        self.file_content: str = ""
        #: Leitet eine Datei, die ins falsche Feld gezogen wurde, in das richtige.
        self.router: Optional[Callable[["FileDropBox", LoadedFile], bool]] = None
        self.setAcceptDrops(True)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 14, 12, 10)
        layout.setSpacing(8)

        self.path_label = QLabel("Keine Datei ausgewählt (Hierher ziehen oder durchsuchen)")
        self.path_label.setObjectName("PathLabelEmpty")

        self.browse_btn = QPushButton("📁 Durchsuchen...")
        self.browse_btn.clicked.connect(self._browse)

        self.clear_btn = QPushButton("✕")
        self.clear_btn.setObjectName("ClearButton")
        self.clear_btn.setToolTip("Datei entfernen")
        self.clear_btn.setFixedSize(32, 30)
        self.clear_btn.clicked.connect(self.clear)
        self.clear_btn.setEnabled(False)

        layout.addWidget(self.path_label, 1)
        layout.addWidget(self.browse_btn)
        layout.addWidget(self.clear_btn)

    def _browse(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, f"{self.title()} auswählen", "", self.file_filters
        )
        if file_path:
            self.load_file(Path(file_path))

    def load_file(self, path: Path) -> None:
        try:
            loaded = read_input(path)
            if self.router is not None and self.router(self, loaded):
                return
            content = loaded.text

            self.file_path = path
            self.file_content = content
            self.path_label.setText(f"✓ {path.name} ({len(content)} Zeichen)")
            self.path_label.setObjectName("PathLabelLoaded")
            self.path_label.style().unpolish(self.path_label)
            self.path_label.style().polish(self.path_label)
            self.clear_btn.setEnabled(True)
        except UnreadableInput as e:
            QMessageBox.warning(self, "Datei nicht unterstützt", str(e))
        except Exception as e:
            QMessageBox.critical(self, "Fehler beim Lesen", f"Konnte Datei nicht öffnen:\n{e}")

    def set_direct_text(self, name: str, text: str) -> None:
        self.file_path = Path(name)
        self.file_content = text
        self.path_label.setText(f"✓ {name} (Demo-Datensatz, {len(text)} Zeichen)")
        self.path_label.setObjectName("PathLabelDemo")
        self.path_label.style().unpolish(self.path_label)
        self.path_label.style().polish(self.path_label)
        self.clear_btn.setEnabled(True)

    def clear(self) -> None:
        self.file_path = None
        self.file_content = ""
        self.path_label.setText("Keine Datei ausgewählt (Hierher ziehen oder durchsuchen)")
        self.path_label.setObjectName("PathLabelEmpty")
        self.path_label.style().unpolish(self.path_label)
        self.path_label.style().polish(self.path_label)
        self.clear_btn.setEnabled(False)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if urls:
            path = Path(urls[0].toLocalFile())
            if path.is_file():
                self.load_file(path)


class MainWindow(QMainWindow):
    """Main Application Window for py-seudo."""

    def __init__(self):
        super().__init__()
        self.is_dark_mode = True
        self.engine = PseudoEngine()
        self.current_result: Optional[AnonymizationResult] = None

        # Geoeffnete Fallakte. case_state ist der gespeicherte Stand und damit der
        # Ausgangspunkt fuer jeden Lauf -- mehrfaches Anonymisieren zaehlt nicht weiter.
        self.case_path: Optional[Path] = None
        self.case_state: Optional[CaseState] = None
        self._case_dirty = False

        # Nach manuellen Aenderungen Report und Pruefung nicht bei jedem
        # Tastendruck neu rechnen, sondern kurz nach der letzten Eingabe.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(400)
        self._refresh_timer.timeout.connect(self.refresh_after_change)

        self.setWindowTitle("py-seudo – DSGVO-Abrechnungsanonymisierung (§ 302 SGB V)")
        icon = load_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)
        self.resize(1200, 800)

        self._init_ui()
        self._apply_theme()

    def _init_ui(self) -> None:
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(16, 14, 16, 14)
        main_layout.setSpacing(12)

        # 1. Header Bar
        header = QHBoxLayout()
        header.setSpacing(12)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        app_title = QLabel("py-seudo")
        app_title.setObjectName("AppTitle")
        app_subtitle = QLabel("DSGVO-konforme Pseudonymisierung von ESOL-Abrechnungen und Kassen-Rückmeldungen")
        app_subtitle.setObjectName("AppSubtitle")
        title_box.addWidget(app_title)
        title_box.addWidget(app_subtitle)
        header.addLayout(title_box)

        header.addStretch()

        # Demo Data Button
        self.demo_btn = QPushButton("📁 Beispieldaten laden")
        self.demo_btn.setToolTip("Lädt realistische § 302 Testabrechnung und Fehlere-Mail")
        self.demo_btn.clicked.connect(self._load_demo_data)
        header.addWidget(self.demo_btn)

        # Demo Data with Errors Button
        self.demo_errors_btn = QPushButton("⚠️ Demo mit Fehlern")
        self.demo_errors_btn.setToolTip("Lädt Testabrechnung mit fehlerhafter IK, KVNR und Belegnummer zur Fehler-Spiegelung")
        self.demo_errors_btn.clicked.connect(self._load_demo_errors)
        header.addWidget(self.demo_errors_btn)

        # Reset Button
        self.reset_btn = QPushButton("🔄 Zurücksetzen")
        self.reset_btn.clicked.connect(self._reset_all)
        header.addWidget(self.reset_btn)

        # Dark/Light Mode Toggle
        self.theme_btn = QPushButton("☀️ Light Mode")
        self.theme_btn.clicked.connect(self._toggle_theme)
        header.addWidget(self.theme_btn)

        main_layout.addLayout(header)

        # 2. File Selection Cards
        file_row = QHBoxLayout()
        file_row.setSpacing(12)

        self.esol_box = FileDropBox(
            "1. ESOL-Abrechnungsdatei (keine Endungseinschränkung)",
            "Alle Dateien (*);;Alle Dateien (*.*);;ESOL / EDIFACT Dateien (*.esol *.txt *.edi *.org)",
        )
        self.email_box = FileDropBox(
            "2. Rückmeldungsemail der Kasse",
            "Rückmeldungen (*.eml *.msg *.txt *.pdf);;Alle Dateien (*.*)",
        )
        self.order_box = FileDropBox(
            "3. Auftragsdatei (optional)",
            "Alle Dateien (*);;Auftragsdateien (*.auf)",
        )
        for drop_box in (self.esol_box, self.email_box, self.order_box):
            drop_box.router = self._route_file

        file_row.addWidget(self.esol_box, 1)
        file_row.addWidget(self.email_box, 1)
        main_layout.addLayout(file_row)

        # Zweite Zeile: Auftragsdatei und Fallakte (Zuordnungen fuer
        # Korrekturlieferung und Rueckuebersetzung)
        case_box = QGroupBox("4. Fallakte (optional)")
        case_row = QHBoxLayout(case_box)
        case_row.setContentsMargins(12, 14, 12, 10)
        case_row.setSpacing(8)
        self.case_label = QLabel()
        case_row.addWidget(self.case_label, 1)
        self.open_case_btn = QPushButton("📂 Fallakte öffnen...")
        self.open_case_btn.setToolTip("Gespeicherte Zuordnungen laden: gleiche Pseudonyme für eine Korrekturlieferung")
        self.open_case_btn.clicked.connect(self._open_case)
        case_row.addWidget(self.open_case_btn)
        self.save_case_btn = QPushButton("🔐 Fallakte speichern...")
        self.save_case_btn.setToolTip("Zuordnungen verschlüsselt speichern, nur mit diesem Windows-Konto lesbar")
        self.save_case_btn.clicked.connect(self._save_case)
        case_row.addWidget(self.save_case_btn)

        second_row = QHBoxLayout()
        second_row.setSpacing(12)
        second_row.addWidget(self.order_box, 1)
        second_row.addWidget(case_box, 1)
        main_layout.addLayout(second_row)

        # 3. Action and Options Bar
        action_bar = QHBoxLayout()
        action_bar.setSpacing(10)

        # Optional Praxis-IK Override
        action_bar.addWidget(QLabel("Praxis-IK (optional):"))
        self.ik_override_input = QLineEdit()
        self.ik_override_input.setPlaceholderText("Wird automatisch erkannt")
        self.ik_override_input.setMaximumWidth(170)
        self.ik_override_input.setToolTip(
            "Falls leer, wird das Praxis-IK automatisch aus dem UNB/FKT-Segment ermittelt."
        )
        action_bar.addWidget(self.ik_override_input)

        action_bar.addSpacing(15)

        # Primary Anonymize Button
        self.anonymize_btn = QPushButton("✨ Anonymisieren")
        self.anonymize_btn.setObjectName("PrimaryButton")
        self.anonymize_btn.clicked.connect(self._run_anonymization)
        action_bar.addWidget(self.anonymize_btn)

        self.batch_btn = QPushButton("🗂️ Stapel...")
        self.batch_btn.setToolTip("Alle Fälle eines Ordners in einem Lauf anonymisieren")
        self.batch_btn.clicked.connect(self._open_batch)
        action_bar.addWidget(self.batch_btn)

        action_bar.addStretch()

        # Save Anonymized Files Button
        self.save_files_btn = QPushButton("💾 Anonymisierte Dateien speichern...")
        self.save_files_btn.setObjectName("SuccessButton")
        self.save_files_btn.setEnabled(False)
        self.save_files_btn.clicked.connect(self._save_anonymized_files)
        action_bar.addWidget(self.save_files_btn)

        main_layout.addLayout(action_bar)

        # 4. Results Tabs
        self.tabs = QTabWidget()

        # Tab 1: ESOL Diff
        self.esol_diff = DiffWidget("ESOL Abrechnungsdatei (§ 302 SGB V)")
        self.tabs.addTab(self.esol_diff, "📄 ESOL Abrechnungsdatei")

        # Tab 2: Email Diff
        self.email_diff = DiffWidget("Rückmeldungsemail der Krankenkasse")
        self.tabs.addTab(self.email_diff, "✉️ Rückmeldungsemail")

        # Tab 3: Mapping Inspector
        self.mapping_widget = MappingWidget()
        self.mapping_widget.mapping_updated.connect(self._on_mapping_updated)
        self.mapping_widget.mapping_added.connect(self._on_mapping_added)
        self.mapping_widget.suspicions_acknowledged.connect(self.acknowledge_suspicions)
        self.tabs.addTab(self.mapping_widget, "🔍 Ersetzungs-Protokoll & Mappings")

        # Tab 4: English Developer Report & Translation
        self.english_tab = EnglishTabWidget()
        self.english_tab.report_edited.connect(self._on_english_report_edited)
        self.tabs.addTab(self.english_tab, "🇬🇧 Englisch (Summary & E-Mail)")

        # Tab 5: Auftragsdatei -- erscheint nur, wenn eine geladen ist
        self.order_diff = DiffWidget("Auftragsdatei")
        self.order_diff.text_edited.connect(self._on_order_text_edited)
        self.tabs.addTab(self.order_diff, "📋 Auftragsdatei")
        self.tabs.setTabVisible(self.tabs.indexOf(self.order_diff), False)

        # Tab 6: Rueckuebersetzung
        self.reverse_tab = ReverseTabWidget()
        self.reverse_tab.mapping_source = self._current_mappings
        self.tabs.addTab(self.reverse_tab, "↩️ Rückübersetzung")

        # Connect text_edited signals from diff previews
        self.esol_diff.text_edited.connect(self._on_esol_text_edited)
        self.email_diff.text_edited.connect(self._on_email_text_edited)

        main_layout.addWidget(self.tabs, 1)

        for widget in (self.esol_diff, self.email_diff, self.order_diff, self.english_tab):
            widget.export_guard = self.ensure_export_allowed

        # 5. Status Bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Bereit. Bitte ESOL-Datei und/oder Rückmeldungsemail auswählen.")
        self._update_case_ui()

    def _toggle_theme(self) -> None:
        self.is_dark_mode = not self.is_dark_mode
        self._apply_theme()

    def _apply_theme(self) -> None:
        if self.is_dark_mode:
            self.setStyleSheet(DARK_THEME)
            self.theme_btn.setText("☀️ Light Mode")
        else:
            self.setStyleSheet(LIGHT_THEME)
            self.theme_btn.setText("🌙 Dark Mode")
        self.mapping_widget.update_theme(self.is_dark_mode)
        self.english_tab.update_theme(self.is_dark_mode)

    def _load_demo_data(self) -> None:
        self.esol_box.set_direct_text("demo_ESOL0001.txt", SAMPLE_ESOL)
        self.email_box.set_direct_text("demo_rueckmeldung.eml", SAMPLE_EMAIL)
        self.status_bar.showMessage("Realistische Beispieldaten geladen. Klicke auf 'Anonymisieren'!")

    def _load_demo_errors(self) -> None:
        self.esol_box.set_direct_text("demo_ESOL0099_fehler.txt", SAMPLE_ESOL_WITH_ERRORS)
        self.email_box.set_direct_text("demo_rueckweisung_email.eml", SAMPLE_EMAIL_REJECTION)
        self.status_bar.showMessage("Beispieldaten mit Abrechnungsfehlern geladen. Klicke auf 'Anonymisieren & Prüfen'!")

    # ------------------------------------------------------------------
    # Fallakte
    # ------------------------------------------------------------------

    def _current_mappings(self) -> List[MappingEntry]:
        if self.current_result is not None:
            return self.current_result.mappings
        return self.case_state.mappings if self.case_state else []

    def _update_case_ui(self) -> None:
        if self.case_path is None:
            self.case_label.setText("Keine Fallakte geöffnet")
        else:
            self.case_label.setText(f"Fall: {self.case_path.stem}{' *' if self._case_dirty else ''}")
        self.case_label.setToolTip(str(self.case_path or ""))
        self.save_case_btn.setEnabled(self.current_result is not None)

    def _mark_case_dirty(self) -> None:
        self._case_dirty = self.case_path is not None
        self._update_case_ui()

    def _may_leave_case(self) -> bool:
        """Bei geoeffneter Fallakte mit neuen Zuordnungen vor dem Verwerfen fragen."""
        if not (self.case_path and self._case_dirty and self.current_result):
            return True
        reply = QMessageBox.question(
            self,
            "Fallakte speichern?",
            f"Die Fallakte „{self.case_path.stem}“ hat neue Zuordnungen. Speichern?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            return self._store_case(self.case_path)
        return reply == QMessageBox.StandardButton.No

    def _open_case(self) -> None:
        if not self._may_leave_case():
            return
        name, _ = QFileDialog.getOpenFileName(
            self, "Fallakte öffnen", str(casefile.default_dir()), f"Fallakten (*{casefile.SUFFIX})")
        if name:
            self.load_case(Path(name))

    def load_case(self, path: Path) -> bool:
        try:
            state = casefile.load(path)
        except (OSError, casefile.CaseFileError) as e:
            QMessageBox.critical(self, "Fallakte nicht lesbar", str(e))
            return False
        self._clear_results()
        self.case_path, self.case_state, self._case_dirty = path, state, False
        self._update_case_ui()
        self.status_bar.showMessage(
            f"✓ Fallakte geöffnet: {len(state.mappings)} Zuordnungen. Neue Dateien erhalten dieselben "
            "Pseudonyme, Antworten lassen sich im Reiter 'Rückübersetzung' zurückführen.")
        return True

    def _save_case(self) -> None:
        if not self.current_result:
            return
        if not casefile.is_available():
            QMessageBox.information(
                self, "Nur unter Windows", "Fallakten werden mit dem Windows-Konto verschlüsselt.")
            return
        path = self.case_path
        if path is None:
            folder = casefile.default_dir()
            folder.mkdir(parents=True, exist_ok=True)
            name, _ = QFileDialog.getSaveFileName(
                self, "Fallakte speichern", str(casefile.free_name(folder, "fall")),
                f"Fallakten (*{casefile.SUFFIX})")
            if not name:
                return
            path = Path(name)
        self._store_case(path)

    def _store_case(self, path: Path) -> bool:
        if not self.current_result:
            return False
        if self._refresh_timer.isActive():
            self.refresh_after_change()
        state = self.current_result.case_state()
        try:
            path = casefile.save(state, path)
        except (OSError, casefile.CaseFileError) as e:
            QMessageBox.critical(self, "Fallakte nicht gespeichert", str(e))
            return False
        self.case_path, self.case_state, self._case_dirty = path, state, False
        self._update_case_ui()
        self.status_bar.showMessage(f"✓ Fallakte verschlüsselt gespeichert: {path}")
        return True

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._may_leave_case():
            event.accept()
        else:
            event.ignore()

    # ------------------------------------------------------------------
    # Dateien zuordnen, Stapel
    # ------------------------------------------------------------------

    def _route_file(self, box: FileDropBox, loaded: LoadedFile) -> bool:
        """Auftragsdatei und Abrechnung sind am Inhalt sicher zu unterscheiden."""
        if loaded.kind == KIND_ORDER and box is not self.order_box:
            self.order_box.load_file(loaded.path)
            self.status_bar.showMessage("Auftragsdatei erkannt und in das passende Feld geladen.")
            return True
        if box is self.order_box and loaded.kind != KIND_ORDER:
            raise UnreadableInput(
                f"„{loaded.path.name}“ ist keine Auftragsdatei (erwartet: 348 Stellen, Beginn 500000).")
        return False

    def _open_batch(self) -> None:
        dialog = BatchDialog(self.ik_override_input.text().strip() or None, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_case:
            self.open_batch_case(dialog.selected_case)

    def open_batch_case(self, case: BatchCase) -> None:
        """Fall aus dem Stapel laden und anonymisieren, um offene Stellen zu pruefen."""
        if not self._reset_all():
            return
        if case.esol:
            self.esol_box.load_file(case.esol)
        if case.order:
            self.order_box.load_file(case.order)
        if case.emails:
            self.email_box.load_file(case.emails[0])
        self._run_anonymization()
        if len(case.emails) > 1:
            QMessageBox.information(
                self, "Weitere E-Mails",
                f"Der Fall hat {len(case.emails)} E-Mails, geladen ist die erste. Für die weiteren bitte "
                "die Fallakte speichern und die nächste E-Mail in demselben Fall laden:\n\n"
                + "\n".join(f"• {p.name}" for p in case.emails[1:]))

    def _clear_results(self) -> None:
        self.esol_diff.set_content("", "")
        self.email_diff.set_content("", "")
        self.order_diff.set_content("", "")
        self.tabs.setTabVisible(self.tabs.indexOf(self.order_diff), False)
        self.mapping_widget.set_mappings(AnonymizationResult())
        self.english_tab.set_result(None)
        self.reverse_tab.clear()
        self.save_files_btn.setEnabled(False)
        self.current_result = None

    def _reset_all(self) -> bool:
        if not self._may_leave_case():
            return False
        self.esol_box.clear()
        self.email_box.clear()
        self.order_box.clear()
        self.ik_override_input.clear()
        self._clear_results()
        self.case_path, self.case_state, self._case_dirty = None, None, False
        self._update_case_ui()
        self.status_bar.showMessage("Zurückgesetzt. Bereit für neue Dateien.")
        return True

    def _run_anonymization(self) -> None:
        esol_text = self.esol_box.file_content
        email_text = self.email_box.file_content
        order_text = self.order_box.file_content

        if not (esol_text.strip() or email_text.strip() or order_text.strip()):
            QMessageBox.warning(
                self,
                "Keine Daten vorhanden",
                "Bitte wählen Sie mindestens eine ESOL-Datei oder eine Rückmeldungsemail aus,\n"
                "oder klicken Sie auf 'Beispieldaten laden'.",
            )
            return

        specified_ik = self.ik_override_input.text().strip() or None
        self.engine = PseudoEngine(specified_practice_ik=specified_ik)

        try:
            result = self.engine.process(
                esol_text=esol_text, email_text=email_text, order_text=order_text, prior=self.case_state)
            self.current_result = result
            self._mark_case_dirty()
            self.reverse_tab.clear()

            # Update tabs
            self.esol_diff.set_content(result.original_esol, result.anonymized_esol)
            self.email_diff.set_content(result.original_email, result.anonymized_email)
            self.order_diff.set_content(result.original_order, result.anonymized_order)
            self.tabs.setTabVisible(self.tabs.indexOf(self.order_diff), bool(result.anonymized_order))
            self.mapping_widget.set_mappings(result)
            self.english_tab.set_result(result)

            self.save_files_btn.setEnabled(True)

            total = result.total_replacements
            unique = len(result.used_mappings)
            base = (
                f"Anonymisierung abgeschlossen: {unique} eindeutige Entitäten "
                f"pseudonymisiert ({total} Gesamtersetzungen)."
            )
            if result.suspicions:
                # Nicht als Erfolg melden, solange etwas offen ist -- und den
                # Anwender direkt dorthin schicken, wo die Funde stehen.
                self.status_bar.showMessage(
                    f"⚠️ {base} {len(result.suspicions)} Stelle(n) mit möglichem Personenbezug "
                    f"offen – Export gesperrt, siehe Reiter 'Ersetzungs-Protokoll'."
                )
                self.tabs.setCurrentWidget(self.mapping_widget)
            else:
                self.status_bar.showMessage(f"✓ {base}")

        except Exception as e:
            QMessageBox.critical(self, "Fehler bei der Anonymisierung", f"Fehler aufgetreten:\n{e}")

    def _on_esol_text_edited(self, text: str) -> None:
        if self.current_result:
            self.current_result.anonymized_esol = text
            self.status_bar.showMessage("✏️ ESOL-Abrechnungsdatei manuell im Editor geändert.")
            self._refresh_timer.start()

    def _on_email_text_edited(self, text: str) -> None:
        if self.current_result:
            self.current_result.anonymized_email = text
            self.status_bar.showMessage(
                "✏️ Rückmeldungsemail manuell geändert – englischer Report wird neu erzeugt."
            )
            self._refresh_timer.start()

    def _on_order_text_edited(self, text: str) -> None:
        if self.current_result:
            self.current_result.anonymized_order = text
            self.status_bar.showMessage("✏️ Auftragsdatei manuell geändert.")
            self._refresh_timer.start()

    def _on_english_report_edited(self, text: str) -> None:
        if self.current_result:
            self.current_result.english_report = text
            self.status_bar.showMessage("✏️ Englischer Report manuell im Editor geändert.")
            # Nur neu pruefen -- den Report hier neu zu erzeugen wuerde die
            # Eingabe des Anwenders sofort wieder ueberschreiben.
            self._recheck_only()

    def _recheck_only(self) -> None:
        if not self.current_result:
            return
        recheck(self.current_result)
        self.mapping_widget.refresh_suspicions()

    def refresh_after_change(self) -> None:
        """Nach jeder Aenderung an ESOL, E-Mail oder Mappings aufrufen.

        Der englische Report wird lokal neu erzeugt (nie automatisch ueber
        eine Cloud-API), damit er keine Stellen enthaelt, die in den anderen
        Reitern bereits korrigiert wurden. Danach laeuft die Abschlusspruefung.
        """
        self._refresh_timer.stop()
        if not self.current_result:
            return
        self.current_result.anonymized_esol = self.esol_diff.get_anonymized_text()
        self.current_result.anonymized_email = self.email_diff.get_anonymized_text()
        self.current_result.anonymized_order = self.order_diff.get_anonymized_text()
        self.english_tab.show_local_report()
        self._recheck_only()

    def acknowledge_suspicions(self, texts: list) -> None:
        """Vom Anwender ausdruecklich freigegebene Stellen aus der Sperre nehmen."""
        if not self.current_result or not texts:
            return
        self.current_result.acknowledged.update(str(t) for t in texts)
        self._recheck_only()
        offen = len(self.current_result.suspicions)
        self.status_bar.showMessage(
            f"✓ {len(texts)} Stelle(n) freigegeben."
            + (f" Noch {offen} offen." if offen else " Keine offenen Stellen mehr.")
        )

    def _on_mapping_updated(self, original: str, old_pseudo: str, new_pseudo: str) -> None:
        """Propagate updated pseudonym from the mapping table to both preview widgets."""
        if not self.current_result:
            return

        c_esol = self.esol_diff.replace_text_globally(old_pseudo, new_pseudo)
        c_mail = self.email_diff.replace_text_globally(old_pseudo, new_pseudo)
        self.current_result.anonymized_esol = self.esol_diff.get_anonymized_text()
        self.current_result.anonymized_email = self.email_diff.get_anonymized_text()
        self.current_result.anonymized_order = self.order_diff.get_anonymized_text()

        total = c_esol + c_mail + self._replace_in_order(old_pseudo, new_pseudo)
        self._mark_case_dirty()
        self.refresh_after_change()
        self.status_bar.showMessage(
            f"✓ Pseudonym manuell geändert: '{old_pseudo}' → '{new_pseudo}' ({total} Vorkommen in Texten aktualisiert)."
        )

    def _on_mapping_added(self, entry: MappingEntry) -> None:
        """Apply newly added custom replacement across preview widgets and register in result."""
        if not self.current_result:
            return

        c_esol = self.esol_diff.replace_text_globally(entry.original, entry.pseudonym)
        c_mail = self.email_diff.replace_text_globally(entry.original, entry.pseudonym)
        entry.count = max(1, c_esol + c_mail + self._replace_in_order(entry.original, entry.pseudonym))
        self._mark_case_dirty()

        self.current_result.anonymized_esol = self.esol_diff.get_anonymized_text()
        self.current_result.anonymized_email = self.email_diff.get_anonymized_text()
        self.current_result.anonymized_order = self.order_diff.get_anonymized_text()
        self.current_result.mappings.append(entry)

        self.refresh_after_change()
        self.mapping_widget.set_mappings(self.current_result)
        self.status_bar.showMessage(
            f"✓ Neue Ersetzung hinzugefügt: '{entry.original}' → '{entry.pseudonym}' ({entry.count} Ersetzungen)."
        )

    def _replace_in_order(self, old: str, new: str) -> int:
        """Im Festsatz muss die Feldlaenge stimmen, sonst verschiebt sich der ganze Satz."""
        return self.order_diff.replace_text_globally(old.ljust(len(new)), new.ljust(len(old)))

    def ensure_export_allowed(self) -> bool:
        """Prueft den aktuellen Stand und sperrt die Weitergabe bei offenen Funden.

        Gilt fuer alle Wege nach draussen: Dateien speichern, Report einzeln
        exportieren, Zwischenablage-Knoepfe.
        """
        if not self.current_result:
            return False
        # Ausstehende Aktualisierung sofort ausfuehren und genau den Stand
        # pruefen, der gleich geschrieben wird -- inklusive englischem Report.
        if self._refresh_timer.isActive():
            self.refresh_after_change()
        self.current_result.anonymized_esol = self.esol_diff.get_anonymized_text()
        self.current_result.anonymized_email = self.email_diff.get_anonymized_text()
        self.current_result.anonymized_order = self.order_diff.get_anonymized_text()
        self.current_result.english_report = self.english_tab.get_report_text()
        recheck(self.current_result)
        self.mapping_widget.refresh_suspicions()

        # Harte Sperre: Solange eine Stelle offen ist, wird nichts geschrieben.
        # Aufloesen geht nur ueber Ersetzen oder ausdrueckliche Einzelfreigabe.
        if self.current_result.suspicions:
            anzahl = len(self.current_result.suspicions)
            vorschau = "\n".join(
                f"• Zeile {s.line}: {s.text}" for s in self.current_result.suspicions[:8]
            )
            if anzahl > 8:
                vorschau += f"\n… und {anzahl - 8} weitere"
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("Export gesperrt")
            box.setText(
                f"{anzahl} Stelle(n) mit möglichem Personenbezug sind noch offen. "
                f"Es wurde nichts gespeichert oder kopiert."
            )
            box.setInformativeText(vorschau)
            review_btn = box.addButton("Verdachtsfälle prüfen…", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Close)
            box.exec()
            if box.clickedButton() is review_btn:
                self.tabs.setCurrentWidget(self.mapping_widget)
                self.mapping_widget.open_suspicion_review()
            return False
        return True

    def _save_anonymized_files(self) -> None:
        if not self.current_result:
            return

        if not self.ensure_export_allowed():
            return

        target_dir = QFileDialog.getExistingDirectory(
            self, "Zielordner für anonymisierte Dateien auswählen"
        )
        if not target_dir:
            return

        dest = Path(target_dir)

        # Neutrale Dateinamen: Eingabedateien sind oft nach Patienten benannt.
        names = output_names(self.esol_box.file_path, self.email_box.file_path)
        planned = planned_outputs(self.current_result, dest, names)
        existing = [p for p in planned if p.exists()]
        if existing:
            reply = QMessageBox.question(
                self,
                "Dateien überschreiben?",
                "Im Zielordner existieren bereits:\n\n"
                + "\n".join(f"• {p.name}" for p in existing)
                + "\n\nÜberschreiben?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        try:
            saved_files = [p.name for p in write_outputs(self.current_result, dest, names)]

            QMessageBox.information(
                self,
                "Dateien gespeichert",
                f"Folgende anonymisierte Dateien wurden erfolgreich exportiert:\n\n"
                + "\n".join(f"• {f}" for f in saved_files)
                + f"\n\nIn den Ordner:\n{dest}",
            )
            self.status_bar.showMessage(f"✓ Dateien exportiert nach: {dest}")

        except Exception as e:
            QMessageBox.critical(self, "Fehler beim Speichern", f"Konnte Dateien nicht schreiben:\n{e}")
