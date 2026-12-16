# services/export/dialog.py
"""Dialog bersama dan dialog opsi khusus masing-masing jenis ekspor."""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QProgressDialog,
    QVBoxLayout,
)


class ExportDialogs:
    """Kumpulan helper dialog ekspor agar perilaku antar-tab konsisten."""

    @staticmethod
    def normalisasi_path_xlsx(path):
        path = str(path or "").strip()
        if not path:
            return ""
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        return path

    @classmethod
    def pilih_file_excel(cls, parent, title, default_name, *, directory=None):
        start_path = str(default_name or "")
        if directory:
            start_path = os.path.join(str(directory), start_path)
        path, _ = QFileDialog.getSaveFileName(
            parent,
            str(title or "Simpan File Excel"),
            start_path,
            "Excel Workbook (*.xlsx)",
        )
        return cls.normalisasi_path_xlsx(path)

    @staticmethod
    def pilih_folder(parent, title, default_directory=None):
        initial = str(default_directory or "")
        if not initial or not os.path.isdir(initial):
            initial = os.path.expanduser("~")
        return QFileDialog.getExistingDirectory(parent, str(title), initial)

    @staticmethod
    def konfirmasi_timpa(parent, paths, *, title="Timpa File Ekspor?"):
        existing = [str(path) for path in (paths or ()) if path and os.path.exists(path)]
        if not existing:
            return True
        names = "\n".join(os.path.basename(path) for path in existing)
        result = QMessageBox.question(
            parent,
            str(title),
            "File berikut sudah ada dan akan diganti:\n\n"
            f"{names}\n\nLanjutkan ekspor?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    @staticmethod
    def buat_progress(
        parent,
        title,
        label,
        *,
        maximum=0,
        cancellable=False,
    ):
        progress = QProgressDialog(
            str(label or "Menyiapkan ekspor..."),
            "Batalkan" if cancellable else "",
            0,
            max(0, int(maximum or 0)),
            parent,
        )
        progress.setWindowTitle(str(title or "Ekspor"))
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        if not cancellable:
            progress.setCancelButton(None)
        return progress


class BukuGudangExportDialog:
    """Konfigurasi dialog simpan untuk ekspor tahunan Buku Gudang."""

    @staticmethod
    def pilih_path(parent, tahun):
        return ExportDialogs.pilih_file_excel(
            parent,
            "Simpan Rekap Tahunan Buku Gudang",
            f"Buku Gudang - {int(tahun)}.xlsx",
        )


class ManifestPenagihanExportDialog:
    """Konfigurasi dialog simpan untuk rekap tahunan Manifest Penagihan."""

    @staticmethod
    def pilih_path(parent, tahun):
        return ExportDialogs.pilih_file_excel(
            parent,
            "Simpan Rekap Tahunan Manifest Penagihan",
            f"Manifest Penagihan - {int(tahun)}.xlsx",
        )


class ManifestExportDialog(QDialog):
    """Dialog pemilihan tahun dan provinsi untuk ekspor Manifest Pengiriman."""

    SEMUA_PROVINSI = "SEMUA PROVINSI"

    def __init__(self, years_by_province, *, current_province="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ekspor Manifest Pengiriman")
        self.setMinimumWidth(460)

        self._years_by_province = {
            str(year).strip(): sorted(
                {
                    str(province).strip().upper()
                    for province in (provinces or ())
                    if str(province or "").strip()
                }
            )
            for year, provinces in (years_by_province or {}).items()
        }
        self._years = sorted(
            (year for year, provinces in self._years_by_province.items() if provinces),
            reverse=True,
        )

        self.cb_tahun = QComboBox(self)
        self.cb_tahun.addItems(self._years)
        if self._years:
            from PySide6.QtCore import QDate
            current_year = str(QDate.currentDate().year())
            index = self.cb_tahun.findText(current_year, Qt.MatchFlag.MatchFixedString)
            self.cb_tahun.setCurrentIndex(index if index >= 0 else 0)

        self.cb_provinsi = QComboBox(self)
        self.cb_tahun.currentTextChanged.connect(self._perbarui_provinsi)
        self._perbarui_provinsi(self.cb_tahun.currentText())
        current = str(current_province or "").strip().upper()
        index = self.cb_provinsi.findText(current, Qt.MatchFlag.MatchFixedString)
        if index >= 0:
            self.cb_provinsi.setCurrentIndex(index)

        self.edit_folder = QLineEdit(self)
        folder = os.path.join(os.path.expanduser("~"), "Documents")
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        self.edit_folder.setText(folder)
        self.edit_folder.setReadOnly(True)

        btn_browse = QPushButton("Pilih...", self)
        btn_browse.clicked.connect(self._pilih_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.edit_folder, 1)
        folder_row.addWidget(btn_browse)

        form = QFormLayout()
        form.addRow("Tahun Manifest", self.cb_tahun)
        form.addRow("Wilayah provinsi", self.cb_provinsi)
        form.addRow("Folder penyimpanan", folder_row)

        note = QLabel(
            "Satu workbook dibuat untuk setiap provinsi. Setiap sheet berisi satu "
            "nomor Manifest; sheet pertama dimulai dari nomor urut terbaru.",
            self,
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Ekspor")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Batal")
        buttons.accepted.connect(self._validasi_dan_terima)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def _perbarui_provinsi(self, tahun):
        provinces = self._years_by_province.get(str(tahun or "").strip(), [])
        previous = self.cb_provinsi.currentText() if hasattr(self, "cb_provinsi") else ""
        self.cb_provinsi.blockSignals(True)
        self.cb_provinsi.clear()
        self.cb_provinsi.addItem(self.SEMUA_PROVINSI)
        self.cb_provinsi.addItems(provinces)
        index = self.cb_provinsi.findText(previous, Qt.MatchFlag.MatchFixedString)
        if index >= 0:
            self.cb_provinsi.setCurrentIndex(index)
        else:
            self.cb_provinsi.setCurrentIndex(0)
        self.cb_provinsi.blockSignals(False)

    def _pilih_folder(self):
        folder = ExportDialogs.pilih_folder(
            self, "Pilih Folder Hasil Ekspor Manifest", self.edit_folder.text()
        )
        if folder:
            self.edit_folder.setText(folder)

    def _validasi_dan_terima(self):
        if not self.cb_tahun.currentText().strip():
            QMessageBox.warning(self, "Ekspor Manifest", "Tidak ada tahun Manifest untuk diekspor.")
            return
        if not self.cb_provinsi.currentText().strip():
            QMessageBox.warning(self, "Ekspor Manifest", "Pilih wilayah provinsi.")
            return
        folder = self.edit_folder.text().strip()
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(
                self, "Ekspor Manifest", "Folder penyimpanan tidak ditemukan. Pilih folder lain."
            )
            return
        self.accept()

    def get_options(self):
        return {
            "tahun": int(self.cb_tahun.currentText()),
            "provinsi": self.cb_provinsi.currentText().strip().upper(),
            "direktori": self.edit_folder.text().strip(),
        }


class ResiExportDialog(QDialog):
    """Dialog terpadu untuk memilih provinsi, tahun, dan folder arsip Resi."""

    def __init__(
        self,
        provinces,
        years,
        *,
        years_by_province=None,
        current_province="",
        default_directory=None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Ekspor Arsip Resi")
        self.setMinimumWidth(440)

        self.cb_provinsi = QComboBox(self)
        self.cb_provinsi.addItems([str(item) for item in (provinces or ())])
        current = str(current_province or "").strip().upper()
        if current:
            index = self.cb_provinsi.findText(current, Qt.MatchFlag.MatchFixedString)
            if index >= 0:
                self.cb_provinsi.setCurrentIndex(index)

        self._years_by_province = {
            str(key).strip().upper(): [str(year) for year in (value or ())]
            for key, value in (years_by_province or {}).items()
        }
        self.cb_tahun = QComboBox(self)
        self.cb_tahun.addItems([str(item) for item in (years or ())])
        if self._years_by_province:
            self.cb_provinsi.currentTextChanged.connect(self._perbarui_tahun)
            self._perbarui_tahun(self.cb_provinsi.currentText())

        self.edit_folder = QLineEdit(self)
        folder = str(default_directory or "")
        if not folder or not os.path.isdir(folder):
            folder = os.path.join(os.path.expanduser("~"), "Documents")
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        self.edit_folder.setText(folder)
        self.edit_folder.setReadOnly(True)

        btn_browse = QPushButton("Pilih...", self)
        btn_browse.clicked.connect(self._pilih_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.edit_folder, 1)
        folder_row.addWidget(btn_browse)

        form = QFormLayout()
        form.addRow("Provinsi tujuan", self.cb_provinsi)
        form.addRow("Tahun arsip", self.cb_tahun)
        form.addRow("Folder penyimpanan", folder_row)

        note = QLabel(
            "Setiap workbook berisi satu kuartal. Hanya satu provinsi yang diproses "
            "dalam satu ekspor.",
            self,
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Ekspor")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Batal")
        buttons.accepted.connect(self._validasi_dan_terima)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def _perbarui_tahun(self, provinsi):
        years = self._years_by_province.get(str(provinsi or "").strip().upper(), [])
        current = self.cb_tahun.currentText()
        self.cb_tahun.blockSignals(True)
        self.cb_tahun.clear()
        self.cb_tahun.addItems(years)
        if current:
            index = self.cb_tahun.findText(current, Qt.MatchFlag.MatchFixedString)
            if index >= 0:
                self.cb_tahun.setCurrentIndex(index)
        self.cb_tahun.blockSignals(False)

    def _pilih_folder(self):
        folder = ExportDialogs.pilih_folder(
            self, "Pilih Folder Arsip Resi", self.edit_folder.text()
        )
        if folder:
            self.edit_folder.setText(folder)

    def _validasi_dan_terima(self):
        if not self.cb_provinsi.currentText().strip():
            QMessageBox.warning(self, "Ekspor Arsip Resi", "Pilih provinsi tujuan.")
            return
        if not self.cb_tahun.currentText().strip():
            QMessageBox.warning(self, "Ekspor Arsip Resi", "Pilih tahun arsip.")
            return
        folder = self.edit_folder.text().strip()
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(
                self, "Ekspor Arsip Resi", "Folder penyimpanan tidak ditemukan. Pilih folder lain."
            )
            return
        self.accept()

    def get_options(self):
        return {
            "provinsi": self.cb_provinsi.currentText().strip().upper(),
            "tahun": int(self.cb_tahun.currentText()),
            "direktori": self.edit_folder.text().strip(),
        }


class InvoiceExportDialog(QDialog):
    """Dialog pemilihan customer atau ekspor seluruh arsip Invoice."""

    SEMUA_CUSTOMER = "__SEMUA_CUSTOMER__"

    def __init__(self, customers, *, default_directory=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ekspor Arsip Invoice")
        self.setMinimumWidth(460)

        self.cb_customer = QComboBox(self)
        self.cb_customer.addItem("Pilih customer...", "")
        for customer in sorted(
            {str(item or "").strip().upper() for item in (customers or ()) if str(item or "").strip()}
        ):
            self.cb_customer.addItem(customer, customer)
        self.cb_customer.addItem("SEMUA CUSTOMER", self.SEMUA_CUSTOMER)

        self.edit_folder = QLineEdit(self)
        folder = str(default_directory or "")
        if not folder or not os.path.isdir(folder):
            folder = os.path.join(os.path.expanduser("~"), "Documents")
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        self.edit_folder.setText(folder)
        self.edit_folder.setReadOnly(True)

        btn_browse = QPushButton("Pilih...", self)
        btn_browse.clicked.connect(self._pilih_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.edit_folder, 1)
        folder_row.addWidget(btn_browse)

        form = QFormLayout()
        form.addRow("Customer", self.cb_customer)
        form.addRow("Folder penyimpanan", folder_row)

        note = QLabel(
            "Setiap customer menghasilkan satu workbook. Setiap sheet berisi satu "
            "nomor Invoice, dengan Invoice terbaru berada di posisi paling depan.",
            self,
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Ekspor")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Batal")
        buttons.accepted.connect(self._validasi_dan_terima)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def _pilih_folder(self):
        folder = ExportDialogs.pilih_folder(
            self, "Pilih Folder Hasil Ekspor Invoice", self.edit_folder.text()
        )
        if folder:
            self.edit_folder.setText(folder)

    def _validasi_dan_terima(self):
        if self.cb_customer.currentData() in (None, ""):
            QMessageBox.warning(self, "Ekspor Invoice", "Pilih satu customer atau SEMUA CUSTOMER.")
            self.cb_customer.setFocus()
            return
        folder = self.edit_folder.text().strip()
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(
                self, "Ekspor Invoice", "Folder penyimpanan tidak ditemukan. Pilih folder lain."
            )
            return
        self.accept()

    def get_options(self):
        return {
            "customer": self.cb_customer.currentData(),
            "direktori": self.edit_folder.text().strip(),
        }
