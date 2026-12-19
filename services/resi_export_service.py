# services/resi_export_service.py
"""Layanan ekspor arsip Resi per kuartal.

Setiap workbook berisi satu sheet INDEX dan satu sheet untuk setiap Resi resmi.
Pengambilan data dibatasi per kuartal agar penggunaan memori tetap terkendali.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from services import database_service as db_service


def _normalisasi_provinsi(value: str) -> str:
    return str(value or "").strip().upper()


def _kondisi_provinsi_sql(kolom: str = "r.kota_tujuan") -> str:
    """Cocokkan kota_tujuan yang disimpan sebagai 'PROVINSI - KOTA'."""
    return f"""(
        UPPER(TRIM(COALESCE({kolom}, ''))) = ?
        OR substr(UPPER(TRIM(COALESCE({kolom}, ''))), 1, length(?)) = ?
    )"""


def _parameter_provinsi(provinsi: str) -> tuple[str, str, str]:
    nilai = _normalisasi_provinsi(provinsi)
    awalan = f"{nilai} - "
    return nilai, awalan, awalan


def _slug_nama_file(value: str) -> str:
    slug = re.sub(r"[^A-Z0-9_-]+", "_", str(value or "").strip().upper())
    return slug.strip("_-") or "PROVINSI"


def buat_nama_file_arsip(kode_cabang: str, provinsi: str, tahun: int, kuartal: int) -> str:
    """Nama file unik per cabang, provinsi, tahun, dan kuartal."""
    cabang = _slug_nama_file(kode_cabang or "CABANG")
    wilayah = _slug_nama_file(provinsi)
    return f"Arsip_Resi_{cabang}_{wilayah}_{int(tahun)}_Q{int(kuartal)}.xlsx"


def ambil_provinsi_tersedia(kode_cabang: str) -> list[str]:
    """Ambil daftar provinsi tujuan yang memang memiliki Resi pada cabang."""
    cabang = str(kode_cabang or "").strip().upper()
    if not cabang:
        return []
    conn = db_service.get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT
                CASE
                    WHEN instr(UPPER(TRIM(COALESCE(r.kota_tujuan, ''))), ' - ') > 0
                    THEN substr(
                        UPPER(TRIM(COALESCE(r.kota_tujuan, ''))),
                        1,
                        instr(UPPER(TRIM(COALESCE(r.kota_tujuan, ''))), ' - ') - 1
                    )
                    ELSE UPPER(TRIM(COALESCE(r.kota_tujuan, '')))
                END AS provinsi
            FROM v_data_resi AS r
            WHERE UPPER(COALESCE(r.kode_cabang, '')) = ?
              AND COALESCE(TRIM(r.deleted_at), '') = ''
              AND COALESCE(TRIM(r.no_resi), '') <> ''
              AND COALESCE(TRIM(r.kota_tujuan), '') <> ''
            ORDER BY provinsi COLLATE NOCASE
            """,
            (cabang,),
        ).fetchall()
        return [str(row[0]).strip() for row in rows if str(row[0] or "").strip()]
    finally:
        conn.close()


