# services/export/exporters/invoice.py
"""Exporter arsip Invoice per customer dengan satu worksheet per nomor invoice."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter


class InvoiceExporter:
    """Membuat satu workbook per customer dan satu sheet per Invoice."""

    def __init__(
        self,
        db_service,
        directory,
        *,
        customers=None,
        template_defaults=None,
        company_info=None,
    ):
        self.db_service = db_service
        self.directory = str(directory or "").strip()
        self.customers = tuple(
            self._normalisasi_customer(item)
            for item in (customers or ())
            if self._normalisasi_customer(item)
        ) or None
        self.template_defaults = dict(template_defaults or {})
        self.company_info = dict(company_info or {})

        if not self.directory:
            raise ValueError("Folder penyimpanan Invoice belum dipilih.")

    @staticmethod
    def _normalisasi_customer(value):
        return str(value or "").strip().upper()

    @classmethod
    def ambil_daftar_customer(cls, db_service):
        """Ambil customer unik yang memang memiliki nomor Invoice tersimpan."""
        conn = None
        try:
            conn = db_service.get_db_connection()
            rows = conn.execute(
                """
                SELECT DISTINCT TRIM(client) AS customer
                FROM invoice_header
                WHERE TRIM(COALESCE(no_invoice, '')) <> ''
                  AND TRIM(COALESCE(client, '')) <> ''
                ORDER BY UPPER(TRIM(client)) ASC
                """
            ).fetchall()
            customers = {
                cls._normalisasi_customer(row[0])
                for row in rows
                if row and cls._normalisasi_customer(row[0])
            }
            return sorted(customers)
        finally:
            if conn is not None:
                conn.close()

    @classmethod
    def path_output(cls, directory, customer):
        customer_text = cls._normalisasi_customer(customer)
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", customer_text)
        safe_name = safe_name.strip(" .-") or "CUSTOMER"
        safe_name = safe_name[:100].rstrip(" .-") or "CUSTOMER"
        return os.path.join(str(directory), f"Invoice - {safe_name}.xlsx")

    @staticmethod
    def _parse_object(value):
        if isinstance(value, dict):
            return dict(value)
        try:
            parsed = json.loads(str(value or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _parse_number(value):
        text = str(value if value is not None else "").strip()
        if not text or text == "-":
            return None
        text = re.sub(r"^Rp\s*", "", text, flags=re.IGNORECASE).replace(" ", "")
        if "," in text:
            # Data Invoice menggunakan format Indonesia: 1.234,5.
            text = text.replace(".", "").replace(",", ".")
        elif text.count(".") > 1:
            text = text.replace(".", "")
        elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
            text = text.replace(".", "")
        try:
            number = Decimal(text)
        except (InvalidOperation, ValueError):
            return None
        if not number.is_finite():
            return None
        return int(number) if number == number.to_integral_value() else float(number)

    @staticmethod
    def _tanggal(value):
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return text

    @staticmethod
    def _judul_sheet(no_invoice, used_titles):
        title = re.sub(r"[\\/*?:\[\]]+", "-", str(no_invoice or "INVOICE").strip())
        title = title.strip("' ") or "INVOICE"
        title = title[:31]
        base = title
        index = 2
        while title.casefold() in used_titles:
            suffix = f" ({index})"
            title = f"{base[:31 - len(suffix)]}{suffix}"
            index += 1
        used_titles.add(title.casefold())
        return title

    @staticmethod
    def _nilai_detail(value, column):
        text = str(value if value is not None else "").strip()
        if not text or text == "-":
            return None

        key = str(column.get("key") or "").strip().lower()
        data_type = str(column.get("type") or "text").strip().lower()
        if data_type in {"integer", "decimal", "currency"}:
            # Nol pada kolom ukuran adalah placeholder kosong dalam editor Invoice.
            if key in {"package", "quantity", "weight", "volume"} and re.fullmatch(
                r"[+-]?0+(?:[,.]0*)?", text
            ):
                return None
            parsed = InvoiceExporter._parse_number(text)
            return parsed if parsed is not None else text
        return text

    @staticmethod
    def _normalisasi_kolom(metadata, invoice_type, template_defaults):
        template = metadata.get("template_config")
        if not isinstance(template, dict):
            template = template_defaults.get(str(invoice_type or "").strip())
        if not isinstance(template, dict):
            template = template_defaults.get("Standar")
        if not isinstance(template, dict):
            raise ValueError(
                f"Konfigurasi kolom untuk tipe Invoice '{invoice_type}' tidak tersedia."
            )
        columns = template.get("columns")
        if not isinstance(columns, list):
            raise ValueError(
                f"Konfigurasi kolom untuk tipe Invoice '{invoice_type}' tidak valid."
            )
        columns = [
            dict(item)
            for item in columns
            if isinstance(item, dict) and str(item.get("key") or "").strip()
        ]
        if not columns:
            raise ValueError(
                f"Konfigurasi kolom untuk tipe Invoice '{invoice_type}' kosong."
            )
        return columns, str(template.get("layout") or "standard").strip().lower()

    def _ambil_invoice(self, cancelled):
        conn = None
        try:
            conn = self.db_service.get_db_connection()
            query = """
                SELECT
                    h.id,
                    h.no_invoice,
                    h.tanggal,
                    h.client,
                    h.tipe_invoice,
                    h.jenis_pajak,
                    h.subtotal,
                    h.total_akhir,
                    h.status,
                    h.metadata_json,
                    h.created_at,
                    d.nomor_urut,
                    d.data_kolom
                FROM invoice_header AS h
                LEFT JOIN invoice_detail AS d
                    ON d.no_invoice = h.no_invoice
                WHERE TRIM(COALESCE(h.no_invoice, '')) <> ''
                  AND TRIM(COALESCE(h.client, '')) <> ''
            """
            params = []
            # Hindari melewati batas parameter SQLite untuk basis data dengan
            # banyak customer. Pada pilihan banyak customer, penyaringan akhir
            # dilakukan menggunakan nama customer yang sudah dinormalisasi.
            if self.customers and len(self.customers) <= 900:
                placeholders = ", ".join("?" for _ in self.customers)
                query += f" AND UPPER(TRIM(h.client)) IN ({placeholders})"
                params.extend(self.customers)
            query += """
                ORDER BY
                    UPPER(TRIM(h.client)) ASC,
                    h.tanggal DESC,
                    h.created_at DESC,
                    h.id DESC,
                    d.nomor_urut ASC
            """
            rows = conn.execute(query, tuple(params)).fetchall()
        finally:
            if conn is not None:
                conn.close()

        grouped = defaultdict(list)
        selected_customers = set(self.customers or ())
        current = None
        current_no = None
        for row in rows:
            if cancelled():
                break
            (
                record_id,
                no_invoice,
                tanggal,
                client,
                invoice_type,
                tax_name,
                subtotal,
                total,
                status,
                metadata_json,
                created_at,
                nomor_urut,
                data_kolom,
            ) = row
            invoice_no = str(no_invoice or "").strip().upper()
            customer = self._normalisasi_customer(client)
            if not invoice_no or not customer:
                continue
            if selected_customers and customer not in selected_customers:
                continue

            if invoice_no != current_no:
                current = {
                    "id": record_id,
                    "no_invoice": invoice_no,
                    "tanggal": str(tanggal or ""),
                    "client": customer,
                    "tipe_invoice": str(invoice_type or "Standar"),
                    "jenis_pajak": str(tax_name or "NONPAJAK"),
                    "subtotal": int(subtotal or 0),
                    "total_akhir": int(total or 0),
                    "status": str(status or ""),
                    "metadata": self._parse_object(metadata_json),
                    "created_at": str(created_at or ""),
                    "items": [],
                }
                grouped[customer].append(current)
                current_no = invoice_no

            if current is not None and nomor_urut is not None:
                item_data = self._parse_object(data_kolom)
                if item_data:
                    current["items"].append(item_data)

        return grouped

    @staticmethod
    def _merge_row(sheet, row, column_count, value, *, font=None, alignment=None):
        if column_count > 1:
            sheet.merge_cells(
                start_row=row,
                start_column=1,
                end_row=row,
                end_column=column_count,
            )
        cell = sheet.cell(row, 1, value)
        if font is not None:
            cell.font = font
        if alignment is not None:
            cell.alignment = alignment
        return cell

    def _tulis_sheet_invoice(self, sheet, invoice, used_titles):
        metadata = invoice["metadata"]
        columns, layout = self._normalisasi_kolom(
            metadata, invoice["tipe_invoice"], self.template_defaults
        )
        column_count = len(columns)
        no_invoice = invoice["no_invoice"]
        sheet.title = self._judul_sheet(no_invoice, used_titles)
        # Univer menampilkan grid bawaan; jangan menyemb                                                                                           unyikannya pada hasil ekspor.
        sheet.sheet_view.showGridLines = True

        company_name = str(self.company_info.get("nama_perusahaan") or "").strip()
        company_name = company_name or "MAHKOTA KARGO"
        address = str(self.company_info.get("alamat_perusahaan") or "").strip()
        phone = str(self.company_info.get("telp_perusahaan") or "").strip()
        company_lines = [address] if address else []
        if phone:
            company_lines.append(f"Telp. {phone}")

        # Gunakan font bawaan workbook/Excel (tanpa menetapkan family tertentu).
        # Teks tetap hitam dan garis tabel tipis; tanpa fill/highlight/zebra.
        text_color = "000000"
        thin = Side(style="thin", color=text_color)
        border = Border(left=thin, right=thin, top=thin, bottom=thin)

        self._merge_row(
            sheet, 1, column_count, company_name,
            font=Font(size=15, bold=True, color=text_color),
            alignment=Alignment(horizontal="left", vertical="center"),
        )
        self._merge_row(
            sheet, 2, column_count, " | ".join(company_lines) or "",
            font=Font(size=9, color=text_color),
            alignment=Alignment(horizontal="left", vertical="center", wrap_text=True),
        )
        self._merge_row(
            sheet, 4, column_count, "INVOICE",
            font=Font(size=14, bold=True, color=text_color),
            alignment=Alignment(horizontal="center", vertical="center"),
        )
        self._merge_row(
            sheet, 5, column_count, f"No. {no_invoice}",
            font=Font(size=10, bold=True, color=text_color),
            alignment=Alignment(horizontal="center", vertical="center"),
        )

        bill_to_label = "TO" if layout == "logistics" else "BILL TO"
        ship_to = str(metadata.get("ship_to") or "").strip()
        invoice_date = self._tanggal(invoice["tanggal"])
        if isinstance(invoice_date, datetime):
            invoice_date = invoice_date.date()
        date_label = invoice_date.strftime("%d/%m/%Y") if hasattr(invoice_date, "strftime") else str(invoice_date or "")
        info_rows = (
            (7, f"{bill_to_label} : {invoice['client']}"),
            (8, f"SHIP TO : {ship_to}" if layout != "logistics" else ""),
            (9, f"TANGGAL : {date_label}    |    JENIS INVOICE : {invoice['tipe_invoice']}"),
            (10, f"STATUS : {invoice['status']}    |    PAJAK : {invoice['jenis_pajak']}"),
        )
        for row, value in info_rows:
            self._merge_row(
                sheet,
                row,
                column_count,
                value,
                font=Font(size=10, color=text_color),
                alignment=Alignment(horizontal="left", vertical="center", wrap_text=True),
            )

        header_row = 12
        for col_index, column in enumerate(columns, start=1):
            cell = sheet.cell(header_row, col_index, str(column.get("title") or column["key"]))
            cell.font = Font(size=9, bold=True, color=text_color)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
            try:
                width_px = float(column.get("width", 100))
            except (TypeError, ValueError):
                width_px = 100
            sheet.column_dimensions[get_column_letter(col_index)].width = max(
                4, min(70, width_px / 7.0)
            )
        sheet.row_dimensions[1].height = 25
        sheet.row_dimensions[2].height = 28 if company_lines else 8
        sheet.row_dimensions[4].height = 27
        sheet.row_dimensions[5].height = 21
        for row, _value in info_rows:
            sheet.row_dimensions[row].height = 22
        sheet.row_dimensions[header_row].height = 32

        data_row = header_row + 1
        for item_index, item_data in enumerate(invoice["items"]):
            for col_index, column in enumerate(columns, start=1):
                key = str(column.get("key") or "")
                value = self._nilai_detail(item_data.get(key, ""), column)
                cell = sheet.cell(data_row, col_index, value)
                cell.font = Font(size=9, color=text_color)
                cell.border = border
                data_type = str(column.get("type") or "text").lower()
                if data_type == "currency":
                    cell.number_format = '#,##0;-#,##0;0'
                    horizontal = "right"
                elif data_type == "integer":
                    cell.number_format = '#,##0;-#,##0;0'
                    horizontal = "center"
                elif data_type == "decimal":
                    cell.number_format = '#,##0.##;-#,##0.##;0'
                    horizontal = "right"
                elif data_type == "date":
                    horizontal = "center"
                else:
                    horizontal = "left"
                cell.alignment = Alignment(
                    horizontal=horizontal,
                    vertical="center",
                    wrap_text=True,
                )
            sheet.row_dimensions[data_row].height = 20
            data_row += 1

        if not invoice["items"]:
            sheet.merge_cells(
                start_row=data_row,
                start_column=1,
                end_row=data_row,
                end_column=column_count,
            )
            empty_cell = sheet.cell(data_row, 1, "Belum ada item Invoice.")
            empty_cell.font = Font(size=9, italic=True, color=text_color)
            empty_cell.alignment = Alignment(horizontal="center", vertical="center")
            data_row += 1
        # Jangan aktifkan AutoFilter secara default pada hasil ekspor.

        # Area bawah mengikuti struktur Invoice: informasi pembayaran dan ringkasan.
        payment_info = str(metadata.get("payment_info") or "").strip()
        payment_row = data_row + 1
        self._merge_row(
            sheet,
            payment_row,
            column_count,
            "PAYMENT INFO",
            font=Font(size=9, bold=True, color=text_color),
            alignment=Alignment(horizontal="left", vertical="center"),
        )
        self._merge_row(
            sheet,
            payment_row + 1,
            column_count,
            payment_info or "-",
            font=Font(size=9, color=text_color),
            alignment=Alignment(horizontal="left", vertical="center", wrap_text=True),
        )
        sheet.row_dimensions[payment_row + 1].height = 30

        subtotal = int(invoice["subtotal"] or 0)
        total = int(invoice["total_akhir"] or 0)
        tax = total - subtotal
        summary_row = payment_row + 3
        is_taxable = str(invoice["jenis_pajak"] or "NONPAJAK").strip().upper().startswith(("PAJAK", "PPN"))

        summary_lines = []
        if is_taxable:
            summary_lines.append(("SUB TOTAL", subtotal, False))
            summary_lines.append((str(invoice["jenis_pajak"] or "PAJAK"), tax, False))
        summary_lines.append(("TOTAL", total, True))

        for offset, (label, amount, is_total) in enumerate(summary_lines):
            row = summary_row + offset
            if column_count > 1:
                sheet.merge_cells(
                    start_row=row,
                    start_column=1,
                    end_row=row,
                    end_column=column_count - 1,
                )
                label_cell = sheet.cell(row, 1, label)
                amount_cell = sheet.cell(row, column_count, amount)
            else:
                label_cell = sheet.cell(row, 1, label)
                amount_cell = label_cell
                amount_cell.value = f"{label} : {amount}"
            for cell in (label_cell, amount_cell):
                cell.border = border
                cell.font = Font(
                    size=10 if is_total else 9,
                    bold=is_total,
                    color=text_color,
                )
                cell.alignment = Alignment(
                    horizontal="right" if cell is label_cell else "right",
                    vertical="center",
                )
            if column_count > 1:
                amount_cell.number_format = '"Rp" #,##0;-"Rp" #,##0;"Rp" 0'
            sheet.row_dimensions[row].height = 22

        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.page_margins.left = 0.25
        sheet.page_margins.right = 0.25
        sheet.page_margins.top = 0.45
        sheet.page_margins.bottom = 0.45
        sheet.print_title_rows = f"{header_row}:{header_row}"
        sheet.sheet_view.zoomScale = 90

    def export(self, progress=None, cancelled=None):
        progress = progress or (lambda *_args: None)
        cancelled = cancelled or (lambda: False)
        if not os.path.isdir(self.directory):
            raise ValueError("Folder penyimpanan Invoice tidak ditemukan.")

        grouped = self._ambil_invoice(cancelled)
        if cancelled():
            return {
                "files": [],
                "customers": 0,
                "invoices": 0,
                "skipped_customers": [],
                "cancelled": True,
            }

        selected = list(self.customers) if self.customers else sorted(grouped)
        available = [customer for customer in selected if grouped.get(customer)]
        skipped = [customer for customer in selected if not grouped.get(customer)]
        total_invoices = sum(len(grouped[customer]) for customer in available)
        if not available:
            return {
                "files": [],
                "customers": 0,
                "invoices": 0,
                "skipped_customers": skipped,
                "cancelled": False,
            }

        os.makedirs(self.directory, exist_ok=True)
        files = []
        completed = 0
        exported_invoice_count = 0
        for customer_index, customer in enumerate(available, start=1):
            if cancelled():
                break
            workbook = Workbook()
            used_titles = set()
            sheet_count = 0
            try:
                for invoice in grouped[customer]:
                    if cancelled():
                        break
                    sheet = workbook.active if sheet_count == 0 else workbook.create_sheet()
                    self._tulis_sheet_invoice(sheet, invoice, used_titles)
                    sheet_count += 1
                    completed += 1
                    progress(
                        completed,
                        total_invoices,
                        f"Menyusun {invoice['no_invoice']} — {customer} ({customer_index}/{len(available)})...",
                    )

                if cancelled():
                    continue
                if not sheet_count:
                    skipped.append(customer)
                    continue

                workbook.properties.title = f"Arsip Invoice - {customer}"
                workbook.properties.subject = f"Arsip Invoice customer {customer}"
                workbook.properties.creator = "Kargo"
                output_path = self.path_output(self.directory, customer)
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        prefix=".invoice_export_",
                        suffix=".xlsx",
                        dir=self.directory,
                        delete=False,
                    ) as temp_file:
                        temp_path = temp_file.name
                    workbook.save(temp_path)
                    if cancelled():
                        continue
                    os.replace(temp_path, output_path)
                    temp_path = None
                    files.append(output_path)
                    exported_invoice_count += sheet_count
                finally:
                    if temp_path and os.path.exists(temp_path):
                        os.remove(temp_path)
            finally:
                workbook.close()

        was_cancelled = bool(cancelled())
        return {
            "files": files,
            "customers": len(files),
            "invoices": exported_invoice_count,
            "skipped_customers": skipped,
            "cancelled": was_cancelled,
        }
