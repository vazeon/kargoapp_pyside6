# tabs/tab_resi.py
import json
import logging
import os
from decimal import Decimal, ROUND_HALF_UP
from time import perf_counter

from PySide6.QtCore import (
    QDate,
    QEasingCurve,
    QEvent,
    QPropertyAnimation,
    QSettings,
    QStringListModel,
    Qt,
    QTimer,
    QThread,
    Signal,
    Slot,
    QPersistentModelIndex,
)
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QInputDialog,
    QCompleter,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from config import CURRENT_SESSION
import services.database_service as db_service
from services.export.dialogs import ExportDialogs, ResiExportDialog
from services.export.manager import ExportManager
from services.export.worker import ExportWorker
from services.export.exporters.resi import (
    ResiExporter,
    ambil_provinsi_tersedia as ambil_provinsi_resi_ekspor,
    ambil_tahun_tersedia as ambil_tahun_resi_ekspor,
    buat_nama_file_arsip as buat_nama_file_arsip_resi,
    buat_periode_kuartal as buat_periode_kuartal_resi,
)
from services.data_import.dialogs import DataImportDialogs
from services.data_import.importers.resi import ResiImporter
from services.data_import.manager import DataImportManager
from services.data_import.worker import DataImportWorker

from themes.components.notification import FADE_NOTIFICATION_STYLE
from themes.components.table import get_table_input_styles

from themes.modules.resi import (
    get_btn_simpan_cetak_style,
    get_resi_detail_barang_theme,
    get_resi_detail_barang_font,
    get_resi_detail_barang_header_style,
    get_resi_history_filter_font,
    get_resi_history_list_font,
    get_resi_history_date_appearance,
    get_resi_rekening_styles,
    get_resi_static_styles,
    get_resi_styles,
    get_btn_clear_container_style,
)

from utils.printer.print_resi import cetak_resi_ke_printer
from utils.date_ind_format import format_tanggal_ke_db, format_tanggal_ke_ui
from utils.reset_form_helper import reset_form_input_global
from utils.table_helper import atur_editor_sel, buat_tabel_item, pasang_header_wrap, pasang_style_tabel
from utils.ui_metrics import dapatkan_ui_scale, skalakan_px
from utils.validators import UppercaseValidator, get_decimal_validator
from utils.widget_helpers import blokir_signal_sementara
from utils.tooltip_helper import apply_tooltip_style, clear_tooltip, set_tooltip
from utils.number_formatters import (
    angka_indonesia_to_decimal,
    format_input_ribuan_gaya_indonesia,
    format_ke_rupiah,
    rupiah_to_int,
)
from utils.input_style_helper import (
    atur_tinggi_input,
    is_input_form,
    terapkan_style_input_global,
)
from utils.typography import (
    APPLICATION_NAME,
    ORGANIZATION_NAME,
    konversi_font_qss_ke_point,
    konversi_style_font_ke_point,
)

logger = logging.getLogger(__name__)

# Wilayah tujuan sepenuhnya mengikuti settings.provinsi_tujuan dari client
# config Supabase. Wilayah pertama pada daftar aktif menjadi pilihan default.
# Data Resi/kontak tidak pernah dipakai untuk menambah opsi wilayah.

class ResiReadWorker(QThread):
    """Pembacaan database saja; widget dan transaksi tetap di GUI thread."""
    result_ready = Signal(str, int, str, object)
    error_occurred = Signal(str, int, str, str)
    _active_workers = set()

    def __init__(self, kind, generation, operation, args, kode_cabang=None):
        app = QApplication.instance()
        super().__init__(app)
        self.kind = kind
        self.generation = generation
        self.operation = operation
        self.args = args
        self.kode_cabang = str(kode_cabang or "").strip().upper()
        self._active_workers.add(self)
        self.finished.connect(self._release)
        if app is not None and not getattr(app, "_resi_read_shutdown_hook", False):
            app.aboutToQuit.connect(self._wait_for_workers)
            app._resi_read_shutdown_hook = True

    @db_service.profile_performance("Resi.database_worker", threshold=0.05)
    def run(self):
        try:
            result = getattr(db_service, self.operation)(*self.args)
            if self.kind == "history":
                result = list(result or [])
            if not self.isInterruptionRequested():
                self.result_ready.emit(
                    self.kind, self.generation, self.kode_cabang, result
                )
        except Exception as error:
            logger.exception(
                "[ResiReadWorker] Gagal menjalankan operasi database: %s",
                self.operation,
            )
            self.error_occurred.emit(
                self.kind, self.generation, self.kode_cabang, str(error)
            )

    @Slot()
    def _release(self):
        self._active_workers.discard(self)
        self.deleteLater()

    @staticmethod
    def _wait_for_workers():
        for worker in tuple(ResiReadWorker._active_workers):
            worker.requestInterruption()
            worker.wait()


def _format_ongkir_aman(nilai_mentah):
    nilai_mentah = str(nilai_mentah or "")
    try:
        nilai = int(nilai_mentah) if nilai_mentah.isdigit() else 0
        return format_ke_rupiah(nilai) if nilai > 0 else ""
    except (ValueError, TypeError):
        return nilai_mentah


class FadeNotification(QWidget):
    def __init__(self, message, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel(message, self)

        self.label.setStyleSheet(konversi_font_qss_ke_point(FADE_NOTIFICATION_STYLE))
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.label)

        self.opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.opacity_effect)

        if parent:
            self.center_on_parent(parent)

        QTimer.singleShot(1000, self.start_fade_out)

    def center_on_parent(self, parent):
        self.adjustSize()
        main_window = parent.window().geometry()
        x = main_window.x() + (main_window.width() - self.width()) // 2
        y = main_window.y() + (main_window.height() - self.height()) // 2
        self.move(x, y)

    def start_fade_out(self):
        self.anim = QPropertyAnimation(self.opacity_effect, b"opacity")
        self.anim.setDuration(400)
        self.anim.setStartValue(1.0)
        self.anim.setEndValue(0.0)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.anim.finished.connect(self.close)
        self.anim.start()


