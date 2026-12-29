# services/export/exporters/manifest.py
"""Ekspor Manifest Pengiriman: satu workbook per provinsi, satu sheet per Manifest."""

from __future__ import annotations

import os
import re
import tempfile
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


HEADERS = (
    "NO",
    "NO RESI",
    "PENGIRIM",
    "PENERIMA",
    "KOTA TUJUAN",
    "NAMA BARANG",
    "KOLI",
    "BERAT (kg)",
    "CBM (m³)",
    "TOTAL ONGKIR (Rp)",
    "KETERANGAN",
)
COLUMN_WIDTHS = (7, 20, 24, 24, 20, 28, 12, 14, 14, 20, 24)


def _teks(value):
    return str(value if value is not None else "").strip()


def _coba_decimal(value):
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError):
            return None

    raw = _teks(value).replace("Rp", "").replace("rp", "").replace(" ", "")
    if not raw:
        return None
    # Koli dapat berisi teks tambahan, misalnya "3 PCS". Ambil token angka
    # pertamanya untuk subtotal, tetapi pertahankan teks aslinya pada sel.
    match = re.search(r"-?\d[\d.,]*", raw)
    if not match:
        return None
    raw = match.group(0)
    if "," in raw and "." in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        raw = raw.replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", raw):
        raw = raw.replace(".", "")
    try:
        result = Decimal(raw)
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _decimal(value):
    return _coba_decimal(value) or Decimal("0")


def _excel_number(value):
    number = _decimal(value)
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _excel_number_or_dash(value):
    """Pertahankan nilai numerik; angka nol ditampilkan sebagai '-' via format Excel."""
    if not _teks(value):
        return "-"
    number = _coba_decimal(value)
    if number is None:
        return _teks(value)
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _koli_excel(value):
    """Pertahankan Koli sebagai angka; nol ditampilkan '-' via format Excel."""
    if not _teks(value):
        return "-"
    number = _coba_decimal(value)
    if number is None:
        return _teks(value).upper()
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _teks_atau_dash(value):
    """Gunakan tanda hubung pendek untuk kolom identitas yang tidak berisi data."""
    return _teks(value) or "-"


def _nama_file_aman(value):
    name = re.sub(r'[<>:"/\\|?*]+', "-", _teks(value))
    name = re.sub(r"\s+", " ", name).strip(" .-")
    return name or "PROVINSI"


def _nama_sheet_aman(value, used):
    name = re.sub(r"[\\/*?:\[\]]", "-", _teks(value)).strip("'")
    name = (name or "MANIFEST")[:31]
    candidate = name
    suffix = 2
    while candidate.casefold() in used:
        tail = f" ({suffix})"
        candidate = f"{name[:31 - len(tail)]}{tail}"
        suffix += 1
    used.add(candidate.casefold())
    return candidate


def _sort_manifest(item):
    manifest_id, payload = item
    match = re.search(r"(\d+)$", manifest_id)
    try:
        sequence = int(match.group(1)) if match else -1
    except (TypeError, ValueError):
        sequence = -1
    date_value = _teks(payload[0][1] if payload else "")
    return sequence, date_value, manifest_id.casefold()


