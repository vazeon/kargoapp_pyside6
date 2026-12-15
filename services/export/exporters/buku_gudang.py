# services/export/exporters/buku_gudang.py
"""Exporter tahunan Buku Gudang.

Modul ini tidak mengimpor tab UI. Ketergantungan skema tabel disuntikkan oleh
TabBukuGudang ketika exporter dibuat sehingga pemindahan logika ekspor tidak
membuat import siklik dan format workbook lama tetap dipertahankan.
"""

from __future__ import annotations

import os
import tempfile
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

BUKU_GUDANG_COLUMN_WIDTH_MIN = 20
BUKU_GUDANG_COLUMN_WIDTH_MAX = 1500
BUKU_GUDANG_FALLBACK_COLUMN_WIDTH = 110


class BukuGudangExporter:
    """Membuat satu workbook tahunan untuk semua wilayah dan status."""

    def __init__(
        self,
        kode_cabang,
        tahun,
        bulan_terakhir,
        provinsi_list,
        output_path,
        column_widths_px=None,
        *,
        db_service,
        db_index,
        group_rows,
        headers,
        default_widths,
        right_align_columns,
        format_angka_indonesia,
        status_colors_getter,
        month_names,
    ):
        self.kode_cabang = str(kode_cabang or "PUSAT").strip().upper()
        self.tahun = int(tahun)
        self.bulan_terakhir = int(bulan_terakhir)
        self.provinsi_list = tuple(
            str(item).strip() for item in (provinsi_list or ()) if str(item).strip()
        )
        self.output_path = str(output_path)
        self.db_service = db_service
        self.db_index = db_index
        self.group_rows = group_rows
        self.headers = tuple(headers or ())
        self.default_widths = tuple(default_widths or ())
        self.right_align_columns = tuple(right_align_columns or ())
        self.format_angka_indonesia = format_angka_indonesia
        self.status_colors_getter = status_colors_getter
        self.month_names = tuple(month_names or ())

        if not self.headers:
            raise ValueError("Header Buku Gudang tidak tersedia untuk ekspor.")
        if len(self.month_names) < 12:
            raise ValueError("Daftar nama bulan tidak lengkap.")

        if not column_widths_px:
            column_widths_px = self.default_widths
        widths = []
        for index in range(len(self.headers)):
            try:
                width = int(column_widths_px[index])
            except (IndexError, TypeError, ValueError):
                width = (
                    int(self.default_widths[index])
                    if index < len(self.default_widths)
                    else BUKU_GUDANG_FALLBACK_COLUMN_WIDTH
                )
            widths.append(
                min(
                    max(BUKU_GUDANG_COLUMN_WIDTH_MIN, width),
                    BUKU_GUDANG_COLUMN_WIDTH_MAX,
                )
            )
        self.column_widths_px = tuple(widths)

    @staticmethod
    def _status_penagihan(no_invoice, status_invoice):
        status = str(status_invoice or "").strip().upper()
        if status:
            return status
        return "BELUM INVOICE" if not str(no_invoice or "").strip() else "BELUM LUNAS"

    @staticmethod
    def _tanggal_excel(value):
        teks = str(value or "").strip()
        if not teks:
            return None
        try:
            return datetime.strptime(teks[:10], "%Y-%m-%d").date()
        except ValueError:
            return teks

    @staticmethod
    def _angka_excel(value):
        if value in (None, ""):
            return None
        try:
            nilai = Decimal(str(value).strip())
        except Exception:
            teks = str(value).strip().replace("Rp", "").replace(" ", "")
            # Fallback untuk angka yang sudah ditulis dalam format Indonesia.
            try:
                nilai = Decimal(teks.replace(".", "").replace(",", "."))
            except Exception:
                return None
        if not nilai.is_finite():
            return None
        if nilai == nilai.to_integral_value():
            return int(nilai)
        return float(nilai)

    def _kota_tujuan_dari_tujuan(self, tujuan):
        """Tampilkan nama kota tanpa prefix provinsi, mengikuti format tabel UI."""
        teks = str(tujuan or "").strip().upper()
        if not teks:
            return "-"

        # Nilai database dapat berbentuk "PROVINSI - KOTA". Tabel UI juga
        # melepas prefix provinsi tersebut sehingga ekspor menampilkan kota saja.
        for provinsi in sorted(self.provinsi_list, key=len, reverse=True):
            prefix = provinsi.upper()
            if not teks.startswith(prefix):
                continue
            suffix = teks[len(prefix):].lstrip()
            if not suffix or suffix.startswith("-"):
                kota = suffix.removeprefix("-").strip()
                return kota or "-"

        # Nilai yang sudah berupa kota, misalnya SAMARINDA, tetap dipertahankan.
        return teks

    def _warna_teks_delegate(self, status_invoice, status_resi):
        """Ambil warna teks status sesuai FastPaintDelegate Buku Gudang."""
        invoice = str(status_invoice or "").strip().upper()
        resi = str(status_resi or "").strip().upper()

        # Delegate tidak mewarnai DI GUDANG kecuali status tagihan MACET.
        if resi == "DI GUDANG" and invoice != "MACET":
            return None

        # Workbook memakai latar terang, jadi gunakan varian warna Light Mode
        # agar warna status tetap terbaca pada Excel.
        _background, foreground = self.status_colors_getter(
            is_dark=False,
            status=f"{invoice}|{resi}",
            is_alternate_row=False,
        )
        if foreground is None:
            return None
        try:
            return foreground.name().lstrip("#").upper()
        except (AttributeError, RuntimeError):
            return None

    def _ambil_peta_nama_kapal(self, rows):
        """Ambil metadata nama kapal per perjalanan tanpa menyalin seluruh baris Resi."""
        if not rows:
            return {}
        tahun_keluar = {
            str(row[self.db_index.KELUAR] or "").strip()[:4]
            for row in rows
            if len(row) > self.db_index.KELUAR
            and str(row[self.db_index.KELUAR] or "").strip()[:4].isdigit()
        }
        kapal_by_trip = {}
        trip_ambiguous = set()
        try:
            for tahun in sorted(tahun_keluar):
                if self._cancelled():
                    break
                for manifest in self.db_service.ambil_histori_manifest(self.kode_cabang, tahun) or ():
                    if len(manifest) < 4:
                        continue
                    tanggal = str(manifest[0] or "").strip()
                    truk = str(manifest[2] or "").strip().casefold()
                    nama_kapal = str(manifest[3] or "").strip().upper()
                    if not tanggal or not truk or not nama_kapal:
                        continue
                    key = (tanggal, truk)
                    existing = kapal_by_trip.get(key)
                    if existing is None:
                        kapal_by_trip[key] = nama_kapal
                    elif existing.casefold() != nama_kapal.casefold():
                        trip_ambiguous.add(key)
        except Exception:
            # Nama kapal hanya metadata pelengkap; kegagalan lookup tidak boleh
            # menggagalkan ekspor Resi dan status Buku Gudang.
            kapal_by_trip.clear()
            trip_ambiguous.clear()
        for key in trip_ambiguous:
            kapal_by_trip.pop(key, None)
        return kapal_by_trip

    def _buat_baris_excel(self, group, kapal_by_trip):
        row = group[0]

        def raw(index, default=""):
            return row[index] if len(row) > index and row[index] is not None else default

        tujuan = self._kota_tujuan_dari_tujuan(raw(self.db_index.KOTA_TUJUAN))

        no_invoice = str(raw(self.db_index.NO_INVOICE) or "").strip().upper()
        status_invoice = str(raw(self.db_index.STATUS_INVOICE) or "").strip().upper()
        status_penagihan = self._status_penagihan(
            no_invoice, status_invoice
        )

        detail_values = []
        for detail in group:
            def detail_raw(index, default=""):
                return detail[index] if len(detail) > index and detail[index] is not None else default

            nama = str(detail_raw(self.db_index.NAMA_BARANG) or "").strip().upper() or "-"
            koli_teks = str(detail_raw(self.db_index.KOLI) or "").strip()
            koli = koli_teks.upper() if koli_teks and koli_teks != "0" else "-"
            berat = self.format_angka_indonesia(
                detail_raw(self.db_index.BERAT), kosong_jika_nol=True, nilai_kosong="-"
            )
            cbm = self.format_angka_indonesia(
                detail_raw(self.db_index.CBM), kosong_jika_nol=True, nilai_kosong="-"
            )
            detail_values.append((nama, koli, berat, cbm))

        nilai_ongkir = self._angka_excel(raw(self.db_index.ONGKIR))
        truk = str(raw(self.db_index.TRUK) or "").strip().upper()
        nama_kapal = str(kapal_by_trip.get((
            str(raw(self.db_index.KELUAR) or "").strip(), truk.casefold()
        ), "") or "").strip().upper()
        if nama_kapal and nama_kapal.casefold() not in truk.casefold():
            truk = f"{truk} | {nama_kapal}" if truk else nama_kapal

        return [
            str(raw(self.db_index.RESI) or "").strip().upper(),
            self._tanggal_excel(raw(self.db_index.MASUK)),
            self._tanggal_excel(raw(self.db_index.KELUAR)),
            str(raw(self.db_index.STATUS_RESI) or "").strip().upper(),
            status_penagihan,
            truk,
            str(raw(self.db_index.PENGIRIM) or "").strip().upper(),
            str(raw(self.db_index.KOTA_ASAL) or "").strip().upper(),
            str(raw(self.db_index.PENERIMA) or "").strip().upper(),
            tujuan,
            "\n".join(item[0] for item in detail_values),
            "\n".join(item[1] for item in detail_values),
            "\n".join(item[2] for item in detail_values),
            "\n".join(item[3] for item in detail_values),
            nilai_ongkir,
            self.db_service.normalisasi_metode_pembayaran(raw(self.db_index.PAYMENT), default=""),
            str(raw(self.db_index.KETERANGAN) or "").strip(),
        ]

    @staticmethod
    def _append_styled(sheet, values, fill, font, alignment, border):
        """Tambahkan satu baris ke workbook biasa dengan style yang seragam."""
        sheet.append(list(values))
        for cell in sheet[sheet.max_row]:
            cell.fill = fill
            cell.font = font
            cell.alignment = alignment
            cell.border = border

    @staticmethod
    def _excel_width_from_qt_pixels(width_px):
        """Konversi lebar kolom Qt (pixel) ke satuan karakter Excel."""
        try:
            pixels = max(1.0, float(width_px))
        except (TypeError, ValueError):
            pixels = 110.0
        # Excel (Calibri 11) kira-kira memakai 7 px per karakter ditambah padding 5 px.
        return round(max(1.0, min(80.0, (pixels - 5.0) / 7.0)), 2)

    def _lebar_kolom_excel(self):
        """Lebar Excel mengikuti urutan dan lebar kolom tabel aplikasi."""
        return tuple(
            self._excel_width_from_qt_pixels(width)
            for width in self.column_widths_px
        )

    def export(self, progress_callback=None, cancelled=None):
        progress_callback = progress_callback or (lambda *_args: None)
        cancelled = cancelled or (lambda: False)
        self._cancelled = cancelled
        temp_path = None
        try:

            # Normal Workbook dipakai agar worksheet dapat diperiksa dan
            # dimodifikasi penuh setelah seluruh data ditulis. Proses tetap
            # berjalan pada QThread dan data sumber dibaca per bulan.
            workbook = Workbook()
            workbook.properties.title = f"Buku Gudang {self.tahun}"
            workbook.properties.subject = (
                f"Rekap Buku Gudang seluruh wilayah Januari sampai "
                f"{self.month_names[self.bulan_terakhir - 1]} {self.tahun}"
            )
            workbook.properties.creator = "Kargo"

            # Satu tahun = satu worksheet. Query sumber tetap dibaca per bulan
            # agar pengambilan data tersegmentasi. Karena memakai Normal Workbook,
            # seluruh sel output akan tetap tersimpan di RAM sampai file disimpan.
            sheet = workbook.active
            sheet.title = str(self.tahun)
            sheet.sheet_view.showGridLines = False
            sheet.freeze_panes = "A3"
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            sheet.page_setup.orientation = "landscape"
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.print_title_rows = "1:2"

            fill_summary = PatternFill("solid", fgColor="E8F0FF")
            fill_header = PatternFill("solid", fgColor="DCE6F1")
            fill_even = PatternFill("solid", fgColor="FFFFFF")
            fill_odd = PatternFill("solid", fgColor="FAFBFC")
            fill_total = PatternFill("solid", fgColor="FFF2CC")
            border = Border(bottom=Side(style="thin", color="D8DEE8"))
            font_summary = Font(bold=True, color="20304A")
            font_header = Font(bold=True, color="20304A")
            font_body = Font(color="202020")
            # Cache Font per warna status; tidak membuat Font baru untuk setiap
            # sel pada ekspor Buku Gudang berukuran besar.
            font_body_by_status = {None: font_body}
            font_total = Font(bold=True, color="202020")
            align_summary = Alignment(horizontal="left", vertical="center")
            align_header = Alignment(horizontal="center", vertical="center", wrap_text=True)
            align_body = Alignment(vertical="top", wrap_text=True)
            align_right_body = Alignment(
                horizontal="right", vertical="top", wrap_text=True
            )
            align_total = Alignment(horizontal="left", vertical="center", wrap_text=True)
            # Gunakan aturan alignment yang sama dengan tabel UI agar kolom
            # numerik tetap rata kanan di Excel. Indeks kolom di sini 0-based.
            right_align_columns = frozenset(self.right_align_columns)
            # Kolom persis mengikuti tabel aplikasi; KOTA TUJUAN berisi nama
            # kota saja tanpa kolom WILAYAH tambahan yang sebelumnya provinsi.
            headers = tuple(self.headers)
            widths = self._lebar_kolom_excel()
            # Lebar kolom ditetapkan dari awal agar format worksheet konsisten.
            for index, width in enumerate(widths, start=1):
                sheet.column_dimensions[get_column_letter(index)].width = width

            periode = f"JANUARI–{self.month_names[self.bulan_terakhir - 1].upper()}"
            summary = (
                f"BUKU GUDANG {self.tahun} | CABANG {self.kode_cabang} | "
                f"SEMUA WILAYAH | PERIODE {periode}"
            )
            self._append_styled(
                sheet, [summary] + [None] * (len(headers) - 1),
                fill_summary, font_summary, align_summary, border,
            )
            self._append_styled(
                sheet, list(headers), fill_header, font_header, align_header, border,
            )

            total_tahunan = Decimal(0)
            resi_tahunan = 0
            detail_tahunan = 0
            stats_status = Counter()
            row_count = 2
            zebra_index = 0

            for bulan in range(1, self.bulan_terakhir + 1):
                if cancelled():
                    raise InterruptedError("Ekspor Buku Gudang dibatalkan karena aplikasi ditutup.")
                nama_bulan = self.month_names[bulan - 1]
                progress_callback(
                    bulan - 1, self.bulan_terakhir,
                    f"Mengambil data {nama_bulan}...",
                )

                rows = self.db_service.ambil_data_buku_gudang(
                    self.kode_cabang,
                    "",  # Semua wilayah; filter status/search tampilan tidak diteruskan.
                    str(self.tahun),
                    {self.db_service.BukuGudangFilter.BULAN: (bulan,)},
                ) or []
                kapal_by_trip = self._ambil_peta_nama_kapal(rows)
                groups = self.group_rows(rows)
                total_resi_bulan = len(groups)
                total_detail_bulan = sum(len(group) for group in groups)
                total_bulan = Decimal(0)

                for group_index, group in enumerate(groups):
                    if cancelled():
                        raise InterruptedError(
                            "Ekspor Buku Gudang dibatalkan karena aplikasi ditutup."
                        )

                    row = group[0]
                    status = self._status_penagihan(
                        row[self.db_index.NO_INVOICE], row[self.db_index.STATUS_INVOICE]
                    )
                    stats_status[status] += 1
                    nilai_excel = self._angka_excel(row[self.db_index.ONGKIR])
                    if nilai_excel is not None:
                        try:
                            nilai = Decimal(str(nilai_excel))
                            if nilai.is_finite():
                                total_bulan += nilai
                        except Exception:
                            pass

                    values = self._buat_baris_excel(group, kapal_by_trip)
                    fill = fill_even if zebra_index % 2 == 0 else fill_odd
                    status_font_color = self._warna_teks_delegate(
                        row[self.db_index.STATUS_INVOICE], row[self.db_index.STATUS_RESI]
                    )
                    row_font = font_body_by_status.get(status_font_color)
                    if row_font is None:
                        row_font = Font(color=status_font_color)
                        font_body_by_status[status_font_color] = row_font

                    excel_row = row_count + 1
                    sheet.append(values)
                    for col_index in range(1, len(values) + 1):
                        cell = sheet.cell(row=excel_row, column=col_index)
                        cell.fill = fill
                        # Delegate aplikasi mewarnai teks seluruh baris menurut
                        # status; background tetap mengikuti zebra global.
                        cell.font = row_font
                        cell.alignment = (
                            align_right_body
                            if (col_index - 1) in right_align_columns
                            else align_body
                        )
                        cell.border = border
                        if col_index in (2, 3) and hasattr(cell.value, "year"):
                            cell.number_format = "dd/mm/yyyy"
                        elif col_index == 15 and cell.value is not None:
                            cell.number_format = '\"Rp\" #,##0'
                    row_count += 1
                    zebra_index += 1

                    if group_index and group_index % 250 == 0:
                        progress_callback(
                            bulan, self.bulan_terakhir,
                            f"Menulis {nama_bulan}: {group_index + 1:,} dari "
                            f"{total_resi_bulan:,} resi...",
                        )

                total_tahunan += total_bulan
                resi_tahunan += total_resi_bulan
                detail_tahunan += total_detail_bulan
                progress_callback(
                    bulan, self.bulan_terakhir,
                    f"Selesai {nama_bulan}: {total_resi_bulan:,} resi.",
                )
                del rows, groups, kapal_by_trip

            if zebra_index == 0:
                self._append_styled(
                    sheet,
                    [f"Tidak ada data Buku Gudang pada periode {periode.lower()}."]
                    + [None] * (len(headers) - 1),
                    fill_even,
                    Font(italic=True, color="777777"),
                    align_body,
                    border,
                )
                row_count += 1

            status_summary = " · ".join(
                f"{label}: {stats_status.get(label, 0)}"
                for label in ("BELUM INVOICE", "BELUM LUNAS", "LUNAS", "MACET")
            )
            total_row = [None] * len(headers)
            total_row[0] = f"TOTAL TAHUNAN · {resi_tahunan:,} RESI"
            total_row[14] = float(total_tahunan) if total_tahunan else 0
            total_row[16] = (
                f"{detail_tahunan:,} detail barang | {status_summary}"
            )
            self._append_styled(
                sheet, total_row, fill_total, font_total, align_total, border,
            )
            row_count += 1

            # Filter hanya mencakup baris data; baris judul dan total tidak ikut.
            last_data_row = row_count - 1
            if zebra_index:
                sheet.auto_filter.ref = (
                    f"A2:{get_column_letter(len(headers))}{last_data_row}"
                )
            if cancelled():
                raise InterruptedError("Ekspor Buku Gudang dibatalkan karena aplikasi ditutup.")

            output = Path(self.output_path)
            output.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(
                prefix=f".{output.stem}_", suffix=".xlsx", dir=str(output.parent)
            )
            os.close(fd)
            workbook.save(temp_path)
            os.replace(temp_path, self.output_path)
            temp_path = None
            return {
                "tahun": self.tahun,
                "bulan": self.bulan_terakhir,
                "resi": resi_tahunan,
                "detail": detail_tahunan,
                "ongkir": float(total_tahunan),
                "sheets": 1,
                "path": self.output_path,
            }
        except Exception as exc:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise
