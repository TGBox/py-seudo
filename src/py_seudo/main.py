"""Main entrypoint for py-seudo Desktop Application."""
from __future__ import annotations

import ctypes
import sys
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from py_seudo.gui.app import MainWindow, load_app_icon


def _set_windows_app_id(app_id: str = "py-seudo.py-seudo") -> None:
    """Assign an explicit AppUserModelID so Windows uses our taskbar icon."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except (AttributeError, OSError):
        pass


def main() -> int:
    """Launch the py-seudo Desktop Application."""
    _set_windows_app_id()

    # Enable High DPI scaling
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
        app.setApplicationName("py-seudo")
        app.setOrganizationName("py-seudo")

    icon = load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    window = MainWindow()
    window.show()

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
