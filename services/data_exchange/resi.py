"""Kontrak dan metadata pertukaran workbook Resi.

Workbook yang dihasilkan Exporter Resi tetap berupa arsip/nota siap cetak.
Metadata Smart Merge disimpan di bagian non-cetak dan sheet veryHidden, sehingga
file ekspor yang sama dapat diedit, dicetak, lalu diimpor kembali.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

DATA_RESI_EXCHANGE_MAGIC = "KARGO_RESI_DATA_EXCHANGE"

DATA_RESI_EXCHANGE_VERSION = 3
BASELINE_SHEET_NAME = "__KARGO_BASELINE"
SHEET_META_MARKER = "KARGO_RESI_SHEET"
SHEET_KEY_COLUMN = "W"
DETAIL_ID_COLUMN = "U"
DETAIL_ACTION_COLUMN = "V"

KOLOM_DATA_RESI_UTAMA = (
    "NO_RESI",
    "TANGGAL_MASUK",
    "PENGIRIM",
    "HP_PENGIRIM",
    "ALAMAT_PENGIRIM",
    "KOTA_ASAL",
    "PENERIMA",
    "HP_PENERIMA",
    "ALAMAT_PENERIMA",
    "KOTA_TUJUAN",
    "NAMA_BARANG",
    "KOLI",
    "BERAT",
    "CBM",
    "ONGKIR_PER_KG",
    "ONGKIR_PER_CBM",
    "SUBTOTAL_ONGKIR",
    "JENIS_PAJAK",
    "TOTAL_ONGKIR",
    "PEMBAYARAN",
)

KOLOM_DATA_RESI = KOLOM_DATA_RESI_UTAMA + ("AKSI", "_KUNCI_RESI")

KOLOM_DETAIL_BARANG = (
    "NO_RESI",
    "URUTAN",
    "NAMA_BARANG",
    "KOLI",
    "BERAT",
    "CBM",
    "ID_DETAIL",
    "AKSI",
)

FIELD_HEADER_EXCHANGE_EDITABLE = (
    "tanggal_masuk",
    "pengirim",
    "hp_pengirim",
    "alamat_pengirim",
    "kota_asal",
    "penerima",
    "hp_penerima",
    "alamat_penerima",
    "kota_tujuan",
    "ongkir_per_kg",
    "ongkir_per_cbm",
    "subtotal_ongkir",
    "total_ongkir",
    "pembayaran",
)

FIELD_HEADER_EXCHANGE_SUMMARY = ("nama_barang", "koli", "berat", "cbm")

FIELD_DETAIL_EXCHANGE = ("nama", "qty", "berat", "cbm")



def _angka_excel(value):
    """Konversi angka database menjadi nilai numerik Excel."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value) if isinstance(value, Decimal) else value
    text = str(value).strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return str(value)
    if not number.is_finite():
        return str(value)
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _split_kota_tujuan(value):
    text = str(value or "").strip()
    if " - " in text:
        province, city = text.split(" - ", 1)
        return province.strip(), city.strip()
    return "", text

