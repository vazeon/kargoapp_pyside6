from __future__ import annotations

import logging

from PySide6.QtCore import QDate, QTimer, Qt, QStringListModel
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCompleter,
    QDateEdit,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import BRANCH_ACCESS_VIEW, CURRENT_SESSION
from themes.colors import THEME_COLORS
from themes.components.table import get_table_styles
from themes.modules.manifest import get_manifest_history_date_appearance, get_manifest_styles
from utils.input_style_helper import atur_tinggi_input, terapkan_style_input_global
from utils.smooth_scroll_helper import pasang_scroll_halus
import services.database_service as db_service
from utils.date_ind_format import format_tanggal_ke_ui
from utils.number_preview_worker import NumberPreviewWorker
from utils.printer.print_manifest import cetak_manifest_ke_printer

logger = logging.getLogger(__name__)


class TabManifestJakarta(QWidget):
    """Manifest forwarding Jakarta ke Surabaya, tanpa filter wilayah."""

    KOLOM_RESI = (
        "PILIH", "NO. RESI", "TGL MASUK", "PENGIRIM", "PENERIMA",
        "TUJUAN", "BARANG", "KOLI", "KG", "M³",
    )
    KOL_CHECK = 0
    KOL_RESI = 1
    ROLE_NO_RESI = int(Qt.ItemDataRole.UserRole) + 1
    ROLE_MANIFEST_ID = int(Qt.ItemDataRole.UserRole) + 20
    ROLE_SEARCH_TEXT = int(Qt.ItemDataRole.UserRole) + 21
    NAMA_BULAN = {
        1: "Januari", 2: "Februari", 3: "Maret", 4: "April",
        5: "Mei", 6: "Juni", 7: "Juli", 8: "Agustus",
        9: "September", 10: "Oktober", 11: "November", 12: "Desember",
    }

    def __init__(self):
        super().__init__()
        self._branch_access_mode = str(
            CURRENT_SESSION.get("active_access_mode") or "FULL"
        ).strip().upper()
        self.is_edit_mode = False
        self.edit_manifest_id = ""
        self._sedang_memuat = False
        self._sedang_menyimpan = False
        self._unsaved_manifest_baseline = None
        self._preview_no_manifest_generation = 0
        self._timer_preview_no_manifest = QTimer(self)
        self._timer_preview_no_manifest.setSingleShot(True)
        self._timer_preview_no_manifest.setInterval(140)
        self._timer_preview_no_manifest.timeout.connect(
            self._request_preview_nomor_manifest
        )
        self.init_ui()
        self.refresh_session_ui()
        self.sesuaikan_tema_lokal()
        self._unsaved_manifest_baseline = self._snapshot_unsaved_manifest_state()

    @staticmethod
    def _kode_cabang_aktif():
        kode = str(CURRENT_SESSION.get("kode_cabang") or "").strip().upper()
        if not kode:
            raise RuntimeError("Kode cabang belum tersedia pada sesi aktif.")
        return kode

    def _branch_view_only(self):
        return self._branch_access_mode in {
            BRANCH_ACCESS_VIEW, "VIEW ONLY", "VIEW_ONLY",
        }

    def set_branch_access_mode(self, mode):
        self._branch_access_mode = str(mode or "FULL").strip().upper()
        if self._branch_view_only() and self.is_edit_mode:
            # Jangan lewat batal_edit(): guard UI menolak aksi manual saat VIEW ONLY.
            self.reset_form()
            self.load_data_resi()
            self._unsaved_manifest_baseline = self._snapshot_unsaved_manifest_state()
        self._terapkan_status_akses()

    def _terapkan_status_akses(self):
        view_only = self._branch_view_only()
        if hasattr(self, "btn_simpan"):
            self.btn_simpan.setEnabled(not view_only and not self._sedang_menyimpan)
        if hasattr(self, "btn_batal"):
            self.btn_batal.setEnabled(not view_only and self.is_edit_mode)
        if hasattr(self, "tanggal_manifest"):
            self.tanggal_manifest.setEnabled(not view_only)
        if hasattr(self, "tabel_resi"):
            for row in range(self.tabel_resi.rowCount()):
                item = self.tabel_resi.item(row, self.KOL_CHECK)
                if item is None:
                    continue
                flags = item.flags() | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if view_only:
                    flags &= ~Qt.ItemFlag.ItemIsUserCheckable
                else:
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                item.setFlags(flags)


    def init_ui(self):
        """Bangun layout Jakarta dengan kerangka visual yang sama seperti Manifest Surabaya."""
        layout_utama = QHBoxLayout(self)
        layout_utama.setContentsMargins(0, 0, 0, 0)

        self.panel_kiri = QWidget(self)
        self.panel_kiri.setMinimumWidth(0)
        self.panel_kiri.setMaximumWidth(1800)
        layout_kiri = QVBoxLayout(self.panel_kiri)
        layout_kiri.setContentsMargins(8, 6, 6, 6)
        layout_kiri.setSpacing(8)

        self._bangun_header_manifest_jakarta(layout_kiri)
        self._bangun_detail_manifest_jakarta(layout_kiri)
        self._bangun_pencarian_resi_jakarta(layout_kiri)
        self._bangun_tabel_resi_jakarta(layout_kiri)

        self.scroll_kiri = QScrollArea(self)
        self.scroll_kiri.setMinimumWidth(360)
        self.scroll_kiri.setWidgetResizable(True)
        self.scroll_kiri.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_kiri.setStyleSheet(
            "QScrollArea { border: none; background: transparent; }"
        )
        self.scroll_kiri.setWidget(self.panel_kiri)

        self._bangun_panel_histori_jakarta()

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.addWidget(self.scroll_kiri)
        self.splitter.addWidget(self.panel_kanan)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes((800, 200))
        self.splitter.setHandleWidth(1)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 1)
        layout_utama.addWidget(self.splitter)

        self.tabel_resi.itemChanged.connect(self._perbarui_jumlah_dipilih)
        self._filter_histori_timer = QTimer(self)
        self._filter_histori_timer.setSingleShot(True)
        self._filter_histori_timer.setInterval(160)
        self._filter_histori_timer.timeout.connect(
            lambda: self.filter_histori(self.txt_cari_histori.text())
        )

        self._scroll_resi_controller = pasang_scroll_halus(
            self.tabel_resi,
            event_targets=[self.tabel_resi.viewport()],
        )

    @staticmethod
    def _konfigurasi_wadah_tetap(widget, tinggi):
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        widget.setFixedHeight(tinggi)

    @staticmethod
    def _buat_grid_card(card, vertical_spacing=8):
        grid = QGridLayout(card)
        grid.setContentsMargins(10, 8, 8, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(vertical_spacing)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        return grid

    @staticmethod
    def _buat_label_input_manifest(teks):
        label = QLabel(teks)
        label.setMinimumWidth(70)
        return label

    @staticmethod
    def _isi_grid_card_manifest(grid, rows):
        for row, (label, widget) in enumerate(rows):
            grid.addWidget(
                label, row, 0,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
            grid.addWidget(widget, row, 1)

    def _bangun_header_manifest_jakarta(self, layout_kiri):
        self.wadah_header_manifest = QWidget(self)
        self.wadah_header_manifest.setObjectName("wadahHeaderManifest")
        self._konfigurasi_wadah_tetap(self.wadah_header_manifest, 36)

        header = QGridLayout(self.wadah_header_manifest)
        header.setContentsMargins(0, 0, 0, 0)
        header.setHorizontalSpacing(0)
        for column in range(3):
            header.setColumnStretch(column, 1)

        self.lbl_title = QLabel("Manifest Pengiriman Jakarta")
        header.addWidget(
            self.lbl_title, 0, 0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )

        wadah_tanggal = QWidget(self.wadah_header_manifest)
        layout_tanggal = QHBoxLayout(wadah_tanggal)
        layout_tanggal.setContentsMargins(0, 0, 0, 0)
        layout_tanggal.setSpacing(6)
        self.lbl_tanggal_manifest = QLabel("Tanggal:")
        self.tanggal_manifest = QDateEdit(QDate.currentDate(), self)
        self.tanggal_manifest.setCalendarPopup(True)
        self.tanggal_manifest.setDisplayFormat("dd/MM/yyyy")
        self.tanggal_manifest.setFixedWidth(160)
        self.tanggal_manifest.dateChanged.connect(self._perbarui_preview_nomor_manifest)
        layout_tanggal.addWidget(self.lbl_tanggal_manifest)
        layout_tanggal.addWidget(self.tanggal_manifest)
        header.addWidget(
            wadah_tanggal, 0, 1,
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter,
        )

        wadah_nomor = QWidget(self.wadah_header_manifest)
        layout_nomor = QHBoxLayout(wadah_nomor)
        layout_nomor.setContentsMargins(0, 0, 0, 0)
        layout_nomor.setSpacing(8)
        self.lbl_no_manifest = QLabel("No. Manifest:")
        self.lbl_nomor = QLabel("Nomor dibuat otomatis saat Simpan")
        self.lbl_nomor.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_nomor.setMinimumWidth(160)
        layout_nomor.addWidget(self.lbl_no_manifest)
        layout_nomor.addWidget(self.lbl_nomor)
        header.addWidget(
            wadah_nomor, 0, 2,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        layout_kiri.addWidget(self.wadah_header_manifest, 0)

    def _bangun_card_armada_manifest(self):
        """Input armada milik cabang Jakarta untuk kendaraan forwarding ke Surabaya."""
        self.card_armada_manifest = QFrame(self.panel_kiri)
        self.card_armada_manifest.setObjectName("cardArmadaManifest")
        self._konfigurasi_wadah_tetap(self.card_armada_manifest, 134)
        grid = self._buat_grid_card(self.card_armada_manifest, 8)

        self.lbl_input_truk = self._buat_label_input_manifest("Truk:")
        self.lbl_input_sopir = self._buat_label_input_manifest("Sopir:")
        self.lbl_input_keterangan = self._buat_label_input_manifest("Ket.:")

        self.cb_jenis_truk = QComboBox(self.card_armada_manifest)
        self.cb_jenis_truk.addItem("- Pilih jenis truk -")
        self.cb_jenis_truk.currentIndexChanged.connect(
            self._on_jenis_truk_manifest_changed
        )
        self.cb_jenis_truk.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.txt_jenis_truk_lain = QLineEdit(self.card_armada_manifest)
        self.txt_jenis_truk_lain.setPlaceholderText("Jenis truk lainnya")
        self.txt_jenis_truk_lain.hide()

        self.txt_no_pol = QLineEdit(self.card_armada_manifest)
        self.txt_no_pol.setPlaceholderText("No. polisi truk Jakarta")
        self.txt_sopir = QLineEdit(self.card_armada_manifest)
        self.txt_sopir.setPlaceholderText("Nama sopir")
        self.txt_keterangan = QLineEdit(self.card_armada_manifest)
        self.txt_keterangan.setPlaceholderText("Keterangan armada (opsional)")

        self._model_nopol = QStringListModel(self)
        self._model_sopir = QStringListModel(self)
        self._completer_nopol = QCompleter(self._model_nopol, self)
        self._completer_sopir = QCompleter(self._model_sopir, self)
        for completer in (self._completer_nopol, self._completer_sopir):
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.txt_no_pol.setCompleter(self._completer_nopol)
        self.txt_sopir.setCompleter(self._completer_sopir)
        self.txt_no_pol.editingFinished.connect(self._autofill_armada_dari_nopol)
        self.txt_sopir.editingFinished.connect(self._autofill_armada_dari_sopir)

        wadah_truk = QWidget(self.card_armada_manifest)
        layout_truk = QHBoxLayout(wadah_truk)
        layout_truk.setContentsMargins(0, 0, 0, 0)
        layout_truk.setSpacing(8)
        layout_truk.addWidget(self.cb_jenis_truk, 3)
        layout_truk.addWidget(self.txt_jenis_truk_lain, 2)
        layout_truk.addWidget(self.txt_no_pol, 4)

        self._isi_grid_card_manifest(grid, (
            (self.lbl_input_truk, wadah_truk),
            (self.lbl_input_sopir, self.txt_sopir),
            (self.lbl_input_keterangan, self.txt_keterangan),
        ))

    def _on_jenis_truk_manifest_changed(self, _index=None):
        lainnya = self.cb_jenis_truk.currentText().strip() == "Lainnya..."
        self.txt_jenis_truk_lain.setVisible(lainnya)
        if not lainnya:
            self.txt_jenis_truk_lain.clear()

    def _ambil_jenis_truk_manifest(self):
        pilihan = self.cb_jenis_truk.currentText().strip()
        if pilihan == "Lainnya...":
            return self.txt_jenis_truk_lain.text().strip().upper()
        if self.cb_jenis_truk.currentIndex() <= 0:
            return ""
        return pilihan.upper()

    def _muat_referensi_armada_jakarta(self, jenis_terpilih=None):
        """Ambil jenis, nomor polisi, dan sopir hanya dari master Truk cabang JKT."""
        pilihan = str(jenis_terpilih or "").strip().upper()
        try:
            jenis_rows = db_service.ambil_daftar_jenis_truk("JKT") or []
            truk_rows = db_service.ambil_truk_list("JKT") or []
        except Exception:
            logger.exception("[Manifest Jakarta] Gagal memuat master armada Jakarta.")
            jenis_rows, truk_rows = [], []

        jenis_list = []
        seen = set()
        for raw in jenis_rows:
            jenis = str(raw or "").strip()
            key = jenis.casefold()
            if jenis and key not in seen and key != "lainnya...":
                jenis_list.append(jenis)
                seen.add(key)

        signals_blocked = self.cb_jenis_truk.blockSignals(True)
        try:
            self.cb_jenis_truk.clear()
            self.cb_jenis_truk.addItem("- Pilih jenis truk -")
            self.cb_jenis_truk.addItems(jenis_list)
            self.cb_jenis_truk.addItem("Lainnya...")
            idx = next(
                (i + 1 for i, jenis in enumerate(jenis_list)
                 if jenis.casefold() == pilihan.casefold()),
                -1,
            ) if pilihan else -1
            if idx >= 1:
                self.cb_jenis_truk.setCurrentIndex(idx)
                self.txt_jenis_truk_lain.clear()
            elif pilihan:
                self.cb_jenis_truk.setCurrentIndex(self.cb_jenis_truk.count() - 1)
                self.txt_jenis_truk_lain.setText(pilihan)
            else:
                self.cb_jenis_truk.setCurrentIndex(0)
                self.txt_jenis_truk_lain.clear()
        finally:
            self.cb_jenis_truk.blockSignals(signals_blocked)
        self._on_jenis_truk_manifest_changed(self.cb_jenis_truk.currentIndex())

        no_polisi = sorted({
            str(row[0] or "").strip().upper()
            for row in truk_rows if len(row) > 0 and str(row[0] or "").strip()
        })
        sopir = sorted({
            str(row[1] or "").strip().upper()
            for row in truk_rows if len(row) > 1 and str(row[1] or "").strip()
        })
        self._model_nopol.setStringList(no_polisi)
        self._model_sopir.setStringList(sopir)

    def _autofill_armada_dari_nopol(self):
        nopol = self.txt_no_pol.text().strip().upper()
        if not nopol:
            return
        try:
            detail = db_service.ambil_detail_truk_jakarta_by_nopol(nopol, "JKT")
        except Exception:
            logger.exception("[Manifest Jakarta] Gagal membaca detail truk %s.", nopol)
            return
        if not detail:
            return
        jenis, _nopol, sopir, keterangan = detail
        self._muat_referensi_armada_jakarta(jenis)
        if sopir:
            self.txt_sopir.setText(str(sopir).upper())
        self.txt_keterangan.setText(str(keterangan or "").upper())

    def _autofill_armada_dari_sopir(self):
        sopir = self.txt_sopir.text().strip().upper()
        if not sopir:
            return
        try:
            detail = db_service.ambil_detail_truk_jakarta_by_sopir(sopir, "JKT")
        except AttributeError:
            # Versi service lama masih menyediakan lookup berdasarkan nomor polisi;
            # jangan menghapus input manual bila lookup sopir belum ada.
            return
        except Exception:
            logger.exception("[Manifest Jakarta] Gagal membaca armada sopir %s.", sopir)
            return
        if not detail:
            return
        jenis, nopol, _sopir, keterangan = detail
        self._muat_referensi_armada_jakarta(jenis)
        if nopol:
            self.txt_no_pol.setText(str(nopol).upper())
        self.txt_keterangan.setText(str(keterangan or "").upper())

    def _bangun_tombol_manifest_jakarta(self):
        wadah = QWidget(self.panel_kiri)
        wadah.setFixedSize(120, 80)
        wadah.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(wadah)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.btn_simpan = QPushButton("Simpan Manifest Jakarta", wadah)
        self.btn_simpan.setMinimumWidth(110)
        self.btn_simpan.setMinimumHeight(36)
        self.btn_simpan.setObjectName("btnProsesManifestJakarta")
        self.btn_simpan.clicked.connect(self.simpan_manifest)
        layout.addWidget(self.btn_simpan, 0, Qt.AlignmentFlag.AlignHCenter)

        self.btn_batal = QPushButton("Batal", wadah)
        self.btn_batal.setMinimumWidth(98)
        self.btn_batal.setMinimumHeight(32)
        self.btn_batal.clicked.connect(self.batal_edit)
        self.btn_batal.hide()
        layout.addWidget(self.btn_batal, 0, Qt.AlignmentFlag.AlignHCenter)
        return wadah

    def _bangun_detail_manifest_jakarta(self, layout_kiri):
        self.wadah_detail_manifest = QWidget(self.panel_kiri)
        self.wadah_detail_manifest.setObjectName("wadahDetailManifest")
        self._konfigurasi_wadah_tetap(self.wadah_detail_manifest, 140)
        layout = QHBoxLayout(self.wadah_detail_manifest)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._bangun_card_armada_manifest()
        tombol = self._bangun_tombol_manifest_jakarta()
        layout.addWidget(self.card_armada_manifest, 6)
        layout.addWidget(tombol, 0, Qt.AlignmentFlag.AlignVCenter)
        layout_kiri.addWidget(self.wadah_detail_manifest, 0, Qt.AlignmentFlag.AlignTop)

    def _bangun_pencarian_resi_jakarta(self, layout_kiri):
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)
        self.txt_cari = QLineEdit(self.panel_kiri)
        self.txt_cari.setPlaceholderText(
            "Cari Resi, pengirim, penerima, atau tujuan..."
        )
        self.txt_cari.setClearButtonEnabled(True)
        self.txt_cari.textChanged.connect(self.filter_resi)
        toolbar.addWidget(self.txt_cari, 1)

        self.lbl_jumlah = QLabel("0 Resi dipilih", self.panel_kiri)
        toolbar.addWidget(self.lbl_jumlah)
        self.btn_refresh = QPushButton("Muat Ulang", self.panel_kiri)
        self.btn_refresh.clicked.connect(self.load_data_resi)
        toolbar.addWidget(self.btn_refresh)
        layout_kiri.addLayout(toolbar)

    def _bangun_tabel_resi_jakarta(self, layout_kiri):
        self.tabel_resi = QTableWidget(0, len(self.KOLOM_RESI), self.panel_kiri)
        self.tabel_resi.setHorizontalHeaderLabels(self.KOLOM_RESI)
        self.tabel_resi.setAlternatingRowColors(True)
        self.tabel_resi.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.tabel_resi.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.tabel_resi.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.tabel_resi.setWordWrap(False)
        self.tabel_resi.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.tabel_resi.setMouseTracking(False)
        self.tabel_resi.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.tabel_resi.setHorizontalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.tabel_resi.verticalHeader().setVisible(False)
        self.tabel_resi.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Fixed
        )
        self.tabel_resi.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        widths = (36, 125, 105, 150, 150, 125, 180, 70, 85, 85)
        for column, width in enumerate(widths):
            self.tabel_resi.setColumnWidth(column, width)
        tinggi_baris = max(18, int(self.tabel_resi.verticalHeader().defaultSectionSize()))
        self.tabel_resi.verticalScrollBar().setSingleStep(tinggi_baris * 3)
        self.tabel_resi.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        layout_kiri.addWidget(self.tabel_resi, 1)

    def _bangun_panel_histori_jakarta(self):
        self.panel_kanan = QWidget(self)
        self.panel_kanan.setMinimumWidth(260)
        self.panel_kanan.setMaximumWidth(520)
        layout = QVBoxLayout(self.panel_kanan)
        layout.setContentsMargins(6, 8, 8, 8)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.lbl_history_title = QLabel("Histori Manifest Jakarta")
        header.addWidget(self.lbl_history_title)
        header.addStretch(1)
        layout.addLayout(header)

        filter_layout = QHBoxLayout()
        filter_layout.setContentsMargins(0, 0, 0, 0)
        filter_layout.setSpacing(6)
        filter_layout.addWidget(QLabel("Tahun:"))
        self.cb_tahun_filter = QComboBox(self.panel_kanan)
        self.cb_tahun_filter.setMinimumWidth(88)
        self.cb_tahun_filter.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cb_tahun_filter.currentTextChanged.connect(self.load_histori)
        filter_layout.addWidget(self.cb_tahun_filter)

        self.txt_cari_histori = QLineEdit(self.panel_kanan)
        self.txt_cari_histori.setPlaceholderText("Cari manifest...")
        self.txt_cari_histori.setClearButtonEnabled(True)
        self.txt_cari_histori.textChanged.connect(
            lambda _text: self._filter_histori_timer.start()
        )
        filter_layout.addWidget(self.txt_cari_histori, 1)
        layout.addLayout(filter_layout)

        self.list_histori = QTreeWidget(self.panel_kanan)
        self.list_histori.setColumnCount(2)
        self.list_histori.setHeaderHidden(True)
        self.list_histori.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.list_histori.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        self.list_histori.itemDoubleClicked.connect(self._edit_dari_histori)
        self.list_histori.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.list_histori.customContextMenuRequested.connect(
            self.buka_menu_histori
        )
        layout.addWidget(self.list_histori, 1)

    def _tema_gelap_aktif(self):
        win = self.window()
        return bool(
            win and getattr(win, "current_theme", "light") == "dark"
        )


    def refresh_session_ui(self):
        """Muat data, master armada Jakarta, dan histori saat model Jakarta aktif."""
        if self._kode_cabang_aktif() != "JKT":
            return
        self._muat_referensi_armada_jakarta()
        self._perbarui_preview_nomor_manifest()
        self.load_data_resi()
        self.load_histori()
        self._terapkan_status_akses()

    def _perbarui_preview_nomor_manifest(self, *_args):
        """Jadwalkan pembacaan preview nomor tanpa menahan UI atau mereservasi nomor."""
        self._preview_no_manifest_generation += 1
        if self._timer_preview_no_manifest.isActive():
            self._timer_preview_no_manifest.stop()

        if self.is_edit_mode:
            self.lbl_nomor.setText(self.edit_manifest_id)
            return

        self.lbl_nomor.setText("Memuat preview...")
        self._timer_preview_no_manifest.start()

    def _request_preview_nomor_manifest(self):
        if self.is_edit_mode or self._sedang_menyimpan:
            return
        worker = NumberPreviewWorker(
            self._preview_no_manifest_generation,
            "MANIFEST",
            "JKT",
            tanggal=self.tanggal_manifest.date().toString("yyyy-MM-dd"),
        )
        worker.result_ready.connect(self._terima_preview_nomor_manifest)
        worker.error_occurred.connect(self._gagal_preview_nomor_manifest)
        worker.start()

    def _terima_preview_nomor_manifest(self, generation, nomor):
        if generation != self._preview_no_manifest_generation or self.is_edit_mode:
            return
        nomor = str(nomor or "").strip().upper()
        if nomor:
            self.lbl_nomor.setText(f"{nomor}")

    def _gagal_preview_nomor_manifest(self, generation, _pesan):
        if generation != self._preview_no_manifest_generation or self.is_edit_mode:
            return
        self.lbl_nomor.setText("Otomatis saat Simpan")


    def load_data_resi(self):
        if self._sedang_memuat or self._kode_cabang_aktif() != "JKT":
            return
        self._sedang_memuat = True
        signals = self.tabel_resi.blockSignals(True)
        self.tabel_resi.setUpdatesEnabled(False)
        try:
            rows = db_service.ambil_resi_untuk_manifest_jakarta(
                "JKT", self.is_edit_mode, self.edit_manifest_id
            ) or []
            self.tabel_resi.setRowCount(0)
            for data in rows:
                row_index = self.tabel_resi.rowCount()
                self.tabel_resi.insertRow(row_index)
                checked = bool(data[9])
                check_item = QTableWidgetItem("")
                check_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                check_item.setCheckState(
                    Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                )
                check_item.setData(self.ROLE_NO_RESI, str(data[0] or "").strip().upper())
                self.tabel_resi.setItem(row_index, self.KOL_CHECK, check_item)

                # Resi multi-baris tetap multi-baris seperti Buku Gudang:
                # kolom nama barang/koli/berat/cbm satu baris teks per rincian.
                rincian = (
                    data[10]
                    if len(data) > 10 and isinstance(data[10], list)
                    else []
                )
                kunci_rincian = {6: "nama_barang", 7: "koli", 8: "berat", 9: "cbm"}
                for col, raw in enumerate(data[:9], start=1):
                    if rincian and col in kunci_rincian:
                        value = "\n".join(
                            " ".join(
                                str(detail.get(kunci_rincian[col]) or "").split()
                            ) or "-"
                            for detail in rincian
                            if isinstance(detail, dict)
                        )
                    elif col == self.KOL_RESI:
                        value = str(raw or "")
                    elif col == 2:
                        value = format_tanggal_ke_ui(raw) if raw else ""
                    else:
                        value = str(raw if raw is not None else "")
                    item = QTableWidgetItem(value)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if col in (7, 8, 9):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
                    else:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
                    self.tabel_resi.setItem(row_index, col, item)
                if len(rincian) > 1:
                    base_height = max(
                        1, self.tabel_resi.verticalHeader().defaultSectionSize()
                    )
                    metrics = self.tabel_resi.fontMetrics()
                    line_pitch = metrics.lineSpacing() + max(
                        3, round(metrics.height() * 0.25)
                    )
                    self.tabel_resi.setRowHeight(
                        row_index,
                        base_height + (len(rincian) - 1) * line_pitch,
                    )
            self._filter_tabel_resi()
        except Exception as exc:
            logger.exception("[Manifest Jakarta] Gagal memuat Resi.")
            QMessageBox.critical(self, "Manifest Jakarta", f"Gagal memuat daftar Resi:\n{exc}")
        finally:
            self.tabel_resi.setUpdatesEnabled(True)
            self.tabel_resi.blockSignals(signals)
            self._sedang_memuat = False
            self._perbarui_jumlah_dipilih()
            self._terapkan_status_akses()

    def _filter_tabel_resi(self):
        keyword = str(self.txt_cari.text() or "").strip().casefold()
        for row in range(self.tabel_resi.rowCount()):
            values = [
                self.tabel_resi.item(row, col).text()
                for col in range(1, self.tabel_resi.columnCount())
                if self.tabel_resi.item(row, col) is not None
            ]
            self.tabel_resi.setRowHidden(
                row, bool(keyword) and keyword not in " ".join(values).casefold()
            )

    def filter_resi(self, _text=None):
        self._filter_tabel_resi()

    def _perbarui_jumlah_dipilih(self, *_args):
        jumlah = 0
        for row in range(self.tabel_resi.rowCount()):
            item = self.tabel_resi.item(row, self.KOL_CHECK)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                jumlah += 1
        self.lbl_jumlah.setText(f"{jumlah} Resi dipilih")

    def refresh_tahun_filter(self, rows=None):
        """Isi pilihan tahun dari histori tanpa memicu reload berulang."""
        if rows is None:
            rows = db_service.ambil_histori_manifest_jakarta("JKT") or []
        years = sorted(
            {
                str(row[1] or "")[:4]
                for row in rows
                if len(row) > 1 and str(row[1] or "")[:4].isdigit()
            },
            reverse=True,
        )
        previous = self.cb_tahun_filter.currentText().strip()
        current_year = str(QDate.currentDate().year())
        blocked = self.cb_tahun_filter.blockSignals(True)
        try:
            self.cb_tahun_filter.clear()
            self.cb_tahun_filter.addItem("Semua")
            self.cb_tahun_filter.addItems(years)
            preferred = previous if previous in years or previous == "Semua" else (
                current_year if current_year in years else "Semua"
            )
            index = self.cb_tahun_filter.findText(
                preferred, Qt.MatchFlag.MatchFixedString
            )
            self.cb_tahun_filter.setCurrentIndex(max(0, index))
        finally:
            self.cb_tahun_filter.blockSignals(blocked)

    def _judul_grup_histori(self, tanggal_raw, tahun_terpilih):
        raw = str(tanggal_raw or "").strip()
        try:
            tanggal = QDate.fromString(raw[:10], "yyyy-MM-dd")
        except Exception:
            tanggal = QDate()
        if not tanggal.isValid():
            return "Tanggal Tidak Diketahui"
        nama_bulan = self.NAMA_BULAN.get(tanggal.month(), "Tidak Diketahui")
        if str(tahun_terpilih or "").strip() == "Semua":
            return f"{nama_bulan} {tanggal.year()}"
        return nama_bulan

    def load_histori(self):
        if self._kode_cabang_aktif() != "JKT":
            return
        updates_enabled = self.list_histori.updatesEnabled()
        self.list_histori.setUpdatesEnabled(False)
        self._filter_histori_timer.stop()
        try:
            rows = db_service.ambil_histori_manifest_jakarta("JKT") or []
            self.refresh_tahun_filter(rows)
            year_filter = self.cb_tahun_filter.currentText().strip()
            if year_filter and year_filter != "Semua":
                rows = [
                    row for row in rows
                    if str(row[1] or "")[:4] == year_filter
                ]

            self.list_histori.clear()
            parents = {}
            is_dark = self._tema_gelap_aktif()
            font_date, color_date = get_manifest_history_date_appearance(is_dark)
            brush_date = QBrush(color_date)
            for row in rows:
                manifest_id = str(row[0] or "").strip().upper()
                tanggal_raw = str(row[1] or "").strip()
                jumlah_resi = int(row[2] or 0) if len(row) > 2 else 0
                if not manifest_id:
                    continue
                group_title = self._judul_grup_histori(
                    tanggal_raw, year_filter
                )
                parent = parents.get(group_title)
                if parent is None:
                    parent = QTreeWidgetItem(self.list_histori)
                    parent.setText(0, group_title)
                    parents[group_title] = parent

                child = QTreeWidgetItem(parent)
                child.setText(0, format_tanggal_ke_ui(tanggal_raw) if tanggal_raw else "-")
                child.setFont(0, font_date)
                child.setForeground(0, brush_date)
                child.setText(1, f"{manifest_id} ({jumlah_resi} Resi)")
                child.setData(0, self.ROLE_MANIFEST_ID, manifest_id)
                child.setData(
                    0,
                    self.ROLE_SEARCH_TEXT,
                    " ".join((manifest_id, tanggal_raw, child.text(0), child.text(1))).casefold(),
                )

            current_month_title = self._judul_grup_histori(
                QDate.currentDate().toString("yyyy-MM-dd"), year_filter
            )
            for title, parent in parents.items():
                parent.setExpanded(title == current_month_title)
            self.filter_histori(self.txt_cari_histori.text())
        except Exception as exc:
            logger.exception("[Manifest Jakarta] Gagal memuat histori.")
            QMessageBox.critical(
                self, "Manifest Jakarta", f"Gagal memuat histori:\n{exc}"
            )
        finally:
            self.list_histori.setUpdatesEnabled(updates_enabled)
            self.list_histori.viewport().update()


    def filter_histori(self, text=None):
        keyword = str(
            text if text is not None else self.txt_cari_histori.text()
        ).strip().casefold()
        for index_parent in range(self.list_histori.topLevelItemCount()):
            parent = self.list_histori.topLevelItem(index_parent)
            parent_visible = False
            for index_child in range(parent.childCount()):
                child = parent.child(index_child)
                haystack = str(
                    child.data(0, self.ROLE_SEARCH_TEXT) or ""
                )
                visible = not keyword or keyword in haystack
                child.setHidden(not visible)
                parent_visible = parent_visible or visible
            parent.setHidden(not parent_visible)
            if keyword and parent_visible:
                parent.setExpanded(True)


    def _edit_dari_histori(self, item, _column=0):
        # Perilaku sama seperti Manifest Surabaya: klik dua kali membuka preview.
        if item is not None and item.parent() is not None:
            self.preview_manifest(item)


    def buka_menu_histori(self, pos):
        item = self.list_histori.itemAt(pos)
        if item is None or item.parent() is None:
            return
        manifest_id = str(
            item.data(0, self.ROLE_MANIFEST_ID) or ""
        ).strip().upper()
        if not manifest_id:
            return
        menu = QMenu(self)
        styles = get_manifest_styles(self._tema_gelap_aktif(), self.is_edit_mode)
        menu.setStyleSheet(styles["menu_histori"])
        action_preview = menu.addAction("Preview")
        action_edit = menu.addAction("Edit")
        action_edit.setEnabled(not self._branch_view_only())
        action = menu.exec(self.list_histori.viewport().mapToGlobal(pos))
        if action == action_preview:
            self.preview_manifest(item)
        elif action == action_edit:
            self.mulai_edit_manifest(manifest_id)


    def preview_manifest(self, item):
        if item is None:
            return
        manifest_id = str(
            item.data(0, self.ROLE_MANIFEST_ID) or ""
        ).strip().upper()
        if not manifest_id:
            return
        try:
            header = next(
                (
                    data for data in db_service.ambil_histori_manifest_jakarta("JKT")
                    if str(data[0] or "").upper() == manifest_id
                ),
                None,
            )
            if header is None:
                QMessageBox.warning(self, "Manifest Jakarta", "Manifest tidak ditemukan.")
                return
            items = db_service.ambil_resi_detail_by_manifest_jakarta(
                manifest_id, "JKT"
            ) or []
            armada = db_service.ambil_detail_truk_manifest_jakarta(manifest_id, "JKT")
            if armada:
                no_polisi, nama_sopir, jenis_truk, ket_truk = armada
                armada_text = " - ".join(
                    bagian for bagian in (
                        str(jenis_truk or "").strip(),
                        str(no_polisi or "").strip(),
                        str(nama_sopir or "").strip(),
                    ) if bagian
                )
                if ket_truk:
                    armada_text = f"{armada_text} ({ket_truk})" if armada_text else str(ket_truk)
            else:
                armada_text = "FORWARDING JAKARTA KE SURABAYA"
            payload = {
                "no_manifest": manifest_id,
                "armada": armada_text or "FORWARDING JAKARTA KE SURABAYA",
                "note_manifest": "FORWARDING JAKARTA KE SURABAYA",
                "tanggal": format_tanggal_ke_ui(header[1]) if header[1] else "-",
                "items": items,
            }
            cetak_manifest_ke_printer(payload, self)
        except Exception as exc:
            logger.exception("[Manifest Jakarta] Gagal menyiapkan preview.")
            QMessageBox.critical(self, "Preview Manifest", str(exc))



    def _snapshot_unsaved_manifest_state(self):
        """Snapshot pilihan Resi dan metadata form untuk mendeteksi draft Jakarta."""
        pilihan = []
        for row in range(self.tabel_resi.rowCount()):
            item = self.tabel_resi.item(row, self.KOL_CHECK)
            if item is None or item.checkState() != Qt.CheckState.Checked:
                continue
            nomor = str(item.data(self.ROLE_NO_RESI) or "").strip().upper()
            if nomor:
                pilihan.append(nomor)

        jenis_truk = (
            self.cb_jenis_truk.currentText().strip()
            if self.cb_jenis_truk.currentIndex() > 0 else ""
        )
        return (
            tuple(sorted(pilihan)),
            self.tanggal_manifest.date().toString("yyyy-MM-dd"),
            jenis_truk.upper(),
            self.txt_jenis_truk_lain.text().strip().upper(),
            self.txt_no_pol.text().strip().upper(),
            self.txt_sopir.text().strip().upper(),
            self.txt_keterangan.text().strip().upper(),
            bool(self.is_edit_mode),
            str(self.edit_manifest_id or "").strip().upper(),
        )

    def get_unsaved_changes(self):
        """Ringkasan draft Manifest Jakarta yang belum disimpan."""
        if self._sedang_menyimpan:
            return ["Proses penyimpanan Manifest Jakarta masih berlangsung."]
        baseline = getattr(self, "_unsaved_manifest_baseline", None)
        if baseline is None or self._snapshot_unsaved_manifest_state() == baseline:
            return []
        nomor = str(self.edit_manifest_id or "").strip().upper()
        if self.is_edit_mode and nomor:
            return [f"Perubahan Manifest Jakarta {nomor} belum disimpan."]
        return ["Draft Manifest Jakarta (pilihan Resi atau armada) belum disimpan."]

    def mulai_edit_manifest(self, manifest_id):
        manifest_id = str(manifest_id or "").strip().upper()
        if not manifest_id or self._branch_view_only():
            return
        row = next(
            (
                data for data in db_service.ambil_histori_manifest_jakarta("JKT")
                if str(data[0] or "").upper() == manifest_id
            ),
            None,
        )
        if row is None:
            QMessageBox.warning(self, "Edit Manifest", "Manifest tidak ditemukan.")
            return
        tanggal = QDate.fromString(str(row[1] or ""), "yyyy-MM-dd")
        if tanggal.isValid():
            self.tanggal_manifest.setDate(tanggal)
        self._preview_no_manifest_generation += 1
        if self._timer_preview_no_manifest.isActive():
            self._timer_preview_no_manifest.stop()
        self.is_edit_mode = True
        self.edit_manifest_id = manifest_id
        self.lbl_nomor.setText(manifest_id)
        armada = db_service.ambil_detail_truk_manifest_jakarta(manifest_id, "JKT")
        if armada:
            no_polisi, nama_sopir, jenis_truk, ket_truk = armada
            self._muat_referensi_armada_jakarta(jenis_truk)
            self.txt_no_pol.setText(str(no_polisi or "").upper())
            self.txt_sopir.setText(str(nama_sopir or "").upper())
            self.txt_keterangan.setText(str(ket_truk or "").upper())
        else:
            self._kosongkan_input_armada_jakarta()
        self.btn_simpan.setText("Simpan Perubahan")
        self.btn_batal.show()
        self.lbl_title.setText(f"Edit Manifest Jakarta — {manifest_id}")
        self._terapkan_status_akses()
        self.sesuaikan_tema_lokal()
        self.load_data_resi()
        self._unsaved_manifest_baseline = self._snapshot_unsaved_manifest_state()


    def _buat_payload_armada_jakarta(self):
        jenis = self._ambil_jenis_truk_manifest()
        no_polisi = self.txt_no_pol.text().strip().upper()
        nama_sopir = self.txt_sopir.text().strip().upper()
        ket_truk = self.txt_keterangan.text().strip().upper()
        ada_detail = any((jenis, no_polisi, nama_sopir, ket_truk))
        if ada_detail and not no_polisi:
            QMessageBox.warning(
                self,
                "Detail Armada",
                "Nomor polisi wajib diisi agar armada Jakarta tersimpan pada master Truk Jakarta.",
            )
            self.txt_no_pol.setFocus()
            return None
        if ada_detail and not jenis:
            QMessageBox.warning(
                self, "Detail Armada", "Pilih jenis truk atau gunakan pilihan Lainnya... ."
            )
            self.cb_jenis_truk.setFocus()
            return None
        return {
            "no_polisi": no_polisi,
            "nama_sopir": nama_sopir,
            "jenis_truk": jenis,
            "ket_truk": ket_truk,
        }

    def _kosongkan_input_armada_jakarta(self):
        self.cb_jenis_truk.setCurrentIndex(0)
        self.txt_jenis_truk_lain.clear()
        self.txt_no_pol.clear()
        self.txt_sopir.clear()
        self.txt_keterangan.clear()

    def simpan_manifest(self):
        if self._sedang_menyimpan or self._branch_view_only():
            return
        pilihan = []
        for row in range(self.tabel_resi.rowCount()):
            item = self.tabel_resi.item(row, self.KOL_CHECK)
            nomor = str(item.data(self.ROLE_NO_RESI) or "").strip().upper() if item else ""
            if item and item.checkState() == Qt.CheckState.Checked and nomor:
                pilihan.append(nomor)
        if not pilihan:
            QMessageBox.warning(self, "Manifest Jakarta", "Pilih minimal satu Resi.")
            return

        tanggal = self.tanggal_manifest.date().toString("yyyy-MM-dd")
        self._sedang_menyimpan = True
        self.btn_simpan.setEnabled(False)
        try:
            payload_armada = self._buat_payload_armada_jakarta()
            if payload_armada is None:
                return
            sukses, hasil = db_service.simpan_atau_update_manifest_jakarta(
                self.edit_manifest_id,
                "JKT",
                pilihan,
                self.is_edit_mode,
                tanggal,
                truk_payload=payload_armada,
            )
            if not sukses and isinstance(hasil, dict) and hasil.get("requires_confirmation"):
                rincian = hasil["requires_confirmation"]
                lines = [
                    f"{entry['no_resi']} sudah masuk Manifest Surabaya {entry['manifest_surabaya_id']}"
                    for entry in rincian
                ]
                pesan = (
                    "Resi berikut sudah tercantum pada Manifest Surabaya. Jika dikeluarkan dari "
                    "Manifest Jakarta, Resi tersebut juga akan otomatis dikeluarkan dari Manifest Surabaya:\n\n"
                    + "\n".join(lines)
                    + "\n\nLanjutkan penyimpanan?"
                )
                jawaban = QMessageBox.question(
                    self,
                    "Konfirmasi Pengeluaran Resi",
                    pesan,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if jawaban == QMessageBox.StandardButton.Yes:
                    sukses, hasil = db_service.simpan_atau_update_manifest_jakarta(
                        self.edit_manifest_id,
                        "JKT",
                        pilihan,
                        self.is_edit_mode,
                        tanggal,
                        konfirmasi_tarik_dari_surabaya=True,
                        truk_payload=payload_armada,
                    )
                else:
                    return
            if not sukses:
                QMessageBox.warning(self, "Manifest Tidak Disimpan", str(hasil))
                return

            QMessageBox.information(
                self,
                "Manifest Jakarta",
                f"Manifest {hasil} berhasil disimpan.",
            )
            self.reset_form()
            self.load_data_resi()
            self.load_histori()
            self._unsaved_manifest_baseline = self._snapshot_unsaved_manifest_state()
        except Exception as exc:
            logger.exception("[Manifest Jakarta] Gagal menyimpan Manifest.")
            QMessageBox.critical(self, "Manifest Jakarta", f"Gagal menyimpan Manifest:\n{exc}")
        finally:
            self._sedang_menyimpan = False
            self._terapkan_status_akses()

    def batal_edit(self):
        if self._branch_view_only():
            return
        self.reset_form()
        self.load_data_resi()
        self._unsaved_manifest_baseline = self._snapshot_unsaved_manifest_state()

    def reset_form(self):
        self.is_edit_mode = False
        self.edit_manifest_id = ""
        self.tanggal_manifest.setDate(QDate.currentDate())
        self._kosongkan_input_armada_jakarta()
        self._perbarui_preview_nomor_manifest()
        self.lbl_title.setText("Manifest Pengiriman Jakarta")
        self.btn_simpan.setText("Simpan Manifest Jakarta")
        self.btn_batal.hide()
        self._terapkan_status_akses()
        self.sesuaikan_tema_lokal()


    def sesuaikan_tema_lokal(self):
        """Gunakan token tema dan komposisi style yang sama dengan Manifest Surabaya."""
        is_dark = self._tema_gelap_aktif()
        styles = get_manifest_styles(is_dark, self.is_edit_mode)
        theme = THEME_COLORS["dark" if is_dark else "light"]
        ui = theme["ui"]
        palette = theme["palette"]

        self.panel_kiri.setStyleSheet(styles["panel_kiri"])
        self.panel_kanan.setStyleSheet(styles["panel_kanan"])
        self.lbl_title.setStyleSheet(styles["lbl_title"])
        self.lbl_history_title.setStyleSheet(styles["lbl_history_title"])
        self.lbl_tanggal_manifest.setStyleSheet(styles["label_header"])
        self.lbl_no_manifest.setStyleSheet(styles["lbl_no_manifest"])
        self.lbl_nomor.setStyleSheet(styles["txt_no_manifest"])
        self.card_armada_manifest.setStyleSheet(styles["card_manifest"])
        self.btn_simpan.setStyleSheet(styles["btn_proses"])
        self.list_histori.setStyleSheet(styles["list_histori"])
        self.tabel_resi.setStyleSheet(get_table_styles(is_dark))

        self.tanggal_manifest.setStyleSheet(
            f"""
            QDateEdit {{
                color: {ui['text_primary']};
                background-color: {ui['field_background']};
                border: 1px solid {ui['field_border']};
                border-radius: 4px;
                padding: 4px 8px;
            }}
            QDateEdit:disabled {{ color: {ui['text_disabled']}; }}
            """
        )
        self.txt_cari.setStyleSheet(styles["style_input"])
        self.txt_cari_histori.setStyleSheet(styles["style_input"])
        self.cb_tahun_filter.setStyleSheet(
            f"QComboBox {{ color: {ui['text_primary']}; background: {ui['field_background']}; "
            f"border: 1px solid {ui['field_border']}; padding: 5px; border-radius: 4px; }}"
        )
        self.btn_refresh.setStyleSheet(
            f"QPushButton {{ color: {ui['text_primary']}; background: {palette['button']}; "
            f"border: 1px solid {ui['field_border']}; padding: 7px 12px; border-radius: 6px; }}"
        )
        for label in (
            self.lbl_input_truk, self.lbl_input_sopir, self.lbl_input_keterangan,
        ):
            label.setStyleSheet(styles["label_input"])

        atur_tinggi_input((
            self.tanggal_manifest, self.txt_cari, self.txt_cari_histori,
            self.cb_tahun_filter, self.cb_jenis_truk, self.txt_jenis_truk_lain,
            self.txt_no_pol, self.txt_sopir, self.txt_keterangan,
        ))
        terapkan_style_input_global(self, is_dark)
        self.tabel_resi.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        self.list_histori.viewport().update()


    def ekspor_manifest_excel(self):
        QMessageBox.information(
            self,
            "Ekspor Manifest",
            "Ekspor khusus Manifest Jakarta belum tersedia. Manifest tetap dapat dicetak melalui Preview histori.",
        )
