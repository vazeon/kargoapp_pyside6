# tabs/tab_invoice.py
import html
import csv
import hashlib
import io
import json
import logging
import os
import re

from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP, localcontext

from PySide6.QtCore import QDate, QRectF, QSettings, Qt, QTimer, Signal, QSignalBlocker
from PySide6.QtGui import QKeySequence, QPalette, QPen, QValidator
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFrame,
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from config import CURRENT_SESSION, muat_pengaturan_sistem
import services.database_service as db_service
import services.numbering_service as numbering_service
from services.export.dialogs import ExportDialogs, InvoiceExportDialog
from services.export.manager import ExportManager
from services.export.worker import ExportWorker
from services.export.exporters.invoice import InvoiceExporter

from themes.modules.invoice import get_invoice_dialog_styles, get_invoice_styles
from utils.input_style_helper import atur_tinggi_input, terapkan_style_input_global
from themes.components.calendar import terapkan_style_kalender

from utils.typography import (
    get_fixed_font_sizes,
    get_fixed_font_sizes_pt,
    konversi_style_font_ke_point,
)
from utils.printer.print_invoice import (
    cetak_invoice_langsung,
    tampilkan_preview_invoice,
    simpan_invoice_pdf,
)
from utils.printer.invoice_page_setup import (
    InvoicePageSetupDialog,
    muat_page_setup,
    page_setup_untuk_kertas,
    simpan_page_setup,
)
from utils.printer.invoice_pdfmake import (
    InvoicePdfPreviewDialog,
    cetak_pdfmake_bytes,
    simpan_pdfmake_bytes,
)
from utils.date_ind_format import format_tanggal_ke_db, format_tanggal_ke_ui
from utils.number_formatters import (
    rupiah_to_int,
    format_ke_rupiah,
    format_decimal_indonesia,
    format_input_ribuan_gaya_indonesia,
)
from utils.table_helper import (
    buat_tabel_item,
    pasang_header_wrap,
    pasang_style_tabel,
    terapkan_tema_tabel,
)
from utils.reset_form_helper import reset_form_input_global
from utils.tooltip_helper import set_tooltip
from utils.validators import UppercaseValidator
from utils.widget_helpers import blokir_signal_sementara
from utils.invoice_univer import InvoiceSheetContainer
from utils.number_preview_worker import NumberPreviewWorker

logger = logging.getLogger(__name__)

# KONFIGURASI TEMPLATE
INVOICE_TEMPLATES = {
    "Standar": {
        "version": 3,
        "layout": "standard",
        "amount_key": "amount",
        "columns": [
            {"key": "no", "title": "NO", "type": "integer", "width": 45},
            {"key": "resi", "title": "RESI", "type": "text", "width": 105},
            {"key": "destination", "title": "TUJUAN", "type": "text", "width": 135},
            {"key": "description", "title": "NAMA BARANG", "type": "text", "width": 210, "stretch": True},
            {"key": "package", "title": "KOLI", "type": "decimal", "width": 65},
            {"key": "weight", "title": "BERAT (KG)", "type": "decimal", "width": 85},
            {"key": "volume", "title": "KUBIK (M³)", "type": "decimal", "width": 90},
            {"key": "amount", "title": "ONGKIR (Rp)", "type": "currency", "width": 125},
        ],
    },
    "Logistik Berat": {
        "version": 2,
        "layout": "logistics",
        "amount_key": "amount",
        "columns": [
            {"key": "no", "title": "NO", "type": "integer", "width": 48},
            {"key": "resi", "title": "RESI", "type": "text", "width": 95},
            {"key": "destination", "title": "TUJUAN", "type": "text", "width": 145},
            {"key": "po_number", "title": "NO. PO", "type": "text", "width": 95},
            {"key": "description", "title": "JENIS BARANG", "type": "text", "width": 210, "stretch": True},
            {"key": "package", "title": "KOLI", "type": "decimal", "width": 70},
            {"key": "weight", "title": "BERAT", "type": "text", "width": 90},
            {"key": "tariff", "title": "TARIF (Rp)", "type": "currency", "width": 105},
            {"key": "amount", "title": "RUPIAH", "type": "currency", "width": 130},
        ],
    },
    "Ritel Samarinda": {
        "version": 2,
        "layout": "bill_ship",
        "amount_key": "amount",
        "formula": {
            "operation": "multiply",
            "sources": ["package", "price"],
            "target": "amount",
        },
        "columns": [
            {"key": "resi", "title": "RESI", "type": "text", "width": 85},
            {"key": "description", "title": "DESCRIPTION", "type": "text", "width": 310, "stretch": True},
            {"key": "package", "title": "KOLI", "type": "decimal", "width": 72},
            {"key": "ship_date", "title": "TGL KAPAL", "type": "date", "width": 105},
            {"key": "price", "title": "PRICE", "type": "currency", "width": 110},
            {"key": "amount", "title": "AMOUNT", "type": "currency", "width": 135},
        ],
    },
    "Proyek Batangan": {
        "version": 2,
        "layout": "bill_ship",
        "amount_key": "amount",
        "columns": [
            {"key": "resi", "title": "RESI", "type": "text", "width": 105},
            {"key": "description", "title": "DESCRIPTION", "type": "text", "width": 430, "stretch": True},
            {"key": "quantity", "title": "QTY", "type": "text", "width": 85},
            {"key": "destination", "title": "TUJUAN", "type": "text", "width": 170},
            {"key": "amount", "title": "AMOUNT", "type": "currency", "width": 145},
        ],
    },
}

# SPREADSHEET EDITOR

def _parse_invoice_number(value, data_type):
    text = str(value or "").strip()
    if text in {"", "-"}:
        return Decimal(0)
    # A trailing decimal separator with no digits is a transient zero-style
    # placeholder (for example "0,") in legacy Koli/measurement cells.
    if data_type == "decimal" and re.fullmatch(r"[+-]?0+[,.]0*", text):
        return Decimal(0)
    if data_type == "currency":
        text = re.sub(r"^Rp\s*", "", text, flags=re.IGNORECASE)
    if data_type in {"currency", "integer"}:
        pattern = r"(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+)(?:,0+)?"
        if not re.fullmatch(pattern, text):
            if re.fullmatch(r"[0-9]+\.0+", text):
                return Decimal(text)
            raise ValueError("Gunakan angka bulat nonnegatif, contoh 1500 atau 1.500.")
        text = text.split(",")[0].replace(".", "")
    elif "," in text:
        if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+),[0-9]+", text):
            raise ValueError("Gunakan angka desimal gaya Indonesia, contoh 1,5 atau 1.000,5.")
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+", text):
        # Dot-only groupings are Indonesian thousands separators, e.g. 1.000.
        text = text.replace(".", "")
    elif not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError("Gunakan angka desimal gaya Indonesia, contoh 1,5 atau 1.000,5.")
    return Decimal(text)


def _subtotal_resi_untuk_invoice(data):
    """Ambil subtotal tersimpan; None berarti nominal akan diisi di Invoice."""
    if not isinstance(data, dict):
        raise TypeError("Data Resi untuk Invoice harus berupa dictionary.")

    raw_subtotal = data.get("subtotal_ongkir")
    if raw_subtotal in (None, ""):
        return None

    subtotal = rupiah_to_int(raw_subtotal)
    if subtotal < 0:
        nomor = str(data.get("no_resi") or "(nomor tidak diketahui)").strip()
        raise ValueError(f"Resi {nomor} memiliki subtotal_ongkir negatif.")
    return subtotal


def _format_nilai_desimal_invoice(value):
    """Format ukuran Resi; nilai kosong/nol placeholder tetap ditampilkan kosong."""
    text = str(value if value is not None else "").strip()
    if text in {"", "-"} or re.fullmatch(r"[+-]?0+[,.]0*", text):
        return ""
    try:
        number = _parse_invoice_number(text, "decimal")
        # Data Resi lama memakai COALESCE(..., 0) sehingga kolom yang belum
        # diisi dapat tiba sebagai angka nol. Untuk Koli/Berat/Kubik, nol ini
        # adalah placeholder kosong, bukan nilai yang perlu dicetak.
        if number == 0:
            return ""
        return format_decimal_indonesia(number)
    except (TypeError, ValueError):
        # Jangan membuat seluruh Billing Queue gagal dimuat karena satu nilai
        # historis yang tidak valid; tampilkan nilai aslinya untuk pemeriksaan.
        return text


def _normalisasi_nilai_invoice(value, column):
    text = str(value if value is not None else "").strip()
    data_type = column.get("type", "text")
    measurement_key = str(column.get("key", "")).strip().lower() in {
        "package", "quantity", "weight", "volume",
    }
    if measurement_key and re.fullmatch(r"[+-]?0+(?:[,.]0*)?", text):
        return ""
    if data_type in {"integer", "decimal", "currency"}:
        number = _parse_invoice_number(text, data_type)
        if text in {"", "-"}:
            return text
        if measurement_key and number == 0:
            return ""
        if data_type == "currency":
            return format_ke_rupiah(int(number))
        if data_type == "integer":
            return str(int(number))
        return format_decimal_indonesia(number)
    if data_type == "date" and text not in {"", "-"}:
        tanggal_ui = format_tanggal_ke_ui(text)
        tanggal_validasi = QDate.fromString(tanggal_ui, "dd/MM/yyyy")
        if tanggal_validasi.isValid():
            return tanggal_ui
        raise ValueError("Tanggal tidak valid. Gunakan DD/MM/YYYY, contoh 12/09/2026.")
    return text.upper()


class InvoiceCellValidator(QValidator):
    def __init__(self, data_type, parent=None):
        super().__init__(parent)
        self.data_type = data_type

    def validate(self, text, pos):
        pattern = r"[0-9/\-]*" if self.data_type == "date" else r"[0-9.,\- ]*"
        if self.data_type == "currency":
            pattern = r"(?:[Rr](?:[Pp])?\s*)?[0-9.,\- ]*"
        state = self.State.Acceptable if re.fullmatch(pattern, text) else self.State.Invalid
        return state, text, pos


class InvoiceItemDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if not selected:
            super().paint(painter, option, index)
            return

        normal_option = QStyleOptionViewItem(option)
        normal_option.state &= ~(
            QStyle.StateFlag.State_Selected
            | QStyle.StateFlag.State_HasFocus
            | QStyle.StateFlag.State_MouseOver
        )
        super().paint(painter, normal_option, index)

        color = option.palette.color(
            QPalette.ColorGroup.Active, QPalette.ColorRole.Highlight,
        )
        painter.save()
        try:
            painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
            painter.setPen(QPen(color, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5))
        finally:
            painter.restore()

    def createEditor(self, parent, option, index):
        view = self.parent()
        if bool(getattr(view, "mutation_locked", False)):
            return None
        editor = QLineEdit(parent)
        column = self.parent().invoice_column(index.column())
        data_type = column.get("type", "text")
        if data_type in {"integer", "decimal", "currency", "date"}:
            editor.setValidator(InvoiceCellValidator(data_type, editor))
            if data_type == "currency":
                editor.textChanged.connect(
                    lambda _text=None, target=editor: format_input_ribuan_gaya_indonesia(target)
                )
            editor.setPlaceholderText(
                "DD/MM/YYYY" if data_type == "date" else
                "Desimal: 1,5 / 1.000,5" if data_type == "decimal" else "Angka bulat: 1.500"
            )
        else:
            editor.setValidator(UppercaseValidator(editor))
        return editor

    def setEditorData(self, editor, index):
        value = index.data(Qt.ItemDataRole.EditRole)
        editor.setText(str(value if value is not None else ""))
        editor.selectAll()

    def setModelData(self, editor, model, index):
        column = self.parent().invoice_column(index.column())
        try:
            value = _normalisasi_nilai_invoice(editor.text(), column)
        except ValueError:
            value = editor.text().strip().upper()
        model.setData(index, value, Qt.ItemDataRole.EditRole)


class InvoiceSheetModel(QTableWidget):
    sheetEdited = Signal()
    ROW_SOURCE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
    ROW_TEMPLATE_VALUES_ROLE = int(Qt.ItemDataRole.UserRole) + 2
    ROW_TOKEN_ROLE = int(Qt.ItemDataRole.UserRole) + 3

    def setItem(self, row, column, item):
        if item is not None:
            item.setFont(self.font())
        super().setItem(row, column, item)
        if self.signalsBlocked():
            parent = self.parent()
            refresh = getattr(parent, "refresh_univer", None)
            if (
                callable(refresh)
                and not getattr(parent, "_suppress_model_refresh", False)
                and not getattr(parent, "_applying_web_snapshot", False)
            ):
                QTimer.singleShot(0, refresh)

    def __init__(self, parent=None):
        super().__init__(parent)
        pasang_header_wrap(self)
        self.invoice_columns = []
        self.mutation_locked = False
        self.setItemDelegate(InvoiceItemDelegate(self))
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.verticalHeader().setDefaultSectionSize(28)
        self.verticalHeader().setMinimumSectionSize(24)

    def invoice_column(self, index):
        if 0 <= index < len(self.invoice_columns):
            return self.invoice_columns[index]
        return {"type": "text"}

    def set_mutation_locked(self, locked):
        """Kunci seluruh jalur edit tabel tanpa menonaktifkan baca/salin/cetak."""
        self.mutation_locked = bool(locked)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
            if self.mutation_locked
            else (
                QAbstractItemView.EditTrigger.DoubleClicked
                | QAbstractItemView.EditTrigger.EditKeyPressed
                | QAbstractItemView.EditTrigger.SelectedClicked
                | QAbstractItemView.EditTrigger.AnyKeyPressed
            )
        )

    def _boleh_mutasi(self):
        return not self.mutation_locked

    def _header_item_for_row(self, row):
        if row < 0 or row >= self.rowCount():
            return None
        header_item = self.verticalHeaderItem(row)
        if header_item is None:
            header_item = QTableWidgetItem(str(row + 1))
            header_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.setVerticalHeaderItem(row, header_item)
        return header_item

    def set_row_source_metadata(self, row, metadata):
        header_item = self._header_item_for_row(row)
        if header_item is None:
            return
        header_item.setData(
            self.ROW_SOURCE_ROLE,
            dict(metadata) if isinstance(metadata, dict) and metadata else None,
        )

    def row_source_metadata(self, row):
        header_item = self._header_item_for_row(row)
        metadata = header_item.data(self.ROW_SOURCE_ROLE) if header_item else None
        return dict(metadata) if isinstance(metadata, dict) else None

    def set_row_template_values(self, row, values):
        """Simpan nilai kolom yang sedang tidak ditampilkan oleh template aktif."""
        header_item = self._header_item_for_row(row)
        if header_item is None:
            return
        header_item.setData(
            self.ROW_TEMPLATE_VALUES_ROLE,
            deepcopy(values) if isinstance(values, dict) and values else None,
        )

    def row_template_values(self, row):
        header_item = self._header_item_for_row(row)
        values = (
            header_item.data(self.ROW_TEMPLATE_VALUES_ROLE)
            if header_item else None
        )
        return deepcopy(values) if isinstance(values, dict) else {}

    def set_row_token(self, row, token):
        header_item = self._header_item_for_row(row)
        if header_item is not None:
            header_item.setData(self.ROW_TOKEN_ROLE, str(token) if token else None)

    def row_token(self, row):
        header_item = self._header_item_for_row(row)
        token = header_item.data(self.ROW_TOKEN_ROLE) if header_item else None
        return str(token) if token else None

    def set_row_no_manual(self, row, manual=True):
        """Tandai nomor baris sebagai hasil edit manual user.

        Nomor manual (termasuk yang dikosongkan) tidak ditimpa renumber
        otomatis; baris lain tetap auto-generate urut.
        """
        hidden = self.row_template_values(row)
        if manual:
            hidden["__no_manual__"] = True
        else:
            hidden.pop("__no_manual__", None)
        self.set_row_template_values(row, hidden)

    def row_no_manual(self, row):
        return bool(self.row_template_values(row).get("__no_manual__"))

    def renumber_rows(self):
        """Jaga nomor urut visual dan kolom NO setelah perubahan struktur tabel."""
        no_column = next(
            (
                index for index, column in enumerate(self.invoice_columns)
                if column.get("key") == "no"
            ),
            -1,
        )
        with blokir_signal_sementara(self):
            # Resi multi-baris dihitung satu nomor: nomor hanya di baris
            # rincian pertama, baris lanjutan kosong dan tidak diisi ulang
            # saat dihapus, nomor berikutnya jatuh ke Resi sesudahnya.
            nomor = 0
            source_sebelumnya = None
            for row in range(self.rowCount()):
                header_item = self.verticalHeaderItem(row)
                if header_item is None:
                    header_item = QTableWidgetItem()
                    self.setVerticalHeaderItem(row, header_item)
                header_item.setText(str(row + 1))
                header_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                metadata = self.row_source_metadata(row) or {}
                kunci_source = (
                    str(metadata.get("no_resi") or "").strip().upper(),
                    str(metadata.get("kode_cabang") or "").strip().upper(),
                )
                baris_lanjutan = bool(
                    kunci_source[0]
                    and kunci_source == source_sebelumnya
                    and metadata.get("detail_urutan") is not None
                )
                source_sebelumnya = kunci_source if kunci_source[0] else None
                if baris_lanjutan:
                    teks_nomor = ""
                else:
                    nomor += 1
                    teks_nomor = str(nomor)

                if no_column >= 0:
                    item = self.item(row, no_column)
                    if item is None:
                        item = buat_tabel_item(teks_nomor)
                        self.setItem(row, no_column, item)
                    elif self.row_no_manual(row):
                        # Nomor hasil edit/hapus manual user dipertahankan.
                        # Baris ini tetap mengonsumsi satu slot urutan; bila
                        # isinya angka, urutan berikutnya melanjutkannya.
                        teks_manual = item.text().strip()
                        if teks_manual.isdigit():
                            nomor = int(teks_manual)
                    elif item.text() != teks_nomor:
                        item.setText(teks_nomor)
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        parent = self.parent()
        refresh = getattr(parent, "refresh_univer", None)
        if (
            callable(refresh)
            and not getattr(parent, "_suppress_model_refresh", False)
            and not getattr(parent, "_applying_web_snapshot", False)
        ):
            QTimer.singleShot(0, refresh)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selection()
            return
        if event.matches(QKeySequence.StandardKey.Paste):
            self.paste_selection()
            return
        if event.matches(QKeySequence.StandardKey.Cut):
            self.copy_selection()
            if self._boleh_mutasi():
                self.clear_selected_cells()
            return
        if event.matches(QKeySequence.StandardKey.Delete):
            self.clear_selected_cells()
            return
        if event.key() == Qt.Key.Key_Insert:
            self.insert_row_below()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._boleh_mutasi():
            row = max(self.currentRow(), 0)
            column = max(self.currentColumn(), 0) + 1
            if column >= self.columnCount():
                column = 0
                row += 1
            if row >= self.rowCount():
                self.insert_blank_row(self.rowCount())
            if self.rowCount() > 0 and self.columnCount() > 0:
                self.setCurrentCell(min(row, self.rowCount() - 1), column)
            return
        super().keyPressEvent(event)

    def copy_selection(self):
        ranges = self.selectedRanges()
        if not ranges:
            return

        selected_range = ranges[0]
        lines = []
        for row in range(selected_range.topRow(), selected_range.bottomRow() + 1):
            values = []
            for column in range(
                selected_range.leftColumn(),
                selected_range.rightColumn() + 1,
            ):
                item = self.item(row, column)
                values.append(item.text() if item else "")
            lines.append("\t".join(values))
        QApplication.clipboard().setText("\n".join(lines))

    def paste_selection(self):
        if not self._boleh_mutasi():
            return
        text = QApplication.clipboard().text()
        if not text:
            return

        start_row = max(self.currentRow(), 0)
        start_column = max(self.currentColumn(), 0)
        try:
            rows = list(csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True))
        except csv.Error as exc:
            QMessageBox.warning(self, "Tempel Excel", f"Format clipboard tidak valid:\n{exc}")
            return

        pending = []
        for row_offset, values in enumerate(rows):
            if start_column + len(values) > self.columnCount():
                QMessageBox.warning(self, "Tempel Excel", "Kolom clipboard melebihi sisa kolom tabel. Tidak ada data yang ditempel.")
                return
            for column_offset, value in enumerate(values):
                target_row = start_row + row_offset
                target_column = start_column + column_offset
                column = self.invoice_column(target_column)
                try:
                    value = _normalisasi_nilai_invoice(value, column)
                except ValueError as exc:
                    QMessageBox.warning(
                        self, "Tempel Excel",
                        f"Baris {target_row + 1}, kolom {column.get('title', target_column + 1)}:\n"
                        f"{exc}\nTidak ada data yang ditempel.",
                    )
                    return
                pending.append((target_row, target_column, value))

        updates_sebelumnya = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            with blokir_signal_sementara(self):
                for target_row, target_column, value in pending:
                    while target_row >= self.rowCount():
                        self.insertRow(self.rowCount())
                    item = self.item(target_row, target_column)
                    if item is None:
                        self.setItem(target_row, target_column, buat_tabel_item(value))
                    else:
                        item.setText(value)

                    column_config = self.invoice_column(target_column)
                    if column_config.get("key") == "no":
                        self.set_row_no_manual(target_row, True)
                    if column_config.get("key") == "resi":
                        metadata = self.row_source_metadata(target_row)
                        nomor_sumber = str((metadata or {}).get("no_resi") or "").strip().upper()
                        baris_lanjutan = bool(
                            metadata
                            and not str(value or "").strip()
                            and metadata.get("detail_urutan") is not None
                        )
                        if (
                            metadata
                            and str(value or "").strip().upper() != nomor_sumber
                            and not baris_lanjutan
                        ):
                            self.set_row_source_metadata(target_row, None)
                self.renumber_rows()
        finally:
            self.setUpdatesEnabled(updates_sebelumnya)

        self.sheetEdited.emit()

    def clear_selected_cells(self):
        if not self._boleh_mutasi():
            return
        selected = self.selectedItems()
        if not selected:
            return
        with blokir_signal_sementara(self):
            resi_column = next(
                (index for index, column in enumerate(self.invoice_columns)
                 if column.get("key") == "resi"),
                -1,
            )
            no_column = next(
                (index for index, column in enumerate(self.invoice_columns)
                 if column.get("key") == "no"),
                -1,
            )
            for item in selected:
                item.setText("")
                if item.column() == no_column:
                    self.set_row_no_manual(item.row(), True)
                if item.column() == resi_column:
                    self.set_row_source_metadata(item.row(), None)
            self.renumber_rows()
        self.sheetEdited.emit()

    def insert_blank_row(self, row=None):
        if not self._boleh_mutasi():
            return
        if row is None:
            row = self.rowCount()
        row = max(0, min(row, self.rowCount()))
        self.insertRow(row)
        self.renumber_rows()
        self.setCurrentCell(row, 0)
        self.sheetEdited.emit()

    def insert_row_above(self):
        row = self.currentRow()
        self.insert_blank_row(0 if row < 0 else row)

    def insert_row_below(self):
        row = self.currentRow()
        self.insert_blank_row(self.rowCount() if row < 0 else row + 1)

    def delete_selected_rows(self):
        if not self._boleh_mutasi():
            return
        rows = sorted({index.row() for index in self.selectedIndexes()}, reverse=True)
        if not rows and self.currentRow() >= 0:
            rows = [self.currentRow()]
        if not rows:
            return

        with blokir_signal_sementara(self):
            for row in rows:
                self.removeRow(row)

        if self.rowCount() == 0:
            self.insertRow(0)
        self.renumber_rows()
        self.sheetEdited.emit()

    def _row_values(self, row, missing_alignment=0):
        values = []
        for column in range(self.columnCount()):
            item = self.item(row, column)
            values.append((
                item.text() if item else "",
                item.textAlignment() if item else missing_alignment,
            ))
        return values

    def _set_row_values(self, row, values):
        for column, (value, alignment) in enumerate(values):
            self.setItem(row, column, buat_tabel_item(value, alignment=alignment))

    def duplicate_current_row(self):
        if not self._boleh_mutasi():
            return
        source_row = self.currentRow()
        if source_row < 0:
            return
        target_row = source_row + 1
        # Identitas source Resi tidak ikut disalin: baris hasil duplikasi
        # adalah baris manual baru. Menyalinnya membuat satu Resi terwakili
        # dua baris dan nominalnya terhitung ganda saat disimpan.
        source_template_values = self.row_template_values(source_row)
        with blokir_signal_sementara(self):
            values = self._row_values(source_row, Qt.AlignmentFlag.AlignLeft)
            self.insertRow(target_row)
            self._set_row_values(target_row, values)
            self.set_row_source_metadata(target_row, None)
            self.set_row_template_values(target_row, source_template_values)
            self.set_row_no_manual(target_row, False)
            self.set_row_token(target_row, None)
            self.renumber_rows()
        self.setCurrentCell(target_row, 0)
        self.sheetEdited.emit()

    def move_current_row(self, offset):
        if not self._boleh_mutasi():
            return
        source_row = self.currentRow()
        if source_row < 0:
            return
        target_row = source_row + offset
        if target_row < 0 or target_row >= self.rowCount():
            return

        source_metadata = self.row_source_metadata(source_row)
        target_metadata = self.row_source_metadata(target_row)
        source_template_values = self.row_template_values(source_row)
        target_template_values = self.row_template_values(target_row)
        with blokir_signal_sementara(self):
            source_values = self._row_values(source_row)
            target_values = self._row_values(target_row)
            self._set_row_values(source_row, target_values)
            self._set_row_values(target_row, source_values)
            self.set_row_source_metadata(source_row, target_metadata)
            self.set_row_source_metadata(target_row, source_metadata)
            self.set_row_template_values(source_row, target_template_values)
            self.set_row_template_values(target_row, source_template_values)
            source_token = self.row_token(source_row)
            target_token = self.row_token(target_row)
            self.set_row_token(source_row, target_token)
            self.set_row_token(target_row, source_token)
            self.renumber_rows()

        self.setCurrentCell(target_row, max(self.currentColumn(), 0))
        self.sheetEdited.emit()

    def clear_all_rows(self):
        if not self._boleh_mutasi():
            return
        with blokir_signal_sementara(self):
            self.setRowCount(1)
            for column in range(self.columnCount()):
                self.setItem(0, column, buat_tabel_item(""))
            # Baris kosong yang tersisa tidak boleh tetap terhubung ke
            # Resi lama lewat source/template metadata atau row token.
            self.set_row_source_metadata(0, None)
            self.set_row_template_values(0, None)
            self.set_row_token(0, None)
            self.renumber_rows()
        self.setCurrentCell(0, 0)
        self.sheetEdited.emit()

    def _show_context_menu(self, position):
        menu = QMenu(self)
        act_insert_above = menu.addAction("Tambah Baris di Atas")
        act_insert_below = menu.addAction("Tambah Baris di Bawah")
        act_duplicate = menu.addAction("Duplikat Baris")
        menu.addSeparator()
        act_copy = menu.addAction("Salin")
        act_paste = menu.addAction("Tempel")
        act_clear = menu.addAction("Kosongkan Sel")
        menu.addSeparator()
        act_delete = menu.addAction("Hapus Baris")

        boleh_mutasi = self._boleh_mutasi()
        for action in (
            act_insert_above,
            act_insert_below,
            act_duplicate,
            act_paste,
            act_clear,
            act_delete,
        ):
            action.setEnabled(boleh_mutasi)

        context_widget = getattr(self, "_context_widget", None) or self.viewport()
        selected = menu.exec(context_widget.mapToGlobal(position))
        if selected == act_insert_above:
            self.insert_row_above()
        elif selected == act_insert_below:
            self.insert_row_below()
        elif selected == act_duplicate:
            self.duplicate_current_row()
        elif selected == act_copy:
            self.copy_selection()
        elif selected == act_paste:
            self.paste_selection()
        elif selected == act_clear:
            self.clear_selected_cells()
        elif selected == act_delete:
            self.delete_selected_rows()


class InvoiceSheet(InvoiceSheetContainer):
    """Tampilan Univer dengan InvoiceSheetModel sebagai sumber data Python."""

    def __init__(self, parent=None):
        super().__init__(InvoiceSheetModel, parent)

# DIALOG PENGATURAN KOLOM


# TAB INVOICE

class DialogPilihClientBilling(QDialog):
    def __init__(self, list_resi, parent=None, default_client=None, default_label="WORKBOOK"):
        super().__init__(parent)
        terapkan_style_input_global(self)
        self.setWindowTitle("Pilih Pihak Tertagih")
        self.setMinimumWidth(520)
        self._list_resi = [item for item in (list_resi or []) if isinstance(item, dict)]
        self._default_client = " ".join(str(default_client or "").strip().upper().split())
        self._default_label = str(default_label or "WORKBOOK").strip().upper()

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Invoice akan ditagihkan kepada:</b>"))

        self.cmb_client = QComboBox()
        # Untuk invoice tersimpan yang sedang diedit, gunakan Bill To sheet
        # aktif sebagai default. Pada draft baru, gunakan default Workbook.
        if self._default_client:
            self.cmb_client.addItem(
                f"{self._default_label} — {self._default_client}", self._default_client
            )
        kandidat = []
        sudah = set()
        if self._default_client and self._default_label in {"PENGIRIM", "PENERIMA"}:
            sudah.add((self._default_label, self._default_client))
        for label, key in (("PENGIRIM", "pengirim"), ("PENERIMA", "penerima")):
            for data in self._list_resi:
                nama = str(data.get(key, "") or "").strip().upper()
                identitas = (label, nama)
                if nama and identitas not in sudah:
                    sudah.add(identitas)
                    kandidat.append((label, nama))

        for label, nama in kandidat:
            self.cmb_client.addItem(f"{label} — {nama}", nama)
        self.cmb_client.addItem("PIHAK KETIGA / INPUT MANUAL...", None)
        if self._default_client:
            self.cmb_client.setCurrentIndex(0)
        layout.addWidget(self.cmb_client)

        self.txt_manual = QLineEdit()
        self.txt_manual.setPlaceholderText("Nama pihak tertagih...")
        self.txt_manual.setValidator(UppercaseValidator(self))
        self.txt_manual.setEnabled(self.cmb_client.currentData() is None)
        layout.addWidget(self.txt_manual)

        info_text = (
            "Nama ini menjadi Bill To. Resi dengan Bill To dan jenis pajak yang "
            "sama akan ditambahkan ke Invoice aktif. Jika berbeda, aplikasi "
            "membuat sheet Invoice baru. Data sheet Invoice lain tetap terpisah."
            if self._default_label == "INVOICE AKTIF"
            else (
                "Nama ini menjadi Bill To. Resi yang dipilih tetap mempertahankan "
                "asal cabang dan snapshot transaksinya masing-masing."
            )
        )
        info = QLabel(info_text)
        info.setWordWrap(True)
        layout.addWidget(info)

        tombol = QHBoxLayout()
        tombol.addStretch()
        self.btn_batal = QPushButton("Batal")
        self.btn_lanjut = QPushButton("Lanjutkan")
        tombol.addWidget(self.btn_batal)
        tombol.addWidget(self.btn_lanjut)
        layout.addLayout(tombol)

        self.cmb_client.currentIndexChanged.connect(self._sinkronkan_input_manual)
        self.btn_batal.clicked.connect(self.reject)
        self.btn_lanjut.clicked.connect(self._validasi)

    def _sinkronkan_input_manual(self, *_):
        manual = self.cmb_client.currentData() is None
        self.txt_manual.setEnabled(manual)
        if manual:
            self.txt_manual.setFocus()

    def _validasi(self):
        if not self.get_nama_client():
            QMessageBox.warning(self, "Peringatan", "Nama pihak tertagih tidak boleh kosong.")
            return
        self.accept()

    def get_nama_client(self):
        data = self.cmb_client.currentData()
        if data is not None:
            return str(data or "").strip().upper()
        return self.txt_manual.text().strip().upper()