def ambil_tahun_tersedia(kode_cabang: str, provinsi: str) -> list[int]:
    """Ambil tahun yang memiliki Resi resmi untuk cabang dan provinsi terpilih."""
    cabang = str(kode_cabang or "").strip().upper()
    wilayah = _normalisasi_provinsi(provinsi)
    if not cabang or not wilayah:
        return []
    conn = db_service.get_db_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT DISTINCT substr(r.tanggal_masuk, 1, 4) AS tahun
            FROM data_resi AS r
            WHERE UPPER(COALESCE(r.kode_cabang, '')) = ?
              AND COALESCE(TRIM(r.deleted_at), '') = ''
              AND COALESCE(TRIM(r.no_resi), '') <> ''
              AND COALESCE(TRIM(r.tanggal_masuk), '') <> ''
              AND substr(r.tanggal_masuk, 1, 4) GLOB '[0-9][0-9][0-9][0-9]'
              AND {_kondisi_provinsi_sql()}
            ORDER BY tahun DESC
            """,
            (cabang, *_parameter_provinsi(wilayah)),
        ).fetchall()
        hasil = []
        for row in rows:
            try:
                tahun = int(row[0])
            except (TypeError, ValueError):
                continue
            if 1900 <= tahun <= date.today().year:
                hasil.append(tahun)
        return hasil
    finally:
        conn.close()


def buat_periode_kuartal(tahun: int, hari_ini: date | None = None) -> list[dict]:
    """Susun rentang kuartal; tahun berjalan berhenti pada bulan berjalan."""
    tahun = int(tahun)
    today = hari_ini or date.today()
    if tahun > today.year:
        raise ValueError("Ekspor Resi untuk tahun mendatang tidak tersedia.")
    bulan_terakhir = today.month if tahun == today.year else 12
    jumlah_kuartal = (bulan_terakhir + 2) // 3
    hasil = []
    for kuartal in range(1, jumlah_kuartal + 1):
        bulan_awal = (kuartal - 1) * 3 + 1
        bulan_akhir = min(bulan_awal + 2, bulan_terakhir)
        mulai = date(tahun, bulan_awal, 1)
        if bulan_akhir == 12:
            sampai = date(tahun + 1, 1, 1)
        else:
            sampai = date(tahun, bulan_akhir + 1, 1)
        hasil.append({
            "kuartal": kuartal,
            "mulai": mulai.isoformat(),
            "sampai_exclusive": sampai.isoformat(),
            "label": f"Q{kuartal} ({mulai.strftime('%d/%m/%Y')} – "
                     f"{(sampai.fromordinal(sampai.toordinal() - 1)).strftime('%d/%m/%Y')})",
        })
    return hasil


def ambil_data_resi_kuartal(
    kode_cabang: str,
    tanggal_awal: str,
    tanggal_akhir_exclusive: str,
    provinsi: str,
) -> list[dict]:
    """Ambil header/rincian Resi untuk cabang dan provinsi terpilih."""
    cabang = str(kode_cabang or "").strip().upper()
    wilayah = _normalisasi_provinsi(provinsi)
    if not cabang or not wilayah:
        return []

    conn = db_service.get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT
                r.no_resi, r.tanggal_masuk, r.tanggal_keluar,
                r.pengirim, r.hp_pengirim, r.alamat_pengirim, r.kota_asal,
                r.penerima, r.hp_penerima, r.alamat_penerima, r.kota_tujuan,
                r.nama_barang, r.koli, r.berat, r.cbm,
                r.ongkir_per_kg, r.ongkir_per_cbm, r.subtotal_ongkir,
                r.jenis_pajak, r.total_ongkir, r.pembayaran,
                r.status_resi, r.truk, r.ket_buku_gudang,
                r.no_manifest, r.ket_manifest, r.rincian_json,
                r.tanggal_pembayaran_resi, r.created_by_name,
                r.updated_by_name,
                d.nama_barang AS detail_nama_barang,
                d.koli AS detail_koli,
                d.berat AS detail_berat,
                d.cbm AS detail_cbm,
                d.id_detail AS detail_id
            FROM v_data_resi AS r
            LEFT JOIN data_resi_detail AS d
              ON d.no_resi = r.no_resi
             AND COALESCE(TRIM(d.deleted_at), '') = ''
            WHERE UPPER(COALESCE(r.kode_cabang, '')) = ?
              AND COALESCE(TRIM(r.deleted_at), '') = ''
              AND COALESCE(TRIM(r.no_resi), '') <> ''
              AND {_kondisi_provinsi_sql()}
              AND r.tanggal_masuk >= ?
              AND r.tanggal_masuk < ?
            ORDER BY r.tanggal_masuk DESC, r.rowid DESC,
                     d.urutan ASC, d.id_detail ASC
            """,
            (cabang, *_parameter_provinsi(wilayah), str(tanggal_awal), str(tanggal_akhir_exclusive)),
        ).fetchall()

        records: list[dict] = []
        current = None
        current_no = None
        for row in rows:
            no_resi = str(row["no_resi"] or "").strip()
            if not no_resi:
                continue
            if current is None or no_resi != current_no:
                if current is not None:
                    _lengkapi_detail_fallback(current)
                    records.append(current)
                current_no = no_resi
                current = {
                    key: row[key]
                    for key in (
                        "no_resi", "tanggal_masuk", "tanggal_keluar",
                        "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
                        "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
                        "nama_barang", "koli", "berat", "cbm",
                        "ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir",
                        "jenis_pajak", "total_ongkir", "pembayaran", "status_resi",
                        "truk", "ket_buku_gudang", "no_manifest", "ket_manifest",
                        "rincian_json", "tanggal_pembayaran_resi",
                        "created_by_name", "updated_by_name",
                    )
                }
                current["details"] = []

            if row["detail_id"] is not None:
                detail = {
                    "nama": str(row["detail_nama_barang"] or "").strip(),
                    "qty": row["detail_koli"],
                    "berat": row["detail_berat"],
                    "cbm": row["detail_cbm"],
                }
                if _detail_berisi_data(detail):
                    current["details"].append(detail)

        if current is not None:
            _lengkapi_detail_fallback(current)
            records.append(current)
        return records
    finally:
        conn.close()


def _detail_berisi_data(detail: dict) -> bool:
    nama = str(detail.get("nama") or "").strip()
    if nama:
        return True
    for key in ("qty", "berat", "cbm"):
        value = detail.get(key)
        if value not in (None, "", 0, 0.0, "0", "0.0"):
            return True
    return False


def _lengkapi_detail_fallback(record: dict) -> None:
    """Gunakan rincian_json/ringkasan header jika detail aktif belum tersedia."""
    if record.get("details"):
        return
    raw = record.get("rincian_json")
    try:
        rincian = json.loads(raw) if raw else []
    except (TypeError, ValueError, json.JSONDecodeError):
        rincian = []
    if isinstance(rincian, list):
        for item in rincian:
            if not isinstance(item, dict):
                continue
            detail = {
                "nama": str(item.get("nama") or item.get("nama_barang") or "").strip(),
                "qty": item.get("qty", item.get("koli", "")),
                "berat": item.get("berat", ""),
                "cbm": item.get("cbm", item.get("kubik", "")),
            }
            if _detail_berisi_data(detail):
                record["details"].append(detail)
    if not record["details"]:
        detail = {
            "nama": str(record.get("nama_barang") or "").strip(),
            "qty": record.get("koli"),
            "berat": record.get("berat"),
            "cbm": record.get("cbm"),
        }
        if _detail_berisi_data(detail):
            record["details"].append(detail)


def _buat_nama_sheet(no_resi: str, nama_terpakai: set[str]) -> str:
    raw = str(no_resi or "RESI").strip()
    clean = re.sub(r'[\\/*?:\[\]]', "_", raw).strip("'") or "RESI"
    if clean.upper() == "INDEX":
        clean = "RESI_INDEX"
    base = clean[:31]
    candidate = base
    counter = 2
    while candidate.casefold() in nama_terpakai:
        suffix = f"_{counter}"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        counter += 1
    nama_terpakai.add(candidate.casefold())
    return candidate


def _tanggal_excel(value):
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).date()
        except ValueError:
            continue
    return text


def _angka_excel(value):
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


def _set_safe_text(cell, value):
    text = "" if value is None else str(value)
    cell.value = text
    if text.startswith(("=", "+", "-", "@")):
        cell.data_type = "s"


