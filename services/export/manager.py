# services/export/manager.py
"""Pengelola siklus hidup worker ekspor dan dialog progres lintas-tab."""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from .dialogs import ExportDialogs

logger = logging.getLogger(__name__)


class ExportManager(QObject):
    """Mengelola satu proses ekspor aktif untuk satu tab.

    Semua worker memakai kontrak sinyal ``progress_changed``, ``succeeded``,
    dan ``failed`` dari :class:`ExportWorker`.
    """

    _active_workers = set()
    _shutdown_hook_installed = False

    def __init__(self, parent=None, button=None):
        super().__init__(parent)
        self.parent = parent
        self.button = button
        self.worker = None
        self.progress = None
        self._on_success = None
        self._on_error = None
        self._on_finished = None

    def set_button(self, button):
        self.button = button

    @property
    def is_running(self):
        # Tetap dianggap aktif sampai sinyal finished diproses di thread GUI.
        # Ini mencegah worker baru menimpa state manager pada jeda queued-signal.
        return self.worker is not None

    def start(
        self,
        worker,
        *,
        title,
        initial_message,
        maximum=0,
        cancellable=False,
        on_success=None,
        on_error=None,
        on_finished=None,
    ):
        if self.is_running:
            return False
        if worker is None:
            raise ValueError("Worker ekspor tidak tersedia.")

        self.worker = worker
        self.progress = ExportDialogs.buat_progress(
            self.parent,
            title,
            initial_message,
            maximum=maximum,
            cancellable=cancellable,
        )
        self._on_success = on_success
        self._on_error = on_error
        self._on_finished = on_finished

        if self.button is not None:
            self.button.setEnabled(False)

        worker.progress_changed.connect(self._perbarui_progress)
        worker.succeeded.connect(self._selesai_berhasil)
        worker.failed.connect(self._selesai_gagal)
        worker.finished.connect(self._worker_finished)
        if cancellable:
            self.progress.canceled.connect(worker.requestInterruption)

        self._register_worker(worker)
        self.progress.show()
        worker.start()
        return True

    def _perbarui_progress(self, current, maximum, message):
        progress = self.progress
        if progress is None:
            return
        if maximum > 0:
            progress.setMaximum(maximum)
            progress.setValue(min(current, maximum))
        progress.setLabelText(str(message or "Memproses ekspor..."))

    def _tutup_progress(self):
        progress = self.progress
        self.progress = None
        if progress is not None:
            try:
                progress.close()
                progress.deleteLater()
            except RuntimeError:
                pass

    def _selesai_berhasil(self, result):
        self._tutup_progress()
        callback = self._on_success
        if callable(callback):
            try:
                callback(result)
            except Exception:
                logger.exception("Callback sukses ekspor gagal.")

    def _selesai_gagal(self, message):
        self._tutup_progress()
        callback = self._on_error
        if callable(callback):
            try:
                callback(str(message or "Ekspor gagal."))
            except Exception:
                logger.exception("Callback gagal ekspor mengalami error.")

    def _worker_finished(self):
        worker = self.worker
        if worker is not None:
            self._active_workers.discard(worker)
        self._tutup_progress()
        if self.button is not None:
            self.button.setEnabled(True)
        callback = self._on_finished
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass
        self.worker = None
        self._on_success = None
        self._on_error = None
        self._on_finished = None
        if callable(callback):
            try:
                callback()
            except Exception:
                logger.exception("Callback akhir worker ekspor gagal.")

    @classmethod
    def _register_worker(cls, worker):
        cls._active_workers.add(worker)
        try:
            worker.finished.connect(lambda w=worker: cls._active_workers.discard(w))
        except (AttributeError, RuntimeError):
            pass
        app = QApplication.instance()
        if app is None or cls._shutdown_hook_installed:
            return
        try:
            app.aboutToQuit.connect(cls._stop_active_workers)
            cls._shutdown_hook_installed = True
        except (AttributeError, RuntimeError):
            pass

    @classmethod
    def _stop_active_workers(cls):
        workers = tuple(cls._active_workers)
        for worker in workers:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
            except RuntimeError:
                cls._active_workers.discard(worker)
        for worker in workers:
            try:
                if worker.isRunning():
                    worker.wait()
            except RuntimeError:
                pass
        cls._active_workers.clear()
