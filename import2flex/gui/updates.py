"""In-app updates: background check, prompt, download with progress, install."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox, QProgressDialog, QWidget

from .. import APP_NAME, __version__, updater
from ..config import Config

log = logging.getLogger(__name__)

FIRST_CHECK_DELAY_MS = 20_000
RECHECK_EVERY_MS = 3 * 3600 * 1000


class UpdateController(QObject):
    """Owns the whole update flow. ``quit_for_update`` must exit the app."""

    _checked = Signal(object, object, bool)      # Release|None, error str|None, manual
    _progress = Signal(int, int)
    _downloaded = Signal(object, object)         # Path|None, error str|None
    statusChanged = Signal(str)
    availableChanged = Signal(object)            # Release|None

    def __init__(self, cfg: Config, parent_widget: QWidget,
                 is_busy: Callable[[], bool], quit_for_update: Callable[[], None],
                 notify: Callable[[str, str], None]):
        super().__init__(parent_widget)
        self.cfg = cfg
        self.parent_widget = parent_widget
        self.is_busy = is_busy
        self.quit_for_update = quit_for_update
        self.notify = notify
        self.available: updater.Release | None = None
        self._checking = False
        self._cancel_download: threading.Event | None = None
        self._progress_dialog: QProgressDialog | None = None
        self._pending_installer: Path | None = None

        self._checked.connect(self._on_checked)
        self._progress.connect(self._on_progress)
        self._downloaded.connect(self._on_downloaded)

        self._timer = QTimer(self, interval=RECHECK_EVERY_MS, timeout=self.maybe_auto_check)
        self._timer.start()
        QTimer.singleShot(FIRST_CHECK_DELAY_MS, self.maybe_auto_check)
        # Waits for running imports to finish before installing.
        self._wait_timer = QTimer(self, interval=10_000, timeout=self._install_when_idle)

    # ------------------------------------------------------------------ checking
    def maybe_auto_check(self) -> None:
        if not self.cfg.check_for_updates:
            return
        if time.time() - self.cfg.last_update_check < updater.CHECK_INTERVAL_SECONDS:
            return
        self.check(manual=False)

    def check(self, manual: bool = True) -> None:
        if self._checking:
            return
        self._checking = True
        self.statusChanged.emit("Checking for updates…")

        def work() -> None:
            try:
                self._checked.emit(updater.check(), None, manual)
            except updater.UpdateError as exc:
                self._checked.emit(None, str(exc), manual)
            except Exception as exc:  # never crash the app over an update check
                log.exception("Update check failed")
                self._checked.emit(None, str(exc), manual)

        threading.Thread(target=work, name="update-check", daemon=True).start()

    @Slot(object, object, bool)
    def _on_checked(self, rel, error, manual: bool) -> None:
        self._checking = False
        if error:
            log.warning("Update check failed: %s", error)
            self.statusChanged.emit("Couldn't check for updates.")
            if manual:
                QMessageBox.warning(self.parent_widget, APP_NAME, error)
            return
        self.cfg.last_update_check = time.time()
        self._save()
        if rel is None:
            self.available = None
            self.availableChanged.emit(None)
            self.statusChanged.emit(f"You have the latest version ({__version__}).")
            if manual:
                QMessageBox.information(self.parent_widget, APP_NAME,
                                        f"You're up to date - version {__version__} is the latest.")
            return
        self.available = rel
        self.statusChanged.emit(f"Version {rel.version} is available.")
        if not manual and rel.version == self.cfg.skipped_version:
            log.info("Update %s available but skipped by user", rel.version)
            return
        self.availableChanged.emit(rel)
        if not manual:
            # Don't pop a dialog up unasked - a notification and the tray menu item do.
            self.notify("Update available",
                        f"{APP_NAME} {rel.version} is ready to install. Click here to update.")
            return
        self.prompt(rel)

    # ------------------------------------------------------------------ prompt
    def prompt(self, rel: updater.Release | None = None) -> None:
        rel = rel or self.available
        if rel is None:
            return
        box = QMessageBox(self.parent_widget)
        box.setWindowTitle(f"{APP_NAME} update")
        box.setIcon(QMessageBox.Information)
        box.setText(f"<b>{APP_NAME} {rel.version}</b> is available - you have {__version__}.")
        can_install = rel.installable and updater.install_dir() is not None
        if can_install:
            box.setInformativeText("Install it now? Import2Flex will close, update, and reopen. "
                                   "Your settings are kept.")
        else:
            box.setInformativeText("Open the download page to get it.")
        if rel.notes.strip():
            box.setDetailedText(rel.notes.strip())
        install = box.addButton("Install now" if can_install else "Open download page",
                                QMessageBox.AcceptRole)
        box.addButton("Later", QMessageBox.RejectRole)
        skip = box.addButton("Skip this version", QMessageBox.DestructiveRole)
        box.setDefaultButton(install)
        box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        box.exec()
        clicked = box.clickedButton()
        if clicked is skip:
            self.cfg.skipped_version = rel.version
            self._save()
        elif clicked is install:
            if can_install:
                self.start_download(rel)
            else:
                QDesktopServices.openUrl(QUrl(rel.page_url))

    # ------------------------------------------------------------------ download
    def start_download(self, rel: updater.Release) -> None:
        if self._cancel_download is not None:
            return
        self._cancel_download = cancel = threading.Event()
        dlg = QProgressDialog(f"Downloading {APP_NAME} {rel.version}…", "Cancel", 0, 100,
                              self.parent_widget)
        dlg.setWindowTitle(f"{APP_NAME} update")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(cancel.set)
        dlg.show()
        self._progress_dialog = dlg

        def work() -> None:
            try:
                path = updater.download(rel, lambda d, t: self._progress.emit(d, t), cancel)
                self._downloaded.emit(path, None)
            except Exception as exc:
                self._downloaded.emit(None, str(exc))

        threading.Thread(target=work, name="update-download", daemon=True).start()

    @Slot(int, int)
    def _on_progress(self, done: int, total: int) -> None:
        dlg = self._progress_dialog
        if dlg is None:
            return
        if total:
            dlg.setMaximum(1000)
            dlg.setValue(int(done * 1000 / total))
            dlg.setLabelText(f"Downloading update… {done / 1e6:.1f} of {total / 1e6:.1f} MB")
        else:
            dlg.setMaximum(0)

    @Slot(object, object)
    def _on_downloaded(self, path, error) -> None:
        cancelled = self._cancel_download is not None and self._cancel_download.is_set()
        self._cancel_download = None
        if self._progress_dialog is not None:
            self._progress_dialog.close()
            self._progress_dialog = None
        if error:
            if not cancelled:
                log.error("Update download failed: %s", error)
                QMessageBox.warning(self.parent_widget, APP_NAME, error)
            return
        self._pending_installer = path
        self._install_when_idle()

    # ------------------------------------------------------------------ install
    def _install_when_idle(self) -> None:
        if self._pending_installer is None:
            self._wait_timer.stop()
            return
        if self.is_busy():
            if not self._wait_timer.isActive():
                self._wait_timer.start()
                self.statusChanged.emit("Update downloaded - installs when the current import finishes.")
                self.notify("Update ready",
                            "The update will install as soon as the current import finishes.")
            return
        self._wait_timer.stop()
        installer, self._pending_installer = self._pending_installer, None
        try:
            updater.launch_installer(installer)
        except Exception as exc:
            log.exception("Could not start installer")
            QMessageBox.warning(self.parent_widget, APP_NAME, f"Couldn't start the installer:\n{exc}")
            return
        log.info("Quitting so the installer can update the app")
        self.quit_for_update()

    def _save(self) -> None:
        try:
            self.cfg.save()
        except OSError as exc:
            log.warning("Could not save settings: %s", exc)
