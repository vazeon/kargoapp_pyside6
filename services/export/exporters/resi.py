# services/export/exporters/resi.py
"""Exporter arsip Resi per kuartal.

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
                r.updated_by_name, r.revision,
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
                        "created_by_name", "updated_by_name", "revision",
                    )
                }
                current["details"] = []

            if row["detail_id"] is not None:
                detail = {
                    "nama": str(row["detail_nama_barang"] or "").strip(),
                    "qty": row["detail_koli"],
                    "berat": row["detail_berat"],
                    "cbm": row["detail_cbm"],
                    "id_detail": row["detail_id"],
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
        from openpyxl.styles import Alignment, Border, Font, Side
        from openpyxl.worksheet.page import PageMargins
    except ImportError as exc:
        raise RuntimeError(
            "Library openpyxl belum terpasang. Jalankan: "
            "python -m pip install openpyxl"
        ) from exc

    # Ikuti font default Excel; gunakan teks hitam dan garis tipis tanpa fill/highlight.
    text_color = "000000"
    thin = Side(style="thin", color=text_color)
    bottom_border = Border(bottom=thin)
    title_font = Font(size=15, bold=True, color=text_color)
    section_font = Font(size=10, bold=True, color=text_color)
    header_font = Font(size=10, bold=True, color=text_color)
    body_font = Font(size=10, color=text_color)
    label_font = Font(size=9, bold=True, color=text_color)
    link_font = body_font
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)

    workbook = Workbook()
    index = workbook.active
    index.title = "INDEX"
    index.sheet_view.showGridLines = True
    index.sheet_properties.pageSetUpPr.fitToPage = True
    index.page_setup.orientation = "landscape"
    index.page_setup.fitToWidth = 1
    index.page_setup.fitToHeight = 0
    index.page_margins = PageMargins(left=0.25, right=0.25, top=0.5, bottom=0.5)

    index.merge_cells("A1:M1")
    index["A1"] = f"ARSIP RESI {tahun} · Q{kuartal}"
    index["A1"].font = title_font
    index["A1"].alignment = center
    index.row_dimensions[1].height = 28
    index.merge_cells("A2:M2")
    actual_count = sum(1 for item in records if not item.get("_is_template"))
    index["A2"] = f"Cabang: {kode_cabang} · Provinsi: {provinsi} · Total Resi: {actual_count}"
    index["A2"].font = Font(size=10, italic=True, color=text_color)
    index["A2"].alignment = left

    headers = [
        "NO.", "NO. RESI", "TANGGAL", "PENGIRIM", "PENERIMA",
        "KOTA ASAL", "TUJUAN", "JUMLAH JENIS BARANG", "KOLI",
        "BERAT (KG)", "KUBIK (M³)", "TOTAL ONGKIR", "PEMBAYARAN",
    ]
    for col, label in enumerate(headers, start=1):
        cell = index.cell(4, col, label)
        cell.font = header_font
        cell.alignment = center
        cell.border = bottom_border
    widths = [7, 20, 14, 26, 26, 20, 24, 17, 12, 14, 14, 18, 20]
    for col, width in enumerate(widths, start=1):
        index.column_dimensions[chr(64 + col)].width = width

    used_names = {"index", "template_resi"}
    index_position = 0
    for position, record in enumerate(records, start=1):
        if batalkan and batalkan():
            break
        if record.get("_is_template"):
            record["_sheet_name"] = "TEMPLATE_RESI"
            continue
        nama_sheet = _buat_nama_sheet(record.get("no_resi"), used_names)
        record["_sheet_name"] = nama_sheet
        index_position += 1
        row_no = index_position + 4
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
        link_cell = index.cell(row_no, 2)
        link_cell.hyperlink = f"#'{nama_sheet}'!A1"
        if index_values[2]:
            index.cell(row_no, 3).number_format = "dd/mm/yyyy"
        for col in (9, 10, 11):
            index.cell(row_no, col).number_format = '#,##0.###'
        index.cell(row_no, 12).number_format = '"Rp" #,##0'

    # Muat identitas perusahaan dan logo yang sama dengan dokumen print Resi.
    try:
        from config import DATA_CLIENT
        client_data = DATA_CLIENT if isinstance(DATA_CLIENT, dict) else {}
    except Exception:
        client_data = {}

    company_name = str(client_data.get("nama_perusahaan") or "PT KARGO EKSPEDISI").strip()
    company_address = str(client_data.get("alamat_perusahaan") or "").strip()
    company_phone = str(client_data.get("telp_perusahaan") or "").strip()
    logo_text = str(client_data.get("logo_text_html") or "KARGO EKSPEDISI").strip()
    logo_text = re.sub(r"<[^>]*>", "", logo_text)
    logo_text = (logo_text.replace("&amp;", "&").replace("&nbsp;", " ")
                 .replace("&lt;", "<").replace("&gt;", ">")
                 .replace("&quot;", '"').replace("&#39;", "'"))

    project_root = Path(__file__).resolve().parents[3]
    logo_setting = str(client_data.get("logo_path") or "assets/logo/logo_mahkota_kargo.png").strip()
    logo_path = Path(logo_setting).expanduser()
    if not logo_path.is_absolute():
        logo_path = project_root / logo_path

    from openpyxl.styles import Alignment, Border, Font, Side

    black = "000000"
    thin = Side(style="thin", color=black)
    no_side = Side(style=None)
    brand_blue = "0D47A1"
    title_font = Font(size=15, bold=True, color=black)
    brand_font = Font(size=19, bold=True, color=brand_blue)
    company_font = Font(size=13, bold=True, color=black)
    company_detail_font = Font(size=10, color=black)
    section_font = Font(size=11, bold=True, color=black)
    header_font = Font(size=11, bold=True, color=black)
    body_font = Font(size=10, color=black)
    body_bold_font = Font(size=10, bold=True, color=black)
    note_font = Font(size=9, italic=True, color=black)
    total_font = Font(size=11, bold=True, color=black)
    date_font = Font(size=12, bold=True, color=black)
    rekening_font = Font(size=12, color=black)

    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    left_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)
    left_top_wrap = Alignment(horizontal="left", vertical="top", wrap_text=True)
    right = Alignment(horizontal="right", vertical="center")

    def _border_range(ws, cell_range, *, top=False, bottom=False, left_edge=False, right_edge=False):
        """Pasang border hanya di sisi luar range agar garis tabel tidak berlapis."""
        from openpyxl.utils.cell import range_boundaries
        min_col, min_row, max_col, max_row = range_boundaries(cell_range)
        for row_idx in range(min_row, max_row + 1):
            for col_idx in range(min_col, max_col + 1):
                cell = ws.cell(row_idx, col_idx)
                cell.border = Border(
                    left=thin if left_edge and col_idx == min_col else no_side,
                    right=thin if right_edge and col_idx == max_col else no_side,
                    top=thin if top and row_idx == min_row else no_side,
                    bottom=thin if bottom and row_idx == max_row else no_side,
                )

    def _merge_value(ws, cell_range, value, *, font=None, alignment=None,
                     border_sides=None, number_format=None):
        ws.merge_cells(cell_range)
        anchor = cell_range.split(":", 1)[0]
        cell = ws[anchor]
        if isinstance(value, str):
            _set_safe_text(cell, value)
        else:
            cell.value = value
        if font is not None:
            cell.font = font
        if alignment is not None:
            cell.alignment = alignment
        if number_format:
            cell.number_format = number_format
        if border_sides:
            _border_range(ws, cell_range, **border_sides)
        return cell

    def _kota_tampilan(value):
        teks = str(value or "").strip()
        if not teks or teks.lower() == "none" or teks == "-":
            return str(provinsi or "").strip()
        return teks.split(" - ")[-1].strip()

    def _teks_rekening(record):
        key = "rekening_pajak" if str(record.get("jenis_pajak") or "").strip().upper().startswith("PAJAK") else "rekening_nonpajak"
        raw = client_data.get(key, [])
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                raw = [raw] if raw.strip() else []
        if not isinstance(raw, list):
            return ""
        lines = []
        for item in raw:
            text = str(item or "").strip()
            if not text:
                continue
            parts = [part.strip() for part in text.split(",")]
            if len(parts) >= 3:
                lines.append(f"{parts[0]} {parts[1]}\na.n. {parts[2]}")
            elif len(parts) == 2:
                lines.append(f"{parts[0]}\na.n. {parts[1]}")
            else:
                lines.append(text)
        return "\n\n".join(lines)

    # Sheet detail mengikuti susunan nota cetak: kop, pihak, tujuan,
    # rincian barang, total, lalu area tanda tangan dan pembayaran.
    for position, record in enumerate(records, start=1):
        if batalkan and batalkan():
            break
        sheet_name = record.get("_sheet_name")
        if not sheet_name:
            continue
        if lapor:
            lapor(f"Q{kuartal}: membuat sheet {position}/{len(records)} · {record.get('no_resi')}")

        ws = workbook.create_sheet(title=sheet_name)
        ws.sheet_view.showGridLines = True
        ws.sheet_view.zoomScale = 85
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        # Formulir Resi menggunakan NCR 9 1/2 x 11 inci (2 rangkap).
        # Ukuran fisik disimpan sebagai custom paper size; orientasi landscape
        # mengikuti layout nota yang lebar.
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = 256  # User-defined paper size.
        ws.page_setup.paperWidth = "9.5in"
        ws.page_setup.paperHeight = "11in"
        ws.page_setup.fitToWidth = 1
        # Biarkan tinggi bertambah menjadi beberapa halaman bila detail banyak.
        ws.page_setup.fitToHeight = 0
        ws.print_title_rows = "12:12"
        ws.page_margins = PageMargins(left=0.22, right=0.22, top=0.28, bottom=0.28, header=0.1, footer=0.1)
        ws.print_options.gridLines = False
        ws.print_options.horizontalCentered = True

        # 20 kolom proporsional: 5% nomor, 55% deskripsi, 10% koli,
        # 15% berat, dan 15% kubikasi seperti pada nota cetak.
        for col_idx in range(1, 21):
            ws.column_dimensions[chr(64 + col_idx)].width = 7.2

        # Header kiri: logo + nama brand.
        ws.row_dimensions[1].height = 24
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[3].height = 20
        _merge_value(ws, "B1:H3", logo_text or "KARGO EKSPEDISI", font=brand_font, alignment=left)
        try:
            if logo_path.is_file():
                from openpyxl.drawing.image import Image as XLImage
                logo = XLImage(str(logo_path))
                logo.width = 50
                logo.height = 50
                ws.add_image(logo, "A1")
        except Exception:
            # Ekspor tetap dapat berjalan bila file logo tidak tersedia/valid.
            pass

        # Header tengah: identitas perusahaan.
        _merge_value(ws, "I1:O1", company_name, font=company_font, alignment=center)
        _merge_value(ws, "I2:O2", f"📍 {company_address}" if company_address else "",
                     font=company_detail_font, alignment=center)
        _merge_value(ws, "I3:O3", f"☎ {company_phone}" if company_phone else "",
                     font=company_detail_font, alignment=center)

        # Kotak tanggal dan nomor Resi di kanan atas.
        _merge_value(ws, "P1:R1", "TGL.", font=header_font, alignment=center,
                     border_sides={"top": True, "bottom": True, "left_edge": True, "right_edge": True})
        _merge_value(ws, "S1:T1", "NO. RESI", font=header_font, alignment=center,
                     border_sides={"top": True, "bottom": True, "left_edge": True, "right_edge": True})
        tanggal_value = _tanggal_excel(record.get("tanggal_masuk"))
        date_cell = _merge_value(ws, "P2:R2", tanggal_value, font=date_font, alignment=center,
                                 border_sides={"top": True, "bottom": True, "left_edge": True, "right_edge": True})
        if isinstance(tanggal_value, date):
            date_cell.number_format = "dd/mm/yyyy"
        _merge_value(ws, "S2:T2", str(record.get("no_resi") or ""), font=date_font, alignment=center,
                     border_sides={"top": True, "bottom": True, "left_edge": True, "right_edge": True})

        # Data pengirim dan penerima, tanpa kotak atau warna latar.
        ws.row_dimensions[4].height = 10
        _merge_value(ws, "A5:J5", "PENGIRIM :", font=section_font, alignment=left)
        _merge_value(ws, "K5:T5", "PENERIMA :", font=section_font, alignment=left)
        ws.row_dimensions[5].height = 22
        _merge_value(ws, "A6:J6", record.get("pengirim") or "", font=body_bold_font, alignment=left)
        _merge_value(ws, "K6:T6", record.get("penerima") or "", font=body_bold_font, alignment=left)
        ws.row_dimensions[6].height = 20
        _merge_value(ws, "A7:J7", record.get("hp_pengirim") or "", font=body_font, alignment=left)
        _merge_value(ws, "K7:T7", record.get("hp_penerima") or "", font=body_font, alignment=left)
        ws.row_dimensions[7].height = 20
        _merge_value(ws, "A8:J8", record.get("alamat_pengirim") or "", font=body_font, alignment=left_wrap)
        _merge_value(ws, "K8:T8", record.get("alamat_penerima") or "", font=body_font, alignment=left_wrap)
        ws.row_dimensions[8].height = 24
        ws.row_dimensions[9].height = 8
        ws.row_dimensions[10].height = 7
        tujuan_label = _kota_tampilan(record.get("kota_tujuan"))
        _merge_value(ws, "K11:T11", f"KOTA: {tujuan_label}" if tujuan_label else "",
                     font=Font(size=11, color=black), alignment=left)
        ws.row_dimensions[11].height = 18

        # Tabel barang dengan proporsi kolom dan gaya garis seperti print-out.
        header_row = 12
        body_start = header_row + 1
        ws.row_dimensions[header_row].height = 25
        header_ranges = (
            ("A12:A12", "NO"),
            ("B12:L12", "DESKRIPSI BARANG"),
            ("M12:N12", "KOLI"),
            ("O12:Q12", "BERAT (KG)"),
            ("R12:T12", "KUBIKASI (M3)"),
        )
        for cell_range, label in header_ranges:
            _merge_value(ws, cell_range, label, font=header_font, alignment=center,
                         border_sides={"top": True, "bottom": True, "left_edge": True, "right_edge": True})

        detail_rows = record.get("details") or []
        body_count = max(4, len(detail_rows))
        total_koli = Decimal("0")
        total_berat = Decimal("0")
        total_cbm = Decimal("0")
        body_ranges = ("A{row}:A{row}", "B{row}:L{row}", "M{row}:N{row}",
                       "O{row}:Q{row}", "R{row}:T{row}")
        for detail_index in range(body_count):
            row_no = body_start + detail_index
            ws.row_dimensions[row_no].height = 15  # Default Excel (15 pt), bukan 31 pt.
            detail = detail_rows[detail_index] if detail_index < len(detail_rows) else {}
            raw_qty = detail.get("qty")
            qty_value = _angka_excel(raw_qty)
            weight_value = _angka_excel(detail.get("berat"))
            cbm_value = _angka_excel(detail.get("cbm"))
            values = (
                detail_index + 1,
                detail.get("nama") or "",
                qty_value if qty_value is not None else (str(raw_qty or "").strip()),
                weight_value,
                cbm_value,
            )
            for (cell_range_template, value), alignment in zip(
                zip(body_ranges, values), (center, left_wrap, center, center, center)
            ):
                cell_range = cell_range_template.format(row=row_no)
                cell = _merge_value(ws, cell_range, value, font=body_font, alignment=alignment)
                _border_range(ws, cell_range, left_edge=True, right_edge=True)
                if cell_range.startswith("M") and isinstance(qty_value, (int, float)):
                    total_koli += Decimal(str(qty_value))
                elif cell_range.startswith("O") and isinstance(weight_value, (int, float)):
                    total_berat += Decimal(str(weight_value))
                elif cell_range.startswith("R") and isinstance(cbm_value, (int, float)):
                    total_cbm += Decimal(str(cbm_value))

        # Bila detail lama tidak berisi total numerik, gunakan ringkasan header.
        if total_koli == 0:
            fallback = _angka_excel(record.get("koli"))
            if isinstance(fallback, (int, float)):
                total_koli = Decimal(str(fallback))
        if total_berat == 0:
            fallback = _angka_excel(record.get("berat"))
            if isinstance(fallback, (int, float)):
                total_berat = Decimal(str(fallback))
        if total_cbm == 0:
            fallback = _angka_excel(record.get("cbm"))
            if isinstance(fallback, (int, float)):
                total_cbm = Decimal(str(fallback))

        total_row = body_start + body_count
        ws.row_dimensions[total_row].height = 27
        _merge_value(ws, f"A{total_row}:F{total_row}", "NOTE: ISI PAKET TIDAK DIPERIKSA",
                     font=note_font, alignment=left,
                     border_sides={"top": True, "bottom": True, "left_edge": True})
        _merge_value(ws, f"G{total_row}:L{total_row}", "TOTAL :", font=total_font,
                     alignment=right,
                     border_sides={"top": True, "bottom": True, "right_edge": True})
        totals = (
            (f"M{total_row}:N{total_row}", total_koli),
            (f"O{total_row}:Q{total_row}", total_berat),
            (f"R{total_row}:T{total_row}", total_cbm),
        )
        for cell_range, value in totals:
            output = float(value) if value != 0 else "-"
            cell = _merge_value(ws, cell_range, output, font=total_font, alignment=center,
                                border_sides={"top": True, "bottom": True,
                                              "left_edge": True, "right_edge": True})
            if isinstance(output, (int, float)):
                cell.number_format = "#,##0.##"

        # Area tanda tangan dan pembayaran mengikuti posisi di bagian bawah nota.
        footer_row = total_row + 2
        ws.row_dimensions[total_row + 1].height = 8
        ws.row_dimensions[footer_row].height = 23
        admin_name = str(record.get("created_by_name") or record.get("created_by_username") or "ADMIN").strip().upper()
        signature_blocks = (
            (f"A{footer_row}:C{footer_row}", "ADMIN"),
            (f"D{footer_row}:F{footer_row}", "DRIVER"),
            (f"G{footer_row}:I{footer_row}", "PENERIMA"),
        )
        for cell_range, label in signature_blocks:
            _merge_value(ws, cell_range, label, font=section_font, alignment=center)
        _merge_value(ws, f"J{footer_row}:T{footer_row}", "PEMBAYARAN :",
                     font=section_font, alignment=center)

        signature_end = footer_row + 5
        for row_no in range(footer_row + 1, signature_end + 1):
            ws.row_dimensions[row_no].height = 19
        _merge_value(ws, f"A{signature_end}:C{signature_end}", f"( {admin_name or 'ADMIN'} )",
                     font=body_bold_font, alignment=center)
        _merge_value(ws, f"D{signature_end}:F{signature_end}", "( .................... )",
                     font=body_font, alignment=center)
        _merge_value(ws, f"G{signature_end}:I{signature_end}", "( .................... )",
                     font=body_font, alignment=center)
        rekening_text = _teks_rekening(record)
        if rekening_text:
            _merge_value(ws, f"N{footer_row + 1}:T{signature_end}", rekening_text,
                         font=rekening_font, alignment=left_top_wrap)

        ws.print_area = f"A1:T{signature_end}"
        if record.get("_is_template"):
            ws.sheet_state = "hidden"

    if batalkan and batalkan():
        workbook.close()
        return False

    from services.data_exchange.resi import tambahkan_metadata_workbook_resi
    tambahkan_metadata_workbook_resi(workbook, records, kode_cabang)

    Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target_path)
    workbook.close()
    return True


def _merge_section(ws, cell_range, text, font, alignment):
    from openpyxl.styles import Border, Side

    ws.merge_cells(cell_range)
    anchor = cell_range.split(":", 1)[0]
    cell = ws[anchor]
    cell.value = text
    cell.font = font
    cell.alignment = alignment
    for row in ws[cell_range]:
        for merged_cell in row:
            merged_cell.border = Border(bottom=Side(style="thin", color="000000"))


_LABEL_VALUE_BORDER = None

def _set_label_value(ws, row, label_col, value_col, value, label, label_font, body_font, alignment, wrap_alignment):
    global _LABEL_VALUE_BORDER
    if _LABEL_VALUE_BORDER is None:
        from openpyxl.styles import Border, Side
        _LABEL_VALUE_BORDER = Border(bottom=Side(style="thin", color="000000"))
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
        "smart_merge_ready": True,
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
        template_record = {
            "_is_template": True,
            "no_resi": "",
            "tanggal_masuk": "",
            "tanggal_keluar": "",
            "pengirim": "", "hp_pengirim": "", "alamat_pengirim": "", "kota_asal": "",
            "penerima": "", "hp_penerima": "", "alamat_penerima": "",
            "kota_tujuan": f"{wilayah} - ",
            "nama_barang": "", "koli": 0, "berat": 0, "cbm": 0,
            "ongkir_per_kg": 0, "ongkir_per_cbm": 0, "subtotal_ongkir": 0,
            "jenis_pajak": "NONPAJAK", "total_ongkir": 0, "pembayaran": "",
            "status_resi": "DI GUDANG", "truk": "", "ket_buku_gudang": "",
            "no_manifest": "", "ket_manifest": "", "rincian_json": "[]",
            "created_by_name": "ADMIN", "created_by_username": "ADMIN",
            "updated_by_name": "", "revision": 0,
            "details": [{}, {}, {}, {}],
        }
        records_to_render = list(records) + [template_record]
        temp_fd, temp_path = tempfile.mkstemp(
            prefix=f".Arsip_Resi_{tahun}_Q{q}_", suffix=".tmp.xlsx", dir=str(target_dir)
        )
        os.close(temp_fd)
        try:
            sukses = _buat_workbook_kuartal(
                records_to_render, tahun, q, kode_cabang, wilayah, temp_path,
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



class ResiExporter:
    """Adapter worker untuk ekspor arsip Resi yang berada di modul ini."""

    def __init__(self, kode_cabang, provinsi, tahun, direktori):
        self.kode_cabang = str(kode_cabang or "").strip().upper()
        self.provinsi = str(provinsi or "").strip().upper()
        self.tahun = int(tahun)
        self.direktori = str(direktori or "")

    def export(self, progress=None, cancelled=None):
        progress = progress or (lambda *_args: None)
        cancelled = cancelled or (lambda: False)
        return ekspor_resi_kuartalan(
            self.kode_cabang,
            self.provinsi,
            self.tahun,
            self.direktori,
            batalkan=cancelled,
            lapor=lambda message: progress(0, 0, str(message or "")),
        )