class ManifestExporter:
    """Membuat satu XLSX untuk setiap provinsi yang dipilih."""

    def __init__(
        self,
        kode_cabang,
        tahun,
        provinsi_list,
        direktori,
        *,
        db_service,
        nama_perusahaan="EKSPEDISI",
    ):
        self.kode_cabang = _teks(kode_cabang).upper() or "PUSAT"
        self.tahun = int(tahun)
        self.provinsi_list = tuple(
            dict.fromkeys(
                _teks(item).upper()
                for item in (provinsi_list or ())
                if _teks(item)
            )
        )
        self.direktori = str(direktori or "")
        self.db_service = db_service
        self.nama_perusahaan = _teks(nama_perusahaan).upper() or "EKSPEDISI"

        if not self.provinsi_list:
            raise ValueError("Tidak ada provinsi Manifest yang dipilih.")
        if not os.path.isdir(self.direktori):
            raise ValueError("Folder penyimpanan ekspor tidak ditemukan.")

    @staticmethod
    def path_output(direktori, provinsi, tahun):
        nama = f"Manifest - {_nama_file_aman(provinsi)} - {int(tahun)}.xlsx"
        return os.path.join(str(direktori), nama)

    @staticmethod
    def _kelompokkan_manifest(rows):
        grouped = OrderedDict()
        for raw in rows or ():
            row = tuple(raw or ())
            if len(row) < 17:
                continue
            manifest_id = _teks(row[0]).upper()
            if not manifest_id:
                continue
            grouped.setdefault(manifest_id, []).append(row)

        return sorted(grouped.items(), key=_sort_manifest, reverse=True)

    @staticmethod
    def _kota_tujuan(value, provinsi):
        text = _teks(value)
        upper = text.upper()
        prefix = f"{provinsi.upper()} - "
        if upper.startswith(prefix):
            return text[len(prefix):].strip() or "-"
        if upper == provinsi.upper():
            return text
        return text or "-"

    @staticmethod
    def _tanggal(value):
        text = _teks(value)
        if not text:
            return "-"
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            return text

    def _isi_header_sheet(self, ws, provinsi, manifest_id, rows):
        first = rows[0]
        tanggal = self._tanggal(first[1])
        truk = _teks(first[2])
        if not truk:
            no_polisi = _teks(first[3])
            sopir = _teks(first[4])
            truk = " - ".join(value for value in (no_polisi, sopir) if value)
        kapal = _teks(first[5]) or "-"
        # Catatan merupakan kolom opsional; biarkan benar-benar kosong bila tidak ada.
        note = _teks(first[6]) or None

        ws.merge_cells("A1:K1")
        title = ws["A1"]
        title.value = self.nama_perusahaan
        title.font = Font(name="Aptos Display", size=16, bold=True, color="FFFFFF")
        title.fill = PatternFill("solid", fgColor="17365D")
        title.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 28

        labels = {
            "A2": "NO. MANIFEST:",
            "G2": "TANGGAL:",
            "A3": "PROVINSI:",
            "G3": "TRUK / SOPIR:",
            "A4": "KAPAL:",
            "G4": "CATATAN:",
        }
        values = {
            "C2": manifest_id,
            "I2": tanggal,
            "C3": provinsi,
            "I3": truk or "-",
            "C4": kapal,
            "I4": note,
        }
        for cell, value in labels.items():
            ws[cell] = value
            ws[cell].font = Font(bold=True, color="17365D")
        for cell, value in values.items():
            ws[cell] = value
            ws[cell].font = Font(color="243447")
        for row_number in range(2, 5):
            for column in range(1, 12):
                cell = ws.cell(row_number, column)
                cell.alignment = Alignment(vertical="center", wrap_text=True)
        # Gabungkan area label di kiri agar teks tidak terpotong oleh
        # lebar kolom A yang memang kecil untuk kolom nomor tabel Resi.
        ws.merge_cells("A2:B2")
        ws.merge_cells("A3:B3")
        ws.merge_cells("A4:B4")
        ws.merge_cells("C2:E2")
        ws.merge_cells("G2:H2")
        ws.merge_cells("I2:K2")
        ws.merge_cells("C3:E3")
        ws.merge_cells("G3:H3")
        ws.merge_cells("I3:K3")
        ws.merge_cells("C4:E4")
        ws.merge_cells("G4:H4")
        ws.merge_cells("I4:K4")
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[3].height = 22
        ws.row_dimensions[4].height = 22

    def _isi_sheet_manifest(self, ws, provinsi, manifest_id, rows):
        ws.sheet_view.showGridLines = False
        self._isi_header_sheet(ws, provinsi, manifest_id, rows)

        header_row = 6
        for column, label in enumerate(HEADERS, 1):
            cell = ws.cell(header_row, column, label)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4472C4")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[header_row].height = 32

        border_side = Side(style="thin", color="B7C9D6")
        border = Border(
            left=border_side,
            right=border_side,
            top=border_side,
            bottom=border_side,
        )
        first_data_row = header_row + 1
        total_koli = Decimal("0")
        total_berat = Decimal("0")
        total_cbm = Decimal("0")
        total_ongkir = Decimal("0")

        for index, row in enumerate(rows, 1):
            # Resi multi-baris tetap multi-baris seperti ekspor Buku Gudang:
            # satu baris Excel per Resi, kolom detail berisi satu baris teks
            # per rincian. Total tetap dari nilai ringkasan Resi.
            rincian = row[17] if len(row) > 17 and isinstance(row[17], list) else []
            if rincian:
                nama_barang = "\n".join(
                    _teks_atau_dash(detail.get("nama_barang"))
                    for detail in rincian if isinstance(detail, dict)
                )
                koli = "\n".join(
                    _teks_atau_dash(detail.get("koli"))
                    for detail in rincian if isinstance(detail, dict)
                )
                berat = "\n".join(
                    _teks_atau_dash(_excel_number_or_dash(detail.get("berat")))
                    for detail in rincian if isinstance(detail, dict)
                )
                cbm = "\n".join(
                    _teks_atau_dash(_excel_number_or_dash(detail.get("cbm")))
                    for detail in rincian if isinstance(detail, dict)
                )
            else:
                nama_barang = _teks_atau_dash(row[11])
                koli = _koli_excel(row[12])
                berat = _excel_number_or_dash(row[13])
                cbm = _excel_number_or_dash(row[14])
            values = (
                index,
                _teks_atau_dash(row[7]),
                _teks_atau_dash(row[8]),
                _teks_atau_dash(row[9]),
                self._kota_tujuan(row[10], provinsi),
                nama_barang,
                koli,
                berat,
                cbm,
                _excel_number_or_dash(row[15]),
                _teks(row[16]) or None,
            )
            total_koli += _decimal(row[12])
            total_berat += _decimal(row[13])
            total_cbm += _decimal(row[14])
            total_ongkir += _decimal(row[15])

            excel_row = first_data_row + index - 1
            for column, value in enumerate(values, 1):
                cell = ws.cell(excel_row, column, value)
                cell.border = border
                cell.alignment = Alignment(
                    vertical="top",
                    horizontal=("right" if column in (7, 8, 9, 10) else "left"),
                    wrap_text=column in (3, 4, 5, 6, 7, 8, 9, 11),
                )
                if index % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor="EAF2F8")
            # Bagian ketiga pada format angka adalah tampilan untuk nilai nol.
            # Nilai 0 tetap tersimpan numerik, tetapi tampak sebagai tanda '-'.
            ws.cell(excel_row, 7).number_format = '#,##0;[Red]-#,##0;-'
            ws.cell(excel_row, 8).number_format = '#,##0.00;[Red]-#,##0.00;-'
            ws.cell(excel_row, 9).number_format = '#,##0.00;[Red]-#,##0.00;-'
            ws.cell(excel_row, 10).number_format = '"Rp" #,##0;[Red]-"Rp" #,##0;-'
            ws.row_dimensions[excel_row].height = 21 * max(1, len(rincian))

        total_row = first_data_row + len(rows)
        ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=6)
        total_label = ws.cell(total_row, 1, "TOTAL")
        total_label.font = Font(bold=True, color="17365D")
        total_label.alignment = Alignment(horizontal="right")
        for column, value in (
            (7, _excel_number_or_dash(total_koli)),
            (8, _excel_number_or_dash(total_berat)),
            (9, _excel_number_or_dash(total_cbm)),
            (10, _excel_number_or_dash(total_ongkir)),
        ):
            cell = ws.cell(total_row, column, value)
            cell.font = Font(bold=True, color="17365D")
            cell.alignment = Alignment(horizontal="right")
            cell.border = border
        for column in range(1, len(HEADERS) + 1):
            cell = ws.cell(total_row, column)
            cell.fill = PatternFill("solid", fgColor="D9EAF7")
            cell.border = border
        ws.cell(total_row, 7).number_format = '#,##0;[Red]-#,##0;-'
        ws.cell(total_row, 8).number_format = '#,##0.00;[Red]-#,##0.00;-'
        ws.cell(total_row, 9).number_format = '#,##0.00;[Red]-#,##0.00;-'
        ws.cell(total_row, 10).number_format = '"Rp" #,##0;[Red]-"Rp" #,##0;-'

        for column, width in enumerate(COLUMN_WIDTHS, 1):
            ws.column_dimensions[get_column_letter(column)].width = width
        ws.freeze_panes = "A7"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 0.25
        ws.page_margins.right = 0.25
        ws.page_margins.top = 0.45
        ws.page_margins.bottom = 0.45
        ws.print_title_rows = "1:6"
        ws.print_area = f"A1:K{total_row}"

    def _ekspor_satu_provinsi(self, provinsi, progress=None, current=0):
        rows = self.db_service.ambil_data_manifest_untuk_ekspor(
            self.kode_cabang,
            self.tahun,
            provinsi,
        ) or []
        grouped = self._kelompokkan_manifest(rows)
        if not grouped:
            return None

        workbook = Workbook()
        default_sheet = workbook.active
        workbook.remove(default_sheet)
        used_names = set()
        jumlah_resi = 0
        try:
            for manifest_id, manifest_rows in grouped:
                sheet = workbook.create_sheet(
                    _nama_sheet_aman(manifest_id, used_names)
                )
                self._isi_sheet_manifest(sheet, provinsi, manifest_id, manifest_rows)
                jumlah_resi += len(manifest_rows)
            workbook.active = 0

            output_path = self.path_output(self.direktori, provinsi, self.tahun)
            fd, temp_path = tempfile.mkstemp(
                prefix=f".{Path(output_path).stem}_",
                suffix=".xlsx",
                dir=str(Path(output_path).parent),
            )
            os.close(fd)
            try:
                workbook.save(temp_path)
                os.replace(temp_path, output_path)
                temp_path = None
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)

            return {
                "provinsi": provinsi,
                "path": output_path,
                "manifest": len(grouped),
                "resi": jumlah_resi,
                "sheet_pertama": grouped[0][0],
            }
        finally:
            workbook.close()

    def export(self, progress=None, cancelled=None):
        progress = progress or (lambda *_args: None)
        cancelled = cancelled or (lambda: False)
        files = []
        skipped = []
        total_resi = 0
        total_manifest = 0
        maximum = len(self.provinsi_list)

        for index, provinsi in enumerate(self.provinsi_list, 1):
            if cancelled():
                break
            progress(index - 1, maximum, f"Mengekspor Manifest {provinsi}...")
            result = self._ekspor_satu_provinsi(provinsi)
            if result:
                files.append(result["path"])
                total_resi += result["resi"]
                total_manifest += result["manifest"]
            else:
                skipped.append(provinsi)
            progress(index, maximum, f"Selesai memproses {provinsi}.")

        return {
            "tahun": self.tahun,
            "files": files,
            "provinsi": list(self.provinsi_list),
            "manifest": total_manifest,
            "resi": total_resi,
            "skipped": skipped,
            "cancelled": bool(cancelled()),
        }
