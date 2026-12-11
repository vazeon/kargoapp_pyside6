# tabs/tab_manifest_penagihan.py
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from bisect import bisect_right
from decimal import Decimal, InvalidOperation

from PySide6.QtCore import QDate, QRect, QSettings, QTimer, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QMenu,
    QTableWidget,
    QTableWidgetItem,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QVBoxLayout,
    QApplication,
    QWidget,
)

from config import CURRENT_SESSION
import services.database_service as db_service
from utils.date_ind_format import format_tanggal_ke_ui
from utils.number_formatters import format_ke_rupiah
from utils.typography import (
    APPLICATION_NAME,
    ORGANIZATION_NAME,
    konversi_style_font_ke_point,
    get_fixed_font_sizes,
    get_font_weights,
)
from themes.modules.buku_gudang import (
    get_buku_gudang_styles,
    get_buku_gudang_menu_style,
)
from utils.smooth_scroll_helper import pasang_scroll_halus
from utils.frozen_table_helper import FrozenTableWidget
from utils.mixins import ZoomTableMixin
from utils.input_style_helper import terapkan_style_input_global
from utils import zoom as zoom_helper
from utils.table_helper import (
    get_table_row_background_color,
    setup_tabel_modern,
    terapkan_tema_tabel,
)


KOLOM = (
    "KODE", "RESI", "PENGIRIM", "PENERIMA", "TUJUAN", "JENIS PAKET",
    "KOLI", "KG/M3", "TAGIHAN", "INVOICE", "PAYMENT", "SJB",
)
KOLOM_DATA_PENAGIHAN = {
    # Dipertahankan hanya untuk membersihkan override lama setelah detail
    # KG/M³ diperbarui dari popup. SJB tidak lagi menjadi kolom edit.
    7: "kg_m3_manual",
}
NAMA_BULAN = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)
WARNA_GRUP = "#E8F0FF"
WARNA_TOTAL = "#FFF2CC"

_FONT_WEIGHTS = get_font_weights()


class _DelegateZebraResi(QStyledItemDelegate):
    """Zebra Resi plus outline grup yang konsisten pada kedua view tabel.

    Semua marker disimpan pada item kolom KODE. Tabel utama dan frozen view
    berbagi model, sehingga pola zebra dan garis pembatas grup selalu sama
    tanpa membuat salinan item.
    """

    ROLE_ZEBRA_RESI = int(Qt.ItemDataRole.UserRole) + 47
    ROLE_GROUP_BORDER = int(Qt.ItemDataRole.UserRole) + 48
    ROLE_GROUP_TOP = int(Qt.ItemDataRole.UserRole) + 49
    ROLE_GROUP_BOTTOM = int(Qt.ItemDataRole.UserRole) + 50
    ROLE_GROUP_HEADER = int(Qt.ItemDataRole.UserRole) + 51
    ROLE_GROUP_COLOR_INDEX = int(Qt.ItemDataRole.UserRole) + 52
    GROUP_OUTLINE_WIDTH = 1.0

    # Siklus warna 6 grup. Format setiap entri: outline, latar judul, teks.
    # Warna latar tetap pastel/netral; hanya outline dan aksen yang lebih tegas.
    PALETTE_LIGHT = (
        ("#4F83CC", "#EAF1FC", "#234E91"),  # Ocean Blue
        ("#36A6A0", "#E8F6F4", "#17645F"),  # Teal
        ("#D69E36", "#FCF4E5", "#865B13"),  # Amber
        ("#8A70C2", "#F0ECFA", "#58448B"),  # Soft Purple
        ("#B65386", "#F8EAF1", "#87365E"),  # Berry
        ("#92964F", "#F2F3E5", "#5F642B"),  # Moss Olive
    )
    PALETTE_DARK = (
        ("#79A9F2", "#263B52", "#DBEAFE"),  # Ocean Blue
        ("#63C6BE", "#203D3B", "#C8F3EF"),  # Teal
        ("#E6B85C", "#473A24", "#F8E7BD"),  # Amber
        ("#B09AE8", "#352D49", "#E9E1FF"),  # Soft Purple
        ("#D887B1", "#462B3B", "#F7DDEA"),  # Berry
        ("#B9C27B", "#3A4029", "#EDF2C9"),  # Moss Olive
    )

    def __init__(self, parent=None, *, is_dark=False):
        super().__init__(parent)
        self._base_brush = QBrush()
        self._alternate_brush = QBrush()
        self._group_styles = []
        self.set_theme(is_dark)

    @classmethod
    def palet_warna_grup(cls, is_dark):
        """Kembalikan siklus warna sesuai tema aplikasi."""
        return cls.PALETTE_DARK if is_dark else cls.PALETTE_LIGHT

    @classmethod
    def jumlah_warna_grup(cls):
        return len(cls.PALETTE_LIGHT)

    @classmethod
    def gaya_warna_grup(cls, is_dark, group_index):
        palette = cls.palet_warna_grup(bool(is_dark))
        outline_hex, background_hex, text_hex = palette[
            int(group_index) % len(palette)
        ]
        return {
            "outline": QColor(outline_hex),
            "background": QColor(background_hex),
            "text": QColor(text_hex),
        }

    def set_theme(self, is_dark):
        self._base_brush = QBrush(get_table_row_background_color(is_dark, False))
        self._alternate_brush = QBrush(get_table_row_background_color(is_dark, True))
        self._group_styles = []
        for outline_hex, background_hex, text_hex in self.palet_warna_grup(is_dark):
            outline = QColor(outline_hex)
            outline_pen = QPen(outline, self.GROUP_OUTLINE_WIDTH)
            outline_pen.setCosmetic(True)
            self._group_styles.append({
                "background": QBrush(QColor(background_hex)),
                "text": QColor(text_hex),
                "accent": outline,
                "outline_pen": outline_pen,
            })
        view = self.parent()
        if view is not None:
            try:
                view.viewport().update()
            except RuntimeError:
                pass

    def paint(self, painter, option, index):
        styled_option = QStyleOptionViewItem(option)
        self.initStyleOption(styled_option, index)

        item_kode = index.sibling(index.row(), 0)
        marker = item_kode.data(self.ROLE_ZEBRA_RESI)
        color_index = item_kode.data(self.ROLE_GROUP_COLOR_INDEX)
        try:
            color_index = int(color_index) % len(self._group_styles)
        except (TypeError, ValueError):
            color_index = 0
        group_style = self._group_styles[color_index]
        is_selected = bool(
            styled_option.state & QStyle.StateFlag.State_Selected
        )
        is_group_header = bool(item_kode.data(self.ROLE_GROUP_HEADER))
        if not is_selected:
            if is_group_header:
                styled_option.backgroundBrush = group_style["background"]
                styled_option.palette.setColor(
                    QPalette.ColorRole.Text, group_style["text"]
                )
                styled_option.palette.setColor(
                    QPalette.ColorRole.WindowText, group_style["text"]
                )
            elif marker is not None:
                styled_option.backgroundBrush = (
                    self._alternate_brush if bool(marker) else self._base_brush
                )

        widget = styled_option.widget
        if is_group_header:
            # Gambar bidang judul langsung agar warna grup tidak ditimpa QSS.
            group_brush = group_style["background"]
            group_text = group_style["text"]
            if is_selected:
                group_brush = QBrush(
                    styled_option.palette.color(QPalette.ColorRole.Highlight)
                )
                group_text = styled_option.palette.color(
                    QPalette.ColorRole.HighlightedText
                )

            rect = QRect(styled_option.rect)
            painter.save()
            painter.fillRect(rect, group_brush)

            # Aksen vertikal hanya pada awal area judul (kolom PENGIRIM).
            # Frozen KODE/RESI menerima warna latar yang sama tanpa aksen ganda.
            if index.column() == 2 and rect.width() > 8 and rect.height() > 8:
                painter.fillRect(
                    QRect(rect.left() + 2, rect.top() + 4, 4, rect.height() - 8),
                    group_style["accent"],
                )
                if styled_option.text:
                    painter.setFont(styled_option.font)
                    painter.setPen(group_text)
                    text_rect = rect.adjusted(12, 0, -5, 0)
                    painter.drawText(
                        text_rect,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        styled_option.text,
                    )
            painter.restore()
        else:
            style = widget.style() if widget is not None else QApplication.style()
            style.drawControl(
                QStyle.ControlElement.CE_ItemViewItem,
                styled_option,
                painter,
                widget,
            )

        # Gambar outline setelah isi sel agar garis tetap terlihat pada zebra
        # maupun ketika salah satu baris di dalam grup sedang dipilih.
        if not bool(item_kode.data(self.ROLE_GROUP_BORDER)):
            return
        rect = styled_option.rect
        if rect.width() <= 2 or rect.height() <= 2:
            return

        left = rect.left() + 1
        right = rect.right() - 1
        top = rect.top() + 1
        bottom = rect.bottom() - 1
        model = index.model()
        view = self.parent()
        if view is None:
            view = styled_option.widget
        try:
            column_span = max(1, int(view.columnSpan(index.row(), index.column())))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            column_span = 1
        last_column_in_cell = index.column() + column_span - 1
        is_last_column = (
            model is not None and last_column_in_cell == model.columnCount() - 1
        )

        painter.save()
        painter.setPen(group_style["outline_pen"])
        if bool(item_kode.data(self.ROLE_GROUP_TOP)):
            painter.drawLine(left, top, right, top)
        if bool(item_kode.data(self.ROLE_GROUP_BOTTOM)):
            painter.drawLine(left, bottom, right, bottom)
        if index.column() == 0:
            painter.drawLine(left, top, left, bottom)
        if is_last_column:
            painter.drawLine(right, top, right, bottom)
        painter.restore()


class _TabelManifestPenagihan(FrozenTableWidget):
    """QTableWidget dengan frozen columns global dan resize callback terkoalesensi."""

    RESIZE_SYNC_INTERVAL_MS = 16

    def __init__(self, *args, **kwargs):
        # KODE dan RESI dibekukan oleh helper bersama. Model dan selection
        # model dipakai bersama oleh tabel utama dan frozen view.
        super().__init__(2, None, None, *args, **kwargs)
        self._callback_resize = None
        self._resize_sync_timer = QTimer(self)
        self._resize_sync_timer.setSingleShot(True)
        self._resize_sync_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resize_sync_timer.setInterval(self.RESIZE_SYNC_INTERVAL_MS)
        self._resize_sync_timer.timeout.connect(self._jalankan_callback_resize)

    def _jadwalkan_callback_resize(self):
        callback = self._callback_resize
        if callable(callback) and not self._resize_sync_timer.isActive():
            self._resize_sync_timer.start()

    def _jalankan_callback_resize(self):
        callback = self._callback_resize
        if callable(callback):
            callback()

    def setSpan(self, row, column, row_span, column_span):
        """Jaga span yang menyentuh KODE/RESI tetap sama pada frozen view."""
        super().setSpan(row, column, row_span, column_span)
        frozen = getattr(self, "frozen_table", None)
        frozen_cols = int(getattr(self, "frozen_cols", 0) or 0)
        if frozen is None or column < 0 or column >= frozen_cols:
            return
        visible_span = min(column + column_span, frozen_cols) - column
        if visible_span > 0:
            frozen.setSpan(row, column, row_span, visible_span)

    def clearSpans(self):
        super().clearSpans()
        frozen = getattr(self, "frozen_table", None)
        if frozen is not None:
            frozen.clearSpans()

    def setRowCount(self, count):
        super().setRowCount(count)
        # QTableView menyimpan metadata span per-view. Ketika tabel dibangun
        # ulang dari nol, bersihkan span lama pada view beku juga.
        frozen = getattr(self, "frozen_table", None)
        if frozen is not None and int(count) == 0:
            frozen.clearSpans()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._jadwalkan_callback_resize()


class TabManifestPenagihan(QWidget, ZoomTableMixin):
    """Tampilan tagihan kantor yang dikelompokkan vertikal per keberangkatan."""

    SETTINGS_ORGANIZATION = "EkspedisiApp"
    SETTINGS_APPLICATION = "TabManifestPenagihan"
    SETTINGS_KEY_LEBAR_KOLOM = "lebar_kolom_manifest_penagihan_v1"
    DEFAULT_LEBAR_KOLOM = (82, 115, 220, 220, 130, 240, 90, 120, 135, 110, 245, 120)
    MIN_LEBAR_KOLOM = 20
    MAX_LEBAR_KOLOM = 2000

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sedang_menerapkan_zoom = False
        self._timer_simpan_lebar_kolom = QTimer(self)
        self._timer_simpan_lebar_kolom.setSingleShot(True)
        self._timer_simpan_lebar_kolom.setInterval(300)
        self._timer_simpan_lebar_kolom.timeout.connect(
            self._simpan_lebar_kolom_tertunda
        )
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._simpan_lebar_kolom_tertunda)
        self._row_resi_by_table_row: dict[int, str] = {}
        self._table_row_by_resi: dict[str, int] = {}
        self._item_data_by_resi: dict[str, dict] = {}
        self._groups: list[dict] = []
        self._group_title_by_table_row: dict[int, str] = {}
        # Cache indeks grup supaya pembaruan sticky header tidak memindai semua grup
        # setiap kali scrollbar bergerak.
        self._group_row_indices: list[int] = []
        self._scroll_halus = None
        self._sedang_memuat = False
        self._branch_access_mode = "FULL"
        self._bangun_ui()
        self.refresh_session_ui()

    @staticmethod
    def _kode_cabang_aktif() -> str:
        return str(CURRENT_SESSION.get("kode_cabang") or "PUSAT").strip().upper()

    def _bangun_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        baris_filter = QHBoxLayout()
        baris_filter.setSpacing(8)
        self.lbl_judul = QLabel("Manifest Penagihan", self)
        baris_filter.addWidget(self.lbl_judul)

        # Gunakan tombol dropdown dan gaya yang sama dengan filter Buku Gudang.
        tahun_sekarang = datetime.now().year
        self.btn_tahun = QPushButton(str(tahun_sekarang), self)
        self.btn_tahun.setFixedSize(90, 30)
        self.btn_tahun.setToolTip("Pilih tahun keberangkatan")
        self.menu_tahun = QMenu(self)
        self.btn_tahun.setMenu(self.menu_tahun)
        self._bangun_menu_tahun()
        baris_filter.addWidget(self.btn_tahun)

        self.btn_bulan = QPushButton(NAMA_BULAN[datetime.now().month - 1], self)
        self.btn_bulan.setFixedSize(115, 30)
        self.btn_bulan.setToolTip("Pilih bulan keberangkatan")
        self.menu_bulan = QMenu(self)
        self.btn_bulan.setMenu(self.menu_bulan)
        self._bangun_menu_bulan()
        baris_filter.addWidget(self.btn_bulan)

        self.lbl_ringkasan = QLabel("Belum ada data")
        self.lbl_ringkasan.setWordWrap(True)
        baris_filter.addWidget(self.lbl_ringkasan, 1)

        self.btn_refresh = QPushButton("Perbarui")
        self.btn_refresh.setToolTip("Muat ulang data manifest dan tagihan")
        self.btn_refresh.clicked.connect(self.refresh_session_ui)
        baris_filter.addWidget(self.btn_refresh)

        self.btn_export = QPushButton("Ekspor Excel")
        self.btn_export.setToolTip(
            "Ekspor seluruh tahun yang dipilih ke satu workbook dengan worksheet Januari–Desember"
        )
        self.btn_export.clicked.connect(self.ekspor_excel)
        baris_filter.addWidget(self.btn_export)
        layout.addLayout(baris_filter)

        self.tabel = _TabelManifestPenagihan(self)
        # Tetapkan jumlah kolom setelah FrozenTableWidget selesai dibuat agar
        # helper dapat menyembunyikan kolom non-beku pada view bayangannya.
        self.tabel.setColumnCount(len(KOLOM))
        self.tabel.setHorizontalHeaderLabels(KOLOM)
        # Pakai konfigurasi perilaku dan gaya tabel bersama sebagai baseline.
        setup_tabel_modern(
            self.tabel,
            row_height=27,
            stretch_last_column=False,
            hide_row_numbers=True,
        )
        # setup_tabel_modern sudah mengatur seleksi baris, mode single-select,
        # scrolling per-pixel, zebra, header wrapping, serta header vertikal.
        # Override yang tersisa di sini memang khusus untuk Manifest Penagihan.
        # Pengeditan hanya melalui menu konteks agar double-click tidak mengubah data.
        self.tabel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabel.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.tabel.setWordWrap(False)
        self.tabel.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.tabel.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tabel.setSortingEnabled(False)
        self.tabel.itemChanged.connect(self._simpan_perubahan_sel)
        self.tabel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabel.customContextMenuRequested.connect(
            lambda posisi: self._tampilkan_menu_konteks(posisi, self.tabel)
        )

        # Pulihkan lebar kolom yang terakhir dipilih pengguna. Nilai disimpan
        # sebagai lebar dasar (sebelum zoom), sehingga tetap konsisten saat level
        # zoom berubah dan tetap sinkron dengan frozen KODE/RESI.
        self.load_lebar_kolom(self.tabel)
        self.tabel.horizontalHeader().sectionResized.connect(
            self.jadwalkan_simpan_lebar_kolom
        )
        self.tabel.frozen_table.horizontalHeader().sectionResized.connect(
            self.jadwalkan_simpan_lebar_kolom
        )
        self.tabel.setMinimumHeight(240)

        # Sticky group header ditempatkan di viewport tabel, tepat setelah
        # kolom beku KODE/RESI. Header muncul ketika baris grup aktif melewati
        # bagian atas viewport dan terdorong keluar saat grup berikutnya tiba.
        self.lbl_grup_terpin = QLabel("", self.tabel.viewport())
        self.lbl_grup_terpin.setFixedHeight(27)
        self.lbl_grup_terpin.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self._sticky_group_style_key = None
        self.lbl_grup_terpin.hide()

        # Gunakan frozen view dari helper global (bukan tabel overlay duplikat).
        self._bangun_kolom_terpin()
        self._scroll_halus = pasang_scroll_halus(
            self.tabel,
            event_targets=(self.tabel.viewport(), self.tabel_terpin.viewport()),
        )
        self.tabel._callback_resize = self._posisikan_tabel_terpin
        zoom_helper.pasang_ctrl_scroll_zoom(self.tabel, self._ubah_zoom_tabel)
        self.sesuaikan_tema_lokal()
        layout.addWidget(self.tabel, 1)

    def sesuaikan_tema_lokal(self):
        """Menjaga gaya judul dan kontras tabel sesuai tema aplikasi."""
        is_dark = self._tema_gelap_aktif()

        styles = konversi_style_font_ke_point(get_buku_gudang_styles(is_dark=is_dark))
        self.lbl_judul.setStyleSheet(styles["lbl_judul"])
        # Input popup mengikuti satu sistem gaya global aplikasi.
        terapkan_style_input_global(self, is_dark)
        # Kedua dropdown periode memakai style tombol Buku Gudang, sehingga
        # teksnya otomatis rata tengah dan ukuran kontrol konsisten.
        for tombol_filter in (self.btn_tahun, self.btn_bulan):
            tombol_filter.setStyleSheet(styles["btn_tahun"])
        self._style_menu_periode(is_dark)

        self._terapkan_tema_dan_zoom_tabel(is_dark)

    def _bangun_kolom_terpin(self):
        """Konfigurasi event pada frozen view yang disediakan helper global."""
        self.tabel_terpin = self.tabel.frozen_table
        frozen = self.tabel_terpin
        self._delegate_zebra_tabel = _DelegateZebraResi(
            self.tabel, is_dark=self._tema_gelap_aktif()
        )
        self._delegate_zebra_terpin = _DelegateZebraResi(
            frozen, is_dark=self._tema_gelap_aktif()
        )
        self.tabel.setItemDelegate(self._delegate_zebra_tabel)
        frozen.setItemDelegate(self._delegate_zebra_terpin)
        # FrozenTableWidget meneruskan context-menu event view beku ke signal
        # tabel utama; satu handler dipakai agar popup tidak muncul ganda.
        frozen.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        frozen.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        frozen.setAlternatingRowColors(True)
        frozen.setWordWrap(False)
        frozen.verticalHeader().setVisible(False)
        frozen.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        frozen.verticalHeader().setDefaultSectionSize(
            self.tabel.verticalHeader().defaultSectionSize()
        )
        frozen.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        frozen.horizontalHeader().setStretchLastSection(False)
        # FrozenTableWidget mengelola geometri, lebar kolom, selection model,
        # serta scrollbar vertikal; tab hanya perlu memperbarui sticky header.
        self.tabel.verticalScrollBar().rangeChanged.connect(
            self._sinkronkan_scrollbar_terpin
        )
        self.tabel.verticalScrollBar().valueChanged.connect(
            self._perbarui_label_grup_terpin
        )
        self.tabel.horizontalHeader().sectionResized.connect(
            self._posisikan_tabel_terpin
        )
        self._posisikan_tabel_terpin()

    def _posisikan_tabel_terpin(self, *_args):
        """Minta helper memperbarui geometri; sticky label tetap dikelola tab."""
        if not hasattr(self, "tabel"):
            return
        try:
            self.tabel.update_frozen_geometry()
        except RuntimeError:
            return
        self._perbarui_label_grup_terpin()

    def _sinkronkan_scrollbar_terpin(self, *_args):
        """Rebase target smooth-scroll setelah rentang data berubah."""
        if self._sedang_memuat:
            return
        if self._scroll_halus is not None:
            self._scroll_halus.sinkronkan_target(
                "vertical", self.tabel.verticalScrollBar().value()
            )
            self._scroll_halus.sinkronkan_target(
                "horizontal", self.tabel.horizontalScrollBar().value()
            )
        self._perbarui_label_grup_terpin()

    def _refresh_tabel_terpin(self):
        """Sinkronisasi frozen kini tanpa menyalin QTableWidgetItem per sel."""
        if not hasattr(self, "tabel_terpin"):
            return
        # Model/selection model dibagi; span pada kolom beku sudah disalin oleh
        # _TabelManifestPenagihan.setSpan() saat baris grup/total dibangun.
        try:
            self.tabel.update_frozen_geometry()
        except RuntimeError:
            return
        # Setelah model di-reset, sinkronkan ulang target animasi terhadap
        # rentang scrollbar baru (view frozen sendiri sudah dihubungkan helper).
        # _sinkronkan_scrollbar_terpin sudah memperbarui sticky group label.
        self._sinkronkan_scrollbar_terpin()

    def _terapkan_tema_dan_zoom_tabel(self, is_dark, *, update_geometry=True):
        """Pisahkan tema (warna) dan zoom (font/geometri) menggunakan helper."""
        for delegate in (
            getattr(self, "_delegate_zebra_tabel", None),
            getattr(self, "_delegate_zebra_terpin", None),
        ):
            if delegate is not None:
                delegate.set_theme(is_dark)
        level = zoom_helper.dapatkan_zoom_level(self.__class__.__name__)
        metrics = zoom_helper.dapatkan_metrik_zoom(level)
        # Gunakan stylesheet tabel bersama tanpa override header/grid khusus,
        # sehingga tabel Manifest konsisten dengan tab lain pada light/dark mode.
        terapkan_tema_tabel(
            self.tabel,
            is_dark,
            font_size_pt=metrics.font_base_pt,
        )
        # Sticky header mengambil warna dari grup aktif saat scrollbar bergerak.
        self._sticky_group_style_key = None
        self.tabel.horizontalHeader().setMinimumHeight(30)
        self.tabel.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        zoom_sebelumnya = self._sedang_menerapkan_zoom
        self._sedang_menerapkan_zoom = True
        try:
            zoom_helper.terapkan_zoom_tabel(
                self.tabel,
                z=level,
                update_geometry=update_geometry,
                row_height_base=27,
                row_extra=6,
            )
        finally:
            self._sedang_menerapkan_zoom = zoom_sebelumnya
        self._perbarui_label_grup_terpin()

    def _settings_kolom(self):
        return QSettings(
            self.SETTINGS_ORGANIZATION,
            self.SETTINGS_APPLICATION,
        )

    @classmethod
    def _normalisasi_daftar_lebar(cls, value, jumlah_kolom):
        if not isinstance(value, (list, tuple)) or len(value) != jumlah_kolom:
            return None
        try:
            return [
                min(max(cls.MIN_LEBAR_KOLOM, int(width)), cls.MAX_LEBAR_KOLOM)
                for width in value
            ]
        except (TypeError, ValueError, OverflowError):
            return None

    def load_lebar_kolom(self, tabel):
        """Pulihkan lebar dasar kolom dan isi cache untuk helper zoom global."""
        saved = self._normalisasi_daftar_lebar(
            self._settings_kolom().value(self.SETTINGS_KEY_LEBAR_KOLOM),
            tabel.columnCount(),
        )
        base_widths = list(saved or self.DEFAULT_LEBAR_KOLOM[:tabel.columnCount()])
        while len(base_widths) < tabel.columnCount():
            base_widths.append(120)

        header = tabel.horizontalHeader()
        frozen_header = tabel.frozen_table.horizontalHeader()
        main_signals = header.blockSignals(True)
        frozen_signals = frozen_header.blockSignals(True)
        zoom_sebelumnya = self._sedang_menerapkan_zoom
        self._sedang_menerapkan_zoom = True
        try:
            for index, width in enumerate(base_widths[:tabel.columnCount()]):
                tabel.setColumnWidth(index, int(width))
            self._perbarui_cache_lebar_zoom(tabel, base_widths)
        finally:
            self._sedang_menerapkan_zoom = zoom_sebelumnya
            frozen_header.blockSignals(frozen_signals)
            header.blockSignals(main_signals)

        try:
            tabel.update_frozen_geometry()
        except (AttributeError, RuntimeError):
            pass

    def jadwalkan_simpan_lebar_kolom(self, *_args):
        if self._sedang_menerapkan_zoom:
            return
        if self._timer_simpan_lebar_kolom is not None:
            self._timer_simpan_lebar_kolom.start()

    def _simpan_lebar_kolom_tertunda(self):
        timer = getattr(self, "_timer_simpan_lebar_kolom", None)
        if timer is not None and timer.isActive():
            timer.stop()
        tabel = getattr(self, "tabel", None)
        if tabel is not None:
            self.simpan_lebar_kolom(tabel)

    def simpan_lebar_kolom(self, tabel):
        """Simpan lebar dasar, bukan lebar tampilan yang sudah dikalikan zoom."""
        if self._sedang_menerapkan_zoom or tabel is None:
            return
        widths = self._lebar_dasar_tabel(
            tabel,
            zoom_key=self.__class__.__name__,
        )
        self._perbarui_cache_lebar_zoom(tabel, widths)
        settings = self._settings_kolom()
        settings.setValue(
            self.SETTINGS_KEY_LEBAR_KOLOM,
            [int(width) for width in widths],
        )
        settings.sync()

    def _ubah_zoom_tabel(self, arah):
        level = zoom_helper.dapatkan_zoom_level(self.__class__.__name__)
        level = zoom_helper.simpan_zoom_level(
            self.__class__.__name__, level + int(arah)
        )
        self._terapkan_tema_dan_zoom_tabel(
            self._tema_gelap_aktif(), update_geometry=True
        )

    def _tema_gelap_aktif(self):
        window = self.window()
        tema_window = str(getattr(window, "current_theme", "") or "").strip().lower()
        if tema_window in {"light", "dark"}:
            return tema_window == "dark"
        settings_ui = QSettings(ORGANIZATION_NAME, APPLICATION_NAME)
        tema_tersimpan = str(
            settings_ui.value("theme", "light") or "light"
        ).strip().lower()
        return tema_tersimpan == "dark"

    def _terapkan_style_label_grup_terpin(self, group_index):
        """Terapkan warna sticky header sesuai warna grup yang sedang aktif."""
        label = getattr(self, "lbl_grup_terpin", None)
        if label is None:
            return
        is_dark = self._tema_gelap_aktif()
        palette_index = int(group_index) % _DelegateZebraResi.jumlah_warna_grup()
        style_key = (is_dark, palette_index)
        if self._sticky_group_style_key == style_key:
            return
        style = _DelegateZebraResi.gaya_warna_grup(is_dark, palette_index)
        outline = style["outline"].name()
        background = style["background"].name()
        text = style["text"].name()
        label.setStyleSheet(
            f"QLabel {{ background-color: {background}; color: {text}; "
            f"font-weight: {_FONT_WEIGHTS['bold']}; "
            f"padding: 3px 7px; border: 1px solid {outline}; "
            f"border-left: 4px solid {outline}; }}"
        )
        self._sticky_group_style_key = style_key

    def _perbarui_label_grup_terpin(self, *_args):
        """Perbarui sticky header dalam O(log jumlah grup), dengan hanya dua rect aktif."""
        label = getattr(self, "lbl_grup_terpin", None)
        group_rows = self._group_row_indices
        if label is None:
            return
        if not group_rows or self.tabel.rowCount() == 0:
            label.hide()
            return

        # rowAt(0) memberi baris yang kini berada pada tepi atas viewport.
        # Bisect menemukan grup aktif tanpa memeriksa seluruh grup pada tiap
        # perubahan scrollbar.
        row_teratas = self.tabel.rowAt(0)
        if row_teratas < 0:
            label.hide()
            return
        group_index = bisect_right(group_rows, row_teratas) - 1
        if group_index < 0:
            label.hide()
            return

        grup_aktif = group_rows[group_index]
        y_grup = self.tabel.rowViewportPosition(grup_aktif)
        # Selama baris header aslinya masih di tepi atas atau di bawahnya,
        # label sticky belum perlu ditampilkan.
        if y_grup >= 0:
            label.hide()
            return

        tinggi_label = max(1, self.tabel.rowHeight(grup_aktif))
        row_total = self.tabel.rowCount() - 1
        row_pendorong = (
            group_rows[group_index + 1]
            if group_index + 1 < len(group_rows)
            else row_total
        )
        y_pendorong = self.tabel.rowViewportPosition(row_pendorong)

        # Label terdorong ke atas saat grup berikutnya (atau total) mendekat.
        y_label = min(0, y_pendorong - tinggi_label)
        lebar_kolom_beku = self.tabel.columnWidth(0) + self.tabel.columnWidth(1)
        lebar_label = max(0, self.tabel.viewport().width() - lebar_kolom_beku)
        judul = self._group_title_by_table_row.get(grup_aktif, "")
        self._terapkan_style_label_grup_terpin(group_index)
        if label.text() != judul:
            label.setText(judul)
        if label.height() != tinggi_label:
            label.setFixedHeight(tinggi_label)
        geo = label.geometry()
        if (geo.x(), geo.y(), geo.width(), geo.height()) != (
            lebar_kolom_beku, y_label, lebar_label, tinggi_label
        ):
            label.setGeometry(
                lebar_kolom_beku,
                y_label,
                lebar_label,
                tinggi_label,
            )

        # Qt mengklip bagian label yang terdorong melewati tepi viewport.
        harus_tampil = lebar_label > 0 and y_label + tinggi_label > 0
        if label.isVisible() != harus_tampil:
            label.setVisible(harus_tampil)
        if harus_tampil:
            label.raise_()

    def set_branch_access_mode(self, mode):
        """Menerima mode akses; MainWindow mengunci editor tabel terpusat."""
        self._branch_access_mode = str(mode or "FULL").strip().upper()

    def showEvent(self, event):
        super().showEvent(event)
        # Saat kembali dari tab Manifest gudang, muat ulang agar manifest baru
        # langsung tercermin pada jumlah manifest, tagihan, dan posisi total bulan.
        self.refresh_session_ui()

    def _style_menu_periode(self, is_dark=False):
        """Pakai tipografi menu yang sama dengan filter Buku Gudang."""
        ukuran = get_fixed_font_sizes()["body_small"]
        style_menu = konversi_style_font_ke_point(
            get_buku_gudang_menu_style(ukuran, is_dark)
        )
        for menu in (self.menu_tahun, self.menu_bulan):
            menu.setStyleSheet(style_menu)
            for action in menu.actions():
                submenu = action.menu()
                if submenu is not None:
                    submenu.setStyleSheet(style_menu)

    def _bangun_menu_tahun(self):
        self.menu_tahun.clear()
        tahun_sekarang = datetime.now().year
        daftar_tahun = list(range(tahun_sekarang, tahun_sekarang - 6, -1))

        # Tiga tahun terbaru tampil langsung, sisanya di submenu "Lainnya...",
        # mengikuti pola menu tahun di Buku Gudang.
        for tahun in daftar_tahun[:3]:
            action = self.menu_tahun.addAction(str(tahun))
            action.triggered.connect(
                lambda checked=False, nilai=tahun: self._ubah_tahun(nilai)
            )

        if len(daftar_tahun) > 3:
            self.menu_tahun.addSeparator()
            submenu = self.menu_tahun.addMenu("Lainnya...")
            # clear() pada refresh membuat submenu baru; wariskan style menu induk.
            submenu.setStyleSheet(self.menu_tahun.styleSheet())
            for tahun in daftar_tahun[3:]:
                action = submenu.addAction(str(tahun))
                action.triggered.connect(
                    lambda checked=False, nilai=tahun: self._ubah_tahun(nilai)
                )

    def _bangun_menu_bulan(self):
        self.menu_bulan.clear()
        for nomor_bulan, nama_bulan in enumerate(NAMA_BULAN, start=1):
            action = self.menu_bulan.addAction(nama_bulan)
            action.triggered.connect(
                lambda checked=False, nilai=nomor_bulan: self._ubah_bulan(nilai)
            )

    def _ubah_tahun(self, tahun):
        self.btn_tahun.setText(str(int(tahun)))
        self._muat_tabel_sesuai_filter()

    def _ubah_bulan(self, bulan):
        nomor_bulan = int(bulan)
        if 1 <= nomor_bulan <= 12:
            self.btn_bulan.setText(NAMA_BULAN[nomor_bulan - 1])
            self._muat_tabel_sesuai_filter()

    def refresh_session_ui(self):
        """Menyegarkan pilihan tahun/bulan dan data tabel."""
        tahun_sekarang = datetime.now().year
        try:
            pilihan_tahun = int(self.btn_tahun.text())
        except (TypeError, ValueError):
            pilihan_tahun = tahun_sekarang
        try:
            pilihan_bulan = NAMA_BULAN.index(self.btn_bulan.text()) + 1
        except ValueError:
            pilihan_bulan = datetime.now().month

        tahun_tersedia = range(tahun_sekarang, tahun_sekarang - 6, -1)
        if pilihan_tahun not in tahun_tersedia:
            pilihan_tahun = tahun_sekarang
        if not 1 <= pilihan_bulan <= 12:
            pilihan_bulan = datetime.now().month

        self._bangun_menu_tahun()
        self._bangun_menu_bulan()
        self.btn_tahun.setText(str(pilihan_tahun))
        self.btn_bulan.setText(NAMA_BULAN[pilihan_bulan - 1])
        self._muat_tabel_sesuai_filter()

    @staticmethod
    def _label_bulan(bulan_key):
        try:
            tahun, bulan = str(bulan_key).split("-", 1)
            return f"{NAMA_BULAN[int(bulan) - 1]} {tahun}"
        except (ValueError, IndexError):
            return str(bulan_key or "")

    @staticmethod
    def _tanggal_panjang(value):
        tanggal = str(value or "").strip()[:10]
        try:
            parsed = datetime.strptime(tanggal, "%Y-%m-%d")
            return f"{parsed.day:02d} {NAMA_BULAN[parsed.month - 1].upper()} {parsed.year}"
        except ValueError:
            return format_tanggal_ke_ui(tanggal) or tanggal

    @staticmethod
    def _label_invoice_singkat(no_invoice):
        """Gunakan label sheet Invoice, bukan nomor lengkap pada tampilan tabel."""
        nomor = str(no_invoice or "").strip().upper()
        if not nomor:
            return ""
        try:
            return str(db_service._label_sheet_invoice(nomor)).strip()
        except (AttributeError, TypeError, ValueError):
            bagian = re.split(r"[/\\]", nomor, maxsplit=1)[0].strip()
            return bagian.zfill(4) if bagian.isdigit() else bagian

    @staticmethod
    def _kota_tujuan_tampilan(value):
        """Tampilkan nama kota saja pada kolom TUJUAN Manifest Penagihan.

        Data Resi disimpan sebagai "PROVINSI - KOTA". Format historis
        "KOTA, PROVINSI" juga didukung. Nilai sumber tidak diubah.
        """
        tujuan = " ".join(str(value or "").strip().upper().split())
        if not tujuan:
            return ""
        if " - " in tujuan:
            tujuan = tujuan.rsplit(" - ", 1)[-1]
        elif "," in tujuan:
            tujuan = tujuan.split(",", 1)[0]
        return tujuan.strip()

    @staticmethod
    def _status_invoice_pembayaran(total_tagihan, total_dibayar, status_sebelumnya=""):
        status_lama = str(status_sebelumnya or "").strip().upper()
        if status_lama in {"BATAL", "MACET"}:
            return status_lama
        try:
            total = max(0, int(total_tagihan or 0))
            dibayar = max(0, int(total_dibayar or 0))
        except (TypeError, ValueError):
            total = dibayar = 0
        if total > 0 and dibayar >= total:
            return "LUNAS"
        if dibayar > 0:
            return "CICILAN"
        return "BELUM LUNAS"

    @staticmethod
    def _label_metode_payment(metode):
        metode = str(metode or "").strip().upper()
        label = {
            "MANDIRI": "Mandiri",
            "BCA": "BCA",
            "CASH": "Cash",
            "TUNAI": "Cash",
            "TF (RESI)": "TF (RESI)",
            "TRANSFER": "Transfer",
            "LAINNYA": "Lainnya",
        }
        return label.get(metode, metode.title() if metode else "Pembayaran")

    @classmethod
    def _ringkasan_payment(cls, payments):
        rows = list(payments or [])
        if not rows:
            return ""
        terakhir = rows[-1]
        tanggal_raw = str(terakhir.get("tanggal") or "").strip()
        tanggal = format_tanggal_ke_ui(tanggal_raw) or tanggal_raw
        metode = cls._label_metode_payment(terakhir.get("metode"))
        detail_terakhir = f"{metode}: {tanggal}" if tanggal else metode
        if len(rows) == 1:
            return detail_terakhir
        return f"Cicilan {len(rows)}x · Terakhir: {detail_terakhir}"

    def _ambil_data_bulan(self, bulan_key, *, tampilkan_error=True):
        if not bulan_key:
            return []
        conn = None
        try:
            conn = db_service.get_db_connection()
            rows = conn.execute(
                """
                SELECT
                    r.no_resi, r.kode_cabang, r.tanggal_keluar, r.truk,
                    COALESCE(r.no_manifest, ''), COALESCE(m.nama_kapal, ''),
                    COALESCE(m.note_manifest, ''), COALESCE(r.pengirim, ''),
                    COALESCE(r.penerima, ''), COALESCE(r.kota_tujuan, ''),
                    COALESCE(r.nama_barang, ''), COALESCE(r.koli, ''),
                    COALESCE(r.berat, 0), COALESCE(r.cbm, 0),
                    COALESCE(NULLIF(r.total_ongkir, 0), NULLIF(r.subtotal_ongkir, 0), 0),
                    COALESCE(k.kode_tagihan, ''), COALESCE(k.kg_m3_manual, ''),
                    COALESCE(k.sjb, ''),
                    COALESCE(inv.no_invoice, ''), COALESCE(inv.status, ''),
                    COALESCE(inv.workbook_id, ''), COALESCE(inv.sheet_id, ''),
                    COALESCE(inv.total_akhir, 0),
                    COALESCE(r.tanggal_pembayaran_resi, ''),
                    COALESCE(r.pembayaran, ''), COALESCE(r.created_at, ''),
                    COALESCE(r.revision, 0),
                    COALESCE(date(r.created_at, 'localtime'), r.tanggal_masuk, '')
                FROM data_resi r
                LEFT JOIN manifest m
                  ON m.id_manifest = r.no_manifest
                 AND m.kode_cabang = r.kode_cabang
                LEFT JOIN manifest_penagihan_detail k
                  ON k.no_resi = r.no_resi AND k.kode_cabang = r.kode_cabang
                LEFT JOIN invoice_header inv
                  ON inv.no_invoice = (
                    SELECT h.no_invoice
                    FROM invoice_resi ir
                    JOIN invoice_header h ON h.no_invoice = ir.no_invoice
                    WHERE ir.no_resi COLLATE NOCASE = r.no_resi COLLATE NOCASE
                      AND (ir.kode_cabang IS NULL OR ir.kode_cabang = r.kode_cabang)
                      AND UPPER(COALESCE(h.status, '')) <> 'BATAL'
                    ORDER BY h.updated_at DESC, h.id DESC
                    LIMIT 1
                  )
                WHERE r.kode_cabang = ?
                  AND substr(COALESCE(r.tanggal_keluar, ''), 1, 7) = ?
                  AND COALESCE(TRIM(r.deleted_at), '') = ''
                  AND COALESCE(TRIM(r.no_manifest), '') <> ''
                ORDER BY r.tanggal_keluar ASC, r.no_manifest ASC, r.no_resi ASC
                """,
                (self._kode_cabang_aktif(), str(bulan_key)),
            ).fetchall()

            nomor_invoice = list(dict.fromkeys(
                str(row[18] or "").strip().upper()
                for row in rows if str(row[18] or "").strip()
            ))
            pembayaran_per_invoice = {}
            if nomor_invoice:
                placeholders = ",".join("?" for _ in nomor_invoice)
                pembayaran = conn.execute(
                    f"""
                    SELECT no_invoice, tanggal, nominal, metode
                    FROM invoice_payment
                    WHERE no_invoice IN ({placeholders})
                    ORDER BY no_invoice ASC, tanggal ASC, rowid ASC
                    """,
                    tuple(nomor_invoice),
                ).fetchall()
                for payment in pembayaran:
                    key = str(payment[0] or "").strip().upper()
                    if key:
                        pembayaran_per_invoice.setdefault(key, []).append({
                            "tanggal": str(payment[1] or "").strip(),
                            "nominal": int(payment[2] or 0),
                            "metode": str(payment[3] or "").strip().upper(),
                        })

            hasil = []
            for row in rows:
                no_resi = str(row[0] or "").strip().upper()
                no_invoice = str(row[18] or "").strip().upper()
                metode_resi = db_service.normalisasi_metode_pembayaran(
                    row[24], default="TF (INVOICE)"
                )
                tanggal_bayar_resi = str(row[23] or "").strip()
                dibuat_pada = str(row[25] or "").strip()
                revision_resi = int(row[26] or 0)
                tanggal_cash_legacy = str(row[27] or "").strip()
                payments = pembayaran_per_invoice.get(no_invoice, [])
                paid_total = sum(item["nominal"] for item in payments)
                status_invoice = self._status_invoice_pembayaran(
                    row[22], paid_total, row[19]
                ) if no_invoice else ""
                invoice_ref = None
                if no_invoice:
                    invoice_ref = {
                        "no_invoice": no_invoice,
                        "workbook_id": str(row[20] or "").strip(),
                        "sheet_id": str(row[21] or "").strip(),
                        "status": status_invoice,
                    }

                direct_paid = False
                direct_payment_date = tanggal_bayar_resi
                if not no_invoice and metode_resi == "CASH":
                    # CASH adalah pembayaran langsung saat Resi dibuat. Untuk
                    # data lama yang belum punya tanggal khusus, gunakan created_at.
                    direct_paid = True
                    if not direct_payment_date:
                        direct_payment_date = tanggal_cash_legacy or str(row[2] or "").strip()
                elif not no_invoice and metode_resi == "TF (RESI)":
                    direct_paid = bool(direct_payment_date)

                if no_invoice:
                    invoice_label = (
                        self._label_invoice_singkat(no_invoice)
                        + (" LUNAS" if status_invoice == "LUNAS" else "")
                    )
                    payment_summary = self._ringkasan_payment(payments)
                elif direct_paid:
                    invoice_label = f"RESI {no_resi} LUNAS"
                    payment_summary = self._ringkasan_payment([{
                        "metode": metode_resi,
                        "tanggal": direct_payment_date,
                    }])
                else:
                    invoice_label = ""
                    payment_summary = "Menunggu transfer" if metode_resi == "TF (RESI)" else ""

                hasil.append({
                    "no_resi": no_resi,
                    "kode_cabang": str(row[1] or "").strip().upper(),
                    "tanggal_keluar": str(row[2] or "").strip(),
                    "truk": str(row[3] or "").strip(),
                    "no_manifest": str(row[4] or "").strip(),
                    "nama_kapal": str(row[5] or "").strip(),
                    "note_manifest": str(row[6] or "").strip(),
                    "pengirim": str(row[7] or "").strip(),
                    "penerima": str(row[8] or "").strip(),
                    "tujuan": str(row[9] or "").strip(),
                    "jenis_paket": str(row[10] or "").strip(),
                    "koli": str(row[11] or "").strip(),
                    "berat": row[12] or 0,
                    "cbm": row[13] or 0,
                    "tagihan": row[14] or 0,
                    "kode_tagihan": str(row[15] or "").strip(),
                    "kg_m3_manual": str(row[16] or "").strip(),
                    "sjb": str(row[17] or "").strip(),
                    "invoice_ref": invoice_ref,
                    "invoice_label": invoice_label,
                    "payment_summary": payment_summary,
                    "payments": payments,
                    "pembayaran": metode_resi,
                    "tanggal_pembayaran_resi": tanggal_bayar_resi,
                    "created_at": dibuat_pada,
                    "revision": revision_resi,
                    "resi_lunas_langsung": direct_paid,
                })
            return hasil
        except sqlite3.Error as exc:
            if tampilkan_error:
                self._tampilkan_error_db("Gagal memuat data rekap tagihan", exc)
                return []
            raise
        finally:
            if conn is not None:
                conn.close()

    def _bulan_key_terpilih(self):
        """Menggabungkan dropdown tahun dan bulan menjadi kunci YYYY-MM."""
        try:
            tahun = int(self.btn_tahun.text())
            bulan = NAMA_BULAN.index(self.btn_bulan.text()) + 1
            return f"{tahun:04d}-{bulan:02d}"
        except (TypeError, ValueError):
            return None

    def _muat_tabel_sesuai_filter(self, *_args):
        if not hasattr(self, "tabel"):
            return
        if self._scroll_halus is not None:
            self._scroll_halus.hentikan_semua()
        bulan_key = self._bulan_key_terpilih()
        data = self._ambil_data_bulan(bulan_key)
        self._groups = []
        for row in data:
            key = (row["tanggal_keluar"], row["no_manifest"])
            if not self._groups or self._groups[-1]["key"] != key:
                self._groups.append({
                    "key": key,
                    "tanggal_keluar": row["tanggal_keluar"],
                    "no_manifest": row["no_manifest"],
                    "truk": row["truk"],
                    "nama_kapal": row["nama_kapal"],
                    "note_manifest": row["note_manifest"],
                    "items": [],
                })
            self._groups[-1]["items"].append(row)

        self._sedang_memuat = True
        self.tabel.blockSignals(True)
        try:
            self.tabel.clearSpans()
            self.tabel.clearContents()
            self.tabel.setRowCount(0)
            self._row_resi_by_table_row.clear()
            self._table_row_by_resi.clear()
            self._item_data_by_resi.clear()
            self._group_title_by_table_row.clear()
            self._group_row_indices.clear()
            jumlah_resi = 0
            total_tagihan = Decimal(0)
            for group_index, group in enumerate(self._groups):
                group_color_index = (
                    group_index % _DelegateZebraResi.jumlah_warna_grup()
                )
                row_group = self.tabel.rowCount()
                self.tabel.insertRow(row_group)
                judul = self._judul_grup(group)
                self._group_title_by_table_row[row_group] = judul
                self._group_row_indices.append(row_group)
                # Dua kolom beku dibiarkan kosong; judul grup berada pada
                # area tabel yang dapat digulir dan versi lengkapnya tetap
                # tampil pada label grup terpin di atas tabel.
                for column in range(2):
                    spacer = QTableWidgetItem("")
                    spacer.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    spacer.setBackground(QColor(WARNA_GRUP))
                    if column == 0:
                        spacer.setData(_DelegateZebraResi.ROLE_GROUP_HEADER, True)
                        spacer.setData(
                            _DelegateZebraResi.ROLE_GROUP_COLOR_INDEX,
                            group_color_index,
                        )
                        spacer.setData(_DelegateZebraResi.ROLE_GROUP_BORDER, True)
                        spacer.setData(_DelegateZebraResi.ROLE_GROUP_TOP, True)
                        spacer.setData(
                            _DelegateZebraResi.ROLE_GROUP_BOTTOM,
                            not bool(group.get("items")),
                        )
                    self.tabel.setItem(row_group, column, spacer)
                self.tabel.setSpan(row_group, 0, 1, 2)

                item_judul = QTableWidgetItem(judul)
                item_judul.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                item_judul.setBackground(QColor(WARNA_GRUP))
                item_judul.setForeground(QColor("#202020"))
                font = QFont(item_judul.font())
                font.setWeight(QFont.Weight(_FONT_WEIGHTS["bold"]))
                item_judul.setFont(font)
                item_judul.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.tabel.setItem(row_group, 2, item_judul)
                for column in range(3, len(KOLOM)):
                    spacer = QTableWidgetItem("")
                    spacer.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    spacer.setBackground(QColor(WARNA_GRUP))
                    self.tabel.setItem(row_group, column, spacer)
                self.tabel.setSpan(row_group, 2, 1, len(KOLOM) - 2)

                for item_index, item_data in enumerate(group["items"]):
                    row_index = self.tabel.rowCount()
                    self.tabel.insertRow(row_index)
                    self._row_resi_by_table_row[row_index] = item_data["no_resi"]
                    self._table_row_by_resi[item_data["no_resi"]] = row_index
                    self._item_data_by_resi[item_data["no_resi"]] = item_data
                    nilai_kg_m3 = self._kg_m3_tampilan(item_data)
                    nominal = self._angka_tagihan(item_data["tagihan"])
                    values = (
                        item_data["no_manifest"],
                        item_data["no_resi"],
                        item_data["pengirim"],
                        item_data["penerima"],
                        self._kota_tujuan_tampilan(item_data["tujuan"]),
                        item_data["jenis_paket"],
                        item_data["koli"],
                        nilai_kg_m3,
                        f"Rp {format_ke_rupiah(int(nominal))}" if nominal else "",
                        item_data["invoice_label"],
                        item_data["payment_summary"],
                        item_data["sjb"],
                    )
                    for column, value in enumerate(values):
                        cell = QTableWidgetItem(str(value or ""))
                        cell.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                        if column == 0:
                            # Selang-seling dimulai ulang pada setiap grup:
                            # Resi pertama memakai warna dasar, lalu bergantian.
                            cell.setData(
                                _DelegateZebraResi.ROLE_ZEBRA_RESI,
                                bool(item_index % 2),
                            )
                            cell.setData(
                                _DelegateZebraResi.ROLE_GROUP_COLOR_INDEX,
                                group_color_index,
                            )
                            cell.setData(_DelegateZebraResi.ROLE_GROUP_BORDER, True)
                            if item_index == len(group["items"]) - 1:
                                cell.setData(
                                    _DelegateZebraResi.ROLE_GROUP_BOTTOM, True
                                )
                        if column in KOLOM_DATA_PENAGIHAN:
                            cell.setToolTip(
                                "Klik kanan pada baris ini lalu pilih Edit untuk mengubah nilai."
                            )
                        if column in (6, 7, 8):
                            cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        elif column == 10:
                            cell.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                        elif column in (0, 1, 9, 11):
                            cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
                        else:
                            cell.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                        if column == 8:
                            cell.setData(Qt.ItemDataRole.UserRole, int(nominal))
                        if column == 1:
                            cell.setData(Qt.ItemDataRole.UserRole, item_data["no_resi"])
                        if column in (9, 10):
                            cell.setData(Qt.ItemDataRole.UserRole, item_data.get("invoice_ref"))
                        if column == 9 and item_data.get("invoice_ref"):
                            cell.setToolTip("Klik kanan untuk melihat Invoice terkait.")
                            if item_data["invoice_ref"].get("status") == "LUNAS":
                                font = QFont(cell.font())
                                font.setWeight(QFont.Weight(_FONT_WEIGHTS["bold"]))
                                cell.setFont(font)
                                cell.setForeground(QColor("#18834B"))
                        elif column == 9 and item_data.get("resi_lunas_langsung"):
                            cell.setToolTip("Pembayaran langsung melalui Resi sudah lunas.")
                            font = QFont(cell.font())
                            font.setWeight(QFont.Weight(_FONT_WEIGHTS["bold"]))
                            cell.setFont(font)
                            cell.setForeground(QColor("#18834B"))
                        elif column == 10 and item_data.get("invoice_ref"):
                            cell.setToolTip("Klik kanan untuk melihat riwayat pembayaran Invoice.")
                        elif column == 10 and item_data.get("pembayaran") == "TF (RESI)":
                            cell.setToolTip(
                                "Klik kanan lalu pilih Tandai Lunas setelah transfer benar-benar diterima."
                                if not item_data.get("tanggal_pembayaran_resi")
                                else "Pembayaran TF (RESI) sudah dicatat lunas."
                            )
                        self.tabel.setItem(row_index, column, cell)
                    jumlah_resi += 1
                    total_tagihan += nominal

            # Baris rekap selalu ditambahkan setelah kelompok manifest terakhir,
            # sehingga posisinya otomatis bergeser ketika ada manifest/resi baru.
            self._tambahkan_baris_total(jumlah_manifest=len(self._groups),
                                        jumlah_resi=jumlah_resi,
                                        total_tagihan=total_tagihan)
        finally:
            self.tabel.blockSignals(False)
            self._sedang_memuat = False

        jumlah_manifest = len(self._groups)
        jumlah_resi_label = format(jumlah_resi, ",").replace(",", ".")
        # Nama bulan sudah ditampilkan pada combobox, jadi tidak perlu diulang.
        self.lbl_ringkasan.setText(
            f"{jumlah_manifest} manifest · {jumlah_resi_label} resi · "
            f"Total tagihan: Rp {format_ke_rupiah(int(total_tagihan))}"
        )
        self._refresh_tabel_terpin()

    def _tambahkan_baris_total(self, jumlah_manifest, jumlah_resi, total_tagihan):
        """Menambahkan total transaksi setelah seluruh baris manifest pada bulan aktif."""
        row_total = self.tabel.rowCount()
        self.tabel.insertRow(row_total)

        jumlah_manifest_label = format(jumlah_manifest, ",").replace(",", ".")
        jumlah_resi_label = format(jumlah_resi, ",").replace(",", ".")
        label = f"TOTAL TRANSAKSI  |  {jumlah_manifest_label} MANIFEST  |  {jumlah_resi_label} RESI"

        # Sisakan KODE dan RESI sebagai area kolom beku; teks total dimulai
        # setelahnya supaya tidak terpotong oleh overlay kolom terpin.
        for column in range(2):
            item_kosong_kiri = QTableWidgetItem("")
            item_kosong_kiri.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            item_kosong_kiri.setBackground(QColor(WARNA_TOTAL))
            self.tabel.setItem(row_total, column, item_kosong_kiri)
        self.tabel.setSpan(row_total, 0, 1, 2)

        item_label = QTableWidgetItem(label)
        item_label.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item_label.setBackground(QColor(WARNA_TOTAL))
        item_label.setForeground(QColor("#202020"))
        font = QFont(item_label.font())
        font.setWeight(QFont.Weight(_FONT_WEIGHTS["bold"]))
        item_label.setFont(font)
        item_label.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.tabel.setItem(row_total, 2, item_label)
        self.tabel.setSpan(row_total, 2, 1, 6)

        nilai_total = self._angka_tagihan(total_tagihan)
        item_nominal = QTableWidgetItem(f"Rp {format_ke_rupiah(int(nilai_total))}")
        item_nominal.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item_nominal.setBackground(QColor(WARNA_TOTAL))
        item_nominal.setForeground(QColor("#202020"))
        font_nominal = QFont(item_nominal.font())
        font_nominal.setWeight(QFont.Weight(_FONT_WEIGHTS["bold"]))
        item_nominal.setFont(font_nominal)
        item_nominal.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        item_nominal.setData(Qt.ItemDataRole.UserRole, int(nilai_total))
        self.tabel.setItem(row_total, 8, item_nominal)

        item_kosong = QTableWidgetItem("")
        item_kosong.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item_kosong.setBackground(QColor(WARNA_TOTAL))
        self.tabel.setItem(row_total, 9, item_kosong)
        for column in range(10, len(KOLOM)):
            item_kosong_lain = QTableWidgetItem("")
            item_kosong_lain.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            item_kosong_lain.setBackground(QColor(WARNA_TOTAL))
            self.tabel.setItem(row_total, column, item_kosong_lain)
        self.tabel.setSpan(row_total, 9, 1, len(KOLOM) - 9)

    def _judul_grup(self, group):
        """Judul satu keberangkatan, termasuk kapal, armada, tanggal, nomor, dan jumlah resi."""
        bagian = []
        nama_kapal = str(group.get("nama_kapal") or "").strip()
        truk = str(group.get("truk") or "").strip()
        note = str(group.get("note_manifest") or "").strip()

        # Sesuaikan urutan dengan lembar kerja admin penagihan: kapal lebih dahulu,
        # dilanjutkan detail truk (jenis, nopol, sopir, dan keterangan).
        if nama_kapal:
            bagian.append(nama_kapal)
        if truk and (not note or truk.upper() != note.upper()):
            bagian.append(truk)
        elif note:
            bagian.append(note)
        if not bagian:
            bagian.append("KEBERANGKATAN")

        tanggal = self._tanggal_panjang(group.get("tanggal_keluar"))
        if tanggal:
            bagian.append(tanggal)
        no_manifest = str(group.get("no_manifest") or "").strip()
        if no_manifest:
            bagian.append(no_manifest)
        jumlah_resi = len(group.get("items") or [])
        judul = " - ".join(bagian)
        return f"{judul} ({format(jumlah_resi, ',').replace(',', '.')} resi)"

    @staticmethod
    def _angka_tagihan(value):
        try:
            return Decimal(str(value or 0))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(0)

    @staticmethod
    def _format_angka(value, maksimum_desimal=3):
        try:
            number = Decimal(str(value or 0))
        except (InvalidOperation, ValueError, TypeError):
            return str(value or "")
        formatted = f"{number:,.{maksimum_desimal}f}".rstrip("0").rstrip(".")
        return formatted.replace(",", "X").replace(".", ",").replace("X", ".")

    @staticmethod
    def _format_angka_presisi(value):
        """Format angka untuk editor tanpa membuang digit desimal sumber."""
        try:
            number = Decimal(str(value if value is not None else 0))
        except (InvalidOperation, ValueError, TypeError):
            return str(value or "")
        if not number.is_finite():
            return str(value or "")
        formatted = format(number, ",f")
        if "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        return formatted.replace(",", "X").replace(".", ",").replace("X", ".")

    @staticmethod
    def _angka_data_kanonik(value):
        """Normalisasi nilai numerik dari DB/payload, bukan teks lokal editor."""
        try:
            number = Decimal(str(value if value not in (None, "") else 0))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(0)
        return number if number.is_finite() else Decimal(0)

    def _kg_m3_tampilan(self, row):
        manual = str(row.get("kg_m3_manual") or "").strip()
        if manual:
            return manual
        try:
            berat = Decimal(str(row.get("berat") or 0))
        except (InvalidOperation, ValueError, TypeError):
            berat = Decimal(0)
        try:
            cbm = Decimal(str(row.get("cbm") or 0))
        except (InvalidOperation, ValueError, TypeError):
            cbm = Decimal(0)
        parts = []
        if berat > 0:
            parts.append(f"{self._format_angka(berat)} KG")
        if cbm > 0:
            parts.append(f"{self._format_angka(cbm)} M3")
        return " / ".join(parts)

    def _tampilkan_menu_konteks(self, posisi, tabel_sumber=None):
        """Menu tindakan untuk seluruh baris Resi, termasuk overlay KODE/RESI."""
        tabel_sumber = tabel_sumber or self.tabel
        row_index = tabel_sumber.rowAt(posisi.y())
        if row_index < 0 or row_index not in self._row_resi_by_table_row:
            # Header grup dan baris total bukan baris Resi; tidak menyediakan menu.
            return

        no_resi = self._row_resi_by_table_row.get(row_index)
        if not no_resi:
            return

        # Sinkronkan pemilihan baris meskipun klik kanan dilakukan pada overlay.
        kolom_klik = tabel_sumber.columnAt(posisi.x())
        kolom_utama = kolom_klik if kolom_klik >= 0 else 0
        if tabel_sumber is self.tabel_terpin:
            # Selection model dibagi dengan tabel utama oleh FrozenTableWidget.
            self.tabel_terpin.selectRow(row_index)
        kolom_utama = max(0, min(kolom_utama, self.tabel.columnCount() - 1))
        self.tabel.setCurrentCell(row_index, kolom_utama)
        self.tabel.selectRow(row_index)

        # Referensi invoice berasal dari baris, bukan sel tempat klik kanan.
        item_invoice = self.tabel.item(row_index, 9)
        invoice_ref = (
            item_invoice.data(Qt.ItemDataRole.UserRole)
            if item_invoice is not None else None
        )
        if not isinstance(invoice_ref, dict) or not invoice_ref.get("no_invoice"):
            invoice_ref = None

        menu = QMenu(self)
        akses_baca = self._branch_access_mode in {"VIEW", "VIEW ONLY", "VIEW_ONLY"}
        data_baris = self._item_data_by_resi.get(no_resi) or {}
        metode_resi = db_service.normalisasi_metode_pembayaran(
            data_baris.get("pembayaran"), default="TF (INVOICE)"
        )
        if invoice_ref:
            action_invoice = menu.addAction("Lihat Invoice")
            action_invoice.triggered.connect(
                lambda _checked=False, ref=dict(invoice_ref): self._buka_invoice_terkait(ref)
            )
            action_riwayat = menu.addAction("Lihat Riwayat Pembayaran")
            action_riwayat.triggered.connect(
                lambda _checked=False, ref=dict(invoice_ref): self._lihat_riwayat_pembayaran(ref)
            )
            menu.addSeparator()
        elif metode_resi == "TF (RESI)":
            sudah_lunas = bool(data_baris.get("tanggal_pembayaran_resi"))
            action_lunas = menu.addAction(
                "Batalkan Penandaan Lunas" if sudah_lunas else "Tandai Lunas"
            )
            action_lunas.setEnabled(not akses_baca)
            action_lunas.triggered.connect(
                lambda _checked=False, resi=no_resi, lunas=(not sudah_lunas):
                    self._atur_pelunasan_tf_resi(resi, lunas=lunas)
            )
            menu.addSeparator()
        elif metode_resi not in {"CASH"}:
            action_buat_invoice = menu.addAction("Buat Invoice")
            action_buat_invoice.setEnabled(not akses_baca)
            action_buat_invoice.triggered.connect(
                lambda _checked=False, resi=no_resi: self._buat_invoice_dari_resi(resi)
            )
            menu.addSeparator()

        action_edit = menu.addAction("Edit")
        action_edit.setEnabled(not akses_baca)
        action_edit.triggered.connect(
            lambda _checked=False, resi=no_resi: self._edit_detail_resi(resi)
        )

        menu.setStyleSheet(self.menu_tahun.styleSheet())
        menu.exec(tabel_sumber.viewport().mapToGlobal(posisi))

    def _atur_pelunasan_tf_resi(self, no_resi, *, lunas=True):
        """Catat satu tanggal pelunasan TF (RESI); tidak mendukung cicilan."""
        if self._branch_access_mode in {"VIEW", "VIEW ONLY", "VIEW_ONLY"}:
            return False
        nomor = str(no_resi or "").strip().upper()
        data_baris = self._item_data_by_resi.get(nomor) or {}
        if not nomor or not data_baris:
            QMessageBox.warning(
                self, "Resi Tidak Ditemukan",
                "Data Resi tidak tersedia. Perbarui Manifest lalu coba kembali.",
            )
            return False
        tanggal_iso = None
        if lunas:
            dialog = QDialog(self)
            dialog.setWindowTitle("Tandai Pembayaran Resi Lunas")
            dialog.setModal(True)
            layout = QVBoxLayout(dialog)
            label = QLabel(
                f"Konfirmasi transfer untuk Resi {nomor} sudah diterima.\n"
                "Pilih tanggal uang diterima:"
            )
            label.setWordWrap(True)
            layout.addWidget(label)
            form = QFormLayout()
            editor_tanggal = QDateEdit(dialog)
            editor_tanggal.setCalendarPopup(True)
            editor_tanggal.setDisplayFormat("dd/MM/yyyy")
            editor_tanggal.setMaximumDate(QDate.currentDate())
            editor_tanggal.setDate(QDate.currentDate())
            form.addRow("Tanggal pembayaran", editor_tanggal)
            layout.addLayout(form)
            tombol = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save
                | QDialogButtonBox.StandardButton.Cancel,
                parent=dialog,
            )
            tombol.accepted.connect(dialog.accept)
            tombol.rejected.connect(dialog.reject)
            layout.addWidget(tombol)
            terapkan_style_input_global(dialog, self._tema_gelap_aktif())
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            tanggal_iso = editor_tanggal.date().toString("yyyy-MM-dd")
        else:
            konfirmasi = QMessageBox.question(
                self,
                "Batalkan Penandaan Lunas",
                f"Batalkan penandaan LUNAS untuk Resi {nomor}?\n"
                "Resi akan kembali berstatus menunggu transfer.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if konfirmasi != QMessageBox.StandardButton.Yes:
                return False

        try:
            berhasil = db_service.set_tanggal_pembayaran_tf_resi(
                nomor,
                data_baris.get("kode_cabang") or self._kode_cabang_aktif(),
                tanggal_iso,
                expected_revision=data_baris.get("revision"),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, "Gagal Memperbarui Pembayaran",
                f"Status pembayaran Resi {nomor} tidak berhasil diubah.\n\n{exc}",
            )
            return False
        if not berhasil:
            QMessageBox.warning(
                self, "Data Resi Berubah",
                "Penyimpanan dibatalkan karena data Resi telah berubah atau tidak lagi memenuhi syarat. "
                "Perbarui Manifest lalu ulangi tindakan.",
            )
            return False
        self._muat_tabel_sesuai_filter()
        return True

    def _buat_invoice_dari_resi(self, no_resi):
        """Kirim satu Resi terpilih ke alur pembuatan Invoice tanpa Billing Queue."""
        nomor = str(no_resi or "").strip().upper()
        data_manifest = self._item_data_by_resi.get(nomor) or {}
        if not nomor or not data_manifest:
            QMessageBox.warning(
                self, "Resi Tidak Ditemukan",
                "Data Resi pada baris terpilih tidak tersedia. Perbarui Manifest lalu coba kembali.",
            )
            return False
        metode_resi = db_service.normalisasi_metode_pembayaran(
            data_manifest.get("pembayaran"), default="TF (INVOICE)"
        )
        if metode_resi in {"CASH", "TF (RESI)"}:
            QMessageBox.information(
                self,
                "Pembayaran Langsung Resi",
                f"Resi {nomor} menggunakan metode {metode_resi}; Resi ini tidak dibuatkan Invoice.",
            )
            return False
        if data_manifest.get("invoice_ref"):
            QMessageBox.information(
                self, "Resi Sudah Ditagihkan",
                f"Resi {nomor} sudah terhubung ke Invoice. Gunakan menu Lihat Invoice.",
            )
            return False

        kode_cabang = str(data_manifest.get("kode_cabang") or self._kode_cabang_aktif()).strip().upper()
        try:
            # Re-query tepat sebelum masuk Invoice. Query ini juga memastikan
            # Resi belum terikat pada Invoice aktif di cabang yang sama.
            kandidat = db_service.ambil_resi_belum_ditagihkan(
                kode_cabang,
                semua_cabang=False,
                keyword=nomor,
                limit=20,
            ) or []
            data_resi = next(
                (
                    dict(item) for item in kandidat
                    if str(item.get("no_resi") or "").strip().upper() == nomor
                    and str(item.get("kode_cabang") or "").strip().upper() == kode_cabang
                ),
                None,
            )
            if data_resi is None:
                QMessageBox.information(
                    self, "Resi Tidak Tersedia",
                    f"Resi {nomor} sudah ditagihkan, tidak lagi tersedia, atau datanya berubah. "
                    "Perbarui Manifest sebelum membuat Invoice.",
                )
                return False
        except Exception as exc:
            QMessageBox.warning(
                self, "Gagal Memeriksa Resi",
                f"Status Resi {nomor} belum dapat diverifikasi. Invoice tidak dibuat.\n\n{exc}",
            )
            return False

        try:
            window = self.window()
            lazy_tab = getattr(window, "tab_invoice", None)
            tab_widget = getattr(window, "tabs", None)
            if lazy_tab is None:
                raise RuntimeError("Tab Invoice tidak ditemukan pada jendela utama.")
            if tab_widget is not None:
                tab_widget.setCurrentWidget(lazy_tab)
            invoice_widget = lazy_tab.ensure_loaded()
            if invoice_widget is None:
                raise RuntimeError("Tab Invoice belum siap dibuka.")
            handler = getattr(invoice_widget, "buat_invoice_dari_manifest", None)
            if not callable(handler):
                raise RuntimeError("Fungsi Buat Invoice dari Manifest belum tersedia.")
            return bool(handler(data_resi))
        except Exception as exc:
            QMessageBox.warning(
                self, "Gagal Membuka Invoice",
                f"Resi {nomor} belum dapat dimasukkan ke Invoice.\n\n{exc}",
            )
            return False

    @staticmethod
    def _parse_decimal_edit(value, label):
        """Parse format Indonesia: titik ribuan dan koma desimal."""
        teks = str(value or "").strip().replace(" ", "")
        if not teks:
            return Decimal(0)
        if teks.count(",") > 1:
            raise ValueError(f"{label} harus berupa angka yang valid.")
        # Titik selalu pemisah ribuan; koma menjadi pemisah desimal.
        teks = teks.replace(".", "").replace(",", ".")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", teks):
            raise ValueError(f"{label} harus berupa angka yang valid.")
        try:
            angka = Decimal(teks)
        except (InvalidOperation, ValueError):
            raise ValueError(f"{label} harus berupa angka yang valid.")
        if not angka.is_finite() or angka < 0:
            raise ValueError(f"{label} tidak boleh negatif atau tidak valid.")
        return angka

    @staticmethod
    def _parse_koli_edit(value):
        teks = str(value or "").strip()
        if not teks:
            return ""
        if not teks.isascii() or not teks.isdecimal():
            raise ValueError("Koli harus berupa angka bulat atau dikosongkan.")
        return teks

    @staticmethod
    def _parse_tagihan_edit(value):
        teks = str(value or "").strip()
        if not teks:
            return 0
        teks = re.sub(r"^RP\s*", "", teks, flags=re.IGNORECASE).strip()
        if not re.fullmatch(r"[0-9][0-9.,\s]*", teks):
            raise ValueError("Tagihan harus berupa nominal Rupiah positif atau dikosongkan.")
        angka = re.sub(r"[.,\s]", "", teks)
        return int(angka)

    @staticmethod
    def _label_info(value):
        label = QLabel(str(value or "—").strip() or "—")
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _edit_detail_resi(self, no_resi):
        """Popup detail Resi; hanya Koli, KG/M³, dan Tagihan yang dapat diedit."""
        if self._branch_access_mode in {"VIEW", "VIEW ONLY", "VIEW_ONLY"}:
            return False

        nomor = str(no_resi or "").strip().upper()
        kode_cabang = self._kode_cabang_aktif()
        if not nomor:
            return False

        try:
            snapshot = db_service.ambil_data_edit_buku_gudang(nomor, kode_cabang)
        except Exception as exc:
            QMessageBox.warning(
                self,
                "Edit Manifest Penagihan",
                f"Detail Resi {nomor} gagal dibaca.\n\n{exc}",
            )
            return False
        if not snapshot or not isinstance(snapshot.get("header"), dict):
            QMessageBox.warning(
                self, "Edit Manifest Penagihan",
                f"Data Resi {nomor} tidak ditemukan. Muat ulang Manifest Penagihan.",
            )
            return False

        header = snapshot["header"]
        baris_manifest = self._item_data_by_resi.get(nomor, {})
        daftar_barang = [dict(row) for row in (snapshot.get("barang") or [])]
        if not daftar_barang:
            nama_barang = str(baris_manifest.get("jenis_paket") or "").strip()
            daftar_barang = [{
                "nama_barang": nama_barang,
                "koli": "",
                "berat": 0,
                "cbm": 0,
            }]

        dialog = QDialog(self)
        dialog.setWindowTitle(f"Edit Detail Resi · {nomor}")
        dialog.setMinimumSize(900, 650)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        judul = QLabel(f"Detail Resi {nomor}")
        judul.setStyleSheet("font-size: 16px; font-weight: 700;")
        layout.addWidget(judul)

        # Informasi Resi dibuat read-only agar popup ini hanya mengedit
        # tiga kelompok data yang diminta.
        grup_info = QGroupBox("Informasi Resi")
        grid_info = QGridLayout(grup_info)
        info_fields = (
            ("Pengirim", header.get("pengirim")),
            ("HP Pengirim", header.get("hp_pengirim")),
            ("Penerima", header.get("penerima")),
            ("HP Penerima", header.get("hp_penerima")),
            ("Kota Asal", header.get("kota_asal")),
            ("Tujuan", self._kota_tujuan_tampilan(header.get("kota_tujuan"))),
            ("Alamat Pengirim", header.get("alamat_pengirim")),
            ("Alamat Penerima", header.get("alamat_penerima")),
            ("No. Manifest", header.get("no_manifest")),
            ("Keterangan", header.get("ket_manifest")),
        )
        for index, (caption, value) in enumerate(info_fields):
            row = index // 2
            col = (index % 2) * 2
            label_caption = QLabel(f"{caption}:")
            label_caption.setStyleSheet("font-weight: 600;")
            grid_info.addWidget(label_caption, row, col)
            grid_info.addWidget(self._label_info(value), row, col + 1)
        layout.addWidget(grup_info)

        grup_keberangkatan = QGroupBox("Informasi Keberangkatan")
        grid_keberangkatan = QGridLayout(grup_keberangkatan)
        kapal = baris_manifest.get("nama_kapal") or "—"
        truk = header.get("truk") or baris_manifest.get("truk") or "—"
        tanggal = self._tanggal_panjang(
            header.get("tanggal_keluar") or baris_manifest.get("tanggal_keluar")
        ) or "—"
        for column, (caption, value) in enumerate((
            ("Kapal", kapal), ("Truk", truk), ("Tanggal", tanggal),
        )):
            label_caption = QLabel(f"{caption}:")
            label_caption.setStyleSheet("font-weight: 600;")
            grid_keberangkatan.addWidget(label_caption, 0, column * 2)
            grid_keberangkatan.addWidget(self._label_info(value), 0, column * 2 + 1)
        layout.addWidget(grup_keberangkatan)

        grup_barang = QGroupBox("Detail Barang — edit Koli, KG, dan M³")
        layout_barang = QVBoxLayout(grup_barang)
        tabel_barang = QTableWidget(len(daftar_barang), 4, grup_barang)
        tabel_barang.setHorizontalHeaderLabels(("NAMA BARANG", "KOLI", "KG", "M³"))
        tabel_barang.verticalHeader().setVisible(False)
        tabel_barang.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tabel_barang.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        tabel_barang.setAlternatingRowColors(True)
        tabel_barang.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            tabel_barang.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        tabel_barang.setMinimumHeight(115)
        tabel_barang.setMaximumHeight(min(290, max(130, len(daftar_barang) * 42 + 42)))

        editor_barang = []
        for index, barang in enumerate(daftar_barang):
            nama_item = QTableWidgetItem(str(barang.get("nama_barang") or "—"))
            nama_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            tabel_barang.setItem(index, 0, nama_item)

            koli_edit = QLineEdit(str(barang.get("koli") or ""), tabel_barang)
            koli_edit.setPlaceholderText("Koli")
            koli_edit.setMaximumWidth(105)
            tabel_barang.setCellWidget(index, 1, koli_edit)

            berat_awal = barang.get("berat") or 0
            berat_value = self._format_angka_presisi(berat_awal)
            berat_edit = QLineEdit(berat_value, tabel_barang)
            berat_edit.setPlaceholderText("KG · koma untuk desimal")
            berat_edit.setMaximumWidth(125)
            tabel_barang.setCellWidget(index, 2, berat_edit)

            cbm_awal = barang.get("cbm") or 0
            cbm_value = self._format_angka_presisi(cbm_awal)
            cbm_edit = QLineEdit(cbm_value, tabel_barang)
            cbm_edit.setPlaceholderText("M³ · koma untuk desimal")
            cbm_edit.setMaximumWidth(125)
            tabel_barang.setCellWidget(index, 3, cbm_edit)
            editor_barang.append({
                "nama_barang": str(barang.get("nama_barang") or "").strip(),
                "koli": koli_edit,
                "berat": berat_edit,
                "berat_awal": berat_awal,
                "berat_text_awal": berat_value,
                "cbm": cbm_edit,
                "cbm_awal": cbm_awal,
                "cbm_text_awal": cbm_value,
            })
            tabel_barang.setRowHeight(index, 38)

        layout_barang.addWidget(tabel_barang)
        catatan_barang = QLabel(
            "Rincian di atas mengikuti detail barang Resi. Nama barang tidak dapat diubah dari popup ini. Gunakan titik untuk ribuan dan koma untuk desimal."
        )
        catatan_barang.setWordWrap(True)
        catatan_barang.setStyleSheet("color: #667085;")
        layout_barang.addWidget(catatan_barang)
        layout.addWidget(grup_barang)

        grup_tagihan = QGroupBox("Tagihan")
        form_tagihan = QFormLayout(grup_tagihan)
        tagihan_edit = QLineEdit(grup_tagihan)
        tagihan_awal = max(
            0,
            int(header.get("total_ongkir") or 0)
            or int(header.get("subtotal_ongkir") or 0),
        )
        tagihan_edit.setText(format_ke_rupiah(tagihan_awal) if tagihan_awal else "")
        tagihan_edit.setPlaceholderText("Nominal Rupiah, contoh: 1.250.000")
        form_tagihan.addRow("TAGIHAN (Rp)", tagihan_edit)
        layout.addWidget(grup_tagihan)
        if baris_manifest.get("invoice_ref"):
            info_invoice = QLabel(
                "Perubahan di popup ini memperbarui data Resi dan tab operasional. "
                "Nilai yang sudah tersimpan pada sheet Invoice tidak ikut berubah; "
                "koreksi nilai Invoice tetap dilakukan melalui tab Invoice."
            )
            info_invoice.setWordWrap(True)
            info_invoice.setStyleSheet("color: #9A6700;")
            layout.addWidget(info_invoice)

        tombol = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        tombol.button(QDialogButtonBox.StandardButton.Save).setText("Simpan")
        tombol.button(QDialogButtonBox.StandardButton.Cancel).setText("Batal")
        layout.addWidget(tombol)
        terapkan_style_input_global(dialog, self._tema_gelap_aktif())

        def simpan_popup():
            try:
                detail_payload = []
                for editor in editor_barang:
                    teks_berat = editor["berat"].text()
                    teks_cbm = editor["cbm"].text()
                    # Bila teks tidak berubah dari tampilan awal, pertahankan
                    # angka sumber persis seperti yang dibaca dari database.
                    # Ini mencegah edit TAGIHAN/KOLI membulatkan KG atau M³.
                    berat_baru = (
                        editor["berat_awal"]
                        if teks_berat == editor["berat_text_awal"]
                        else self._parse_decimal_edit(teks_berat, "Berat (KG)")
                    )
                    cbm_baru = (
                        editor["cbm_awal"]
                        if teks_cbm == editor["cbm_text_awal"]
                        else self._parse_decimal_edit(teks_cbm, "Kubikasi (M³)")
                    )
                    detail_payload.append({
                        "nama_barang": editor["nama_barang"],
                        "koli": self._parse_koli_edit(editor["koli"].text()),
                        "berat": berat_baru,
                        "cbm": cbm_baru,
                    })
                tagihan_baru = self._parse_tagihan_edit(tagihan_edit.text())
            except (ValueError, OverflowError) as exc:
                QMessageBox.warning(dialog, "Input Belum Valid", str(exc))
                return

            detail_lama = [
                {
                    "nama_barang": str(item.get("nama_barang") or "").strip().upper(),
                    "koli": str(item.get("koli") or "").strip(),
                    "berat": self._angka_data_kanonik(item.get("berat")),
                    "cbm": self._angka_data_kanonik(item.get("cbm")),
                }
                for item in (snapshot.get("barang") or [])
            ]
            detail_baru_normal = [
                {
                    "nama_barang": str(item.get("nama_barang") or "").strip().upper(),
                    "koli": str(item.get("koli") or "").strip(),
                    "berat": self._angka_data_kanonik(item.get("berat")),
                    "cbm": self._angka_data_kanonik(item.get("cbm")),
                }
                for item in detail_payload
            ]
            # Snapshot fallback dapat membentuk satu baris virtual dari header.
            # Bila memang tidak ada detail asli dan tidak ada nilai barang yang
            # dimasukkan, jangan membuat detail kosong baru tanpa kebutuhan.
            detail_changed = detail_baru_normal != detail_lama
            if not (snapshot.get("barang") or []) and detail_payload:
                detail_changed = any(
                    item["koli"] or item["berat"] > 0 or item["cbm"] > 0
                    for item in detail_baru_normal
                )

            tagihan_lama = max(
                0,
                int(header.get("total_ongkir") or 0)
                or int(header.get("subtotal_ongkir") or 0),
            )
            tagihan_changed = tagihan_baru != tagihan_lama
            if not detail_changed and not tagihan_changed:
                dialog.accept()
                return

            updates = {"total_ongkir": tagihan_baru} if tagihan_changed else {}
            try:
                berhasil = db_service.update_baris_buku_gudang(
                    nomor,
                    kode_cabang,
                    updates,
                    expected_revision=snapshot.get("revision"),
                    detail_barang=detail_payload if detail_changed else None,
                    audit_source="MANIFEST_PENAGIHAN",
                )
            except Exception as exc:
                QMessageBox.warning(
                    dialog, "Gagal Menyimpan",
                    f"Perubahan Resi {nomor} gagal disimpan.\n\n{exc}",
                )
                return

            if not berhasil:
                QMessageBox.warning(
                    dialog,
                    "Gagal Menyimpan",
                    "Data tidak tersimpan. Resi mungkin berubah di tab lain atau akses cabang tidak mengizinkan perubahan. Muat ulang Manifest lalu coba kembali.",
                )
                return

            # Detail KG/M³ kini bersumber dari data barang. Hapus override teks
            # lama agar tampilan Manifest membaca jumlah aktual yang baru.
            if detail_changed:
                try:
                    self._upsert_detail_penagihan(nomor, "kg_m3_manual", "")
                except Exception as exc:
                    QMessageBox.warning(
                        dialog, "Sebagian Data Tersimpan",
                        f"Detail Resi berhasil disimpan, tetapi override KG/M³ lama gagal dihapus.\n\n{exc}",
                    )
                    self._muat_tabel_sesuai_filter()
                    dialog.accept()
                    return

            self._muat_tabel_sesuai_filter()
            dialog.accept()

        tombol.accepted.connect(simpan_popup)
        tombol.rejected.connect(dialog.reject)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _buka_invoice_terkait(self, invoice_ref):
        """Buka workbook dan sheet Invoice yang tepat dari kolom Manifest."""
        no_invoice = str((invoice_ref or {}).get("no_invoice") or "").strip().upper()
        workbook_id = str((invoice_ref or {}).get("workbook_id") or "").strip()
        sheet_id = str((invoice_ref or {}).get("sheet_id") or "").strip()
        if not no_invoice:
            return False
        try:
            window = self.window()
            lazy_tab = getattr(window, "tab_invoice", None)
            tab_widget = getattr(window, "tabs", None)
            if lazy_tab is None:
                raise RuntimeError("Tab Invoice tidak ditemukan pada jendela utama.")
            if tab_widget is not None:
                tab_widget.setCurrentWidget(lazy_tab)
            invoice_widget = lazy_tab.ensure_loaded()
            if invoice_widget is None:
                raise RuntimeError("Tab Invoice belum siap dibuka.")

            workbook_aktif = str(getattr(invoice_widget, "workbook_id_aktif", "") or "").strip()
            if workbook_id:
                if workbook_aktif != workbook_id:
                    if not invoice_widget.load_workbook_invoice(workbook_id):
                        return False
                if sheet_id:
                    container = getattr(invoice_widget, "tabel_item_invoice", None)
                    activate = getattr(container, "activate_invoice_sheet", None)
                    if not callable(activate) or not activate(sheet_id):
                        raise RuntimeError("Sheet Invoice terkait belum dapat diaktifkan.")
                else:
                    # Fallback untuk data legacy yang belum menyimpan sheet_id.
                    if not invoice_widget.load_invoice_by_no(no_invoice):
                        return False
            else:
                if not invoice_widget.load_invoice_by_no(no_invoice):
                    return False
            return True
        except Exception as exc:
            QMessageBox.warning(
                self,
                "Gagal Membuka Invoice",
                f"Invoice {no_invoice} tidak dapat dibuka.\n\n{exc}",
            )
            return False

    def _lihat_riwayat_pembayaran(self, invoice_ref):
        no_invoice = str((invoice_ref or {}).get("no_invoice") or "").strip().upper()
        if not no_invoice:
            return False
        try:
            summary = db_service.ambil_ringkasan_pembayaran_invoice(no_invoice)
            payments = db_service.ambil_pembayaran_invoice(no_invoice) or []
            if not summary:
                raise RuntimeError("Data Invoice tidak ditemukan di database.")
        except Exception as exc:
            QMessageBox.warning(
                self,
                "Riwayat Pembayaran",
                f"Riwayat pembayaran Invoice {no_invoice} gagal dibaca.\n\n{exc}",
            )
            return False

        dialog = QDialog(self)
        label_pendek = self._label_invoice_singkat(no_invoice)
        dialog.setWindowTitle(f"Riwayat Pembayaran · {label_pendek}")
        dialog.setMinimumSize(760, 430)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(10)

        judul = QLabel(f"Riwayat Pembayaran Invoice {label_pendek}")
        judul.setStyleSheet("font-size: 15px; font-weight: 700;")
        subjudul = QLabel(no_invoice)
        subjudul.setStyleSheet("color: #667085;")
        layout.addWidget(judul)
        layout.addWidget(subjudul)

        ringkasan = QHBoxLayout()
        for caption, key in (
            ("Total Invoice", "total_tagihan"),
            ("Total Dibayar", "total_dibayar"),
            ("Sisa Tagihan", "sisa_tagihan"),
        ):
            nilai = int(summary.get(key) or 0)
            label = QLabel(f"{caption}\nRp {format_ke_rupiah(nilai)}")
            label.setStyleSheet(
                "QLabel { padding: 8px; border: 1px solid #D0D5DD; "
                "border-radius: 6px; font-weight: 600; }"
            )
            ringkasan.addWidget(label, 1)
        layout.addLayout(ringkasan)

        status = str(summary.get("status") or "BELUM LUNAS").strip().upper()
        label_status = QLabel(f"Status: {status}")
        label_status.setStyleSheet(
            "font-weight: 700; color: #18834B;" if status == "LUNAS"
            else "font-weight: 700; color: #B54708;"
        )
        layout.addWidget(label_status)

        tabel = QTableWidget(0, 5, dialog)
        tabel.setHorizontalHeaderLabels(
            ["TANGGAL", "METODE", "NOMINAL", "REFERENSI", "CATATAN"]
        )
        tabel.verticalHeader().setVisible(False)
        tabel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tabel.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tabel.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tabel.setAlternatingRowColors(True)
        tabel.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        tabel.horizontalHeader().setStretchLastSection(True)
        for index, width in enumerate((110, 105, 145, 150, 260)):
            tabel.setColumnWidth(index, width)

        for payment in payments:
            row_index = tabel.rowCount()
            tabel.insertRow(row_index)
            tanggal_raw = str(payment[1] or "").strip()
            tanggal = format_tanggal_ke_ui(tanggal_raw) or tanggal_raw
            nominal = int(payment[2] or 0)
            values = (
                tanggal,
                self._label_metode_payment(payment[3]),
                f"Rp {format_ke_rupiah(nominal)}",
                str(payment[4] or "—").strip() or "—",
                str(payment[5] or "—").strip() or "—",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 2:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                tabel.setItem(row_index, column, item)
        layout.addWidget(tabel, 1)

        if not payments:
            catatan = QLabel(
                "Invoice ini berstatus LUNAS dari pencatatan lama, tetapi rincian "
                "transaksi pembayaran belum tersedia."
                if status == "LUNAS"
                else "Belum ada transaksi pembayaran untuk Invoice ini."
            )
            catatan.setWordWrap(True)
            catatan.setStyleSheet("color: #667085;")
            layout.addWidget(catatan)

        tombol = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        tombol.rejected.connect(dialog.reject)
        tombol.accepted.connect(dialog.accept)
        layout.addWidget(tombol)
        dialog.exec()
        return True

    def _simpan_perubahan_sel(self, item):
        if self._sedang_memuat or item is None:
            return
        row_index = item.row()
        no_resi = self._row_resi_by_table_row.get(row_index)
        column = item.column()
        field = KOLOM_DATA_PENAGIHAN.get(column)
        if not no_resi or not field:
            return
        if self._branch_access_mode in {"VIEW", "VIEW ONLY", "VIEW_ONLY"}:
            self._muat_tabel_sesuai_filter()
            return

        nilai = item.text().strip()
        try:
            self._upsert_detail_penagihan(no_resi, field, nilai)
            item.setBackground(QColor("#C6E0B4"))
            item.setToolTip("Tersimpan pada rekap penagihan.")
        except (sqlite3.Error, PermissionError, ValueError) as exc:
            QMessageBox.warning(
                self,
                "Gagal menyimpan rekap penagihan",
                f"Perubahan untuk resi {no_resi} tidak tersimpan.\n\n{exc}",
            )
            self._muat_tabel_sesuai_filter()

    def _upsert_detail_penagihan(self, no_resi, field, value):
        if field not in set(KOLOM_DATA_PENAGIHAN.values()):
            raise ValueError("Kolom rekap penagihan tidak dikenal.")
        kode_cabang = self._kode_cabang_aktif()
        conn = None
        try:
            conn = db_service.get_db_connection()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"""
                INSERT INTO manifest_penagihan_detail (
                    kode_cabang, no_resi, {field}, updated_at
                ) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(kode_cabang, no_resi) DO UPDATE SET
                    {field} = excluded.{field}, updated_at = CURRENT_TIMESTAMP
                """,
                (kode_cabang, no_resi, value),
            )
            conn.commit()
        except Exception:
            if conn is not None and conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if conn is not None:
                conn.close()

    def ekspor_excel(self):
        """Ekspor rekap tahun terpilih; tahun berjalan dibatasi sampai bulan ini."""
        try:
            tahun = int(self.btn_tahun.text())
        except (TypeError, ValueError):
            QMessageBox.warning(
                self,
                "Ekspor Excel",
                "Tahun yang dipilih tidak valid.",
            )
            return

        tanggal_sekarang = datetime.now()
        if tahun > tanggal_sekarang.year:
            QMessageBox.information(
                self,
                "Ekspor Excel",
                "Tahun yang dipilih belum berjalan sehingga belum ada periode "
                "yang dapat diekspor.",
            )
            return

        bulan_terakhir = (
            tanggal_sekarang.month if tahun == tanggal_sekarang.year else 12
        )
        nama_bulan_terekspor = NAMA_BULAN[:bulan_terakhir]
        nama_default = f"Manifest Penagihan - {tahun}.xlsx"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Simpan Rekap Tahunan Manifest Penagihan",
            nama_default,
            "Excel Workbook (*.xlsx)",
        )
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"

        try:
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
            from openpyxl.utils import get_column_letter

            workbook = Workbook()
            workbook.properties.title = f"Manifest Penagihan {tahun}"
            workbook.properties.subject = (
                f"Rekap Manifest Penagihan Januari sampai "
                f"{nama_bulan_terekspor[-1]} {tahun}"
            )
            workbook.properties.creator = "Kargo"

            fill_header = PatternFill("solid", fgColor="F4C7F3")
            fill_group = PatternFill("solid", fgColor="DDEBF7")
            fill_even = PatternFill("solid", fgColor="D9EAD3")
            fill_odd = PatternFill("solid", fgColor="E2F0D9")
            fill_total = PatternFill("solid", fgColor="FFF2CC")
            thin_grey = Side(style="thin", color="9A9A9A")
            border = Border(
                left=thin_grey,
                right=thin_grey,
                top=thin_grey,
                bottom=thin_grey,
            )
            widths = (12, 18, 32, 32, 22, 32, 12, 18, 20, 14, 40, 18)

            jumlah_resi_tahunan = 0
            jumlah_manifest_tahunan = 0
            total_tagihan_tahunan = Decimal(0)

            for nomor_bulan, nama_bulan in enumerate(nama_bulan_terekspor, start=1):
                # Workbook default menyediakan satu worksheet; gunakan untuk
                # Januari dan buat worksheet bulan berikutnya secara berurutan.
                sheet = (
                    workbook.active
                    if nomor_bulan == 1
                    else workbook.create_sheet()
                )
                sheet.title = nama_bulan
                sheet.sheet_view.showGridLines = False
                sheet.freeze_panes = "A3"

                # Proses satu bulan pada satu waktu agar seluruh data tahunan
                # tidak perlu ditahan sekaligus di memori.
                bulan_key = f"{tahun:04d}-{nomor_bulan:02d}"
                data_bulan = self._ambil_data_bulan(
                    bulan_key,
                    tampilkan_error=False,
                )
                groups = []
                for row_data in data_bulan:
                    group_key = (
                        row_data.get("tanggal_keluar", ""),
                        row_data.get("no_manifest", ""),
                    )
                    if not groups or groups[-1]["key"] != group_key:
                        groups.append({
                            "key": group_key,
                            "tanggal_keluar": row_data.get("tanggal_keluar", ""),
                            "no_manifest": row_data.get("no_manifest", ""),
                            "truk": row_data.get("truk", ""),
                            "nama_kapal": row_data.get("nama_kapal", ""),
                            "note_manifest": row_data.get("note_manifest", ""),
                            "items": [],
                        })
                    groups[-1]["items"].append(row_data)

                total_bulan = sum(
                    (
                        self._angka_tagihan(item.get("tagihan"))
                        for item in data_bulan
                    ),
                    Decimal(0),
                )
                if not total_bulan.is_finite():
                    total_bulan = Decimal(0)

                jumlah_resi_bulan = len(data_bulan)
                jumlah_manifest_bulan = len(groups)
                jumlah_resi_tahunan += jumlah_resi_bulan
                jumlah_manifest_tahunan += jumlah_manifest_bulan
                total_tagihan_tahunan += total_bulan

                label_bulan = f"{nama_bulan} {tahun}"
                sheet.append([
                    f"{label_bulan}: {jumlah_manifest_bulan} manifest · "
                    f"{jumlah_resi_bulan} resi · "
                    f"Total tagihan: Rp {format_ke_rupiah(int(total_bulan))}"
                ])
                sheet.merge_cells(
                    start_row=1,
                    start_column=1,
                    end_row=1,
                    end_column=len(KOLOM),
                )
                summary_cell = sheet.cell(1, 1)
                summary_cell.fill = fill_group
                summary_cell.font = Font(bold=True, color="202020")
                summary_cell.alignment = Alignment(
                    horizontal="left",
                    vertical="center",
                )
                for col in range(1, len(KOLOM) + 1):
                    sheet.cell(1, col).fill = fill_group
                    sheet.cell(1, col).border = border
                sheet.row_dimensions[1].height = 24

                sheet.append(list(KOLOM))
                for cell in sheet[2]:
                    cell.fill = fill_header
                    cell.font = Font(bold=True, color="202020")
                    cell.alignment = Alignment(
                        horizontal="center",
                        vertical="center",
                    )
                    cell.border = border
                sheet.row_dimensions[2].height = 24

                if not data_bulan:
                    sheet.merge_cells(
                        start_row=3,
                        start_column=1,
                        end_row=3,
                        end_column=len(KOLOM),
                    )
                    empty_cell = sheet.cell(3, 1)
                    empty_cell.value = "Tidak ada data Manifest Penagihan pada bulan ini."
                    empty_cell.font = Font(italic=True, color="777777")
                    empty_cell.alignment = Alignment(
                        horizontal="left",
                        vertical="center",
                    )
                    empty_cell.border = border
                    sheet.row_dimensions[3].height = 22
                else:
                    for group in groups:
                        start_row = sheet.max_row + 1
                        sheet.append(
                            [self._judul_grup(group)] + [None] * (len(KOLOM) - 1)
                        )
                        sheet.merge_cells(
                            start_row=start_row,
                            start_column=1,
                            end_row=start_row,
                            end_column=len(KOLOM),
                        )
                        group_cell = sheet.cell(start_row, 1)
                        group_cell.fill = fill_group
                        group_cell.font = Font(bold=True, color="202020")
                        group_cell.alignment = Alignment(
                            horizontal="left",
                            vertical="center",
                        )
                        for col in range(1, len(KOLOM) + 1):
                            sheet.cell(start_row, col).fill = fill_group
                            sheet.cell(start_row, col).border = border

                        # Pola zebra dimulai ulang pada setiap grup, sejalan
                        # dengan tampilan tabel Manifest Penagihan.
                        for item_index, row_data in enumerate(group["items"]):
                            nominal = self._angka_tagihan(row_data.get("tagihan"))
                            if not nominal.is_finite():
                                nominal = Decimal(0)
                            nominal_excel = (
                                int(nominal)
                                if nominal == nominal.to_integral_value()
                                else float(nominal)
                            ) if nominal else None

                            row_values = [
                                str(row_data.get("no_manifest") or ""),
                                str(row_data.get("no_resi") or ""),
                                str(row_data.get("pengirim") or ""),
                                str(row_data.get("penerima") or ""),
                                self._kota_tujuan_tampilan(row_data.get("tujuan")),
                                str(row_data.get("jenis_paket") or ""),
                                str(row_data.get("koli") or ""),
                                self._kg_m3_tampilan(row_data),
                                nominal_excel,
                                str(row_data.get("invoice_label") or ""),
                                str(row_data.get("payment_summary") or ""),
                                str(row_data.get("sjb") or ""),
                            ]
                            sheet.append(row_values)
                            sheet_row = sheet.max_row
                            fill = fill_even if item_index % 2 == 0 else fill_odd
                            for cell in sheet[sheet_row]:
                                cell.fill = fill
                                cell.border = border
                                cell.font = Font(color="202020")
                                cell.alignment = Alignment(vertical="center")
                            sheet.cell(sheet_row, 8).number_format = "@"
                            sheet.cell(sheet_row, 9).number_format = '"Rp" #,##0'

                    jumlah_resi = jumlah_resi_bulan
                    sheet.append([
                        f"TOTAL TRANSAKSI | {jumlah_manifest_bulan} MANIFEST | "
                        f"{jumlah_resi} RESI",
                        "", "", "", "", "", "", "",
                        int(total_bulan),
                        "", "", "",
                    ])
                    total_row = sheet.max_row
                    sheet.merge_cells(
                        start_row=total_row,
                        start_column=1,
                        end_row=total_row,
                        end_column=8,
                    )
                    sheet.merge_cells(
                        start_row=total_row,
                        start_column=10,
                        end_row=total_row,
                        end_column=len(KOLOM),
                    )
                    for cell in sheet[total_row]:
                        cell.fill = fill_total
                        cell.font = Font(bold=True, color="202020")
                        cell.border = border
                        cell.alignment = Alignment(vertical="center")
                    sheet.cell(total_row, 9).number_format = '"Rp" #,##0'

                for index, width in enumerate(widths, start=1):
                    sheet.column_dimensions[get_column_letter(index)].width = width

            workbook.active = 0
            workbook.save(path)
            QMessageBox.information(
                self,
                "Ekspor Excel",
                f"Rekap tahunan {tahun} berhasil diekspor ke:\n{path}\n\n"
                f"{bulan_terakhir} worksheet (Januari–{nama_bulan_terekspor[-1]}) · "
                f"{jumlah_manifest_tahunan} manifest · "
                f"{jumlah_resi_tahunan} resi · "
                f"Total tagihan: Rp {format_ke_rupiah(int(total_tagihan_tahunan))}",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Ekspor Excel gagal", str(exc))

    def _cari_item_tabel(self, no_resi, column):
        row = self._table_row_by_resi.get(no_resi)
        return self.tabel.item(row, column) if row is not None else None

    def _tampilkan_error_db(self, judul, exc):
        QMessageBox.warning(self, judul, str(exc))
