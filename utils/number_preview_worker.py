# utils/number_preview_worker.py
"""Worker ringan untuk membaca preview nomor dokumen tanpa mengalokasikan nomor."""
from __future__ import annotations

import logging

from PySide6.QtCore import QThread, Signal, Slot, Qt
from PySide6.QtWidgets import QApplication

import services.numbering_service as numbering_service

logger = logging.getLogger(__name__)


class NumberPreviewWorker(QThread):
    """Baca counter secara read-only di thread terpisah.

    Hasil preview bukan reservasi dan tidak boleh dipakai sebagai nomor resmi.
    Alokasi final tetap dilakukan oleh allocate_number_cursor saat transaksi Simpan.
    """

    result_ready = Signal(int, str)
    error_occurred = Signal(int, str)
    _active_workers = set()

    def __init__(
        self,
        generation: int,
        document_type: str,
        kode_cabang: str,
        *,
        wilayah: str = "",
        tanggal: str | None = None,
        suffix: str = "",
    ):
        app = QApplication.instance()
        super().__init__(app)
        self.generation = int(generation)
        self.document_type = str(document_type or "").strip().upper()
        self.kode_cabang = str(kode_cabang or "").strip().upper()
        self.wilayah = str(wilayah or "").strip().upper()
        self.tanggal = tanggal
        self.suffix = str(suffix or "").strip().upper()
        self._active_workers.add(self)
        self.finished.connect(self._release, Qt.ConnectionType.QueuedConnection)

        if app is not None and not getattr(app, "_number_preview_shutdown_hook", False):
            app.aboutToQuit.connect(self._wait_for_workers)
            app._number_preview_shutdown_hook = True

    def run(self):
        try:
            preview = numbering_service.peek_next_number(
                self.document_type,
                self.kode_cabang,
                wilayah=self.wilayah,
                tanggal=self.tanggal,
                suffix=self.suffix,
                allow_offline_preview=True,
            )
            nomor = str(getattr(preview, "nomor", "") or "").strip().upper()
            if not nomor:
                raise numbering_service.NumberingError(
                    f"Preview nomor {self.document_type} tidak menghasilkan nomor."
                )
            if not self.isInterruptionRequested():
                self.result_ready.emit(self.generation, nomor)
        except Exception as exc:
            logger.warning(
                "Preview nomor %s gagal untuk %s: %s",
                self.document_type,
                self.kode_cabang,
                exc,
            )
            if not self.isInterruptionRequested():
                self.error_occurred.emit(self.generation, str(exc))

    @Slot()
    def _release(self):
        self._active_workers.discard(self)
        self.deleteLater()

    @staticmethod
    def _wait_for_workers():
        for worker in tuple(NumberPreviewWorker._active_workers):
            worker.requestInterruption()
            worker.wait()
