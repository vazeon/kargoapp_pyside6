# services/export/exporters/resi.py
"""Adapter exporter arsip Resi terhadap layanan ekspor Resi yang sudah ada."""

from __future__ import annotations


class ResiExporter:
    """Mempertahankan format arsip kuartalan yang dikelola resi_export_service."""

    def __init__(self, export_function, kode_cabang, provinsi, tahun, direktori):
        if not callable(export_function):
            raise TypeError("Fungsi ekspor arsip Resi tidak tersedia.")
        self.export_function = export_function
        self.kode_cabang = str(kode_cabang or "").strip().upper()
        self.provinsi = str(provinsi or "").strip().upper()
        self.tahun = int(tahun)
        self.direktori = str(direktori or "")

    def export(self, progress=None, cancelled=None):
        progress = progress or (lambda *_args: None)
        cancelled = cancelled or (lambda: False)
        return self.export_function(
            self.kode_cabang,
            self.provinsi,
            self.tahun,
            self.direktori,
            batalkan=cancelled,
            lapor=lambda message: progress(0, 0, str(message or "")),
        )
