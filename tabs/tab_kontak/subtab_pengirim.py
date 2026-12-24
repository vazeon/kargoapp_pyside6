# tabs/tab_kontak/subtab_pengirim.py
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from config import CURRENT_SESSION, BRANCH_ACCESS_VIEW
import services.database_service as db_service
from themes.modules.kontak_armada import get_kontak_riwayat_styles
from utils.input_style_helper import (
    atur_tinggi_input,
    paksa_kapital_lineedit as helper_paksa_kapital_lineedit,
    terapkan_style_input_global,
)
from utils.typography import get_fixed_font_sizes_pt, get_font_weights, get_master_font
import utils.zoom as zoom_helper
from utils.mixins import ZoomTableMixin
from utils.number_formatters import format_angka_indonesia
from utils.table_helper import ModelTableView, terapkan_tema_tabel
from utils.date_ind_format import format_tanggal_ke_ui

_FONT_WEIGHTS = get_font_weights()


KONTAK_SUBTAB_MARGINS = (0, 0, 0, 0)
KONTAK_SPACING = 8
KONTAK_SPLITTER_INITIAL_SIZES = (650, 450)
KONTAK_PANEL_MIN_WIDTH = 400
KONTAK_PANEL_MAX_WIDTH = 1400
KONTAK_PANEL_MARGINS = (8, 8, 8, 8)
KONTAK_SEARCH_WIDTH = 230
KONTAK_HISTORY_SEARCH_WIDTH = 180
KONTAK_ADD_BUTTON_HEIGHT = 30
KONTAK_ADD_DIALOG_MIN_WIDTH = 660
KONTAK_ADD_DIALOG_MARGINS = (24, 22, 24, 22)
KONTAK_ADD_DIALOG_SPACING = 18
KONTAK_ADD_FORM_HORIZONTAL_SPACING = 20
KONTAK_ADD_FORM_VERTICAL_SPACING = 14
KONTAK_ADD_FIELD_MIN_WIDTH = 400
KONTAK_HISTORY_COLUMN_WIDTHS = (95, 100, 140, 50, 60, 60, 90)
KONTAK_PENGIRIM_COLUMN_WIDTHS = (50, 90, 180, 130, 260, 120)


def _buat_font_pt(ukuran_pt: float, *, weight: str = "regular") -> QFont:
    font = QFont(get_master_font())
    font.setPointSizeF(float(ukuran_pt))
    font.setWeight(QFont.Weight(_FONT_WEIGHTS[weight]))
    return font