def _tulis_data_pendukung_resi(ws, record, support_start, *, template=False):
    """Tambahkan field pertukaran di luar print area nota.

    Bagian ini tetap terlihat dan dapat diedit di Excel, tetapi tidak ikut
    tercetak karena print_area worksheet hanya mencakup A:T pada nota.
    """
    from openpyxl.styles import Alignment, Border, Font, Side

    thin = Side(style="thin", color="000000")
    border = Border(bottom=thin)
    label_font = Font(size=9, bold=True, color="000000")
    value_font = Font(size=10, color="000000")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    center = Alignment(horizontal="center", vertical="center")

    ws.merge_cells(start_row=support_start, start_column=1,
                   end_row=support_start, end_column=20)
    title = ws.cell(support_start, 1, "DATA PENDUKUNG IMPORT — BAGIAN INI TIDAK DICETAK")
    title.font = Font(size=10, bold=True, color="000000")
    title.alignment = left
    ws.row_dimensions[support_start].height = 22

    province, _city = _split_kota_tujuan(record.get("kota_tujuan"))
    row1 = support_start + 1
    row2 = support_start + 2
    fields = (
        ("KOTA ASAL", "kota_asal", 1, 2, 4),
        ("PROVINSI TUJUAN", "_provinsi_tujuan", 5, 6, 8),
        ("ONGKIR/KG", "ongkir_per_kg", 9, 10, 11),
        ("ONGKIR/CBM", "ongkir_per_cbm", 12, 13, 14),
        ("SUBTOTAL ONGKIR", "subtotal_ongkir", 15, 16, 20),
        ("JENIS PAJAK", "jenis_pajak", 1, 2, 3),
        ("TOTAL ONGKIR", "total_ongkir", 4, 5, 6),
        ("PEMBAYARAN", "pembayaran", 7, 8, 10),
    )
    values = {
        "kota_asal": record.get("kota_asal") or "",
        "_provinsi_tujuan": province,
        "ongkir_per_kg": _angka_excel(record.get("ongkir_per_kg")),
        "ongkir_per_cbm": _angka_excel(record.get("ongkir_per_cbm")),
        "subtotal_ongkir": _angka_excel(record.get("subtotal_ongkir")),
        "jenis_pajak": record.get("jenis_pajak") or ("NONPAJAK" if template else ""),
        "total_ongkir": _angka_excel(record.get("total_ongkir")),
        "pembayaran": record.get("pembayaran") or "",
    }
    for index, (label, field, label_col, value_start, value_end) in enumerate(fields):
        row = row1 if index < 5 else row2
        ws.merge_cells(start_row=row, start_column=label_col,
                       end_row=row, end_column=value_start - 1)
        label_cell = ws.cell(row, label_col, label)
        label_cell.font = label_font
        label_cell.alignment = left
        label_cell.border = border
        ws.merge_cells(start_row=row, start_column=value_start,
                       end_row=row, end_column=value_end)
        value_cell = ws.cell(row, value_start, values[field])
        value_cell.font = value_font
        value_cell.alignment = left if field in {"kota_asal", "_provinsi_tujuan", "pembayaran", "jenis_pajak"} else center
        value_cell.border = border
        if field in {"ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "total_ongkir"}:
            value_cell.number_format = '"Rp" #,##0'
    ws.row_dimensions[row1].height = 22
    ws.row_dimensions[row2].height = 22
    ws.cell(row1, 1).comment = None
    return support_start


def _tambah_metadata_sheet_resi(ws, *, original_number, support_start, details):
    """Simpan identitas import pada kolom tersembunyi di luar area cetak."""
    ws.column_dimensions[DETAIL_ID_COLUMN].hidden = True
    ws.column_dimensions[DETAIL_ACTION_COLUMN].hidden = True
    ws.column_dimensions[SHEET_KEY_COLUMN].hidden = True
    ws.cell(1, 23, SHEET_META_MARKER)
    ws.cell(2, 23, original_number or "NEW")
    ws.cell(3, 23, int(support_start))
    # Rincian mulai di baris 13 sesuai template nota cetak.
    for index, detail in enumerate(details or []):
        row = 13 + index
        detail_id = detail.get("id_detail")
        ws.cell(row, 21, int(detail_id) if detail_id not in (None, "") else None)
        ws.cell(row, 22, "AUTO")
    # Baris kosong tetap memiliki action AUTO dan tanpa ID; bisa diisi sebagai
    # detail baru. Mengosongkan baris yang memiliki ID akan ditafsirkan sebagai
    # permintaan hapus yang tetap memerlukan persetujuan pada preview.


def _buat_snapshot_resi(record):
    details = []
    for detail in record.get("details") or []:
        detail_id = detail.get("id_detail")
        if detail_id in (None, ""):
            # Detail fallback tanpa ID bukan record data_resi_detail yang stabil.
            # Tetap ditampilkan, tetapi tidak menjadi identitas update lama.
            continue
        details.append({
            "id_detail": int(detail_id),
            "urutan": int(detail.get("urutan") or 1),
            "nama": str(detail.get("nama") or "").strip().upper(),
            "qty": str(detail.get("qty") or "").strip(),
            "berat": float(detail.get("berat") or 0),
            "cbm": float(detail.get("cbm") or 0),
        })
    return {
        "header": {field: record.get(field) for field in FIELD_HEADER_EXCHANGE_EDITABLE},
        "locked": {
            "no_resi": str(record.get("no_resi") or "").strip().upper(),
            "jenis_pajak": str(record.get("jenis_pajak") or "NONPAJAK").strip().upper(),
        },
        "summary": {field: record.get(field) for field in FIELD_HEADER_EXCHANGE_SUMMARY},
        "details": details,
    }




def tambahkan_metadata_workbook_resi(workbook, records, kode_cabang: str) -> None:
    """Tambahkan baseline Smart Merge ke workbook arsip Resi yang sudah dirender.

    Tidak mengubah area cetak nota. Field administratif yang tidak tercetak
    ditempatkan setelah print area; identitas detail dan snapshot disimpan
    tersembunyi agar workbook yang sama bisa dipakai untuk import.
    """
    from datetime import datetime
    import re

    baseline = workbook.create_sheet(BASELINE_SHEET_NAME)
    baseline.sheet_state = "veryHidden"
    baseline.append(["KARGO_RESI_BASELINE", DATA_RESI_EXCHANGE_MAGIC])
    baseline.append(["FORMAT_VERSION", DATA_RESI_EXCHANGE_VERSION])
    baseline.append(["KODE_CABANG", str(kode_cabang or "").strip().upper()])
    baseline.append(["WAKTU_EKSPOR", datetime.now().isoformat(timespec="seconds")])
    baseline.append([])
    baseline.append(["NO_RESI", "REVISION", "SNAPSHOT_JSON"])

    index_ws = workbook["INDEX"]
    index_ws.merge_cells("A3:M3")
    index_ws["A3"] = (
        "Workbook ini dapat langsung digunakan untuk bekerja dan dicetak. "
        "Untuk memperbarui data, edit sheet Resi lalu gunakan menu Impor Data > Resi. "
        "Bagian DATA PENDUKUNG di bawah area cetak tidak ikut tercetak. "
        "Untuk menambah Resi, tampilkan dan salin TEMPLATE_RESI."
    )
    from openpyxl.styles import Alignment, Font
    index_ws["A3"].font = Font(size=9, italic=True, color="000000")
    index_ws["A3"].alignment = Alignment(wrap_text=True, vertical="center")
    index_ws.row_dimensions[3].height = 34

    for record in records:
        sheet_name = record.get("_sheet_name")
        if not sheet_name or sheet_name not in workbook.sheetnames:
            raise RuntimeError(
                f"Sheet Resi {record.get('no_resi') or 'TEMPLATE_RESI'} tidak ditemukan saat menambahkan metadata."
            )
        ws = workbook[sheet_name]
        total_row = next(
            (row_no for row_no in range(1, ws.max_row + 1)
             if str(ws.cell(row_no, 7).value or "").strip().upper() == "TOTAL :"),
            None,
        )
        if total_row is None:
            raise RuntimeError(f"Baris TOTAL tidak ditemukan pada sheet {sheet_name}.")
        print_area = str(ws.print_area or "")
        area_match = re.search(r":\$?T\$?(\d+)", print_area)
        print_end = int(area_match.group(1)) if area_match else total_row + 7
        support_start = print_end + 3

        is_template = bool(record.get("_is_template"))
        _tulis_data_pendukung_resi(ws, record, support_start, template=is_template)
        _tambah_metadata_sheet_resi(
            ws,
            original_number="NEW" if is_template else record.get("no_resi"),
            support_start=support_start,
            details=[] if is_template else (record.get("details") or []),
        )
        if is_template:
            # Template dapat di-unhide dan disalin oleh pengguna, tetapi tidak
            # tampil sebagai Resi transaksi di workbook saat dibuka/cetak.
            ws["P2"] = None
            ws["S2"] = None
            ws.sheet_state = "hidden"
            continue

        baseline.append([
            str(record.get("no_resi") or "").strip().upper(),
            int(record.get("revision") or 0),
            json.dumps(
                _buat_snapshot_resi(record),
                ensure_ascii=False,
                default=_json_exchange_safe,
                separators=(",", ":"),
            ),
        ])

    baseline.column_dimensions["A"].width = 24
    baseline.column_dimensions["B"].width = 14
    baseline.column_dimensions["C"].width = 120
    try:
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True
        workbook.calculation.calcMode = "auto"
    except Exception:
        pass


def _json_exchange_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


__all__ = [
    "DATA_RESI_EXCHANGE_MAGIC",
    "DATA_RESI_EXCHANGE_VERSION",
    "BASELINE_SHEET_NAME",
    "SHEET_META_MARKER",
    "SHEET_KEY_COLUMN",
    "DETAIL_ID_COLUMN",
    "DETAIL_ACTION_COLUMN",
    "KOLOM_DATA_RESI_UTAMA",
    "KOLOM_DATA_RESI",
    "KOLOM_DETAIL_BARANG",
    "FIELD_HEADER_EXCHANGE_EDITABLE",
    "FIELD_HEADER_EXCHANGE_SUMMARY",
    "FIELD_DETAIL_EXCHANGE",
    "_buat_snapshot_resi",
    "_json_exchange_safe",
    "_tulis_data_pendukung_resi",
    "_tambah_metadata_sheet_resi",
    "tambahkan_metadata_workbook_resi",
]