def _buat_workbook_kuartal(records, tahun, kuartal, kode_cabang, provinsi, target_path, lapor=None, batalkan=None):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.worksheet.page import PageMargins
    except ImportError as exc:
        raise RuntimeError(
            "Library openpyxl belum terpasang. Jalankan: "
            "python -m pip install openpyxl"
        ) from exc

    navy = "1F4E78"
    blue_light = "D9EAF7"
    pale = "F4F8FC"
    white = "FFFFFF"
    text_color = "1F2937"
    muted = "64748B"
    border_color = "D7E0EA"
    thin = Side(style="thin", color=border_color)
    bottom_border = Border(bottom=thin)
    section_fill = PatternFill("solid", fgColor=navy)
    header_fill = PatternFill("solid", fgColor=blue_light)
    alt_fill = PatternFill("solid", fgColor=pale)
    title_font = Font(name="Aptos", size=15, bold=True, color=white)
    section_font = Font(name="Aptos", size=10, bold=True, color=white)
    header_font = Font(name="Aptos", size=10, bold=True, color=navy)
    body_font = Font(name="Aptos", size=10, color=text_color)
    label_font = Font(name="Aptos", size=9, bold=True, color=muted)
    link_font = Font(name="Aptos", size=10, color="0563C1", underline="single")
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)

    workbook = Workbook()
    index = workbook.active
    index.title = "INDEX"
    index.sheet_view.showGridLines = False
    index.freeze_panes = "A5"
    index.sheet_properties.pageSetUpPr.fitToPage = True
    index.page_setup.orientation = "landscape"
    index.page_setup.fitToWidth = 1
    index.page_setup.fitToHeight = 0
    index.page_margins = PageMargins(left=0.25, right=0.25, top=0.5, bottom=0.5)

    index.merge_cells("A1:M1")
    index["A1"] = f"ARSIP RESI {tahun} · Q{kuartal}"
    index["A1"].font = title_font
    index["A1"].fill = section_fill
    index["A1"].alignment = center
    index.row_dimensions[1].height = 28
    index.merge_cells("A2:M2")
    index["A2"] = f"Cabang: {kode_cabang} · Provinsi: {provinsi} · Total Resi: {len(records)}"
    index["A2"].font = Font(name="Aptos", size=10, italic=True, color=muted)
    index["A2"].alignment = left

    headers = [
        "NO.", "NO. RESI", "TANGGAL", "PENGIRIM", "PENERIMA",
        "KOTA ASAL", "TUJUAN", "JUMLAH JENIS BARANG", "KOLI",
        "BERAT (KG)", "KUBIK (M³)", "TOTAL ONGKIR", "PEMBAYARAN",
    ]
    for col, label in enumerate(headers, start=1):
        cell = index.cell(4, col, label)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = bottom_border
    widths = [7, 20, 14, 26, 26, 20, 24, 17, 12, 14, 14, 18, 20]
    for col, width in enumerate(widths, start=1):
        index.column_dimensions[chr(64 + col)].width = width

    used_names = {"index"}
    for position, record in enumerate(records, start=1):
        if batalkan and batalkan():
            break
        nama_sheet = _buat_nama_sheet(record.get("no_resi"), used_names)
        record["_sheet_name"] = nama_sheet
        row_no = position + 4
        index_values = [
            position,
            str(record.get("no_resi") or ""),
            _tanggal_excel(record.get("tanggal_masuk")),
            record.get("pengirim"),
            record.get("penerima"),
            record.get("kota_asal"),
            record.get("kota_tujuan"),
            len(record.get("details") or []),
            _angka_excel(record.get("koli")),
            _angka_excel(record.get("berat")),
            _angka_excel(record.get("cbm")),
            _angka_excel(record.get("total_ongkir")),
            record.get("pembayaran"),
        ]
        for col, value in enumerate(index_values, start=1):
            cell = index.cell(row_no, col)
            if isinstance(value, str):
                _set_safe_text(cell, value)
            else:
                cell.value = value
            cell.font = link_font if col == 2 else body_font
            cell.alignment = right if col in (1, 8, 9, 10, 11, 12) else left
            cell.border = bottom_border
            if position % 2 == 0:
                cell.fill = alt_fill
        link_cell = index.cell(row_no, 2)
        link_cell.hyperlink = f"#'{nama_sheet}'!A1"
        if index_values[2]:
            index.cell(row_no, 3).number_format = "dd/mm/yyyy"
        for col in (9, 10, 11):
            index.cell(row_no, col).number_format = '#,##0.###'
        index.cell(row_no, 12).number_format = '"Rp" #,##0'

    last_index_row = max(4, index.max_row)
    index.auto_filter.ref = f"A4:M{last_index_row}"

    for position, record in enumerate(records, start=1):
        if batalkan and batalkan():
            break
        # Proses sheet detail satu per Resi, diurutkan sesuai INDEX.
        sheet_name = record.get("_sheet_name")
        if not sheet_name:
            continue
        if lapor:
            lapor(f"Q{kuartal}: membuat sheet {position}/{len(records)} · {record.get('no_resi')}")
        ws = workbook.create_sheet(title=sheet_name)
        ws.sheet_view.showGridLines = False
        ws.freeze_panes = "A17"
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "portrait"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins = PageMargins(left=0.3, right=0.3, top=0.45, bottom=0.45)
        ws.column_dimensions["A"].width = 14
        ws.column_dimensions["B"].width = 31
        ws.column_dimensions["C"].width = 13
        ws.column_dimensions["D"].width = 17
        ws.column_dimensions["E"].width = 17
        ws.column_dimensions["F"].width = 23

        ws.merge_cells("A1:F1")
        ws["A1"] = "DOKUMEN DETAIL RESI"
        ws["A1"].font = title_font
        ws["A1"].fill = section_fill
        ws["A1"].alignment = center
        ws.row_dimensions[1].height = 30
        ws.merge_cells("A2:C2")
        ws["A2"] = f"NO. RESI: {record.get('no_resi') or '-'}"
        ws.merge_cells("D2:F2")
        ws["D2"] = f"TANGGAL MASUK: {_format_tanggal_tampilan(record.get('tanggal_masuk'))}"
        for cell in (ws["A2"], ws["D2"]):
            cell.font = Font(name="Aptos", size=11, bold=True, color=navy)
            cell.fill = header_fill
            cell.alignment = left

        _merge_section(ws, "A4:C4", "PENGIRIM", section_fill, section_font, center)
        _merge_section(ws, "D4:F4", "PENERIMA", section_fill, section_font, center)
        pihak_rows = [
            ("Nama", record.get("pengirim"), "Nama", record.get("penerima")),
            ("Telepon", record.get("hp_pengirim"), "Telepon", record.get("hp_penerima")),
            ("Alamat", record.get("alamat_pengirim"), "Alamat", record.get("alamat_penerima")),
            ("Kota Asal", record.get("kota_asal"), "Tujuan", record.get("kota_tujuan")),
        ]
        for row_idx, (label_l, value_l, label_r, value_r) in enumerate(pihak_rows, start=5):
            ws.row_dimensions[row_idx].height = 30 if row_idx in (7, 8) else 22
            ws.merge_cells(start_row=row_idx, start_column=2, end_row=row_idx, end_column=3)
            ws.merge_cells(start_row=row_idx, start_column=5, end_row=row_idx, end_column=6)
            _set_label_value(ws, row_idx, 1, 2, value_l, label_l, label_font, body_font, left, wrap)
            _set_label_value(ws, row_idx, 4, 5, value_r, label_r, label_font, body_font, left, wrap)

        _merge_section(ws, "A10:F10", "INFORMASI PENGIRIMAN", section_fill, section_font, center)
        for row_idx in (11, 12, 13):
            ws.merge_cells(start_row=row_idx, start_column=2, end_row=row_idx, end_column=3)
            ws.merge_cells(start_row=row_idx, start_column=5, end_row=row_idx, end_column=6)
        _set_label_value(ws, 11, 1, 2, record.get("status_resi"), "Status Resi", label_font, body_font, left, wrap)
        _set_label_value(ws, 11, 4, 5, _tanggal_excel(record.get("tanggal_keluar")), "Tanggal Keluar", label_font, body_font, left, wrap)
        if isinstance(ws.cell(11, 5).value, date):
            ws.cell(11, 5).number_format = "dd/mm/yyyy"
        _set_label_value(ws, 12, 1, 2, record.get("truk"), "Truk", label_font, body_font, left, wrap)
        _set_label_value(ws, 12, 4, 5, record.get("no_manifest"), "No. Manifest", label_font, body_font, left, wrap)
        _set_label_value(ws, 13, 1, 2, record.get("ket_buku_gudang"), "Catatan Gudang", label_font, body_font, left, wrap)
        _set_label_value(ws, 13, 4, 5, record.get("ket_manifest"), "Catatan Manifest", label_font, body_font, left, wrap)

        _merge_section(ws, "A15:E15", "RINCIAN BARANG", section_fill, section_font, center)
        for col, label in enumerate(("NO.", "NAMA BARANG", "KOLI", "BERAT (KG)", "KUBIK (M³)"), start=1):
            cell = ws.cell(16, col, label)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center
            cell.border = bottom_border

        detail_rows = record.get("details") or []
        total_koli = Decimal("0")
        total_berat = Decimal("0")
        total_cbm = Decimal("0")
        for detail_index, detail in enumerate(detail_rows, start=1):
            row_no = 16 + detail_index
            values = [
                detail_index,
                detail.get("nama"),
                _angka_excel(detail.get("qty")),
                _angka_excel(detail.get("berat")),
                _angka_excel(detail.get("cbm")),
            ]
            for col, value in enumerate(values, start=1):
                cell = ws.cell(row_no, col)
                if isinstance(value, str):
                    _set_safe_text(cell, value)
                else:
                    cell.value = value
                cell.font = body_font
                cell.alignment = right if col in (1, 3, 4, 5) else wrap
                cell.border = bottom_border
                if detail_index % 2 == 0:
                    cell.fill = alt_fill
                if col == 3 and isinstance(value, (int, float)):
                    total_koli += Decimal(str(value))
                elif col == 4 and isinstance(value, (int, float)):
                    total_berat += Decimal(str(value))
                elif col == 5 and isinstance(value, (int, float)):
                    total_cbm += Decimal(str(value))
            ws.row_dimensions[row_no].height = 22

        if not detail_rows:
            empty_row = 17
            ws.merge_cells(start_row=empty_row, start_column=1, end_row=empty_row, end_column=5)
            empty_cell = ws.cell(empty_row, 1, "Tidak ada rincian barang tersimpan.")
            empty_cell.font = Font(name="Aptos", size=9, italic=True, color=muted)
            empty_cell.alignment = left
            detail_rows = []

        if detail_rows:
            ws.auto_filter.ref = f"A16:E{16 + len(detail_rows)}"

        total_row = 16 + max(len(detail_rows), 1) + 1
        ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=2)
        total_cell = ws.cell(total_row, 1, "TOTAL")
        total_cell.font = header_font
        total_cell.fill = header_fill
        total_cell.alignment = right
        for col, value in ((3, float(total_koli)), (4, float(total_berat)), (5, float(total_cbm))):
            cell = ws.cell(total_row, col, value)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = right
            cell.number_format = '#,##0.###'

        finance_title_row = total_row + 2
        _merge_section(
            ws, f"A{finance_title_row}:F{finance_title_row}",
            "ONGKIR & PEMBAYARAN", section_fill, section_font, center,
        )
        finance_rows = [
            ("Subtotal Ongkir", record.get("subtotal_ongkir"), "Tarif / Kg", record.get("ongkir_per_kg"), "Jenis Pajak", record.get("jenis_pajak")),
            ("Total Ongkir", record.get("total_ongkir"), "Tarif / m³", record.get("ongkir_per_cbm"), "Pembayaran", record.get("pembayaran")),
            ("Tgl. Pembayaran", _tanggal_excel(record.get("tanggal_pembayaran_resi")), "Dibuat Oleh", record.get("created_by_name"), "Diubah Oleh", record.get("updated_by_name")),
        ]
        for row_offset, values in enumerate(finance_rows, start=finance_title_row + 1):
            for pair_idx in range(3):
                label, value = values[pair_idx * 2: pair_idx * 2 + 2]
                label_col = 1 + pair_idx * 2
                value_col = label_col + 1
                label_cell = ws.cell(row_offset, label_col, label)
                label_cell.font = label_font
                label_cell.alignment = left
                value_cell = ws.cell(row_offset, value_col)
                if isinstance(value, (date, datetime)):
                    value_cell.value = value
                    value_cell.number_format = "dd/mm/yyyy"
                elif isinstance(value, (int, float, Decimal)) or value is None:
                    value_cell.value = _angka_excel(value)
                else:
                    _set_safe_text(value_cell, value)
                value_cell.font = body_font
                value_cell.alignment = wrap
                if label in ("Subtotal Ongkir", "Total Ongkir") and isinstance(value_cell.value, (int, float)):
                    value_cell.number_format = '"Rp" #,##0'
                elif label.startswith("Tarif") and isinstance(value_cell.value, (int, float)):
                    value_cell.number_format = '"Rp" #,##0'
                for cell in (label_cell, value_cell):
                    cell.border = bottom_border
                    if row_offset % 2 == 0:
                        cell.fill = alt_fill

        end_row = finance_title_row + len(finance_rows)
        ws.print_area = f"A1:F{end_row}"
        ws.sheet_properties.pageSetUpPr.fitToPage = True

    if batalkan and batalkan():
        workbook.close()
        return False

    Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target_path)
    workbook.close()
    return True