class SubTabPengirim(QWidget, ZoomTableMixin):
    KOL_NO = 0
    KOL_ID = 1
    KOL_NAMA_PENGIRIM = 2
    KOL_TELEPON = 3
    KOL_ALAMAT = 4
    KOL_KOTA = 5

    SETTINGS_ORGANIZATION = "EkspedisiApp"
    # Lebar kolom harus memakai key zoom yang sama dengan TabKontak.
    ZOOM_KEY = "TabKontak"
    SETTINGS_APPLICATION = "SubTabMasterPengirim"

    KOLOM_PENCARIAN = (KOL_NAMA_PENGIRIM, KOL_TELEPON, KOL_ALAMAT, KOL_KOTA)
    HEADER_PENGIRIM = ("NO.", "ID SHIPPER", "NAMA PENGIRIM", "NO. HP", "ALAMAT", "KOTA")
    HEADER_HISTORI = ("TANGGAL", "NO. RESI", "PENERIMA", "KOLI", "BERAT (kg)", "KUBIK (m3)", "ONGKIR (Rp)")
    LEBAR_PENGIRIM = KONTAK_PENGIRIM_COLUMN_WIDTHS
    LEBAR_HISTORI = KONTAK_HISTORY_COLUMN_WIDTHS

    def __init__(self):
        super().__init__()
        self._branch_access_mode = "FULL"
        self._sedang_menerapkan_zoom = False
        self._data_loaded = False

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.filter_pencarian_tabel)

        self._history_search_timer = QTimer(self)
        self._history_search_timer.setSingleShot(True)
        self._history_search_timer.setInterval(250)
        self._history_search_timer.timeout.connect(self.filter_pencarian_histori)

        self.init_ui()

    def set_branch_access_mode(self, mode):
        """Atur akses tambah/edit Pengirim sesuai mode akses cabang."""
        self._branch_access_mode = str(mode or "FULL").strip().upper()
        view_only = self._branch_view_only()
        if hasattr(self, "btn_tambah_pengirim"):
            self.btn_tambah_pengirim.setEnabled(not view_only)

    def _branch_view_only(self):
        return self._branch_access_mode in {
            BRANCH_ACCESS_VIEW, "VIEW ONLY", "VIEW_ONLY",
        }

    def init_ui(self):
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout_utama = QVBoxLayout(self)
        layout_utama.setContentsMargins(*KONTAK_SUBTAB_MARGINS)
        layout_utama.setSpacing(KONTAK_SPACING)

        self.panel_kiri = self._bangun_panel_pengirim()
        self.panel_kanan = self._bangun_panel_histori()

        zoom_helper.pasang_ctrl_scroll_zoom(
            self.tabel_pengirim,
            self._ubah_zoom_ctrl_scroll,
        )
        zoom_helper.pasang_ctrl_scroll_zoom(
            self.tabel_histori,
            self._ubah_zoom_ctrl_scroll,
        )

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.addWidget(self.panel_kiri)
        self.splitter.addWidget(self.panel_kanan)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes(KONTAK_SPLITTER_INITIAL_SIZES)
        self.splitter.setHandleWidth(1)
        self.splitter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout_utama.addWidget(self.splitter)

        self.refresh_session_ui()
        self.sesuaikan_tema_lokal()

    def _bangun_panel_pengirim(self):
        panel = QWidget()
        panel.setMinimumWidth(KONTAK_PANEL_MIN_WIDTH)
        panel.setMaximumWidth(KONTAK_PANEL_MAX_WIDTH)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(*KONTAK_PANEL_MARGINS)
        layout.setSpacing(KONTAK_SPACING)

        self.lbl_judul = QLabel("List Pengirim")
        self.lbl_judul.setFont(
            _buat_font_pt(get_fixed_font_sizes_pt()["subtitle"], weight="medium")
        )
        self.txt_cari = self._buat_input_cari(
            "Cari pengirim...", KONTAK_SEARCH_WIDTH, self._search_timer
        )
        self.btn_tambah_pengirim = QPushButton("+ Tambah Pengirim")
        self.btn_tambah_pengirim.setFixedHeight(KONTAK_ADD_BUTTON_HEIGHT)
        self.btn_tambah_pengirim.clicked.connect(self.tampilkan_dialog_tambah_pengirim)

        header = self._buat_header(self.lbl_judul, self.txt_cari)
        header.insertWidget(2, self.btn_tambah_pengirim)
        layout.addLayout(header)

        self.tabel_pengirim = ModelTableView(parent=self)
        self._konfigurasi_tabel(
            self.tabel_pengirim,
            self.HEADER_PENGIRIM,
            editable=True,
        )
        self.tabel_pengirim.setColumnHidden(self.KOL_ID, True)
        self.tabel_pengirim.clicked.connect(
            lambda index: self.pilih_pengirim_tampilkan_histori(
                index.row(), index.column()
            )
        )
        self.tabel_pengirim.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabel_pengirim.customContextMenuRequested.connect(self.show_context_menu)
        self.load_lebar_kolom(self.tabel_pengirim)
        self.tabel_pengirim.horizontalHeader().sectionResized.connect(
            lambda _index, _old, _new: self.simpan_lebar_kolom(self.tabel_pengirim)
        )
        layout.addWidget(self.tabel_pengirim)
        return panel

    def _bangun_panel_histori(self):
        panel = QWidget()
        panel.setMinimumWidth(KONTAK_PANEL_MIN_WIDTH)
        panel.setMaximumWidth(KONTAK_PANEL_MAX_WIDTH)
        panel.setObjectName("panelHistori")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(*KONTAK_PANEL_MARGINS)
        layout.setSpacing(KONTAK_SPACING)

        self.lbl_judul_histori = QLabel("Riwayat Pengiriman")
        self.lbl_judul_histori.setFont(
            _buat_font_pt(get_fixed_font_sizes_pt()["body"], weight="medium")
        )
        self.txt_cari_histori = self._buat_input_cari(
            "Cari di histori ini...", KONTAK_HISTORY_SEARCH_WIDTH, self._history_search_timer
        )
        layout.addLayout(self._buat_header(self.lbl_judul_histori, self.txt_cari_histori))

        self.tabel_histori = ModelTableView(parent=self)
        self._konfigurasi_tabel(self.tabel_histori, self.HEADER_HISTORI)
        self.load_lebar_kolom_histori(self.tabel_histori)
        self.tabel_histori.horizontalHeader().sectionResized.connect(
            lambda _index, _old, _new: self.simpan_lebar_kolom_histori(self.tabel_histori)
        )
        layout.addWidget(self.tabel_histori)
        return panel

    @staticmethod
    def _buat_header(label, input_cari):
        layout = QHBoxLayout()
        layout.addWidget(label)
        layout.addStretch()
        layout.addWidget(input_cari)
        return layout

    def _buat_input_cari(self, placeholder, lebar, timer_obj):
        widget = QLineEdit()
        widget.setPlaceholderText(placeholder)
        widget.setFixedWidth(lebar)
        widget.setObjectName("globalSearchInput")
        atur_tinggi_input(widget)

        widget.textChanged.connect(
            lambda _text, w=widget: helper_paksa_kapital_lineedit(w)
        )
        widget.textChanged.connect(lambda: timer_obj.start())
        return widget

    @staticmethod
    def _konfigurasi_tabel(tabel, headers, *, editable=False):
        tabel.setColumnCount(len(headers))
        tabel.setHorizontalHeaderLabels(list(headers))
        tabel.verticalHeader().setVisible(False)
        tabel.setAlternatingRowColors(True)
        # Data master diedit dari popup klik-kanan, bukan inline.
        tabel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        if editable:
            tabel.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            tabel.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = tabel.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        header.setSectionsClickable(True)
        header.setSectionsMovable(False)

    def refresh_session_ui(self):
        self.load_data_pengirim()
        self.filter_pencarian_tabel()
        self._data_loaded = True

    def showEvent(self, event):
        super().showEvent(event)
        if not self._data_loaded:
            self.refresh_session_ui()

    def _tema_gelap_aktif(self):
        win = self.window()
        return bool(win and hasattr(win, "current_theme") and win.current_theme == "dark")

    @staticmethod
    def _filter_tabel(tabel, keyword, columns):
        keyword = keyword.lower().strip()
        for row in range(tabel.rowCount()):
            if hasattr(tabel, "searchText"):
                match = keyword in tabel.searchText(row, columns)
            else:
                match = any(
                    (item := tabel.item(row, col))
                    and keyword in item.text().casefold()
                    for col in columns
                )
            tabel.setRowHidden(row, not match)

    @db_service.profile_performance("KontakPengirim.search_filter", threshold=0.025)
    def filter_pencarian_tabel(self):
        self._filter_tabel(
            self.tabel_pengirim,
            self.txt_cari.text(),
            self.KOLOM_PENCARIAN,
        )

    @db_service.profile_performance("KontakPengirim.search_history", threshold=0.025)
    def filter_pencarian_histori(self):
        self._filter_tabel(
            self.tabel_histori,
            self.txt_cari_histori.text(),
            range(self.tabel_histori.columnCount()),
        )

    def _isi_baris_pengirim(self, baris, data):
        return (
            str(baris + 1),
            str(data[0] or ""),
            str(data[2] or ""),
            str(data[3] or ""),
            str(data[4] or ""),
            str(data[5] or ""),
        )

    def _buat_form_tambah_pengirim(self, initial_data=None, title="Tambah Pengirim"):
        dialog = QDialog(self)
        terapkan_style_input_global(dialog, self._tema_gelap_aktif())
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setMinimumWidth(KONTAK_ADD_DIALOG_MIN_WIDTH)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(*KONTAK_ADD_DIALOG_MARGINS)
        layout.setSpacing(KONTAK_ADD_DIALOG_SPACING)

        form = QFormLayout()
        form.setHorizontalSpacing(KONTAK_ADD_FORM_HORIZONTAL_SPACING)
        form.setVerticalSpacing(KONTAK_ADD_FORM_VERTICAL_SPACING)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        fields = {key: QLineEdit() for key in ("nama", "no_hp", "alamat", "kota")}
        for key, placeholder in (
            ("nama", "Nama pengirim"), ("no_hp", "No. HP"),
            ("alamat", "Alamat"), ("kota", "Kota"),
        ):
            fields[key].setPlaceholderText(placeholder)
            fields[key].setMinimumWidth(KONTAK_ADD_FIELD_MIN_WIDTH)
        if initial_data:
            for key in fields:
                fields[key].setText(str(initial_data.get(key, "") or ""))
        atur_tinggi_input(tuple(fields.values()))
        for key in ("nama", "alamat", "kota"):
            fields[key].textChanged.connect(
                lambda _text, w=fields[key]: helper_paksa_kapital_lineedit(w)
            )
        for label, key in (
            ("Nama Pengirim *", "nama"), ("No. HP", "no_hp"),
            ("Alamat", "alamat"), ("Kota", "kota"),
        ):
            form.addRow(label, fields[key])
        layout.addLayout(form)

        tombol = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        tombol.rejected.connect(dialog.reject)
        layout.addWidget(tombol)
        return dialog, fields, tombol

    def _simpan_pengirim_baru_dari_form(self, dialog, fields):
        if self._branch_view_only():
            return
        nama = fields["nama"].text().strip().upper()
        no_hp = fields["no_hp"].text().strip()
        alamat = fields["alamat"].text().strip().upper()
        kota = fields["kota"].text().strip().upper()
        if not nama:
            QMessageBox.warning(dialog, "Data Belum Lengkap", "Nama pengirim wajib diisi.")
            fields["nama"].setFocus()
            return

        sukses, pesan = db_service.tambah_master_pengirim(
            CURRENT_SESSION.get("kode_cabang", "PUSAT"), nama, no_hp, kota, alamat,
        )
        if not sukses:
            QMessageBox.warning(
                dialog, "Gagal Menambah Pengirim",
                pesan or "Data pengirim tidak dapat disimpan.",
            )
            return
        dialog.accept()
        self.refresh_session_ui()

    def tampilkan_dialog_tambah_pengirim(self):
        if self._branch_view_only():
            return
        dialog, fields, tombol = self._buat_form_tambah_pengirim()

        def simpan_pengirim_baru():
            self._simpan_pengirim_baru_dari_form(dialog, fields)

        tombol.accepted.connect(simpan_pengirim_baru)
        fields["nama"].setFocus()
        dialog.adjustSize()
        dialog.exec()

    def show_context_menu(self, pos):
        item = self.tabel_pengirim.itemAt(pos)
        if item is None:
            return
        self.tabel_pengirim.selectRow(item.row())
        menu = QMenu(self)
        action_edit = menu.addAction("Edit Pengirim...")
        if self._branch_view_only():
            action_edit.setEnabled(False)
        action = menu.exec(self.tabel_pengirim.viewport().mapToGlobal(pos))
        if action == action_edit:
            self.tampilkan_dialog_edit_pengirim(item.row())

    def tampilkan_dialog_edit_pengirim(self, row):
        if self._branch_view_only():
            return
        current = self.tabel_pengirim.model().rowValues(row)
        if not current:
            return
        initial = {
            "nama": current[self.KOL_NAMA_PENGIRIM],
            "no_hp": current[self.KOL_TELEPON],
            "alamat": current[self.KOL_ALAMAT],
            "kota": current[self.KOL_KOTA],
        }
        dialog, fields, tombol = self._buat_form_tambah_pengirim(
            initial_data=initial,
            title="Edit Pengirim",
        )
        tombol.accepted.connect(
            lambda: self._simpan_edit_pengirim_popup(row, dialog, fields)
        )
        fields["nama"].setFocus()
        dialog.adjustSize()
        dialog.exec()

    def _simpan_edit_pengirim_popup(self, row, dialog, fields):
        if self._branch_view_only():
            return
        current = self.tabel_pengirim.model().rowValues(row)
        if not current:
            return
        nama = fields["nama"].text().strip().upper()
        no_hp = fields["no_hp"].text().strip()
        alamat = fields["alamat"].text().strip().upper()
        kota = fields["kota"].text().strip().upper()
        if not nama:
            QMessageBox.warning(dialog, "Data Belum Lengkap", "Nama pengirim wajib diisi.")
            fields["nama"].setFocus()
            return
        try:
            sukses, pesan = db_service.update_master_pengirim_dari_tabel(
                str(current[self.KOL_ID]).strip(),
                CURRENT_SESSION.get("kode_cabang", "PUSAT"),
                nama, no_hp, kota, alamat,
            )
            if not sukses:
                QMessageBox.warning(
                    dialog,
                    "Gagal Mengubah Pengirim",
                    pesan or "Data pengirim tidak dapat diperbarui.",
                )
                return
            updated = list(current)
            updated[self.KOL_NAMA_PENGIRIM] = nama
            updated[self.KOL_TELEPON] = no_hp
            updated[self.KOL_ALAMAT] = alamat
            updated[self.KOL_KOTA] = kota
            self.tabel_pengirim.setRowValues(row, updated)
            self.filter_pencarian_tabel()
            dialog.accept()
            if self.tabel_pengirim.currentRow() == row:
                self.pilih_pengirim_tampilkan_histori(row, self.KOL_NAMA_PENGIRIM)
        except Exception as error:
            QMessageBox.critical(dialog, "Error", f"Gagal memperbarui pengirim: {error}")

    @db_service.profile_performance("KontakPengirim.load_data", threshold=0.05)
    def load_data_pengirim(self):
        tabel = self.tabel_pengirim
        tabel.setUpdatesEnabled(False)
        try:
            rows = db_service.ambil_semua_master_pengirim(
                CURRENT_SESSION.get("kode_cabang", "PUSAT")
            ) or []
            display_rows = [
                self._isi_baris_pengirim(baris, data)
                for baris, data in enumerate(rows)
            ]
            tabel.setRows(
                display_rows,
                alignments=(
                    Qt.AlignmentFlag.AlignCenter,
                    Qt.AlignmentFlag.AlignCenter,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignCenter,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            self.tabel_histori.setRows([])
            self.lbl_judul_histori.setText("Riwayat Pengiriman")
        except Exception as e:
            print(f"Error Load Pengirim: {e}")
        finally:
            tabel.setUpdatesEnabled(True)

    def _isi_baris_histori(self, baris, h):
        ongkir = f"{int(h[6]):,}".replace(",", ".") if h[6] else "0"
        return (
            format_tanggal_ke_ui(h[0]),
            str(h[1]),
            str(h[2]),
            format_angka_indonesia(h[3], kosong_jika_nol=True, nilai_kosong="-"),
            format_angka_indonesia(h[4], kosong_jika_nol=True, nilai_kosong="-"),
            format_angka_indonesia(h[5], kosong_jika_nol=True, nilai_kosong="-"),
            ongkir,
        )

    def pilih_pengirim_tampilkan_histori(self, row, column):
        item_nama = self.tabel_pengirim.item(row, self.KOL_NAMA_PENGIRIM)
        if not item_nama:
            return

        nama_pengirim = item_nama.text()
        tabel = self.tabel_histori
        tabel.setUpdatesEnabled(False)
        try:
            histori_rows = db_service.ambil_histori_transaksi_by_pengirim(
                nama_pengirim,
                CURRENT_SESSION.get("kode_cabang", "PUSAT"),
            ) or []
            self.lbl_judul_histori.setText(f"Riwayat Pengiriman: {nama_pengirim}")
            display_rows = [
                self._isi_baris_histori(baris, histori)
                for baris, histori in enumerate(histori_rows)
            ]
            tabel.setRows(
                display_rows,
                alignments=(
                    Qt.AlignmentFlag.AlignCenter,
                    Qt.AlignmentFlag.AlignCenter,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            self.filter_pencarian_histori()
        except Exception as e:
            print(f"Error Load Histori Pengirim: {e}")
        finally:
            tabel.setUpdatesEnabled(True)

    def _settings_kolom(self):
        return QSettings(self.SETTINGS_ORGANIZATION, self.SETTINGS_APPLICATION)

    def _simpan_lebar(self, tabel, key):
        if self._sedang_menerapkan_zoom:
            return
        # Simpan lebar dasar menggunakan faktor responsive + zoom yang sama
        # dengan yang dipakai zoom_helper.terapkan_zoom_tabel().
        widths = self._lebar_dasar_tabel(tabel, zoom_key=self.ZOOM_KEY)
        self._perbarui_cache_lebar_zoom(tabel, widths)

        settings = self._settings_kolom()
        settings.setValue(key, [int(width) for width in widths])
        settings.sync()

    def _muat_lebar(self, tabel, key, defaults):
        widths = self._settings_kolom().value(key)
        if widths:
            for index, width in enumerate(widths):
                if index < tabel.columnCount():
                    tabel.setColumnWidth(index, int(width))
        else:
            for index, width in enumerate(defaults):
                if index < tabel.columnCount():
                    tabel.setColumnWidth(index, width)
        self._perbarui_cache_lebar_zoom(
            tabel,
            [tabel.columnWidth(i) for i in range(tabel.columnCount())],
        )

    def simpan_lebar_kolom(self, t):
        self._simpan_lebar(t, "lebar_kolom_pengirim")

    def load_lebar_kolom(self, t):
        self._muat_lebar(t, "lebar_kolom_pengirim", self.LEBAR_PENGIRIM)
        self._perbarui_cache_lebar_zoom(
            t,
            [t.columnWidth(i) for i in range(t.columnCount())],
        )

    def simpan_lebar_kolom_histori(self, t):
        self._simpan_lebar(t, "lebar_kolom_histori_pengirim")

    def load_lebar_kolom_histori(self, t):
        self._muat_lebar(t, "lebar_kolom_histori_pengirim", self.LEBAR_HISTORI)

    def _terapkan_font_dasar(self):
        ukuran = get_fixed_font_sizes_pt()
        for widget, token, weight in (
            (self.lbl_judul, "subtitle", "medium"),
            (self.lbl_judul_histori, "body", "medium"),
            (self.txt_cari, "body", "regular"),
            (self.txt_cari_histori, "body", "regular"),
            (self.btn_tambah_pengirim, "body", "regular"),
        ):
            widget.setFont(_buat_font_pt(ukuran[token], weight=weight))
        atur_tinggi_input((self.txt_cari, self.txt_cari_histori))

    def _ubah_zoom_ctrl_scroll(self, arah):
        nama_zoom = "TabKontak"
        z = zoom_helper.dapatkan_zoom_level(nama_zoom)
        z = zoom_helper.simpan_zoom_level(nama_zoom, z + int(arah))
        self.sesuaikan_tema_lokal()

    def sesuaikan_tema_lokal(self):
        is_dark = self._tema_gelap_aktif()
        z = zoom_helper.dapatkan_zoom_level("TabKontak")
        style = get_kontak_riwayat_styles(is_dark)

        for widget, key in (
            (self.lbl_judul, "judul"),
            (self.lbl_judul_histori, "judul_histori"),
            (self.panel_kanan, "panel"),
        ):
            widget.setStyleSheet(style[key])

        self._terapkan_font_dasar()
        terapkan_style_input_global(self, is_dark)

        self._sedang_menerapkan_zoom = True
        try:
            zoom_metrics = zoom_helper.dapatkan_metrik_zoom(z)
            for tabel in (self.tabel_pengirim, self.tabel_histori):
                terapkan_tema_tabel(
                    tabel,
                    is_dark,
                    font_size_pt=zoom_metrics.font_base_pt,
                )
                zoom_helper.terapkan_zoom_tabel(tabel, z=z)
        finally:
            self._sedang_menerapkan_zoom = False