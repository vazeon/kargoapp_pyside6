# services/export/exporters/manifest_penagihan.py
"""Exporter workbook tahunan Manifest Penagihan."""

from __future__ import annotations

import os
import tempfile
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def _format_ke_rupiah(value):
    try:
        return f"{int(value or 0):,}".replace(",", ".")
    except (TypeError, ValueError):
        return "0"


NAMA_BULAN = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)


def export_manifest_penagihan(
    tahun,
    bulan_terakhir,
    output_path,
    *,
    data_provider,
    judul_grup,
    angka_tagihan,
    kota_tujuan_tampilan,
    kg_m3_tampilan,
    headers=None,
    month_names=None,
    progress=None,
    cancelled=None,
):
    """Ekspor workbook tahunan dengan worksheet bulan terbaru di posisi pertama.

    Callback pengambilan dan pemformatan data disediakan oleh tab, sedangkan
    seluruh penulisan workbook dilakukan di layanan ekspor ini.
    """
    tahun = int(tahun)
    bulan_terakhir = int(bulan_terakhir)
    if not 1 <= bulan_terakhir <= 12:
        raise ValueError("Bulan terakhir ekspor Manifest Penagihan tidak valid.")
    if not callable(data_provider):
        raise TypeError("Penyedia data Manifest Penagihan tidak tersedia.")

    progress = progress or (lambda *_args: None)
    cancelled = cancelled or (lambda: False)
    nama_bulan = tuple(month_names or NAMA_BULAN)
    if len(nama_bulan) < bulan_terakhir:
        raise ValueError("Daftar nama bulan Manifest Penagihan tidak lengkap.")
    nama_bulan_terekspor = nama_bulan[:bulan_terakhir]
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    workbook = None

    try:
        workbook = Workbook()
        workbook.properties.title = f"Manifest Penagihan {tahun}"
        workbook.properties.subject = (
            f"Rekap Manifest Penagihan Januari sampai "
            f"{nama_bulan_terekspor[-1]} {tahun}"
        )
        workbook.properties.creator = "Kargo"

        fill_header = PatternFill("solid", fgColor="F4C7F3")
        fill_group = PatternFill("solid", fgColor="DDEBF7")
        # Baris data memakai putih standar dengan zebra sangat tipis.
        fill_even = PatternFill("solid", fgColor="FFFFFF")
        fill_odd = PatternFill("solid", fgColor="FAFBFC")
        fill_total = PatternFill("solid", fgColor="FFF2CC")
        thin_grey = Side(style="thin", color="9A9A9A")
        border = Border(
            left=thin_grey,
            right=thin_grey,
            top=thin_grey,
            bottom=thin_grey,
        )
        widths = (12, 18, 32, 32, 22, 32, 12, 18, 20, 14, 40, 18)
        headers = tuple(headers or (
            "KODE", "RESI", "PENGIRIM", "PENERIMA", "TUJUAN", "JENIS PAKET",
            "KOLI", "KG/M3", "TAGIHAN", "INVOICE", "PAYMENT", "SJB",
        ))

        jumlah_resi_tahunan = 0
        jumlah_manifest_tahunan = 0
        total_tagihan_tahunan = Decimal(0)

        # Buat worksheet dari bulan terbaru ke bulan paling awal agar bulan
        # terbaru otomatis berada di posisi sheet paling depan.
        for urutan_sheet, nomor_bulan in enumerate(
            range(bulan_terakhir, 0, -1)
        ):
            nama_bulan = nama_bulan_terekspor[nomor_bulan - 1]
            if cancelled():
                raise InterruptedError("Ekspor Manifest Penagihan dibatalkan.")
            progress(
                urutan_sheet,
                bulan_terakhir,
                f"Mengambil data {nama_bulan} {tahun}...",
            )

            sheet = workbook.active if urutan_sheet == 0 else workbook.create_sheet()
            sheet.title = nama_bulan
            sheet.sheet_view.showGridLines = False
            sheet.freeze_panes = "A3"

            bulan_key = f"{tahun:04d}-{nomor_bulan:02d}"
            data_bulan = data_provider(bulan_key) or []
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
                (angka_tagihan(item.get("tagihan")) for item in data_bulan),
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
                f"Total tagihan: Rp {_format_ke_rupiah(int(total_bulan))}"
            ])
            sheet.merge_cells(
                start_row=1,
                start_column=1,
                end_row=1,
                end_column=len(headers),
            )
            summary_cell = sheet.cell(1, 1)
            summary_cell.fill = fill_group
            summary_cell.font = Font(bold=True, color="202020")
            summary_cell.alignment = Alignment(horizontal="left", vertical="center")
            for col in range(1, len(headers) + 1):
                sheet.cell(1, col).fill = fill_group
                sheet.cell(1, col).border = border
            sheet.row_dimensions[1].height = 24

            sheet.append(list(headers))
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
                    end_column=len(headers),
                )
                empty_cell = sheet.cell(3, 1)
                empty_cell.value = "Tidak ada data Manifest Penagihan pada bulan ini."
                empty_cell.font = Font(italic=True, color="777777")
                empty_cell.alignment = Alignment(horizontal="left", vertical="center")
                empty_cell.border = border
                sheet.row_dimensions[3].height = 22
            else:
                for group in groups:
                    if cancelled():
                        raise InterruptedError("Ekspor Manifest Penagihan dibatalkan.")
                    start_row = sheet.max_row + 1
                    sheet.append([judul_grup(group)] + [None] * (len(headers) - 1))
                    sheet.merge_cells(
                        start_row=start_row,
                        start_column=1,
                        end_row=start_row,
                        end_column=len(headers),
                    )
                    group_cell = sheet.cell(start_row, 1)
                    group_cell.fill = fill_group
                    group_cell.font = Font(bold=True, color="202020")
                    group_cell.alignment = Alignment(horizontal="left", vertical="center")
                    for col in range(1, len(headers) + 1):
                        sheet.cell(start_row, col).fill = fill_group
                        sheet.cell(start_row, col).border = border

                    # Zebra dimulai ulang pada setiap grup, mengikuti tabel UI.
                    for item_index, row_data in enumerate(group["items"]):
                        nominal = angka_tagihan(row_data.get("tagihan"))
                        if not nominal.is_finite():
                            nominal = Decimal(0)
                        nominal_excel = (
                            int(nominal)
                            if nominal == nominal.to_integral_value()
                            else float(nominal)
                        ) if nominal else None

                        # Resi multi-baris tetap multi-baris seperti ekspor
                        # Buku Gudang; total tetap sekali per Resi.
                        rincian = row_data.get("rincian") or []
                        if rincian:
                            jenis_paket = "\n".join(
                                str(detail.get("nama_barang") or "").strip() or "-"
                                for detail in rincian
                                if isinstance(detail, dict)
                            )
                            koli_tampil = "\n".join(
                                str(detail.get("koli") or "").strip() or "-"
                                for detail in rincian
                                if isinstance(detail, dict)
                            )
                        else:
                            jenis_paket = str(row_data.get("jenis_paket") or "")
                            koli_tampil = str(row_data.get("koli") or "")
                        row_values = [
                            str(row_data.get("no_manifest") or ""),
                            str(row_data.get("no_resi") or ""),
                            str(row_data.get("pengirim") or ""),
                            str(row_data.get("penerima") or ""),
                            kota_tujuan_tampilan(row_data.get("tujuan")),
                            jenis_paket,
                            koli_tampil,
                            kg_m3_tampilan(row_data),
                            nominal_excel,
                            str(row_data.get("invoice_label") or ""),
                            str(row_data.get("payment_summary") or ""),
                            str(row_data.get("sjb") or ""),
                        ]
                        sheet.append(row_values)
                        sheet_row = sheet.max_row
                        fill = fill_even if item_index % 2 == 0 else fill_odd
                        for col_index, cell in enumerate(sheet[sheet_row], start=1):
                            cell.fill = fill
                            cell.border = border
                            cell.font = Font(color="202020")
                            if col_index in (1, 2):  # KODE dan RESI
                                cell.alignment = Alignment(
                                    horizontal="center", vertical="top",
                                    wrap_text=True,
                                )
                            elif col_index in (7, 8):  # KOLI dan KG/M3
                                cell.alignment = Alignment(
                                    horizontal="right", vertical="top",
                                    wrap_text=True,
                                )
                            else:
                                cell.alignment = Alignment(
                                    vertical="top", wrap_text=True
                                )
                        if len(rincian) > 1:
                            sheet.row_dimensions[sheet_row].height = (
                                15 * len(rincian)
                            )
                        sheet.cell(sheet_row, 8).number_format = "@"
                        sheet.cell(sheet_row, 9).number_format = '"Rp" #,##0'

                sheet.append([
                    f"TOTAL TRANSAKSI | {jumlah_manifest_bulan} MANIFEST | "
                    f"{jumlah_resi_bulan} RESI",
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
                    end_column=len(headers),
                )
                for cell in sheet[total_row]:
                    cell.fill = fill_total
                    cell.font = Font(bold=True, color="202020")
                    cell.border = border
                    cell.alignment = Alignment(vertical="center")
                sheet.cell(total_row, 9).number_format = '"Rp" #,##0'

            for index, width in enumerate(widths, start=1):
                sheet.column_dimensions[get_column_letter(index)].width = width

            progress(
                urutan_sheet + 1,
                bulan_terakhir,
                f"Selesai {nama_bulan}: {jumlah_manifest_bulan} manifest · "
                f"{jumlah_resi_bulan} resi.",
            )
            del data_bulan, groups

        if cancelled():
            raise InterruptedError("Ekspor Manifest Penagihan dibatalkan.")
        workbook.active = 0
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{output.stem}_", suffix=".xlsx", dir=str(output.parent)
        )
        os.close(fd)
        workbook.save(temp_path)
        os.replace(temp_path, output_path)
        temp_path = None

        return {
            "tahun": tahun,
            "bulan": bulan_terakhir,
            "manifest": jumlah_manifest_tahunan,
            "resi": jumlah_resi_tahunan,
            "tagihan": float(total_tagihan_tahunan),
            "path": str(output_path),
        }
    except Exception:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise
    finally:
        if workbook is not None:
            try:
                workbook.close()
            except Exception:
                pass
