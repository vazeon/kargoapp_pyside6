# services/export/worker.py
"""Worker generik untuk menjalankan exporter di luar GUI thread."""

from __future__ import annotations

import logging

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication

logger = logging.getLogger(__name__)


class ExportWorker(QThread):
    """Jalankan satu fungsi exporter dengan callback progress dan pembatalan.

    Fungsi exporter harus menerima dua argumen posisi:
      - progress(current, maximum, message)
      - cancelled(), mengembalikan bool

    Nilai kembalian exporter diteruskan melalui ``succeeded``.
    """

    progress_changed = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, task, parent=None):
        app = QApplication.instance()
        super().__init__(parent if parent is not None else app)
        if not callable(task):
            raise TypeError("Task ekspor harus berupa callable.")
        self._task = task

    def run(self):
        def report(current=0, maximum=0, message=""):
            try:
                current = max(0, int(current or 0))
            except (TypeError, ValueError):
                current = 0
            try:
                maximum = max(0, int(maximum or 0))
            except (TypeError, ValueError):
                maximum = 0
            self.progress_changed.emit(current, maximum, str(message or ""))

        try:
            result = self._task(report, self.isInterruptionRequested)
            self.succeeded.emit(result)
        except Exception as error:
            logger.exception("[ExportWorker] Proses ekspor gagal.")
            self.failed.emit(str(error))
