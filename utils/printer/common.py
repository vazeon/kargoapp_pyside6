# utils/printer/common.py
"""Komponen bersama untuk preview, cetak, dan ekspor dokumen."""

from __future__ import annotations

import re
import urllib.parse
import webbrowser
from typing import Optional

from PySide6.QtCore import QEvent, QMarginsF, QSizeF, Qt
from PySide6.QtGui import (
    QFont,
    QImage,
    QPageLayout,
    QPageSize,
    QPainter,
    QTextDocument,
)
from PySide6.QtPrintSupport import (
    QPrintDialog,
    QPrinter,
    QPrinterInfo,
    QPrintPreviewWidget,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config import DATA_CLIENT
from utils.typography import get_master_font
from utils.input_style_helper import atur_tinggi_input

JENIS_RESI = "resi"
JENIS_MANIFEST = "manifest"
JENIS_INVOICE = "invoice"


def pastikan_ekstensi(path: str, ekstensi: str) -> str:
    """Memastikan path mempunyai ekstensi yang diminta."""
    path = str(path or "").strip()
    ekstensi = str(ekstensi or "").strip()

    if not path:
        return ""

    if ekstensi and not ekstensi.startswith("."):
        ekstensi = f".{ekstensi}"

    if ekstensi and not path.lower().endswith(ekstensi.lower()):
        path += ekstensi

    return path


def _pasang_kertas_ncr(
    printer: QPrinter,
    margin_mm: float,
) -> None:
    """Memasang kertas NCR fisik 9,5 x 5,5 inci."""
    ncr_size = QPageSize(
        QSizeF(5.5, 9.5),
        QPageSize.Unit.Inch,
        "NCR 9.5 x 5.5 in",
    )
    printer.setPageSize(ncr_size)
    printer.setPageOrientation(QPageLayout.Orientation.Landscape)
    printer.setPageMargins(
        QMarginsF(margin_mm, margin_mm, margin_mm, margin_mm),
        QPageLayout.Unit.Millimeter,
    )


def _pasang_kertas_ncr_resi(
    printer: QPrinter,
    margin_mm: float = 2,
) -> None:
    """Memasang formulir Resi NCR 9 1/2 x 11 inci, 2 rangkap.

    Ukuran 9,5 x 11 inci adalah ukuran fisik stok. Orientasi landscape
    memutar area cetak agar sesuai layout nota Resi yang melebar. Keterangan
    ': 2' berarti dua rangkap/ply pada stok NCR, bukan dua salinan cetak.
    """
    ncr_resi_size = QPageSize(
        QSizeF(9.5, 11.0),
        QPageSize.Unit.Inch,
        "NCR 9 1/2 x 11 : 2",
    )
    printer.setPageSize(ncr_resi_size)
    printer.setPageOrientation(QPageLayout.Orientation.Landscape)
    printer.setPageMargins(
        QMarginsF(margin_mm, margin_mm, margin_mm, margin_mm),
        QPageLayout.Unit.Millimeter,
    )


def konfigurasi_printer(
    printer: QPrinter,
    jenis_dokumen: str,
    tipe_kertas: str = "A4",
) -> None:
    """Menerapkan ukuran kertas, orientasi, dan margin dokumen."""
    jenis = str(jenis_dokumen or JENIS_RESI).strip().lower()
    tipe = str(tipe_kertas or "A4").strip().upper()

    if jenis == JENIS_INVOICE:
        if tipe == "NCR":
            _pasang_kertas_ncr(printer, margin_mm=4)
        else:
            printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
            printer.setPageOrientation(QPageLayout.Orientation.Portrait)
            printer.setPageMargins(
                QMarginsF(8, 8, 8, 8),
                QPageLayout.Unit.Millimeter,
            )
        return

    if jenis == JENIS_MANIFEST:
        if tipe == "NCR":
            _pasang_kertas_ncr(printer, margin_mm=2)
        else:
            printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
            printer.setPageOrientation(QPageLayout.Orientation.Landscape)
            printer.setPageMargins(
                QMarginsF(5, 5, 5, 5),
                QPageLayout.Unit.Millimeter,
            )
        return

    # Resi memakai formulir NCR 9 1/2 x 11 inci, 2 rangkap.
    # Pengaturan NCR 9,5 x 5,5 inci tetap dipakai oleh Invoice/Manifest.
    _pasang_kertas_ncr_resi(printer, margin_mm=2)


def buat_printer(
    jenis_dokumen: str,
    tipe_kertas: str = "A4",
    resolusi: int = 96,
) -> QPrinter:
    """Membuat objek QPrinter yang siap digunakan."""
    printer = QPrinter()
    printer.setResolution(max(72, int(resolusi)))
    konfigurasi_printer(
        printer,
        jenis_dokumen,
        tipe_kertas,
    )
    return printer


def bersihkan_nama_file(
    nama: str,
    default: str = "dokumen",
) -> str:
    """Membersihkan karakter yang tidak valid untuk nama file Windows."""
    nama_bersih = re.sub(
        r'[<>:"/\\|?*\x00-\x1f]+',
        "_",
        str(nama or "").strip(),
    )
    nama_bersih = re.sub(r"\s+", " ", nama_bersih)
    nama_bersih = nama_bersih.strip(" ._")
    return nama_bersih or default


def ukuran_area_cetak(
    printer: QPrinter,
) -> QSizeF:
    """
    Mengambil area cetak dalam point (1/72 inci).

    QTextDocument menggunakan satuan layout yang setara point. Menggunakan
    lebar/tinggi pixel printer membuat hasil PDF berubah ukuran ketika DPI
    printer berbeda.
    """
    rect = printer.pageLayout().paintRect(QPageLayout.Unit.Point)
    lebar = float(rect.width())
    tinggi = float(rect.height())

    if lebar <= 0 or tinggi <= 0:
        # Fallback A4 dalam point.
        return QSizeF(595.0, 842.0)

    return QSizeF(lebar, tinggi)


def sinkronkan_ukuran_dokumen(
    document: QTextDocument,
    printer: QPrinter,
) -> None:
    """Menyamakan ukuran QTextDocument dengan area cetak printer."""
    document.setPageSize(ukuran_area_cetak(printer))


def buat_dokumen_html(
    html_content: str,
    printer: QPrinter,
    margin: float = 0,
) -> QTextDocument:
    """Membuat QTextDocument HTML dengan ukuran yang tidak bergantung DPI."""
    document = QTextDocument()
    document.setDefaultFont(QFont(get_master_font()))
    document.setDocumentMargin(float(margin))
    sinkronkan_ukuran_dokumen(document, printer)
    document.setHtml(str(html_content or ""))
    return document


class JendelaPreviewCustom(QDialog):
    """Preview bersama untuk Resi, Manifest, dan Invoice."""

    def __init__(
        self,
        printer: QPrinter,
        doc: QTextDocument,
        parent: Optional[QWidget] = None,
        jenis_dokumen: str = JENIS_RESI,
        tipe_kertas: str = "A4",
        nomor_dokumen: str = "",
    ):
        super().__init__(parent)
        self.printer_terikat = printer
        self.doc_terikat = doc
        self.jenis_dokumen = str(jenis_dokumen or JENIS_RESI).strip().lower()
        self.tipe_kertas = str(tipe_kertas or "A4").strip().upper()
        self.nomor_dokumen = str(nomor_dokumen or "").strip()
        self.no_resi = self.nomor_dokumen

        sinkronkan_ukuran_dokumen(self.doc_terikat, self.printer_terikat)
        self._konfigurasi_jendela()
        layout_utama = QVBoxLayout(self)
        layout_utama.setContentsMargins(8, 8, 8, 8)
        layout_utama.setSpacing(8)
        layout_utama.addLayout(self._buat_toolbar())
        self._buat_widget_preview(layout_utama)
        self.btn_cetak_sekarang.clicked.connect(self.aksi_cetak_fisik)

        if self.cb_printers.currentText():
            self.ubah_printer(self.cb_printers.currentText())

    def _konfigurasi_jendela(self) -> None:
        nama_perusahaan = str(DATA_CLIENT.get("nama_perusahaan", "EKSPEDISI") or "EKSPEDISI").upper()
        self.setWindowTitle(f"Print Preview - {nama_perusahaan}")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.resize(1050, 650)
        font_aktif = get_master_font()
        self.setStyleSheet(
            f"""
                QDialog {{
                    background-color: #f8fafc;
                    font-family: "{font_aktif}";
                }}
            """
        )

    def _buat_toolbar(self):
        toolbar_layout = QHBoxLayout()
        self.lbl_info = QLabel(self._teks_judul_preview())
        lbl_info = self.lbl_info
        lbl_info.setStyleSheet(
            f"""
                font-weight: bold;
                color: #334155;
                font-size: 11pt;
                margin-right: 10px;
            """
        )
        toolbar_layout.addWidget(lbl_info)

        lbl_printer = QLabel("Printer:")
        lbl_printer.setStyleSheet(
            f"""
                font-weight: bold;
                font-size: 10pt;
                color: #1e293b;
            """
        )
        toolbar_layout.addWidget(lbl_printer)

        self.cb_printers = QComboBox()
        atur_tinggi_input(self.cb_printers)
        self.cb_printers.setStyleSheet(
            f"""
                QComboBox {{
                    border: 1px solid #cbd5e1;
                    border-radius: 4px;
                    padding: 4px 10px;
                    background-color: white;
                    color: #0f172a;
                    font-size: 10pt;
                    min-width: 220px;
                }}
            """
        )
        printer_names = QPrinterInfo.availablePrinterNames()
        self.cb_printers.addItems(printer_names)
        default_printer = QPrinterInfo.defaultPrinterName()
        if default_printer in printer_names:
            self.cb_printers.setCurrentText(default_printer)
        self.cb_printers.currentTextChanged.connect(self.ubah_printer)
        toolbar_layout.addWidget(self.cb_printers)

        self.btn_setting = QPushButton("⚙️")
        self.btn_setting.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_setting.setStyleSheet(
            f"""
                QPushButton {{
                    border: 1px solid #cbd5e1;
                    border-radius: 4px;
                    padding: 4px 8px;
                    background-color: white;
                    color: #0f172a;
                    font-size: 12pt;
                }}
                QPushButton:hover {{
                    background-color: #e2e8f0;
                }}
            """
        )
        self.btn_setting.clicked.connect(self.buka_dialog_setting_printer)
        toolbar_layout.addWidget(self.btn_setting)
        toolbar_layout.addStretch()

        self.btn_simpan_bagikan = QPushButton("💾 SIMPAN / BAGIKAN  ▼")
        self.btn_simpan_bagikan.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_simpan_bagikan.setStyleSheet(
            f"""
                QPushButton {{
                    background-color: #475569;
                    color: white;
                    font-weight: bold;
                    font-size: 10pt;
                    padding: 8px 18px;
                    border-radius: 5px;
                    border: none;
                }}
                QPushButton:hover {{
                    background-color: #334155;
                }}
                QPushButton::menu-indicator {{
                    image: none;
                }}
            """
        )
        self._buat_menu_aksi()

        self.btn_cetak_sekarang = QPushButton("⚡ CETAK LANGSUNG")
        self.btn_cetak_sekarang.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cetak_sekarang.setStyleSheet(
            f"""
                QPushButton {{
                    background-color: #2563eb;
                    color: white;
                    font-weight: bold;
                    font-size: 10pt;
                    padding: 8px 25px;
                    border-radius: 5px;
                    border: none;
                }}
                QPushButton:hover {{
                    background-color: #1d4ed8;
                }}
            """
        )
        toolbar_layout.addWidget(self.btn_simpan_bagikan)
        toolbar_layout.addWidget(self.btn_cetak_sekarang)
        return toolbar_layout

    def _buat_menu_aksi(self) -> None:
        self.menu_aksi = QMenu(self)
        self.menu_aksi.setStyleSheet(
            f"""
                QMenu {{
                    background-color: white;
                    border: 1px solid #cbd5e1;
                    border-radius: 6px;
                    padding: 4px 0;
                    color: #1e293b;
                }}
                QMenu::item {{
                    padding: 8px 24px;
                    font-size: 10pt;
                }}
                QMenu::item:selected {{
                    background-color: #f1f5f9;
                    color: #000000;
                }}
            """
        )
        action_pdf = self.menu_aksi.addAction("📄  Simpan Dokumen PDF")
        action_gambar = self.menu_aksi.addAction("🖼️  Simpan File Gambar")
        action_wa = self.menu_aksi.addAction("🟢  Bagikan ke WhatsApp")
        action_pdf.triggered.connect(self.aksi_simpan_pdf)
        action_gambar.triggered.connect(self.aksi_simpan_gambar)
        action_wa.triggered.connect(self.aksi_share_whatsapp)
        self.btn_simpan_bagikan.setMenu(self.menu_aksi)

    def _buat_widget_preview(self, layout_utama) -> None:
        self.widget_preview = QPrintPreviewWidget(self.printer_terikat, self)
        if self.printer_terikat.pageLayout().orientation() == QPageLayout.Orientation.Landscape:
            self.widget_preview.setLandscapeOrientation()
        else:
            self.widget_preview.setPortraitOrientation()
        self.widget_preview.paintRequested.connect(self.proses_menggambar_dokumen)
        self.widget_preview.setZoomMode(QPrintPreviewWidget.ZoomMode.FitToWidth)
        self.widget_preview.setStyleSheet(
            f"""
                border: 1px solid #cbd5e1;
                background-color: #e2e8f0;
                border-radius: 6px;
            """
        )

        # Menangkap gesture Ctrl + Scroll Mouse pada widget preview
        self.widget_preview.installEventFilter(self)
        for child in self.widget_preview.findChildren(QWidget):
            child.installEventFilter(self)

        layout_utama.addWidget(self.widget_preview)

    def eventFilter(self, watched, event):
        """Menangkap Ctrl + Scroll Mouse untuk Zoom dengan batas rasio aman (0.25x - 3.0x)."""
        if event.type() == QEvent.Type.Wheel:
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                if hasattr(self, "widget_preview"):
                    # Ambil rasio zoom saat ini
                    zoom_saat_ini = self.widget_preview.zoomFactor()
                    delta = event.angleDelta().y()

                    # Batasi Zoom In maksimal 2.0x (200%)
                    if delta > 0 and zoom_saat_ini < 2.0:
                        self.widget_preview.zoomIn()
                    # Batasi Zoom Out minimal 0.25x (25%)
                    elif delta < 0 and zoom_saat_ini > 0.25:
                        self.widget_preview.zoomOut()

                return True
        return super().eventFilter(watched, event)

    def _sinkronkan_printer(self, printer: QPrinter) -> None:
        konfigurasi_printer(printer, self.jenis_dokumen, self.tipe_kertas)
        sinkronkan_ukuran_dokumen(self.doc_terikat, printer)

    def _teks_judul_preview(self) -> str:
        """Menghasilkan judul preview sesuai jenis dan nomor dokumen."""
        label_jenis = {
            JENIS_RESI: "Resi",
            JENIS_INVOICE: "Invoice",
            JENIS_MANIFEST: "Manifest",
        }.get(self.jenis_dokumen, "Dokumen")
        nomor = self.nomor_dokumen or "-"
        return f"{label_jenis}: {nomor}"

    def set_identitas_dokumen(
        self,
        nomor_dokumen: str,
        jenis_dokumen: Optional[str] = None,
        tipe_kertas: Optional[str] = None,
    ) -> None:
        self.nomor_dokumen = str(nomor_dokumen or "").strip()
        self.no_resi = self.nomor_dokumen
        if jenis_dokumen:
            self.jenis_dokumen = str(jenis_dokumen).strip().lower()
        if tipe_kertas:
            self.tipe_kertas = str(tipe_kertas).strip().upper()
        if hasattr(self, "lbl_info"):
            self.lbl_info.setText(self._teks_judul_preview())

    def set_nama_resi_export(self, no_resi: str) -> None:
        """Kompatibilitas dengan pemanggilan versi lama."""
        self.set_identitas_dokumen(no_resi)

    def ubah_printer(self, nama_printer: str) -> None:
        if nama_printer:
            self.printer_terikat.setPrinterName(nama_printer)
        self._sinkronkan_printer(self.printer_terikat)
        self.widget_preview.updatePreview()

    def buka_dialog_setting_printer(self) -> None:
        dialog = QPrintDialog(self.printer_terikat, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._sinkronkan_printer(self.printer_terikat)
            self.widget_preview.updatePreview()

    def proses_menggambar_dokumen(self, printer_target: QPrinter) -> None:
        self._sinkronkan_printer(printer_target)
        self.doc_terikat.print_(printer_target)

    def proses_menggambar_nota(self, printer_target: QPrinter) -> None:
        """Nama lama yang tetap dipertahankan."""
        self.proses_menggambar_dokumen(printer_target)

    def aksi_cetak_fisik(self) -> None:
        nama_printer = self.cb_printers.currentText().strip()
        if not nama_printer:
            QMessageBox.warning(self, "Printer Tidak Tersedia", "Tidak ada printer yang terdeteksi pada komputer ini.")
            return
        try:
            self.printer_terikat.setPrinterName(nama_printer)
            self._sinkronkan_printer(self.printer_terikat)
            self.doc_terikat.print_(self.printer_terikat)
            QMessageBox.information(self, "Dokumen Dikirim", f"Dokumen dikirim ke printer:\n{nama_printer}")
        except Exception as exc:
            QMessageBox.critical(self, "Gagal Mencetak", str(exc))

    def _prefix_nama_file(self) -> str:
        if self.jenis_dokumen == JENIS_MANIFEST:
            return "Manifest"
        if self.jenis_dokumen == JENIS_INVOICE:
            return "Invoice"
        return "Nota"

    def _nama_export(self, ekstensi: str) -> str:
        prefix = self._prefix_nama_file()
        nomor_aman = bersihkan_nama_file(self.nomor_dokumen, default="")
        return f"{prefix}_{nomor_aman}{ekstensi}" if nomor_aman else f"{prefix}{ekstensi}"

    def aksi_simpan_pdf(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Simpan sebagai PDF", self._nama_export(".pdf"), "PDF Files (*.pdf)"
        )
        if not file_path:
            return
        file_path = pastikan_ekstensi(file_path, ".pdf")
        try:
            pdf_printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            pdf_printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            pdf_printer.setOutputFileName(file_path)
            konfigurasi_printer(pdf_printer, self.jenis_dokumen, self.tipe_kertas)
            ukuran_lama = self.doc_terikat.pageSize()
            try:
                sinkronkan_ukuran_dokumen(self.doc_terikat, pdf_printer)
                self.doc_terikat.print_(pdf_printer)
            finally:
                self.doc_terikat.setPageSize(ukuran_lama)
            QMessageBox.information(self, "Sukses", "File PDF berhasil disimpan di:\n" f"{file_path}")
        except Exception as exc:
            QMessageBox.critical(self, "Gagal Menyimpan PDF", str(exc))

    def aksi_simpan_gambar(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Simpan sebagai Gambar (PNG)",
            self._nama_export(".png"),
            "PNG Image (*.png)",
        )
        if not file_path:
            return

        file_path = pastikan_ekstensi(file_path, ".png")

        try:
            ukuran_dokumen = self.doc_terikat.size()
            lebar_konten = max(1.0, float(ukuran_dokumen.width()))
            tinggi_konten = max(1.0, float(ukuran_dokumen.height()))

            # QTextDocument sudah memakai paintRect printer (area di dalam margin).
            # Saat diekspor ke PNG, margin printer tidak ikut terbawa karena
            # drawContents() menggambar langsung dari koordinat (0, 0).
            # Tambahkan kembali margin halaman agar PNG memiliki tepi putih
            # yang konsisten dengan preview/cetak.
            margins = self.printer_terikat.pageLayout().margins(QPageLayout.Unit.Point)
            margin_kiri = max(0.0, float(margins.left()))
            margin_atas = max(0.0, float(margins.top()))
            margin_kanan = max(0.0, float(margins.right()))
            margin_bawah = max(0.0, float(margins.bottom()))

            lebar_halaman = max(1.0, lebar_konten + margin_kiri + margin_kanan)
            tinggi_halaman = max(1.0, tinggi_konten + margin_atas + margin_bawah)

            skala = max(
                0.25,
                min(2.0, 12000.0 / lebar_halaman, 12000.0 / tinggi_halaman),
            )
            lebar = max(1, int(round(lebar_halaman * skala)))
            tinggi = max(1, int(round(tinggi_halaman * skala)))

            gambar = QImage(lebar, tinggi, QImage.Format.Format_ARGB32)
            gambar.fill(Qt.GlobalColor.white)

            painter = QPainter(gambar)
            try:
                painter.scale(skala, skala)
                painter.translate(margin_kiri, margin_atas)
                self.doc_terikat.drawContents(painter)
            finally:
                painter.end()

            if not gambar.save(file_path, "PNG"):
                raise RuntimeError("Gambar tidak dapat disimpan pada lokasi tersebut.")
            QMessageBox.information(self, "Sukses", "Gambar berhasil disimpan di:\n" f"{file_path}")
        except Exception as exc:
            QMessageBox.critical(self, "Gagal Menyimpan Gambar", str(exc))

    def aksi_share_whatsapp(self) -> None:
        if not self.nomor_dokumen:
            QMessageBox.warning(self, "Peringatan", "Nomor transaksi tidak valid atau tidak ditemukan!")
            return

        nama_perusahaan = str(DATA_CLIENT.get("nama_perusahaan", "EKSPEDISI") or "EKSPEDISI").upper()
        if self.jenis_dokumen == JENIS_MANIFEST:
            text_template = (
                "Halo, berikut diinformasikan nomor "
                "Surat Jalan Manifest pengiriman armada "
                f"dari *{nama_perusahaan}*:\n\n"
                f"📋 *No. Manifest:* {self.nomor_dokumen}\n\n"
                "Mohon armada yang bersangkutan segera "
                "melakukan pengecekan muatan gudang. Terima kasih."
            )
        elif self.jenis_dokumen == JENIS_INVOICE:
            text_template = (
                f"Halo, berikut invoice dari *{nama_perusahaan}*:\n\n"
                f"🧾 *No. Invoice:* {self.nomor_dokumen}\n\n"
                "Silakan menghubungi admin apabila membutuhkan informasi lebih lanjut."
            )
        else:
            text_template = (
                "Halo, terima kasih telah memercayakan "
                f"pengiriman Anda kepada *{nama_perusahaan}*.\n\n"
                "Berikut nomor resi bukti pengiriman Anda:\n"
                f"📦 *No. Resi:* {self.nomor_dokumen}\n\n"
                "Status pengiriman dapat ditanyakan kepada admin cabang kami. Terima kasih."
            )
        text_encoded = urllib.parse.quote(text_template)
        webbrowser.open("https://api.whatsapp.com/send?text=" f"{text_encoded}")