class DialogPilihWorkbookCustomer(QDialog):
    """Pilih Workbook customer yang sudah pernah menyimpan Invoice atau buat baru."""

    def __init__(self, nama_customer, daftar_workbook, parent=None):
        super().__init__(parent)
        terapkan_style_input_global(self)
        self.setWindowTitle("Workbook Customer Ditemukan")
        self.setMinimumWidth(560)
        self._pilihan = "batal"
        self._workbook_id = ""

        layout = QVBoxLayout(self)
        judul = QLabel(
            f"Customer <b>{html.escape(str(nama_customer or ''))}</b> "
            "sudah memiliki Invoice yang tersimpan."
        )
        judul.setWordWrap(True)
        layout.addWidget(judul)
        layout.addWidget(QLabel(
            "Pilih Workbook yang akan digunakan. Sistem akan membuat sheet Invoice baru "
            "di dalam Workbook tersebut; Invoice lama tidak diubah."
        ))

        self.cmb_workbook = QComboBox()
        for item in daftar_workbook or []:
            if not isinstance(item, dict) or not item.get("workbook_id"):
                continue
            label_wb = str(item.get("no_workbook") or item.get("workbook_id") or "").strip()
            jumlah = int(item.get("invoice_count") or 0)
            updated = str(item.get("updated_at") or "").strip()
            detail = f"{label_wb} · {jumlah} Invoice tersimpan"
            if updated:
                detail += f" · Diperbarui {updated[:10]}"
            self.cmb_workbook.addItem(detail, str(item.get("workbook_id")))
        layout.addWidget(self.cmb_workbook)

        info = QLabel(
            "Buat Workbook Baru akan memisahkan Invoice ini dari Workbook customer sebelumnya."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        tombol = QHBoxLayout()
        tombol.addStretch()
        self.btn_batal = QPushButton("Batal")
        self.btn_baru = QPushButton("Buat Workbook Baru")
        self.btn_gunakan = QPushButton("Gunakan Workbook Terpilih")
        self.btn_gunakan.setDefault(True)
        tombol.addWidget(self.btn_batal)
        tombol.addWidget(self.btn_baru)
        tombol.addWidget(self.btn_gunakan)
        layout.addLayout(tombol)

        self.btn_batal.clicked.connect(self.reject)
        self.btn_baru.clicked.connect(self._pilih_baru)
        self.btn_gunakan.clicked.connect(self._pilih_workbook)
        self.btn_gunakan.setEnabled(self.cmb_workbook.count() > 0)

    def _pilih_baru(self):
        self._pilihan = "baru"
        self._workbook_id = ""
        self.accept()

    def _pilih_workbook(self):
        workbook_id = str(self.cmb_workbook.currentData() or "").strip()
        if not workbook_id:
            QMessageBox.warning(self, "Workbook Tidak Valid", "Pilih Workbook yang tersedia.")
            return
        self._pilihan = "sama"
        self._workbook_id = workbook_id
        self.accept()

    def hasil(self):
        return self._pilihan, self._workbook_id


class BillingQueueDialog(QDialog):
    COL_CHECK = 0
    COL_RESI = 1
    COL_CABANG = 2
    COL_TANGGAL = 3
    COL_PENGIRIM = 4
    COL_PENERIMA = 5
    COL_TUJUAN = 6
    COL_KOLI = 7
    COL_BERAT = 8
    COL_CBM = 9
    COL_ONGKIR = 10
    COL_STATUS = 11

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Billing Queue — Resi Belum Ditagihkan")
        terapkan_style_input_global(self)
        self.resize(1240, 680)
        self._selected_data = []

        layout = QVBoxLayout(self)
        self._bangun_filter(layout)
        self._bangun_tabel(layout)
        self._bangun_footer(layout)
        self.muat_data()

    def _bangun_filter(self, layout):
        group = QGroupBox("Filter Resi Belum Ditagihkan")
        grid = QGridLayout(group)

        self.cmb_cabang = QComboBox()
        current_branch = str(CURRENT_SESSION.get("kode_cabang") or "").strip().upper()
        if not current_branch:
            raise RuntimeError("Kode cabang aktif tidak tersedia pada sesi pengguna.")
        allowed_branches = CURRENT_SESSION.get("allowed_branches") or []
        allowed_codes = [
            str(item.get("kode_cabang") or "").strip().upper()
            for item in allowed_branches
            if isinstance(item, dict) and str(item.get("kode_cabang") or "").strip()
        ]
        allowed_codes = list(dict.fromkeys(allowed_codes))
        if allowed_codes and current_branch not in allowed_codes:
            raise RuntimeError(
                f"Cabang aktif {current_branch} tidak tercantum dalam daftar cabang yang diizinkan."
            )
        if not allowed_codes:
            allowed_codes = [current_branch]
        cabang_rows = db_service.ambil_daftar_cabang_billing() or []
        cabang_rows = [
            (kode, nama) for kode, nama in cabang_rows
            if str(kode or "").strip().upper() in set(allowed_codes)
        ]

        if len(allowed_codes) > 1:
            self.cmb_cabang.addItem("SEMUA CABANG", "__ALL__")
        for kode, nama in cabang_rows:
            kode_bersih = str(kode or "").strip().upper()
            self.cmb_cabang.addItem(f"{nama} ({kode_bersih})", kode_bersih)

        if self.cmb_cabang.count() == 0:
            self.cmb_cabang.addItem(current_branch, current_branch)

        self.txt_cari = QLineEdit()
        self.txt_cari.setPlaceholderText("Cari No. Resi / pengirim / penerima / tujuan / barang...")
        self.txt_cari.setValidator(UppercaseValidator(self.txt_cari))

        self.chk_periode = QCheckBox("Batasi periode")
        self.date_awal = QDateEdit(QDate.currentDate().addMonths(-1))
        self.date_akhir = QDateEdit(QDate.currentDate())
        is_dark = False
        theme_getter = getattr(self.parentWidget(), "_tema_gelap_aktif", None)
        if callable(theme_getter):
            try:
                is_dark = bool(theme_getter())
            except Exception:
                is_dark = False
        for widget in (self.date_awal, self.date_akhir):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("dd/MM/yyyy")
            terapkan_style_kalender(widget, is_dark=is_dark)
            widget.setEnabled(False)

        self.btn_cari = QPushButton("🔎 Muat / Cari")
        grid.addWidget(QLabel("Cabang"), 0, 0)
        grid.addWidget(self.cmb_cabang, 0, 1)
        grid.addWidget(QLabel("Pencarian"), 0, 2)
        grid.addWidget(self.txt_cari, 0, 3, 1, 3)
        grid.addWidget(self.chk_periode, 1, 0)
        grid.addWidget(self.date_awal, 1, 1)
        grid.addWidget(QLabel("s.d."), 1, 2)
        grid.addWidget(self.date_akhir, 1, 3)
        grid.addWidget(self.btn_cari, 1, 5)
        grid.setColumnStretch(4, 1)
        layout.addWidget(group)

        self.chk_periode.toggled.connect(self._toggle_periode)
        self.btn_cari.clicked.connect(self.muat_data)
        self.txt_cari.returnPressed.connect(self.muat_data)
        self.cmb_cabang.currentIndexChanged.connect(self.muat_data)

    def _bangun_tabel(self, layout):
        self.tabel = QTableWidget()
        pasang_header_wrap(self.tabel)
        parent = self.parentWidget()
        dialog_styles = get_invoice_dialog_styles(
            get_fixed_font_sizes()["subtitle"],
            is_dark=bool(parent and getattr(parent.window(), "current_theme", "light") == "dark"),
        )
        pasang_style_tabel(self.tabel, dialog_styles["table"])
        self.tabel.setColumnCount(12)
        self.tabel.setHorizontalHeaderLabels((
            "✓", "NO. RESI", "CABANG", "TANGGAL", "PENGIRIM", "PENERIMA",
            "TUJUAN", "KOLI", "BERAT (kg)", "KUBIK (m3)", "SUBTOTAL", "STATUS",
        ))
        self.tabel.verticalHeader().setVisible(False)
        self.tabel.setAlternatingRowColors(True)
        self.tabel.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.tabel.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        for col in (self.COL_PENGIRIM, self.COL_PENERIMA, self.COL_TUJUAN):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        self.tabel.setColumnWidth(self.COL_CHECK, 38)
        self.tabel.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.tabel, 1)

    def _bangun_footer(self, layout):
        bar = QHBoxLayout()
        self.btn_pilih_semua = QPushButton("Pilih Semua")
        self.btn_kosongkan = QPushButton("Kosongkan Pilihan")
        self.lbl_ringkasan = QLabel("Dipilih: 0 Resi | Subtotal: Rp 0 | Estimasi Invoice: Rp 0")
        self.btn_batal = QPushButton("Batal")
        self.btn_masukkan = QPushButton("Masukkan ke Invoice")

        bar.addWidget(self.btn_pilih_semua)
        bar.addWidget(self.btn_kosongkan)
        bar.addWidget(self.lbl_ringkasan)
        bar.addStretch()
        bar.addWidget(self.btn_batal)
        bar.addWidget(self.btn_masukkan)
        layout.addLayout(bar)

        self.btn_pilih_semua.clicked.connect(lambda: self._set_semua_check(True))
        self.btn_kosongkan.clicked.connect(lambda: self._set_semua_check(False))
        self.btn_batal.clicked.connect(self.reject)
        self.btn_masukkan.clicked.connect(self._terima_pilihan)

    def _toggle_periode(self, aktif):
        self.date_awal.setEnabled(bool(aktif))
        self.date_akhir.setEnabled(bool(aktif))

    def _scope_cabang(self):
        data = self.cmb_cabang.currentData()
        if data == "__ALL__":
            return None, True
        kode_cabang = str(data or "").strip().upper()
        if not kode_cabang:
            raise RuntimeError("Filter Billing Queue tidak memiliki kode cabang yang valid.")
        return kode_cabang, False

    @db_service.profile_performance("Invoice.load_unbilled_resi", threshold=0.05)
    def muat_data(self, *_):
        gunakan_periode = self.chk_periode.isChecked()
        try:
            kode_cabang, semua_cabang = self._scope_cabang()
            rows = db_service.ambil_resi_belum_ditagihkan(
                kode_cabang,
                semua_cabang=semua_cabang,
                kode_cabang_list=[
                    str(item.get("kode_cabang") or "").strip().upper()
                    for item in (CURRENT_SESSION.get("allowed_branches") or [])
                    if isinstance(item, dict) and str(item.get("kode_cabang") or "").strip()
                ],
                keyword=self.txt_cari.text(),
                tanggal_awal=(self.date_awal.date().toString("yyyy-MM-dd") if gunakan_periode else None),
                tanggal_akhir=(self.date_akhir.date().toString("yyyy-MM-dd") if gunakan_periode else None),
                limit=2000,
            )
            if not isinstance(rows, (list, tuple)):
                raise TypeError("Hasil Billing Queue harus berupa daftar Resi.")
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Gagal Memuat Billing Queue",
                f"Data Resi belum dapat dimuat:\n{exc}",
            )
            return False

        prepared_rows = []
        try:
            for data in rows:
                if not isinstance(data, dict):
                    raise TypeError("Ada baris Billing Queue dengan format data yang tidak valid.")
                subtotal = _subtotal_resi_untuk_invoice(data)
                subtotal_display = (
                    f"Rp {format_ke_rupiah(subtotal)}"
                    if subtotal is not None else ""
                )
                values = (
                    data.get("no_resi", ""),
                    data.get("kode_cabang", ""),
                    format_tanggal_ke_ui(data.get("tanggal", "")) or "",
                    data.get("pengirim", ""),
                    data.get("penerima", ""),
                    data.get("tujuan", ""),
                    _format_nilai_desimal_invoice(data.get("koli", "0")),
                    _format_nilai_desimal_invoice(data.get("berat", "0")),
                    _format_nilai_desimal_invoice(data.get("kubik", "0")),
                    subtotal_display,
                    data.get("status_resi", ""),
                )
                prepared_rows.append((dict(data), values))
        except (TypeError, ValueError, ArithmeticError) as exc:
            QMessageBox.critical(
                self, "Data Billing Queue Tidak Valid",
                f"Data Resi tidak dapat ditampilkan dengan aman:\n{exc}",
            )
            return False

        updates_sebelumnya = self.tabel.updatesEnabled()
        self.tabel.setUpdatesEnabled(False)
        try:
            with blokir_signal_sementara(self.tabel):
                self.tabel.setRowCount(0)
                for data, values in prepared_rows:
                    row = self.tabel.rowCount()
                    self.tabel.insertRow(row)

                    check = QTableWidgetItem("")
                    check.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    check.setCheckState(Qt.CheckState.Unchecked)
                    check.setData(Qt.ItemDataRole.UserRole, data)
                    self.tabel.setItem(row, self.COL_CHECK, check)

                    for offset, value in enumerate(values, start=1):
                        item = buat_tabel_item(value, editable=False)
                        self.tabel.setItem(row, offset, item)
        finally:
            self.tabel.setUpdatesEnabled(updates_sebelumnya)
        self._perbarui_ringkasan()

    def _set_semua_check(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with blokir_signal_sementara(self.tabel):
            for row in range(self.tabel.rowCount()):
                item = self.tabel.item(row, self.COL_CHECK)
                if item is not None:
                    item.setCheckState(state)
        self._perbarui_ringkasan()

    def _on_item_changed(self, item):
        if item is not None and item.column() == self.COL_CHECK:
            self._perbarui_ringkasan()

    def _data_terpilih(self):
        hasil = []
        for row in range(self.tabel.rowCount()):
            item = self.tabel.item(row, self.COL_CHECK)
            if item is None or item.checkState() != Qt.CheckState.Checked:
                continue
            data = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(data, dict):
                hasil.append(dict(data))
        return hasil

    def _perbarui_ringkasan(self):
        data = self._data_terpilih()
        subtotal_per_resi = [_subtotal_resi_untuk_invoice(item) for item in data]
        subtotal = sum(nilai for nilai in subtotal_per_resi if nilai is not None)
        belum_diisi = sum(nilai is None for nilai in subtotal_per_resi)
        jenis_pajak = {
            str(item.get("jenis_pajak") or "NONPAJAK").strip().upper()
            for item in data
        }

        if len(jenis_pajak) > 1:
            self.lbl_ringkasan.setText(
                f"Dipilih: {len(data)} Resi | Subtotal tercatat: Rp {format_ke_rupiah(subtotal)}"
                " | Campuran PAJAK/NONPAJAK — pisahkan pilihan"
            )
            return

        tax_name = next(iter(jenis_pajak), "NONPAJAK")
        tax_rate = Decimal("0.011") if tax_name.startswith("PAJAK") else Decimal("0")
        with localcontext() as context:
            context.prec = max(28, len(str(subtotal)) + 8)
            tax_value = int(
                (Decimal(subtotal) * tax_rate).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            )
        total_invoice = subtotal + tax_value
        label_pajak = f"PPN: Rp {format_ke_rupiah(tax_value)}" if tax_rate else "NONPAJAK"
        status_estimasi = "Estimasi sementara" if belum_diisi else "Estimasi Invoice"
        self.lbl_ringkasan.setText(
            f"Dipilih: {len(data)} Resi | Subtotal tercatat: Rp {format_ke_rupiah(subtotal)}"
            f" | {label_pajak} | {status_estimasi}: "
            f"Rp {format_ke_rupiah(total_invoice)}"
        )

    def _terima_pilihan(self):
        self._selected_data = self._data_terpilih()
        if not self._selected_data:
            QMessageBox.warning(self, "Peringatan", "Pilih minimal satu Resi terlebih dahulu.")
            return
        self.accept()

    def selected_data(self):
        return [dict(item) for item in self._selected_data]


class DialogSimpanTemplateInvoice(QDialog):
    """Dialog untuk menyimpan struktur kolom aktif sebagai template lokal."""

    def __init__(self, parent=None, default_customer=""):
        super().__init__(parent)
        terapkan_style_input_global(self)
        self.setWindowTitle("Simpan Template Invoice")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Simpan susunan kolom Invoice saat ini agar dapat digunakan kembali."
        ))

        layout.addWidget(QLabel("Nama Template"))
        self.txt_nama = QLineEdit()
        self.txt_nama.setPlaceholderText("Contoh: LOGISTIK PROJECT")
        self.txt_nama.setValidator(UppercaseValidator(self))
        layout.addWidget(self.txt_nama)

        layout.addWidget(QLabel("Khusus Customer (opsional)"))
        self.txt_customer = QLineEdit()
        self.txt_customer.setPlaceholderText("Contoh: PT MAHKOTA CUSTOMER")
        self.txt_customer.setValidator(UppercaseValidator(self))
        self.txt_customer.setText(str(default_customer or "").strip().upper())
        layout.addWidget(self.txt_customer)

        info = QLabel(
            "Template disimpan pada komputer ini dan hanya dapat dibuat oleh Admin. "
            "Data baris invoice tidak ikut disimpan ke template."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        buttons = QHBoxLayout()
        buttons.addStretch()
        self.btn_batal = QPushButton("Batal")
        self.btn_simpan = QPushButton("Simpan Template")
        buttons.addWidget(self.btn_batal)
        buttons.addWidget(self.btn_simpan)
        layout.addLayout(buttons)

        self.btn_batal.clicked.connect(self.reject)
        self.btn_simpan.clicked.connect(self._validasi)

    def _validasi(self):
        if not self.txt_nama.text().strip():
            QMessageBox.warning(self, "Nama Template", "Nama template wajib diisi.")
            self.txt_nama.setFocus()
            return
        self.accept()

    def hasil(self):
        return {
            "name": " ".join(self.txt_nama.text().strip().upper().split()),
            "customer": " ".join(self.txt_customer.text().strip().upper().split()),
        }


class DialogBatalkanInvoice(QDialog):
    """Konfirmasi pembatalan Invoice dengan alasan wajib.

    Dialog ini sengaja dibuat tidak bisa diselesaikan secara refleks:
    tombol default-nya adalah kembali, dan tombol batal hanya aktif
    setelah kategori alasan dipilih.
    """

    KATEGORI = (
        "Salah client / Bill To",
        "Salah nominal / tarif",
        "Resi salah masuk",
        "Invoice duplikat",
        "Customer membatalkan penagihan",
        "Lainnya",
    )

    def __init__(self, info, parent=None):
        super().__init__(parent)
        terapkan_style_input_global(self)
        self.setWindowTitle("Batalkan Invoice")
        self.setMinimumWidth(480)
        info = info if isinstance(info, dict) else {}

        layout = QVBoxLayout(self)
        daftar_resi = [
            str(item.get("no_resi") or "").strip().upper()
            for item in (info.get("daftar_resi") or [])
            if isinstance(item, dict) and str(item.get("no_resi") or "").strip()
        ]
        if daftar_resi:
            tampil = ", ".join(daftar_resi[:20])
            if len(daftar_resi) > 20:
                tampil += f", dan {len(daftar_resi) - 20} Resi lainnya"
            resi_text = (
                f"{len(daftar_resi)} Resi akan dilepas dan kembali dapat "
                f"ditagihkan melalui Manifest Penagihan: {tampil}."
            )
        else:
            resi_text = "Invoice ini tidak terhubung ke Resi mana pun."
        ringkasan = QLabel(
            f"Invoice {info.get('no_invoice') or '-'} — "
            f"{info.get('client') or '-'}\n"
            f"Total tagihan: Rp {format_ke_rupiah(info.get('total_akhir') or 0)}\n\n"
            f"{resi_text}\n\n"
            "Sheet ini menjadi arsip BATAL yang terkunci dan tidak dapat "
            "dicetak atau dibagikan sebagai tagihan. Nomor invoice ini "
            "tidak akan dipakai ulang, dan pembatalan tidak dapat dibatalkan."
        )
        ringkasan.setWordWrap(True)
        layout.addWidget(ringkasan)

        layout.addWidget(QLabel("Alasan pembatalan (wajib)"))
        self.cmb_kategori = QComboBox()
        self.cmb_kategori.addItem("— Pilih alasan —", "")
        for kategori in self.KATEGORI:
            self.cmb_kategori.addItem(kategori, kategori)
        layout.addWidget(self.cmb_kategori)

        layout.addWidget(QLabel("Catatan (wajib bila alasan Lainnya)"))
        self.txt_catatan = QLineEdit()
        self.txt_catatan.setPlaceholderText("Contoh: tarif seharusnya mengikuti kontrak baru")
        layout.addWidget(self.txt_catatan)

        buttons = QHBoxLayout()
        buttons.addStretch()
        self.btn_kembali = QPushButton("Tidak, kembali")
        self.btn_batalkan = QPushButton("Batalkan Invoice")
        self.btn_batalkan.setEnabled(False)
        self.btn_batalkan.setStyleSheet(
            "QPushButton { background-color: #b3261e; color: white; "
            "font-weight: bold; }"
            "QPushButton:disabled { background-color: #8a8a8a; }"
        )
        buttons.addWidget(self.btn_kembali)
        buttons.addWidget(self.btn_batalkan)
        layout.addLayout(buttons)

        # Enter/Escape harus selalu berarti "tidak jadi", bukan membatalkan.
        self.btn_kembali.setDefault(True)
        self.btn_kembali.setAutoDefault(True)
        self.btn_batalkan.setAutoDefault(False)
        self.btn_kembali.clicked.connect(self.reject)
        self.btn_batalkan.clicked.connect(self._validasi)
        self.cmb_kategori.currentIndexChanged.connect(self._perbarui_tombol)
        self.txt_catatan.textChanged.connect(self._perbarui_tombol)

    def _perbarui_tombol(self, *_):
        kategori = str(self.cmb_kategori.currentData() or "")
        catatan = self.txt_catatan.text().strip()
        self.btn_batalkan.setEnabled(
            bool(kategori) and (kategori != "Lainnya" or bool(catatan))
        )

    def _validasi(self):
        if not str(self.cmb_kategori.currentData() or ""):
            QMessageBox.warning(
                self, "Alasan Pembatalan", "Pilih alasan pembatalan terlebih dahulu."
            )
            return
        self.accept()

    def hasil(self):
        return {
            "kategori": str(self.cmb_kategori.currentData() or ""),
            "catatan": self.txt_catatan.text().strip(),
        }


class _InvoiceWorkbookHistoryCard(QFrame):
    """Kartu Workbook ringkas dengan detail yang dapat dibuka melalui panah."""

    clicked = Signal(str)
    doubleClicked = Signal(str)
    contextMenuRequested = Signal(str, object)

    def __init__(
        self,
        workbook_id,
        customer,
        invoice_count,
        total_display,
        sisa_display,
        updated_display,
        parent=None,
    ):
        super().__init__(parent)
        self.workbook_id = str(workbook_id or "").strip()
        self.search_text = ""
        self._selected = False
        self._theme_values = {}

        self.setObjectName("invoiceWorkbookHistoryCard")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 6)
        layout.setSpacing(3)

        header = QWidget(self)
        # Jangan buat header transparan terhadap mouse: tombol panah berada
        # di dalam header dan harus menerima klik untuk expand/collapse detail.
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)

        self.lbl_customer = QLabel(str(customer or "Customer tidak diketahui"), header)
        self.lbl_customer.setObjectName("invoiceHistoryCustomer")
        self.lbl_customer.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_customer.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.lbl_customer.setWordWrap(False)
        self.lbl_customer.setToolTip(str(customer or "Customer tidak diketahui"))

        self.lbl_invoice_count = QLabel(f"{int(invoice_count or 0)} Invoice", header)
        self.lbl_invoice_count.setObjectName("invoiceHistoryCount")
        self.lbl_invoice_count.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_invoice_count.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        header_layout.addWidget(self.lbl_customer, 1)
        header_layout.addWidget(self.lbl_invoice_count, 0)

        self.btn_detail = QToolButton(header)
        self.btn_detail.setObjectName("invoiceHistoryExpandButton")
        self.btn_detail.setArrowType(Qt.ArrowType.DownArrow)
        self.btn_detail.setAutoRaise(True)
        self.btn_detail.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_detail.setFixedSize(24, 22)
        self.btn_detail.setToolTip("Tampilkan detail Workbook")
        self.btn_detail.clicked.connect(self._toggle_detail)
        header_layout.addWidget(self.btn_detail, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(header)

        self.detail_container = QWidget(self)
        self.detail_container.setObjectName("invoiceHistoryDetails")
        self.detail_container.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        detail_layout = QVBoxLayout(self.detail_container)
        detail_layout.setContentsMargins(0, 4, 0, 1)
        detail_layout.setSpacing(3)

        separator = QFrame(self.detail_container)
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Plain)
        separator.setObjectName("invoiceHistorySeparator")
        separator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        detail_layout.addWidget(separator)

        self._detail_values = []
        for label_text, value_text in (
            ("Total Tagihan", total_display),
            ("Sisa Tagihan", sisa_display),
            ("Terakhir Diubah", updated_display),
        ):
            row = QWidget(self.detail_container)
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            label = QLabel(label_text, row)
            label.setObjectName("invoiceHistoryDetailLabel")
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            value = QLabel(str(value_text or "—"), row)
            value.setObjectName("invoiceHistoryDetailValue")
            value.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row_layout.addWidget(label, 1)
            row_layout.addWidget(value, 2)
            detail_layout.addWidget(row)
            self._detail_values.append((label, value))

        layout.addWidget(self.detail_container)
        self.detail_container.hide()
        self.apply_theme(False, "#3B82F6")

    def _toggle_detail(self):
        expanded = not self.detail_container.isVisible()
        self.detail_container.setVisible(expanded)
        self.btn_detail.setArrowType(
            Qt.ArrowType.UpArrow if expanded else Qt.ArrowType.DownArrow
        )
        self.btn_detail.setToolTip(
            "Sembunyikan detail Workbook" if expanded else "Tampilkan detail Workbook"
        )

    def set_selected(self, selected):
        selected = bool(selected)
        if self._selected == selected:
            return
        self._selected = selected
        self._refresh_style()

    def apply_theme(self, is_dark, accent):
        if is_dark:
            self._theme_values = {
                "border": "#303944",
                "foreground": "#EDF2F7",
                "muted": "#A6B1BF",
                "separator": "#303944",
            }
        else:
            self._theme_values = {
                "border": "#E1E5EB",
                "foreground": "#202938",
                "muted": "#687386",
                "separator": "#E1E5EB",
            }
        self._theme_values["accent"] = str(accent or "#3B82F6")
        self._refresh_style()

    def _refresh_style(self):
        values = self._theme_values or {
            "border": "#E1E5EB", "foreground": "#202938",
            "muted": "#687386", "separator": "#E1E5EB",
            "accent": "#3B82F6",
        }
        bottom_color = values["accent"] if self._selected else values["border"]
        left_border = f"2px solid {values['accent']}" if self._selected else "none"
        self.setStyleSheet(f"""
            QFrame#invoiceWorkbookHistoryCard {{
                background: transparent;
                border: none;
                border-bottom: 1px solid {bottom_color};
                border-left: {left_border};
                border-radius: 0px;
            }}
            QFrame#invoiceWorkbookHistoryCard:hover {{
                background: transparent;
                border-bottom-color: {values['accent']};
            }}
            QLabel#invoiceHistoryCustomer {{
                color: {values['foreground']};
                background: transparent;
                border: none;
                font-weight: normal;
            }}
            QLabel#invoiceHistoryCount {{
                color: {values['muted']};
                background: transparent;
                border: none;
                font-size: 0.92em;
                font-weight: normal;
            }}
            QLabel#invoiceHistoryDetailLabel {{
                color: {values['muted']};
                background: transparent;
                border: none;
                font-weight: normal;
            }}
            QLabel#invoiceHistoryDetailValue {{
                color: {values['foreground']};
                background: transparent;
                border: none;
                font-weight: normal;
            }}
            QFrame#invoiceHistorySeparator {{
                color: {values['separator']};
                background: {values['separator']};
                border: none;
                max-height: 1px;
            }}
            QToolButton#invoiceHistoryExpandButton {{
                color: {values['muted']};
                background: transparent;
                border: none;
                border-radius: 4px;
            }}
            QToolButton#invoiceHistoryExpandButton:hover {{
                color: {values['accent']};
                background: transparent;
            }}
        """)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.workbook_id)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.doubleClicked.emit(self.workbook_id)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        self.contextMenuRequested.emit(self.workbook_id, event.globalPos())
        event.accept()