class TabResi(QWidget):
    NAMA_BULAN = {
        1: "Januari",
        2: "Februari",
        3: "Maret",
        4: "April",
        5: "Mei",
        6: "Juni",
        7: "Juli",
        8: "Agustus",
        9: "September",
        10: "Oktober",
        11: "November",
        12: "Desember",
    }
    KOL_NO = 0
    KOL_NAMA_BARANG = 1
    KOL_KOLI = 2
    KOL_BERAT = 3
    KOL_CBM = 4

    KOLOM_INPUT_BARANG = (KOL_NAMA_BARANG, KOL_KOLI, KOL_BERAT, KOL_CBM)
    HISTORY_BATCH_SIZE = 150
    HISTORY_TIME_BUDGET = 0.008
    SPLITTER_SETTINGS_KEY = "resi_splitter_state_v1"

    def __init__(self):
        super().__init__()
        self.kode_cabang = self._kode_cabang_aktif()
        self.settings = QSettings(
            ORGANIZATION_NAME,
            APPLICATION_NAME,
        )
        self.current_theme = self.settings.value("theme", "light")
        self.current_resi_data = None
        self._mode_edit = False
        self._resi_sedang_diedit = None
        self._revision_sedang_diedit = None
        self._butuh_update_tema = False
        self._first_show_event_seen = False

        self._mode_total_ongkir = None
        self._subtotal_manual_ongkir = 0
        self._subtotal_auto_ongkir = None
        self._sedang_set_total_ongkir = False
        self._sedang_simpan = False
        self._read_generation = {"history": 0, "autocomplete": 0, "number_preview": 0}
        self._read_workers = {"history": None, "autocomplete": None, "number_preview": None}
        self._read_worker_generations = {"history": None, "autocomplete": None, "number_preview": None}
        self._read_pending = {"history": None, "autocomplete": None, "number_preview": None}
        self._history_render_state = None
        self._history_display_key = None
        self._history_loading = False
        self._layout_pending = set()
        self._resi_export_manager = ExportManager(self)
        self._resi_import_manager = DataImportManager(self)
        self._resi_importer = ResiImporter()
        self._resi_import_preview_pending = None
        self._resi_import_preview_branch = ""

        self._timer_histori = QTimer(self)
        self._timer_histori.setSingleShot(True)
        self._timer_histori.setInterval(250)
        self._timer_histori.timeout.connect(self.filter_data_resi)
        self._timer_render_histori = QTimer(self)
        self._timer_render_histori.setSingleShot(True)
        self._timer_render_histori.timeout.connect(self._render_histori_batch)
        self._timer_layout = QTimer(self)
        self._timer_layout.setSingleShot(True)
        self._timer_layout.setInterval(250)
        self._timer_layout.timeout.connect(self._simpan_layout_tertunda)
        self._timer_autocomplete_sync = QTimer(self)
        self._timer_autocomplete_sync.setInterval(10_000)
        self._timer_autocomplete_sync.timeout.connect(self._refresh_autocomplete_sync)
        self._timer_preview_nomor_resi = QTimer(self)
        self._timer_preview_nomor_resi.setSingleShot(True)
        self._timer_preview_nomor_resi.setInterval(180)
        self._timer_preview_nomor_resi.timeout.connect(self._request_preview_nomor_resi)

        with db_service.performance_timer(
            "Resi.init_ui", threshold=0.02
        ):
            self.init_ui()

        self._pulihkan_ukuran_tabel_resi()
        self._timer_autocomplete_sync.start()

    @staticmethod
    def _kode_cabang_aktif():
        return CURRENT_SESSION.get("kode_cabang", "PUSAT")

    def init_ui(self):
        with db_service.performance_timer(
            "Resi.init_ui.base_layout", threshold=0.02
        ):
            layout_utama = QHBoxLayout(self)
            layout_utama.setContentsMargins(0, 0, 0, 0)
            styles_awal = konversi_style_font_ke_point(
                get_resi_static_styles()
            )

            self.scroll_kiri = QScrollArea()
            self.scroll_kiri.setMinimumWidth(min(700, skalakan_px(360)))
            self.scroll_kiri.setWidgetResizable(True)
            self.scroll_kiri.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll_kiri.setStyleSheet(styles_awal["scroll_kiri"])

            self.widget_kiri = QWidget()
            layout_kiri = QVBoxLayout(self.widget_kiri)
            layout_kiri.setContentsMargins(8, 8, 4, 0)
            layout_kiri.setSpacing(4)

            self.scroll_kiri.setWidget(self.widget_kiri)

        with db_service.performance_timer(
            "Resi.init_ui.top_bar", threshold=0.02
        ):
            self._bangun_top_bar(layout_kiri)
        with db_service.performance_timer(
            "Resi.init_ui.form_pihak", threshold=0.02
        ):
            self._bangun_form_pihak(layout_kiri)
        with db_service.performance_timer(
            "Resi.init_ui.detail_barang", threshold=0.02
        ):
            self._bangun_detail_barang(layout_kiri)
        with db_service.performance_timer(
            "Resi.init_ui.pembayaran", threshold=0.02
        ):
            self._bangun_area_pembayaran(layout_kiri)
        with db_service.performance_timer(
            "Resi.init_ui.action_bar", threshold=0.02
        ):
            self._bangun_action_bar(layout_kiri)
        with db_service.performance_timer(
            "Resi.init_ui.histori", threshold=0.02
        ):
            self._bangun_histori()

        with db_service.performance_timer(
            "Resi.init_ui.splitter", threshold=0.02
        ):
            with db_service.performance_timer(
                "Resi.splitter.create", threshold=0.005
            ):
                self.splitter = QSplitter(Qt.Orientation.Horizontal, self)

            with db_service.performance_timer(
                "Resi.splitter.add_left_widget", threshold=0.005
            ):
                self.splitter.addWidget(self.scroll_kiri)

            with db_service.performance_timer(
                "Resi.splitter.add_right_widget", threshold=0.005
            ):
                self.splitter.addWidget(self.widget_kanan)

            with db_service.performance_timer(
                "Resi.splitter.configure", threshold=0.005
            ):
                self.splitter.setChildrenCollapsible(False)
                self.splitter.setSizes((856, 256))
                self.splitter.setHandleWidth(1)
                self.splitter.setOpaqueResize(True)
                self.splitter.setStretchFactor(0, 3)
                self.splitter.setStretchFactor(1, 1)
                self.splitter.splitterMoved.connect(self._jadwalkan_simpan_splitter)

            self._pulihkan_splitter()

            with db_service.performance_timer(
                "Resi.splitter.add_to_layout", threshold=0.005
            ):
                layout_utama.addWidget(self.splitter)

        with db_service.performance_timer(
            "Resi.init_ui.uppercase_hooks", threshold=0.02
        ):
            self.setup_uppercase_hooks()
        with db_service.performance_timer(
            "Resi.init_ui.autocomplete", threshold=0.02
        ):
            self.setup_autocomplete()
        with db_service.performance_timer(
            "Resi.init_ui.first_item_row", threshold=0.02
        ):
            self.tambah_baris_barang()
        with db_service.performance_timer(
            "Resi.init_ui.resi_number", threshold=0.02
        ):
            self.otomatisasi_nomor_resi()
        with db_service.performance_timer(
            "Resi.init_ui.theme", threshold=0.02
        ):
            self.sesuaikan_tema_lokal()
        with db_service.performance_timer(
            "Resi.init_ui.initial_data_load", threshold=0.02
        ):
            self.load_data_resi()

    @staticmethod
    def _lineedit(placeholder, pakai_tinggi_lokal=True):
        widget = QLineEdit()
        widget.setPlaceholderText(placeholder)
        if pakai_tinggi_lokal:
            atur_tinggi_input(widget, tinggi=32)
        else:
            atur_tinggi_input(widget)
        return widget

    @staticmethod
    def _atur_grid_identitas(grid):
        grid.setVerticalSpacing(8)
        grid.setHorizontalSpacing(8)
        grid.setContentsMargins(10, 8, 8, 8)
        for row in range(3):
            grid.setRowStretch(row, 1)
        grid.setColumnStretch(1, 6)
        grid.setColumnStretch(3, 4)

    @staticmethod
    def _nilai_setting_list(key, default=None):
        raw = db_service.get_setting(key)
        fallback = default if default is not None else []
        if isinstance(raw, str):
            teks = raw.strip()
            if not teks:
                return fallback
            try:
                parsed = json.loads(teks)
            except (TypeError, ValueError, json.JSONDecodeError):
                logger.warning(
                    "Setting JSON %s tidak valid; menggunakan default.", key
                )
                return fallback
            if isinstance(parsed, (list, tuple)):
                return list(parsed)
            logger.warning(
                "Setting %s bukan daftar JSON; menggunakan default.", key
            )
            return fallback
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return raw or fallback

    @staticmethod
    def _normalisasi_daftar_wilayah(nilai=None):
        """Ambil daftar wilayah dari settings.provinsi_tujuan client config.

        Nilai ini berasal dari JSON Supabase yang telah disimpan ke
        pengaturan_sistem saat bootstrap. Data bebas dari Resi/kontak tidak
        pernah digunakan untuk menambah opsi combobox.
        """
        if isinstance(nilai, str):
            try:
                nilai = json.loads(nilai)
            except (TypeError, ValueError, json.JSONDecodeError):
                nilai = []

        if not isinstance(nilai, (list, tuple)):
            nilai = []

        kandidat = []
        for index, item in enumerate(nilai):
            if isinstance(item, dict):
                aktif = item.get("aktif", 1)
                if str(aktif).strip().lower() in {"0", "false", "no", "nonaktif"}:
                    continue
                nama = item.get("nama_wilayah") or item.get("name") or ""
                urutan = item.get("urutan", index * 10)
            else:
                nama = item
                urutan = index * 10

            nama = " ".join(str(nama or "").strip().upper().split())
            # Cegah nilai rusak/hasil gabungan kota masuk sebagai wilayah.
            if not nama or nama.startswith("-") or " - " in nama:
                continue
            try:
                urutan = int(urutan)
            except (TypeError, ValueError):
                urutan = index * 10
            kandidat.append((urutan, index, nama))

        kandidat.sort(key=lambda row: (row[0], row[1]))
        daftar = []
        seen = set()
        for _urutan, _index, nama in kandidat:
            if nama not in seen:
                daftar.append(nama)
                seen.add(nama)

        return daftar

    def _daftar_wilayah_aktif(self):
        """Kembalikan daftar wilayah aktif sesuai konfigurasi Supabase."""
        return list(getattr(self, "_daftar_wilayah_tujuan", []))

    def _wilayah_default_aktif(self):
        """Wilayah pertama pada daftar resmi menjadi default form."""
        daftar = self._daftar_wilayah_aktif()
        return daftar[0] if daftar else ""

    @staticmethod
    def _normalisasi_konfigurasi_kota(nilai=None, wilayah_valid=None):
        """Normalisasi settings.kota_tujuan tanpa mengambil kota dari data transaksi.

        Format yang didukung adalah mapping nama wilayah ke daftar objek kota
        dengan field ``nama`` dan alias opsional, atau daftar string sederhana.
        Popup hanya menampilkan nama kota kanonis. Data hanya berasal dari
        client config Supabase yang disimpan ke pengaturan_sistem.
        """
        if isinstance(nilai, str):
            try:
                nilai = json.loads(nilai)
            except (TypeError, ValueError, json.JSONDecodeError):
                nilai = {}
        if not isinstance(nilai, dict):
            return {}

        wilayah_valid = {
            " ".join(str(item or "").strip().upper().split())
            for item in (wilayah_valid or [])
            if str(item or "").strip()
        }
        hasil = {}
        for raw_wilayah, daftar_raw in nilai.items():
            wilayah = " ".join(str(raw_wilayah or "").strip().upper().split())
            if not wilayah or (wilayah_valid and wilayah not in wilayah_valid):
                continue
            if isinstance(daftar_raw, str):
                try:
                    daftar_raw = json.loads(daftar_raw)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
            if not isinstance(daftar_raw, (list, tuple)):
                continue

            daftar = []
            seen = set()
            for item in daftar_raw:
                if isinstance(item, dict):
                    aktif = item.get("aktif", 1)
                    if str(aktif).strip().lower() in {"0", "false", "no", "nonaktif"}:
                        continue
                    nama = item.get("nama") or item.get("name") or item.get("kota") or ""
                    alias_raw = item.get("alias") or []
                else:
                    nama = item
                    alias_raw = []

                nama = " ".join(str(nama or "").strip().upper().split())
                if isinstance(alias_raw, str):
                    alias_raw = [alias_raw]
                if not isinstance(alias_raw, (list, tuple)):
                    alias_raw = []
                aliases = []
                for alias in alias_raw:
                    alias = " ".join(str(alias or "").strip().upper().split())
                    if alias and alias != nama and alias not in aliases:
                        aliases.append(alias)

                if not nama or nama in seen or nama.startswith("-"):
                    continue
                seen.add(nama)
                # Popup hanya menampilkan nama kota; alias dipakai untuk pencarian.
                daftar.append({
                    "nama": nama,
                    "alias": aliases,
                })

            hasil[wilayah] = daftar
        return hasil

    def _perbarui_autocomplete_kota_tujuan(self, *_args):
        """Muat saran kota dari settings.kota_tujuan untuk wilayah terpilih.

        Completer kota berdiri sendiri: tidak mengisi penerima, telepon, atau
        detail alamat, dan tidak mengambil opsi dari master_penerima/Resi.
        """
        model = getattr(self, "model_autocomplete_kota_tujuan", None)
        if model is None:
            return

        try:
            raw = db_service.get_setting("kota_tujuan")
            config = self._normalisasi_konfigurasi_kota(
                raw, self._daftar_wilayah_aktif()
            )
        except Exception:
            logger.exception("Gagal membaca settings.kota_tujuan")
            config = getattr(self, "_konfigurasi_kota_tujuan", {})

        self._konfigurasi_kota_tujuan = config
        wilayah = " ".join(
            str(self.cb_provinsi.currentText() or "").strip().upper().split()
        )
        daftar = config.get(wilayah, [])
        nama_kota = [item["nama"] for item in daftar]
        if model.stringList() != nama_kota:
            model.setStringList(nama_kota)

        # Model dan nilai yang dipilih sama-sama hanya memakai nama kota.
        self._peta_label_kota_tujuan = {
            item["nama"]: item["nama"] for item in daftar
        }

    def _tampilkan_saran_kota_tujuan(self, teks):
        completer = getattr(self, "comp_kota_tujuan", None)
        model = getattr(self, "model_autocomplete_kota_tujuan", None)
        if completer is None or model is None:
            return

        query = " ".join(str(teks or "").strip().upper().split())
        if not query:
            return

        wilayah = " ".join(
            str(self.cb_provinsi.currentText() or "").strip().upper().split()
        )
        daftar = getattr(self, "_konfigurasi_kota_tujuan", {}).get(wilayah, [])
        cocok = [
            item["nama"]
            for item in daftar
            if query in item["nama"]
            or any(query in alias for alias in item.get("alias", []))
        ]
        if model.stringList() != cocok:
            model.setStringList(cocok)

        if cocok:
            # Filter sudah dilakukan terhadap nama dan alias. Kosongkan prefix
            # QCompleter agar popup menampilkan nama kota kanonis saja, termasuk
            # ketika pengguna mencari menggunakan alias seperti PALANGKARAYA.
            completer.setCompletionPrefix("")
            completer.complete()

    def pilih_autocomplete_kota_tujuan(self, nama_kota):
        """Pilih nama kota kanonis tanpa menyalin metadata/keterangan JSON."""
        label = str(nama_kota or "").strip()
        nama = getattr(self, "_peta_label_kota_tujuan", {}).get(label, label)
        nama = " ".join(str(nama or "").strip().upper().split())
        if not nama:
            return

        def terapkan_nama_kanonis(nilai=nama):
            if not getattr(self, "txt_kota_penerima", None):
                return
            self.txt_kota_penerima.setText(nilai)
            self.txt_kota_penerima.setCursorPosition(len(nilai))

        # Terapkan langsung untuk respons UI, lalu ulangi setelah QCompleter
        # menyelesaikan penyalinan display label ke line edit.
        terapkan_nama_kanonis()
        QTimer.singleShot(0, terapkan_nama_kanonis)

    def _index_wilayah_default(self):
        """Pilih item pertama dari daftar wilayah resmi yang terkonfigurasi."""
        if not hasattr(self, "cb_provinsi") or self.cb_provinsi.count() <= 0:
            return -1
        wilayah_default = self._wilayah_default_aktif()
        if not wilayah_default:
            return -1
        index = self.cb_provinsi.findText(
            wilayah_default, Qt.MatchFlag.MatchFixedString
        )
        return index if index >= 0 else 0

    def _atur_wilayah_default(self):
        """Atur form ke wilayah pertama sesuai urutan konfigurasi Supabase."""
        if not hasattr(self, "cb_provinsi"):
            return
        with blokir_signal_sementara(self.cb_provinsi):
            self.cb_provinsi.setCurrentIndex(self._index_wilayah_default())

    def _pilih_wilayah_resi(self, nilai):
        """Pilih wilayah resmi; nilai legacy/kota jatuh ke default konfigurasi."""
        teks = " ".join(str(nilai or "").strip().upper().split())
        daftar = self._daftar_wilayah_aktif()
        if teks not in daftar:
            teks = self._wilayah_default_aktif()
        index = self.cb_provinsi.findText(teks, Qt.MatchFlag.MatchFixedString) if teks else -1
        if index < 0:
            index = self._index_wilayah_default()
        with blokir_signal_sementara(self.cb_provinsi):
            self.cb_provinsi.setCurrentIndex(index)
        self._perbarui_autocomplete_kota_tujuan()

    def _bangun_top_bar(self, layout_kiri):
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 4)

        self.lbl_main_title = QLabel("Form Input Surat Jalan")
        top_bar.addWidget(self.lbl_main_title)
        top_bar.addStretch(1)

        area_tanggal = QHBoxLayout()
        area_tanggal.setSpacing(8)
        self.date_input = QLabel(self)
        self.date_input.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.date_input.setFixedWidth(160)
        self._tanggal_transaksi = QDate.currentDate()
        self.set_tanggal_resi(self._tanggal_transaksi)
        area_tanggal.addWidget(self.date_input)
        top_bar.addLayout(area_tanggal)
        top_bar.addStretch(1)

        area_resi = QHBoxLayout()
        area_resi.setSpacing(8)
        self.lbl_edit_mode = QLabel("Edit")
        self.lbl_edit_mode.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.lbl_edit_mode.hide()

        self.lbl_resi_tag = QLabel("No. Resi:")
        self.lbl_resi_tag.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.txt_resi_display = QLabel("GEN-RESI-CODE")
        self.txt_resi_display.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.txt_resi_display.setFixedWidth(200)
        self.txt_resi_display.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        area_resi.addWidget(self.lbl_edit_mode)
        area_resi.addWidget(self.lbl_resi_tag)
        area_resi.addWidget(self.txt_resi_display)
        top_bar.addLayout(area_resi)
        layout_kiri.addLayout(top_bar)

    def _bangun_form_pihak(self, layout_kiri):
        cards = QHBoxLayout()
        cards.setSpacing(8)

        self.group_pengirim = QGroupBox("")
        grid = QGridLayout(self.group_pengirim)
        self._atur_grid_identitas(grid)

        self.txt_pengirim = self._lineedit("Nama pengirim/perusahaan/toko ...")
        self.txt_hp_pengirim = self._lineedit("08xx xxxx ...")
        self.txt_alamat_pengirim = self._lineedit("Masukkan alamat lengkap ...")
        self.txt_kota_pengirim = self._lineedit("Kota asal ...")
        self.btn_clear_pengirim = self._buat_tombol_clear_container(
            self.group_pengirim,
            "Reset pengirim",
            self.bersihkan_data_pengirim,
        )

        for label, widget, row, label_col, widget_col, span in (
            ("Pengirim:", self.txt_pengirim, 0, 0, 1, 1),
            ("No. HP:", self.txt_hp_pengirim, 0, 2, 3, 1),
            ("Alamat:", self.txt_alamat_pengirim, 1, 0, 1, 3),
            ("Asal:", self.txt_kota_pengirim, 2, 0, 1, 1),
        ):
            grid.addWidget(QLabel(label), row, label_col)
            grid.addWidget(widget, row, widget_col, 1, span)

        grid.addWidget(
            self.btn_clear_pengirim,
            2,
            3,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

        self.group_penerima = QGroupBox("")
        grid = QGridLayout(self.group_penerima)
        self._atur_grid_identitas(grid)

        self.txt_penerima = self._lineedit("Nama penerima/perusahaan/toko...")
        self.txt_hp_penerima = self._lineedit("08xx xxxx ...")
        self.txt_alamat_penerima = self._lineedit("Masukkan alamat lengkap ...")
        self.txt_kota_penerima = self._lineedit("Kota tujuan ...")
        self.cb_provinsi = QComboBox()
        self.cb_provinsi.installEventFilter(self)
        # settings.provinsi_tujuan berasal dari JSON client config Supabase.
        self._daftar_wilayah_tujuan = self._normalisasi_daftar_wilayah(
            self._nilai_setting_list("provinsi_tujuan", [])
        )
        self.cb_provinsi.addItems(self._daftar_wilayah_tujuan)
        # Item pertama dari settings.provinsi_tujuan menjadi default form.
        # Tidak ada fallback hardcode: urutan master Supabase adalah acuan.
        self._atur_wilayah_default()
        self.cb_provinsi.currentTextChanged.connect(self.otomatisasi_nomor_resi)
        self.cb_provinsi.currentTextChanged.connect(
            self._perbarui_autocomplete_kota_tujuan
        )
        self.btn_clear_penerima = self._buat_tombol_clear_container(
            self.group_penerima,
            "Reset penerima",
            self.bersihkan_data_penerima,
        )

        tujuan = QHBoxLayout()
        tujuan.setSpacing(8)
        tujuan.setContentsMargins(0, 0, 0, 0)
        tujuan.addWidget(self.txt_kota_penerima, stretch=9)
        tujuan.addWidget(self.cb_provinsi, stretch=9)
        tujuan.addStretch(1)
        tujuan.addWidget(
            self.btn_clear_penerima,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

        grid.addWidget(QLabel("Penerima:"), 0, 0)
        grid.addWidget(self.txt_penerima, 0, 1)
        grid.addWidget(QLabel("No. HP:"), 0, 2)
        grid.addWidget(self.txt_hp_penerima, 0, 3)
        grid.addWidget(QLabel("Alamat:"), 1, 0)
        grid.addWidget(self.txt_alamat_penerima, 1, 1, 1, 3)
        grid.addWidget(QLabel("Tujuan:"), 2, 0)
        grid.addLayout(tujuan, 2, 1, 1, 3)

        cards.addWidget(self.group_pengirim, stretch=1)
        cards.addWidget(self.group_penerima, stretch=1)
        layout_kiri.addLayout(cards)

    def _bangun_detail_barang(self, layout_kiri):
        self.group_tabel_container = QGroupBox("")
        self.group_tabel_container.setMinimumHeight(320)
        layout = QVBoxLayout(self.group_tabel_container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        self.table_items = QTableWidget()
        pasang_header_wrap(self.table_items)
        self.table_items.setColumnCount(5)
        self.table_items.setHorizontalHeaderLabels(
            ["NO.", "NAMA BARANG", "KOLI", "BERAT (Kg)", "KUBIK (m³)"]
        )
        self.table_items.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.table_items.horizontalHeader()

        header.setHighlightSections(False)

        for kolom, lebar in {
            0: 42,
            1: 400,
            2: 100,
            3: 100,
            4: 100,
        }.items():
            mode = (
                QHeaderView.ResizeMode.Fixed
                if kolom == self.KOL_NO
                else QHeaderView.ResizeMode.Interactive
            )
            header.setSectionResizeMode(kolom, mode)
            self.table_items.setColumnWidth(kolom, lebar)
        header.setStretchLastSection(True)
        header.sectionResized.connect(self.auto_save_ukuran_kolom)
        self.table_items.setMinimumHeight(150)
        self.table_items.verticalHeader().setVisible(False)
        layout.addWidget(self.table_items)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.btn_tambah_baris = QPushButton("＋Tambah Baris")
        self.btn_tambah_baris.clicked.connect(lambda: self.tambah_baris_barang(fokus=True))
        self.btn_hapus_baris = QPushButton("－Hapus Baris")
        self.btn_hapus_baris.clicked.connect(self.hapus_baris_terpilih)
        self.btn_clear_barang = self._buat_tombol_clear_container(
            self.group_tabel_container,
            "Reset detail barang",
            self.bersihkan_detail_barang,
        )

        actions.addWidget(self.btn_tambah_baris)
        actions.addWidget(self.btn_hapus_baris)
        actions.addStretch(1)
        actions.addWidget(
            self.btn_clear_barang,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        layout.addLayout(actions)
        layout_kiri.addWidget(self.group_tabel_container)

    def _bangun_area_pembayaran(self, layout_kiri):
        area = QHBoxLayout()
        area.setSpacing(8)
        self._bangun_form_finance(area)

        self.layout_pay_method = QHBoxLayout()
        self.layout_pay_method.setContentsMargins(0, 0, 0, 0)
        self.layout_pay_method.setSpacing(8)
        self.rek_cards_labels = []
        rekening_styles = get_resi_rekening_styles(self.current_theme == "dark")
        style_card = rekening_styles["card"]
        self.box_np = self._buat_panel_rekening(
            "Rekening Nonpajak", "rekening_nonpajak", style_card
        )
        self.box_p = self._buat_panel_rekening(
            "Rekening Pajak (PT)", "rekening_pajak", style_card
        )
        self.layout_pay_method.addWidget(self.box_np, stretch=1)
        self.layout_pay_method.addWidget(self.box_p, stretch=1)
        area.addLayout(self.layout_pay_method, stretch=55)
        layout_kiri.addLayout(area)

    def _bangun_form_finance(self, area):
        self.group_finance = QGroupBox("")
        grid = QGridLayout(self.group_finance)
        grid.setSpacing(8)
        grid.setContentsMargins(10, 8, 8, 8)

        self.txt_ongkir_kg = self._lineedit("Ongkir /kg")
        self.txt_ongkir_kg.installEventFilter(self)
        self.txt_ongkir_m3 = self._lineedit("Ongkir /m3")
        self.txt_total_ongkir = self._lineedit("Input Bisa Otomatis dan Manual")
        set_tooltip(
            self.txt_total_ongkir,
            "Untuk transaksi PAJAK, angka manual dianggap subtotal sebelum PPN 1,1%.",
        )
        self.txt_total_ongkir.textEdited.connect(self._catat_subtotal_ongkir_manual)
        self.txt_total_ongkir.editingFinished.connect(self._terapkan_ppn_ke_total_manual)

        self.cb_pajak = QComboBox()
        self.cb_pajak.addItems(["NONPAJAK", "PAJAK (PPN 1,1%)"])
        set_tooltip(
            self.cb_pajak,
            "PAJAK menambahkan PPN 1,1% ke subtotal ongkir.",
        )
        self.cb_pajak.currentTextChanged.connect(self.otomatisasi_nomor_resi)
        self.cb_pajak.currentTextChanged.connect(
            self._perbarui_total_saat_jenis_transaksi_berubah
        )
        self.cb_payment = QComboBox()
        self.cb_payment.addItems(["TF (INVOICE)", "TF (RESI)", "CASH"])
        self.btn_clear_finance = self._buat_tombol_clear_container(
            self.group_finance,
            "Reset detail ongkir",
            self.bersihkan_detail_pembayaran,
        )

        for widget in (self.txt_ongkir_kg, self.txt_ongkir_m3):
            widget.textChanged.connect(self.kalkulator_finansial_otomatis)
            widget.textChanged.connect(
                lambda _text=None, w=widget: format_input_ribuan_gaya_indonesia(w)
            )
        self.txt_total_ongkir.textChanged.connect(
            lambda _text=None: format_input_ribuan_gaya_indonesia(self.txt_total_ongkir)
        )

        fields = (
            ("Ongkir per kg (Rp):", self.txt_ongkir_kg),
            ("Ongkir per m³ (Rp):", self.txt_ongkir_m3),
            ("Total Ongkir (Rp):", self.txt_total_ongkir),
            ("Jenis Transaksi:", self.cb_pajak),
            ("Metode Payment:", self.cb_payment),
        )
        for row, (label, widget) in enumerate(fields):
            grid.addWidget(QLabel(label), row, 0)
            if widget in (self.cb_pajak, self.cb_payment):
                grid.addWidget(widget, row, 1)
            else:
                grid.addWidget(widget, row, 1, 1, 2)

        grid.setColumnStretch(1, 5)
        grid.setColumnStretch(2, 1)
        grid.addWidget(
            self.btn_clear_finance,
            4,
            2,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        grid.setRowStretch(5, 1)
        area.addWidget(self.group_finance, stretch=45)

    def _buat_panel_rekening(self, judul, setting_key, style_card):
        box = QGroupBox(judul)
        outer = QVBoxLayout(box)
        outer.setContentsMargins(4, 10, 4, 4)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        self._bangun_kartu_rekening(
            self._nilai_setting_list(setting_key),
            layout,
            style_card,
        )
        layout.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        return box

    def _bangun_action_bar(self, layout_kiri):
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(0)

        self.widget_action_kiri = QWidget()
        self.widget_action_kiri.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.btn_generate_simpan = QPushButton("Simpan dan Cetak")
        self.btn_generate_simpan.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.btn_generate_simpan.setStyleSheet(
            konversi_font_qss_ke_point(get_btn_simpan_cetak_style())
        )
        self.btn_generate_simpan.clicked.connect(self.simpan_ke_database)
        self.cb_payment.installEventFilter(self)
        self.btn_generate_simpan.installEventFilter(self)

        self.widget_action_kanan = QWidget()
        self.widget_action_kanan.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        right = QHBoxLayout(self.widget_action_kanan)
        right.setContentsMargins(12, 0, 0, 0)
        right.setSpacing(0)
        self.lbl_reset_form = QPushButton("Reset Form")
        self.lbl_reset_form.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.lbl_reset_form.clicked.connect(self.reset_form_input_manual)
        self.lbl_reset_form.installEventFilter(self)
        right.addWidget(
            self.lbl_reset_form,
            0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        right.addStretch(1)

        actions.addWidget(self.widget_action_kiri, stretch=1)
        actions.addWidget(self.btn_generate_simpan, 0, Qt.AlignmentFlag.AlignCenter)
        actions.addWidget(self.widget_action_kanan, stretch=1)
        layout_kiri.addSpacing(15)
        layout_kiri.addLayout(actions)
        layout_kiri.addStretch(1)

    def _bangun_histori(self):
        self.widget_kanan = QWidget()
        self.widget_kanan.setMinimumWidth(min(256, skalakan_px(220)))
        self.widget_kanan.setMaximumWidth(520)
        layout = QVBoxLayout(self.widget_kanan)
        layout.setContentsMargins(6, 8, 8, 8)
        layout.setSpacing(8)

        # Header histori hanya menampilkan judul; filter tidak dipersistenkan.
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.lbl_histori_title = QLabel("Histori Resi")

        # Akses ekspor Resi dipusatkan pada menu aplikasi (tombol tiga titik).
        self.btn_export_resi = None
        self._resi_export_manager.set_button(None)

        header.addWidget(self.lbl_histori_title)
        header.addStretch(1)
        layout.addLayout(header)

        # Filter periode dan pencarian sejajar, mengikuti pola panel Histori Manifest.
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)

        self.cb_periode_histori = QComboBox()
        self.cb_periode_histori.addItem("Hari ini", "day")
        self.cb_periode_histori.addItem("7 hari", "week")
        self.cb_periode_histori.addItem("Bulan ini", "month")
        self.cb_periode_histori.addItem("Tahun ini", "year")
        # Default setiap aplikasi dibuka: Hari ini. Nilai filter sengaja
        # tidak disimpan, sehingga instance baru selalu mulai dari kondisi awal.
        self.cb_periode_histori.setCurrentIndex(0)
        # Beri ruang cukup untuk teks periode dan ikon panah combobox.
        self.cb_periode_histori.setMinimumWidth(112)
        self.cb_periode_histori.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        set_tooltip(
            self.cb_periode_histori,
            "Pilih cakupan periode histori",
        )
        self.cb_periode_histori.currentIndexChanged.connect(self._ubah_periode_histori)

        self.txt_search = self._lineedit(
            "Cari resi, pengirim, penerima...",
            pakai_tinggi_lokal=False,
        )
        self.txt_search.clear()
        self.txt_search.textChanged.connect(self._jadwalkan_pencarian_histori)

        filter_row.addWidget(self.cb_periode_histori)
        filter_row.addWidget(self.txt_search, 1)
        layout.addLayout(filter_row)

        self.list_histori = QTreeWidget()
        self.list_histori.setColumnCount(2)
        self.list_histori.setHeaderHidden(True)
        self.list_histori.setUniformRowHeights(True)
        self.list_histori.header().setResizeContentsPrecision(100)
        self.list_histori.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents,
        )
        self.list_histori.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch,
        )
        self.list_histori.itemDoubleClicked.connect(self.munculkan_preview)
        self.list_histori.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_histori.customContextMenuRequested.connect(
            self._tampilkan_context_menu_histori
        )
        layout.addWidget(self.list_histori, 1)

    def mulai_ekspor_resi_kuartalan(self):
        """Ekspor arsip Resi per kuartal melalui dialog opsi khusus Resi."""
        if self._resi_export_manager.is_running or self._resi_import_manager.is_running:
            QMessageBox.information(
                self,
                "Proses Resi Sedang Berjalan",
                "Tunggu sampai proses ekspor atau import Resi selesai.",
            )
            return

        cabang = self._kode_cabang_aktif()
        try:
            daftar_provinsi = ambil_provinsi_resi_ekspor(cabang)
        except Exception as error:
            logger.exception("Gagal membaca daftar provinsi untuk ekspor Resi.")
            QMessageBox.critical(
                self, "Ekspor Resi", f"Gagal membaca provinsi dari database:\n{error}"
            )
            return

        if not daftar_provinsi:
            QMessageBox.information(
                self,
                "Ekspor Resi",
                "Belum ada Resi resmi dengan provinsi tujuan pada cabang aktif.",
            )
            return

        # Tahun disiapkan per provinsi agar pilihan tahun selalu sesuai dengan
        # data provinsi yang sedang dipilih pada dialog.
        years_by_province = {}
        try:
            for provinsi in daftar_provinsi:
                years_by_province[str(provinsi).strip().upper()] = [
                    str(year)
                    for year in (ambil_tahun_resi_ekspor(cabang, provinsi) or [])
                ]
        except Exception as error:
            logger.exception("Gagal membaca daftar tahun Resi untuk ekspor.")
            QMessageBox.critical(
                self, "Ekspor Resi", f"Gagal membaca tahun Resi dari database:\n{error}"
            )
            return

        daftar_provinsi = [
            province for province in daftar_provinsi
            if years_by_province.get(str(province).strip().upper())
        ]
        if not daftar_provinsi:
            QMessageBox.information(
                self, "Ekspor Resi", "Tidak ada tahun arsip yang tersedia untuk provinsi tujuan."
            )
            return

        provinsi_form = str(self.cb_provinsi.currentText() or "").strip().upper()
        default_documents = os.path.join(os.path.expanduser("~"), "Documents")
        dialog = ResiExportDialog(
            daftar_provinsi,
            years_by_province.get(str(daftar_provinsi[0]).strip().upper(), []),
            years_by_province=years_by_province,
            current_province=provinsi_form,
            default_directory=default_documents,
            parent=self,
        )
        if not dialog.exec():
            return
        options = dialog.get_options()
        provinsi = options["provinsi"]
        tahun = options["tahun"]
        direktori = options["direktori"]

        try:
            periods = buat_periode_kuartal_resi(tahun)
        except ValueError as error:
            QMessageBox.warning(self, "Ekspor Resi", str(error))
            return
        if not periods:
            QMessageBox.information(
                self, "Ekspor Resi", "Tidak ada periode kuartal yang tersedia untuk tahun tersebut."
            )
            return

        file_target = [
            os.path.join(
                direktori,
                buat_nama_file_arsip_resi(cabang, provinsi, tahun, item["kuartal"]),
            )
            for item in periods
        ]
        if not ExportDialogs.konfirmasi_timpa(
            self, file_target, title="Timpa Arsip Resi yang Ada?"
        ):
            return

        exporter = ResiExporter(cabang, provinsi, tahun, direktori)
        worker = ExportWorker(exporter.export)
        self._resi_export_manager.start(
            worker,
            title="Ekspor Arsip Resi",
            initial_message=f"Menyiapkan arsip Resi {provinsi}...",
            maximum=0,
            cancellable=True,
            on_success=self._ekspor_resi_selesai,
            on_error=self._ekspor_resi_gagal,
        )

    def _ekspor_resi_selesai(self, result):
        files = list((result or {}).get("files") or [])
        total_resi = int((result or {}).get("total_resi") or 0)
        provinsi = str((result or {}).get("provinsi") or "").strip()
        empty_quarters = list((result or {}).get("empty_quarters") or [])
        cancelled = bool((result or {}).get("cancelled"))

        if not files:
            pesan = (
                "Ekspor dibatalkan sebelum ada workbook yang selesai."
                if cancelled else
                "Tidak ada Resi pada periode kuartal yang dipilih. Tidak ada workbook yang dibuat."
            )
            QMessageBox.information(self, "Ekspor Arsip Resi", pesan)
            return

        daftar_file = "\n".join(os.path.basename(path) for path in files)
        status = "Ekspor dibatalkan. Workbook yang selesai tetap disimpan." if cancelled else "Ekspor berhasil."
        pesan = (
            f"{status}\n\nProvinsi: {provinsi}\n"
            f"Total Resi: {total_resi}\n"
            f"Total workbook: {len(files)}\n\n{daftar_file}\n\n"
            "Workbook ini dapat langsung dipakai untuk bekerja dan dicetak. "
            "Edit sheet nota sesuai kebutuhan, lalu gunakan menu Impor Data > Resi "
            "untuk menerapkan perubahan melalui Smart Merge. Metadata import tersimpan tersembunyi."
        )
        if empty_quarters:
            pesan += "\n\nKuartal tanpa Resi dilewati: " + ", ".join(
                f"Q{q}" for q in empty_quarters
            )
        QMessageBox.information(self, "Ekspor Arsip Resi", pesan)

    def _ekspor_resi_gagal(self, pesan_error):
        QMessageBox.critical(
            self, "Ekspor Arsip Resi Gagal",
            f"Ekspor Resi tidak dapat diselesaikan:\n{pesan_error}",
        )

    def mulai_import_data_resi_excel(self):
        """Mulai preview Smart Merge melalui layanan Import Manager."""
        if self._resi_export_manager.is_running or self._resi_import_manager.is_running:
            QMessageBox.information(
                self,
                "Proses Resi Sedang Berjalan",
                "Tunggu sampai proses ekspor atau import Resi yang berjalan selesai.",
            )
            return

        cabang = str(self._kode_cabang_aktif() or "").strip().upper()
        default_directory = os.path.join(os.path.expanduser("~"), "Documents")
        path = DataImportDialogs.pilih_file_excel(
            self,
            "Pilih Arsip Resi hasil Ekspor",
            directory=default_directory,
        )
        if not path:
            return

        self._resi_import_preview_pending = None
        self._resi_import_preview_branch = cabang
        worker = DataImportWorker(
            lambda _progress, _cancelled: self._resi_importer.preview(path, cabang)
        )
        self._resi_import_manager.start(
            worker,
            title="Periksa Data Resi",
            initial_message="Membaca workbook dan membandingkan data...",
            maximum=0,
            cancellable=False,
            on_success=self._simpan_preview_import_resi,
            on_error=self._preview_import_resi_gagal,
            on_finished=self._lanjutkan_preview_import_resi,
        )

    def _simpan_preview_import_resi(self, preview):
        self._resi_import_preview_pending = preview or {}

    def _lanjutkan_preview_import_resi(self):
        """Tampilkan pilihan perubahan setelah worker preview benar-benar selesai."""
        preview = self._resi_import_preview_pending
        cabang = self._resi_import_preview_branch
        self._resi_import_preview_pending = None
        if preview is None:
            return

        records_new = list(preview.get("records_new") or preview.get("records_ready") or [])
        records_update = list(preview.get("records_update") or [])
        selected_updates = DataImportDialogs.pilih_update_resi(self, records_update)
        if selected_updates is None:
            return
        if not DataImportDialogs.konfirmasi_import_resi(
            self, preview, selected_updates, cabang
        ):
            return

        worker = DataImportWorker(
            lambda progress, cancelled: self._resi_importer.import_batch(
                records_new,
                selected_updates,
                cabang,
                progress=progress,
                cancelled=cancelled,
            )
        )
        total_tasks = len(records_new) + len(selected_updates)
        self._resi_import_manager.start(
            worker,
            title="Impor Data Resi",
            initial_message=(
                f"Menyiapkan {len(records_new)} Resi baru dan "
                f"{len(selected_updates)} update Resi lama..."
            ),
            maximum=total_tasks,
            cancellable=True,
            on_success=self._impor_data_resi_selesai,
            on_error=self._impor_data_resi_gagal,
        )

    def _preview_import_resi_gagal(self, pesan_error):
        QMessageBox.critical(
            self,
            "File Import Resi Tidak Valid",
            "File tidak dapat dibaca atau formatnya tidak sesuai:\n"
            f"{pesan_error}",
        )

    def _impor_data_resi_selesai(self, result):
        result = result or {}
        if result.get("cancelled"):
            QMessageBox.warning(
                self,
                "Import Resi Dibatalkan",
                "Import dibatalkan. Seluruh perubahan dalam batch telah di-rollback; "
                "tidak ada Resi yang ditambahkan.\n\n"
                f"Backup database: {result.get('backup_path') or 'Tidak dibuat'}",
            )
            return

        imported = int(result.get("imported") or 0)
        updated = int(result.get("updated") or 0)
        if imported or updated:
            self.setup_autocomplete()
            self.load_data_resi()

        pesan = (
            "Smart Merge Data Resi selesai.\n\n"
            f"Resi baru ditambahkan: {imported}\n"
            f"Resi lama diperbarui: {updated}\n"
            f"Detail diperbarui: {int(result.get('details_updated') or 0)}\n"
            f"Detail baru ditambahkan: {int(result.get('details_added') or 0)}\n"
            f"Detail dihapus (soft-delete): {int(result.get('details_deleted') or 0)}\n"
            f"Counter berhasil disesuaikan: {int(result.get('counter_updated') or 0)}\n"
            f"Counter tidak dapat dipetakan otomatis: {int(result.get('counter_not_updated') or 0)}\n\n"
            f"Backup database: {result.get('backup_path') or 'Tidak diperlukan'}"
        )
        if int(result.get("counter_not_updated") or 0):
            pesan += (
                "\n\nPerhatian: sebagian nomor Resi tidak cocok dengan seri penomoran "
                "aktif. Periksa pengaturan counter sebelum menerbitkan nomor baru."
            )
        QMessageBox.information(self, "Import Data Resi Selesai", pesan)

    def _impor_data_resi_gagal(self, pesan_error):
        QMessageBox.critical(
            self,
            "Import Data Resi Gagal",
            "Import tidak diselesaikan dan transaksi database dibatalkan.\n\n"
            f"Detail: {pesan_error}",
        )


    def set_tanggal_resi(self, qdate):
        self._tanggal_transaksi = qdate
        nama_hari = {
            1: "Senin", 2: "Selasa", 3: "Rabu", 4: "Kamis",
            5: "Jumat", 6: "Sabtu", 7: "Minggu"
        }
        teks = f"{nama_hari.get(qdate.dayOfWeek(), '')}, {qdate.toString('dd/MM/yyyy')}"
        self.date_input.setText(teks)

    def reset_form_input_manual(self, _link=None):
        jawaban = QMessageBox.question(
            self,
            "Reset Form",
            "Bersihkan seluruh data input surat jalan?\n\n"
            "Data yang belum disimpan akan hilang.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )

        if jawaban != QMessageBox.StandardButton.Yes:
            return

        self._keluar_mode_edit()
        self.set_tanggal_resi(QDate.currentDate())

        reset_form_input_global(
            self.group_pengirim,
        )
        reset_form_input_global(
            self.group_penerima,
            indeks_combo_default=0,
        )
        self._atur_wilayah_default()
        reset_form_input_global(
            self.group_tabel_container,
            kosongkan_tabel=True,
        )
        self._reset_status_kalkulator_ongkir()
        reset_form_input_global(
            self.group_finance,
            indeks_combo_default=0,
        )

        self.tambah_baris_barang()

        self.kalkulator_finansial_otomatis()
        self.otomatisasi_nomor_resi()

        QTimer.singleShot(0, self.txt_pengirim.setFocus)

    def _buat_tombol_clear_container(self, parent, tooltip, callback):
        tombol = QToolButton(parent)
        tombol.setText("⟳")
        set_tooltip(tombol, tooltip)
        tombol.setFixedSize(20, 20)
        tombol.setProperty("_ui_scaler_min_width", 20)
        tombol.setProperty("_ui_scaler_min_height", 20)
        tombol.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        win = self.window()
        if win and hasattr(win, "current_theme"):
            is_dark = win.current_theme == "dark"
        else:
            is_dark = getattr(self, "current_theme", "light") == "dark"
        tombol.setStyleSheet(
            konversi_font_qss_ke_point(get_btn_clear_container_style(is_dark))
        )
        tombol.clicked.connect(callback)

        if not hasattr(self, "_tombol_clear_list"):
            self._tombol_clear_list = []
        self._tombol_clear_list.append(tombol)
        return tombol

    def bersihkan_data_pengirim(self):
        reset_form_input_global(
            self.group_pengirim,
            fokus_ke=self.txt_pengirim,
        )

    def bersihkan_data_penerima(self):
        reset_form_input_global(
            self.group_penerima,
            indeks_combo_default=0,
            fokus_ke=self.txt_penerima,
        )
        self._atur_wilayah_default()
        self.otomatisasi_nomor_resi()

    def bersihkan_detail_barang(self):
        reset_form_input_global(
            self.group_tabel_container,
            kosongkan_tabel=True,
        )
        self.tambah_baris_barang()
        self.kalkulator_finansial_otomatis()

        widget_nama = self.table_items.cellWidget(
            0,
            self.KOL_NAMA_BARANG,
        )
        if widget_nama is not None:
            QTimer.singleShot(0, widget_nama.setFocus)

    def bersihkan_detail_pembayaran(self):
        indeks_pajak_edit = self.cb_pajak.currentIndex() if self._mode_edit else None
        self._reset_status_kalkulator_ongkir()
        reset_form_input_global(
            self.group_finance,
            indeks_combo_default=0,
            fokus_ke=self.txt_ongkir_kg,
        )
        if indeks_pajak_edit is not None and self.cb_pajak.count() > 0:
            with blokir_signal_sementara(self.cb_pajak):
                self.cb_pajak.setCurrentIndex(
                    max(0, min(indeks_pajak_edit, self.cb_pajak.count() - 1))
                )
        self.kalkulator_finansial_otomatis()
        self.otomatisasi_nomor_resi()

    @db_service.profile_performance("Resi.show_event", threshold=0.001)
    def showEvent(self, event):
        super().showEvent(event)
        self.kode_cabang = self._kode_cabang_aktif()

        if not self._first_show_event_seen:
            self._first_show_event_seen = True
            # Preview dapat berubah selama startup sync berlangsung. Segarkan
            # saat tab pertama kali benar-benar ditampilkan.
            self.otomatisasi_nomor_resi()
            QTimer.singleShot(0, self._terapkan_tema_setelah_show_awal)
            return

        is_dark = self._tema_gelap_aktif()
        tema_sekarang = "dark" if is_dark else "light"
        if (
            getattr(self, "_tema_terakhir_terpasang", None) != tema_sekarang
            or getattr(self, "_butuh_update_tema", False)
        ):
            with db_service.performance_timer(
                "Resi.show_event.apply_theme", threshold=0.001
            ):
                self._eksekusi_penyesuaian_tema(tema_sekarang, is_dark)

        with db_service.performance_timer(
            "Resi.show_event.load_data", threshold=0.001
        ):
            self.load_data_resi()
        self.otomatisasi_nomor_resi()

    def _terapkan_tema_setelah_show_awal(self):
        """Terapkan tema lokal setelah event show pertama selesai diproses Qt."""
        if not self.isVisible():
            self._butuh_update_tema = True
            return

        is_dark = self._tema_gelap_aktif()
        tema_sekarang = "dark" if is_dark else "light"
        if (
            getattr(self, "_tema_terakhir_terpasang", None) != tema_sekarang
            or getattr(self, "_butuh_update_tema", False)
        ):
            with db_service.performance_timer(
                "Resi.first_show.apply_theme", threshold=0.001
            ):
                self._eksekusi_penyesuaian_tema(tema_sekarang, is_dark)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.StyleChange or event.type() == QEvent.Type.PaletteChange:
            self.sesuaikan_tema_lokal()
        super().changeEvent(event)

    def _samakan_tampilan_editor_detail_barang(self) -> None:
        """Jaga editor detail barang tetap mengikuti font tabel, bukan font form."""
        table = getattr(self, "table_items", None)
        if table is None:
            return

        font_tabel = table.font()
        for row in range(table.rowCount()):
            for kolom in self.KOLOM_INPUT_BARANG:
                editor = table.cellWidget(row, kolom)
                if editor is None:
                    continue

                # Styling input global hanya untuk form utama. Kembalikan
                # stylesheet dasar editor tabel jika helper global mengubahnya.
                style_dasar = getattr(editor, "_resi_detail_style_dasar", None)
                if style_dasar is not None and editor.styleSheet() != style_dasar:
                    editor.setStyleSheet(style_dasar)

                if editor.font() != font_tabel:
                    editor.setFont(font_tabel)

    def _terapkan_tema_detail_barang(self, is_dark: bool) -> None:
        table = getattr(self, "table_items", None)
        if table is None:
            return

        theme = get_resi_detail_barang_theme(is_dark=is_dark)

        qss = get_table_input_styles(is_dark, theme=theme)
        qss += "\n" + get_resi_detail_barang_header_style()
        pasang_style_tabel(table, konversi_font_qss_ke_point(qss))
        table.setAlternatingRowColors(theme["alternating_row_colors"])
        table.setShowGrid(theme["show_grid"])
        table.setMouseTracking(theme["mouse_tracking"])
        table.viewport().setMouseTracking(theme["mouse_tracking"])
        table.setFont(get_resi_detail_barang_font(table.font()))

    def sesuaikan_tema_lokal(self):
        is_dark = self._tema_gelap_aktif()
        tema_baru = "dark" if is_dark else "light"

        if getattr(self, "_tema_terakhir_terpasang", None) == tema_baru:
            return

        if not self.isVisible():
            self._butuh_update_tema = True
            return

        self._eksekusi_penyesuaian_tema(tema_baru, is_dark)

    def _eksekusi_penyesuaian_tema(self, tema_baru, is_dark):
        self._tema_terakhir_terpasang = tema_baru
        self.current_theme = tema_baru
        self._butuh_update_tema = False

        self.setUpdatesEnabled(False)
        try:
            with db_service.performance_timer(
                "Resi.theme_step.tooltip_style", threshold=0.001
            ):
                apply_tooltip_style(is_dark)
            with db_service.performance_timer(
                "Resi.theme_step.build_styles", threshold=0.001
            ):
                styles = self._buat_resi_styles(is_dark)

            splitter = getattr(self, "splitter", None)
            if splitter is not None and splitter.styleSheet():
                with db_service.performance_timer(
                    "Resi.theme_step.splitter_stylesheet", threshold=0.001
                ):
                    splitter.setStyleSheet("")

            with db_service.performance_timer(
                "Resi.theme_step.named_stylesheets", threshold=0.001
            ):
                self._pasang_stylesheet_nama(
                    (
                        "lbl_main_title", "lbl_tgl_tag", "lbl_edit_mode", "lbl_resi_tag", "txt_resi_display",
                        "date_input", "txt_search", "lbl_histori_title",
                        "cb_periode_histori",
                        # Kedua widget ini memiliki stylesheet khusus yang dipasang
                        # pada langkah tema tersendiri; hindari setStyleSheet ganda.
                        "btn_generate_simpan", "lbl_reset_form", "scroll_kiri",
                        "group_pengirim", "group_penerima", "group_tabel_container",
                        "group_finance", "btn_tambah_baris", "btn_hapus_baris",
                        "box_np", "box_p",
                    ),
                    styles,
                )
            with db_service.performance_timer(
                "Resi.theme_step.history_static", threshold=0.001
            ):
                self._terapkan_tema_histori_statis()
            with db_service.performance_timer(
                "Resi.theme_step.history_manifest", threshold=0.001
            ):
                self._terapkan_style_histori_resi(is_dark)
            with db_service.performance_timer(
                "Resi.theme_step.input_theme", threshold=0.001
            ):
                self._terapkan_tema_input(styles)
            with db_service.performance_timer(
                "Resi.theme_step.detail_table", threshold=0.001
            ):
                self._terapkan_tema_detail_barang(is_dark=is_dark)
            with db_service.performance_timer(
                "Resi.theme_step.account_style", threshold=0.001
            ):
                self._terapkan_style_rekening(is_dark)

            with db_service.performance_timer(
                "Resi.theme_step.date_clear_buttons", threshold=0.001
            ):
                self.date_input.update()
                self._perbarui_style_tombol_clear(is_dark)
            with db_service.performance_timer(
                "Resi.theme_step.global_input_styles", threshold=0.001
            ):
                terapkan_style_input_global(self, is_dark)
            with db_service.performance_timer(
                "Resi.theme_step.autocomplete_popups", threshold=0.001
            ):
                self._terapkan_style_popup_autocomplete(styles)
            with db_service.performance_timer(
                "Resi.theme_step.detail_editor_font", threshold=0.001
            ):
                self._samakan_tampilan_editor_detail_barang()
        finally:
            self.setUpdatesEnabled(True)
            self.update()

    def _terapkan_style_popup_autocomplete(self, styles):
        """Samakan font dan hover highlight semua popup autocomplete Tab Resi."""
        qss = styles.get("autocomplete_popup")
        if not qss:
            return

        pasangan = (
            ("comp_pengirim", "txt_pengirim"),
            ("comp_penerima", "txt_penerima"),
            ("comp_kota_tujuan", "txt_kota_penerima"),
        )
        for nama_completer, nama_input in pasangan:
            completer = getattr(self, nama_completer, None)
            line_edit = getattr(self, nama_input, None)
            if completer is None:
                continue

            popup = completer.popup()
            if popup is None:
                continue

            # Gunakan font input pemiliknya. QSS popup tidak menetapkan ukuran
            # font atau padding item, sehingga tinggi baris mengikuti metrik Qt
            # seperti dropdown penerima yang sebelumnya sudah pas.
            if line_edit is not None:
                popup.setFont(line_edit.font())

            if popup.styleSheet() != qss:
                popup.setStyleSheet(qss)

            popup.setMouseTracking(True)
            popup.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            viewport = popup.viewport()
            if viewport is not None:
                if line_edit is not None:
                    viewport.setFont(line_edit.font())
                viewport.setMouseTracking(True)
                viewport.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def _tema_gelap_aktif(self):
        win = self.window()
        if win and hasattr(win, "current_theme"):
            return win.current_theme == "dark"
        return self.settings.value("theme", "light") == "dark"

    @staticmethod
    def _buat_resi_styles(is_dark):
        return konversi_style_font_ke_point(get_resi_styles(is_dark))

    def _pasang_stylesheet_nama(self, nama_widgets, styles):
        for nama in nama_widgets:
            widget = getattr(self, nama, None)
            qss = styles.get(nama)
            if (
                widget is not None
                and qss is not None
                and not is_input_form(widget)
                and widget.styleSheet() != qss
            ):
                widget.setStyleSheet(qss)


    def _rentang_histori_aktif(self):
        mode = self.cb_periode_histori.currentData()
        anchor = QDate.currentDate()
        if mode == "week":
            mulai = anchor.addDays(-6)
            return mulai, anchor
        if mode == "month":
            mulai = QDate(anchor.year(), anchor.month(), 1)
            return mulai, mulai.addMonths(1).addDays(-1)
        if mode == "year":
            mulai = QDate(anchor.year(), 1, 1)
            return mulai, QDate(anchor.year(), 12, 31)
        return anchor, anchor

    def _ubah_periode_histori(self, _index=None):
        self._read_generation["history"] += 1
        self._read_pending["history"] = None
        self._mulai_loading_histori()
        self._timer_histori.start()

    def _terapkan_tema_histori_statis(self):
        self.cb_periode_histori.setFont(
            get_resi_history_filter_font(self.cb_periode_histori.font())
        )
        atur_tinggi_input(self.date_input, tinggi=32)
        atur_tinggi_input(self.cb_periode_histori, tinggi=32)
        atur_tinggi_input(self.txt_search)

    def _terapkan_tema_input(self, styles):
        comboboxes = (self.cb_provinsi, self.cb_pajak, self.cb_payment)

        atur_tinggi_input(
            (
                self.txt_pengirim,
                self.txt_hp_pengirim,
                self.txt_alamat_pengirim,
                self.txt_kota_pengirim,
                self.txt_penerima,
                self.txt_hp_penerima,
                self.txt_alamat_penerima,
                self.txt_kota_penerima,
                self.txt_ongkir_kg,
                self.txt_ongkir_m3,
                *comboboxes,
            ),
            tinggi=32,
        )
        atur_tinggi_input(
            self.txt_total_ongkir,
            tinggi=40,
        )

    def _pulihkan_ukuran_tabel_resi(self):
        self.table_items.verticalHeader().setDefaultSectionSize(
            skalakan_px(32)
        )
        header = self.table_items.horizontalHeader()
        status_signal = header.blockSignals(True)
        try:
            saved_state = self.settings.value("ukuran_tabel_resi")
            current_scale = dapatkan_ui_scale()
            if saved_state:
                header.restoreState(saved_state)
                try:
                    saved_scale = float(
                        self.settings.value("ukuran_tabel_resi_scale", 1.0)
                    )
                except (TypeError, ValueError, OverflowError):
                    saved_scale = 1.0
                saved_scale = max(0.01, saved_scale)
                ratio = current_scale / saved_scale
                for kolom in range(self.table_items.columnCount()):
                    lebar = max(20, round(self.table_items.columnWidth(kolom) * ratio))
                    self.table_items.setColumnWidth(kolom, lebar)
            else:
                for kolom, lebar in {
                    0: 42,
                    1: 400,
                    2: 100,
                    3: 100,
                    4: 100,
                }.items():
                    self.table_items.setColumnWidth(
                        kolom,
                        skalakan_px(lebar),
                    )
        except Exception:
            logger.exception("Gagal memulihkan ukuran kolom tabel resi")
        finally:
            header.blockSignals(status_signal)

    def _perbarui_style_tombol_clear(self, is_dark):
        style = konversi_font_qss_ke_point(get_btn_clear_container_style(is_dark))
        for btn in getattr(self, "_tombol_clear_list", ()):
            btn.setStyleSheet(style)

    def _bangun_kartu_rekening(self, daftar_rekening, layout_target, style_card):
        for rek in daftar_rekening:
            if not rek:
                continue
            parts = [p.strip() for p in rek.split(",")]
            card = QWidget()
            card.setStyleSheet(style_card)
            l_card = QVBoxLayout(card)
            l_card.setContentsMargins(10, 8, 10, 8)
            l_card.setSpacing(2)

            if len(parts) >= 3:
                lbl_top = QLabel(f"{parts[0]}")
                lbl_bottom = QLabel(f"{parts[1]}<br>a.n. {parts[2]}")
            elif len(parts) == 2:
                lbl_top = QLabel(f"<b>{parts[0]}</b>")
                lbl_bottom = QLabel(f"a.n. {parts[1]}")
            else:
                lbl_top = QLabel(f"<b>{rek}</b>")
                lbl_bottom = QLabel("")

            lbl_top.setObjectName("rek_lbl_top")
            lbl_bottom.setObjectName("rek_lbl_bottom")
            self.rek_cards_labels.extend([lbl_top, lbl_bottom])
            l_card.addWidget(lbl_top)
            l_card.addWidget(lbl_bottom)
            layout_target.addWidget(card)

    def _terapkan_style_rekening(self, is_dark):
        rekening_styles = konversi_style_font_ke_point(
            get_resi_rekening_styles(is_dark)
        )

        updates_sebelumnya = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            for lbl in self.rek_cards_labels:
                if lbl.objectName() == "rek_lbl_top":
                    lbl.setStyleSheet(rekening_styles["label_top"])
                elif lbl.objectName() == "rek_lbl_bottom":
                    lbl.setStyleSheet(rekening_styles["label_bottom"])

            parent_cards_unik = set(
                (lbl.parentWidget() for lbl in self.rek_cards_labels if lbl.parentWidget()),
            )

            for card in parent_cards_unik:
                card.setStyleSheet(rekening_styles["card"])
        finally:
            self.setUpdatesEnabled(updates_sebelumnya)
            if updates_sebelumnya:
                self.update()

    def setup_uppercase_hooks(self):
        self.upper_validator = UppercaseValidator(self)
        for widget in (
            self.txt_pengirim,
            self.txt_alamat_pengirim,
            self.txt_kota_pengirim,
            self.txt_penerima,
            self.txt_alamat_penerima,
            self.txt_kota_penerima,
            self.txt_search,
        ):
            widget.setValidator(self.upper_validator)

    def _pastikan_autocomplete(self):
        if not hasattr(self, "model_autocomplete_pengirim"):
            self.model_autocomplete_pengirim = QStringListModel(self)
            self.model_autocomplete_penerima = QStringListModel(self)

            self.comp_pengirim = self._buat_completer(
                self.model_autocomplete_pengirim,
                self.txt_pengirim,
                self.pilih_autocomplete_pengirim,
            )
            self.comp_penerima = self._buat_completer(
                self.model_autocomplete_penerima,
                self.txt_penerima,
                self.pilih_autocomplete_penerima,
            )

            self._hubungkan_autocomplete_once(
                self.txt_pengirim,
                "comp_pengirim",
                lambda: self.eksekusi_autofill_pengirim(self.txt_pengirim.text()),
            )
            self._hubungkan_autocomplete_once(
                self.txt_penerima,
                "comp_penerima",
                lambda: self.eksekusi_autofill_penerima(self.txt_penerima.text()),
            )

        # Autocomplete kota sengaja terpisah dari autocomplete penerima.
        # Memilih kota hanya mengisi txt_kota_penerima.
        if not hasattr(self, "model_autocomplete_kota_tujuan"):
            self.model_autocomplete_kota_tujuan = QStringListModel(self)
            self.comp_kota_tujuan = self._buat_completer(
                self.model_autocomplete_kota_tujuan,
                self.txt_kota_penerima,
                self.pilih_autocomplete_kota_tujuan,
            )
            # MatchContains juga mendukung alias yang didefinisikan di JSON.
            self.comp_kota_tujuan.setFilterMode(Qt.MatchFlag.MatchContains)

            self.txt_kota_penerima.textEdited.connect(
                self._tampilkan_saran_kota_tujuan
            )

    def setup_autocomplete(self):
        self.kode_cabang = self._kode_cabang_aktif()
        self._pastikan_autocomplete()
        if getattr(self, "_autocomplete_cabang", None) != self.kode_cabang:
            self.model_autocomplete_pengirim.setStringList([])
            self.model_autocomplete_penerima.setStringList([])
            self._autocomplete_cabang = self.kode_cabang
        for widget in (
            self.txt_hp_pengirim, self.txt_alamat_pengirim, self.txt_kota_pengirim,
            self.txt_hp_penerima, self.txt_alamat_penerima,
        ):
            widget.setCompleter(None)
        self.txt_kota_penerima.setCompleter(self.comp_kota_tujuan)
        self._perbarui_autocomplete_kota_tujuan()
        self._request_read("autocomplete", "ambil_data_autocomplete", (self.kode_cabang,))

    @staticmethod
    def _normalisasi_autocomplete(data):
        return sorted({
            str(item).strip().upper() for item in (data or [])
            if item is not None and str(item).strip()
        })

    @staticmethod
    def _buat_completer(model, lineedit, callback):
        completer = QCompleter(model, lineedit)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchStartsWith)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setMaxVisibleItems(12)
        completer.activated[str].connect(callback)
        lineedit.setCompleter(completer)
        return completer

    def _hubungkan_autocomplete_once(self, lineedit, nama_completer, autofill):
        if lineedit.property("_autocomplete_connected") == "true":
            return
        lineedit.textEdited.connect(
            lambda text: getattr(self, nama_completer, None).complete()
            if getattr(self, nama_completer, None) and str(text).strip()
            else None
        )
        lineedit.editingFinished.connect(autofill)
        lineedit.setProperty("_autocomplete_connected", "true")

    def _pilih_autocomplete(self, nilai, lineedit, callback):
        nilai = str(nilai or "").strip().upper()
        if not nilai:
            return
        lineedit.setText(nilai)
        QTimer.singleShot(0, lambda: callback(nilai))

    def pilih_autocomplete_pengirim(self, nama_pengirim):
        self._pilih_autocomplete(
            nama_pengirim, self.txt_pengirim, self.eksekusi_autofill_pengirim
        )

    def pilih_autocomplete_penerima(self, nama_penerima):
        self._pilih_autocomplete(
            nama_penerima, self.txt_penerima, self.eksekusi_autofill_penerima
        )

    def _bersihkan_detail_autofill_pengirim(self):
        """Hapus detail kontak lama saat nama pengirim tidak memiliki master."""
        self.txt_hp_pengirim.clear()
        self.txt_alamat_pengirim.clear()
        self.txt_kota_pengirim.clear()

    def _bersihkan_detail_autofill_penerima(self):
        """Hapus detail kontak lama saat nama penerima tidak memiliki master."""
        self.txt_hp_penerima.clear()
        self.txt_alamat_penerima.clear()
        self.txt_kota_penerima.clear()
        if hasattr(self, "cb_provinsi"):
            self._atur_wilayah_default()

    def eksekusi_autofill_penerima(self, nama_penerima):
        nama_penerima = str(nama_penerima or "").strip().upper()
        self.kode_cabang = self._kode_cabang_aktif()

        if not nama_penerima:
            self._bersihkan_detail_autofill_penerima()
            return

        try:
            detail = db_service.ambil_detail_penerima(nama_penerima, self.kode_cabang)
            if not detail:
                self._bersihkan_detail_autofill_penerima()
                return

            hp_master, alamat_master, kota_master, provinsi_master = detail
            self.txt_hp_penerima.setText(str(hp_master) if hp_master else "")
            kota_master_clean = str(kota_master or "").strip().upper()
            if kota_master_clean.startswith("-"):
                kota_master_clean = kota_master_clean[1:].strip()
            self.txt_kota_penerima.setText(kota_master_clean)
            self.txt_alamat_penerima.setText(
                str(alamat_master).strip().upper() if alamat_master else "",
            )

            if hasattr(self, "cb_provinsi"):
                provinsi_clean = str(provinsi_master or "").strip().upper()
                # Jika master penerima belum memiliki wilayah atau nilainya
                # legacy/invalid, gunakan item pertama dari konfigurasi resmi.
                # Jangan menambahkan kota sebagai opsi wilayah.
                self._pilih_wilayah_resi(provinsi_clean)

        except Exception:
            # Jangan kosongkan input pengguna ketika query master gagal; kegagalan
            # membaca database tidak sama dengan nama yang tidak ditemukan.
            logger.exception("Gagal menjalankan autofill penerima")


    def _sinkronkan_font_item_histori_resi(self, is_dark):
        font_tanggal, warna_abu = get_resi_history_date_appearance(is_dark)
        for parent_index in range(self.list_histori.topLevelItemCount()):
            parent = self.list_histori.topLevelItem(parent_index)
            if parent is None:
                continue
            for child_index in range(parent.childCount()):
                child = parent.child(child_index)
                child.setFont(0, font_tanggal)
                child.setForeground(0, QBrush(warna_abu))

    def _terapkan_style_histori_resi(self, is_dark):
        styles = konversi_style_font_ke_point(get_resi_styles(is_dark))
        self.list_histori.setStyleSheet(styles["list_histori"])
        self.list_histori.setFont(
            get_resi_history_list_font(self.list_histori.font())
        )
        self._sinkronkan_font_item_histori_resi(is_dark)

    @staticmethod
    def _tanggal_histori_dari_row(row):
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            return ""
        kandidat = str(row[2] or "").strip()
        if not kandidat or ("/" not in kandidat and "-" not in kandidat):
            return ""
        return format_tanggal_ke_ui(kandidat)

    def _request_read(self, kind, operation, args):
        self._read_generation[kind] += 1
        kode_cabang = str(self._kode_cabang_aktif() or "").strip().upper()
        self._read_pending[kind] = (
            self._read_generation[kind], operation, args, kode_cabang
        )
        if self._read_workers[kind] is None:
            self._start_read(kind)

    def _start_read(self, kind):
        request = self._read_pending[kind]
        if request is None:
            return
        self._read_pending[kind] = None
        generation, operation, args, kode_cabang = request
        worker = ResiReadWorker(
            kind, generation, operation, args, kode_cabang
        )
        self._read_workers[kind] = worker
        self._read_worker_generations[kind] = generation
        worker.result_ready.connect(self._hasil_read, Qt.ConnectionType.QueuedConnection)
        worker.error_occurred.connect(self._error_read, Qt.ConnectionType.QueuedConnection)
        # Bawa token melalui closure; slot tidak perlu membaca worker/sender.
        worker.finished.connect(
            lambda k=kind, g=generation: self._selesai_read(k, g),
            Qt.ConnectionType.QueuedConnection,
        )
        worker.start()

    def _read_masih_aktif(self, kind, generation, kode_cabang):
        if kind not in self._read_generation:
            return False
        kode_cabang_aktif = self._kode_cabang_aktif()
        return (
            generation == self._read_generation[kind]
            and str(kode_cabang or "").strip().upper()
            == str(kode_cabang_aktif or "").strip().upper()
        )

    @Slot(str, int, str, object)
    @db_service.profile_performance("Resi.apply_read_result", threshold=0.025)
    def _hasil_read(self, kind, generation, kode_cabang, result):
        if not self._read_masih_aktif(kind, generation, kode_cabang):
            return
        try:
            if kind == "autocomplete":
                pengirim, penerima = result
                pengirim = self._normalisasi_autocomplete(pengirim)
                penerima = self._normalisasi_autocomplete(penerima)
                # Hindari reset model/popup bila daftar tidak berubah.
                for model, values in (
                    (self.model_autocomplete_pengirim, pengirim),
                    (self.model_autocomplete_penerima, penerima),
                ):
                    if model.stringList() != values:
                        model.setStringList(values)
            elif kind == "number_preview":
                # Preview boleh berubah selama pengguna mengisi form. Jangan
                # pernah menimpa nomor aktual saat mode edit atau proses Simpan.
                if not self._mode_edit and not self._sedang_simpan:
                    nomor = str(result or "").strip().upper()
                    if nomor:
                        self.txt_resi_display.setText(nomor)
            else:
                self._isi_tree_histori(result or [])
        except Exception as error:
            self._gagal_read(kind, str(error))

    @Slot(str, int, str, str)
    def _error_read(self, kind, generation, kode_cabang, error):
        if self._read_masih_aktif(kind, generation, kode_cabang):
            self._gagal_read(kind, error)

    @Slot(str, int)
    def _selesai_read(self, kind, generation):
        # Jangan panggil isRunning() atau metode Qt lainnya di sini: wrapper
        # worker mungkin sudah tidak memiliki objek C++ yang valid.
        if kind not in self._read_workers:
            return
        if self._read_worker_generations.get(kind) != generation:
            return
        self._read_workers[kind] = None
        self._read_worker_generations[kind] = None
        self._start_read(kind)

    def _gagal_read(self, kind, error):
        logger.error("Gagal membaca %s resi: %s", kind, error)
        if kind == "number_preview":
            if not self._mode_edit and not self._sedang_simpan:
                self.txt_resi_display.setText("—")
            return
        if kind != "history":
            return
        self._timer_render_histori.stop()
        self._history_render_state = None
        self.list_histori.clear()
        self.list_histori.addTopLevelItem(
            QTreeWidgetItem(["Histori gagal dimuat. Coba lagi.", ""])
        )
        set_tooltip(
            self.list_histori,
            "Ubah kata pencarian atau periode untuk mencoba memuat ulang.",
        )
        self.lbl_histori_title.setText("Histori Resi · Gagal")
        self._history_display_key = None
        self._history_loading = False
        self.list_histori.setEnabled(getattr(self, "_history_was_enabled", True))

    def _mulai_loading_histori(self):
        if not self._history_loading:
            self._history_was_enabled = self.list_histori.isEnabled()
        self._history_loading = True
        self.lbl_histori_title.setText("Histori Resi · Memuat…")
        self.list_histori.setEnabled(False)
        self._timer_render_histori.stop()
        self._history_render_state = None

    def _jadwalkan_pencarian_histori(self, _text=None):
        # Saat keyword aktif, pencarian otomatis mencakup seluruh tahun kalender
        # berjalan; filter periode dinonaktifkan agar cakupannya tidak membingungkan.
        keyword_aktif = bool(self.txt_search.text().strip())
        self.cb_periode_histori.setEnabled(not keyword_aktif)
        if keyword_aktif:
            tahun = QDate.currentDate().year()
            set_tooltip(
                self.cb_periode_histori,
                f"Pencarian aktif mencakup 1 Januari–31 Desember {tahun}. "
                "Filter periode diabaikan sementara.",
            )
        else:
            set_tooltip(
                self.cb_periode_histori,
                "Pilih cakupan periode histori",
            )

        # Batalkan penerapan hasil lama segera, tanpa menunggu debounce selesai.
        self._read_generation["history"] += 1
        self._read_pending["history"] = None
        self._mulai_loading_histori()
        self._timer_histori.start()

    @db_service.profile_performance("Resi.search_filter", threshold=0.025)
    def filter_data_resi(self):
        self.load_data_resi()

    def _state_histori(self):
        current = self.list_histori.currentItem()
        return {
            "selected": {self._ambil_no_resi_dari_item(item) for item in self.list_histori.selectedItems()},
            "current": self._ambil_no_resi_dari_item(current),
            "expanded": {
                self.list_histori.topLevelItem(i).text(0): self.list_histori.topLevelItem(i).isExpanded()
                for i in range(self.list_histori.topLevelItemCount())
            },
            "scroll": self.list_histori.verticalScrollBar().value(),
        }

    def _isi_tree_histori(self, rows, parent_default="Hasil Pencarian"):
        font_tanggal, warna = get_resi_history_date_appearance(
            self._tema_gelap_aktif()
        )
        request_key = getattr(self, "_history_request_key", None)
        view = (
            self._state_histori()
            if request_key == self._history_display_key
            else None
        )
        self._history_render_state = {
            "generation": self._read_generation["history"],
            "rows": iter(rows), "parents": {}, "date_cache": {},
            "font": font_tanggal, "brush": QBrush(warna),
            "parent_default": parent_default,
            "request_key": request_key,
            "collapsed_by_default": self.cb_periode_histori.currentData() == "year",
            "view": view,
            # Simpan referensi hanya untuk item terpilih/current. Ini menghindari
            # pemindaian ulang seluruh histori ketika memulihkan posisi pilihan.
            "restore_items": {},
        }
        self._timer_render_histori.start(0)

    def _buat_item_histori(self, raw_row, state):
        row = tuple(raw_row or ())
        no_resi = str(row[0] or "").strip() if row else ""
        item_key = str(row[3] or "").strip() if len(row) > 3 else ""
        is_offline_draft = item_key.upper().startswith("DRAFT-OFFLINE-")
        if not no_resi and not is_offline_draft:
            return
        detail = str(row[1] or "").strip() if len(row) > 1 else ""
        display_no_resi = (
            f"⏳ {no_resi}" if no_resi else "⏳ Menunggu nomor"
        ) if is_offline_draft else no_resi
        identity_key = item_key if is_offline_draft else no_resi
        raw_date = str(row[2] or "") if len(row) > 2 else ""
        cached = state["date_cache"].get(raw_date)
        if cached is None:
            tanggal = self._tanggal_histori_dari_row(row)
            date_parts = tanggal.replace("-", "/").split("/")
            title = state["parent_default"]
            if len(date_parts) == 3:
                try:
                    bulan = self.NAMA_BULAN.get(int(date_parts[1]), "")
                except (TypeError, ValueError):
                    bulan = ""
                if bulan:
                    title = f"{bulan} {date_parts[2]}"
            cached = (tanggal, title)
            state["date_cache"][raw_date] = cached
        tanggal, title = cached
        parent = state["parents"].get(title)
        if parent is None:
            # Bangun tree terlepas dari view, lalu pasang sekaligus setelah selesai.
            parent = QTreeWidgetItem([title, ""])
            state["parents"][title] = parent
        child = QTreeWidgetItem(parent, [tanggal, f"{display_no_resi} | {detail}" if detail else display_no_resi])
        child.setFont(0, state["font"])
        child.setForeground(0, state["brush"])
        child.setData(0, Qt.ItemDataRole.UserRole, identity_key)
        if is_offline_draft:
            set_tooltip(
                child,
                "Nomor ini masih perkiraan lokal dan belum diterbitkan server. "
                "Nomor resmi dapat berubah setelah sinkronisasi.",
                column=1,
            )

        # Referensi item yang perlu dipulihkan dicatat saat item dibuat, bukan
        # dicari dengan menelusuri semua child setelah tree dipasang.
        view = state.get("view")
        if view and (
            identity_key in view["selected"] or identity_key == view["current"]
        ):
            state["restore_items"].setdefault(identity_key, []).append(child)

    @db_service.profile_performance("Resi.render_history_batch", threshold=0.025)
    def _render_histori_batch(self):
        state = self._history_render_state
        if state is None or state["generation"] != self._read_generation["history"]:
            return
        try:
            started = perf_counter()
            for _ in range(self.HISTORY_BATCH_SIZE):
                try:
                    row = next(state["rows"])
                except StopIteration:
                    self._pasang_histori_selesai(state)
                    return
                self._buat_item_histori(row, state)
                if perf_counter() - started >= self.HISTORY_TIME_BUDGET:
                    break
            self._timer_render_histori.start(0)
        except Exception as error:
            self._gagal_read("history", str(error))

    def _pasang_histori_selesai(self, state):
        tree = self.list_histori
        updates = tree.updatesEnabled()
        blocked = tree.blockSignals(True)
        tree.setUpdatesEnabled(False)
        try:
            tree.clear()
            parents = list(state["parents"].values())
            tree.addTopLevelItems(parents)
            total_resi = sum(parent.childCount() for parent in parents)
            if total_resi == 0:
                keyword_aktif = bool(self.txt_search.text().strip())
                pesan_kosong = (
                    "Tidak ditemukan resi yang sesuai dengan pencarian."
                    if keyword_aktif
                    else "Tidak ada resi pada periode terpilih."
                )
                tree.addTopLevelItem(QTreeWidgetItem([pesan_kosong, ""]))
            # Jangan tampilkan tooltip pada daftar saat hasil histori kosong.
            clear_tooltip(tree)
            # Draft offline dihitung sebagai item histori biasa; statusnya cukup
            # ditandai ikon pasir di depan nomor, tanpa label tambahan pada judul.
            self.lbl_histori_title.setText(f"Histori Resi ({total_resi})")
            view = state["view"]
            if view:
                restore_items = state.get("restore_items", {})
                current_items = restore_items.get(view["current"], ())
                current_item = current_items[-1] if current_items else None
                if current_item is not None:
                    tree.setCurrentItem(current_item)

                # Pulihkan status pilihan hanya pada item yang sebelumnya
                # terpilih/current, tanpa iterasi atas seluruh histori.
                for no_resi, items in restore_items.items():
                    selected = no_resi in view["selected"]
                    for child in items:
                        child.setSelected(selected)

            for title, parent in state["parents"].items():
                # setCurrentItem dapat membuka parent; pulihkan collapse terakhir.
                if view:
                    parent.setExpanded(view["expanded"].get(title, True))
                else:
                    parent.setExpanded(state.get("collapsed_by_default", False) is False)
            tree.doItemsLayout()
            tree.verticalScrollBar().setValue(view["scroll"] if view else 0)
            self._history_display_key = state["request_key"]
        finally:
            tree.blockSignals(blocked)
            tree.setUpdatesEnabled(updates)
            self._history_render_state = None
            self._history_loading = False
            tree.setEnabled(getattr(self, "_history_was_enabled", True))

    def _transaksi_kena_ppn(self):
        return self.cb_pajak.currentText().strip().upper().startswith("PAJAK")

    def _total_setelah_ppn(self, subtotal):
        subtotal_decimal = Decimal(str(subtotal or 0))
        pengali = Decimal("1.011") if self._transaksi_kena_ppn() else Decimal("1")
        return int(
            (subtotal_decimal * pengali).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
        )

    def _set_total_ongkir_programatis(self, nilai):
        self._sedang_set_total_ongkir = True
        try:
            with blokir_signal_sementara(self.txt_total_ongkir):
                if nilai is None or int(nilai) <= 0:
                    self.txt_total_ongkir.clear()
                else:
                    self.txt_total_ongkir.setText(format_ke_rupiah(int(nilai)))
        finally:
            self._sedang_set_total_ongkir = False

    def _catat_subtotal_ongkir_manual(self, teks):
        if self._sedang_set_total_ongkir:
            return

        if not str(teks or "").strip():
            self._mode_total_ongkir = None
            self._subtotal_manual_ongkir = 0
            return

        self._mode_total_ongkir = "manual"
        self._subtotal_manual_ongkir = max(0, rupiah_to_int(teks))

    def _terapkan_ppn_ke_total_manual(self):
        if self._mode_total_ongkir != "manual":
            return

        total_akhir = self._total_setelah_ppn(
            self._subtotal_manual_ongkir
        )
        self._set_total_ongkir_programatis(total_akhir)

    def _perbarui_total_saat_jenis_transaksi_berubah(self, _teks=None):
        if self._mode_total_ongkir == "manual":
            self._terapkan_ppn_ke_total_manual()
        else:
            self.kalkulator_finansial_otomatis()

    def _reset_status_kalkulator_ongkir(self):
        self._mode_total_ongkir = None
        self._subtotal_manual_ongkir = 0
        self._subtotal_auto_ongkir = None
        self._sedang_set_total_ongkir = False

    def kalkulator_finansial_otomatis(self):
        try:
            total_berat_kargo = Decimal("0")
            total_volume_kargo = Decimal("0")

            for row in range(self.table_items.rowCount()):
                w_b = self.table_items.cellWidget(row, self.KOL_BERAT)
                w_v = self.table_items.cellWidget(row, self.KOL_CBM)

                if w_b and w_b.text().strip() not in {"", "-"}:
                    total_berat_kargo += angka_indonesia_to_decimal(w_b.text())

                if w_v and w_v.text().strip() not in {"", "-"}:
                    total_volume_kargo += angka_indonesia_to_decimal(w_v.text())

            kg_rate = Decimal(rupiah_to_int(self.txt_ongkir_kg.text()))
            m3_rate = Decimal(rupiah_to_int(self.txt_ongkir_m3.text()))

            subtotal_ongkir = None
            if kg_rate > 0 and total_berat_kargo > 0:
                subtotal_ongkir = total_berat_kargo * kg_rate
            elif m3_rate > 0 and total_volume_kargo > 0:
                subtotal_ongkir = total_volume_kargo * m3_rate

            if subtotal_ongkir is not None:
                self._mode_total_ongkir = "auto"
                # Simpan dasar ongkir asli selama kalkulasi berlangsung.
                # Jangan merekonstruksinya dari total setelah PPN karena
                # pembulatan per Resi dapat menggeser subtotal Rp1.
                self._subtotal_auto_ongkir = subtotal_ongkir
                total_akhir = self._total_setelah_ppn(subtotal_ongkir)
                self._set_total_ongkir_programatis(total_akhir)
            elif self._mode_total_ongkir == "auto":
                self._mode_total_ongkir = None
                self._subtotal_auto_ongkir = None
                self._set_total_ongkir_programatis(None)

        except Exception:
            logger.exception("Gagal menghitung kalkulator finansial otomatis")

    def _cari_posisi_widget_barang(self, widget):
        index = getattr(widget, "_resi_barang_index", None)
        if index is not None and index.isValid():
            row, col = index.row(), index.column()
            if self.table_items.cellWidget(row, col) is widget:
                return row, col
        return None

    def _fokuskan_widget_input(self, widget):
        if widget is None:
            return

        posisi = self._cari_posisi_widget_barang(widget)
        if posisi is not None:
            row, kolom = posisi
            self.table_items.setCurrentCell(row, kolom)
            self.table_items.scrollToItem(
                self.table_items.item(row, self.KOL_NO)
            )

        widget.setFocus(Qt.FocusReason.TabFocusReason)
        if isinstance(widget, QLineEdit):
            widget.selectAll()

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(obj, event)

        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if obj is self.btn_generate_simpan:
                self.btn_generate_simpan.click()
                return True
            if obj is self.lbl_reset_form:
                self.lbl_reset_form.click()
                return True

        if key not in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            return super().eventFilter(obj, event)

        mundur = (
            key == Qt.Key.Key_Backtab
            or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        )
        if self._handle_tab_navigation(obj, mundur):
            return True
        return super().eventFilter(obj, event)

    def _handle_tab_navigation(self, obj, mundur):
        if obj is self.cb_provinsi and not mundur:
            if self.table_items.rowCount() > 0:
                return self._jadwalkan_fokus_input(
                    self.table_items.cellWidget(0, self.KOL_NAMA_BARANG)
                )
            return False

        if obj is self.cb_payment and not mundur:
            self._jadwalkan_fokus_widget(
                self.btn_generate_simpan,
                Qt.FocusReason.TabFocusReason,
            )
            return True

        if obj is self.btn_generate_simpan:
            target = self.cb_payment if mundur else self.lbl_reset_form
            reason = (
                Qt.FocusReason.BacktabFocusReason
                if mundur
                else Qt.FocusReason.TabFocusReason
            )
            self._jadwalkan_fokus_widget(target, reason)
            return True

        if obj is self.lbl_reset_form and mundur:
            self._jadwalkan_fokus_widget(
                self.btn_generate_simpan,
                Qt.FocusReason.BacktabFocusReason,
            )
            return True

        if obj is self.txt_ongkir_kg and mundur and self.table_items.rowCount() > 0:
            return self._jadwalkan_fokus_input(
                self.table_items.cellWidget(
                    self.table_items.rowCount() - 1,
                    self.KOL_CBM,
                )
            )

        posisi = self._cari_posisi_widget_barang(obj)
        if posisi is None:
            return False
        row, kolom = posisi
        target = self._target_tab_barang(row, kolom, mundur)
        return self._jadwalkan_fokus_input(target)

    def _target_tab_barang(self, row, kolom, mundur):
        kolom_input = self.KOLOM_INPUT_BARANG
        indeks = kolom_input.index(kolom)
        if mundur:
            if indeks > 0:
                return self.table_items.cellWidget(row, kolom_input[indeks - 1])
            if row > 0:
                return self.table_items.cellWidget(row - 1, self.KOL_CBM)
            return self.cb_provinsi

        if indeks < len(kolom_input) - 1:
            return self.table_items.cellWidget(row, kolom_input[indeks + 1])
        if row < self.table_items.rowCount() - 1:
            return self.table_items.cellWidget(row + 1, self.KOL_NAMA_BARANG)
        return self.txt_ongkir_kg

    def _jadwalkan_fokus_input(self, target):
        if target is None:
            return False
        QTimer.singleShot(0, lambda w=target: self._fokuskan_widget_input(w))
        return True

    @staticmethod
    def _jadwalkan_fokus_widget(target, reason):
        QTimer.singleShot(0, lambda w=target, r=reason: w.setFocus(r))

    def tambah_baris_barang(self, *, fokus=False):
        row = self.table_items.rowCount()
        self.table_items.insertRow(row)
        self.table_items.setItem(
            row,
            self.KOL_NO,
            buat_tabel_item(
                row + 1,
                editable=False,
                alignment=Qt.AlignmentFlag.AlignCenter,
            ),
        )

        widgets = (
            self._buat_input_barang("NAMA / JENIS BARANG...", "nama"),
            self._buat_input_barang("-", "koli"),
            self._buat_input_barang("-", "desimal"),
            self._buat_input_barang("-", "desimal"),
        )
        for kolom, widget in zip(self.KOLOM_INPUT_BARANG, widgets):
            self.table_items.setCellWidget(row, kolom, widget)
            widget._resi_barang_index = QPersistentModelIndex(
                self.table_items.model().index(row, kolom)
            )
        if fokus:
            self._jadwalkan_fokus_input(widgets[0])

    def _buat_input_barang(self, placeholder, jenis):
        widget = QLineEdit()
        widget.setPlaceholderText(placeholder)
        widget.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        if jenis == "nama":
            widget.setValidator(self.upper_validator)
        else:
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if jenis == "koli":
                widget.textChanged.connect(
                    lambda _text=None, w=widget: format_input_ribuan_gaya_indonesia(w)
                )
            else:
                widget.setValidator(get_decimal_validator(widget))
                widget.textChanged.connect(self.kalkulator_finansial_otomatis)

        atur_editor_sel(widget)
        # Simpan style dasar dari helper editor tabel. Styling input global
        # nantinya tidak boleh membuat baris pertama berbeda dari baris lain.
        widget._resi_detail_style_dasar = widget.styleSheet()
        if getattr(self, "table_items", None) is not None:
            widget.setFont(self.table_items.font())
        widget.installEventFilter(self)
        return widget

    def hapus_baris_terpilih(self):
        current_row = self.table_items.currentRow()
        if current_row >= 0:
            self.table_items.removeRow(current_row)
        else:
            row_count = self.table_items.rowCount()
            if row_count > 0:
                self.table_items.removeRow(row_count - 1)

        for row in range(self.table_items.rowCount()):
            self.table_items.item(row, self.KOL_NO).setText(str(row + 1))
        self.kalkulator_finansial_otomatis()

    def auto_save_ukuran_kolom(self, logicalIndex, oldSize, newSize):
        if oldSize != newSize:
            self._layout_pending.add("columns")
            self._timer_layout.start()

    def _jadwalkan_simpan_splitter(self, _pos, _index):
        self._layout_pending.add("splitter")
        self._timer_layout.start()

    def _simpan_layout_tertunda(self):
        self._timer_layout.stop()
        pending = self._layout_pending
        self._layout_pending = set()
        if "columns" in pending:
            self.settings.setValue("ukuran_tabel_resi", self.table_items.horizontalHeader().saveState())
            self.settings.setValue("ukuran_tabel_resi_scale", dapatkan_ui_scale())
        if "splitter" in pending:
            self.settings.setValue(self.SPLITTER_SETTINGS_KEY, self.splitter.saveState())

    def _pulihkan_splitter(self):
        with db_service.performance_timer(
            "Resi.splitter.read_saved_state", threshold=0.005
        ):
            saved = self.settings.value(self.SPLITTER_SETTINGS_KEY)

        if saved is not None:
            try:
                with db_service.performance_timer(
                    "Resi.splitter.restore_saved_state", threshold=0.005
                ):
                    restored = self.splitter.restoreState(saved)
                if not restored:
                    self.splitter.setSizes((856, 256))
            except (TypeError, ValueError):
                logger.warning("State splitter resi tidak valid; gunakan ukuran awal")

        # State Qt juga menyimpan perilaku handle; tegaskan kebijakan modul.
        with db_service.performance_timer(
            "Resi.splitter.apply_policy", threshold=0.005
        ):
            self.splitter.setChildrenCollapsible(False)
            self.splitter.setOpaqueResize(True)
            self.splitter.setHandleWidth(1)

    def hideEvent(self, event):
        if getattr(self, "_layout_pending", None):
            self._simpan_layout_tertunda()
        super().hideEvent(event)

    def eksekusi_autofill_pengirim(self, name_val):
        name_clean = str(name_val or "").strip().upper()
        self.kode_cabang = self._kode_cabang_aktif()

        if not name_clean:
            self._bersihkan_detail_autofill_pengirim()
            return

        try:
            row = db_service.ambil_detail_pengirim(name_clean, self.kode_cabang)
            if not row:
                self._bersihkan_detail_autofill_pengirim()
                return

            self.txt_hp_pengirim.setText(str(row[0]) if row[0] else "")
            self.txt_alamat_pengirim.setText(
                str(row[1]).strip().upper() if row[1] else "",
            )
            self.txt_kota_pengirim.setText(
                str(row[2]).strip().upper() if row[2] else "",
            )
        except Exception:
            # Jangan kosongkan input pengguna ketika query master gagal; kegagalan
            # membaca database tidak sama dengan nama yang tidak ditemukan.
            logger.exception("Gagal autofill pengirim")

    def otomatisasi_nomor_resi(self):
        if self._mode_edit and self._resi_sedang_diedit:
            # Batalkan preview yang mungkin sedang berjalan agar tidak menimpa
            # nomor Resi aktual ketika pengguna sedang mengedit transaksi lama.
            if hasattr(self, "_timer_preview_nomor_resi"):
                self._timer_preview_nomor_resi.stop()
            self._read_generation["number_preview"] += 1
            self._read_pending["number_preview"] = None
            jenis_pajak = "PAJAK" if self._transaksi_kena_ppn() else "NONPAJAK"
            no_resi_edit = db_service.sesuaikan_nomor_resi_dengan_pajak(
                self._resi_sedang_diedit, jenis_pajak
            )
            self.txt_resi_display.setText(no_resi_edit or self._resi_sedang_diedit)
            return

        # Tampilkan perkiraan nomor berikutnya dengan pembacaan read-only.
        # Alokasi resmi tetap dilakukan satu nomor secara atomik saat Simpan.
        if hasattr(self, "_read_generation"):
            self._read_generation["number_preview"] += 1
            self._read_pending["number_preview"] = None
        if hasattr(self, "_timer_preview_nomor_resi"):
            self._timer_preview_nomor_resi.start()

    def _request_preview_nomor_resi(self):
        if self._mode_edit or self._sedang_simpan:
            return
        try:
            konteks = self._buat_konteks_atomic_resi()
            kode_cabang = self._kode_cabang_aktif()
            self._request_read(
                "number_preview",
                "dapatkan_preview_nomor_resi",
                (kode_cabang, konteks.get("wilayah", ""), konteks.get("suffix", "")),
            )
        except Exception:
            logger.exception("Gagal menjadwalkan preview nomor Resi")

    def _peringatkan_validasi(self, pesan, widget=None):
        QMessageBox.warning(self, "Data Resi Belum Lengkap", pesan)
        if widget is not None:
            QTimer.singleShot(0, lambda w=widget: self._fokuskan_widget_input(w))
        return False

    def _validasi_form_sebelum_simpan(self):
        provinsi = str(self.cb_provinsi.currentText() or "").strip().upper()
        kota_tujuan = str(self.txt_kota_penerima.text() or "").strip()

        # Kota tujuan harus selalu berada di bawah wilayah yang dipilih.
        # Tanpa provinsi, format lama akan tersimpan sebagai "- KOTA" dan
        # tidak akan cocok dengan filter wilayah Buku Gudang.
        if provinsi not in self._daftar_wilayah_aktif():
            self._atur_wilayah_default()
            provinsi = str(self.cb_provinsi.currentText() or "").strip().upper()

        if provinsi not in self._daftar_wilayah_aktif():
            return self._peringatkan_validasi(
                "Wilayah tujuan tidak valid. Pilih wilayah dari daftar resmi.",
                self.cb_provinsi,
            )

        # Dengan default dari item pertama konfigurasi, kota tidak pernah
        # disimpan sebagai tujuan berawalan dash akibat combo yang kosong.

        return True

    def _cetak_setelah_database_tersimpan(self, ctx, *, perubahan=False):
        no_resi = str(ctx.get("payload", {}).get("no_resi") or "").strip()
        try:
            cetak_resi_ke_printer(self._buat_data_cetak_dari_context(ctx), self)
            return True
        except Exception as exc:
            logger.exception("Resi %s tersimpan tetapi gagal membuka preview/cetak", no_resi)
            jenis = "Perubahan resi" if perubahan else "Resi"
            QMessageBox.warning(
                self,
                "Tersimpan - Cetak Gagal",
                f"{jenis} {no_resi or ''} sudah berhasil disimpan ke database, "
                "tetapi preview/cetak gagal dibuka.\n\n"
                f"Detail: {exc}\n\n"
                "Data tidak perlu disimpan ulang. Gunakan Histori Resi untuk mencetak kembali.",
            )
            return False

    def simpan_ke_database(self):
        # Preview/cetak dapat membuka event loop modal. Tolak pemanggilan simpan
        # ulang sampai rangkaian simpan, cetak, dan reset form selesai.
        if self._sedang_simpan:
            return
        self._sedang_simpan = True
        self._transaksi_tersimpan = False
        enabled = self.btn_generate_simpan.isEnabled()
        self.btn_generate_simpan.setEnabled(False)
        try:
            self._terapkan_ppn_ke_total_manual()
            if not self._validasi_form_sebelum_simpan():
                return
            if self._mode_edit and self._resi_sedang_diedit:
                self._simpan_perubahan_resi()
                return
            tanggal_transaksi = QDate.currentDate()
            self.set_tanggal_resi(tanggal_transaksi)
            if hasattr(self, "_timer_preview_nomor_resi"):
                self._timer_preview_nomor_resi.stop()
            self._read_generation["number_preview"] += 1
            self._read_pending["number_preview"] = None
            ctx = self._siapkan_transaksi_form(
                self.txt_resi_display.text(), format_tanggal_ke_db(tanggal_transaksi)
            )
            try:
                sukses, pesan_error, no_resi_final, status_simpan = db_service.simpan_transaksi_resi(
                    ctx["payload"], return_final_number=True, return_status=True
                )
            except Exception as exc:
                logger.exception("Gagal menyimpan resi %s", self.txt_resi_display.text())
                QMessageBox.critical(self, "Error Database", f"Gagal menyimpan resi: {exc}")
                return
            if not sukses:
                self._tampilkan_error_simpan(pesan_error)
                return
            self._transaksi_tersimpan = True
            if status_simpan == "PENDING_OFFLINE":
                # Draft sudah disimpan persisten di antrean lokal. Belum ada
                # nomor resmi, jadi jangan cetak dokumen yang tampak terbit.
                # Tidak tampilkan modal khusus. Gunakan notifikasi singkat yang sama
                # seperti penyimpanan normal; status antrean terlihat dari ikon pasir
                # pada nomor di Histori Resi.
                self._selesaikan_simpan_sukses()
                return

            no_resi_final = str(no_resi_final or "").strip().upper()
            if not no_resi_final:
                raise RuntimeError(
                    "Database melaporkan penyimpanan berhasil, tetapi nomor Resi final tidak dikembalikan. "
                    "Gunakan Histori Resi untuk memeriksa data; jangan simpan ulang."
                )
            # Nomor yang dicetak harus persis nomor yang dialokasikan dan disimpan
            # di dalam transaksi SQLite, bukan hasil peek yang bisa kedaluwarsa.
            ctx["payload"]["no_resi"] = no_resi_final
            self.txt_resi_display.setText(no_resi_final)
            self._cetak_setelah_database_tersimpan(ctx)
            self._selesaikan_simpan_sukses()
        except (ValueError, TypeError, ArithmeticError) as exc:
            logger.exception("Data form resi tidak valid")
            self._laporkan_error_proses_simpan(exc, validasi=True)
        except Exception as exc:
            logger.exception("Gagal memproses form resi")
            self._laporkan_error_proses_simpan(exc)
        finally:
            self._sedang_simpan = False
            self.btn_generate_simpan.setEnabled(enabled)
            if self._transaksi_tersimpan and not self._mode_edit:
                # clear_form() dipanggil sebelum flag Simpan dilepas. Jadwalkan
                # ulang preview setelah transaksi benar-benar selesai agar timer
                # tidak berhenti pada pemeriksaan _sedang_simpan.
                QTimer.singleShot(0, self.otomatisasi_nomor_resi)

    def _laporkan_error_proses_simpan(self, error, *, validasi=False):
        if self._transaksi_tersimpan:
            QMessageBox.warning(
                self, "Tersimpan - Pembaruan Tampilan Gagal",
                "Data sudah tersimpan ke database. Jangan simpan ulang. "
                "Muat ulang Histori Resi untuk memeriksa atau mencetaknya.\n\n"
                f"Detail: {error}",
            )
        elif validasi:
            QMessageBox.warning(self, "Periksa Isian", str(error))
        else:
            QMessageBox.critical(self, "Form Resi", f"Proses resi belum selesai:\n{error}")

    def _ambil_ringkasan_barang(self):
        nama_barang = []
        rincian = []
        total_koli, total_berat, total_cbm = 0, 0.0, 0.0

        for row in range(self.table_items.rowCount()):
            widgets = [
                self.table_items.cellWidget(row, kolom)
                for kolom in self.KOLOM_INPUT_BARANG
            ]
            w_nama, w_qty, w_berat, w_cbm = widgets

            nama = w_nama.text().strip() if w_nama else ""
            qty_raw = w_qty.text().strip() if w_qty else ""
            berat_raw = w_berat.text().strip() if w_berat else ""
            cbm_raw = w_cbm.text().strip() if w_cbm else ""

            ada_input = bool(nama) or any(
                nilai not in {"", "-"}
                for nilai in (qty_raw, berat_raw, cbm_raw)
            )
            if not ada_input:
                continue

            koli = max(0, rupiah_to_int(qty_raw))
            berat = max(0.0, float(angka_indonesia_to_decimal(berat_raw or "0")))
            cbm = max(0.0, float(angka_indonesia_to_decimal(cbm_raw or "0")))

            total_koli += koli
            total_berat += berat
            total_cbm += cbm
            if nama:
                nama_barang.append(nama)

            rincian.append({
                "nama": nama,
                "qty": str(koli) if koli > 0 else "",
                "berat": str(berat) if berat > 0 else "",
                "cbm": str(cbm) if cbm > 0 else "",
            })

        return {
            "nama_barang": nama_barang,
            "rincian": rincian,
            "koli": total_koli,
            "berat": total_berat,
            "cbm": total_cbm,
        }

    def _siapkan_transaksi_form(self, no_resi, tanggal):
        kode_cabang = self._kode_cabang_aktif()
        provinsi = str(self.cb_provinsi.currentText() or "").strip().upper()
        if provinsi not in self._daftar_wilayah_aktif():
            self._atur_wilayah_default()
            provinsi = str(self.cb_provinsi.currentText() or "").strip().upper()
        kota_tujuan = self.txt_kota_penerima.text().strip()
        tujuan = f"{provinsi} - {kota_tujuan}" if kota_tujuan else provinsi
        kota_asal = self.txt_kota_pengirim.text().strip().upper()
        ringkasan = self._ambil_ringkasan_barang()
        total_ongkir = rupiah_to_int(self.txt_total_ongkir.text())
        ongkir_kg = str(rupiah_to_int(self.txt_ongkir_kg.text()))
        ongkir_m3 = str(rupiah_to_int(self.txt_ongkir_m3.text()))
        payload = self._buat_payload_transaksi(
            no_resi, kode_cabang, tanggal, provinsi, kota_tujuan, tujuan, kota_asal,
            ringkasan, total_ongkir, ongkir_kg, ongkir_m3,
        )
        return {
            "payload": payload,
            "ringkasan": ringkasan,
            "kota_tujuan": kota_tujuan,
            "total_ongkir": total_ongkir,
            "ongkir_kg": ongkir_kg,
            "ongkir_m3": ongkir_m3,
        }

    def _buat_data_cetak_dari_context(self, ctx):
        data_cetak = self._buat_data_cetak(
            ctx["payload"]["no_resi"],
            ctx["kota_tujuan"],
            ctx["ringkasan"],
            ctx["total_ongkir"],
            ctx["ongkir_kg"],
            ctx["ongkir_m3"],
        )
        data_cetak["tanggal"] = format_tanggal_ke_ui(
            ctx["payload"].get("tanggal_masuk")
        )
        data_cetak.update(
            db_service.ambil_identitas_pembuat_resi(ctx["payload"]["no_resi"])
        )
        return data_cetak

    def _subtotal_ongkir_untuk_simpan(self, total_ongkir):
        """Kembalikan subtotal jika ongkir diisi; None berarti nominal belum ditentukan."""
        total_ongkir = max(0, int(total_ongkir or 0))

        if self._mode_total_ongkir == "manual":
            subtotal = max(0, int(self._subtotal_manual_ongkir or 0))
        elif self._mode_total_ongkir == "auto":
            if self._subtotal_auto_ongkir is None:
                raise ValueError(
                    "Subtotal ongkir otomatis belum terbentuk. Periksa berat, volume, dan tarif."
                )
            subtotal = int(
                Decimal(str(self._subtotal_auto_ongkir)).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            )
        elif total_ongkir == 0:
            return None
        else:
            raise ValueError(
                "Sumber subtotal ongkir tidak diketahui. Masukkan nominal secara manual "
                "atau lengkapi tarif dan berat/volume agar subtotal dapat dihitung."
            )

        if subtotal < 0 or (total_ongkir > 0 and subtotal == 0):
            raise ValueError("Subtotal ongkir harus lebih besar dari nol untuk transaksi berongkir.")
        if total_ongkir == 0 and subtotal == 0:
            return None
        return subtotal

    def _buat_konteks_atomic_resi(self):
        provinsi = self.cb_provinsi.currentText().strip().upper()
        aturan_prefix = CURRENT_SESSION.get("aturan_prefix", {})
        prefix_default = (
            str(CURRENT_SESSION.get("resi_prefix", "SYS")).strip().upper()
            or "SYS"
        )
        prefix = aturan_prefix.get(
            provinsi,
            aturan_prefix.get("DEFAULT", prefix_default),
        )
        template = db_service.get_setting("template_no_resi") or "[PREFIX][COUNTER][SUFFIX]"
        suffix_setting = db_service.get_setting("kode_akhiran_pajak") or "-P"
        suffix = suffix_setting if self._transaksi_kena_ppn() else ""
        return {
            "prefix": str(prefix or prefix_default).strip().upper(),
            "template": str(template or "[PREFIX][COUNTER][SUFFIX]"),
            "suffix": str(suffix or "").strip().upper(),
            "wilayah": provinsi,
        }

    def _buat_payload_transaksi(
        self, no_resi, kode_cabang, tanggal, provinsi, kota_tujuan, tujuan,
        kota_asal, data, total_ongkir, ongkir_kg, ongkir_m3,
    ):
        return {
            "no_resi": no_resi,
            "kode_cabang": kode_cabang,
            "tanggal_masuk": tanggal,
            "_atomic_resi": self._buat_konteks_atomic_resi(),
            "pengirim": self.txt_pengirim.text().strip(),
            "hp_pengirim": self.txt_hp_pengirim.text().strip(),
            "alamat_pengirim": self.txt_alamat_pengirim.text().strip(),
            "kota_asal": kota_asal,
            "penerima": self.txt_penerima.text().strip(),
            "hp_penerima": self.txt_hp_penerima.text().strip(),
            "alamat_penerima": self.txt_alamat_penerima.text().strip(),
            "kota_tujuan": tujuan,
            "provinsi_tujuan": provinsi.strip().upper(),
            "nama_barang": ", ".join(data["nama_barang"]),
            "berat": data["berat"],
            "koli": data["koli"],
            "cbm": data["cbm"],
            "ongkir_per_kg": ongkir_kg if int(ongkir_kg) > 0 else "",
            "ongkir_per_cbm": ongkir_m3 if int(ongkir_m3) > 0 else "",
            "subtotal_ongkir": self._subtotal_ongkir_untuk_simpan(total_ongkir),
            "jenis_pajak": "PAJAK" if self._transaksi_kena_ppn() else "NONPAJAK",
            "total_ongkir": total_ongkir,
            "pembayaran": self.cb_payment.currentText(),
            "rincian": data["rincian"],
            "rincian_json": json.dumps(data["rincian"]),
        }

    def _buat_data_cetak(
        self, no_resi, kota_tujuan, data, total_ongkir, ongkir_kg, ongkir_m3
    ):
        fmt_kg = _format_ongkir_aman(ongkir_kg)
        fmt_m3 = _format_ongkir_aman(ongkir_m3)
        return {
            "tanggal": format_tanggal_ke_ui(self._tanggal_transaksi),
            "no_resi": no_resi,
            "pengirim_nama": self.txt_pengirim.text().strip(),
            "pengirim_telp": self.txt_hp_pengirim.text().strip(),
            "pengirim_alamat": self.txt_alamat_pengirim.text().strip(),
            "kota_asal": self.txt_kota_pengirim.text().strip(),
            "penerima_nama": self.txt_penerima.text().strip(),
            "penerima_telp": self.txt_hp_penerima.text().strip(),
            "penerima_alamat": self.txt_alamat_penerima.text().strip(),
            "tipe_pajak": "PAJAK" if self._transaksi_kena_ppn() else "NONPAJAK",
            "penerima_kota": kota_tujuan,
            "list_barang": data["rincian"],
            "total_qty": str(data["koli"]),
            "total_berat": f'{data["berat"]:.1f}',
            "total_cbm": f'{data["cbm"]:.1f}',
            "total_jumlah_ongkir": (
                f"Rp {format_ke_rupiah(total_ongkir)}" if total_ongkir > 0 else ""
            ),
            "ongkir_kg": fmt_kg,
            "ongkir_m3": fmt_m3,
            "ongkir_per_kg": fmt_kg,
            "ongkir_per_cbm": fmt_m3,
            "ongkir_kg_raw": ongkir_kg,
            "ongkir_m3_raw": ongkir_m3,
        }

    def _selesaikan_simpan_sukses(self, teks_notifikasi="💾 TERSIMPAN"):
        self.notif_tengah = FadeNotification(teks_notifikasi, self)
        self.notif_tengah.show()
        self.clear_form()
        self.setup_autocomplete()
        self.load_data_resi()

    def _tampilkan_error_simpan(self, error):
        kode = getattr(error, "kode", None)
        if kode == db_service.KODE_RESI_DUPLIKAT:
            QMessageBox.critical(self, "Gagal", str(error))
        elif kode is not None and kode == getattr(db_service, "KODE_RESI_KONFLIK", None):
            QMessageBox.warning(self, "Data Resi Berubah", str(error))
        elif kode == db_service.KODE_DB_ERROR:
            QMessageBox.critical(self, "Error Database", str(error))
        else:
            QMessageBox.critical(self, "Error SQL", f"Gagal simpan: {error}")

    def _tampilkan_context_menu_histori(self, pos):
        item = self.list_histori.itemAt(pos)
        if item is None or item.parent() is None:
            return

        self.list_histori.setCurrentItem(item)
        no_resi_item = self._ambil_no_resi_dari_item(item)
        is_offline_draft = no_resi_item.upper().startswith("DRAFT-OFFLINE-")
        menu = QMenu(self.list_histori)
        aksi_view = menu.addAction("Lihat Data" if is_offline_draft else "View")
        aksi_edit = None
        aksi_audit = None
        if not is_offline_draft:
            aksi_edit = menu.addAction("Edit")
            menu.addSeparator()
            aksi_audit = menu.addAction("Riwayat Perubahan")
        aksi = menu.exec(self.list_histori.viewport().mapToGlobal(pos))

        if aksi is aksi_view:
            self.munculkan_preview(item)
        elif aksi_edit is not None and aksi is aksi_edit:
            self.mulai_edit_resi(item)
        elif aksi_audit is not None and aksi is aksi_audit:
            self.tampilkan_riwayat_perubahan(item)

    @staticmethod
    def _label_field_audit(field):
        label = {
            "tanggal_masuk": "Tanggal Masuk",
            "tanggal_keluar": "Tanggal Keluar",
            "status_resi": "Status Resi",
            "truk": "Truk",
            "pengirim": "Pengirim",
            "hp_pengirim": "HP Pengirim",
            "alamat_pengirim": "Alamat Pengirim",
            "kota_asal": "Kota Asal",
            "penerima": "Penerima",
            "hp_penerima": "HP Penerima",
            "alamat_penerima": "Alamat Penerima",
            "kota_tujuan": "Kota Tujuan",
            "ongkir_per_kg": "Ongkir / Kg",
            "ongkir_per_cbm": "Ongkir / CBM",
            "subtotal_ongkir": "Subtotal Ongkir",
            "jenis_pajak": "Jenis Pajak",
            "total_ongkir": "Total Ongkir",
            "pembayaran": "Pembayaran",
            "ket_buku_gudang": "Keterangan Buku Gudang",
            "no_manifest": "No. Manifest",
            "ket_manifest": "Keterangan Manifest",
        }
        return label.get(str(field), str(field).replace("_", " ").title())

    @staticmethod
    def _format_nilai_audit(field, nilai):
        if nilai is None or str(nilai).strip() == "":
            return "(kosong)"
        if field in {"ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "total_ongkir"}:
            try:
                angka = int(float(nilai))
                return f"Rp {format_ke_rupiah(angka)}"
            except (TypeError, ValueError):
                pass
        return str(nilai)

    @classmethod
    def _format_barang_audit(cls, daftar):
        if not daftar:
            return "(kosong)"
        hasil = []
        for index, item in enumerate(daftar, start=1):
            if not isinstance(item, dict):
                hasil.append(f"{index}. {item}")
                continue
            urutan = item.get("urutan") or index
            nama = str(item.get("nama_barang") or "").strip() or "(tanpa nama)"
            koli = item.get("koli")
            berat = item.get("berat")
            cbm = item.get("cbm")
            hasil.append(
                f"{urutan}. {nama} | Koli: {koli or 0} | Berat: {berat or 0} | CBM: {cbm or 0}"
            )
        return "\n".join(hasil)

    @classmethod
    def _ringkasan_perubahan_audit(cls, no_resi_lama, no_resi_baru, perubahan_json):
        baris = []
        if str(no_resi_lama or "").strip() != str(no_resi_baru or "").strip():
            baris.append(f"No. Resi: {no_resi_lama} → {no_resi_baru}")

        try:
            perubahan = json.loads(perubahan_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            perubahan = {}

        header = perubahan.get("header", {}) if isinstance(perubahan, dict) else {}
        if isinstance(header, dict):
            for field, detail in header.items():
                if not isinstance(detail, dict):
                    continue
                sebelum = cls._format_nilai_audit(field, detail.get("sebelum"))
                sesudah = cls._format_nilai_audit(field, detail.get("sesudah"))
                baris.append(f"{cls._label_field_audit(field)}: {sebelum} → {sesudah}")

        barang = perubahan.get("barang") if isinstance(perubahan, dict) else None
        if isinstance(barang, dict):
            sebelum = cls._format_barang_audit(barang.get("sebelum", []))
            sesudah = cls._format_barang_audit(barang.get("sesudah", []))
            baris.append(f"Detail Barang - Sebelum:\n{sebelum}")
            baris.append(f"Detail Barang - Sesudah:\n{sesudah}")

        return "\n".join(baris) if baris else "Tidak ada rincian perubahan."

    @staticmethod
    def _format_waktu_audit(nilai):
        teks = str(nilai or "").strip()
        if not teks:
            return "-"
        try:
            tanggal, waktu = teks.split(" ", 1)
            tahun, bulan, hari = tanggal.split("-", 2)
            return f"{hari}-{bulan}-{tahun} {waktu}"
        except ValueError:
            return teks

    def _buat_card_audit(self, parent, row):
        if len(row) < 9:
            return None

        _, no_lama, no_baru, username, sumber, rev_lama, rev_baru, perubahan_json, created_at = row
        card = QFrame(parent)
        card.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(card)

        sumber_tampil = str(sumber or "SYSTEM").replace("_", " ")
        info = QLabel(
            f"{self._format_waktu_audit(created_at)}  |  "
            f"{username or 'SYSTEM'}  |  {sumber_tampil}"
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        rincian = QLabel(
            self._ringkasan_perubahan_audit(no_lama, no_baru, perubahan_json)
        )
        rincian.setWordWrap(True)
        rincian.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(rincian)

        if rev_lama is not None or rev_baru is not None:
            revision = QLabel(
                f"Revision: {rev_lama if rev_lama is not None else '-'} → "
                f"{rev_baru if rev_baru is not None else '-'}"
            )
            revision.setWordWrap(True)
            layout.addWidget(revision)
        return card

    def tampilkan_riwayat_perubahan(self, item):
        no_resi = self._ambil_no_resi_dari_item(item)
        if not no_resi:
            return

        try:
            histori = db_service.ambil_audit_resi(
                no_resi, self._kode_cabang_aktif(), limit=200
            )
        except Exception as error:
            logger.exception("Gagal mengambil audit Resi %s", no_resi)
            QMessageBox.critical(
                self, "Riwayat Perubahan", f"Gagal memuat riwayat perubahan: {error}"
            )
            return

        if not histori:
            QMessageBox.information(
                self,
                "Riwayat Perubahan",
                f"Belum ada riwayat perubahan untuk Resi {no_resi}.",
            )
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(f"Riwayat Perubahan - {no_resi}")
        dialog.setModal(True)
        dialog.resize(760, 560)
        layout_dialog = QVBoxLayout(dialog)

        judul = QLabel(f"Riwayat Perubahan Resi {no_resi}")
        judul.setWordWrap(True)
        layout_dialog.addWidget(judul)

        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        isi_scroll = QWidget()
        layout_histori = QVBoxLayout(isi_scroll)
        layout_histori.setContentsMargins(0, 0, 0, 0)
        layout_histori.setSpacing(10)
        for row in histori:
            card = self._buat_card_audit(isi_scroll, row)
            if card is not None:
                layout_histori.addWidget(card)

        layout_histori.addStretch(1)
        scroll.setWidget(isi_scroll)
        layout_dialog.addWidget(scroll, 1)

        tombol_tutup = QPushButton("Tutup", dialog)
        tombol_tutup.clicked.connect(dialog.accept)
        layout_tombol = QHBoxLayout()
        layout_tombol.addStretch(1)
        layout_tombol.addWidget(tombol_tutup)
        layout_dialog.addLayout(layout_tombol)
        dialog.exec()

    @staticmethod
    def _ambil_no_resi_dari_item(item):
        if item is None:
            return ""

        try:
            no_resi = str(
                item.data(0, Qt.ItemDataRole.UserRole) or ""
            ).strip()
            if no_resi:
                return no_resi
            if item.parent() is None:
                return ""
            return str(item.text(1) or "").split(" | ", 1)[0].strip()
        except (AttributeError, TypeError):
            try:
                return str(item.text() or "").split(" - ", 1)[0].strip()
            except (AttributeError, TypeError):
                return ""

    def _set_mode_edit(self, no_resi):
        no_resi = str(no_resi or "").strip()
        self._mode_edit = bool(no_resi)
        self._resi_sedang_diedit = no_resi or None
        self.lbl_edit_mode.setVisible(self._mode_edit)
        if hasattr(self, "cb_pajak"):
            self.cb_pajak.setEnabled(True)
        if self._mode_edit:
            self.txt_resi_display.setText(no_resi)

    def _keluar_mode_edit(self):
        self._mode_edit = False
        self._resi_sedang_diedit = None
        self._revision_sedang_diedit = None
        self.current_resi_data = None
        if hasattr(self, "cb_pajak"):
            self.cb_pajak.setEnabled(True)
        if hasattr(self, "lbl_edit_mode"):
            self.lbl_edit_mode.hide()

    @staticmethod
    def _qdate_dari_nilai_db(nilai):
        if isinstance(nilai, QDate):
            return nilai

        if hasattr(nilai, "year") and hasattr(nilai, "month") and hasattr(nilai, "day"):
            try:
                return QDate(int(nilai.year), int(nilai.month), int(nilai.day))
            except (TypeError, ValueError):
                pass

        teks = str(nilai or "").strip()
        for fmt in ("yyyy-MM-dd", "dd/MM/yyyy", "yyyy-MM-dd HH:mm:ss"):
            qdate = QDate.fromString(teks, fmt)
            if qdate.isValid():
                return qdate
        return QDate.currentDate()

    def _pecah_tujuan_resi(self, tujuan):
        """Pisahkan wilayah dan kota tanpa menganggap kota sebagai wilayah."""
        teks = " ".join(str(tujuan or "").strip().upper().split())
        wilayah_default = self._wilayah_default_aktif()
        if not teks:
            return wilayah_default, ""

        # Cocokkan prefix wilayah resmi terlebih dahulu.
        for wilayah in sorted(self._daftar_wilayah_aktif(), key=len, reverse=True):
            if teks == wilayah:
                return wilayah, ""
            prefix = f"{wilayah} - "
            if teks.startswith(prefix):
                return wilayah, teks[len(prefix):].strip()

        # Format legacy yang pernah tersimpan ketika wilayah kosong:
        # "- NAMA KOTA". Kota dipertahankan, wilayah memakai item pertama config.
        if teks.startswith("-"):
            return wilayah_default, teks[1:].strip()

        # Prefix asing tidak boleh menjadi master wilayah baru.
        if " - " in teks:
            _wilayah_asing, kota = teks.split(" - ", 1)
            # Jangan mengunci nama wilayah tertentu di kode. Jika prefix lama
            # tidak dikenal, gunakan default berdasarkan urutan konfigurasi.
            return wilayah_default, kota.strip()

        # Data lama yang hanya berisi kota memakai default dari config.
        return wilayah_default, teks

    def _pilih_combo_berdasarkan_teks(self, combo, teks):
        nilai = str(teks or "").strip()
        if not nilai:
            combo.setCurrentIndex(-1)
            return
        indeks = combo.findText(nilai, Qt.MatchFlag.MatchFixedString)
        if indeks < 0:
            indeks = combo.findText(
                nilai,
                Qt.MatchFlag.MatchFixedString | Qt.MatchFlag.MatchCaseSensitive,
            )
        # Jangan memasukkan data bebas/legacy ke master wilayah dari jalur edit.
        combo.setCurrentIndex(indeks if indeks >= 0 else -1)

    @staticmethod
    def _desimal_db_ke_editor(nilai):
        """JSON memakai titik desimal; editor Indonesia memakai koma."""
        if nilai is None or str(nilai).strip() in {"", "-"}:
            return ""
        text = str(nilai).strip()
        value = angka_indonesia_to_decimal(text) if "," in text else Decimal(text)
        if not value.is_finite() or value < 0:
            raise ValueError("Berat dan kubik harus berupa angka nonnegatif yang valid.")
        return format(value, "f").replace(".", ",")

    def _isi_tabel_barang_dari_resi(self, rincian):
        rincian_valid = rincian if isinstance(rincian, list) else []
        if not rincian_valid:
            rincian_valid = [{"nama": "", "qty": "", "berat": "", "cbm": ""}]
        # Konversi sebelum mengubah tabel agar input rusak tidak menghapus form.
        prepared = [(
            str(data.get("nama") or "").upper(),
            str(data.get("qty", data.get("koli", "")) or ""),
            self._desimal_db_ke_editor(data.get("berat")),
            self._desimal_db_ke_editor(data.get("cbm")),
        ) for data in rincian_valid]
        table = self.table_items
        updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            with blokir_signal_sementara(table):
                table.setRowCount(0)
                for values in prepared:
                    self.tambah_baris_barang()
                    row = table.rowCount() - 1
                    for kolom, value in zip(self.KOLOM_INPUT_BARANG, values):
                        editor = table.cellWidget(row, kolom)
                        with blokir_signal_sementara(editor):
                            editor.setText(value)
        finally:
            table.setUpdatesEnabled(updates)

    def _rincian_dari_row_resi(self, row, toleran_json=False, fallback_kosong=True):
        raw = row[14] if len(row) > 14 else None
        try:
            rincian = json.loads(raw) if raw else []
        except (TypeError, ValueError, json.JSONDecodeError):
            if not toleran_json:
                raise
            rincian = []
        if not isinstance(rincian, list) or any(not isinstance(item, dict) for item in rincian):
            raise ValueError("Format rincian barang tidak valid. Data belum diubah.")
        if rincian or (raw and not fallback_kosong):
            return rincian
        return [{
            "nama": str(row[8] or ""),
            "qty": str(row[10] or ""),
            "berat": str(row[9] or ""),
            "cbm": str(row[11] or ""),
        }]

    def _isi_identitas_edit_dari_row(self, row):
        self.set_tanggal_resi(
            self._qdate_dari_nilai_db(row[0])
        )

        self.txt_pengirim.setText(str(row[1] or ""))
        self.txt_hp_pengirim.setText(str(row[2] or ""))
        self.txt_alamat_pengirim.setText(str(row[3] or ""))
        self.txt_kota_pengirim.setText(str(row[17] or "") if len(row) > 17 else "")
        self.txt_penerima.setText(str(row[4] or ""))
        self.txt_hp_penerima.setText(str(row[5] or ""))
        self.txt_alamat_penerima.setText(str(row[6] or ""))

        provinsi, kota = self._pecah_tujuan_resi(row[7])
        # Record valid mengikuti wilayah yang tersimpan. Record legacy/kosong
        # dengan prefix wilayah kosong memakai item pertama konfigurasi agar
        # form tidak pernah memilih nilai wilayah di luar master resmi.
        self._pilih_wilayah_resi(provinsi)
        self.txt_kota_penerima.setText(kota)

        jenis_pajak = str(row[18] or "NONPAJAK").strip().upper() if len(row) > 18 else "NONPAJAK"
        is_pajak = jenis_pajak.startswith("PAJAK")
        with blokir_signal_sementara(self.cb_pajak):
            self.cb_pajak.setCurrentIndex(1 if is_pajak and self.cb_pajak.count() > 1 else 0)
        if len(row) > 13 and row[13] is not None:
            self._pilih_combo_berdasarkan_teks(
                self.cb_payment, db_service.normalisasi_metode_pembayaran(str(row[13]))
            )
        return is_pajak

    def _isi_ongkir_edit_dari_row(self, row, is_pajak):
        ongkir_kg = str(row[15] or "") if len(row) > 15 else ""
        ongkir_m3 = str(row[16] or "") if len(row) > 16 else ""
        total_ongkir = int(row[12] or 0) if len(row) > 12 else 0

        self._reset_status_kalkulator_ongkir()
        self.txt_ongkir_kg.setText(_format_ongkir_aman(ongkir_kg))
        self.txt_ongkir_m3.setText(_format_ongkir_aman(ongkir_m3))
        self._set_total_ongkir_programatis(total_ongkir)

        subtotal_raw = row[19] if len(row) > 19 else None
        if subtotal_raw is None:
            if total_ongkir > 0:
                raise ValueError(
                    "Resi memiliki total_ongkir tetapi subtotal_ongkir kosong. "
                    "Periksa nominal sumber sebelum mengedit."
                )
            self._mode_total_ongkir = None
            self._subtotal_manual_ongkir = 0
            self._subtotal_auto_ongkir = None
            return

        subtotal_db = int(subtotal_raw)
        if subtotal_db < 0 or (total_ongkir > 0 and subtotal_db == 0):
            raise ValueError(
                f"Resi ini memiliki subtotal_ongkir tidak valid (subtotal={subtotal_db}, "
                f"total={total_ongkir}). Data harus diperbaiki sebelum diedit."
            )
        if subtotal_db == 0 and total_ongkir == 0:
            self._mode_total_ongkir = None
            self._subtotal_manual_ongkir = 0
            self._subtotal_auto_ongkir = None
            return

        kg_rate = Decimal(rupiah_to_int(ongkir_kg))
        m3_rate = Decimal(rupiah_to_int(ongkir_m3))
        berat_db = angka_indonesia_to_decimal(row[9])
        cbm_db = angka_indonesia_to_decimal(row[11])

        subtotal_auto = None
        if kg_rate > 0 and berat_db > 0:
            subtotal_auto = berat_db * kg_rate
        elif m3_rate > 0 and cbm_db > 0:
            subtotal_auto = cbm_db * m3_rate

        total_auto = self._total_setelah_ppn(subtotal_auto) if subtotal_auto is not None else None
        subtotal_auto_bulat = (
            int(Decimal(str(subtotal_auto)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if subtotal_auto is not None else None
        )
        if total_auto == total_ongkir and subtotal_auto_bulat == subtotal_db:
            self._mode_total_ongkir = "auto"
            self._subtotal_auto_ongkir = subtotal_auto
        else:
            self._mode_total_ongkir = "manual"
            self._subtotal_manual_ongkir = subtotal_db

    def mulai_edit_resi(self, item):
        no_resi = self._ambil_no_resi_dari_item(item)
        if not no_resi:
            return

        try:
            row = db_service.ambil_detail_resi(no_resi)
            if not row:
                QMessageBox.warning(self, "Edit Resi", "Data resi tidak ditemukan.")
                return

            self.current_resi_data = row
            self._set_mode_edit(no_resi)
            self._revision_sedang_diedit = int(row[20] or 0) if len(row) > 20 else 0

            is_pajak = self._isi_identitas_edit_dari_row(row)
            self._isi_tabel_barang_dari_resi(
                self._rincian_dari_row_resi(row, toleran_json=True)
            )
            self._isi_ongkir_edit_dari_row(row, is_pajak)

            self.txt_resi_display.setText(no_resi)
            self.scroll_kiri.verticalScrollBar().setValue(0)
            QTimer.singleShot(0, self.txt_pengirim.setFocus)
        except Exception as exc:
            logger.exception("Gagal memuat resi %s ke mode edit", no_resi)
            self._keluar_mode_edit()
            QMessageBox.critical(self, "Edit Resi", f"Gagal memuat data resi: {exc}")

    def _konfirmasi_edit_resi_terinvoice(self, no_resi, payload):
        try:
            proteksi = db_service.cek_proteksi_invoice_resi(
                no_resi, payload, self._kode_cabang_aktif()
            )
        except Exception as exc:
            logger.exception("Gagal memeriksa Invoice terkait Resi %s", no_resi)
            QMessageBox.critical(
                self,
                "Status Invoice Tidak Dapat Diverifikasi",
                "Perubahan resi dibatalkan karena sistem gagal memeriksa keterkaitan "
                f"Invoice untuk resi {no_resi}.\n\nDetail: {exc}",
            )
            return False

        if not isinstance(proteksi, dict) or "terkait" not in proteksi:
            logger.error("Respons proteksi Invoice tidak valid untuk Resi %s: %r", no_resi, proteksi)
            QMessageBox.critical(
                self,
                "Status Invoice Tidak Dapat Diverifikasi",
                f"Perubahan resi {no_resi} dibatalkan karena hasil pemeriksaan Invoice tidak valid.",
            )
            return False

        if not proteksi.get("terkait"):
            return True

        daftar = []
        status_invoice = []
        for info in proteksi.get("invoices", []):
            nomor = str(info.get("no_invoice") or "").strip()
            status = str(info.get("status") or "").strip().upper()
            if nomor:
                daftar.append(f"{nomor} ({status})" if status else nomor)
            if status:
                status_invoice.append(status)
        teks_invoice = ", ".join(daftar) or "Invoice terkait"
        ada_belum_lunas = any(status != "LUNAS" for status in status_invoice)
        ada_lunas = any(status == "LUNAS" for status in status_invoice)

        if proteksi.get("perubahan_finansial"):
            if ada_belum_lunas:
                pesan = (
                    f"Resi {no_resi} sudah digunakan pada Invoice:\n{teks_invoice}\n\n"
                    "Anda mengubah data finansial (ongkir, PAJAK/NONPAJAK, subtotal, "
                    "atau payment). Perubahan Resi TIDAK otomatis memperbarui Invoice.\n\n"
                    "Jika perubahan ini memang diperlukan, jangan membuat Invoice baru "
                    "untuk Resi ini. Setelah perubahan Resi disimpan, buka Invoice yang "
                    "masih BELUM LUNAS tersebut dan sesuaikan lalu simpan ulang Invoice.\n\n"
                    "Tetap simpan perubahan Resi?"
                )
            elif ada_lunas:
                pesan = (
                    f"Resi {no_resi} sudah digunakan pada Invoice LUNAS:\n{teks_invoice}\n\n"
                    "Invoice LUNAS tetap terkunci dan tidak otomatis berubah. "
                    "Perubahan Resi tidak mengubah snapshot Invoice tersebut.\n\n"
                    "Tetap simpan perubahan Resi?"
                )
            else:
                pesan = (
                    f"Resi {no_resi} sudah digunakan pada Invoice:\n{teks_invoice}\n\n"
                    "Perubahan data finansial Resi tidak otomatis memperbarui Invoice.\n\n"
                    "Tetap simpan perubahan Resi?"
                )
        else:
            pesan = (
                f"Resi {no_resi} sudah digunakan pada Invoice:\n{teks_invoice}\n\n"
                "Invoice tersebut tetap menjadi snapshot lama dan tidak ikut berubah.\n\n"
                "Tetap simpan perubahan Resi?"
            )

        jawaban = QMessageBox.warning(
            self,
            "Resi Sudah Masuk Invoice",
            pesan,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return jawaban == QMessageBox.StandardButton.Yes

    def _simpan_perubahan_resi(self):
        no_resi_lama = str(self._resi_sedang_diedit or "").strip()
        if not no_resi_lama:
            return

        self.otomatisasi_nomor_resi()
        no_resi_baru = str(self.txt_resi_display.text() or no_resi_lama).strip()
        tanggal_edit = self._tanggal_transaksi
        ctx = self._siapkan_transaksi_form(
            no_resi_baru,
            format_tanggal_ke_db(tanggal_edit),
        )
        payload = ctx["payload"]
        payload["no_resi_lama"] = no_resi_lama
        payload["revision"] = self._revision_sedang_diedit

        if not self._konfirmasi_edit_resi_terinvoice(no_resi_lama, payload):
            return

        try:
            sukses, pesan_error = db_service.update_transaksi_resi(payload)
        except Exception as exc:
            logger.exception("Gagal memperbarui resi %s", no_resi_lama)
            QMessageBox.critical(self, "Edit Resi", f"Gagal menyimpan perubahan: {exc}")
            return

        if not sukses:
            self._tampilkan_error_simpan(pesan_error or "Update resi gagal.")
            return

        self._transaksi_tersimpan = True
        payload["no_resi"] = str(payload.get("no_resi") or no_resi_baru).strip()
        self._cetak_setelah_database_tersimpan(ctx, perubahan=True)

        self.notif_tengah = FadeNotification("💾 PERUBAHAN TERSIMPAN", self)
        self.notif_tengah.show()
        self._keluar_mode_edit()
        self.clear_form()
        self.setup_autocomplete()
        self.load_data_resi()

    @db_service.profile_performance("Resi.request_history_load", threshold=0.025)
    def load_data_resi(self):
        self._timer_histori.stop()
        keyword = self.txt_search.text().strip().lower()
        cabang = self._kode_cabang_aktif()

        if keyword:
            # Pencarian tidak mengikuti filter Hari ini/7 hari/Bulan ini.
            # Batasi ke tahun kalender berjalan agar cakupan luas tetapi terukur.
            tahun = QDate.currentDate().year()
            mulai = QDate(tahun, 1, 1)
            selesai = QDate(tahun, 12, 31)
            mode_histori = "search_year"
        else:
            mulai, selesai = self._rentang_histori_aktif()
            mode_histori = self.cb_periode_histori.currentData()

        if not mulai.isValid() or not selesai.isValid():
            return
        mulai_db = mulai.toString("yyyy-MM-dd")
        selesai_db = selesai.toString("yyyy-MM-dd")
        self._history_request_key = (
            cabang,
            "range",
            mode_histori,
            mulai_db,
            selesai_db,
            keyword,
        )
        self._mulai_loading_histori()
        self._request_read(
            "history",
            "ambil_histori_resi_by_rentang",
            (mulai_db, selesai_db, keyword, cabang),
        )

    def munculkan_preview(self, item, _column=None):
        no_resi = self._ambil_no_resi_dari_item(item)
        if not no_resi:
            return
        if no_resi.upper().startswith("DRAFT-OFFLINE-"):
            draft_id = no_resi[len("DRAFT-OFFLINE-"):]
            draft = db_service.ambil_detail_draft_resi_offline(draft_id) or {}
            rincian = draft.get("rincian") or []
            if not rincian and draft.get("rincian_json"):
                try:
                    rincian = json.loads(draft.get("rincian_json") or "[]")
                except (TypeError, ValueError):
                    rincian = []
            daftar_barang = []
            for index, barang in enumerate(rincian, start=1):
                if not isinstance(barang, dict):
                    continue
                nama = str(barang.get("nama") or "Barang").strip()
                qty = str(barang.get("qty") or "-").strip()
                daftar_barang.append(f"{index}. {nama} (Koli: {qty})")
            detail_barang = "\n".join(daftar_barang[:12]) or "Belum ada rincian barang."
            nomor_preview = str(draft.get("_preview_no_resi") or "").strip()
            pesan = (
                "Resi ini masih tersimpan lokal dan belum memiliki nomor resmi.\n\n"
                f"Nomor perkiraan: {nomor_preview or '-'}\n"
                f"Tanggal: {draft.get('tanggal_masuk') or '-'}\n"
                f"Pengirim: {draft.get('pengirim') or '-'}\n"
                f"Penerima: {draft.get('penerima') or '-'}\n"
                f"Tujuan: {draft.get('kota_tujuan') or draft.get('provinsi_tujuan') or '-'}\n"
                f"Total ongkir: Rp {draft.get('total_ongkir') or 0}\n\n"
                f"Rincian barang:\n{detail_barang}\n\n"
                "Draft akan diproses otomatis setelah koneksi Supabase pulih. "
                "Nomor resmi akan dialokasikan saat itu; setelah muncul di Histori Resi, "
                "dokumen dapat dicetak dan digunakan di Buku Gudang/Manifest."
            )
            error_draft = str(draft.get("_draft_error") or "").strip()
            if error_draft:
                pesan += "\n\nStatus sinkronisasi terakhir: " + error_draft[:500]
            QMessageBox.information(self, "Draft Resi Offline", pesan)
            return
        try:
            row = db_service.ambil_detail_resi(no_resi)
            if not row:
                return

            jenis_pajak_db = (
                str(row[18] or "NONPAJAK").strip().upper()
                if len(row) > 18 else "NONPAJAK"
            )
            ongkir_kg_db = str(row[15]) if row[15] is not None else ""
            ongkir_m3_db = str(row[16]) if row[16] is not None else ""
            fmt_ongkir_kg = _format_ongkir_aman(ongkir_kg_db)
            fmt_ongkir_m3 = _format_ongkir_aman(ongkir_m3_db)
            val_ongkir = int(row[12]) if row[12] else 0

            formatted_data = {
                "tanggal": format_tanggal_ke_ui(row[0]),
                "no_resi": no_resi,
                "pengirim_nama": str(row[1]),
                "pengirim_telp": str(row[2]),
                "pengirim_alamat": str(row[3]),
                "kota_asal": str(row[17] or "") if len(row) > 17 else "",
                "penerima_nama": str(row[4]),
                "penerima_telp": str(row[5]),
                "penerima_alamat": str(row[6]),
                "penerima_kota": str(row[7]),
                "tipe_pajak": "PAJAK" if jenis_pajak_db.startswith("PAJAK") else "NONPAJAK",
                "list_barang": self._rincian_dari_row_resi(row, fallback_kosong=False),
                "total_qty": str(row[10]),
                "total_berat": str(row[9]),
                "total_cbm": str(row[11]),
                "total_jumlah_ongkir": (
                    f"Rp {format_ke_rupiah(val_ongkir)}" if val_ongkir > 0 else ""
                ),
                "ongkir_kg": fmt_ongkir_kg,
                "ongkir_m3": fmt_ongkir_m3,
                "ongkir_per_kg": fmt_ongkir_kg,
                "ongkir_per_cbm": fmt_ongkir_m3,
                "ongkir_kg_raw": ongkir_kg_db,
                "ongkir_m3_raw": ongkir_m3_db,
                "created_by_user_id": row[21] if len(row) > 21 else None,
                "created_by_username": row[22] if len(row) > 22 else None,
                "created_by_name": row[23] if len(row) > 23 else None,
                "updated_by_user_id": row[24] if len(row) > 24 else None,
                "updated_by_username": row[25] if len(row) > 25 else None,
                "updated_by_name": row[26] if len(row) > 26 else None,
            }
            cetak_resi_ke_printer(formatted_data, self)
        except Exception as exc:
            QMessageBox.critical(self, "Error Preview", f"Gagal memuat preview: {exc}")

    @db_service.profile_performance("Resi.refresh_data", threshold=0.025)
    def refresh_data(self):
        try:
            self.load_data_resi()
        except Exception:
            logger.exception("Gagal refresh data Resi")

    def refresh_session_ui(self):
        self.kode_cabang = self._kode_cabang_aktif()
        self.clear_form()
        self.setup_autocomplete()
        self.load_data_resi()

    def _refresh_autocomplete_sync(self):
        """Muat ulang model completer saat master lokal berubah akibat sync."""
        if not self.isVisible():
            return
        try:
            self._perbarui_autocomplete_kota_tujuan()
            kode_cabang = str(self._kode_cabang_aktif() or "").strip().upper()
            if getattr(self, "_autocomplete_cabang", None) != kode_cabang:
                # Cabang berubah: setup_autocomplete membersihkan model lama.
                self.setup_autocomplete()
                return
            self._request_read(
                "autocomplete",
                "ambil_data_autocomplete",
                (kode_cabang,),
            )
        except Exception:
            logger.exception("Gagal refresh autocomplete Pengirim/Penerima")

    @db_service.profile_performance("Resi.auto_refresh_history", threshold=0.025)
    def auto_refresh_histori(self):
        try:
            self.load_data_resi()
            self._refresh_autocomplete_sync()
            # Setelah draft offline dipromosikan, preview lama pada form tidak
            # lagi valid. Ambil ulang perkiraan dari counter server terbaru.
            if not self._mode_edit and not self._sedang_simpan:
                self.otomatisasi_nomor_resi()
        except Exception:
            logger.exception("Gagal auto-refresh histori dari tab utama")

    def clear_form(self):
        self._keluar_mode_edit()
        if hasattr(self, "date_input"):
            self.set_tanggal_resi(QDate.currentDate())

        status_combo = {
            self.cb_pajak: self.cb_pajak.currentIndex(),
            self.cb_payment: self.cb_payment.currentIndex(),
        }

        reset_form_input_global(self.group_pengirim)
        reset_form_input_global(self.group_penerima)
        self._reset_status_kalkulator_ongkir()
        reset_form_input_global(self.group_finance)

        with blokir_signal_sementara(self.table_items):
            self.table_items.setRowCount(0)

        for combo, index_sebelumnya in status_combo.items():
            with blokir_signal_sementara(combo):
                if combo.count() > 0:
                    combo.setCurrentIndex(
                        max(0, min(index_sebelumnya, combo.count() - 1))
                    )
                else:
                    combo.setCurrentIndex(-1)

        self._atur_wilayah_default()
        self.tambah_baris_barang()

        self.otomatisasi_nomor_resi()