def _merge_section(ws, cell_range, text, fill, font, alignment):
    ws.merge_cells(cell_range)
    anchor = cell_range.split(":", 1)[0]
    cell = ws[anchor]
    cell.value = text
    cell.fill = fill
    cell.font = font
    cell.alignment = alignment
    for row in ws[cell_range]:
        for merged_cell in row:
            merged_cell.fill = fill


_LABEL_VALUE_BORDER = None

def _set_label_value(ws, row, label_col, value_col, value, label, label_font, body_font, alignment, wrap_alignment):
    global _LABEL_VALUE_BORDER
    if _LABEL_VALUE_BORDER is None:
        from openpyxl.styles import Border, Side
        _LABEL_VALUE_BORDER = Border(bottom=Side(style="hair", color="E2E8F0"))
    label_cell = ws.cell(row, label_col, label)
    label_cell.font = label_font
    label_cell.alignment = alignment
    label_cell.border = _LABEL_VALUE_BORDER
    value_cell = ws.cell(row, value_col)
    if isinstance(value, (date, datetime)):
        value_cell.value = value
        value_cell.number_format = "dd/mm/yyyy"
    elif isinstance(value, (int, float, Decimal)):
        value_cell.value = _angka_excel(value)
    else:
        _set_safe_text(value_cell, value)
    value_cell.font = body_font
    value_cell.alignment = wrap_alignment
    value_cell.border = _LABEL_VALUE_BORDER