class TabInvoice(QWidget):
    KOL_HISTORI_NO_WORKBOOK = 0
    KOL_HISTORI_TANGGAL = 1
    KOL_HISTORI_CLIENT = 2
    KOL_HISTORI_JUMLAH_SHEET = 3
    KOL_HISTORI_TOTAL = 4
    KOL_HISTORI_SISA = 5

    SETTINGS_ORGANIZATION = "AplikasiEkspedisi"
    SETTINGS_APPLICATION_HISTORI = "TabInvoiceHistori"
    SETTINGS_APPLICATION_TEMPLATE = "TabInvoiceTemplates"
    SETTINGS_KEY_LEBAR_HISTORI = "lebar_kolom"
    SETTINGS_KEY_TEMPLATE_KUSTOM = "templates_json"
    TEMPLATE_ACTION_NEW = "＋ Template Baru"
    TEMPLATE_REMOVED_LEGACY_NAME = "Custom / Bebas"
    MIN_LEBAR_KOLOM = 20
    MAX_LEBAR_KOLOM = 1500

    def __init__(self, parent=None):
        super().__init__(parent)
        self._export_manager = ExportManager(self)
        self.no_invoice_aktif = None
        self._preview_no_invoice_generation = 0
        self._timer_preview_no_invoice = QTimer(self)
        self._timer_preview_no_invoice.setSingleShot(True)
        self._timer_preview_no_invoice.setInterval(160)
        self._timer_preview_no_invoice.timeout.connect(
            self._request_preview_no_invoice
        )
        self.workbook_id_aktif = None
        self.no_workbook_aktif = None
        self._workbook_mode_active = False
        self._workbook_dirty = False
        # Nama default untuk invoice baru dalam Workbook. Tiap invoice-sheet
        # tetap menyimpan client masing-masing secara independen.
        self._workbook_client_default = ""
        self._active_workbook_sheet_id = ""
        self._workbook_sheet_meta = {}
        self._workbook_sheet_payment = {}
        self._pending_workbook_capture = False
        self._pending_workbook_rename = False
        self._workbook_rename_generation = 0
        self._workbook_edit_revision = 0
        self._pending_workbook_save_revision = 0
        # Dirty state is tracked per invoice sheet. Workbook-level changes such as
        # reordering/adding a sheet can enable Save without putting an asterisk on
        # a different, clean invoice sheet.
        self._dirty_workbook_sheet_ids = set()
        # Snapshot baseline membedakan perubahan isi Workbook yang nyata dari
        # event sinkronisasi/aktivasi sheet yang dikirim Univer saat restore.
        self._workbook_clean_snapshot_signature = None
        self._workbook_clean_baseline_pending = False
        # Sheet pertama yang muncul saat Tab Invoice baru dibuka hanyalah
        # placeholder kosong. Keberadaannya sendiri bukan perubahan pengguna.
        self._initial_workbook_pristine = True
        # ID placeholder awal dicatat saat aktivasi pertama. Univer dapat
        # mengirim ActiveSheetChanged lalu SheetCreated untuk sheet awal yang
        # sama; event kedua tidak boleh dianggap sebagai sheet baru buatan user.
        self._initial_placeholder_sheet_id = ""
        # ID sheet dari snapshot tersimpan dipakai untuk membedakan event
        # pemulihan dari pembuatan sheet baru oleh pengguna.
        self._workbook_restore_sheet_ids = set()
        self._workbook_restore_pending = False
        self.total_invoice_aktif = 0
        self.subtotal_invoice_aktif = 0
        self.pajak_invoice_aktif = 0
        self._invoice_has_nominal = False
        self.status_invoice_aktif = "DRAFT"

        self._sedang_memuat_item = False
        self._sedang_menghitung = False
        self._sedang_menyimpan_invoice = False
        self._dirty = False
        self._loading_invoice = False
        self._data_loaded = False
        self._invoice_dari_resi = False
        self._source_resi = []
        self._created_by_name = ""
        self._created_by_username = ""
        self._payment_info_snapshot = ""
        self._template_switch_pending = False
        self._last_applied_template_name = "Standar"

        # Debounce Timer untuk Pencarian Histori Invoice (250ms)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.load_histori_invoice)
        self._selected_history_workbook_id = ""
        self._preview_no_invoice_started = False

        self.template_configs = deepcopy(INVOICE_TEMPLATES)
        self._saved_invoice_templates = self._muat_template_invoice_kustom()
        self.template_configs.update(deepcopy(self._saved_invoice_templates))
        self.current_template_override = None
        self.active_template = deepcopy(self.template_configs["Standar"])
        self.active_columns = deepcopy(self.active_template["columns"])
        self.headers_aktif = [column["title"] for column in self.active_columns]

        self.init_ui()

    def init_ui(self):
        layout_utama = QHBoxLayout(self)
        layout_utama.setContentsMargins(8, 8, 8, 8)

        self._bangun_panel_histori_invoice()
        self._bangun_panel_editor_invoice()

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.addWidget(self.panel_kiri)
        self.splitter.addWidget(self.panel_kanan)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes([340, 1000])
        self.splitter.setHandleWidth(1)

        layout_utama.addWidget(self.splitter)

        self._hubungkan_signal_invoice()
        self._inisialisasi_invoice_ui()

    @staticmethod
    def _buat_lineedit_invoice(placeholder, validator=None):
        widget = QLineEdit()
        widget.setPlaceholderText(placeholder)
        if validator is not None:
            widget.setValidator(validator)
        atur_tinggi_input(widget)
        return widget

    def _bangun_panel_histori_invoice(self):
        self.panel_kiri = QWidget()
        self.panel_kiri.setMinimumWidth(260)
        self.panel_kiri.setMaximumWidth(520)
        layout = QVBoxLayout(self.panel_kiri)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(8)

        header_histori = QHBoxLayout()
        header_histori.setContentsMargins(0, 0, 0, 0)
        header_histori.setSpacing(8)

        self.lbl_title_histori = QLabel("Histori Workbook Invoice")
        self.btn_workbook_baru = QPushButton("＋ Workbook Baru")
        self.btn_workbook_baru.clicked.connect(self.buat_invoice_baru)
        # Tombol ini sengaja memakai style default QDarkTheme, bukan style
        # tombol khusus yang digunakan oleh toolbar dan aksi Invoice.
        self.btn_workbook_baru.setStyleSheet("")
        header_histori.addWidget(self.lbl_title_histori)
        header_histori.addStretch(1)
        header_histori.addWidget(self.btn_workbook_baru)

        self.txt_cari_invoice = self._buat_lineedit_invoice(
            "Cari customer, invoice, atau tanggal...", UppercaseValidator(self),
        )

        self._history_cards = []
        self.scroll_histori_invoice = QScrollArea(self.panel_kiri)
        self.scroll_histori_invoice.setObjectName("scrollHistoriWorkbookInvoice")
        self.scroll_histori_invoice.setWidgetResizable(True)
        self.scroll_histori_invoice.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_histori_invoice.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )

        self.wadah_kartu_histori = QWidget(self.scroll_histori_invoice)
        self.wadah_kartu_histori.setObjectName("wadahKartuHistoriWorkbook")
        self.layout_kartu_histori = QVBoxLayout(self.wadah_kartu_histori)
        self.layout_kartu_histori.setContentsMargins(0, 2, 2, 2)
        self.layout_kartu_histori.setSpacing(2)
        self.layout_kartu_histori.addStretch(1)
        self.scroll_histori_invoice.setWidget(self.wadah_kartu_histori)

        layout.addLayout(header_histori)
        layout.addWidget(self.txt_cari_invoice)
        layout.addWidget(self.scroll_histori_invoice, 1)

    def _bangun_panel_editor_invoice(self):
        self.panel_kanan = QWidget()
        self.panel_kanan.setMinimumWidth(700)
        self.panel_kanan.setMaximumWidth(1800)
        layout = QVBoxLayout(self.panel_kanan)
        layout.setContentsMargins(8, 0, 0, 0)

        self._invoice_lunas_locked = False
        self._invoice_dibatalkan = False
        self.lbl_title_editor = QLabel("DRAFT INVOICE BARU")
        # Gunakan RichText agar hanya penanda perubahan (*) yang diberi warna,
        # sementara teks judul tetap mengikuti style QLabel dari tema aplikasi.
        self.lbl_title_editor.setTextFormat(Qt.TextFormat.RichText)

        # Aksi Ambil Resi berada sejajar dengan judul utama editor Invoice.
        header_editor = QHBoxLayout()
        header_editor.setContentsMargins(0, 0, 0, 0)
        header_editor.setSpacing(8)
        header_editor.addWidget(self.lbl_title_editor)
        header_editor.addStretch(1)
        self._bangun_toolbar_invoice()
        header_editor.addWidget(self.btn_ambil_resi)
        layout.addLayout(header_editor)

        self.tabel_item_invoice = InvoiceSheet(self)
        self.tabel_item_invoice.verticalHeader().setVisible(True)
        self.tabel_item_invoice.setAlternatingRowColors(True)
        layout.addWidget(self.tabel_item_invoice, 1)

        # Footer memisahkan metadata invoice dan ringkasan tagihan agar
        # informasi pembayaran serta aksi akhir berada dalam satu kelompok.
        footer = QWidget(self.panel_kanan)
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 4, 0, 0)
        footer_layout.setSpacing(10)

        info_container = QWidget(footer)
        info_layout = QVBoxLayout(info_container)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(0)
        self._bangun_header_invoice(info_layout)

        # Ringkasan tetap memakai wadah card yang sama, tanpa judul agar lebih clean.
        summary_container = QGroupBox("", footer)
        summary_container.setObjectName("invoiceSummaryCard")
        summary_layout = QVBoxLayout(summary_container)
        summary_layout.setContentsMargins(9, 7, 9, 7)
        summary_layout.setSpacing(7)
        self._bangun_total_invoice(summary_layout)
        self._bangun_aksi_invoice(summary_layout)

        footer_layout.addWidget(info_container, 6)
        footer_layout.addWidget(summary_container, 4)
        layout.addWidget(footer)

    def _bangun_header_invoice(self, layout):
        group_header = QGroupBox("")
        group_header.setObjectName("invoiceInfoCard")
        grid = QGridLayout(group_header)
        validator_kapital = UppercaseValidator(self)

        self.txt_client = self._buat_lineedit_invoice(
            "Nama client / Bill To", validator_kapital,
        )
        self.txt_ship_to = self._buat_lineedit_invoice(
            "Ship To / tujuan penerima", validator_kapital,
        )
        self.txt_no_invoice = self._buat_lineedit_invoice(
            "Nomor perkiraan — final saat Simpan", validator_kapital,
        )
        self.txt_no_invoice.setReadOnly(True)
        self.date_invoice = QDateEdit(QDate.currentDate())
        self.date_invoice.setCalendarPopup(True)
        self.date_invoice.setDisplayFormat("dd/MM/yyyy")

        self.cmb_tipe_invoice = QComboBox()
        self.cmb_tipe_invoice.addItems(self._opsi_combo_template_invoice())
        self.cmb_pajak = QComboBox()
        self.cmb_pajak.addItems(["NONPAJAK", "PPN 1,1%"])

        inputs = (
            self.txt_client,
            self.txt_ship_to,
            self.txt_no_invoice,
            self.date_invoice,
            self.cmb_tipe_invoice,
            self.cmb_pajak,
        )
        atur_tinggi_input(inputs)

        # Informasi Invoice disusun dua kolom x tiga baris seperti layout awal.
        fields = (
            ("Bill To", self.txt_client, 0, 0, 1, 1),
            ("Ship To", self.txt_ship_to, 0, 2, 1, 1),
            ("No. Invoice", self.txt_no_invoice, 1, 0, 1, 1),
            ("Tanggal", self.date_invoice, 1, 2, 1, 1),
            ("Template", self.cmb_tipe_invoice, 2, 0, 1, 1),
            ("Pajak", self.cmb_pajak, 2, 2, 1, 1),
        )
        for label, widget, row, col, row_span, value_span in fields:
            grid.addWidget(QLabel(label), row, col)
            value_col = col + 1
            grid.addWidget(widget, row, value_col, row_span, value_span)

        grid.setContentsMargins(9, 7, 9, 7)
        grid.setHorizontalSpacing(7)
        grid.setVerticalSpacing(5)
        for column, stretch in ((1, 4), (3, 4), (5, 3), (7, 2)):
            grid.setColumnStretch(column, stretch)

        layout.addWidget(group_header)

    def _bangun_toolbar_invoice(self):
        # Tombol Ambil Resi ditempatkan sejajar dengan judul utama editor.
        # Tidak ada lagi label terpisah "DAFTAR RESI INVOICE".
        self.btn_ambil_resi = QPushButton("＋ Ambil Resi")

        # Tombol pembayaran tetap dibuat dengan atribut yang sama agar seluruh
        # titik kontrol status lama tetap kompatibel; tampilannya di baris aksi bawah.
        self.btn_catat_pembayaran = QPushButton("Pembayaran")
        self.btn_catat_pembayaran.setEnabled(False)

    def _bangun_total_invoice(self, layout):
        # Tata letak dua kolom seperti field pada card Informasi Invoice:
        # nama komponen di kiri dan nominal rata kanan di sisi yang sama.
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 2)

        self.lbl_subtotal_caption = QLabel("Sub Total")
        self.lbl_pajak_caption = QLabel("NONPAJAK")
        self.lbl_total_caption = QLabel("Total Tagihan")

        alignment = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        # Nilai awal menggunakan tanda strip sampai ada nominal yang diisi.
        self.lbl_subtotal = QLabel("Rp -")
        self.lbl_pajak_nominal = QLabel("Rp -")
        self.lbl_total_tagihan = QLabel("Rp -")

        for label in (
            self.lbl_subtotal_caption,
            self.lbl_pajak_caption,
            self.lbl_total_caption,
        ):
            label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for value in (
            self.lbl_subtotal,
            self.lbl_pajak_nominal,
            self.lbl_total_tagihan,
        ):
            value.setAlignment(alignment)

        grid.addWidget(self.lbl_subtotal_caption, 0, 0)
        grid.addWidget(self.lbl_subtotal, 0, 1)
        grid.addWidget(self.lbl_pajak_caption, 1, 0)
        grid.addWidget(self.lbl_pajak_nominal, 1, 1)
        grid.addWidget(self.lbl_total_caption, 2, 0)
        grid.addWidget(self.lbl_total_tagihan, 2, 1)
        layout.addLayout(grid)
        self.lbl_pajak_caption.hide()
        self.lbl_pajak_nominal.hide()

    def _bangun_aksi_invoice(self, layout):
        """Baris aksi bawah: Pembayaran, Simpan Workbook, dan Cetak Invoice."""
        hbox = QHBoxLayout()
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(6)
        self.btn_simpan_db = QPushButton("💾 Simpan Workbook")
        self.btn_cetak = QPushButton("🖨️ Cetak Invoice")
        self.btn_cetak.setEnabled(not bool(getattr(self, "_invoice_dibatalkan", False)))
        self._update_print_menu_state()

        hbox.addWidget(self.btn_catat_pembayaran)
        hbox.addStretch(1)
        hbox.addWidget(self.btn_simpan_db)
        hbox.addWidget(self.btn_cetak)
        layout.addLayout(hbox)

    def _alasan_tidak_bisa_batalkan_invoice(self):
        """Alasan menu Batalkan Invoice nonaktif, atau '' bila boleh."""
        no_invoice = str(getattr(self, "no_invoice_aktif", "") or "").strip()
        if not no_invoice:
            return "draft belum bernomor"
        status = str(getattr(self, "status_invoice_aktif", "") or "").strip().upper()
        if status in {"LUNAS", "BATAL"}:
            return f"sudah {status}"
        if (
            getattr(self, "_dirty", False)
            or getattr(self, "_workbook_dirty", False)
            or getattr(self, "_dirty_workbook_sheet_ids", None)
        ):
            return "simpan Workbook dulu"
        try:
            info = db_service.ambil_info_pembatalan_invoice(no_invoice)
        except Exception:
            logger.exception("[Invoice] Gagal memeriksa info pembatalan")
            return "status belum dapat dipastikan"
        if not info:
            return "invoice tidak ditemukan"
        if str(info.get("status") or "").upper() in {"LUNAS", "BATAL"}:
            return f"sudah {str(info.get('status')).upper()}"
        if int(info.get("total_pembayaran") or 0) > 0:
            return "sudah ada pembayaran"
        return ""

    def _batalkan_invoice_dari_sheet(self, sheet_id):
        """Masuk dari konteks menu tab sheet Univer.

        Klik kanan tab sheet biasanya sudah mengaktifkan sheet itu, tetapi
        aktivasi snapshot bersifat asinkron; tunggu sampai sheet target
        benar-benar aktif agar dialog membatalkan Invoice yang dilihat user.
        """
        target_id = str(sheet_id or "").strip()
        if not target_id or target_id == str(
            getattr(self, "_active_workbook_sheet_id", "") or ""
        ):
            self._batalkan_invoice_aktif()
            return
        meta = self._workbook_sheet_meta.get(target_id)
        if not isinstance(meta, dict) or not str(meta.get("no_invoice") or "").strip():
            QMessageBox.information(
                self, "Batalkan Invoice",
                "Sheet ini draft yang belum tersimpan sebagai Invoice, "
                "sehingga tidak perlu dibatalkan. Hapus sheet-nya bila "
                "tidak diperlukan.",
            )
            return
        activate = getattr(self.tabel_item_invoice, "activate_invoice_sheet", None)
        if callable(activate):
            activate(target_id)
        percobaan = {"n": 0}

        def _tunggu_aktif():
            percobaan["n"] += 1
            if str(getattr(self, "_active_workbook_sheet_id", "") or "") == target_id:
                self._batalkan_invoice_aktif()
            elif percobaan["n"] < 20:
                QTimer.singleShot(100, _tunggu_aktif)
            else:
                QMessageBox.warning(
                    self, "Batalkan Invoice",
                    "Sheet target belum berhasil diaktifkan. Klik tab "
                    "sheet-nya, lalu coba lagi dari konteks menu.",
                )

        QTimer.singleShot(100, _tunggu_aktif)

    def _batalkan_invoice_aktif(self):
        no_invoice = str(getattr(self, "no_invoice_aktif", "") or "").strip().upper()
        if not no_invoice:
            return
        if self._proses_simpan_invoice_berlangsung("membatalkan Invoice"):
            return
        alasan = self._alasan_tidak_bisa_batalkan_invoice()
        if alasan:
            QMessageBox.information(
                self, "Batalkan Invoice",
                f"Invoice {no_invoice} tidak dapat dibatalkan: {alasan}.",
            )
            return
        try:
            info = db_service.ambil_info_pembatalan_invoice(no_invoice)
        except Exception as exc:
            QMessageBox.warning(
                self, "Batalkan Invoice",
                f"Info Invoice gagal diambil: {exc}",
            )
            return
        if not info:
            QMessageBox.warning(
                self, "Batalkan Invoice",
                f"Invoice {no_invoice} tidak ditemukan.",
            )
            return
        dialog = DialogBatalkanInvoice(info, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        hasil_dialog = dialog.hasil()
        sukses, pesan = db_service.ubah_status_penagihan_invoice(
            no_invoice, "BATAL",
            kategori_batal=hasil_dialog["kategori"],
            catatan_batal=hasil_dialog["catatan"],
        )
        if not sukses:
            QMessageBox.warning(self, "Batalkan Invoice", pesan)
            return
        # Samakan state UI dengan database tanpa membuka ulang Workbook:
        # sheet menjadi arsip terkunci dan tidak menerima pembayaran lagi.
        self.status_invoice_aktif = "BATAL"
        active_sheet_id = str(
            getattr(self, "_active_workbook_sheet_id", "") or ""
        )
        meta = self._workbook_sheet_meta.get(active_sheet_id)
        if isinstance(meta, dict):
            meta["status"] = "BATAL"
            # Samakan metadata di sisi Univer agar menu konteks tab sheet
            # langsung membekukan Batalkan Invoice untuk sheet ini.
            set_meta = getattr(
                self.tabel_item_invoice, "set_invoice_sheet_meta", None
            )
            if callable(set_meta) and active_sheet_id:
                set_meta(active_sheet_id, meta)
        self._set_invoice_lunas_locked(True, dibatalkan=True)
        self.btn_catat_pembayaran.setEnabled(False)
        self._refresh_invoice_editor_title(dirty=False)
        self.load_histori_invoice()
        QMessageBox.information(self, "Invoice Dibatalkan", pesan)

    def _hubungkan_signal_invoice(self):
        self.txt_cari_invoice.textChanged.connect(lambda: self._search_timer.start())
        self.tabel_item_invoice.itemChanged.connect(self._on_table_item_changed)
        self.tabel_item_invoice.sheetEdited.connect(self._on_sheet_bulk_edited)
        self.cmb_tipe_invoice.currentIndexChanged.connect(self._on_template_changed)
        self.cmb_pajak.currentIndexChanged.connect(self.ubah_rekening_otomatis)
        self.btn_catat_pembayaran.clicked.connect(self.buka_dialog_pembayaran)

        for field in (
            self.txt_client,
            self.txt_ship_to,
            self.txt_no_invoice,
        ):
            field.textChanged.connect(self._on_metadata_changed)
        self.date_invoice.dateChanged.connect(self._on_invoice_date_changed)

        self.btn_ambil_resi.clicked.connect(self.buka_billing_queue)
        self.btn_simpan_db.clicked.connect(self.simpan_invoice_ke_db)
        self.btn_cetak.clicked.connect(self.tampilkan_preview)

    def _inisialisasi_invoice_ui(self):
        # Zoom global Ctrl+Scroll sengaja tidak dipasang pada tab Invoice.
        # Area spreadsheet Univer mengelola zoom-nya sendiri.
        self.apply_template(preserve_rows=False)
        self._set_rekening_otomatis(tandai_perubahan=False)
        self.sesuaikan_tema_lokal()
        # Histori dan preview nomor dimuat saat tab pertama kali dibuka.
        # Kerangka UI dapat dipersiapkan sebelum dashboard tanpa query tambahan.

    def refresh_session_ui(self):
        self._data_loaded = self.load_histori_invoice()
        return self._data_loaded

    def showEvent(self, event):
        super().showEvent(event)
        if not self._data_loaded:
            self.refresh_session_ui()
        if not self._preview_no_invoice_started:
            self._preview_no_invoice_started = True
            self._jadwalkan_preview_no_invoice()

    def _settings_template_invoice(self):
        return QSettings(
            self.SETTINGS_ORGANIZATION,
            self.SETTINGS_APPLICATION_TEMPLATE,
        )

    @staticmethod
    def _boleh_kelola_template_invoice():
        role = str(CURRENT_SESSION.get("role") or "").strip().upper()
        return role in {"ADMIN", "SUPER_ADMIN"} or bool(
            CURRENT_SESSION.get("is_developer")
        )

    def _opsi_combo_template_invoice(self):
        """Daftar template bawaan/kustom yang tersedia dan aksi membuat template baru."""
        names = [str(name) for name in self.template_configs]
        if self._boleh_kelola_template_invoice():
            names.append(self.TEMPLATE_ACTION_NEW)
        return names

    def _insert_template_combo_item(self, template_name):
        """Masukkan template sebelum item aksi agar aksi selalu berada paling bawah."""
        name = " ".join(str(template_name or "").strip().split())
        if not name or name == self.TEMPLATE_ACTION_NEW:
            return
        combo = getattr(self, "cmb_tipe_invoice", None)
        if combo is None or combo.findText(name) >= 0:
            return
        action_index = combo.findText(self.TEMPLATE_ACTION_NEW)
        insert_at = action_index if action_index >= 0 else combo.count()
        combo.insertItem(insert_at, name)

    def _set_current_template_option(self, template_name):
        """Pilih template yang benar-benar terdaftar; tidak membuat fallback diam-diam."""
        name = " ".join(str(template_name or "Standar").strip().split()) or "Standar"
        if name == self.TEMPLATE_ACTION_NEW:
            name = self._last_applied_template_name or "Standar"
        if name not in self.template_configs:
            raise ValueError(
                f"Template invoice '{name}' belum terdaftar. "
                "Pilih template yang tersedia atau buat template baru."
            )
        if self.cmb_tipe_invoice.findText(name) < 0:
            self._insert_template_combo_item(name)
        self.cmb_tipe_invoice.setCurrentText(name)

    @classmethod
    def _validasi_template_invoice_kustom(cls, display_name, template):
        name = " ".join(str(display_name or "").strip().split())
        if not name:
            raise ValueError("Nama template tidak boleh kosong.")
        if name.casefold() == cls.TEMPLATE_ACTION_NEW.casefold():
            raise ValueError("Nama tersebut dicadangkan untuk aksi Template Baru.")
        if name.casefold() == cls.TEMPLATE_REMOVED_LEGACY_NAME.casefold():
            raise ValueError("Nama Custom / Bebas sudah dihapus. Silakan gunakan nama template baru.")
        if not isinstance(template, dict):
            raise ValueError("Konfigurasi template tidak valid.")

        allowed_types = {"text", "integer", "decimal", "currency", "date"}
        columns = template.get("columns")
        if not isinstance(columns, list) or not columns:
            raise ValueError("Template harus memiliki minimal satu kolom.")

        normalized_columns = []
        seen_keys = set()
        seen_titles = set()
        for index, source in enumerate(columns):
            if not isinstance(source, dict):
                continue
            key = str(source.get("key") or "").strip()
            title = " ".join(str(source.get("title") or key).strip().split())
            data_type = str(source.get("type") or "text").strip().lower()
            if not key or key in seen_keys:
                raise ValueError("Key kolom kosong atau duplikat. Periksa struktur kolom.")
            if not title:
                raise ValueError(f"Judul kolom ke-{index + 1} tidak boleh kosong.")
            if data_type not in allowed_types:
                data_type = "text"
            try:
                width = min(900, max(35, int(source.get("width") or 110)))
            except (TypeError, ValueError):
                width = 110
            normalized_columns.append({
                "key": key,
                "title": title,
                "type": data_type,
                "width": width,
                "stretch": bool(source.get("stretch")),
            })
            seen_keys.add(key)
            seen_titles.add(title.casefold())

        if not normalized_columns:
            raise ValueError("Template tidak memiliki kolom yang dapat digunakan.")

        amount_key = str(template.get("amount_key") or "amount").strip()
        amount_column = next(
            (column for column in normalized_columns if column["key"] == amount_key),
            None,
        )
        if amount_column is None:
            raise ValueError(
                "Kolom nominal/subtotal yang menjadi dasar perhitungan tidak ditemukan. "
                "Pertahankan kolom amount atau kolom nominal aktif sebelum menyimpan template."
            )
        if amount_column.get("type") != "currency":
            raise ValueError("Kolom nominal utama harus bertipe currency.")

        result = deepcopy(template)
        result["columns"] = normalized_columns
        result["amount_key"] = amount_key
        result["version"] = max(1, int(result.get("version", 1) or 1))
        result["custom_template"] = True
        # Mark the template configuration as self-contained so a saved workbook
        # can restore its custom columns even on a computer without this local template entry.
        result["customized"] = True

        formula = result.get("formula")
        if isinstance(formula, dict):
            required = list(formula.get("sources") or []) + [formula.get("target")]
            if any(key and key not in seen_keys for key in required):
                result.pop("formula", None)
        return result

    def _muat_template_invoice_kustom(self):
        settings = self._settings_template_invoice()
        raw = settings.value(self.SETTINGS_KEY_TEMPLATE_KUSTOM, "{}")
        try:
            if isinstance(raw, dict):
                payload = raw
            else:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                payload = json.loads(str(raw or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            return {}

        result = {}
        built_in_names = {str(name).casefold() for name in INVOICE_TEMPLATES}
        built_in_names.update({
            self.TEMPLATE_ACTION_NEW.casefold(),
            self.TEMPLATE_REMOVED_LEGACY_NAME.casefold(),
        })
        for display_name, template in payload.items():
            normalized_name = " ".join(str(display_name or "").strip().split())
            if not normalized_name or normalized_name.casefold() in built_in_names:
                continue
            try:
                result[normalized_name] = self._validasi_template_invoice_kustom(
                    normalized_name, template
                )
            except (TypeError, ValueError):
                continue
        return result

    def simpan_template_invoice_aktif(self):
        """Simpan skema kolom aktif sebagai template lokal tanpa mengubah workbook."""
        if not self._boleh_kelola_template_invoice():
            QMessageBox.warning(
                self, "Akses Template", "Hanya Admin yang dapat membuat template Invoice."
            )
            return
        if self._invoice_lunas_locked or self._template_switch_pending:
            QMessageBox.information(
                self, "Template Invoice", "Template tidak dapat dibuat saat sheet sedang terkunci atau berganti template."
            )
            return
        if self._editor_univer_belum_siap("menyimpan template"):
            return

        dialog = DialogSimpanTemplateInvoice(
            self,
            default_customer=self.txt_client.text().strip(),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data_dialog = dialog.hasil()
        display_name = (
            f"{data_dialog['customer']} — {data_dialog['name']}"
            if data_dialog["customer"] else data_dialog["name"]
        )
        display_name = " ".join(display_name.split())
        if display_name.casefold() == self.TEMPLATE_ACTION_NEW.casefold() or display_name.casefold() in {str(name).casefold() for name in INVOICE_TEMPLATES}:
            QMessageBox.warning(
                self, "Nama Template", "Nama tersebut merupakan template bawaan dan tidak dapat ditimpa."
            )
            return
        existing_template_name = next(
            (
                name for name in self._saved_invoice_templates
                if str(name).casefold() == display_name.casefold()
            ),
            None,
        )
        if existing_template_name is not None:
            pilihan = QMessageBox.question(
                self,
                "Timpa Template?",
                f"Template '{existing_template_name}' sudah ada. Timpa definisi template tersebut?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if pilihan != QMessageBox.StandardButton.Yes:
                return
            if existing_template_name != display_name:
                self._saved_invoice_templates.pop(existing_template_name, None)

        container = self.tabel_item_invoice
        capture_live_model = getattr(container, "capture_live_model", None)
        combo = getattr(self, "cmb_tipe_invoice", None)
        if combo is not None:
            combo.setEnabled(False)

        def _selesai_simpan_template(raw_payload):
            try:
                if isinstance(raw_payload, str):
                    try:
                        payload = json.loads(raw_payload)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        payload = None
                else:
                    payload = raw_payload
                if not isinstance(payload, dict) or not isinstance(payload.get("columns"), list):
                    QMessageBox.warning(
                        self,
                        "Simpan Template",
                        "Struktur kolom terbaru dari Univer belum berhasil dibaca. Template tidak disimpan.",
                    )
                    return

                template = deepcopy(self.active_template or {})
                template["columns"] = deepcopy(payload["columns"])
                template["custom_template"] = True
                template["customer_name"] = data_dialog["customer"]
                template["template_label"] = display_name
                # Template menyimpan struktur/formula saja, bukan baris transaksi.
                normalized = self._validasi_template_invoice_kustom(display_name, template)
                self._saved_invoice_templates[display_name] = deepcopy(normalized)

                settings = self._settings_template_invoice()
                settings.setValue(
                    self.SETTINGS_KEY_TEMPLATE_KUSTOM,
                    json.dumps(self._saved_invoice_templates, ensure_ascii=False),
                )
                settings.sync()
                if settings.status() != QSettings.Status.NoError:
                    raise OSError("Pengaturan template tidak berhasil ditulis ke komputer ini.")

                self.template_configs[display_name] = deepcopy(normalized)
                self._insert_template_combo_item(display_name)
                QMessageBox.information(
                    self,
                    "Template Tersimpan",
                    f"Template '{display_name}' berhasil disimpan.\n\n"
                    "Template sudah tersedia pada daftar Template untuk workbook berikutnya.",
                )
            except Exception as exc:
                QMessageBox.warning(
                    self, "Gagal Menyimpan Template", f"Template tidak berhasil disimpan:\n{exc}"
                )
            finally:
                if combo is not None:
                    combo.setEnabled(not self._invoice_lunas_locked)

        if callable(capture_live_model) and bool(getattr(container, "using_univer", False)):
            if not capture_live_model(_selesai_simpan_template):
                if combo is not None:
                    combo.setEnabled(not self._invoice_lunas_locked)
                QMessageBox.warning(
                    self,
                    "Simpan Template",
                    "Editor Univer sedang sibuk atau belum dapat menangkap struktur workbook. Coba lagi.",
                )
            return

        _selesai_simpan_template({"columns": deepcopy(self.active_columns)})

    def _settings_histori(self):
        return QSettings(
            self.SETTINGS_ORGANIZATION,
            self.SETTINGS_APPLICATION_HISTORI,
        )

    @classmethod
    def _normalisasi_lebar_kolom(cls, value, jumlah_kolom):
        if not isinstance(value, (list, tuple)):
            return None
        if len(value) != jumlah_kolom:
            return None

        hasil = []
        try:
            for width in value:
                hasil.append(
                    min(
                        max(cls.MIN_LEBAR_KOLOM, int(width)),
                        cls.MAX_LEBAR_KOLOM,
                    )
                )
        except (TypeError, ValueError):
            return None
        return hasil

    def simpan_lebar_kolom_histori(self, tabel):
        # Lebar histori disimpan apa adanya; tidak ada konversi faktor zoom.
        try:
            lebar_kolom = [
                min(
                    max(self.MIN_LEBAR_KOLOM, int(tabel.columnWidth(index))),
                    self.MAX_LEBAR_KOLOM,
                )
                for index in range(tabel.columnCount())
            ]
            settings = self._settings_histori()
            settings.setValue(self.SETTINGS_KEY_LEBAR_HISTORI, lebar_kolom)
            settings.sync()
        except (TypeError, ValueError, RuntimeError) as exc:
            logger.exception("Gagal menyimpan lebar kolom histori.")

    def load_lebar_kolom_histori(self, tabel):
        lebar_default = [
            tabel.columnWidth(index)
            for index in range(tabel.columnCount())
        ]
        lebar_tersimpan = self._normalisasi_lebar_kolom(
            self._settings_histori().value(self.SETTINGS_KEY_LEBAR_HISTORI),
            tabel.columnCount(),
        )
        lebar_dasar = lebar_tersimpan or lebar_default

        try:
            header = tabel.horizontalHeader()
            with blokir_signal_sementara(header):
                for index, width in enumerate(lebar_dasar):
                    tabel.setColumnWidth(index, int(width))
        except (TypeError, ValueError, RuntimeError) as exc:
            logger.exception("Gagal memuat lebar kolom histori.")

    @staticmethod
    def _alignment_tipe_invoice(data_type):
        if data_type in {"currency", "integer", "decimal"}:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        if data_type == "date":
            return Qt.AlignmentFlag.AlignCenter
        return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

    @staticmethod
    def _buat_item_tabel(value, column):
        data_type = column.get("type", "text")
        nilai = "" if value is None else str(value)
        if data_type == "text":
            nilai = nilai.upper()

        return buat_tabel_item(
            text=nilai,
            alignment=TabInvoice._alignment_tipe_invoice(data_type),
        )

    def _current_template_config(self):
        if self.current_template_override:
            return deepcopy(self.current_template_override)
        name = self.cmb_tipe_invoice.currentText() or "Standar"
        if name not in self.template_configs:
            raise ValueError(f"Template invoice '{name}' tidak ditemukan.")
        return deepcopy(self.template_configs[name])

    def _capture_rows_by_key(self):
        rows = []
        if not self.active_columns:
            return rows
        active_keys = {column.get("key") for column in self.active_columns}
        for row in range(self.tabel_item_invoice.rowCount()):
            row_data = {}
            hidden_values = {
                key: value
                for key, value in self.tabel_item_invoice.row_template_values(row).items()
                if key not in active_keys
            }
            for column_index, column in enumerate(self.active_columns):
                item = self.tabel_item_invoice.item(row, column_index)
                row_data[column["key"]] = item.text() if item else ""

            # KOLI (package) dan QTY (quantity) adalah satu data yang sama:
            # sumbernya tetap kolom koli dari data_resi. Saat berpindah template,
            # salin nilai yang sedang terlihat ke alias template lainnya agar
            # edit manual di salah satu template tidak tertinggal oleh nilai lama.
            has_package = "package" in active_keys
            has_quantity = "quantity" in active_keys
            if has_package and not has_quantity:
                row_data["quantity"] = row_data.get("package", "")
            elif has_quantity and not has_package:
                row_data["package"] = row_data.get("quantity", "")

            if hidden_values:
                row_data["__template_values__"] = hidden_values
            source_metadata = self.tabel_item_invoice.row_source_metadata(row)
            if source_metadata:
                row_data["__source_resi__"] = source_metadata
            has_visible_values = any(
                str(value).strip()
                for key, value in row_data.items()
                if key not in {"__source_resi__", "__template_values__"}
            )
            has_hidden_values = any(str(value).strip() for value in hidden_values.values())
            if has_visible_values or has_hidden_values or source_metadata:
                rows.append(row_data)
        return rows

    def _tambahkan_row_invoice(self, row_data, renumber=True):
        row_data = dict(row_data or {})
        source_metadata = row_data.pop("__source_resi__", None)
        template_values = row_data.pop("__template_values__", {})
        template_values = dict(template_values) if isinstance(template_values, dict) else {}
        active_keys = {column.get("key") for column in self.active_columns}

        # Kompatibilitas dengan detail Invoice lama atau hasil template lain:
        # key yang tidak dikenal template aktif disimpan, bukan dibuang.
        for key, value in row_data.items():
            if key not in active_keys:
                template_values[key] = value

        row = self.tabel_item_invoice.rowCount()
        self.tabel_item_invoice.insertRow(row)
        for column_index, column in enumerate(self.active_columns):
            key = column["key"]
            value = row_data.get(
                key,
                template_values.get(key, row_data.get(column.get("title", ""), "")),
            )
            self.tabel_item_invoice.setItem(
                row,
                column_index,
                self._buat_item_tabel(value, column),
            )

        # Hanya simpan key yang belum punya kolom pada template aktif.
        template_values = {
            key: value for key, value in template_values.items()
            if key not in active_keys
        }
        self.tabel_item_invoice.set_row_template_values(row, template_values)
        if isinstance(source_metadata, dict):
            self.tabel_item_invoice.set_row_source_metadata(row, source_metadata)
        if renumber:
            self.tabel_item_invoice.renumber_rows()
        return row

    def _pastikan_baris_invoice(self):
        if self.tabel_item_invoice.rowCount() == 0:
            self.tabel_item_invoice.insertRow(0)
        self.tabel_item_invoice.renumber_rows()

    def _pasang_struktur_template_invoice(self, old_rows):
        self.tabel_item_invoice.invoice_columns = deepcopy(self.active_columns)
        updates_sebelumnya = self.tabel_item_invoice.updatesEnabled()
        self.tabel_item_invoice.setUpdatesEnabled(False)
        try:
            with blokir_signal_sementara(self.tabel_item_invoice):
                self.tabel_item_invoice.clear()
                self.tabel_item_invoice.setColumnCount(len(self.active_columns))
                self.tabel_item_invoice.setHorizontalHeaderLabels(self.headers_aktif)
                self.tabel_item_invoice.setRowCount(0)

                header = self.tabel_item_invoice.horizontalHeader()
                has_stretch = False
                for index, column in enumerate(self.active_columns):
                    header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
                    if column.get("stretch") and not has_stretch:
                        has_stretch = True
                    self.tabel_item_invoice.setColumnWidth(
                        index,
                        int(column.get("width", 110)),
                    )

                for row_data in old_rows:
                    self._tambahkan_row_invoice(row_data)
                self._pastikan_baris_invoice()
        finally:
            self.tabel_item_invoice.setUpdatesEnabled(updates_sebelumnya)

    def apply_template(self, preserve_rows=True, rows_override=None):
        old_rows = rows_override if rows_override is not None else (
            self._capture_rows_by_key() if preserve_rows else []
        )
        template = self._current_template_config()
        self.active_template = template
        self.active_columns = deepcopy(template.get("columns", []))
        self.headers_aktif = [
            column.get("title", column.get("key", ""))
            for column in self.active_columns
        ]

        self._sedang_memuat_item = True
        try:
            self._pasang_struktur_template_invoice(old_rows)
        finally:
            self._sedang_memuat_item = False

        self.hitung_ulang_total_tagihan()
        self._last_applied_template_name = (
            self.cmb_tipe_invoice.currentText() or "Standar"
        )

    def _restore_template_selection(self, template_name):
        combo = self.cmb_tipe_invoice
        previous = combo.blockSignals(True)
        try:
            self._set_current_template_option(template_name or "Standar")
        finally:
            combo.blockSignals(previous)

    def _editor_univer_belum_siap(self, aksi):
        """Cegah operasi legacy ketika WebView workbook sudah dikonfigurasi."""
        container = getattr(self, "tabel_item_invoice", None)
        if not bool(getattr(container, "univer_present", False)):
            return False
        if bool(getattr(container, "using_univer", False)):
            return False
        detail = str(getattr(container, "_last_error", "") or "").strip()
        pesan = (
            f"Belum dapat {aksi} karena editor Univer belum siap. "
            "Tunggu sampai workbook selesai dimuat atau gunakan tombol "
            "'Coba Muat Ulang Univer' pada area editor."
        )
        if detail:
            pesan += "\n\nDetail: " + detail
        QMessageBox.warning(self, "Univer Belum Siap", pesan)
        return True

    def _on_template_changed(self, *_):
        selected_template = str(self.cmb_tipe_invoice.currentText() or "").strip()
        if selected_template == self.TEMPLATE_ACTION_NEW:
            previous_template = self._last_applied_template_name or "Standar"
            self._restore_template_selection(previous_template)
            if self._loading_invoice or self._template_switch_pending:
                return
            self.simpan_template_invoice_aktif()
            return

        if self._loading_invoice or self._invoice_lunas_locked:
            return
        if self._template_switch_pending:
            return

        container = self.tabel_item_invoice
        previous_template = self._last_applied_template_name or "Standar"
        if self._editor_univer_belum_siap("mengganti template"):
            self._restore_template_selection(previous_template)
            return
        capture_live_model = getattr(container, "capture_live_model", None)
        if callable(capture_live_model) and bool(getattr(container, "using_univer", False)):
            self._template_switch_pending = True
            self.cmb_tipe_invoice.setEnabled(False)

            def _finish_template_switch(payload):
                try:
                    if not payload:
                        self._restore_template_selection(previous_template)
                        QMessageBox.warning(
                            self,
                            "Ganti Template",
                            "Data terbaru dari editor Univer belum berhasil dibaca. "
                            "Template tidak diubah agar data tidak hilang. Silakan coba lagi.",
                        )
                        return

                    self._sedang_memuat_item = True
                    try:
                        apply_live_snapshot = getattr(container, "apply_live_snapshot", None)
                        if not callable(apply_live_snapshot) or not apply_live_snapshot(payload):
                            raise RuntimeError("Snapshot editor tidak dapat diterapkan ke model Invoice.")
                        old_rows = self._capture_rows_by_key()
                    finally:
                        self._sedang_memuat_item = False

                    self.current_template_override = None
                    self.apply_template(preserve_rows=False, rows_override=old_rows)
                    self._mark_dirty()
                except Exception as exc:
                    self._restore_template_selection(previous_template)
                    QMessageBox.warning(
                        self,
                        "Ganti Template",
                        f"Gagal mengambil data terbaru dari editor:\n{exc}\n\n"
                        "Template lama dipertahankan agar data tidak hilang.",
                    )
                finally:
                    self._template_switch_pending = False
                    self.cmb_tipe_invoice.setEnabled(not self._invoice_lunas_locked)

            if capture_live_model(_finish_template_switch):
                return

            # A configured Univer WebView must not fall through to the hidden
            # Qt model: its snapshot may be newer than the legacy table.
            self._template_switch_pending = False
            self.cmb_tipe_invoice.setEnabled(not self._invoice_lunas_locked)
            self._restore_template_selection(previous_template)
            QMessageBox.warning(
                self,
                "Ganti Template",
                "Snapshot Univer sedang digunakan atau belum dapat dibaca. "
                "Template lama dipertahankan agar data tidak hilang. Coba lagi."
            )
            return

        old_rows = self._capture_rows_by_key()
        self.current_template_override = None
        self.apply_template(preserve_rows=False, rows_override=old_rows)
        self._mark_dirty()


    def _column_index_by_key(self, key):
        for index, column in enumerate(self.active_columns):
            if column.get("key") == key:
                return index
        return -1

    def _on_table_item_changed(self, item):
        if self._invoice_lunas_locked:
            return
        if self._sedang_memuat_item or self._sedang_menghitung:
            return

        if 0 <= item.column() < len(self.active_columns):
            column = self.active_columns[item.column()]
            with blokir_signal_sementara(self.tabel_item_invoice):
                self._normalisasi_item_invoice(item, column)
                if column.get("key") == "no":
                    self.tabel_item_invoice.set_row_no_manual(item.row(), True)
                if column.get("key") == "resi":
                    source_metadata = self.tabel_item_invoice.row_source_metadata(item.row())
                    nomor_sumber = str((source_metadata or {}).get("no_resi") or "").strip().upper()
                    baris_lanjutan = bool(
                        source_metadata
                        and not item.text().strip()
                        and source_metadata.get("detail_urutan") is not None
                    )
                    if (
                        source_metadata
                        and item.text().strip().upper() != nomor_sumber
                        and not baris_lanjutan
                    ):
                        self.tabel_item_invoice.set_row_source_metadata(item.row(), None)

        self._apply_formula_for_row(item.row(), edited_column=item.column())
        sync_cell = getattr(self.tabel_item_invoice, "sync_cell", None)
        if callable(sync_cell):
            sync_cell(item.row(), item.column())
        self.hitung_ulang_total_tagihan()
        self._mark_dirty()

    def _normalisasi_item_invoice(self, item, column):
        item.setTextAlignment(self._alignment_tipe_invoice(column.get("type", "text")))
        try:
            value = _normalisasi_nilai_invoice(item.text(), column)
        except ValueError:
            # Nilai invalid tetap dipertahankan agar validasi saat Simpan dapat
            # mengarahkan pengguna ke sel yang bermasalah melalui dialog.
            return
        if item.text() != value:
            item.setText(value)

    def _normalisasi_format_item_tabel(self):
        for row in range(self.tabel_item_invoice.rowCount()):
            for column_index, column in enumerate(self.active_columns):
                item = self.tabel_item_invoice.item(row, column_index)
                if item is None:
                    continue
                self._normalisasi_item_invoice(item, column)

    def _on_sheet_bulk_edited(self):
        if self._invoice_lunas_locked:
            return
        if self._sedang_memuat_item or self._loading_invoice:
            return

        # Saat QWebEngine/Univer pertama kali bootstrap, bridge mengirim satu
        # snapshot awal untuk menyelaraskan model Qt. Snapshot itu memancarkan
        # sheetEdited walaupun pengguna belum mengubah apa pun. Jangan jadikan
        # sheet pembuka kosong sebagai draft kotor; kalau ada sel/metadata yang
        # benar-benar diisi, _is_pristine_initial_workbook() langsung False.
        pristine_bootstrap = self._is_pristine_initial_workbook()

        with blokir_signal_sementara(self.tabel_item_invoice):
            self._normalisasi_format_item_tabel()
            self._recalculate_all_formulas()

        self.hitung_ulang_total_tagihan()
        if pristine_bootstrap:
            self._dirty = False
            self._workbook_dirty = False
            self.btn_simpan_db.setEnabled(False)
            self.lbl_title_editor.setText("DRAFT INVOICE BARU")
            return
        self._mark_dirty()

    def _on_invoice_date_changed(self, *_):
        if not self._loading_invoice and not self._invoice_lunas_locked and not self.no_invoice_aktif:
            self._jadwalkan_preview_no_invoice()
        self._on_metadata_changed()

    def _on_metadata_changed(self, *_):
        if self._loading_invoice or self._invoice_lunas_locked:
            return
        self.hitung_ulang_total_tagihan()
        self._mark_dirty()

    def _update_print_menu_state(self):
        """Tombol Cetak membuka Preview; aksi output diatur di dalam Preview."""
        button = getattr(self, "btn_cetak", None)
        if button is None:
            return
        cancelled = bool(getattr(self, "_invoice_dibatalkan", False))
        button.setEnabled(not cancelled)

    def _refresh_invoice_editor_title(self, dirty=None):
        """Render active-sheet identity; '*' is reserved for edits on this sheet."""
        is_dirty = bool(self._dirty) if dirty is None else bool(dirty)
        invoice_no = str(self.no_invoice_aktif or "").strip().upper()
        status = str(self.status_invoice_aktif or "DRAFT").strip().upper()

        if invoice_no:
            if status == "LUNAS":
                title = f"INVOICE LUNAS: {invoice_no}"
            elif status == "BATAL":
                title = f"INVOICE BATAL: {invoice_no}"
            else:
                title = f"EDIT INVOICE: {invoice_no}"
        else:
            active_meta = self._workbook_sheet_meta.get(
                str(self._active_workbook_sheet_id or ""), {}
            )
            sheet_name = str(active_meta.get("sheet_name") or "").strip()
            if self._workbook_mode_active and sheet_name:
                title = f"DRAFT INVOICE: {sheet_name}"
            else:
                title = "DRAFT INVOICE BARU"

        # Escape teks yang berasal dari metadata agar selalu ditampilkan sebagai
        # teks biasa. Hanya karakter * yang memakai warna merah.
        safe_title = html.escape(title)
        if is_dirty and not self._invoice_lunas_locked:
            safe_title += ' <span style="color:#D32F2F; font-weight:700;">*</span>'
        self.lbl_title_editor.setText(safe_title)

    def _mark_dirty(self):
        if self._loading_invoice or self._invoice_lunas_locked:
            return
        self._initial_workbook_pristine = False
        self._workbook_edit_revision += 1
        self._dirty = True
        if self._workbook_mode_active:
            self._workbook_dirty = True
            active_sheet_id = str(self._active_workbook_sheet_id or "").strip()
            if active_sheet_id:
                self._dirty_workbook_sheet_ids.add(active_sheet_id)
        if not self._sedang_menyimpan_invoice and not self._pending_workbook_rename:
            self.btn_simpan_db.setEnabled(True)
        self._update_print_menu_state()
        if self._workbook_mode_active:
            self._simpan_meta_sheet_aktif_ke_univer()
        self._refresh_invoice_editor_title(dirty=True)


    def get_unsaved_changes(self):
        """Laporkan perubahan Invoice/Workbook yang belum berhasil disimpan."""
        if self._sedang_menyimpan_invoice:
            return ["Proses penyimpanan Invoice masih berlangsung."]
        dirty_sheet_ids = set(getattr(self, "_dirty_workbook_sheet_ids", set()) or ())
        workbook_dirty = bool(
            getattr(self, "_workbook_dirty", False)
            or dirty_sheet_ids
            or getattr(self, "_pending_workbook_rename", False)
            or getattr(self, "_pending_workbook_capture", False)
        )
        invoice_dirty = bool(getattr(self, "_dirty", False))

        if not workbook_dirty and not invoice_dirty:
            return []

        if getattr(self, "_workbook_mode_active", False):
            sheet_names = []
            sheet_meta = getattr(self, "_workbook_sheet_meta", {}) or {}
            for sheet_id in sorted(dirty_sheet_ids):
                meta = sheet_meta.get(str(sheet_id)) or {}
                name = str(meta.get("sheet_name") or "").strip()
                if name:
                    sheet_names.append(name)

            if invoice_dirty and not sheet_names:
                active_id = str(getattr(self, "_active_workbook_sheet_id", "") or "")
                meta = sheet_meta.get(active_id) or {}
                active_name = str(meta.get("sheet_name") or "").strip()
                if active_name:
                    sheet_names.append(active_name)

            workbook_no = str(getattr(self, "no_workbook_aktif", "") or "").strip()
            workbook_label = f"Workbook {workbook_no}" if workbook_no else "Workbook Invoice"
            if sheet_names:
                daftar_sheet = ", ".join(dict.fromkeys(sheet_names))
                return [f"Perubahan {workbook_label} ({daftar_sheet}) belum disimpan."]
            return [f"Perubahan {workbook_label} belum disimpan."]

        nomor = str(getattr(self, "no_invoice_aktif", "") or "").strip()
        if nomor:
            return [f"Perubahan Invoice {nomor} belum disimpan."]
        return ["Draft Invoice baru belum disimpan."]

    def _apply_formula_for_row(self, row, edited_column=None):
        formula = self.active_template.get("formula")
        if not formula or formula.get("operation") != "multiply":
            return

        source_keys = formula.get("sources", [])
        target_key = formula.get("target")
        # A formula entered directly in Univer takes precedence over the
        # template's legacy Python multiply formula for this row.
        hidden_values = self.tabel_item_invoice.row_template_values(row)
        formula_cells = hidden_values.get("__formula_cells__", {})
        if isinstance(formula_cells, dict) and formula_cells.get(target_key):
            return
        source_indexes = [self._column_index_by_key(key) for key in source_keys]
        target_index = self._column_index_by_key(target_key)
        if target_index < 0 or any(index < 0 for index in source_indexes):
            return
        if edited_column is not None and edited_column not in source_indexes:
            return

        values = []
        for index in source_indexes:
            item = self.tabel_item_invoice.item(row, index)
            text = item.text().strip() if item else ""
            # Jangan menafsirkan operand kosong sebagai nol. Pada template
            # Ritel, nilai ONGKIR dari Resi/manual harus tetap dipertahankan
            # sampai semua sumber rumus (KOLI dan PRICE) benar-benar diisi.
            if not text:
                return
            try:
                values.append(_parse_invoice_number(text, self.active_columns[index].get("type", "decimal")))
            except ValueError:
                return

        with localcontext() as context:
            context.prec = max(28, sum(len(value.as_tuple().digits) for value in values) + 2)
            result = Decimal("1")
            for value in values:
                result *= value
            nilai_akhir = int(result.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        self._sedang_menghitung = True
        try:
            item = self.tabel_item_invoice.item(row, target_index)
            teks_akhir = format_ke_rupiah(nilai_akhir)

            if item is None:
                item = self._buat_item_tabel(
                    teks_akhir,
                    self.active_columns[target_index],
                )
                self.tabel_item_invoice.setItem(row, target_index, item)
            else:
                item.setText(teks_akhir)
        finally:
            self._sedang_menghitung = False

    def _recalculate_all_formulas(self):
        for row in range(self.tabel_item_invoice.rowCount()):
            self._apply_formula_for_row(row)
        refresh = getattr(self.tabel_item_invoice, "refresh_univer", None)
        if callable(refresh):
            refresh()

    def _terapkan_ringkasan_total_invoice(
        self,
        subtotal,
        pajak,
        total,
        ada_nominal,
        *,
        tax_name=None,
        invalid=False,
    ):
        """Simpan dan render nominal sheet aktif tanpa membaca ulang tabel."""
        self.subtotal_invoice_aktif = max(0, int(subtotal or 0))
        self.pajak_invoice_aktif = max(0, int(pajak or 0))
        self.total_invoice_aktif = max(0, int(total or 0))
        self._invoice_has_nominal = bool(ada_nominal)

        jenis_pajak = str(
            tax_name if tax_name is not None else self.cmb_pajak.currentText()
        ).strip().upper() or "NONPAJAK"
        tampilkan_pajak = self._kelas_pajak_invoice(jenis_pajak) == "PAJAK"

        self.lbl_subtotal_caption.setVisible(tampilkan_pajak)
        self.lbl_subtotal.setVisible(tampilkan_pajak)
        self.lbl_pajak_caption.setVisible(tampilkan_pajak)
        self.lbl_pajak_nominal.setVisible(tampilkan_pajak)

        if invalid:
            self.lbl_subtotal.setText("PERIKSA INPUT ANGKA")
            self.lbl_pajak_caption.setText("PAJAK")
            self.lbl_pajak_nominal.setText("BELUM DIHITUNG")
            self.lbl_total_tagihan.setText("INPUT BELUM VALID")
            return

        teks_subtotal = (
            f"Rp {format_ke_rupiah(self.subtotal_invoice_aktif)}"
            if self._invoice_has_nominal else "Rp -"
        )
        teks_pajak = (
            f"Rp {format_ke_rupiah(self.pajak_invoice_aktif)}"
            if self._invoice_has_nominal else "Rp -"
        )
        teks_total = (
            f"Rp {format_ke_rupiah(self.total_invoice_aktif)}"
            if self._invoice_has_nominal else "Rp -"
        )
        self.lbl_subtotal.setText(teks_subtotal)
        self.lbl_pajak_caption.setText(jenis_pajak)
        self.lbl_pajak_nominal.setText(teks_pajak)
        self.lbl_total_tagihan.setText(teks_total)

    def hitung_ulang_total_tagihan(self, *_):
        if self._sedang_memuat_item:
            return

        amount_column = self._column_index_by_key(
            self.active_template.get("amount_key", "amount")
        )
        subtotal = 0
        invalid_amount = False
        ada_nominal_diisi = False
        formula = self.active_template.get("formula") or {}
        source_indexes = [
            self._column_index_by_key(key) for key in formula.get("sources", [])
        ] if formula.get("operation") == "multiply" else []
        if amount_column >= 0:
            for row in range(self.tabel_item_invoice.rowCount()):
                item = self.tabel_item_invoice.item(row, amount_column)
                teks_nominal = item.text().strip() if item is not None else ""
                if teks_nominal and teks_nominal != "-":
                    ada_nominal_diisi = True
                try:
                    for index in source_indexes:
                        if index < 0:
                            continue
                        source = self.tabel_item_invoice.item(row, index)
                        _parse_invoice_number(
                            source.text() if source else "",
                            self.active_columns[index].get("type", "decimal"),
                        )
                    subtotal += int(_parse_invoice_number(item.text() if item else "", "currency"))
                except ValueError:
                    invalid_amount = True

        if invalid_amount:
            self._terapkan_ringkasan_total_invoice(
                subtotal, 0, 0, ada_nominal_diisi,
                tax_name=self.cmb_pajak.currentText(),
                invalid=True,
            )
            return

        tax_name = self.cmb_pajak.currentText()
        tax_rate = {
            "NONPAJAK": Decimal("0"),
            "PPN 1,1%": Decimal("0.011"),
        }.get(tax_name, Decimal("0"))
        with localcontext() as context:
            context.prec = max(28, len(str(subtotal)) + 8)
            tax_value = int(
                (Decimal(subtotal) * tax_rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        self._terapkan_ringkasan_total_invoice(
            subtotal,
            tax_value,
            subtotal + tax_value,
            ada_nominal_diisi,
            tax_name=tax_name,
        )

    @staticmethod
    def _muat_data_perusahaan():
        try:
            data = muat_pengaturan_sistem()
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.exception("Gagal memuat data perusahaan untuk invoice.")
            return {}

    def _payment_info_otomatis(self, jenis_pajak=None):
        """Ambil informasi pembayaran dari data perusahaan yang tersimpan."""
        pengaturan = self._muat_data_perusahaan()
        pajak_dipilih = str(
            jenis_pajak if jenis_pajak is not None else self.cmb_pajak.currentText()
        ).strip().upper()
        key_rekening = (
            "rekening_nonpajak"
            if pajak_dipilih == "NONPAJAK"
            else "rekening_pajak"
        )
        data_rekening = pengaturan.get(key_rekening, [])

        if isinstance(data_rekening, list):
            return " | ".join(
                str(item).strip()
                for item in data_rekening
                if str(item).strip()
            ).upper()
        if isinstance(data_rekening, str):
            return data_rekening.strip().upper()
        return ""

    def _set_rekening_otomatis(self, tandai_perubahan=True):
        # Payment info tidak lagi diedit di form Invoice. Nilainya tetap
        # diambil otomatis dari pengaturan perusahaan dan disimpan sebagai
        # snapshot metadata agar invoice lama tetap konsisten saat dibuka.
        self._payment_info_snapshot = self._payment_info_otomatis()
        self.hitung_ulang_total_tagihan()

        if tandai_perubahan:
            self._mark_dirty()

    def ubah_rekening_otomatis(self, *_):
        if self._loading_invoice or self._invoice_lunas_locked:
            return
        self._set_rekening_otomatis(tandai_perubahan=True)

    def _is_pristine_initial_workbook(self):
        """True bila editor hanya berisi sheet pembuka kosong yang belum disimpan."""
        if not self._initial_workbook_pristine:
            return False
        if self.workbook_id_aktif or self.no_workbook_aktif or self.no_invoice_aktif:
            return False
        if len(self._workbook_sheet_meta or {}) > 1:
            return False
        if self.txt_client.text().strip() or self.txt_ship_to.text().strip():
            return False
        if self._source_resi:
            return False
        # Baris pertama sering berisi nomor urut otomatis (kolom "no"). Itu
        # bukan data transaksi dan tidak membuat placeholder menjadi draft.
        table = self.tabel_item_invoice
        for row in range(table.rowCount()):
            for column_index, column in enumerate(self.active_columns):
                if str(column.get("key") or "").strip().lower() == "no":
                    continue
                item = table.item(row, column_index)
                if item is not None and item.text().strip():
                    return False
                hidden = table.row_template_values(row)
                if hidden and any(value not in (None, "", {}, []) for value in hidden.values()):
                    return False
                source = table.row_source_metadata(row)
                if source:
                    return False
        return True

    @staticmethod
    def _signature_snapshot_workbook(snapshot):
        """Fingerprint data Workbook tanpa state navigasi/tampilan sementara.

        Active sheet, zoom dan posisi scroll tidak mengubah isi invoice dan
        tidak seharusnya memicu peringatan perubahan yang belum disimpan.
        Struktur sheet, urutan, nama, metadata bisnis, formula, format dan isi sel
        tetap dihitung agar perubahan nyata tidak terlewat.
        """
        if not isinstance(snapshot, dict) or not snapshot:
            return ""
        normalized = deepcopy(snapshot)
        custom = normalized.get("custom")
        if isinstance(custom, dict):
            custom.pop("kargoActiveSheetId", None)
            # is_new_sheet hanya penanda lifecycle internal untuk sheet draft
            # baru. Flag ini dapat diset/dihapus saat bridge melakukan bootstrap
            # atau saat memulihkan workbook, bukan edit isi oleh pengguna.
            # Keberadaan sheet baru sendiri tetap terdeteksi dari struktur
            # snapshot/sheetOrder dan handler aktivasi sheet.
            invoice_sheets = custom.get("kargoInvoiceSheets")
            if isinstance(invoice_sheets, dict):
                for sheet_meta in invoice_sheets.values():
                    if isinstance(sheet_meta, dict):
                        sheet_meta.pop("is_new_sheet", None)
        sheets = normalized.get("sheets")
        if isinstance(sheets, dict):
            for sheet_data in sheets.values():
                if not isinstance(sheet_data, dict):
                    continue
                for view_key in ("zoomRatio", "scrollTop", "scrollLeft"):
                    sheet_data.pop(view_key, None)
        try:
            encoded = json.dumps(
                normalized,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
        except (TypeError, ValueError):
            return ""
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _univer_snapshot_should_mark_dirty(self, data, active_sheet_changed=False):
        """Tentukan dirty berdasarkan perbedaan snapshot, bukan event generik.

        Univer juga mengirim snapshot setelah restore, aktivasi sheet, zoom dan
        sinkronisasi bridge. Event tersebut tidak dianggap edit jika fingerprint
        isi Workbook tetap sama dengan baseline terakhir yang tersimpan.
        """
        if not isinstance(data, dict):
            return True
        workbook_snapshot = data.get("workbook")
        signature = self._signature_snapshot_workbook(workbook_snapshot)
        if not signature:
            return True

        if active_sheet_changed:
            # Univer emits a full workbook snapshot on ActiveSheetChanged even
            # when the user only navigates between tabs. A real cell/format edit
            # still has its own SheetValueChanged/SheetSkeletonChanged or
            # CommandExecuted snapshot path, while sheet creation/order changes
            # are marked explicitly by their Python handlers.
            if self._workbook_clean_baseline_pending or not self._workbook_clean_snapshot_signature:
                self._workbook_clean_snapshot_signature = signature
                self._workbook_clean_baseline_pending = False
            return False

        if not self._workbook_clean_snapshot_signature:
            # First stable bridge snapshot after Univer bootstrap. Any explicit
            # draft operation is already marked by its Python handler; this
            # baseline only prevents the initial sync from looking like an edit.
            self._workbook_clean_snapshot_signature = signature
            self._workbook_clean_baseline_pending = False
            return False

        return signature != self._workbook_clean_snapshot_signature

    def _set_workbook_clean_snapshot_baseline(self, snapshot):
        signature = self._signature_snapshot_workbook(snapshot)
        if signature:
            self._workbook_clean_snapshot_signature = signature
            self._workbook_clean_baseline_pending = False
            return True
        return False

    def _konfirmasi_buang_perubahan(self, tindakan):
        if not self._dirty and not self._workbook_dirty:
            return True
        # Jangan menampilkan peringatan saat pengguna baru membuka tab Invoice
        # lalu langsung memilih Workbook tersimpan. Sheet pembuka kosong belum
        # mempunyai nomor Invoice, Workbook ID, atau data yang dibuat pengguna.
        if self._is_pristine_initial_workbook():
            self._dirty = False
            self._workbook_dirty = False
            self.btn_simpan_db.setEnabled(False)
            return True

        answer = QMessageBox.question(
            self,
            "Invoice Belum Disimpan",
            (
                "Perubahan invoice belum disimpan. "
                f"Tetap {str(tindakan or 'melanjutkan')}?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _invoice_aktif_bisa_ditambah_resi(self):
        """True hanya untuk sheet Invoice tersimpan yang belum terminal."""
        status = str(self.status_invoice_aktif or "").strip().upper()
        return bool(
            self._workbook_mode_active
            and self.workbook_id_aktif
            and self._active_workbook_sheet_id
            and self.no_invoice_aktif
            and self.tabel_item_invoice.using_univer
            and not self._invoice_lunas_locked
            and status in {"BELUM LUNAS", "BELUM DITAGIH", "CICILAN", "MACET"}
        )

    def _ambil_info_invoice_tersimpan(self, no_invoice=None):
        """Ambil status dan Bill To otoritatif dari header database."""
        nomor = str(no_invoice or self.no_invoice_aktif or "").strip().upper()
        if not nomor:
            raise ValueError("Nomor Invoice aktif tidak tersedia.")
        header, _details = db_service.ambil_invoice_by_no(nomor)
        if not header:
            raise RuntimeError(
                f"Invoice {nomor} tidak ditemukan di database. Muat ulang Workbook."
            )
        return {
            "no_invoice": nomor,
            "client": " ".join(str(header[0] or "").strip().upper().split()),
            "tipe_invoice": str(header[1] or "").strip(),
            "jenis_pajak": str(header[2] or "NONPAJAK").strip().upper(),
            "status": str(header[3] or "").strip().upper(),
            "tanggal": str(header[4] or "").strip(),
        }

    def _simpan_meta_field_sheet_aktif(self, key, value):
        sheet_id = str(self._active_workbook_sheet_id or "").strip()
        if not sheet_id:
            return
        meta = dict(self._workbook_sheet_meta.get(sheet_id) or {})
        meta[key] = value
        self._workbook_sheet_meta[sheet_id] = meta
        setter = getattr(self.tabel_item_invoice, "set_invoice_sheet_meta", None)
        if callable(setter):
            setter(sheet_id, meta)

    def _sinkronkan_bill_to_invoice_tersimpan(self, client_tersimpan):
        """Bill To invoice bernomor adalah snapshot database dan tidak boleh menyimpang."""
        client = " ".join(str(client_tersimpan or "").strip().upper().split())
        if not client:
            raise ValueError("Bill To pada Invoice tersimpan kosong.")
        current = " ".join(str(self.txt_client.text() or "").strip().upper().split())
        if current != client:
            with QSignalBlocker(self.txt_client):
                self.txt_client.setText(client)
            QMessageBox.information(
                self,
                "Bill To Invoice Tersimpan",
                "Bill To pada Invoice yang sudah memiliki nomor resmi mengikuti "
                f"data tersimpan: {client}. Perubahan Bill To tidak diterapkan pada Invoice lama; "
                "pilih pihak tertagih lain bila Resi baru harus dibuat dalam sheet Invoice baru.",
            )
        self._simpan_meta_field_sheet_aktif("client", client)

    def _terapkan_status_persisten_invoice_aktif(self, status):
        status = str(status or "").strip().upper()
        if not status:
            return
        self.status_invoice_aktif = status
        self._simpan_meta_field_sheet_aktif("status", status)
        if status in {"LUNAS", "BATAL"}:
            self._set_invoice_lunas_locked(True, dibatalkan=status == "BATAL")
        else:
            # Status DB adalah sumber kebenaran. Jika cache UI tertinggal,
            # sheet aktif harus mengikuti status terbaru dari database.
            self._set_invoice_lunas_locked(False, dibatalkan=False)
        self.btn_catat_pembayaran.setEnabled(bool(self.no_invoice_aktif))
        self._refresh_invoice_editor_title(dirty=self._dirty)

    @staticmethod
    def _kelas_pajak_invoice(value):
        """Normalisasi jenis pajak untuk membandingkan sheet dan Resi."""
        nilai = " ".join(str(value or "NONPAJAK").strip().upper().split())
        return "PAJAK" if nilai.startswith(("PAJAK", "PPN")) else "NONPAJAK"

    def _sheet_invoice_tersimpan_aktif(self):
        """Identifikasi sheet aktif yang sudah memiliki Invoice persisten."""
        return bool(
            self._workbook_mode_active
            and self.workbook_id_aktif
            and self._active_workbook_sheet_id
            and self.no_invoice_aktif
            and self.tabel_item_invoice.using_univer
        )

    def _dialog_pilih_tujuan_resi_invoice_aktif(self, info_invoice, list_resi_data):
        """Pilih append ke Invoice aktif atau buat Invoice baru.

        Tombol append hanya aktif bila jenis pajak Resi sesuai dengan sheet.
        Bill To untuk append selalu memakai Bill To persisten Invoice aktif.
        """
        jenis_pajak_resi = {
            self._kelas_pajak_invoice(item.get("jenis_pajak"))
            for item in (list_resi_data or [])
            if isinstance(item, dict)
        }
        pajak_sheet = self._kelas_pajak_invoice(info_invoice.get("jenis_pajak"))
        cocok_pajak = len(jenis_pajak_resi) == 1 and pajak_sheet in jenis_pajak_resi
        pajak_terpilih = next(iter(jenis_pajak_resi), "NONPAJAK")

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle("Pilih Tujuan Resi")
        dialog.setText(
            f"Invoice {info_invoice.get('no_invoice') or self.no_invoice_aktif} "
            f"masih berstatus {info_invoice.get('status') or 'BELUM LUNAS'}.\n\n"
            "Resi yang dipilih ingin dimasukkan ke mana?"
        )
        if cocok_pajak:
            dialog.setInformativeText(
                "Tambah ke sheet ini: Resi akan masuk ke Invoice aktif dengan "
                f"Bill To {info_invoice.get('client') or '-'} dan nomor Invoice tetap.\n"
                "Buat Invoice baru: Resi dibuat pada sheet baru dengan nomor Invoice "
                "yang dialokasikan saat Workbook disimpan."
            )
        else:
            dialog.setInformativeText(
                f"Jenis pajak sheet aktif adalah {pajak_sheet}, sedangkan Resi terpilih "
                f"adalah {pajak_terpilih}. Resi tidak dapat digabung ke sheet aktif. "
                "Silakan buat Invoice baru."
            )

        btn_tambah = dialog.addButton(
            "Tambah ke Sheet Ini", QMessageBox.ButtonRole.AcceptRole
        )
        btn_baru = dialog.addButton(
            "Buat Invoice Baru", QMessageBox.ButtonRole.ActionRole
        )
        btn_batal = dialog.addButton(
            "Batal", QMessageBox.ButtonRole.RejectRole
        )
        btn_tambah.setEnabled(cocok_pajak)
        dialog.setDefaultButton(btn_batal)
        dialog.setEscapeButton(btn_batal)
        dialog.exec()

        clicked = dialog.clickedButton()
        if clicked is btn_tambah and cocok_pajak:
            return "aktif"
        if clicked is btn_baru:
            return "baru"
        return None

    def buat_invoice_dari_manifest(self, data_resi):
        """Buat Invoice dari satu Resi Manifest dan pakai Workbook customer bila dipilih."""
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum membuat Invoice dari Manifest.",
            )
            return False

        data = dict(data_resi or {})
        nomor_resi = str(data.get("no_resi") or "").strip().upper()
        kode_cabang_resi = str(data.get("kode_cabang") or "").strip().upper()
        if not nomor_resi:
            QMessageBox.warning(self, "Resi Tidak Valid", "Nomor Resi tidak tersedia.")
            return False
        if not kode_cabang_resi:
            QMessageBox.warning(
                self, "Cabang Resi Tidak Valid",
                f"Kode cabang untuk Resi {nomor_resi} tidak tersedia. Invoice tidak dibuat.",
            )
            return False

        # Periksa revision sebelum memulai dialog. terima_data_baru juga
        # memeriksanya kembali sebelum data dimasukkan ke sheet.
        expected_revision = data.get("revision")
        if expected_revision not in (None, ""):
            cocok, revision_sekarang = db_service.cek_revision_resi(
                nomor_resi, expected_revision, kode_cabang_resi
            )
            if not cocok:
                QMessageBox.warning(
                    self, "Data Resi Sudah Berubah",
                    f"Resi {nomor_resi} berubah sejak Manifest dimuat "
                    f"(revision {expected_revision} → {revision_sekarang}). "
                    "Perbarui Manifest lalu coba kembali.",
                )
                return False

        # ensure_loaded() dapat selesai sebelum WebEngine/Univer selesai bootstrap.
        # Mulai alur interaktif setelah editor benar-benar siap, bukan gagal prematur.
        QTimer.singleShot(
            0,
            lambda payload=data: self._lanjut_buat_invoice_dari_manifest(payload, 0),
        )
        return True

    def _lanjut_buat_invoice_dari_manifest(self, data_resi, percobaan=0):
        """Tunggu Univer siap, lalu tentukan Bill To dan Workbook tujuan."""
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum membuat Invoice dari Manifest.",
            )
            return

        container = getattr(self, "tabel_item_invoice", None)
        editor_siap = bool(
            container
            and getattr(container, "using_univer", False)
            and getattr(container, "_web_ready", True)
            and getattr(container, "_grid_ready", True)
        )
        if not editor_siap:
            if percobaan < 80:
                QTimer.singleShot(
                    100,
                    lambda payload=dict(data_resi): self._lanjut_buat_invoice_dari_manifest(
                        payload, percobaan + 1
                    ),
                )
                return
            detail = str(getattr(container, "_last_error", "") or "").strip()
            pesan = (
                "Editor Univer belum siap sehingga Resi tidak dimasukkan ke Invoice. "
                "Gunakan tombol 'Coba Muat Ulang Univer' bila tersedia, lalu ulangi dari Manifest."
            )
            if detail:
                pesan += "\n\nDetail: " + detail
            QMessageBox.warning(self, "Univer Belum Siap", pesan)
            return

        data = dict(data_resi or {})
        nomor_resi = str(data.get("no_resi") or "").strip().upper()
        pengirim_default = " ".join(str(data.get("pengirim") or "").strip().upper().split())
        dialog_client = DialogPilihClientBilling(
            [data], self,
            default_client=pengirim_default,
            default_label="PENGIRIM",
        )
        if dialog_client.exec() != QDialog.DialogCode.Accepted:
            return
        nama_customer = dialog_client.get_nama_client()
        if not nama_customer:
            return

        try:
            daftar_workbook = db_service.cari_workbook_invoice_untuk_customer(
                nama_customer
            )
        except Exception as exc:
            QMessageBox.warning(
                self, "Gagal Mencari Workbook Customer",
                f"Data Workbook untuk {nama_customer} belum dapat diperiksa. "
                f"Invoice tidak dibuat.\n\n{exc}",
            )
            return

        tujuan = "baru"
        workbook_id = ""
        if daftar_workbook:
            dialog_workbook = DialogPilihWorkbookCustomer(
                nama_customer, daftar_workbook, self
            )
            if dialog_workbook.exec() != QDialog.DialogCode.Accepted:
                return
            tujuan, workbook_id = dialog_workbook.hasil()
            if tujuan not in {"baru", "sama"}:
                return
        else:
            QMessageBox.information(
                self, "Workbook Baru",
                f"Belum ada Invoice tersimpan dengan nama customer persis '{nama_customer}'. "
                "Invoice ini akan dibuat dalam Workbook baru.",
            )

        jenis_pajak = self._kelas_pajak_invoice(data.get("jenis_pajak"))
        if tujuan == "baru":
            if not self.buat_invoice_baru():
                return
            berhasil = self._isi_sheet_aktif_dari_resi(
                nama_customer, [data], jenis_pajak
            )
            if not berhasil:
                QMessageBox.warning(
                    self, "Gagal Mengisi Invoice",
                    f"Invoice baru belum berhasil diisi dengan Resi {nomor_resi}.",
                )
            return

        if not workbook_id:
            QMessageBox.warning(self, "Workbook Tidak Valid", "Identitas Workbook tujuan kosong.")
            return
        if not self.load_workbook_invoice(workbook_id):
            return

        # Restore Univer berlangsung asinkron. Tunggu sampai Workbook dan sheet
        # aktif pulih sebelum mengambil snapshot dan membuat sheet baru.
        def _tambah_sheet_setelah_restore(percobaan_restore=0):
            container_aktif = self.tabel_item_invoice
            siap = bool(
                str(self.workbook_id_aktif or "").strip() == workbook_id
                and not self._workbook_restore_pending
                and not self._pending_workbook_capture
                and str(self._active_workbook_sheet_id or "").strip()
                and getattr(container_aktif, "using_univer", False)
                and getattr(container_aktif, "_web_ready", True)
                and getattr(container_aktif, "_grid_ready", True)
            )
            if not siap:
                if percobaan_restore >= 80:
                    QMessageBox.warning(
                        self, "Workbook Belum Siap",
                        "Workbook customer sudah dipilih, tetapi Univer belum selesai "
                        "memulihkan sheet. Tidak ada Resi yang dimasukkan. Coba ulangi dari Manifest.",
                    )
                    return
                QTimer.singleShot(
                    100,
                    lambda: _tambah_sheet_setelah_restore(percobaan_restore + 1),
                )
                return

            def _isi_sheet_baru():
                berhasil = self._isi_sheet_aktif_dari_resi(
                    nama_customer, [data], jenis_pajak, pertahankan_template=True
                )
                if not berhasil:
                    QMessageBox.warning(
                        self, "Gagal Mengisi Invoice",
                        f"Sheet baru sudah dibuat, tetapi Resi {nomor_resi} belum berhasil dimasukkan. "
                        "Periksa sheet DRAFT sebelum melanjutkan.",
                    )

            if not self.tambah_invoice_sheet(
                on_added=_isi_sheet_baru,
                nama_client=nama_customer,
            ):
                QMessageBox.warning(
                    self, "Gagal Membuat Sheet Invoice",
                    "Workbook customer berhasil dibuka, tetapi sheet Invoice baru tidak dapat dibuat.",
                )

        QTimer.singleShot(300, _tambah_sheet_setelah_restore)

    def buka_billing_queue(self):
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum menambahkan Resi.",
            )
            return False
        if self._editor_univer_belum_siap("membuka Billing Queue"):
            return False
        # Invoice LUNAS/BATAL tetap tidak dapat diedit. Pada Workbook, Resi
        # baru masih boleh dipilih untuk dibuatkan sheet Invoice baru.
        if self._invoice_lunas_locked and not (
            self._workbook_mode_active and self.tabel_item_invoice.using_univer
        ):
            return False

        try:
            dialog = BillingQueueDialog(self)
        except RuntimeError as exc:
            QMessageBox.critical(
                self, "Cabang Aktif Tidak Valid",
                f"Billing Queue tidak dapat dibuka:\n{exc}",
            )
            return False
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False

        list_resi_data = dialog.selected_data()
        if not list_resi_data:
            return False

        # Satu sheet hanya boleh memuat satu kelas pajak. Validasi dilakukan
        # sebelum meminta admin memilih tujuan agar pilihan yang tidak valid
        # tidak berlanjut ke dialog berikutnya.
        jenis_pajak_dipilih = {
            self._kelas_pajak_invoice(item.get("jenis_pajak"))
            for item in list_resi_data
            if isinstance(item, dict)
        }
        if len(jenis_pajak_dipilih) > 1:
            QMessageBox.warning(
                self,
                "Invoice Tidak Dapat Diproses",
                "Resi yang dipilih mengandung campuran PAJAK dan NONPAJAK.\n\n"
                "Satu Invoice hanya boleh berisi satu jenis pajak. "
                "Silakan pisahkan pilihan Resi terlebih dahulu.",
            )
            return False

        tujuan_sheet = "otomatis"
        info_invoice_aktif = None
        is_invoice_tersimpan_aktif = self._sheet_invoice_tersimpan_aktif()
        if is_invoice_tersimpan_aktif:
            # Status DB adalah sumber kebenaran. Jangan mengandalkan status
            # cache/warna tab saat menentukan apakah sheet boleh menerima Resi.
            try:
                info_invoice_aktif = self._ambil_info_invoice_tersimpan()
            except Exception as exc:
                QMessageBox.warning(
                    self, "Invoice Tidak Dapat Diverifikasi",
                    "Status Invoice aktif belum dapat dipastikan. Ambil Resi dibatalkan "
                    f"agar data tidak masuk ke sheet yang salah.\n\n{exc}",
                )
                return False

            status_db = info_invoice_aktif["status"]
            if status_db in {"LUNAS", "BATAL"}:
                if self._dirty:
                    QMessageBox.warning(
                        self, "Invoice Berubah di Database",
                        f"Invoice {self.no_invoice_aktif} sekarang berstatus {status_db}. "
                        "Ada perubahan lokal yang belum disimpan. Muat ulang Workbook "
                        "sebelum melanjutkan.",
                    )
                    return False
                self._terapkan_status_persisten_invoice_aktif(status_db)
                info_invoice_aktif = None
            elif status_db in {"BELUM LUNAS", "BELUM DITAGIH", "CICILAN", "MACET"}:
                self._terapkan_status_persisten_invoice_aktif(status_db)
                try:
                    self._sinkronkan_bill_to_invoice_tersimpan(
                        info_invoice_aktif["client"]
                    )
                except Exception as exc:
                    QMessageBox.warning(self, "Bill To Tidak Valid", str(exc))
                    return False
                tujuan_sheet = self._dialog_pilih_tujuan_resi_invoice_aktif(
                    info_invoice_aktif, list_resi_data
                ) or ""
                if not tujuan_sheet:
                    return False
            else:
                QMessageBox.warning(
                    self, "Status Invoice Tidak Dikenal",
                    f"Status Invoice {self.no_invoice_aktif} adalah "
                    f"'{status_db or 'KOSONG'}'. Muat ulang Workbook sebelum melanjutkan.",
                )
                return False

        if tujuan_sheet == "aktif":
            # Bill To pada invoice tersimpan tidak boleh dipilih ulang. Gunakan
            # nilai header DB dan lewati DialogPilihClientBilling.
            return self.terima_data_baru(
                info_invoice_aktif["client"],
                list_resi_data,
                tujuan_sheet="aktif",
            )

        client_default = ""
        default_label = "WORKBOOK"
        if self._workbook_mode_active and self._active_workbook_sheet_id:
            client_default = str(
                self._workbook_client_default or self.txt_client.text() or ""
            ).strip().upper()
        # Jika admin memilih Invoice baru dari sheet tersimpan, pilihan Bill To
        # kembali tersedia. Default mengikuti Workbook, dengan fallback Bill To
        # sheet lama agar admin tidak perlu menginput ulang jika memang sama.
        if tujuan_sheet == "baru" and info_invoice_aktif:
            client_default = str(
                self._workbook_client_default or info_invoice_aktif.get("client") or ""
            ).strip().upper()

        dialog_client = DialogPilihClientBilling(
            list_resi_data,
            self,
            default_client=client_default,
            default_label=default_label,
        )
        if dialog_client.exec() != QDialog.DialogCode.Accepted:
            return False

        return self.terima_data_baru(
            dialog_client.get_nama_client(),
            list_resi_data,
            tujuan_sheet=("baru" if tujuan_sheet == "baru" else "otomatis"),
        )

    @staticmethod
    def _kota_tujuan_invoice(value):
        """Ambil nama kota dari format tujuan Resi, tanpa nama provinsi."""
        tujuan = " ".join(str(value or "").strip().upper().split())
        if not tujuan:
            return ""

        # Data Resi Kargo saat ini menyimpan tujuan sebagai "PROVINSI - KOTA".
        # Toleransi juga format "KOTA, PROVINSI" dari data historis.
        if " - " in tujuan:
            tujuan = tujuan.rsplit(" - ", 1)[-1]
        elif "," in tujuan:
            tujuan = tujuan.split(",", 1)[0]
        return tujuan.strip()

    @staticmethod
    def _rows_invoice_dari_resi(nomor_awal, data):
        """Satu baris Invoice per rincian Resi multi-baris.

        Nomor Resi/tujuan dan nominal ongkir default hanya di baris pertama;
        admin boleh menulis ongkir per item pada baris rincian berikutnya dan
        yang tersimpan ke data_resi adalah jumlah akhirnya. Setiap baris
        membawa source metadata dengan detail_urutan agar guard duplikat
        membedakan rincian yang berbeda dari Resi yang sama.
        """
        rincian = data.get("rincian") if isinstance(data, dict) else None
        if not isinstance(rincian, list) or not rincian:
            return [TabInvoice._row_invoice_dari_resi(nomor_awal, data)]
        rows = []
        for index, detail in enumerate(rincian):
            if not isinstance(detail, dict):
                continue
            row = TabInvoice._row_invoice_dari_resi(nomor_awal + index, data)
            koli = _format_nilai_desimal_invoice(detail.get("koli"))
            row["description"] = str(
                detail.get("nama_barang") or ""
            ).strip().upper()
            row["package"] = koli
            row["quantity"] = koli
            row["weight"] = _format_nilai_desimal_invoice(detail.get("berat"))
            row["volume"] = _format_nilai_desimal_invoice(detail.get("cbm"))
            if index > 0:
                row["resi"] = ""
                row["destination"] = ""
                row["amount"] = ""
            source = dict(row.get("__source_resi__") or {})
            source["detail_urutan"] = detail.get("urutan")
            source["id_detail"] = detail.get("id_detail")
            row["__source_resi__"] = source
            rows.append(row)
        return rows or [TabInvoice._row_invoice_dari_resi(nomor_awal, data)]

    @staticmethod
    def _row_invoice_dari_resi(nomor, data):
        subtotal = _subtotal_resi_untuk_invoice(data)
        koli = _format_nilai_desimal_invoice(data.get("koli"))
        berat = _format_nilai_desimal_invoice(data.get("berat"))
        kubik = _format_nilai_desimal_invoice(data.get("kubik"))
        return {
            "no": str(nomor),
            "resi": str(data.get("no_resi", "")).strip().upper(),
            "destination": TabInvoice._kota_tujuan_invoice(data.get("tujuan", "")),
            "description": str(data.get("nama_barang", "")).strip().upper(),
            "package": koli,
            "quantity": koli,
            "weight": berat,
            "volume": kubik,
            # Nominal yang sudah tercatat dibawa ke Invoice; bila kosong, input dilakukan di Invoice.
            "amount": "" if subtotal is None else str(subtotal),
            "__source_resi__": {
                "no_resi": str(data.get("no_resi") or "").strip().upper(),
                "kode_cabang": str(data.get("kode_cabang") or "").strip().upper() or None,
                "revision": data.get("revision"),
            },
        }

    @staticmethod
    def _kunci_resi_invoice(value):
        """Normalisasi nomor Resi agar suffix pajak tidak menggandakan identitas."""
        nomor = str(value or "").strip().upper()
        if not nomor:
            return ""
        return str(
            db_service.sesuaikan_nomor_resi_dengan_pajak(nomor, "NONPAJAK") or nomor
        ).strip().upper()

    def _baris_invoice_kosong(self, row):
        """Periksa satu baris tanpa menghitung kolom NO otomatis sebagai data."""
        tabel = self.tabel_item_invoice
        if tabel.row_source_metadata(row):
            return False
        hidden = tabel.row_template_values(row)
        if any(str(value or "").strip() for key, value in hidden.items() if key != "__formula_cells__"):
            return False
        formulas = hidden.get("__formula_cells__")
        if isinstance(formulas, dict) and any(str(value or "").strip() for value in formulas.values()):
            return False
        for index, column in enumerate(self.active_columns):
            if str(column.get("key") or "").strip().lower() == "no":
                continue
            item = tabel.item(row, index)
            if item is not None and item.text().strip():
                return False
        return True

    def _sesuaikan_row_resi_untuk_template_aktif(self, row_data):
        """Petakan field Resi ke alias kolom template aktif tanpa membuang metadata."""
        row_data = dict(row_data or {})
        active_keys = {
            str(column.get("key") or "").strip()
            for column in self.active_columns
        }
        alias_groups = (
            (("resi", "no_resi", "nomor_resi"), "resi"),
            (("description", "nama_barang", "barang"), "description"),
            (("destination", "tujuan", "kota_tujuan"), "destination"),
            (("quantity", "package", "koli"), "quantity"),
            (("weight", "berat"), "weight"),
            (("volume", "kubik", "cbm"), "volume"),
        )
        for aliases, source_key in alias_groups:
            target_key = next((key for key in aliases if key in active_keys), None)
            if not target_key or target_key == source_key:
                continue
            value = row_data.get(source_key, "")
            if source_key == "quantity" and not value:
                value = row_data.get("package", "")
            for key in aliases:
                if key != target_key:
                    row_data.pop(key, None)
            row_data[target_key] = value

        amount_key = str(self.active_template.get("amount_key") or "amount").strip()
        if amount_key and amount_key != "amount":
            row_data[amount_key] = row_data.pop("amount", "")
        return row_data

    def _tambahkan_resi_ke_invoice_tersimpan(self, data_resi, client_tersimpan=None):
        """Append Resi ke invoice aktif yang sudah tersimpan dan belum lunas."""
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum menambahkan Resi.",
            )
            return False
        if not self._invoice_aktif_bisa_ditambah_resi():
            QMessageBox.warning(
                self, "Invoice Tidak Dapat Diedit",
                "Hanya sheet Invoice tersimpan berstatus BELUM LUNAS, CICILAN, "
                "atau MACET yang dapat menerima tambahan Resi.",
            )
            return False
        if client_tersimpan:
            try:
                self._sinkronkan_bill_to_invoice_tersimpan(client_tersimpan)
            except Exception as exc:
                QMessageBox.warning(self, "Bill To Tidak Valid", str(exc))
                return False

        # Jangan menambah data di atas snapshot yang sumber Resi lamanya sudah
        # berubah. Pengguna perlu membuka kembali/menyelesaikan sumber lama dulu.
        try:
            sumber_berubah = self._source_resi_yang_berubah()
        except Exception as exc:
            QMessageBox.warning(
                self, "Validasi Resi Gagal",
                f"Status Resi pada invoice aktif belum dapat diverifikasi:\n{exc}",
            )
            return False
        if sumber_berubah:
            self._peringatkan_source_resi_berubah()
            return False

        tabel = self.tabel_item_invoice
        existing_keys = set()
        resi_column = self._column_index_by_key("resi")
        for row in range(tabel.rowCount()):
            source = tabel.row_source_metadata(row) or {}
            hidden = tabel.row_template_values(row) or {}
            item = tabel.item(row, resi_column) if resi_column >= 0 else None
            nomor = (
                source.get("no_resi")
                or hidden.get("resi")
                or hidden.get("no_resi")
                or (item.text() if item is not None else "")
            )
            key = self._kunci_resi_invoice(nomor)
            if key:
                existing_keys.add(key)

        rows_baru = []
        nomor_duplikat = []
        seen_new = set()
        first_row_number = tabel.rowCount() + 1
        for data in data_resi:
            nomor = str(data.get("no_resi") or "").strip().upper()
            key = self._kunci_resi_invoice(nomor)
            if not nomor or not key:
                QMessageBox.warning(
                    self, "Nomor Resi Tidak Valid",
                    "Ada data pilihan tanpa nomor Resi. Tidak ada perubahan yang dimasukkan.",
                )
                return False
            if key in existing_keys or key in seen_new:
                nomor_duplikat.append(nomor)
                continue
            seen_new.add(key)
            rows_baru.append(data)

        if not rows_baru:
            pesan = "Semua Resi yang dipilih sudah tercantum pada invoice aktif."
            if nomor_duplikat:
                pesan += "\n\n" + "\n".join(f"• {nomor}" for nomor in nomor_duplikat[:12])
            QMessageBox.information(self, "Tidak Ada Resi Baru", pesan)
            return False

        active_meta = dict(
            self._workbook_sheet_meta.get(self._active_workbook_sheet_id) or {}
        )
        paid_total = max(0, int(active_meta.get("paid_total") or 0))
        try:
            pembayaran = db_service.ambil_pembayaran_invoice(self.no_invoice_aktif) or []
            paid_total_db = sum(max(0, int(row[2] or 0)) for row in pembayaran if len(row) > 2)
            paid_total = max(paid_total, paid_total_db)
        except Exception as exc:
            QMessageBox.warning(
                self, "Pembayaran Belum Dapat Diverifikasi",
                "Aplikasi tidak dapat memeriksa pembayaran terakhir invoice ini. "
                "Tambahan Resi dibatalkan agar saldo pembayaran tidak salah.\n\n"
                f"Detail: {exc}",
            )
            return False

        if paid_total > 0:
            jawaban = QMessageBox.question(
                self,
                "Invoice Sudah Menerima Pembayaran",
                f"Invoice {self.no_invoice_aktif} sudah menerima pembayaran "
                f"Rp {format_ke_rupiah(paid_total)}.\n\n"
                f"{len(rows_baru)} Resi baru akan ditambahkan ke invoice yang sama. "
                "Total dan sisa tagihan akan dihitung ulang dari rincian terbaru. "
                "Jika subtotal Resi belum tersedia, nominalnya dapat diisi di sheet sebelum disimpan. "
                "Riwayat pembayaran yang sudah tercatat tidak diubah.\n\n"
                "Lanjutkan menambahkan Resi?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if jawaban != QMessageBox.StandardButton.Yes:
                return False

        # Bentuk semua row terlebih dahulu agar kegagalan normalisasi tidak
        # meninggalkan sebagian Resi sudah masuk ke sheet.
        rows_payload = []
        nomor_baris = first_row_number
        for data in rows_baru:
            for row_data in self._rows_invoice_dari_resi(nomor_baris, data):
                rows_payload.append(
                    self._sesuaikan_row_resi_untuk_template_aktif(row_data)
                )
                nomor_baris += 1
        rows_backup = self._capture_rows_by_key()
        self._sedang_memuat_item = True
        updates_sebelumnya = tabel.updatesEnabled()
        try:
            tabel.setUpdatesEnabled(False)
            with blokir_signal_sementara(tabel):
                # Workbook tersimpan tidak seharusnya punya placeholder kosong,
                # tetapi reuse satu baris ekor kosong bila ada agar tidak muncul
                # jarak kosong di antara transaksi.
                if tabel.rowCount() and self._baris_invoice_kosong(tabel.rowCount() - 1):
                    tabel.removeRow(tabel.rowCount() - 1)
                for row_data in rows_payload:
                    self._tambahkan_row_invoice(row_data, renumber=False)
                if tabel.rowCount() == 0:
                    tabel.insertRow(0)
                tabel.renumber_rows()
        except Exception as exc:
            # Rollback mirror Qt apabila penyusunan row gagal. Refresh setelah
            # ini akan mengembalikan tampilan Univer ke data sebelum append.
            try:
                with blokir_signal_sementara(tabel):
                    tabel.setRowCount(0)
                    for row_data in rows_backup:
                        self._tambahkan_row_invoice(row_data, renumber=False)
                    if tabel.rowCount() == 0:
                        tabel.insertRow(0)
                    tabel.renumber_rows()
            except Exception as rollback_exc:
                logger.exception("[INVOICE] Rollback append Resi gagal.")
            QMessageBox.critical(
                self, "Gagal Menambahkan Resi",
                f"Data Resi tidak berhasil ditambahkan ke invoice aktif:\n{exc}",
            )
            return False
        finally:
            tabel.setUpdatesEnabled(updates_sebelumnya)
            self._sedang_memuat_item = False

        self._source_resi = self._source_resi_dari_tabel()
        self._invoice_dari_resi = bool(self._source_resi)
        if self._invoice_dari_resi:
            self.cmb_pajak.setEnabled(False)
        self.hitung_ulang_total_tagihan()

        # Pertahankan nomor invoice, status, Bill To, tanggal, snapshot rekening,
        # dan pembayaran. Hanya metadata sumber dan total aktif yang berubah.
        active_meta.update({
            "no_invoice": str(self.no_invoice_aktif or ""),
            "status": str(self.status_invoice_aktif or "BELUM LUNAS").upper(),
            "source_resi": self._source_resi,
            "paid_total": paid_total,
            "total_akhir": int(self.total_invoice_aktif or 0),
        })
        self._workbook_sheet_meta[self._active_workbook_sheet_id] = active_meta
        self._mark_dirty()
        # Pembayaran baru harus menunggu snapshot invoice terbaru tersimpan.
        self.btn_catat_pembayaran.setEnabled(bool(self.no_invoice_aktif))

        pesan = (
            f"{len(rows_baru)} Resi berhasil ditambahkan ke Invoice "
            f"{self.no_invoice_aktif}.\n\n"
            "Nomor Invoice, Bill To, tanggal, status, dan pembayaran lama tetap "
            "dipertahankan. Tekan Simpan untuk memperbarui total dan rincian invoice."
        )
        if nomor_duplikat:
            pesan += "\n\nResi duplikat dilewati:\n" + "\n".join(
                f"• {nomor}" for nomor in nomor_duplikat[:12]
            )
            if len(nomor_duplikat) > 12:
                pesan += f"\n… dan {len(nomor_duplikat) - 12} lainnya."
        QMessageBox.information(self, "Resi Ditambahkan ke Invoice", pesan)
        return True

    def _ubah_default_client_workbook(self, nama_client_baru):
        """Ubah default Bill To untuk invoice berikutnya tanpa menyentuh invoice lama."""
        client_baru = " ".join(str(nama_client_baru or "").strip().upper().split())
        if not client_baru or not self._workbook_mode_active:
            return False
        if client_baru == str(self._workbook_client_default or "").strip().upper():
            return True

        # Jangan ubah txt_client atau metadata sheet aktif di sini. Field/form
        # tersebut milik invoice aktif; menggantinya dapat mengubah client
        # Invoice lama ketika snapshot Workbook berikutnya disimpan.
        self._workbook_client_default = client_baru
        self._workbook_edit_revision += 1
        self._workbook_dirty = True
        if not self._sedang_menyimpan_invoice and not self._pending_workbook_rename:
            self.btn_simpan_db.setEnabled(True)
        self._refresh_invoice_editor_title(dirty=self._dirty)
        return True

    def terima_data_baru(self, nama_client, list_resi_data, tujuan_sheet="otomatis"):
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum menambahkan Resi.",
            )
            return False
        if self._editor_univer_belum_siap("memasukkan data Resi"):
            return False
        tujuan_sheet = str(tujuan_sheet or "otomatis").strip().lower()
        if tujuan_sheet not in {"otomatis", "aktif", "baru"}:
            QMessageBox.warning(
                self, "Tujuan Invoice Tidak Valid",
                "Pilihan tujuan Resi tidak dikenali. Silakan ulangi proses Ambil Resi.",
            )
            return False
        if self._invoice_lunas_locked and not (
            self._workbook_mode_active and self.tabel_item_invoice.using_univer
        ):
            return False
        data_resi = [
            dict(item) for item in (list_resi_data or []) if isinstance(item, dict)
        ]
        if not data_resi:
            QMessageBox.warning(
                self,
                "Data Resi Tidak Valid",
                "Tidak ada data Resi yang dapat dimasukkan ke Invoice.",
            )
            return False

        for item in data_resi:
            nomor = str(item.get("no_resi") or "").strip().upper()
            kode_cabang_resi = str(item.get("kode_cabang") or "").strip().upper()
            if not nomor or not kode_cabang_resi:
                QMessageBox.warning(
                    self, "Identitas Resi Tidak Lengkap",
                    "Setiap Resi harus memiliki nomor Resi dan kode cabang yang valid. "
                    "Tidak ada data yang dimasukkan ke Invoice.",
                )
                return False

        jenis_pajak = {
            self._kelas_pajak_invoice(item.get("jenis_pajak"))
            for item in data_resi
        }
        if len(jenis_pajak) > 1:
            QMessageBox.warning(
                self,
                "Invoice Tidak Dapat Diproses",
                "Resi yang dipilih mengandung campuran PAJAK dan NONPAJAK.\n\n"
                "Satu Invoice hanya boleh berisi satu jenis pajak.\n"
                "Silakan pilih Resi dengan jenis pajak yang sama.",
            )
            return False

        jenis_pajak_sumber = next(iter(jenis_pajak), "NONPAJAK")

        for item in data_resi:
            no_resi = str(item.get("no_resi") or "").strip().upper()
            expected_revision = item.get("revision")
            if not no_resi or expected_revision in (None, ""):
                continue
            ok_revision, revision_sekarang = db_service.cek_revision_resi(
                no_resi,
                expected_revision,
                str(item.get("kode_cabang") or "").strip().upper(),
            )
            if not ok_revision:
                tampil_revision = (
                    "tidak ditemukan"
                    if revision_sekarang is None
                    else str(revision_sekarang)
                )
                QMessageBox.warning(
                    self,
                    "Data Resi Sudah Berubah",
                    f"Resi {no_resi} sudah berubah sejak dipilih.\n\n"
                    f"Revision saat dipilih: {expected_revision}\n"
                    f"Revision saat ini: {tampil_revision}\n\n"
                    "Invoice tidak dapat diproses dari data lama. Silakan refresh data Resi "
                    "lalu pilih kembali.",
                )
                return False

        nama_client_bersih = " ".join(str(nama_client or "").strip().upper().split())
        in_workbook = bool(
            self._workbook_mode_active
            and self._active_workbook_sheet_id
            and self.tabel_item_invoice.using_univer
        )
        if tujuan_sheet == "aktif":
            # Re-query immediately before mutation: status bisa berubah di
            # komputer lain setelah admin memilih "Tambah ke Sheet Ini".
            if not self._sheet_invoice_tersimpan_aktif():
                QMessageBox.warning(
                    self, "Sheet Invoice Tidak Lagi Aktif",
                    "Sheet Invoice tersimpan yang dipilih tidak lagi menjadi sheet aktif. "
                    "Tidak ada Resi yang dimasukkan. Silakan ulangi Ambil Resi.",
                )
                return False
            try:
                info_invoice = self._ambil_info_invoice_tersimpan()
            except Exception as exc:
                QMessageBox.warning(
                    self, "Invoice Tidak Dapat Diverifikasi",
                    f"Invoice aktif tidak dapat diperiksa ulang. Resi tidak ditambahkan.\n\n{exc}",
                )
                return False

            status_db = info_invoice["status"]
            if status_db not in {"BELUM LUNAS", "BELUM DITAGIH", "CICILAN", "MACET"}:
                self._terapkan_status_persisten_invoice_aktif(status_db)
                QMessageBox.warning(
                    self, "Invoice Tidak Dapat Diedit",
                    f"Invoice {self.no_invoice_aktif} sekarang berstatus {status_db or 'TIDAK DIKENAL'}. "
                    "Resi tidak ditambahkan. Pilih kembali Ambil Resi untuk membuat Invoice baru.",
                )
                return False

            client_tersimpan = info_invoice["client"]
            if nama_client_bersih != client_tersimpan:
                QMessageBox.warning(
                    self, "Bill To Tidak Sesuai",
                    "Bill To Invoice tersimpan tidak dapat diubah. "
                    f"Sheet ini menggunakan {client_tersimpan}; Resi tidak ditambahkan.",
                )
                return False
            pajak_tersimpan = self._kelas_pajak_invoice(info_invoice.get("jenis_pajak"))
            if jenis_pajak_sumber != pajak_tersimpan:
                QMessageBox.warning(
                    self, "Jenis Pajak Berbeda",
                    f"Invoice aktif menggunakan {pajak_tersimpan}, sedangkan Resi terpilih "
                    f"menggunakan {jenis_pajak_sumber}. Resi tidak dapat ditambahkan ke sheet ini. "
                    "Pilih Buat Invoice Baru.",
                )
                return False

            self._terapkan_status_persisten_invoice_aktif(status_db)
            return self._tambahkan_resi_ke_invoice_tersimpan(
                data_resi, client_tersimpan=client_tersimpan
            )

        if in_workbook:
            # Bila sheet aktif adalah invoice tersimpan yang masih terbuka
            # untuk edit, dan Bill To + jenis pajak tetap sama, Resi baru masuk
            # ke invoice yang sama (nomor invoice tidak diganti).
            if tujuan_sheet == "otomatis" and self._invoice_aktif_bisa_ditambah_resi():
                try:
                    info_invoice = self._ambil_info_invoice_tersimpan()
                except Exception as exc:
                    QMessageBox.warning(
                        self, "Invoice Tidak Dapat Diverifikasi",
                        f"Invoice aktif belum dapat diverifikasi. Resi tidak ditambahkan.\n\n{exc}",
                    )
                    return False

                status_db = info_invoice["status"]
                if status_db in {"LUNAS", "BATAL"}:
                    if self._dirty:
                        QMessageBox.warning(
                            self, "Invoice Berubah di Database",
                            f"Invoice {self.no_invoice_aktif} sekarang berstatus {status_db}. "
                            "Perubahan lokal belum disimpan. Muat ulang Workbook sebelum melanjutkan.",
                        )
                        return False
                    self._terapkan_status_persisten_invoice_aktif(status_db)
                elif status_db in {"BELUM LUNAS", "BELUM DITAGIH", "CICILAN", "MACET"}:
                    self.status_invoice_aktif = status_db
                    client_sheet_aktif = info_invoice["client"]
                    tax_sheet_aktif = (
                        "PAJAK"
                        if str(self.cmb_pajak.currentText() or "").strip().upper().startswith(("PPN", "PAJAK"))
                        else "NONPAJAK"
                    )
                    if (
                        nama_client_bersih == client_sheet_aktif
                        and jenis_pajak_sumber == tax_sheet_aktif
                    ):
                        return self._tambahkan_resi_ke_invoice_tersimpan(
                            data_resi, client_tersimpan=client_sheet_aktif
                        )
                else:
                    QMessageBox.warning(
                        self, "Status Invoice Tidak Dikenal",
                        f"Status Invoice {self.no_invoice_aktif} adalah '{status_db or 'KOSONG'}'. "
                        "Muat ulang Workbook sebelum menambahkan Resi.",
                    )
                    return False

            client_workbook = " ".join(
                str(
                    self._workbook_client_default or self.txt_client.text() or ""
                ).strip().upper().split()
            )
            client_sheet_aktif = " ".join(
                str(self.txt_client.text() or "").strip().upper().split()
            )
            # Jangan meminta perubahan default Workbook bila Resi untuk sheet
            # baru tetap memakai Bill To sheet aktif, misalnya hanya karena
            # jenis pajaknya berbeda dari invoice lama.
            if (
                client_workbook
                and client_workbook != nama_client_bersih
                and nama_client_bersih != client_sheet_aktif
            ):
                jawaban = QMessageBox.warning(
                    self,
                    "Nama Tertagih Berbeda",
                    "Nama tertagih yang dipilih berbeda dari default Workbook.\n\n"
                    f"Default Workbook: {client_workbook}\n"
                    f"Nama untuk invoice baru ini: {nama_client_bersih}\n\n"
                    "Ya: jadikan nama baru sebagai default untuk invoice berikutnya.\n"
                    "Tidak: gunakan nama baru hanya untuk invoice ini; default Workbook tetap.\n"
                    "Batal: batalkan proses Ambil Resi.\n\n"
                    "Invoice yang sudah tersimpan tidak akan berubah.",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.No,
                )
                if jawaban == QMessageBox.StandardButton.Cancel:
                    return False
                if jawaban == QMessageBox.StandardButton.Yes:
                    if not self._ubah_default_client_workbook(nama_client_bersih):
                        return False

            # Kolom "no" diisi otomatis oleh model/Univer sebagai nomor urut
            # (mis. baris kosong pertama berisi angka 1). Nilai ini bukan data
            # transaksi dan tidak boleh membuat draft kosong dianggap terisi.
            kolom_data_transaksi = [
                index
                for index, column in enumerate(self.active_columns)
                if str(column.get("key") or "").strip().lower() != "no"
            ]
            has_visible_data = any(
                (
                    (item := self.tabel_item_invoice.item(row, column)) is not None
                    and bool(item.text().strip())
                )
                for row in range(self.tabel_item_invoice.rowCount())
                for column in kolom_data_transaksi
            )
            needs_new_sheet = bool(
                tujuan_sheet == "baru"
                or self.no_invoice_aktif
                or has_visible_data
                or self._invoice_lunas_locked
            )
            if needs_new_sheet:
                # Do not replace a previous invoice sheet. Capture the complete
                # workbook, insert a new draft, then populate that new sheet.
                def _populate_new_sheet():
                    self._isi_sheet_aktif_dari_resi(
                        nama_client_bersih, data_resi, jenis_pajak_sumber
                    )

                if not self.tambah_invoice_sheet(
                    on_added=_populate_new_sheet,
                    nama_client=nama_client_bersih,
                ):
                    return False
                return True
            return self._isi_sheet_aktif_dari_resi(
                nama_client_bersih, data_resi, jenis_pajak_sumber
            )

        if not self.buat_invoice_baru():
            return False
        return self._isi_sheet_aktif_dari_resi(
            nama_client_bersih, data_resi, jenis_pajak_sumber
        )

    def _isi_sheet_aktif_dari_resi(
        self, nama_client, data_resi, jenis_pajak_sumber, *, pertahankan_template=False
    ):
        """Isi sheet aktif dari Resi; template sheet tujuan dapat dipertahankan."""
        self.no_invoice_aktif = None
        self.txt_no_invoice.clear()
        self.status_invoice_aktif = "DRAFT"
        self._dirty = False
        self._source_resi = [
            {
                "no_resi": str(item.get("no_resi") or "").strip().upper(),
                "kode_cabang": str(item.get("kode_cabang") or "").strip().upper() or None,
                "revision": item.get("revision"),
            }
            for item in data_resi
            if str(item.get("no_resi") or "").strip()
        ]
        self._loading_invoice = True
        try:
            self._invoice_dari_resi = True
            self.txt_client.setText(str(nama_client or "").strip().upper())
            if not pertahankan_template:
                self.cmb_tipe_invoice.setCurrentText("Standar")
                self.current_template_override = None
                self.apply_template(preserve_rows=False)
            # Jalur Workbook customer yang sudah ada memakai template yang
            # diwariskan oleh sheet baru dari sheet sumber. Jangan reset ke Standar.
            self._sedang_memuat_item = True

            updates_sebelumnya = self.tabel_item_invoice.updatesEnabled()
            self.tabel_item_invoice.setUpdatesEnabled(False)
            with blokir_signal_sementara(self.tabel_item_invoice):
                self.tabel_item_invoice.setRowCount(0)
                nomor = 1
                for data in data_resi:
                    for row_data in self._rows_invoice_dari_resi(nomor, data):
                        self._tambahkan_row_invoice(row_data)
                        nomor += 1
                self._pastikan_baris_invoice()
        finally:
            self.tabel_item_invoice.setUpdatesEnabled(updates_sebelumnya)
            self._sedang_memuat_item = False
            self._loading_invoice = False

        self._source_resi = self._source_resi_dari_tabel()
        self.cmb_pajak.setCurrentText(
            "PPN 1,1%" if jenis_pajak_sumber == "PAJAK" else "NONPAJAK"
        )
        self.cmb_pajak.setEnabled(False)
        self._set_rekening_otomatis(tandai_perubahan=False)
        self.hitung_ulang_total_tagihan()
        self._mark_dirty()
        return True

    def _generate_no_invoice(self):
        """Jadwalkan preview nomor Invoice; bukan reservasi atau nomor resmi."""
        self._jadwalkan_preview_no_invoice()
        return ""

    def _jadwalkan_preview_no_invoice(self):
        self._preview_no_invoice_generation += 1
        if self._timer_preview_no_invoice.isActive():
            self._timer_preview_no_invoice.stop()
        if (
            self.no_invoice_aktif
            or self._invoice_lunas_locked
            or self._sedang_menyimpan_invoice
        ):
            return
        self._timer_preview_no_invoice.start()

    def _batalkan_preview_no_invoice(self):
        self._preview_no_invoice_generation += 1
        if self._timer_preview_no_invoice.isActive():
            self._timer_preview_no_invoice.stop()

    def _request_preview_no_invoice(self):
        if (
            self.no_invoice_aktif
            or self._invoice_lunas_locked
            or self._sedang_menyimpan_invoice
        ):
            return
        generation = self._preview_no_invoice_generation
        tanggal = self.date_invoice.date().toString("yyyy-MM-dd")
        worker = NumberPreviewWorker(
            generation,
            "INVOICE",
            numbering_service.CENTRAL_INVOICE_BRANCH,
            tanggal=tanggal,
        )
        worker.result_ready.connect(self._terima_preview_no_invoice)
        worker.error_occurred.connect(self._gagal_preview_no_invoice)
        worker.start()

    def _terima_preview_no_invoice(self, generation, nomor):
        if (
            generation != self._preview_no_invoice_generation
            or self.no_invoice_aktif
            or self._sedang_menyimpan_invoice
        ):
            return
        nomor = str(nomor or "").strip().upper()
        if not nomor:
            return
        with QSignalBlocker(self.txt_no_invoice):
            self.txt_no_invoice.setText(nomor)

    def _gagal_preview_no_invoice(self, generation, pesan):
        if (
            generation != self._preview_no_invoice_generation
            or self.no_invoice_aktif
            or self._sedang_menyimpan_invoice
        ):
            return
        with QSignalBlocker(self.txt_no_invoice):
            self.txt_no_invoice.setText("")

    def _prefix_no_invoice_otomatis(self):
        # Kompatibilitas modul lama; bukan sumber aturan nomor.
        return "INV-MKT-SUB"

    def _source_resi_dari_tabel(self):
        """Ambil identitas Resi yang benar-benar masih terwakili oleh baris tabel."""
        hasil = []
        seen = set()
        tabel = self.tabel_item_invoice
        resi_column = self._column_index_by_key("resi")
        for row in range(tabel.rowCount()):
            metadata = tabel.row_source_metadata(row)
            if metadata:
                nomor = str(metadata.get("no_resi") or "").strip().upper()
                cabang = str(metadata.get("kode_cabang") or "").strip().upper() or None
                revision = metadata.get("revision")
            else:
                resi_item = tabel.item(row, resi_column) if resi_column >= 0 else None
                nomor = str(resi_item.text() if resi_item else "").strip().upper()
                cabang = None
                revision = None

            if not nomor:
                continue
            key = (nomor, cabang)
            if key in seen:
                continue
            seen.add(key)
            hasil.append({
                "no_resi": nomor,
                "kode_cabang": cabang,
                "revision": revision,
            })
        return hasil

    def _metadata_dict(self):
        metadata = {
            "ship_to": self.txt_ship_to.text().strip().upper(),
            "payment_info": str(self._payment_info_snapshot or "").strip().upper(),
        }
        if self.current_template_override:
            metadata["template_config"] = self.current_template_override
        get_snapshot = getattr(self.tabel_item_invoice, "get_univer_snapshot", None)
        if callable(get_snapshot):
            snapshot = get_snapshot()
            if isinstance(snapshot, dict):
                metadata["univer_snapshot"] = snapshot
        source_resi = self._source_resi_dari_tabel()
        if source_resi:
            metadata["source_resi"] = source_resi
        return metadata

    def ambil_data_item_invoice(self):
        items = []
        amount_key = self.active_template.get("amount_key", "amount")
        amount_column = self._column_index_by_key(amount_key)

        for row in range(self.tabel_item_invoice.rowCount()):
            row_data = {}
            for column_index, column in enumerate(self.active_columns):
                item = self.tabel_item_invoice.item(row, column_index)
                value = item.text().strip() if item else ""
                if column.get("type", "text") == "text":
                    value = value.upper()
                row_data[column["key"]] = value

            hidden_values = self.tabel_item_invoice.row_template_values(row)
            if not any(row_data.values()) and not any(hidden_values.values()):
                continue
            if hidden_values:
                row_data["__template_values__"] = hidden_values

            amount_item = self.tabel_item_invoice.item(
                row,
                amount_column,
            ) if amount_column >= 0 else None

            nominal = int(_parse_invoice_number(amount_item.text() if amount_item else "", "currency"))
            items.append(
                {
                    "nomor_urut": row + 1,
                    "data_kolom": json.dumps(row_data, ensure_ascii=False),
                    "nominal": nominal,
                }
            )
        return items

    def _siapkan_header_simpan_invoice(self, client, items):
        manual_number = self.txt_no_invoice.text().strip().upper()
        is_new = self.no_invoice_aktif is None
        no_invoice = "" if is_new else (self.no_invoice_aktif or manual_number)
        if not is_new and not no_invoice:
            raise ValueError("Nomor invoice tidak berhasil dibuat.")
        auto_prefix = ""

        return no_invoice, {
            "no_invoice": no_invoice,
            "auto_invoice_prefix": auto_prefix,
            "tanggal": self.date_invoice.date().toString("yyyy-MM-dd"),
            "client": client,
            "tipe_invoice": self.cmb_tipe_invoice.currentText(),
            "jenis_pajak": self.cmb_pajak.currentText(),
            "subtotal": sum(item["nominal"] for item in items),
            "total_akhir": self.total_invoice_aktif,
            "status": self.status_invoice_aktif,
            "metadata_json": json.dumps(self._metadata_dict(), ensure_ascii=False),
            "source_resi": self._source_resi_dari_tabel(),
            "template_version": int(self.active_template.get("version", 1)),
        }

    def _tampilkan_gagal_simpan_invoice(self, pesan):
        pesan_teks = str(pesan or "Invoice gagal disimpan.")
        if "sudah digunakan" in pesan_teks.lower():
            QMessageBox.warning(
                self,
                "Nomor Invoice Sudah Ada",
                "Nomor invoice tersebut sudah tersimpan. Buka dari histori untuk mengeditnya.",
            )
        else:
            QMessageBox.warning(self, "Peringatan", pesan_teks)

    def _tandai_invoice_tersimpan(self, no_invoice):
        self._batalkan_preview_no_invoice()
        self.no_invoice_aktif = no_invoice
        with QSignalBlocker(self.txt_no_invoice):
            self.txt_no_invoice.setText(str(no_invoice))
        self._dirty = False
        if self._active_workbook_sheet_id:
            self._dirty_workbook_sheet_ids.discard(str(self._active_workbook_sheet_id))
        self.btn_simpan_db.setEnabled(False)
        self._update_print_menu_state()
        self._refresh_invoice_editor_title(dirty=False)
        self.load_histori_invoice()
        QMessageBox.information(
            self,
            "Sukses",
            f"Invoice {no_invoice} berhasil disimpan.",
        )

    def _siapkan_simpan_invoice(self):
        if not self._validasi_data_invoice(untuk_simpan=True):
            return None
        client = self.txt_client.text().strip().upper()
        items = self.ambil_data_item_invoice()
        if not items:
            QMessageBox.warning(
                self,
                "Peringatan",
                "Belum ada item tagihan yang akan disimpan.",
            )
            return None

        self.hitung_ulang_total_tagihan()
        try:
            no_invoice, header_data = self._siapkan_header_simpan_invoice(client, items)
        except (TypeError, ValueError, RuntimeError) as exc:
            QMessageBox.critical(
                self,
                "Nomor Invoice Tidak Valid",
                f"Invoice belum dapat disimpan:\n{exc}",
            )
            return None
        return no_invoice, header_data, items

    def _validasi_data_invoice(self, untuk_simpan=False, *, normalisasi=None):
        """Validasi invoice; preview/cetak bersifat read-only terhadap isi tabel.

        Saat menyimpan, normalisasi tetap dijalankan seperti alur lama. Saat
        preview/cetak, nilai hanya diperiksa sehingga membuka Print Preview
        tidak bisa mengubah format sel dan menandai Workbook sebagai dirty.
        """
        if normalisasi is None:
            normalisasi = bool(untuk_simpan)
        if self._invoice_lunas_locked and untuk_simpan:
            QMessageBox.warning(
                self,
                "Invoice Terkunci",
                "Invoice berstatus LUNAS tidak dapat diubah atau disimpan ulang.",
            )
            return False
        tabel = self.tabel_item_invoice
        editor = QApplication.focusWidget()
        if isinstance(editor, QLineEdit) and tabel.isAncestorOf(editor):
            # Printing an untouched active cell is read-only. Commit only when
            # the editor actually differs from the current item; otherwise some
            # delegates can emit itemChanged for a no-op commit and mark the
            # workbook dirty merely because Print was clicked.
            current_item = tabel.currentItem()
            if current_item is None or editor.text() != current_item.text():
                tabel.commitData(editor)

        if untuk_simpan and not self.txt_client.text().strip():
            QMessageBox.warning(self, "Peringatan", "Nama client / Bill To tidak boleh kosong.")
            self.txt_client.setFocus()
            return False

        amount_key = self.active_template.get("amount_key", "amount")
        if self._column_index_by_key(amount_key) < 0:
            QMessageBox.warning(self, "Kolom Total", "Kolom subtotal dari template tidak ditemukan. Pastikan kolom ONGKIR/AMOUNT masih tersedia.")
            return False

        pending = []
        for row in range(tabel.rowCount()):
            for index, column in enumerate(self.active_columns):
                item = tabel.item(row, index)
                if item is None:
                    continue
                try:
                    value = _normalisasi_nilai_invoice(item.text(), column)
                    if column.get("key") == amount_key:
                        _parse_invoice_number(value, "currency")
                except ValueError as exc:
                    tabel.setCurrentCell(row, index)
                    tabel.scrollToItem(item)
                    QMessageBox.warning(
                        self, "Input Invoice Belum Valid",
                        f"Baris {row + 1}, kolom {column.get('title', index + 1)}:\n{exc}",
                    )
                    tabel.setFocus()
                    return False
                pending.append((item, value))

        if normalisasi:
            changed = False
            with blokir_signal_sementara(tabel):
                for item, value in pending:
                    if item.text() != value:
                        item.setText(value)
                        changed = True
            if changed:
                self._mark_dirty()
        self.hitung_ulang_total_tagihan()
        return True

    def simpan_invoice_ke_db(self):
        if self._sedang_menyimpan_invoice:
            return
        if self._invoice_lunas_locked and not (
            self._workbook_mode_active and self._workbook_dirty
        ):
            QMessageBox.information(
                self, "Invoice Terkunci",
                "Sheet ini sudah LUNAS/BATAL. Tambah sheet baru untuk membuat tagihan berikutnya.",
            )
            return
        if not self.txt_client.text().strip():
            QMessageBox.warning(self, "Data Belum Lengkap", "Nama customer / Bill To wajib diisi.")
            self.txt_client.setFocus()
            return
        container_invoice = self.tabel_item_invoice
        # Do not let a loading/failed WebView fall through to the legacy
        # one-invoice path, which would omit the rest of the workbook.
        if self._editor_univer_belum_siap("menyimpan workbook"):
            return

        if container_invoice.using_univer and callable(getattr(container_invoice, "capture_workbook", None)):
            self._pending_workbook_save_revision = self._workbook_edit_revision
            self._sedang_menyimpan_invoice = True
            self._pending_workbook_capture = True
            self.btn_simpan_db.setEnabled(False)

            def _captured(raw_payload):
                try:
                    if not raw_payload:
                        raise ValueError("Univer tidak mengembalikan snapshot workbook.")
                    payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                    if not isinstance(payload, dict):
                        raise ValueError("Format snapshot workbook tidak valid.")
                    self._simpan_payload_workbook(payload)
                except Exception as exc:
                    QMessageBox.critical(self, "Workbook Tidak Tersimpan", f"Gagal memproses workbook invoice:\n{exc}")
                finally:
                    self._pending_workbook_capture = False
                    if not self._pending_workbook_rename:
                        self._sedang_menyimpan_invoice = False
                        if not self.no_invoice_aktif:
                            self._jadwalkan_preview_no_invoice()
                    self.btn_simpan_db.setEnabled(
                        (not self._pending_workbook_rename)
                        and (
                            (self._workbook_mode_active and self._workbook_dirty)
                            or ((not self._invoice_lunas_locked) and self._dirty)
                        )
                    )

            if not self.tabel_item_invoice.capture_workbook(_captured):
                self._pending_workbook_capture = False
                self._sedang_menyimpan_invoice = False
                if not self.no_invoice_aktif:
                    self._jadwalkan_preview_no_invoice()
                self.btn_simpan_db.setEnabled(True)
                QMessageBox.warning(self, "Univer Belum Siap", "Editor Univer belum siap untuk mengambil snapshot workbook.")
            return

        # Fallback apabila Qt WebEngine/Univer tidak tersedia: simpan invoice
        # tunggal melalui jalur lama, tetapi tetap otomatis menjadi workbook 1 sheet.
        prepared = self._siapkan_simpan_invoice()
        if prepared is None:
            return
        no_invoice, header_data, items = prepared
        self._sedang_menyimpan_invoice = True
        self.btn_simpan_db.setEnabled(False)
        try:
            sukses, pesan = db_service.simpan_atau_update_invoice(
                header_data, items, self.no_invoice_aktif is not None,
            )
            if not sukses:
                self._tampilkan_gagal_simpan_invoice(pesan)
                return
            nomor_tersimpan = str(header_data.get("no_invoice") or no_invoice).strip().upper()
            self._tandai_invoice_tersimpan(nomor_tersimpan)
            self._workbook_dirty = False
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Gagal menyimpan invoice:\n{exc}")
        finally:
            self._sedang_menyimpan_invoice = False
            if not self.no_invoice_aktif:
                self._jadwalkan_preview_no_invoice()
            self.btn_simpan_db.setEnabled(
                (not self._invoice_lunas_locked) and (self._dirty or self._workbook_dirty)
            )

    @staticmethod
    def _parse_meta_json(value):
        try:
            parsed = json.loads(value or "{}") if isinstance(value, str) else value
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    def _meta_sheet_aktif_dari_form(self, base=None):
        meta = dict(base or {})
        # Field Catatan Invoice sudah dihapus; jangan teruskan metadata lama.
        meta.pop("notes", None)
        meta.update({
            "no_invoice": str(self.no_invoice_aktif or ""),
            "status": str(self.status_invoice_aktif or "DRAFT").upper(),
            "template_name": self.cmb_tipe_invoice.currentText(),
            "template_config": deepcopy(self.active_template),
            "client": self.txt_client.text().strip().upper(),
            "tanggal": self.date_invoice.date().toString("yyyy-MM-dd"),
            "jenis_pajak": self.cmb_pajak.currentText().strip().upper(),
            "ship_to": self.txt_ship_to.text().strip().upper(),
            "payment_info": str(self._payment_info_snapshot or "").strip().upper(),
            "source_resi": self._source_resi_dari_tabel(),
            "paid_total": int(meta.get("paid_total") or 0),
            "subtotal": int(getattr(self, "subtotal_invoice_aktif", 0) or 0),
            "nilai_pajak": int(getattr(self, "pajak_invoice_aktif", 0) or 0),
            "total_akhir": int(self.total_invoice_aktif or 0),
            "has_nominal": bool(getattr(self, "_invoice_has_nominal", False)),
            "sheet_name": str(meta.get("sheet_name") or "Sheet 1"),
        })
        return meta

    def _simpan_meta_sheet_aktif_ke_univer(self):
        sheet_id = str(self._active_workbook_sheet_id or "").strip()
        if not sheet_id:
            return
        meta = self._meta_sheet_aktif_dari_form(self._workbook_sheet_meta.get(sheet_id))
        self._workbook_sheet_meta[sheet_id] = meta
        setter = getattr(self.tabel_item_invoice, "set_invoice_sheet_meta", None)
        if callable(setter):
            setter(sheet_id, meta)

    def _on_workbook_order_changed(self):
        """Tandai urutan sheet Workbook berubah, termasuk saat Invoice aktif terkunci."""
        if self._loading_invoice or not self._workbook_mode_active:
            return
        if self._workbook_restore_pending:
            return
        # Beberapa versi Univer mengirim notifikasi urutan pada saat bootstrap
        # sheet pertama. Satu sheet draft kosong tidak mempunyai urutan yang
        # bisa diubah oleh pengguna, jadi notifikasi awal tersebut diabaikan.
        if self._is_pristine_initial_workbook():
            return
        self._initial_workbook_pristine = False
        self._workbook_edit_revision += 1
        self._workbook_dirty = True
        if not self._sedang_menyimpan_invoice and not self._pending_workbook_rename:
            self.btn_simpan_db.setEnabled(True)

    def _on_workbook_sheet_activated(self, sheet_id, sheet_name, sheet_meta, columns):
        # Every Univer workbook (including a fresh one-sheet draft) uses this
        # state machine. Legacy invoice numbers are opened through their parent
        # workbook, so a sheet activation always establishes a stable sheet ID.
        self._workbook_mode_active = True
        sheet_id = str(sheet_id or "").strip()
        if not sheet_id:
            return
        old_id = str(self._active_workbook_sheet_id or "").strip()
        cached_meta = dict(self._workbook_sheet_meta.get(sheet_id) or {})
        is_restored_sheet = sheet_id in self._workbook_restore_sheet_ids
        initial_bootstrap_sheet = bool(
            not old_id
            and not self.workbook_id_aktif
            and not self.no_workbook_aktif
            and not self.no_invoice_aktif
            and not self._workbook_sheet_meta
            and not cached_meta
        )
        # Univer dapat mengirim dua callback aktivasi untuk sheet pembuka:
        # callback pertama membawa metadata default, callback berikutnya baru
        # membawa is_new_sheet=true setelah event SheetCreated. Kenali ID sheet
        # yang sama agar bootstrap tidak dianggap penambahan sheet oleh user.
        if initial_bootstrap_sheet and not self._initial_placeholder_sheet_id:
            self._initial_placeholder_sheet_id = sheet_id
        is_initial_placeholder_sheet = bool(
            self._initial_workbook_pristine
            and not self.workbook_id_aktif
            and not self.no_workbook_aktif
            and not self.no_invoice_aktif
            and self._initial_placeholder_sheet_id == sheet_id
        )
        if old_id and old_id != sheet_id and self._dirty:
            # Simpan metadata sheet sebelumnya hanya di cache Python saat navigasi.
            # Jangan menulis balik ke bridge pada event aktivasi: setter metadata
            # dapat memicu snapshot/event Univer lagi dan menyebabkan grid berkedip.
            # Cache ini akan digabung dengan metadata bridge saat Workbook disimpan.
            old_meta = self._meta_sheet_aktif_dari_form(self._workbook_sheet_meta.get(old_id))
            self._workbook_sheet_meta[old_id] = old_meta

        # Payload aktivasi dari bridge dapat hanya membawa sebagian metadata.
        # Mulai dari cache Python agar subtotal/total dan status pembayaran sheet
        # tetap tersedia, lalu timpa hanya field yang benar-benar dikirim bridge.
        meta = dict(cached_meta)
        if isinstance(sheet_meta, dict):
            meta.update(sheet_meta)
        meta.pop("notes", None)
        # is_new_sheet hanya penanda sementara untuk sheet yang baru dibuat.
        # Saat membuka snapshot tersimpan, nilai lama tidak boleh membuat
        # Workbook menjadi dirty dan memblokir pembayaran.
        if is_restored_sheet:
            meta.pop("is_new_sheet", None)
            cached_meta.pop("is_new_sheet", None)
        was_new_sheet = bool(cached_meta.get("is_new_sheet")) and not is_restored_sheet
        meta.setdefault("sheet_name", str(sheet_name or "Sheet"))
        meta.setdefault("status", "DRAFT")
        meta.setdefault("template_name", self.cmb_tipe_invoice.currentText() or "Standar")
        if meta.get("is_new_sheet"):
            # Sheet baru harus mewarisi template dari sheet sumber yang membuatnya.
            # Event native Univer dan jalur Ambil Resi sudah membawa template_name /
            # template_config pada metadata sheet baru. Jangan menimpanya dengan
            # active_template dari form Python karena callback aktivasi bisa datang
            # sebelum/ sesudah event SheetCreated dan form masih memegang state lama.
            inherited_template_name = str(meta.get("template_name") or "").strip()
            inherited_template_config = meta.get("template_config")
            if isinstance(inherited_template_config, dict):
                inherited_template_config = deepcopy(inherited_template_config)
                if not inherited_template_name:
                    inherited_template_name = str(
                        inherited_template_config.get("template_label") or ""
                    ).strip()
            else:
                inherited_template_config = self.template_configs.get(
                    inherited_template_name
                )
                if not isinstance(inherited_template_config, dict):
                    current_template_name = str(
                        self.cmb_tipe_invoice.currentText() or "Standar"
                    ).strip()
                    # Use the live active config only when metadata does not identify
                    # another template. Otherwise retain strict no-fallback behavior.
                    if not inherited_template_name or inherited_template_name == current_template_name:
                        inherited_template_name = current_template_name
                        inherited_template_config = deepcopy(self.active_template)

            if not inherited_template_name:
                inherited_template_name = str(
                    self.cmb_tipe_invoice.currentText() or "Standar"
                ).strip()
            meta["template_name"] = inherited_template_name
            if isinstance(inherited_template_config, dict):
                if isinstance(columns, list) and columns:
                    inherited_template_config["columns"] = deepcopy(columns)
                meta["template_config"] = deepcopy(inherited_template_config)

            meta.setdefault("client", self.txt_client.text().strip().upper())
            meta.setdefault("tanggal", self.date_invoice.date().toString("yyyy-MM-dd"))
            meta.setdefault("jenis_pajak", self.cmb_pajak.currentText().strip().upper())
            meta.setdefault("ship_to", self.txt_ship_to.text().strip().upper())
            meta.setdefault("payment_info", str(self._payment_info_snapshot or "").strip().upper())
            if initial_bootstrap_sheet or is_initial_placeholder_sheet:
                # Sheet default pertama yang dibuat ketika editor kosong dibuka
                # bukan tindakan pengguna. Ini juga menangani callback kedua
                # (SheetCreated) untuk ID placeholder yang sama.
                self._initial_placeholder_sheet_id = sheet_id
                meta.pop("is_new_sheet", None)
            else:
                self._initial_workbook_pristine = False
                self._workbook_dirty = True
                if not was_new_sheet:
                    self._workbook_edit_revision += 1
        if self._sedang_menyimpan_invoice and old_id and old_id != sheet_id:
            # Preserve an active-sheet change that occurs while an async save
            # or post-commit rename acknowledgement is pending.
            self._workbook_edit_revision += 1
        meta["sheet_name"] = str(sheet_name or meta.get("sheet_name") or "Sheet")
        template_name = str(meta.get("template_name") or "Standar")
        template_config = meta.get("template_config")
        if isinstance(template_config, dict):
            template_config = deepcopy(template_config)
            if template_name not in self.template_configs:
                self.template_configs[template_name] = deepcopy(template_config)
                self._insert_template_combo_item(template_name)
        else:
            template_config = self.template_configs.get(template_name)
            if not isinstance(template_config, dict):
                raise ValueError(
                    f"Konfigurasi template '{template_name}' tidak tersedia pada sheet ini."
                )
            template_config = deepcopy(template_config)
        if isinstance(columns, list) and columns:
            template_config["columns"] = deepcopy(columns)
        # Keep the inherited template config on this sheet's own metadata.
        # Each workbook sheet can legitimately use a different customer template.
        meta["template_name"] = template_name
        meta["template_config"] = deepcopy(template_config)
        self.active_template = template_config
        self.active_columns = deepcopy(template_config.get("columns") or [])
        self.headers_aktif = [str(col.get("title") or col.get("key") or "") for col in self.active_columns]
        self.current_template_override = deepcopy(template_config) if template_config.get("customized") else None

        self._active_workbook_sheet_id = sheet_id
        self._workbook_sheet_meta[sheet_id] = meta
        if is_restored_sheet:
            self._workbook_restore_pending = False
        # Metadata aktif cukup diterapkan ke state Python. Hindari setter ke
        # InvoiceSheetContainer pada callback navigasi agar tidak membuat loop
        # snapshot/aktivasi yang merender ulang konten grid berulang kali.
        self.no_invoice_aktif = str(meta.get("no_invoice") or "").strip().upper() or None
        self.status_invoice_aktif = str(meta.get("status") or "DRAFT").strip().upper()
        subtotal_sheet = max(0, int(meta.get("subtotal") or 0))
        total_sheet = max(0, int(meta.get("total_akhir") or 0))
        jenis_pajak_sheet = str(meta.get("jenis_pajak") or "NONPAJAK").strip().upper()
        nilai_pajak_sheet = max(
            0,
            int(meta.get("nilai_pajak") or max(0, total_sheet - subtotal_sheet)),
        )
        if total_sheet <= 0 and subtotal_sheet > 0:
            tarif_pajak = Decimal("0.011") if jenis_pajak_sheet == "PPN 1,1%" else Decimal("0")
            nilai_pajak_sheet = int(
                (Decimal(subtotal_sheet) * tarif_pajak).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP,
                )
            )
            total_sheet = subtotal_sheet + nilai_pajak_sheet
        has_nominal_sheet = bool(
            meta.get("has_nominal", subtotal_sheet > 0 or total_sheet > 0)
        )
        self._created_by_name = str(meta.get("created_by_name") or meta.get("created_by_username") or "").strip()
        self._created_by_username = str(meta.get("created_by_username") or "").strip().upper()

        self._loading_invoice = True
        try:
            client = str(meta.get("client") or self.txt_client.text()).strip().upper()
            self.txt_client.setText(client)
            with QSignalBlocker(self.txt_no_invoice):
                self.txt_no_invoice.setText(self.no_invoice_aktif or "")
            self.txt_ship_to.setText(str(meta.get("ship_to") or "").strip().upper())
            self._payment_info_snapshot = str(meta.get("payment_info") or self._payment_info_otomatis(meta.get("jenis_pajak"))).strip().upper()
            self._set_current_template_option(template_name)
            self.cmb_pajak.setCurrentText(str(meta.get("jenis_pajak") or "NONPAJAK").strip().upper())
            self._source_resi = [dict(item) for item in (meta.get("source_resi") or []) if isinstance(item, dict)]
            self._invoice_dari_resi = bool(self._source_resi)
            self.cmb_pajak.setEnabled(not self._invoice_dari_resi and self.status_invoice_aktif not in {"LUNAS", "BATAL"})
            parsed_date = QDate.fromString(str(meta.get("tanggal") or ""), "yyyy-MM-dd")
            self.date_invoice.setDate(parsed_date if parsed_date.isValid() else QDate.currentDate())
            self._set_invoice_lunas_locked(
                self.status_invoice_aktif in {"LUNAS", "BATAL"},
                dibatalkan=self.status_invoice_aktif == "BATAL",
            )
            self._dirty = sheet_id in self._dirty_workbook_sheet_ids
        finally:
            self._loading_invoice = False
        self._terapkan_ringkasan_total_invoice(
            subtotal_sheet,
            nilai_pajak_sheet,
            total_sheet,
            has_nominal_sheet,
            tax_name=jenis_pajak_sheet,
        )
        self._refresh_invoice_editor_title(dirty=self._dirty)
        self.btn_catat_pembayaran.setEnabled(bool(self.no_invoice_aktif))
        self.btn_simpan_db.setEnabled(
            not self._sedang_menyimpan_invoice
            and not self._pending_workbook_rename
            and bool(self._workbook_dirty or self._dirty)
        )
        self._update_print_menu_state()
        if self.no_invoice_aktif:
            self._batalkan_preview_no_invoice()
        else:
            self._jadwalkan_preview_no_invoice()
        # Ringkasan nominal sudah dipulihkan dari metadata sheet aktif di atas.
        # Jangan hitung ulang pada event navigasi karena mirror Qt bisa masih
        # memegang baris dari sheet sebelumnya saat callback bridge berjalan.

    def _invalidasi_cache_buku_gudang_setelah_invoice(self):
        """Tandai cache Buku Gudang usang setelah Invoice melengkapi data Resi."""
        try:
            window = self.window()
            page = getattr(window, "tab_buku_gudang", None)
            getter = getattr(window, "_konten_tab", None)
            widget = getter(page, muat=False) if page is not None and callable(getter) else None
            invalidate = getattr(widget, "invalidate_data_cache", None)
            if callable(invalidate):
                # Invoice sedang aktif sehingga Buku Gudang biasanya tersembunyi.
                # Cache cukup ditandai usang dan akan dibaca ulang saat tab dibuka.
                invalidate(refresh_active=False)
        except Exception as exc:
            logger.warning("[INVOICE] Cache Buku Gudang belum dapat diinvalidasi: %s", exc)

    def _simpan_payload_workbook(self, payload):
        sheets = payload.get("sheets")
        if not isinstance(sheets, list) or not sheets:
            raise ValueError("Workbook harus memiliki minimal satu sheet invoice.")
        workbook_snapshot = payload.get("workbookSnapshot")
        if not isinstance(workbook_snapshot, dict):
            raise ValueError("Snapshot Univer tidak berisi data workbook yang valid.")
        active_sheet_id = str(payload.get("activeSheetId") or self._active_workbook_sheet_id or "")
        sheet_entries = []
        workbook_client = " ".join(
            str(self._workbook_client_default or self.txt_client.text() or "").strip().upper().split()
        )
        if not self._workbook_client_default and workbook_client:
            self._workbook_client_default = workbook_client

        for order_index, raw_sheet in enumerate(sheets):
            if not isinstance(raw_sheet, dict):
                raise ValueError(
                    f"Data sheet ke-{order_index + 1} dari editor tidak valid; "
                    "penyimpanan dibatalkan agar sheet tidak hilang diam-diam."
                )
            sheet_id = str(raw_sheet.get("sheetId") or "").strip()
            if not sheet_id:
                raise ValueError(f"Identitas sheet ke-{order_index + 1} tidak tersedia.")
            sheet_name = str(raw_sheet.get("sheetName") or f"Sheet {order_index + 1}")
            # Metadata bridge dan cache Python digabung tanpa kehilangan field.
            # Cache Python menjadi sumber utama metadata bisnis per sheet karena
            # event aktivasi Univer dapat mengirim sheetMeta yang parsial/stale.
            bridge_meta = raw_sheet.get("sheetMeta")
            meta = dict(bridge_meta) if isinstance(bridge_meta, dict) else {}
            cached_meta = self._workbook_sheet_meta.get(sheet_id)
            if isinstance(cached_meta, dict):
                meta.update(cached_meta)
            if sheet_id == active_sheet_id:
                meta = self._meta_sheet_aktif_dari_form(meta)
            template_name = str(meta.get("template_name") or "Standar")
            template_config = meta.get("template_config")
            if isinstance(template_config, dict):
                template_config = deepcopy(template_config)
            else:
                template_config = self.template_configs.get(template_name)
                if not isinstance(template_config, dict):
                    raise ValueError(
                        f"Konfigurasi template '{template_name}' tidak tersedia saat menyimpan {sheet_name}."
                    )
                template_config = deepcopy(template_config)
            columns = raw_sheet.get("columns") or template_config.get("columns") or []
            if not isinstance(columns, list) or not columns:
                raise ValueError(f"Kolom pada {sheet_name} tidak valid.")
            template_config["columns"] = deepcopy(columns)
            amount_key = str(template_config.get("amount_key") or "amount")
            amount_col = next((col for col in columns if str(col.get("key")) == amount_key), None)
            if amount_col is None:
                raise ValueError(f"Kolom nominal '{amount_key}' tidak ditemukan di {sheet_name}.")

            items = []
            subtotal = 0
            ada_nominal_diisi = False
            source_resi_terlihat = {}
            for row_index, raw_row in enumerate(raw_sheet.get("rows") or []):
                if not isinstance(raw_row, dict):
                    raise ValueError(
                        f"Data baris {row_index + 2} pada {sheet_name} tidak valid; "
                        "penyimpanan dibatalkan agar baris tidak hilang diam-diam."
                    )
                raw_cells = raw_row.get("cells") or {}
                data_row = {}
                row_has_data = False
                amount_value = ""
                for column in columns:
                    key = str(column.get("key") or "")
                    cell = raw_cells.get(key, {}) if isinstance(raw_cells, dict) else {}
                    if not isinstance(cell, dict):
                        cell = {"value": cell}
                    value = cell.get("value", "")
                    value = "" if value is None else str(value).strip()
                    data_row[key] = value
                    # Kolom NO adalah nomor urut visual yang diisi otomatis
                    # oleh model. Nilainya sendiri tidak membuat baris menjadi
                    # rincian invoice; setidaknya satu kolom transaksi harus ada.
                    if value and key.strip().lower() != "no":
                        row_has_data = True
                    if key == amount_key:
                        amount_value = value
                        if value and value != "-":
                            ada_nominal_diisi = True
                row_id = str(raw_row.get("id") or "").strip()
                if row_id:
                    data_row["__row_id__"] = row_id
                hidden = raw_row.get("hidden")
                if isinstance(hidden, dict) and hidden:
                    data_row["__template_values__"] = deepcopy(hidden)
                source = raw_row.get("source")
                if isinstance(source, dict) and str(source.get("no_resi") or "").strip():
                    data_row["__source_resi__"] = deepcopy(source)
                    row_has_data = True
                if not row_has_data:
                    continue
                for column in columns:
                    key = str(column.get("key") or "")
                    nilai = data_row.get(key, "")
                    if not nilai or nilai == "-":
                        continue
                    try:
                        _normalisasi_nilai_invoice(nilai, column)
                    except ValueError as exc:
                        raise ValueError(
                            f"{sheet_name}, baris {row_index + 2}, kolom "
                            f"{column.get('title', key)}: {exc}"
                        ) from exc
                source = data_row.get("__source_resi__")
                if isinstance(source, dict):
                    # Rincian berbeda dari Resi yang sama boleh multi-baris;
                    # rincian yang sama persis tetap ditolak agar tagihan
                    # tidak terhitung ganda.
                    kunci_source = (
                        str(source.get("no_resi") or "").strip().upper(),
                        str(source.get("kode_cabang") or "").strip().upper(),
                        source.get("detail_urutan"),
                        source.get("id_detail"),
                    )
                    if kunci_source[0]:
                        if kunci_source in source_resi_terlihat:
                            raise ValueError(
                                f"Resi {kunci_source[0]} muncul dua kali pada "
                                f"{sheet_name} (baris "
                                f"{source_resi_terlihat[kunci_source] + 2} dan "
                                f"{row_index + 2}). Hapus salah satu baris agar "
                                "tagihannya tidak terhitung ganda."
                            )
                        source_resi_terlihat[kunci_source] = row_index
                try:
                    nominal = int(_parse_invoice_number(amount_value, "currency"))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Nominal pada {sheet_name}, baris {row_index + 2}: {exc}") from exc
                subtotal += nominal
                items.append({
                    "nomor_urut": row_index + 1,
                    "data_kolom": json.dumps(data_row, ensure_ascii=False),
                    "nominal": nominal,
                })
            tax_name = str(meta.get("jenis_pajak") or "NONPAJAK").strip().upper()
            if not items and str(meta.get("no_invoice") or "").strip():
                raise ValueError(f"Rincian {meta.get('no_invoice')} tidak boleh dikosongkan.")
            tax_value = (
                int((Decimal(subtotal) * Decimal("0.011")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                if items and tax_name == "PPN 1,1%" else 0
            )
            total = subtotal + tax_value
            is_empty_draft = not items and not str(meta.get("no_invoice") or "").strip()
            status = str(meta.get("status") or "DRAFT").strip().upper()
            if is_empty_draft:
                # Keep a saved but still-empty native sheet as DRAFT. It has no
                # invoice number and must not be shown as an unpaid invoice.
                status = "DRAFT"
            else:
                if status in {"DRAFT", "BELUM DITAGIH", ""}:
                    status = "BELUM LUNAS"
                if status not in {"BELUM LUNAS", "CICILAN", "LUNAS", "BATAL", "MACET"}:
                    status = "BELUM LUNAS"
            client = " ".join(str(meta.get("client") or workbook_client).strip().upper().split())
            if not client:
                raise ValueError(f"Customer pada {sheet_name} belum diisi.")
            meta.pop("notes", None)
            meta.update({
                "sheet_name": sheet_name,
                "template_name": template_name,
                "template_config": template_config,
                "client": client,
                "tanggal": str(meta.get("tanggal") or self.date_invoice.date().toString("yyyy-MM-dd")),
                "jenis_pajak": tax_name,
                "status": status,
                "subtotal": subtotal,
                "nilai_pajak": tax_value,
                "total_akhir": total,
                "has_nominal": ada_nominal_diisi,
            })
            # This sheet is now part of a persisted workbook, not a transient
            # native Univer sheet creation event.
            meta.pop("is_new_sheet", None)
            self._workbook_sheet_meta[sheet_id] = meta
            metadata = {
                "ship_to": str(meta.get("ship_to") or "").strip().upper(),
                "payment_info": str(meta.get("payment_info") or "").strip().upper(),
                "template_config": template_config,
                "source_resi": meta.get("source_resi") or [],
            }
            header = {
                "no_invoice": str(meta.get("no_invoice") or "").strip().upper(),
                "tanggal": meta["tanggal"],
                "client": client,
                "tipe_invoice": template_name,
                "jenis_pajak": tax_name,
                "subtotal": subtotal,
                "total_akhir": total,
                "status": status,
                "metadata_json": json.dumps(metadata, ensure_ascii=False),
                "template_version": int(template_config.get("version", 1) or 1),
                "source_resi": meta.get("source_resi") or [],
            }
            sheet_entries.append({
                "sheet_id": sheet_id,
                "sheet_name": sheet_name,
                "header": header,
                "items": items,
            })
        if not sheet_entries:
            raise ValueError("Tidak ada sheet invoice yang dapat disimpan.")

        # Persist business metadata for every sheet in the workbook snapshot,
        # including an empty first-sheet draft that has no invoice_header row yet.
        snapshot_custom = workbook_snapshot.get("custom")
        if not isinstance(snapshot_custom, dict):
            snapshot_custom = {}
            workbook_snapshot["custom"] = snapshot_custom
        snapshot_sheet_meta = snapshot_custom.get("kargoInvoiceSheets")
        if not isinstance(snapshot_sheet_meta, dict):
            snapshot_sheet_meta = {}
        for entry in sheet_entries:
            sheet_id = str(entry["sheet_id"])
            meta = self._workbook_sheet_meta.get(sheet_id)
            if isinstance(meta, dict):
                snapshot_sheet_meta[sheet_id] = deepcopy(meta)
        snapshot_custom["kargoInvoiceSheets"] = snapshot_sheet_meta
        snapshot_custom["kargoActiveSheetId"] = active_sheet_id

        active_meta = self._workbook_sheet_meta.get(active_sheet_id) or {}
        workbook_data = {
            "workbook_id": self.workbook_id_aktif or "",
            "no_workbook": self.no_workbook_aktif or "",
            "client": workbook_client or str(active_meta.get("client") or ""),
            "tanggal": str(active_meta.get("tanggal") or self.date_invoice.date().toString("yyyy-MM-dd")),
            "snapshot_json": json.dumps(workbook_snapshot, ensure_ascii=False),
            "sheet_order_json": json.dumps([entry["sheet_id"] for entry in sheet_entries], ensure_ascii=False),
            "metadata_json": "{}",
        }
        sukses, hasil = db_service.simpan_workbook_invoice(workbook_data, sheet_entries)
        if not sukses:
            self._tampilkan_gagal_simpan_invoice(hasil)
            return False

        self.workbook_id_aktif = hasil.get("workbook_id")
        self.no_workbook_aktif = hasil.get("no_workbook")
        self._workbook_client_default = workbook_client
        self._invalidasi_cache_buku_gudang_setelah_invoice()

        # Database returns the authoritative name for every sheet. A newly
        # persisted sheet is renamed only after its invoice number has been
        # allocated and the database transaction has committed.
        submitted_names = {
            str(entry.get("sheet_id") or ""): str(entry.get("sheet_name") or "")
            for entry in sheet_entries
        }
        rename_jobs = []
        for result_sheet in hasil.get("sheets", []):
            sheet_id = str(result_sheet.get("sheet_id") or "")
            meta = dict(self._workbook_sheet_meta.get(sheet_id) or {})
            meta["no_invoice"] = str(
                result_sheet.get("no_invoice") or meta.get("no_invoice") or ""
            ).strip().upper()
            meta["status"] = str(
                result_sheet.get("status") or meta.get("status") or "BELUM LUNAS"
            ).strip().upper()
            # Client pada invoice tersimpan berasal dari header database.
            # Default Workbook dapat berubah tanpa menimpa Bill To historis.
            meta["client"] = str(result_sheet.get("client") or meta.get("client") or "").strip().upper()
            authoritative_name = str(
                result_sheet.get("sheet_name") or meta.get("sheet_name") or "Sheet"
            )
            meta["sheet_name"] = authoritative_name
            meta.pop("is_new_sheet", None)
            self._workbook_sheet_meta[sheet_id] = meta

            submitted_name = submitted_names.get(sheet_id, "")
            if (
                meta["no_invoice"]
                and authoritative_name
                and authoritative_name != submitted_name
            ):
                rename_jobs.append({
                    "sheetId": sheet_id,
                    "sheetName": authoritative_name,
                    "metadata": {
                        "no_invoice": meta["no_invoice"],
                        "status": meta["status"],
                        "total_akhir": int(result_sheet.get("total_akhir") or meta.get("total_akhir") or 0),
                        "is_new_sheet": False,
                    },
                })
            else:
                setter = getattr(self.tabel_item_invoice, "set_invoice_sheet_meta", None)
                if callable(setter):
                    setter(sheet_id, meta)

            if sheet_id == active_sheet_id:
                self.no_invoice_aktif = meta["no_invoice"] or None
                self.status_invoice_aktif = meta["status"] or "BELUM LUNAS"

        # Baseline harus mencerminkan snapshot yang sudah dikomit DB, termasuk
        # nama sheet resmi yang baru dialokasikan. Ini mencegah rename sistem
        # pasca-simpan dianggap edit ketika pengguna hanya berpindah Workbook.
        try:
            clean_snapshot = deepcopy(workbook_snapshot)
            clean_custom = clean_snapshot.setdefault("custom", {})
            if not isinstance(clean_custom, dict):
                clean_custom = {}
                clean_snapshot["custom"] = clean_custom
            clean_custom["kargoInvoiceSheets"] = deepcopy(self._workbook_sheet_meta)
            clean_sheets = clean_snapshot.get("sheets")
            if isinstance(clean_sheets, dict):
                for result_sheet in hasil.get("sheets", []):
                    result_id = str(result_sheet.get("sheet_id") or "")
                    result_meta = self._workbook_sheet_meta.get(result_id) or {}
                    official_name = str(result_meta.get("sheet_name") or result_sheet.get("sheet_name") or "")
                    sheet_state = clean_sheets.get(result_id)
                    if isinstance(sheet_state, dict) and official_name:
                        sheet_state["name"] = official_name
            self._set_workbook_clean_snapshot_baseline(clean_snapshot)
        except Exception as exc:
            logger.warning("[INVOICE-WORKBOOK] Clean snapshot baseline skipped: %s", exc)

        save_revision = int(self._pending_workbook_save_revision or 0)

        def _finalize_saved_workbook(rename_failures=None):
            rename_failures = list(rename_failures or [])
            changes_after_snapshot = self._workbook_edit_revision > save_revision
            pending_changes = bool(rename_failures) or changes_after_snapshot
            self._pending_workbook_rename = False
            self._sedang_menyimpan_invoice = False
            self._workbook_mode_active = True
            self._workbook_dirty = pending_changes
            if not pending_changes:
                self._dirty_workbook_sheet_ids.clear()
            self._dirty = str(self._active_workbook_sheet_id or "") in self._dirty_workbook_sheet_ids
            self._set_invoice_lunas_locked(
                self.status_invoice_aktif in {"LUNAS", "BATAL"},
                dibatalkan=self.status_invoice_aktif == "BATAL",
            )
            if self.no_invoice_aktif:
                self._batalkan_preview_no_invoice()
                nomor_display = self.no_invoice_aktif
            else:
                self._jadwalkan_preview_no_invoice()
                nomor_display = ""
            with QSignalBlocker(self.txt_no_invoice):
                self.txt_no_invoice.setText(nomor_display)
            self._refresh_invoice_editor_title(dirty=self._dirty)
            self.btn_simpan_db.setEnabled(pending_changes)
            self.btn_catat_pembayaran.setEnabled(bool(self.no_invoice_aktif))
            self.load_histori_invoice()
            if rename_failures:
                detail = "\n".join(
                    f"• {sheet_id}: {sheet_name}"
                    for sheet_id, sheet_name in rename_failures
                )
                QMessageBox.warning(
                    self,
                    "Invoice Tersimpan, Rename Belum Selesai",
                    "Data invoice sudah berhasil disimpan ke database, tetapi Univer "
                    "belum mengonfirmasi perubahan nama sheet berikut. Simpan ulang "
                    "untuk mencoba sinkronisasi nama, atau buka kembali Workbook.\n\n"
                    + detail,
                )
            elif pending_changes:
                QMessageBox.information(
                    self,
                    "Workbook Tersimpan, Ada Perubahan Baru",
                    f"Snapshot Workbook {self.no_workbook_aktif} sudah tersimpan.\n"
                    "Ada perubahan setelah proses Simpan dimulai; tekan Simpan kembali "
                    "agar perubahan terbaru ikut tersimpan.",
                )
            else:
                QMessageBox.information(
                    self,
                    "Workbook Invoice Tersimpan",
                    f"Workbook {self.no_workbook_aktif} berhasil disimpan.\n"
                    f"Jumlah sheet: {len(sheet_entries)} (termasuk sheet DRAFT).",
                )

        if rename_jobs:
            rename_batch = getattr(self.tabel_item_invoice, "rename_invoice_sheets", None)
            if not callable(rename_batch):
                _finalize_saved_workbook([
                    (item["sheetId"], item["sheetName"]) for item in rename_jobs
                ])
                return True

            self._workbook_rename_generation += 1
            rename_generation = self._workbook_rename_generation
            self._pending_workbook_rename = True

            def _on_rename_complete(raw_results, timed_out=False):
                if (
                    rename_generation != self._workbook_rename_generation
                    or not self._pending_workbook_rename
                ):
                    return
                if isinstance(raw_results, str):
                    try:
                        results = json.loads(raw_results)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        results = []
                else:
                    results = raw_results if isinstance(raw_results, list) else []
                result_by_id = {
                    str(item.get("sheetId") or ""): item
                    for item in results if isinstance(item, dict)
                }
                failures = []
                for job in rename_jobs:
                    result = result_by_id.get(job["sheetId"])
                    if timed_out or not result or result.get("renamed") is not True:
                        failures.append((job["sheetId"], job["sheetName"]))
                _finalize_saved_workbook(failures)

            try:
                dispatched = rename_batch(rename_jobs, _on_rename_complete)
            except Exception as exc:
                logger.exception("[INVOICE-WORKBOOK] Rename dispatch failed.")
                dispatched = False
            if not dispatched:
                _on_rename_complete(None)
            else:
                # Do not leave the Save action permanently locked if the
                # WebEngine callback is lost during shutdown/navigation.
                QTimer.singleShot(
                    8000,
                    lambda: _on_rename_complete(None, timed_out=True)
                    if self._pending_workbook_rename
                    and rename_generation == self._workbook_rename_generation
                    else None,
                )
            return True

        _finalize_saved_workbook()
        return True

    def tambah_invoice_sheet(self, on_added=None, nama_client=None):
        if not callable(on_added):
            on_added = None
        if self._editor_univer_belum_siap("menambah sheet invoice"):
            return False
        if not self.tabel_item_invoice.using_univer:
            QMessageBox.warning(self, "Univer Tidak Siap", "Tambah sheet memerlukan editor Univer aktif.")
            return False

        # Saat sheet baru dibuat dari Billing Queue, Bill To berasal dari dialog
        # "Invoice akan ditagihkan kepada". Sinkronkan sebelum capture metadata;
        # sebelumnya validasi hanya membaca txt_client yang masih kosong.
        client_dipilih = " ".join(str(nama_client or "").strip().upper().split())
        client_sheet_baru = client_dipilih or " ".join(
            str(self.txt_client.text() or self._workbook_client_default or "").strip().upper().split()
        )
        if not client_sheet_baru:
            QMessageBox.warning(self, "Customer Belum Diisi", "Isi nama customer sebelum menambah invoice sheet.")
            self.txt_client.setFocus()
            return False
        capture = getattr(self.tabel_item_invoice, "capture_workbook", None)
        if not callable(capture):
            return False

        def _captured(raw_payload):
            try:
                if not raw_payload:
                    raise ValueError("Snapshot sheet aktif tidak tersedia.")
                data = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                active_id = str(data.get("activeSheetId") or "")
                active_sheet = next((item for item in data.get("sheets", []) if str(item.get("sheetId")) == active_id), None)
                if not active_sheet:
                    raise ValueError("Sheet aktif tidak ditemukan di workbook.")
                active_meta = self._meta_sheet_aktif_dari_form(active_sheet.get("sheetMeta") or {})
                active_meta["no_invoice"] = str(self.no_invoice_aktif or "")
                self._workbook_sheet_meta[active_id] = active_meta
                self._workbook_mode_active = True
                self._initial_workbook_pristine = False
                self._workbook_dirty = True
                self.tabel_item_invoice.set_invoice_sheet_meta(active_id, active_meta)
                new_name = f"Invoice {len(data.get('sheets') or []) + 1}"
                new_meta = deepcopy(active_meta)
                new_meta.update({
                    "no_invoice": "",
                    "status": "DRAFT",
                    "paid_total": 0,
                    "total_akhir": 0,
                    "subtotal": 0,
                    "source_resi": [],
                    "created_by_user_id": None,
                    "created_by_username": "",
                    "created_by_name": "",
                    # Client sheet baru mengikuti pilihan Ambil Resi, bukan
                    # client invoice lama yang sedang aktif.
                    "client": client_sheet_baru,
                    "is_new_sheet": True,
                })
                new_columns = deepcopy(active_sheet.get("columns") or self.active_columns)
                # Ambil Resi creates a blank sheet from the currently active
                # sheet's template. Persist the exact current column schema in
                # the cloned config as well, not only in the bridge columns list.
                inherited_config = new_meta.get("template_config")
                if isinstance(inherited_config, dict):
                    inherited_config = deepcopy(inherited_config)
                    inherited_config["columns"] = deepcopy(new_columns)
                    new_meta["template_config"] = inherited_config
                new_meta["template_name"] = str(
                    new_meta.get("template_name")
                    or self.cmb_tipe_invoice.currentText()
                    or "Standar"
                )
                def _sheet_inserted(new_sheet_id=None):
                    if not new_sheet_id:
                        QMessageBox.warning(
                            self, "Gagal Menambah Sheet",
                            "Univer tidak berhasil membuat sheet invoice baru.",
                        )
                        return
                    self._initial_workbook_pristine = False
                    self.btn_simpan_db.setEnabled(True)
                    if on_added is not None:
                        # Let the ActiveSheetChanged WebChannel callback finish
                        # applying the new blank sheet to the Python model first.
                        QTimer.singleShot(0, on_added)

                self.tabel_item_invoice.add_invoice_sheet(
                    {
                        "sheetName": new_name,
                        "columns": new_columns,
                        "sheetMeta": new_meta,
                    },
                    _sheet_inserted,
                )
            except Exception as exc:
                QMessageBox.warning(self, "Gagal Menambah Sheet", str(exc))

        return bool(capture(_captured))

    def buka_dialog_pembayaran(self):
        """Satu dialog dua panel untuk mencatat dan melihat pembayaran invoice aktif."""
        no_invoice = str(self.no_invoice_aktif or "").strip().upper()
        if (
            self._sedang_menyimpan_invoice
            or self._pending_workbook_capture
            or self._pending_workbook_rename
        ):
            QMessageBox.information(
                self, "Penyimpanan Berlangsung",
                "Tunggu proses Simpan Workbook selesai sebelum membuka pembayaran.",
            )
            return False
        if not no_invoice:
            QMessageBox.information(
                self, "Invoice Belum Tersimpan",
                "Simpan Workbook terlebih dahulu sebelum membuka pembayaran.",
            )
            return False

        def _baca_data_pembayaran_terkini():
            pembaca_gabungan = getattr(
                db_service, "ambil_data_dialog_pembayaran_invoice", None,
            )
            if callable(pembaca_gabungan):
                paket = pembaca_gabungan(no_invoice)
                if not isinstance(paket, dict):
                    return None, []
                return paket.get("summary"), list(paket.get("payments") or [])
            summary = db_service.ambil_ringkasan_pembayaran_invoice(no_invoice)
            rows = db_service.ambil_pembayaran_invoice(no_invoice) or []
            return summary, list(rows)

        try:
            ringkasan_bayar, payments = _baca_data_pembayaran_terkini()
        except Exception as exc:
            QMessageBox.warning(
                self, "Pembayaran Tidak Dapat Dibuka",
                f"Data pembayaran {no_invoice} gagal dibaca dari database.\n\n{exc}",
            )
            return False
        if not ringkasan_bayar:
            QMessageBox.warning(
                self, "Invoice Tidak Ditemukan",
                f"Invoice {no_invoice} tidak ditemukan di database.",
            )
            return False

        dialog = QDialog(self)
        dialog.setWindowTitle(f"Pembayaran Invoice — {no_invoice}")
        dialog.setMinimumSize(900, 540)
        dialog.resize(1080, 620)

        root = QVBoxLayout(dialog)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        header = QLabel(f"INVOICE: {no_invoice}")
        header.setStyleSheet("font-size: 15px; font-weight: 700;")
        root.addWidget(header)

        # Dua panel memakai rasio tetap 35:65. Tidak ada handle splitter,
        # sehingga pengguna tidak dapat mengubah komposisi panel secara manual.
        panels_layout = QHBoxLayout()
        panels_layout.setContentsMargins(0, 0, 0, 0)
        panels_layout.setSpacing(10)

        # PANEL KIRI: ringkasan dan input pembayaran.
        # Gunakan QWidget biasa agar panel tidak dibungkus frame/judul
        # tambahan "Catat Pembayaran"; groupbox internal tetap dipertahankan.
        panel_input = QWidget(dialog)
        panel_input_layout = QVBoxLayout(panel_input)
        panel_input_layout.setContentsMargins(0, 0, 0, 0)
        panel_input_layout.setSpacing(9)

        ringkasan_box = QGroupBox("Ringkasan Tagihan")
        ringkasan_grid = QGridLayout(ringkasan_box)
        ringkasan_grid.setHorizontalSpacing(12)
        ringkasan_grid.setVerticalSpacing(7)
        lbl_total_value = QLabel("Rp -")
        # Tidak ada pembayaran merupakan nilai nol yang nyata, bukan nilai kosong.
        lbl_paid_value = QLabel("Rp 0")
        lbl_remaining_value = QLabel("Rp -")
        lbl_remaining_value.setStyleSheet("font-weight: 700; font-size: 14px;")
        for row, (caption, value_label) in enumerate((
            ("Total invoice", lbl_total_value),
            ("Sudah dibayar", lbl_paid_value),
            ("Sisa tagihan", lbl_remaining_value),
        )):
            ringkasan_grid.addWidget(QLabel(caption), row, 0)
            ringkasan_grid.addWidget(value_label, row, 1, Qt.AlignmentFlag.AlignRight)
        panel_input_layout.addWidget(ringkasan_box)

        form_box = QGroupBox("Bayar Cicil")
        form_grid = QGridLayout(form_box)
        form_grid.setColumnStretch(1, 1)

        txt_nominal = QLineEdit()
        txt_nominal.setPlaceholderText("contoh: 1.500.000")
        txt_nominal.setValidator(InvoiceCellValidator("currency", txt_nominal))
        txt_nominal.textChanged.connect(
            lambda _text=None, target=txt_nominal: format_input_ribuan_gaya_indonesia(target)
        )

        chk_lunasi_sisa = QCheckBox("Lunasi seluruh sisa tagihan")
        nominal_manual = {"text": ""}

        date_payment = QDateEdit(QDate.currentDate())
        date_payment.setCalendarPopup(True)
        date_payment.setDisplayFormat("dd/MM/yyyy")
        terapkan_style_kalender(date_payment, is_dark=self._tema_gelap_aktif())
        cmb_metode = QComboBox()
        # Tambahkan bank yang dipakai operasional tanpa menghilangkan pilihan
        # legacy (TRANSFER/TUNAI) agar pencatatan lama tetap konsisten.
        cmb_metode.addItems(["MANDIRI", "BCA", "CASH", "TUNAI", "LAINNYA"])
        txt_referensi = QLineEdit()
        txt_referensi.setPlaceholderText("Nomor referensi / bukti (opsional)")
        txt_catatan = QLineEdit()
        txt_catatan.setPlaceholderText("Catatan pembayaran (opsional)")

        form_fields = (
            ("Nominal", txt_nominal),
            ("Tanggal", date_payment),
            ("Metode", cmb_metode),
            ("Referensi", txt_referensi),
            ("Catatan", txt_catatan),
        )
        atur_tinggi_input(tuple(widget for _, widget in form_fields))
        for row, (caption, widget) in enumerate(form_fields):
            form_grid.addWidget(QLabel(caption), row, 0)
            form_grid.addWidget(widget, row, 1)
        form_grid.addWidget(chk_lunasi_sisa, len(form_fields), 0, 1, 2)
        panel_input_layout.addWidget(form_box)

        lbl_input_status = QLabel()
        lbl_input_status.setWordWrap(True)
        lbl_input_status.setStyleSheet("color: #667085;")
        panel_input_layout.addWidget(lbl_input_status)

        btn_save = QPushButton("Simpan Pembayaran")
        btn_save.setMinimumHeight(34)
        panel_input_layout.addWidget(btn_save)
        panel_input_layout.addStretch(1)

        # PANEL KANAN: riwayat transaksi, langsung terlihat saat dialog dibuka.
        panel_history = QGroupBox("Riwayat Pembayaran")
        panel_history_layout = QVBoxLayout(panel_history)
        panel_history_layout.setContentsMargins(10, 14, 10, 10)
        panel_history_layout.setSpacing(7)

        lbl_history_summary = QLabel("Belum ada transaksi pembayaran.")
        lbl_history_summary.setStyleSheet("color: #667085;")
        panel_history_layout.addWidget(lbl_history_summary)

        table_history = QTableWidget(0, 5, panel_history)
        table_history.setHorizontalHeaderLabels([
            "Tanggal", "Nominal", "Metode", "Referensi", "Catatan",
        ])
        table_history.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table_history.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table_history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table_history.setAlternatingRowColors(True)
        table_history.setWordWrap(False)
        table_history.verticalHeader().setVisible(False)
        table_history.horizontalHeader().setStretchLastSection(True)
        table_history.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table_history.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        table_history.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table_history.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        table_history.setColumnWidth(3, 125)
        dialog_styles = get_invoice_dialog_styles(
            get_fixed_font_sizes()["subtitle"],
            is_dark=self._tema_gelap_aktif(),
        )
        pasang_style_tabel(table_history, dialog_styles["table"])
        panel_history_layout.addWidget(table_history, 1)

        lbl_history_note = QLabel()
        lbl_history_note.setWordWrap(True)
        lbl_history_note.setStyleSheet("color: #667085; font-size: 11px;")
        panel_history_layout.addWidget(lbl_history_note)

        panel_input.setMinimumWidth(0)
        panel_history.setMinimumWidth(0)
        panels_layout.addWidget(panel_input, 35)
        panels_layout.addWidget(panel_history, 65)
        root.addLayout(panels_layout, 1)

        buttons = QHBoxLayout()
        buttons.addStretch()
        btn_close = QPushButton("Tutup")
        btn_close.clicked.connect(dialog.reject)
        buttons.addWidget(btn_close)
        root.addLayout(buttons)

        current_state = {"summary": ringkasan_bayar, "payments": list(payments)}
        payment_submit_state = {"in_flight": False}

        def _ubah_mode_pelunasan(checked):
            sisa = int((current_state.get("summary") or {}).get("sisa_tagihan") or 0)
            if checked:
                nominal_manual["text"] = txt_nominal.text()
                txt_nominal.setText(format_ke_rupiah(sisa))
                txt_nominal.setReadOnly(True)
                chk_lunasi_sisa.setText(
                    f"Lunasi seluruh sisa tagihan (Rp {format_ke_rupiah(sisa)})"
                )
            else:
                txt_nominal.setReadOnly(False)
                txt_nominal.setText(nominal_manual["text"])
                chk_lunasi_sisa.setText("Lunasi seluruh sisa tagihan")

        chk_lunasi_sisa.toggled.connect(_ubah_mode_pelunasan)

        def _isi_riwayat(rows, status):
            table_history.setRowCount(0)
            for payment in rows:
                values = list(payment or [])
                payment_id = str(values[0] or "") if len(values) > 0 else ""
                tanggal_raw = str(values[1] or "-") if len(values) > 1 else "-"
                tanggal = format_tanggal_ke_ui(tanggal_raw) or tanggal_raw
                nominal = int(values[2] or 0) if len(values) > 2 else 0
                metode = str(values[3] or "-") if len(values) > 3 else "-"
                referensi = str(values[4] or "-") if len(values) > 4 else "-"
                catatan = str(values[5] or "-") if len(values) > 5 else "-"
                created_at = str(values[6] or "") if len(values) > 6 else ""
                created_by_username = str(values[7] or "") if len(values) > 7 else ""
                created_by_name = str(values[8] or "") if len(values) > 8 else ""

                row = table_history.rowCount()
                table_history.insertRow(row)
                cell_values = (
                    tanggal,
                    f"Rp {format_ke_rupiah(nominal)}",
                    metode,
                    referensi,
                    catatan,
                )
                for column, value in enumerate(cell_values):
                    item = QTableWidgetItem(str(value))
                    if column == 1:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                        )
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, payment_id)
                    tooltip = []
                    if created_by_name or created_by_username:
                        tooltip.append(
                            "Dicatat oleh: " + (created_by_name or created_by_username)
                        )
                    if created_at:
                        tooltip.append("Waktu pencatatan: " + created_at)
                    if tooltip:
                        set_tooltip(item, "\n".join(tooltip))
                    table_history.setItem(row, column, item)

            jumlah = len(rows)
            total_paid = int((current_state.get("summary") or {}).get("total_dibayar") or 0)
            lbl_history_summary.setText(
                f"{jumlah} transaksi · Total dibayar Rp {format_ke_rupiah(total_paid)}"
                if jumlah else "Belum ada transaksi pembayaran."
            )
            if not rows and status == "LUNAS":
                lbl_history_note.setText(
                    "Invoice berstatus LUNAS dari pencatatan versi lama; rincian transaksi pembayaran belum tersedia."
                )
            else:
                lbl_history_note.setText(
                    "Arahkan kursor ke baris untuk melihat pengguna dan waktu pencatatan."
                    if rows else "Riwayat pembayaran akan tampil di panel ini."
                )
            if jumlah:
                table_history.scrollToBottom()

        def _terapkan_state_form(summary, dirty):
            status_db = str((summary or {}).get("status") or "").strip().upper()
            total = int((summary or {}).get("total_tagihan") or 0)
            paid = int((summary or {}).get("total_dibayar") or 0)
            remaining = int((summary or {}).get("sisa_tagihan") or 0)
            # Tanda strip dipakai untuk total/sisa ketika nominal Invoice belum
            # diisi. Nilai pembayaran nol tetap ditampilkan Rp 0 karena itu
            # merupakan hasil nyata: belum ada pembayaran yang tercatat.
            lbl_total_value.setText(
                f"Rp {format_ke_rupiah(total)}" if total > 0 else "Rp -"
            )
            lbl_paid_value.setText(f"Rp {format_ke_rupiah(paid)}")
            lbl_remaining_value.setText(
                f"Rp {format_ke_rupiah(remaining)}" if total > 0 else "Rp -"
            )

            # Saldo nol tidak otomatis berarti LUNAS. Invoice bernilai Rp0 dan
            # belum memiliki transaksi pembayaran harus tetap BELUM LUNAS;
            # admin perlu mengisi nominal di sheet dan menyimpan Workbook dulu.
            if total <= 0 and paid <= 0 and status_db in {"LUNAS", "CICILAN"}:
                status_db = "BELUM LUNAS"
            elif total <= 0 and paid > 0 and status_db in {"LUNAS", "BELUM LUNAS"}:
                status_db = "CICILAN"
            elif total > 0 and paid >= total:
                status_db = "LUNAS"
            elif paid > 0 and status_db not in {"LUNAS", "BATAL"}:
                status_db = "CICILAN"

            terminal = status_db in {"LUNAS", "BATAL"}
            can_add = not terminal and not dirty and total > 0
            form_box.setEnabled(can_add)
            btn_save.setEnabled(can_add)
            if terminal:
                lbl_input_status.setText(
                    "Invoice sudah LUNAS dan hanya dapat dilihat."
                    if status_db == "LUNAS"
                    else "Invoice tidak menerima pembayaran baru."
                )
            elif total <= 0:
                if paid > 0:
                    lbl_input_status.setText(
                        "Total Invoice belum memiliki nominal, tetapi sudah ada catatan pembayaran. "
                        "Periksa dan lengkapi total tagihan pada sheet sebelum melanjutkan."
                    )
                else:
                    lbl_input_status.setText(
                        "Total Invoice belum memiliki nominal. Isi nominal tagihan pada sheet, "
                        "lalu Simpan Workbook sebelum mencatat pembayaran."
                    )
            elif dirty:
                lbl_input_status.setText(
                    "Simpan perubahan Workbook terlebih dahulu sebelum mencatat pembayaran. "
                    "Riwayat tetap dapat dilihat."
                )
            else:
                lbl_input_status.setText(
                    "Centang pelunasan untuk mengisi seluruh sisa tagihan secara otomatis, "
                    "atau masukkan nominal cicilan secara manual."
                )
            return status_db, total, paid, remaining, terminal

        def _refresh_data(show_error=True):
            try:
                summary, rows = _baca_data_pembayaran_terkini()
                if not summary:
                    raise RuntimeError(f"Invoice {no_invoice} tidak ditemukan di database.")
            except Exception as exc:
                if show_error:
                    QMessageBox.warning(
                        dialog, "Gagal Memperbarui Pembayaran",
                        f"Ringkasan atau riwayat pembayaran gagal dibaca.\n\n{exc}",
                    )
                return None

            current_state["summary"] = summary
            current_state["payments"] = list(rows)
            status_ui = str(summary.get("status") or "").strip().upper()
            if status_ui:
                self.status_invoice_aktif = status_ui
                self._terapkan_status_persisten_invoice_aktif(status_ui)
                self._refresh_invoice_editor_title(dirty=self._dirty)
            _terapkan_state_form(summary, bool(self._dirty))
            _isi_riwayat(rows, status_ui)
            return summary

        def _simpan_pembayaran_dialog():
            if payment_submit_state["in_flight"]:
                return
            if self._dirty:
                _terapkan_state_form(current_state.get("summary"), True)
                return
            is_full = chk_lunasi_sisa.isChecked()
            try:
                nominal = (
                    int((current_state.get("summary") or {}).get("sisa_tagihan") or 0)
                    if is_full
                    else int(_parse_invoice_number(txt_nominal.text(), "currency"))
                )
            except (ValueError, TypeError) as exc:
                QMessageBox.warning(dialog, "Nominal Tidak Valid", str(exc))
                return
            if nominal <= 0:
                QMessageBox.warning(
                    dialog, "Nominal Tidak Valid",
                    "Nominal pembayaran harus lebih besar dari nol.",
                )
                return

            payment_submit_state["in_flight"] = True
            btn_save.setEnabled(False)
            try:
                sukses, hasil = db_service.catat_pembayaran_invoice(
                    no_invoice,
                    nominal,
                    date_payment.date().toString("yyyy-MM-dd"),
                    cmb_metode.currentText(),
                    txt_referensi.text().strip(),
                    txt_catatan.text().strip(),
                    lunasi_sisa=is_full,
                )
            except Exception as exc:
                sukses, hasil = False, str(exc)
            if not sukses:
                payment_submit_state["in_flight"] = False
                summary_refresh = _refresh_data(show_error=False)
                if summary_refresh is None:
                    form_box.setEnabled(False)
                    btn_save.setEnabled(False)
                    lbl_input_status.setText(
                        "Saldo belum berhasil diperbarui. Tutup lalu buka kembali dialog "
                        "Pembayaran sebelum mencoba lagi."
                    )
                else:
                    btn_save.setEnabled(form_box.isEnabled())
                QMessageBox.warning(dialog, "Pembayaran Tidak Tersimpan", str(hasil))
                return
            payment_submit_state["in_flight"] = False
            if not isinstance(hasil, dict):
                hasil = {}
            # Pembayaran sudah ter-commit di database. Kosongkan form
            # sekarang, sebelum operasi UI lain yang bisa gagal, agar
            # nominal yang sama tidak terkirim dua kali. Tombol tetap
            # nonaktif sampai _refresh_data di bawah mengaktifkannya lagi.
            sinyal_sebelumnya = chk_lunasi_sisa.blockSignals(True)
            try:
                chk_lunasi_sisa.setChecked(False)
            finally:
                chk_lunasi_sisa.blockSignals(sinyal_sebelumnya)
            nominal_manual["text"] = ""
            txt_nominal.clear()
            txt_referensi.clear()
            txt_catatan.clear()

            self.status_invoice_aktif = str(hasil.get("status") or "CICILAN").upper()
            sheet_id = str(self._active_workbook_sheet_id or "").strip()
            if sheet_id:
                meta = self._meta_sheet_aktif_dari_form(self._workbook_sheet_meta.get(sheet_id))
                meta.update({
                    "status": self.status_invoice_aktif,
                    "paid_total": int(hasil.get("paid_total") or 0),
                    "total_akhir": int(
                        hasil.get("total_tagihan") or self.total_invoice_aktif or meta.get("total_akhir") or 0
                    ),
                })
                self._workbook_sheet_meta[sheet_id] = meta
                self.tabel_item_invoice.set_invoice_sheet_meta(sheet_id, meta)

            self._set_invoice_lunas_locked(self.status_invoice_aktif == "LUNAS", dibatalkan=False)
            self._refresh_invoice_editor_title(dirty=self._dirty)
            self.load_histori_invoice()

            _refresh_data(show_error=True)
            jumlah = int(hasil.get("nominal") or nominal)
            lbl_input_status.setStyleSheet("color: #16803c; font-weight: 600;")
            lbl_input_status.setText(
                f"Pembayaran Rp {format_ke_rupiah(jumlah)} berhasil disimpan. "
                f"Status invoice sekarang {self.status_invoice_aktif}."
            )

        btn_save.clicked.connect(_simpan_pembayaran_dialog)
        status_awal_ui = str(ringkasan_bayar.get("status") or "").strip().upper()
        if status_awal_ui:
            self.status_invoice_aktif = status_awal_ui
            self._terapkan_status_persisten_invoice_aktif(status_awal_ui)
            self._refresh_invoice_editor_title(dirty=self._dirty)
        _terapkan_state_form(ringkasan_bayar, bool(self._dirty))
        _isi_riwayat(payments, status_awal_ui)
        # Dialog pembayaran berdiri sendiri, jadi perlu didaftarkan ke helper
        # input global agar QLineEdit/QDateEdit/QComboBox konsisten dengan tab.
        terapkan_style_input_global(dialog, self._tema_gelap_aktif())
        dialog.exec()
        return True

    # Wrapper kompatibilitas: pemanggil lama tetap membuka dialog gabungan.
    def buka_dialog_catat_pembayaran(self):
        return self.buka_dialog_pembayaran()

    def tampilkan_riwayat_pembayaran(self):
        return self.buka_dialog_pembayaran()

    def _hapus_kartu_histori_invoice(self):
        """Hapus widget kartu lama tanpa menyentuh Workbook yang sedang aktif."""
        for card in self._history_cards:
            self.layout_kartu_histori.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._history_cards.clear()

    @staticmethod
    def _format_waktu_terakhir_diubah(value):
        raw = str(value or "").strip()
        if not raw:
            return "—"
        normalized = raw.replace("T", " ")
        parts = normalized.split()
        tanggal = format_tanggal_ke_ui(parts[0]) if parts else ""
        tanggal = tanggal or (parts[0] if parts else raw)
        waktu = parts[1][:5] if len(parts) > 1 else ""
        return f"{tanggal} · {waktu}" if waktu else tanggal

    def _tambahkan_baris_histori_invoice(self, data):
        # Bentuk query: workbook_id, no_workbook, tanggal, client,
        # jumlah_sheet, total_tagihan, total_dibayar, sisa_tagihan, updated_at.
        workbook_id = str(data[0] or "") if len(data) > 0 else ""
        no_workbook = str(data[1] or "") if len(data) > 1 else ""
        tanggal_raw = str(data[2] or "") if len(data) > 2 else ""
        client = str(data[3] or "") if len(data) > 3 else ""
        jumlah_sheet = int(data[4] or 0) if len(data) > 4 else 0
        total = int(data[5] or 0) if len(data) > 5 else 0
        sisa = int(data[7] or 0) if len(data) > 7 else 0
        updated_raw = str(data[8] or "") if len(data) > 8 else ""

        total_display = f"Rp {format_ke_rupiah(total)}"
        sisa_display = f"Rp {format_ke_rupiah(sisa)}"
        updated_display = self._format_waktu_terakhir_diubah(updated_raw)
        searchable = " ".join((
            workbook_id, no_workbook, tanggal_raw, client,
            str(jumlah_sheet), total_display, sisa_display,
            updated_raw, updated_display,
        )).casefold()

        card = _InvoiceWorkbookHistoryCard(
            workbook_id=workbook_id,
            customer=client,
            invoice_count=jumlah_sheet,
            total_display=total_display,
            sisa_display=sisa_display,
            updated_display=updated_display,
            parent=self.wadah_kartu_histori,
        )
        card.search_text = searchable
        card.clicked.connect(self._on_kartu_histori_invoice_diklik)
        card.doubleClicked.connect(self._on_kartu_histori_invoice_double_clicked)
        card.contextMenuRequested.connect(self._on_context_menu_kartu_histori_invoice)
        # Sisipkan sebelum stretch agar kartu tetap menumpuk dari atas.
        self.layout_kartu_histori.insertWidget(
            max(0, self.layout_kartu_histori.count() - 1), card,
        )
        self._history_cards.append(card)
        return card

    def _pilih_kartu_histori_invoice(self, workbook_id):
        """Sorot kartu aktif berdasarkan ID internal Workbook."""
        workbook_id = str(workbook_id or "").strip()
        self._selected_history_workbook_id = workbook_id
        for card in self._history_cards:
            card.set_selected(card.workbook_id == workbook_id and bool(workbook_id))

    def _on_kartu_histori_invoice_diklik(self, workbook_id):
        self._pilih_kartu_histori_invoice(workbook_id)

    def _on_kartu_histori_invoice_double_clicked(self, workbook_id):
        workbook_id = str(workbook_id or "").strip()
        if workbook_id:
            self.load_workbook_invoice(workbook_id)

    def _on_context_menu_kartu_histori_invoice(self, workbook_id, global_position):
        workbook_id = str(workbook_id or "").strip()
        if not workbook_id:
            return
        self._pilih_kartu_histori_invoice(workbook_id)
        self._tampilkan_context_menu_histori_invoice(workbook_id, global_position)

    def mulai_ekspor_invoice(self):
        """Buka opsi ekspor arsip Invoice dari menu aplikasi."""
        if self._export_manager.is_running:
            QMessageBox.information(
                self, "Ekspor Invoice", "Ekspor Invoice sedang berjalan."
            )
            return

        try:
            customers = InvoiceExporter.ambil_daftar_customer(db_service)
        except Exception as error:
            QMessageBox.critical(
                self,
                "Ekspor Invoice",
                f"Gagal memuat daftar customer Invoice dari database:\n{error}",
            )
            return

        if not customers:
            QMessageBox.information(
                self,
                "Ekspor Invoice",
                "Belum ada Invoice tersimpan yang dapat diekspor.",
            )
            return

        default_documents = os.path.join(os.path.expanduser("~"), "Documents")
        dialog = InvoiceExportDialog(
            customers,
            default_directory=default_documents,
            parent=self,
        )
        if not dialog.exec():
            return

        options = dialog.get_options()
        selected_customer = options["customer"]
        directory = options["direktori"]
        if selected_customer == InvoiceExportDialog.SEMUA_CUSTOMER:
            export_customers = list(customers)
        else:
            selected_customer = str(selected_customer or "").strip().upper()
            export_customers = [selected_customer] if selected_customer in customers else []

        if not export_customers:
            QMessageBox.information(
                self,
                "Ekspor Invoice",
                "Customer yang dipilih tidak memiliki Invoice untuk diekspor.",
            )
            return

        file_targets = [
            InvoiceExporter.path_output(directory, customer)
            for customer in export_customers
        ]
        if not ExportDialogs.konfirmasi_timpa(
            self,
            file_targets,
            title="Timpa Arsip Invoice yang Ada?",
        ):
            return

        try:
            exporter = InvoiceExporter(
                db_service,
                directory,
                customers=export_customers,
                template_defaults=deepcopy(self.template_configs),
                company_info=self._muat_data_perusahaan(),
            )
            worker = ExportWorker(exporter.export)
            self._export_manager.start(
                worker,
                title="Ekspor Arsip Invoice",
                initial_message="Menyiapkan arsip Invoice...",
                maximum=0,
                cancellable=True,
                on_success=self._ekspor_invoice_selesai,
                on_error=self._ekspor_invoice_gagal,
            )
        except Exception as error:
            QMessageBox.critical(
                self,
                "Ekspor Invoice",
                f"Gagal menyiapkan ekspor Invoice:\n{error}",
            )

    def _ekspor_invoice_selesai(self, result):
        result = dict(result or {})
        files = list(result.get("files") or [])
        skipped = list(result.get("skipped_customers") or [])
        invoices = int(result.get("invoices") or 0)
        cancelled = bool(result.get("cancelled"))

        if not files:
            message = (
                "Ekspor dibatalkan sebelum workbook selesai dibuat."
                if cancelled
                else "Tidak ada Invoice tersimpan untuk customer yang dipilih."
            )
            if skipped:
                message += "\nCustomer tanpa Invoice: " + ", ".join(skipped)
            QMessageBox.information(self, "Ekspor Arsip Invoice", message)
            return

        status = (
            "Ekspor berhasil."
            if not cancelled
            else "Ekspor dihentikan. Workbook yang sudah selesai tetap disimpan."
        )
        file_names = [os.path.basename(path) for path in files]
        if len(file_names) > 20:
            daftar_file = "\n".join(file_names[:20])
            daftar_file += f"\n...dan {len(file_names) - 20} workbook lainnya."
        else:
            daftar_file = "\n".join(file_names)
        message = (
            f"{status}\n\n"
            f"Total customer/workbook: {len(files)}\n"
            f"Total Invoice: {invoices:,}\n\n"
            f"{daftar_file}"
        )
        if skipped:
            message += "\n\nCustomer tanpa Invoice: " + ", ".join(skipped)
        QMessageBox.information(self, "Ekspor Arsip Invoice", message)

    def _ekspor_invoice_gagal(self, message):
        QMessageBox.critical(
            self,
            "Ekspor Invoice Gagal",
            str(message or "Ekspor Invoice tidak dapat diselesaikan."),
        )

    @db_service.profile_performance("Invoice.load_history", threshold=0.05)
    def load_histori_invoice(self):
        keyword = self.txt_cari_invoice.text().strip()

        # Ambil dan validasi hasil lebih dahulu. Jika query gagal, histori
        # terakhir yang berhasil dimuat tetap terlihat pada panel kartu.
        keyword_query = format_tanggal_ke_db(keyword) if keyword else keyword
        try:
            data_histori = db_service.ambil_histori_invoice(
                limit=300, keyword=keyword_query
            )
            if not isinstance(data_histori, (list, tuple)):
                raise TypeError(
                    "Hasil histori Invoice harus berupa daftar, bukan None/tipe lain."
                )
            if any(not isinstance(data, (list, tuple)) for data in data_histori):
                raise TypeError("Ada baris histori Invoice dengan format data yang tidak valid.")
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Error Histori Invoice",
                f"Gagal memuat histori invoice:\n{exc}",
            )
            return False

        container = self.wadah_kartu_histori
        container.setUpdatesEnabled(False)
        try:
            self._hapus_kartu_histori_invoice()
            for data in data_histori:
                self._tambahkan_baris_histori_invoice(data)
            self._pilih_kartu_histori_invoice(self._selected_history_workbook_id)
            self._terapkan_tema_kartu_histori(self._tema_gelap_aktif())
        finally:
            container.setUpdatesEnabled(True)
            container.update()
            self.scroll_histori_invoice.viewport().update()

        self.filter_histori_invoice()
        return True

    @db_service.profile_performance("Invoice.search_history", threshold=0.025)
    def filter_histori_invoice(self, *_):
        keyword = self.txt_cari_invoice.text().strip().casefold()
        for card in self._history_cards:
            card.setVisible(bool(not keyword or keyword in card.search_text))

    def _terapkan_tema_kartu_histori(self, is_dark=None):
        """Tema setiap kartu mengikuti tema aktif aplikasi (gelap/terang)."""
        if is_dark is None:
            is_dark = self._tema_gelap_aktif()
        accent = self.palette().color(QPalette.ColorRole.Highlight).name()
        # Semua lapisan histori dibuat transparan agar hanya panel induk yang
        # menentukan warna permukaan. Item dipisahkan dengan garis tipis, bukan
        # kotak ber-background sendiri.
        self.scroll_histori_invoice.setStyleSheet("""
            QScrollArea#scrollHistoriWorkbookInvoice {
                background: transparent;
                border: none;
            }
            QScrollArea#scrollHistoriWorkbookInvoice QWidget#qt_scrollarea_viewport {
                background: transparent;
                border: none;
            }
            QWidget#wadahKartuHistoriWorkbook {
                background: transparent;
                border: none;
            }
        """)
        for card in self._history_cards:
            card.apply_theme(bool(is_dark), accent)
        self.scroll_histori_invoice.viewport().update()

    def _tampilkan_context_menu_histori_invoice(self, workbook_id, global_position):
        workbook_id = str(workbook_id or "").strip()
        if not workbook_id:
            return
        self._pilih_kartu_histori_invoice(workbook_id)
        menu = QMenu(self)
        action_buka = menu.addAction("Buka Workbook Invoice")
        dipilih = menu.exec(global_position)
        if dipilih == action_buka:
            self.load_workbook_invoice(workbook_id)

    def buka_invoice_dari_histori(self, workbook_id=None, *_):
        workbook_key = str(workbook_id or self._selected_history_workbook_id or "").strip()
        return self.load_workbook_invoice(workbook_key) if workbook_key else False

    def _proses_simpan_invoice_berlangsung(self, aksi):
        """True bila capture/simpan/rename async masih berjalan.

        Membuka workbook/invoice lain atau membuat invoice baru di tengah
        proses itu membuat callback simpan menerapkan hasil ke workbook
        yang salah, jadi aksi tersebut ditahan sampai proses selesai.
        """
        if not (
            getattr(self, "_sedang_menyimpan_invoice", False)
            or getattr(self, "_pending_workbook_capture", False)
            or getattr(self, "_pending_workbook_rename", False)
        ):
            return False
        QMessageBox.information(
            self, "Penyimpanan Berlangsung",
            f"Tunggu proses Simpan Workbook selesai sebelum {aksi}.",
        )
        return True

    def load_workbook_invoice(self, workbook_id):
        workbook_key = str(workbook_id or "").strip()
        if not workbook_key:
            return False
        if self._proses_simpan_invoice_berlangsung("membuka Workbook Invoice lain"):
            return False
        if not self._konfirmasi_buang_perubahan("membuka Workbook Invoice lain"):
            return False

        try:
            loaded = db_service.ambil_workbook_invoice(workbook_key)
            if not loaded:
                QMessageBox.warning(self, "Workbook Tidak Ditemukan", f"Workbook {workbook_key} tidak ditemukan.")
                return False
            workbook = loaded.get("workbook") or {}
            # State workbook aktif lama baru diganti setelah seluruh
            # metadata sheet berhasil dibangun di bawah. Bila validasi
            # gagal, penanda dirty lama tetap utuh sehingga perubahan
            # belum tersimpan tidak hilang tanpa peringatan.
            workbook_client_baru = " ".join(
                str(workbook.get("client") or "").strip().upper().split()
            )
            db_sheets = list(loaded.get("sheets") or [])
            snapshot = self._parse_meta_json(workbook.get("snapshot_json"))
            if not snapshot:
                # Kompatibilitas untuk invoice lama yang masih menyimpan snapshot
                # Univer di metadata_json per invoice, bukan pada induk workbook.
                for sheet in db_sheets:
                    old_meta = self._parse_meta_json(sheet.get("metadata_json"))
                    candidate = old_meta.get("univer_snapshot")
                    if isinstance(candidate, dict) and candidate:
                        snapshot = candidate
                        break

            order_ids = []
            try:
                raw_order = json.loads(workbook.get("sheet_order_json") or "[]")
                if isinstance(raw_order, list):
                    order_ids = [str(value) for value in raw_order if str(value or "").strip()]
            except (TypeError, ValueError, json.JSONDecodeError):
                order_ids = []

            sheets_by_id = {
                str(sheet.get("sheet_id") or ""): sheet
                for sheet in db_sheets
                if str(sheet.get("sheet_id") or "").strip()
            }
            snapshot_custom = snapshot.get("custom") if isinstance(snapshot.get("custom"), dict) else {}
            snapshot_sheet_meta = snapshot_custom.get("kargoInvoiceSheets")
            if not isinstance(snapshot_sheet_meta, dict):
                snapshot_sheet_meta = {}
            snapshot_sheet_order = snapshot.get("sheetOrder")
            if not order_ids and isinstance(snapshot_sheet_order, list):
                order_ids = [str(value) for value in snapshot_sheet_order if str(value or "").strip()]
            if not order_ids:
                order_ids = [str(sheet.get("sheet_id") or "") for sheet in db_sheets if sheet.get("sheet_id")]

            sheets_metadata = []
            sheet_meta_map = {}
            for index, sheet_id in enumerate(order_ids):
                sheet = sheets_by_id.get(sheet_id)
                if sheet:
                    invoice_meta = self._parse_meta_json(sheet.get("metadata_json"))
                    template_name = str(sheet.get("tipe_invoice") or "Standar")
                    template_config = invoice_meta.get("template_config")
                    snapshot_meta = dict(snapshot_sheet_meta.get(sheet_id) or {})
                    if not isinstance(template_config, dict):
                        template_config = snapshot_meta.get("template_config")
                    if not isinstance(template_config, dict):
                        template_config = self.template_configs.get(template_name)
                    if not isinstance(template_config, dict):
                        raise ValueError(
                            f"Template '{template_name}' untuk sheet '{sheet_id}' tidak tersedia. "
                            "Tidak ada template fallback otomatis."
                        )
                    template_config = deepcopy(template_config)
                    source_resi = invoice_meta.get("source_resi")
                    if not isinstance(source_resi, list):
                        source_resi = []
                    meta = snapshot_meta
                    meta.pop("notes", None)
                    # Sheet ini sudah menjadi bagian dari snapshot tersimpan.
                    # Penanda is_new_sheet tidak berlaku setelah proses restore.
                    meta.pop("is_new_sheet", None)
                    meta.update({
                        "no_invoice": str(sheet.get("no_invoice") or "").strip().upper(),
                        "status": str(sheet.get("status") or "DRAFT").strip().upper(),
                        "template_name": template_name,
                        "template_config": template_config,
                        "client": str(sheet.get("client") or workbook.get("client") or "").strip().upper(),
                        "tanggal": str(sheet.get("tanggal") or workbook.get("tanggal") or ""),
                        "jenis_pajak": str(sheet.get("jenis_pajak") or "NONPAJAK").strip().upper(),
                        "ship_to": str(invoice_meta.get("ship_to") or "").strip().upper(),
                        "payment_info": str(invoice_meta.get("payment_info") or "").strip().upper(),
                        "source_resi": source_resi,
                        "paid_total": int(sheet.get("paid_total") or 0),
                        "subtotal": int(sheet.get("subtotal") or 0),
                        "total_akhir": int(sheet.get("total_akhir") or 0),
                        "created_by_user_id": sheet.get("created_by_user_id"),
                        "created_by_username": sheet.get("created_by_username"),
                        "created_by_name": sheet.get("created_by_name"),
                    })
                    sheet_name = str(sheet.get("sheet_name") or meta.get("sheet_name") or f"Invoice {index + 1}")
                    meta["sheet_name"] = sheet_name
                    rows_metadata = []
                    for detail in sheet.get("details") or []:
                        data_row = self._parse_json_object(detail[0] if detail else None)
                        rows_metadata.append({
                            "id": str(data_row.get("__row_id__") or ""),
                            "hidden": data_row.get("__template_values__") if isinstance(data_row.get("__template_values__"), dict) else {},
                            "source": data_row.get("__source_resi__") if isinstance(data_row.get("__source_resi__"), dict) else None,
                        })
                else:
                    # Sheet DRAFT kosong disimpan di snapshot workbook, belum punya invoice_header.
                    meta = dict(snapshot_sheet_meta.get(sheet_id) or {})
                    meta.pop("notes", None)
                    meta.pop("is_new_sheet", None)
                    template_name = str(meta.get("template_name") or "Standar")
                    template_config = meta.get("template_config")
                    if not isinstance(template_config, dict):
                        template_config = self.template_configs.get(template_name)
                    if not isinstance(template_config, dict):
                        raise ValueError(
                            f"Template '{template_name}' untuk draft '{sheet_id}' tidak tersedia. "
                            "Tidak ada template fallback otomatis."
                        )
                    template_config = deepcopy(template_config)
                    meta.update({
                        "no_invoice": "",
                        "status": "DRAFT",
                        "template_name": template_name,
                        "template_config": template_config,
                        "client": str(meta.get("client") or workbook.get("client") or "").strip().upper(),
                        "tanggal": str(meta.get("tanggal") or workbook.get("tanggal") or ""),
                        "jenis_pajak": str(meta.get("jenis_pajak") or "NONPAJAK").strip().upper(),
                        "paid_total": 0,
                        "subtotal": 0,
                        "total_akhir": 0,
                        "sheet_name": str(meta.get("sheet_name") or f"Invoice {index + 1}"),
                    })
                    rows_metadata = []
                sheet_meta_map[sheet_id] = meta
                sheets_metadata.append({
                    "sheetId": sheet_id,
                    "sheetMeta": meta,
                    "rows": rows_metadata,
                })

            if not order_ids and not db_sheets:
                raise ValueError("Workbook tidak memiliki sheet invoice.")
            if not snapshot:
                # Fallback hanya untuk workbook legacy tanpa snapshot. Bangun sheet
                # pertama dari detail invoice yang tersimpan, lalu kaitkan id baru Univer.
                if not db_sheets:
                    raise ValueError("Snapshot Workbook tidak tersedia untuk dipulihkan.")
                first = db_sheets[0]
                invoice_meta = self._parse_meta_json(first.get("metadata_json"))
                header = (
                    first.get("client"), first.get("tipe_invoice"), first.get("jenis_pajak"),
                    first.get("status"), first.get("tanggal"), first.get("metadata_json"),
                    first.get("created_by_user_id"), first.get("created_by_username"),
                    first.get("created_by_name"),
                )
                self._workbook_mode_active = False
                self._workbook_dirty = False
                self._dirty_workbook_sheet_ids.clear()
                self._workbook_client_default = workbook_client_baru
                self._initial_workbook_pristine = False
                self._initial_placeholder_sheet_id = ""
                self._workbook_restore_sheet_ids = set(str(x) for x in order_ids)
                self._workbook_restore_pending = False
                self._workbook_clean_snapshot_signature = None
                self._workbook_clean_baseline_pending = False
                self.workbook_id_aktif = str(workbook.get("workbook_id") or "")
                self.no_workbook_aktif = str(workbook.get("no_workbook") or "")
                self._workbook_sheet_meta = sheet_meta_map
                self._active_workbook_sheet_id = str(first.get("sheet_id") or "")
                self._loading_invoice = True
                self._sedang_memuat_item = True
                try:
                    self._terapkan_header_invoice_loaded(str(first.get("no_invoice") or ""), header)
                    self._muat_detail_invoice(first.get("details") or [])
                    self._set_invoice_lunas_locked(
                        str(first.get("status") or "").upper() in {"LUNAS", "BATAL"},
                        dibatalkan=str(first.get("status") or "").upper() == "BATAL",
                    )
                finally:
                    self._sedang_memuat_item = False
                    self._loading_invoice = False
                self._workbook_mode_active = True
                self._workbook_dirty = False
                self._dirty = False
                self._workbook_edit_revision = 0
                self._pending_workbook_save_revision = 0

                def _attach_legacy_sheet(_payload=None):
                    def _captured(raw_payload):
                        try:
                            data = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                            active_id = str((data or {}).get("activeSheetId") or "")
                            if not active_id:
                                return
                            meta = dict(sheet_meta_map.get(str(first.get("sheet_id") or "")) or {})
                            meta["sheet_name"] = str((data.get("sheets") or [{}])[0].get("sheetName") or "Sheet 1")
                            self._active_workbook_sheet_id = active_id
                            self._workbook_sheet_meta = {active_id: meta}
                            self.tabel_item_invoice.set_invoice_sheet_meta(active_id, meta)
                        except Exception as exc:
                            logger.exception("[INVOICE-WORKBOOK] Legacy metadata attach failed.")

                    self.tabel_item_invoice.capture_workbook(_captured)

                QTimer.singleShot(100, _attach_legacy_sheet)
                self._refresh_invoice_editor_title(dirty=False)
                self.btn_catat_pembayaran.setEnabled(bool(self.no_invoice_aktif))
                self.btn_simpan_db.setEnabled(False)
                self.load_histori_invoice()
                return True

            active_id = str(snapshot_custom.get("kargoActiveSheetId") or "").strip()
            if active_id not in order_ids:
                active_id = order_ids[0]
            if not isinstance(snapshot.get("custom"), dict):
                snapshot["custom"] = {}
            snapshot["custom"]["kargoInvoiceSheets"] = sheet_meta_map
            snapshot["custom"]["kargoActiveSheetId"] = active_id

            self.workbook_id_aktif = str(workbook.get("workbook_id") or "")
            self.no_workbook_aktif = str(workbook.get("no_workbook") or "")
            self._workbook_client_default = workbook_client_baru
            self._dirty_workbook_sheet_ids.clear()
            self._workbook_mode_active = True
            self._workbook_dirty = False
            self._dirty = False
            self._initial_workbook_pristine = False
            self._initial_placeholder_sheet_id = ""
            self._active_workbook_sheet_id = active_id
            self._workbook_edit_revision = 0
            self._pending_workbook_save_revision = 0
            self._workbook_sheet_meta = sheet_meta_map
            restore_sheet_ids = set(str(item) for item in order_ids if str(item or "").strip())
            # Legacy snapshot dapat memakai sheet ID Univer lama yang berbeda
            # dari sheet_id hasil pemetaan database. Sertakan ID dari snapshot
            # dan metadata map supaya event restore tetap dikenali sebagai load,
            # bukan pembuatan sheet baru.
            raw_snapshot_order = snapshot.get("sheetOrder")
            if isinstance(raw_snapshot_order, list):
                restore_sheet_ids.update(
                    str(item) for item in raw_snapshot_order if str(item or "").strip()
                )
            restore_sheet_ids.update(
                str(item) for item in snapshot_sheet_meta.keys() if str(item or "").strip()
            )
            self._workbook_restore_sheet_ids = restore_sheet_ids
            self._workbook_restore_pending = True
            self._workbook_sheet_payment = {
                str(sheet.get("no_invoice") or ""): list(sheet.get("payments") or [])
                for sheet in db_sheets if str(sheet.get("no_invoice") or "").strip()
            }
            # Set identitas invoice aktif dari metadata database sebelum
            # restore Univer berjalan asinkron. Tombol Pembayaran jadi langsung
            # tersedia tanpa pengguna harus menekan Simpan Workbook terlebih dulu.
            active_meta = dict(sheet_meta_map.get(active_id) or {})
            active_no_invoice = str(active_meta.get("no_invoice") or "").strip().upper()
            active_status = str(active_meta.get("status") or "DRAFT").strip().upper()
            self.no_invoice_aktif = active_no_invoice or None
            self.status_invoice_aktif = active_status
            self.total_invoice_aktif = int(active_meta.get("total_akhir") or 0)
            self._created_by_name = str(
                active_meta.get("created_by_name") or active_meta.get("created_by_username") or ""
            ).strip()
            self._created_by_username = str(active_meta.get("created_by_username") or "").strip().upper()
            self._loading_invoice = True
            try:
                self.txt_client.setText(
                    str(active_meta.get("client") or workbook.get("client") or "").strip().upper()
                )
                with QSignalBlocker(self.txt_no_invoice):
                    self.txt_no_invoice.setText(active_no_invoice)
                self.txt_ship_to.setText(str(active_meta.get("ship_to") or "").strip().upper())
                self._payment_info_snapshot = str(active_meta.get("payment_info") or "").strip().upper()
                self._refresh_invoice_editor_title(dirty=False)
                self._set_invoice_lunas_locked(
                    active_status in {"LUNAS", "BATAL"},
                    dibatalkan=active_status == "BATAL",
                )
                self._dirty = False
                self._workbook_dirty = False
            finally:
                self._loading_invoice = False
            self.btn_catat_pembayaran.setEnabled(bool(active_no_invoice))
            # Baseline diambil dari snapshot pertama yang sudah dipulihkan oleh
            # Univer, bukan langsung dari JSON DB yang mungkin masih memakai ID
            # sheet legacy atau metadata sheet versi lama.
            self._workbook_clean_snapshot_signature = None
            self._workbook_clean_baseline_pending = True
            self.tabel_item_invoice.restore_univer_snapshot(snapshot, sheets_metadata)
            self._workbook_dirty = False
            self._dirty = False
            self.btn_simpan_db.setEnabled(False)
            self.load_histori_invoice()
            return True
        except Exception as exc:
            QMessageBox.critical(self, "Gagal Membuka Workbook", f"Workbook Invoice tidak dapat dibuka:\n{exc}")
            return False

    def _source_resi_yang_berubah(self):
        """Kembalikan Resi sumber yang revision-nya tidak lagi sama."""
        berubah = []
        for item in self._source_resi_dari_tabel():
            nomor = str(item.get("no_resi") or "").strip().upper()
            revision = item.get("revision")
            if not nomor or revision in (None, ""):
                continue
            kode_cabang = str(item.get("kode_cabang") or "").strip().upper()
            if not kode_cabang:
                berubah.append((nomor, revision, None, "kode cabang sumber tidak tersimpan"))
                continue
            cocok, revision_sekarang = db_service.cek_revision_resi(
                nomor, revision, kode_cabang
            )
            if not cocok:
                berubah.append((nomor, revision, revision_sekarang, "revision Resi berubah"))
        return berubah

    def _peringatkan_source_resi_berubah(self):
        berubah = self._source_resi_yang_berubah()
        if not berubah:
            return

        rincian = []
        for entri in berubah:
            nomor, lama, baru = entri[:3]
            alasan = entri[3] if len(entri) > 3 else "revision Resi berubah"
            tujuan = (
                "tidak dapat diverifikasi — " + alasan
                if alasan == "kode cabang sumber tidak tersimpan"
                else f"{baru if baru is not None else 'tidak ditemukan'} ({alasan})"
            )
            rincian.append(f"- {nomor}: revision {lama} -> {tujuan}")
        daftar = "\n".join(rincian)
        QMessageBox.warning(
            self,
            "Verifikasi Resi Sumber",
            "Invoice ini tetap dapat dilihat sebagai snapshot historis.\n\n"
            "Namun Invoice tidak dapat disimpan ulang sebelum data Resi "
            "berhasil diverifikasi kembali.\n\n"
            f"Resi yang perlu diperiksa:\n{daftar}",
        )

    def _terapkan_header_invoice_loaded(self, no_invoice, header):
        self._batalkan_preview_no_invoice()
        client, template_name, tax_name, status, date_text, metadata_text = header[:6]
        created_by_user_id = header[6] if len(header) > 6 else None
        created_by_username = header[7] if len(header) > 7 else None
        created_by_name = header[8] if len(header) > 8 else None
        metadata = self._parse_json_object(metadata_text)
        snapshot = metadata.get("univer_snapshot")
        self._pending_univer_snapshot = snapshot if isinstance(snapshot, dict) else None
        template_name = str(template_name or "Standar")
        tax_name = str(tax_name or "NONPAJAK")
        status = str(status or "DRAFT")

        self.no_invoice_aktif = no_invoice
        self._created_by_name = str(created_by_name or created_by_username or "").strip()
        self._created_by_username = str(created_by_username or "").strip().upper()
        self.status_invoice_aktif = status or "DRAFT"
        with QSignalBlocker(self.txt_no_invoice):
            self.txt_no_invoice.setText(str(no_invoice or "").upper())
        self.txt_client.setText(str(client or "").upper())
        self.txt_ship_to.setText(str(metadata.get("ship_to", "") or "").upper())
        # Pertahankan snapshot rekening pada invoice lama. Jika metadata lama
        # belum memiliki payment_info, isi dari pengaturan perusahaan saat ini.
        payment_info = str(metadata.get("payment_info", "") or "").strip().upper()
        self._payment_info_snapshot = (
            payment_info or self._payment_info_otomatis(tax_name)
        )
        raw_source_resi = metadata.get("source_resi", [])
        self._source_resi = [
            {
                "no_resi": str(item.get("no_resi") or "").strip().upper(),
                "kode_cabang": str(item.get("kode_cabang") or "").strip().upper() or None,
                "revision": item.get("revision"),
            }
            for item in raw_source_resi
            if isinstance(item, dict) and str(item.get("no_resi") or "").strip()
        ]
        self._invoice_dari_resi = bool(self._source_resi)
        self.cmb_pajak.setEnabled(not self._invoice_dari_resi)

        parsed_date = QDate.fromString(date_text or "", "yyyy-MM-dd")
        self.date_invoice.setDate(
            parsed_date if parsed_date.isValid() else QDate.currentDate(),
        )
        override = metadata.get("template_config")
        if isinstance(override, dict) and template_name not in self.template_configs:
            self.template_configs[template_name] = deepcopy(override)
            self._insert_template_combo_item(template_name)
        self._set_current_template_option(template_name)
        self.cmb_pajak.setCurrentText(tax_name or "NONPAJAK")
        self.current_template_override = deepcopy(override) if isinstance(override, dict) else None
        self.apply_template(preserve_rows=False)

    def _muat_detail_invoice(self, details):
        details = list(details or [])
        source_resi = [dict(item) for item in (self._source_resi or []) if isinstance(item, dict)]
        source_by_no = {}
        for source in source_resi:
            nomor = str(source.get("no_resi") or "").strip().upper()
            if nomor:
                source_by_no.setdefault(nomor, source)

        updates_sebelumnya = self.tabel_item_invoice.updatesEnabled()
        self.tabel_item_invoice.setUpdatesEnabled(False)
        try:
            with blokir_signal_sementara(self.tabel_item_invoice):
                self.tabel_item_invoice.setRowCount(0)
                for index, detail in enumerate(details):
                    row_data = self._parse_json_object(detail[0] if detail else None)
                    nomor_resi = str(
                        row_data.get("resi") or row_data.get("no_resi") or ""
                    ).strip().upper()
                    source_metadata = source_by_no.get(nomor_resi)
                    if source_metadata is None and not nomor_resi and len(source_resi) == len(details):
                        source_metadata = source_resi[index]
                    tersimpan = row_data.get("__source_resi__")
                    if isinstance(tersimpan, dict) and tersimpan.get("no_resi"):
                        # Pertahankan identitas rincian yang tersimpan.
                        if source_metadata:
                            gabungan = dict(source_metadata)
                            gabungan.update(tersimpan)
                            row_data["__source_resi__"] = gabungan
                    elif source_metadata:
                        row_data["__source_resi__"] = dict(source_metadata)
                    self._tambahkan_row_invoice(row_data)
                self._pastikan_baris_invoice()
        finally:
            self.tabel_item_invoice.setUpdatesEnabled(updates_sebelumnya)

    def _set_invoice_lunas_locked(self, locked, dibatalkan=False):
        self._invoice_lunas_locked = bool(locked)
        self._invoice_dibatalkan = bool(dibatalkan)
        fields = (
            self.txt_client,
            self.txt_ship_to,
            self.txt_no_invoice,
            self.date_invoice,
            self.cmb_tipe_invoice,
            self.cmb_pajak,
        )
        for widget in fields:
            widget.setEnabled(not locked)

        edit_buttons = (self.btn_ambil_resi,)
        for widget in edit_buttons:
            widget.setEnabled(not locked)

        self.tabel_item_invoice.set_mutation_locked(locked)
        if bool(getattr(self, "_workbook_mode_active", False)):
            self.btn_simpan_db.setEnabled(
                not self._sedang_menyimpan_invoice
                and not self._pending_workbook_rename
                and bool(self._dirty or self._workbook_dirty)
            )
        else:
            self.btn_simpan_db.setEnabled((not locked) and self._dirty)
        self._update_print_menu_state()

    def _terapkan_invoice_loaded(self, no_invoice, header, details):
        self._loading_invoice = True
        self._sedang_memuat_item = True
        try:
            self._terapkan_header_invoice_loaded(no_invoice, header)
            self._muat_detail_invoice(details)
            snapshot = getattr(self, "_pending_univer_snapshot", None)
            restore_snapshot = getattr(self.tabel_item_invoice, "restore_univer_snapshot", None)
            if snapshot and callable(restore_snapshot):
                restore_snapshot(snapshot)
            self._pending_univer_snapshot = None
            status_loaded = str(self.status_invoice_aktif or "").strip().upper()
            self._set_invoice_lunas_locked(
                status_loaded in {"LUNAS", "BATAL"},
                dibatalkan=status_loaded == "BATAL",
            )
            self._dirty = False
            self._refresh_invoice_editor_title(dirty=False)
            self.btn_simpan_db.setEnabled(False)
            self._update_print_menu_state()
        finally:
            self._sedang_memuat_item = False
            self._loading_invoice = False

    def load_invoice_by_no(self, no_invoice):
        no_invoice = str(no_invoice or "").strip().upper()
        if not no_invoice:
            return False
        if self._proses_simpan_invoice_berlangsung("membuka invoice lain"):
            return False
        # Nomor invoice tetap dapat dipakai sebagai pintasan pembuka, tetapi
        # konten dibuka melalui parent workbook agar sheet lain tidak hilang.
        workbook_id = db_service.ambil_workbook_id_untuk_invoice(no_invoice)
        if workbook_id:
            return self.load_workbook_invoice(workbook_id)
        if not self._konfirmasi_buang_perubahan("membuka invoice lain"):
            return False

        try:
            # Ambil dan validasi dulu; identitas workbook lama baru
            # dibersihkan setelah invoice tujuan dipastikan ada, agar
            # kegagalan membuka tidak membuat isi tabel lama tersimpan
            # sebagai invoice baru.
            header, details = db_service.ambil_invoice_by_no(no_invoice)
            if not header:
                QMessageBox.warning(
                    self,
                    "Invoice Tidak Ditemukan",
                    f"Invoice {no_invoice} tidak ditemukan.",
                )
                return False
            if len(header) < 6:
                raise ValueError("Format header invoice dari database tidak lengkap.")
            self.workbook_id_aktif = None
            self.no_workbook_aktif = None
            self._workbook_mode_active = False
            self._workbook_dirty = False
            self._dirty_workbook_sheet_ids.clear()
            self._workbook_client_default = ""
            self._active_workbook_sheet_id = ""
            self._workbook_sheet_meta = {}
            self._workbook_sheet_payment = {}
            self._workbook_edit_revision = 0
            self._pending_workbook_save_revision = 0
            self._initial_workbook_pristine = False
            self._workbook_restore_sheet_ids = set()
            self._workbook_restore_pending = False

            self._terapkan_invoice_loaded(no_invoice, header, details)
            self.hitung_ulang_total_tagihan()
            if str(self.status_invoice_aktif or "").strip().upper() != "BATAL":
                self._peringatkan_source_resi_berubah()
            return True
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Gagal membuka invoice:\n{exc}")
            return False

    def buat_invoice_baru(self):
        if self._proses_simpan_invoice_berlangsung("membuat invoice baru"):
            return False
        if self._editor_univer_belum_siap("membuat invoice baru"):
            return False
        if not self._konfirmasi_buang_perubahan("membuat invoice baru"):
            return False

        self._loading_invoice = True
        try:
            self.workbook_id_aktif = None
            self.no_workbook_aktif = None
            self._workbook_mode_active = False
            self._workbook_dirty = False
            self._dirty_workbook_sheet_ids.clear()
            self._workbook_client_default = ""
            self._active_workbook_sheet_id = ""
            self._workbook_sheet_meta = {}
            self._workbook_sheet_payment = {}
            self._workbook_edit_revision = 0
            self._pending_workbook_save_revision = 0
            self._workbook_clean_snapshot_signature = None
            self._workbook_clean_baseline_pending = False
            self._dirty_workbook_sheet_ids.clear()
            self._initial_workbook_pristine = True
            self._initial_placeholder_sheet_id = ""
            self._workbook_restore_sheet_ids = set()
            self._workbook_restore_pending = False
            self.no_invoice_aktif = None
            self._created_by_name = str(
                CURRENT_SESSION.get("nama_lengkap")
                or CURRENT_SESSION.get("username")
                or "ADMIN"
            ).strip()
            self._created_by_username = str(CURRENT_SESSION.get("username") or "ADMIN").strip().upper()
            self.status_invoice_aktif = "DRAFT"
            self.current_template_override = None
            clear_snapshot = getattr(self.tabel_item_invoice, "clear_univer_snapshot", None)
            if callable(clear_snapshot):
                clear_snapshot()
            self._pending_univer_snapshot = None
            reset_form_input_global(
                self.panel_kanan,
                reset_tanggal=True,
                fokus_ke=self.txt_client,
            )
            self.cmb_tipe_invoice.setCurrentText("Standar")
            self._invoice_dari_resi = False
            self._source_resi = []
            self._set_invoice_lunas_locked(False, dibatalkan=False)
            self.cmb_pajak.setEnabled(True)
            self.cmb_pajak.setCurrentText("NONPAJAK")
            self.apply_template(preserve_rows=False)
        finally:
            self._loading_invoice = False

        self._set_rekening_otomatis(tandai_perubahan=False)
        preview_nomor = self._generate_no_invoice()
        if preview_nomor:
            self.txt_no_invoice.setText(preview_nomor)
        self.hitung_ulang_total_tagihan()
        self._dirty = False
        self.btn_simpan_db.setEnabled(True)
        self.btn_catat_pembayaran.setEnabled(False)
        self._update_print_menu_state()
        self.lbl_title_editor.setText("DRAFT WORKBOOK INVOICE")
        return True

    def _confirm_clear_table(self):
        if self._invoice_lunas_locked:
            return
        answer = QMessageBox.question(
            self,
            "Bersihkan Tabel",
            "Kosongkan seluruh item pada invoice?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.tabel_item_invoice.clear_all_rows()

    # PREVIEW DAN PDF

    @staticmethod
    def _parse_json_object(value):
        if isinstance(value, dict):
            return deepcopy(value)
        if value is None or str(value).strip() == "":
            return {}
        try:
            parsed = json.loads(str(value))
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}

    @staticmethod
    def _esc(value):
        return html.escape(
            str(value if value is not None else ""),
            quote=True,
        )

    @staticmethod
    def _font_family_aplikasi() -> str:
        app = QApplication.instance()
        if app is None:
            return "sans-serif"
        nama_font = str(app.font().family() or "").strip()
        return nama_font or "sans-serif"

    @classmethod
    def _font_family_css(cls) -> str:
        return (
            cls._font_family_aplikasi()
            .replace("\\", "\\\\")
            .replace('"', '\\"')
        )

    def _visible_rows(self):
        rows = []
        for row in range(self.tabel_item_invoice.rowCount()):
            data = {}
            for column_index, column in enumerate(self.active_columns):
                item = self.tabel_item_invoice.item(row, column_index)
                value = item.text().strip() if item else ""
                if column.get("type", "text") == "text":
                    value = value.upper()
                data[column["key"]] = value
            if any(data.values()):
                rows.append(data)
        return rows

    def _konteks_header_html_invoice(self):
        invoice_number = self.no_invoice_aktif or self.txt_no_invoice.text().strip() or "DRAFT"
        client = self.txt_client.text().strip().upper() or "-"
        ship_to = self.txt_ship_to.text().strip().upper() or "-"
        date_text = self.date_invoice.locale().toString(
            self.date_invoice.date(), "dd MMMM yyyy"
        )
        payment = str(self._payment_info_snapshot or "").strip().upper()
        data_perusahaan = self._muat_data_perusahaan()

        nama_perusahaan = (
            str(data_perusahaan.get("nama_perusahaan", "")).strip()
            or "PT KARGO EKSPEDISI"
        )
        alamat = str(data_perusahaan.get("alamat_perusahaan", "")).strip()
        telp = str(data_perusahaan.get("telp_perusahaan", "")).strip()
        logo_html = (
            str(data_perusahaan.get("logo_text_html", "")).strip()
            or self._esc(nama_perusahaan)
        )
        default_signer = str(
            self._created_by_name
            or self._created_by_username
            or CURRENT_SESSION.get("nama_lengkap")
            or CURRENT_SESSION.get("username", "")
            or "ADMIN"
        ).strip() or "ADMIN"

        bagian_alamat = []
        if alamat:
            bagian_alamat.append(self._esc(alamat).replace("\n", "<br>"))
        if telp:
            bagian_alamat.append(f"Telp. {self._esc(telp)}")

        kota_tanda_tangan = str(
            data_perusahaan.get("kota_tanda_tangan", "")
        ).strip()
        tempat_tanggal = (
            f"{self._esc(kota_tanda_tangan)}, {self._esc(date_text)}"
            if kota_tanda_tangan
            else self._esc(date_text)
        )

        signer = default_signer.upper()
        return {
            "invoice_number": invoice_number,
            "client": client,
            "ship_to": ship_to,
            "date_text": date_text,
            "payment": payment,
            "layout_type": self.active_template.get("layout", "standard"),
            "nama_perusahaan": nama_perusahaan,
            "logo_html": logo_html,
            "alamat_lengkap": "<br>".join(bagian_alamat) or "-",
            "tempat_tanggal": tempat_tanggal,
            "signer": signer,
        }

    def _headers_html_invoice(self):
        total_width = sum(
            max(int(column.get("width", 100)), 1)
            for column in self.active_columns
        ) or 1
        return "".join(
            f'<th style="width:{(max(int(column.get("width", 100)), 1) / total_width) * 100:.2f}%">'
            f'{self._esc(column.get("title", ""))}</th>'
            for column in self.active_columns
        )

    def _body_html_invoice(self, rows):
        body_lines = []
        center_keys = {
            "no",
            "package",
            "quantity",
            "weight",
            "volume",
            "ship_date",
        }
        for row_data in rows:
            cells = []
            for column in self.active_columns:
                key = column["key"]
                value = row_data.get(key, "")
                data_type = column.get("type", "text")
                is_accounting_column = (
                    data_type == "currency"
                    and bool(re.match(r"^(ONGKIR|TARIF)\b", str(column.get("title", "")).strip(), re.IGNORECASE))
                )
                if data_type == "currency":
                    cls = "num"
                elif data_type in {"integer", "decimal"} or key in center_keys:
                    cls = "center"
                else:
                    cls = ""
                if data_type == "currency" and value:
                    parsed = int(_parse_invoice_number(value, "currency"))
                    value = format_ke_rupiah(parsed) if parsed else value
                if is_accounting_column and value:
                    amount_text = re.sub(r"^Rp\s*", "", str(value).strip(), flags=re.IGNORECASE)
                    cells.append(
                        '<td class="accounting"><div class="accounting-cell">'
                        f'<span class="accounting-currency">Rp</span>'
                        f'<span class="accounting-amount">{self._esc(amount_text)}</span>'
                        '</div></td>'
                    )
                else:
                    cells.append(f'<td class="{cls}">{self._esc(value)}</td>')
            body_lines.append("<tr>" + "".join(cells) + "</tr>")

        if not body_lines:
            body_lines.append(
                f'<tr><td colspan="{max(len(self.active_columns), 1)}" class="empty">Belum ada item</td></tr>',
            )
        return "".join(body_lines)

    def _party_header_html_invoice(self, layout_type, client, ship_to):
        if layout_type == "logistics":
            return f"""
                    <table class="party single">
                        <tr><th>TO :</th><td>{self._esc(client)}</td></tr>
                    </table>
                """
        return f"""
                    <table class="party">
                        <tr>
                            <th>BILL TO</th>
                            <th>SHIP TO</th>
                        </tr>
                        <tr>
                            <td>{self._esc(client)}</td>
                            <td>{self._esc(ship_to)}</td>
                        </tr>
                    </table>
                """

    @staticmethod
    def _style_html_invoice(font_family_css):
        return f"""
        @page {{ size: A4; margin: 8mm; }}
        * {{ box-sizing: border-box; }}
        html, body {{ margin: 0; padding: 0; width: 100%; }}
        body {{ font-family: "{font_family_css}"; color: #000; font-size: 8.5pt; font-weight: normal; line-height: 1.15; margin: 0; }}
        .page {{ width: 100%; margin: 0; padding: 0; }}

        .company {{ width: 100%; border: none; border-collapse: collapse; table-layout: fixed; margin-bottom: 2px; }}
        .company td {{ padding: 0 6px 4px 6px; vertical-align: top; border: none; }}
        .brand, .brand * {{ font-family: "{font_family_css}" !important; font-size: 14pt !important; line-height: 1 !important; font-weight: bold; }}
        .brand {{ color: #1747a6; }} .logo-kargo {{ color: #e00000; }}
        .company-name {{ font-size: 8.5pt; font-weight: bold; }}
        .address {{ text-align: right; font-size: 7.5pt; line-height: 1.2; }}

        .invoice-title {{ border: 1px solid #000; text-align: center; padding: 2px 4px; }}
        .invoice-title .title {{ font-size: 10.5pt; line-height: 1.1; font-weight: bold; }}
        .invoice-title .number {{ font-size: 8pt; margin-top: 1px; font-weight: normal; }}

        .party {{ width: 100%; border-collapse: collapse; margin: 0; table-layout: fixed; }}
        .party th, .party td {{ border: 1px solid #000; padding: 3px 5px; }}
        .party th {{ background: transparent; text-align: center; font-size: 8pt; font-weight: bold; }}
        .party td {{ text-align: center; font-size: 8.5pt; font-weight: normal; }}
        .party.single th {{ width: 45px; text-align: left; }}
        .party.single td {{ text-align: left; font-size: 9pt; font-weight: bold; }}

        .items {{ width: 100%; border-collapse: collapse; table-layout: fixed; margin: 0; }}
        .items th {{ border: 1px solid #000; background: transparent; padding: 2px 3px; text-align: center; vertical-align: middle; font-size: 7.5pt; line-height: 1.1; font-weight: bold; }}
        .items td {{ border: 1px solid #000; padding: 2px 3px; vertical-align: top; font-size: 8pt; line-height: 1.15; font-weight: normal; word-wrap: break-word; }}
        .items .num {{ text-align: right; white-space: nowrap; }}
        .items .accounting {{ text-align: initial; white-space: nowrap; }}
        .items .accounting-cell {{ display: flex; align-items: center; justify-content: space-between; gap: 3px; white-space: nowrap; }}
        .items .accounting-currency {{ text-align: left; }}
        .items .accounting-amount {{ text-align: right; margin-left: auto; }}
        .items .center {{ text-align: center; white-space: nowrap; }}
        .items .empty {{ text-align: center; color: #777; padding: 10px; }}

        .bottom {{ width: 100%; border-collapse: collapse; margin: 0; table-layout: fixed; }}
        .bottom > tbody > tr > td {{ vertical-align: top; }}
        .payment {{ width: 65%; padding: 4px; font-size: 8pt; line-height: 1.25; font-weight: normal; }}
        .total-container {{ width: 35%; padding: 0; }}
        .totals {{ width: 100%; border-collapse: collapse; }}
        .totals td {{ border: 1px solid #000; padding: 3px 5px; font-size: 8.5pt; }}
        .totals .label {{ text-align: right; font-weight: bold; }}
        .totals .value {{ text-align: right; white-space: nowrap; font-weight: normal; }}
        .totals .grand {{ font-size: 10.5pt; line-height: 1.1; font-weight: bold; }}

        .signature {{ margin-top: 7px; text-align: right; padding-right: 8px; font-size: 8pt; line-height: 1.2; }}
        .signature .space {{ height: 38px; }}
        .signature .name {{ font-size: 8.5pt; font-weight: bold; text-decoration: underline; }}
    """

    def _render_invoice_html(
        self,
        context,
        headers_html,
        body_html,
        party_header,
        subtotal,
        tax_name,
        tax_value,
    ):
        payment = context["payment"]
        payment_html = self._esc(payment).replace("\n", "<br>") if payment else "-"
        style_html = self._style_html_invoice(self._font_family_css())
        if self._kelas_pajak_invoice(tax_name) == "NONPAJAK":
            totals_rows_html = (
                '<tr><td class="label grand">TOTAL</td>'
                f'<td class="value grand">Rp {format_ke_rupiah(self.total_invoice_aktif)}</td></tr>'
            )
        else:
            totals_rows_html = (
                f'<tr><td class="label">SUB TOTAL</td><td class="value">Rp {format_ke_rupiah(subtotal)}</td></tr>'
                f'<tr><td class="label">{self._esc(tax_name)}</td><td class="value">Rp {format_ke_rupiah(tax_value)}</td></tr>'
                f'<tr><td class="label grand">TOTAL</td><td class="value grand">Rp {format_ke_rupiah(self.total_invoice_aktif)}</td></tr>'
            )
        return f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"><style>{style_html}</style></head>
    <body><div class="page">
    <table class="company"><tr>
    <td><span class="brand">{context["logo_html"]}</span><br><span class="company-name">{self._esc(context["nama_perusahaan"])}</span></td>
    <td class="address">{context["alamat_lengkap"]}</td>
    </tr></table>
    <div class="invoice-title"><div class="title">INVOICE</div><div class="number">No. {self._esc(context["invoice_number"])}</div></div>
    {party_header}
    <table class="items"><thead><tr>{headers_html}</tr></thead><tbody>{body_html}</tbody></table>
    <table class="bottom"><tr>
    <td class="payment"><b>PAYMENT INFO</b><br>{payment_html}</td>
    <td class="total-container"><table class="totals">
    {totals_rows_html}
    </table></td>
    </tr></table>
    <div class="signature">{context["tempat_tanggal"]}<div class="space"></div><div class="name">{self._esc(context["signer"])}</div></div>
    </div></body>
    </html>
            """

    def build_invoice_html(self):
        self.hitung_ulang_total_tagihan()
        context = self._konteks_header_html_invoice()
        rows = self._visible_rows()
        headers_html = self._headers_html_invoice()
        body_html = self._body_html_invoice(rows)
        subtotal = sum(item["nominal"] for item in self.ambil_data_item_invoice())
        tax_name = self.cmb_pajak.currentText()
        tax_value = self.total_invoice_aktif - subtotal
        party_header = self._party_header_html_invoice(
            context["layout_type"],
            context["client"],
            context["ship_to"],
        )
        return self._render_invoice_html(
            context,
            headers_html,
            body_html,
            party_header,
            subtotal,
            tax_name,
            tax_value,
        )

    @staticmethod
    def _teks_pdfmake(value):
        """Ubah fragmen teks/HTML kecil dari konteks Invoice menjadi teks biasa."""
        text_value = str(value or "")
        text_value = re.sub(r"<br\s*/?>", "\n", text_value, flags=re.IGNORECASE)
        text_value = re.sub(r"</(div|p|tr|li)>\s*<", "\n<", text_value, flags=re.IGNORECASE)
        text_value = re.sub(r"<[^>]*>", "", text_value)
        return html.unescape(text_value).strip()

    def _invoice_pdfmake_context(self):
        """Bangun konteks non-grid agar PDF Univer tetap memuat identitas Invoice."""
        self.hitung_ulang_total_tagihan()
        context = self._konteks_header_html_invoice()
        company = self._muat_data_perusahaan()
        subtotal = sum(item["nominal"] for item in self.ambil_data_item_invoice())
        tax_value = int(self.total_invoice_aktif) - int(subtotal)
        company_name = str(company.get("nama_perusahaan", "")).strip() or context["nama_perusahaan"]

        return {
            "invoice_number": context["invoice_number"],
            "client": context["client"],
            "ship_to": context["ship_to"],
            "layout_type": context["layout_type"],
            "company_name": company_name,
            # Logo tersimpan sebagai fragmen HTML pada konfigurasi lama; PDFMake
            # menerima teks biasa agar markup tidak bocor ke isi PDF.
            "logo_text": self._teks_pdfmake(context["logo_html"]) or company_name,
            "company_address": str(company.get("alamat_perusahaan", "")).strip(),
            "company_phone": str(company.get("telp_perusahaan", "")).strip(),
            "payment": context["payment"],
            "date_text": context["date_text"],
            "place_date": self._teks_pdfmake(context["tempat_tanggal"]),
            "signer": context["signer"],
            "subtotal_text": f"Rp {format_ke_rupiah(subtotal)}",
            "tax_name": self.cmb_pajak.currentText(),
            "tax_text": f"Rp {format_ke_rupiah(tax_value)}",
            "total_text": f"Rp {format_ke_rupiah(self.total_invoice_aktif)}",
        }

    def _generate_pdfmake_invoice(self, action, page_setup=None, suggested_name=None):
        """Generate the active Univer worksheet as a PDF through pdfmake.

        Keep the Invoice on the Univer/pdfmake route whenever the wrapper
        exposes generate_pdf. If the WebView/grid is not ready, show diagnostics
        instead of silently opening the legacy HTML preview.
        """
        container = getattr(self, "tabel_item_invoice", None)
        generator = getattr(container, "generate_pdf", None)
        web_view = getattr(container, "_view", None)
        is_univer_hosted = bool(getattr(container, "_using_univer", False))
        grid_ready = bool(getattr(container, "_grid_ready", False))
        web_ready = bool(getattr(container, "_web_ready", False))

        # InvoiceSheetContainer exposes generate_pdf even while its WebView is
        # starting. Once this method exists, keep the Invoice on the Univer PDF
        # route; do not silently switch to the legacy QTextDocument preview.
        if not callable(generator):
            return False

        if not is_univer_hosted or not grid_ready or not web_ready:
            last_error = str(getattr(container, "_last_error", "") or "(tidak ada error JavaScript yang tercatat)")
            details = (
                "Preview PDF Univer belum dapat dijalankan karena editor belum siap.\n\n"
                f"WebView dibuat: {'Ya' if web_view is not None else 'Tidak'}\n"
                f"Univer aktif: {'Ya' if is_univer_hosted else 'Tidak'}\n"
                f"WebChannel siap: {'Ya' if web_ready else 'Tidak'}\n"
                f"Grid siap: {'Ya' if grid_ready else 'Tidak'}\n\n"
                f"Error terakhir: {last_error}\n\n"
                "Preview HTML lama tidak dibuka otomatis agar hasil cetak tidak berbeda dari worksheet Univer."
            )
            QMessageBox.warning(self, "Univer Belum Siap", details)
            return True

        setup = page_setup or muat_page_setup()
        safe_name = str(
            suggested_name
            or self.no_invoice_aktif
            or self.txt_no_invoice.text().strip()
            or "invoice_draft"
        )

        def _on_pdf_ready(pdf_bytes, error_message):
            if error_message:
                QMessageBox.critical(
                    self,
                    "PDF Invoice",
                    f"Gagal membuat PDF dari worksheet Univer:\n{error_message}",
                )
                return
            if not pdf_bytes:
                QMessageBox.warning(self, "PDF Invoice", "Renderer tidak menghasilkan file PDF.")
                return

            if action == "preview":
                def _regenerate_preview(new_setup, ready_callback, progress_callback=None):
                    """Buat ulang PDF dari workbook aktif setelah Page Setup diubah."""
                    try:
                        fresh_invoice_data = self._invoice_pdfmake_context()
                        # generate_pdf() passes the page setup and invoice data
                        # directly to kargoGeneratePdf; avoid running the separate
                        # page-break recalculation before its WebEngine preflight.
                        return generator(
                            new_setup,
                            ready_callback,
                            fresh_invoice_data,
                            progress_callback=progress_callback,
                        )
                    except Exception as exc:
                        ready_callback(None, str(exc))
                        return True

                # Aksi output hanya tersedia setelah nomor invoice resmi diterbitkan
                # (invoice pernah disimpan minimal sekali). Status dirty tidak boleh
                # mematikan Cetak/Simpan PDF/Share WA untuk invoice yang sudah terbit:
                # PDF tetap memakai snapshot worksheet aktif, termasuk perubahan lokal.
                # Nomor preview pada txt_no_invoice tidak dihitung sebagai nomor resmi.
                invoice_number_issued = bool(
                    str(getattr(self, "no_invoice_aktif", "") or "").strip()
                )
                invoice_cancelled = bool(
                    getattr(self, "_invoice_dibatalkan", False)
                )
                can_output = invoice_number_issued and not invoice_cancelled
                if invoice_cancelled:
                    actions_disabled_reason = (
                        "Invoice BATAL tidak dapat dicetak, disimpan sebagai PDF, atau dibagikan."
                    )
                elif not invoice_number_issued:
                    actions_disabled_reason = (
                        "Nomor invoice resmi belum diterbitkan. Simpan invoice terlebih dahulu "
                        "untuk mengaktifkan Cetak, Simpan PDF, dan Share WA."
                    )
                else:
                    actions_disabled_reason = ""
                dialog = InvoicePdfPreviewDialog(
                    pdf_bytes,
                    safe_name,
                    page_setup=setup,
                    parent=self,
                    regenerate_callback=_regenerate_preview,
                    actions_enabled=can_output,
                    actions_disabled_reason=actions_disabled_reason,
                )
                dialog.exec()
            elif action == "save":
                output_path = simpan_pdfmake_bytes(pdf_bytes, safe_name, self)
                if output_path:
                    QMessageBox.information(
                        self,
                        "Export PDF",
                        f"Invoice berhasil disimpan:\n{output_path}",
                    )
            elif action == "print":
                cetak_pdfmake_bytes(pdf_bytes, self, setup)

        try:
            invoice_data = self._invoice_pdfmake_context()
        except Exception as exc:
            QMessageBox.critical(
                self,
                "PDF Invoice",
                f"Gagal menyiapkan informasi Invoice untuk PDF:\n{exc}",
            )
            return True

        try:
            started = generator(setup, _on_pdf_ready, invoice_data)
        except Exception as exc:
            QMessageBox.critical(self, "PDF Invoice", f"Gagal memulai renderer PDF Univer:\n{exc}")
            return True

        # Once the Univer generator was invoked, the request is handled even
        # when it reports a failure through the callback. Never fall through to
        # the legacy HTML preview after entering the Univer PDF route.
        return True

    def tampilkan_preview(self):
        if self._invoice_dibatalkan:
            QMessageBox.information(self, "Invoice BATAL", "Invoice BATAL hanya tersedia sebagai arsip dan tidak dapat dipreview sebagai tagihan aktif.")
            return
        if not self._validasi_data_invoice():
            return
        default_name = self.no_invoice_aktif or self.txt_no_invoice.text().strip() or "invoice_draft"
        if self._generate_pdfmake_invoice("preview", muat_page_setup(), default_name):
            return
        html_content = self.build_invoice_html()

        tampilkan_preview_invoice(
            html_content=html_content,
            suggested_name=default_name,
            parent=self,
            page_setup=muat_page_setup(),
        )

    def atur_page_setup(self):
        """Buka dialog Page Setup dan simpan preferensi cetak Invoice."""
        dialog = InvoicePageSetupDialog(muat_page_setup(), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            setup = simpan_page_setup(dialog.page_setup())
            container = getattr(self, "tabel_item_invoice", None)
            setter = getattr(container, "set_page_setup", None)
            if callable(setter):
                try:
                    setter(setup, self._invoice_pdfmake_context())
                except Exception:
                    setter(setup, {"layout_type": "standard"})

    def cetak_pdf(self):
        if self._invoice_dibatalkan:
            QMessageBox.information(self, "Invoice BATAL", "Invoice BATAL hanya tersedia sebagai arsip dan tidak dapat diekspor sebagai tagihan aktif.")
            return
        if not self._validasi_data_invoice():
            return
        default_name = self.no_invoice_aktif or self.txt_no_invoice.text().strip() or "invoice_draft"
        if self._generate_pdfmake_invoice("save", muat_page_setup(), default_name):
            return
        html_content = self.build_invoice_html()

        simpan_invoice_pdf(
            html_content=html_content,
            suggested_name=default_name,
            parent=self,
            page_setup=muat_page_setup(),
        )

    def cetak_langsung(self, tipe_kertas):
        if self._invoice_dibatalkan:
            QMessageBox.information(self, "Invoice BATAL", "Invoice BATAL hanya tersedia sebagai arsip dan tidak dapat dicetak sebagai tagihan aktif.")
            return
        if not self._validasi_data_invoice():
            return

        setup = page_setup_untuk_kertas(tipe_kertas, muat_page_setup())
        if self._generate_pdfmake_invoice("print", setup):
            return
        html_content = self.build_invoice_html()
        cetak_invoice_langsung(
            html_content=html_content,
            parent=self,
            page_setup=setup,
        )

    def info_fitur_cetak(self):
        """Alias kompatibilitas untuk satu alur cetak berbasis Preview."""
        self.tampilkan_preview()

    # TEMA

    def _tema_gelap_aktif(self):
        window = self.window()
        return bool(
            window
            and hasattr(window, "current_theme")
            and window.current_theme == "dark"
        )

    @staticmethod
    def _dapatkan_style_invoice_statis(is_dark):
        ukuran = get_fixed_font_sizes()
        return konversi_style_font_ke_point(get_invoice_styles(
            is_dark,
            ukuran["body"],
            ukuran["body_small"],
            ukuran["body"],
            ukuran["display"],
        ))

    def _terapkan_tema_statis_invoice(self, is_dark, styles):
        self.lbl_title_histori.setStyleSheet(styles["lbl_title_histori"])
        self.lbl_title_editor.setStyleSheet(styles["lbl_title_editor"])
        self.lbl_subtotal.setStyleSheet(styles["lbl_subtotal"])
        self.lbl_pajak_nominal.setStyleSheet(styles["lbl_subtotal"])
        terapkan_style_kalender(
            self.date_invoice,
            is_dark=is_dark,
        )

        for button in self.findChildren(QPushButton):
            if button in (
                self.btn_workbook_baru,
                self.btn_ambil_resi,
                self.btn_simpan_db,
                self.btn_cetak,
                self.btn_catat_pembayaran,
            ):
                # Biarkan QDarkTheme menentukan tampilan tombol-tombol utama.
                button.setStyleSheet("")
                continue
            button.setStyleSheet(styles["button_default"])
        terapkan_style_input_global(self, is_dark)

        # Terapkan aksen hanya pada QLabel nominal (teks Rp ...), bukan caption.
        # Diletakkan setelah style global agar tidak tertimpa saat tema diperbarui.
        self.lbl_total_caption.setStyleSheet(
            "QLabel { font-size: 13pt; font-weight: normal; }"
        )
        self.lbl_total_tagihan.setStyleSheet(
            "QLabel { color: #3b82f6; font-size: 13pt; font-weight: normal; }"
        )

    def _terapkan_combobox_statis_invoice(self):
        comboboxes = (
            self.cmb_tipe_invoice,
            self.cmb_pajak,
        )
        atur_tinggi_input(comboboxes)

    @staticmethod
    def _sinkronkan_font_item_tabel(tabel):
        if tabel is None:
            return

        font_item = tabel.font()
        font_header = tabel.horizontalHeader().font()

        for column in range(tabel.columnCount()):
            header_item = tabel.horizontalHeaderItem(column)
            if header_item is not None:
                header_item.setFont(font_header)

        for row in range(tabel.rowCount()):
            for column in range(tabel.columnCount()):
                item = tabel.item(row, column)
                if item is not None:
                     item.setFont(font_item)

                cell_widget = tabel.cellWidget(row, column)
                if cell_widget is not None:
                    cell_widget.setFont(font_item)

    def sesuaikan_tema_lokal(self):
        is_dark = self._tema_gelap_aktif()

        styles = self._dapatkan_style_invoice_statis(is_dark)
        self._terapkan_tema_statis_invoice(is_dark, styles)
        self._terapkan_combobox_statis_invoice()

        ukuran_font_pt = get_fixed_font_sizes_pt()["body_small"]
        self._terapkan_tema_kartu_histori(is_dark)

        # Zoom editor diatur sepenuhnya oleh kontrol zoom bawaan Univer.
        apply_theme = getattr(self.tabel_item_invoice, "apply_theme", None)
        if callable(apply_theme):
            apply_theme(is_dark, ukuran_font_pt, row_height=32)