def _format_tanggal_tampilan(value):
    tanggal = _tanggal_excel(value)
    if isinstance(tanggal, date):
        return tanggal.strftime("%d/%m/%Y")
    return str(tanggal or "-")


def ekspor_resi_kuartalan(
    kode_cabang: str,
    provinsi: str,
    tahun: int,
    direktori: str,
    *,
    batalkan=None,
    lapor=None,
) -> dict:
    """Buat workbook per kuartal khusus satu provinsi, sheet Resi terbaru di depan."""
    tahun = int(tahun)
    wilayah = _normalisasi_provinsi(provinsi)
    if not wilayah:
        raise ValueError("Provinsi tujuan harus dipilih sebelum ekspor.")
    periods = buat_periode_kuartal(tahun)
    target_dir = Path(direktori)
    target_dir.mkdir(parents=True, exist_ok=True)
    hasil = {
        "files": [], "total_resi": 0, "empty_quarters": [],
        "cancelled": False, "provinsi": wilayah,
    }

    for period in periods:
        if batalkan and batalkan():
            hasil["cancelled"] = True
            break
        q = period["kuartal"]
        if lapor:
            lapor(f"Mengambil data {period['label']} · {wilayah}...")
        records = ambil_data_resi_kuartal(
            kode_cabang, period["mulai"], period["sampai_exclusive"], wilayah
        )
        if not records:
            hasil["empty_quarters"].append(q)
            continue

        target = target_dir / buat_nama_file_arsip(kode_cabang, wilayah, tahun, q)
        temp_fd, temp_path = tempfile.mkstemp(
            prefix=f".Arsip_Resi_{tahun}_Q{q}_", suffix=".tmp.xlsx", dir=str(target_dir)
        )
        os.close(temp_fd)
        try:
            sukses = _buat_workbook_kuartal(
                records, tahun, q, kode_cabang, wilayah, temp_path,
                lapor=lapor, batalkan=batalkan,
            )
            if not sukses or (batalkan and batalkan()):
                hasil["cancelled"] = True
                break
            os.replace(temp_path, target)
            hasil["files"].append(str(target))
            hasil["total_resi"] += len(records)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    if batalkan and batalkan():
        hasil["cancelled"] = True
    return hasil

