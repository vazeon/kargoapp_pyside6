# services/data_import/importers/resi.py
"""Importer pertukaran data Resi dengan mekanisme Smart Merge tiga arah."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from services import database_service as db_service
from services.data_exchange.resi import (
    BASELINE_SHEET_NAME,
    DATA_RESI_EXCHANGE_MAGIC,
    DATA_RESI_EXCHANGE_VERSION,
    SHEET_META_MARKER,
    FIELD_HEADER_EXCHANGE_EDITABLE,
    FIELD_HEADER_EXCHANGE_SUMMARY,
    KOLOM_DATA_RESI,
    KOLOM_DETAIL_BARANG,
)


def _detail_berisi_data(detail: dict) -> bool:
    """Periksa apakah baris rincian memuat nilai barang yang bermakna."""
    nama = str(detail.get("nama") or "").strip()
    if nama:
        return True
    for key in ("qty", "berat", "cbm"):
        value = detail.get(key)
        if value not in (None, "", 0, 0.0, "0", "0.0"):
            return True
    return False


def _normalisasi_header_exchange(value):
    return "_".join(str(value or "").strip().upper().split())


def _tanggal_import_exchange(value):
    if value in (None, ""):
        raise ValueError("Tanggal masuk wajib diisi.")
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            from openpyxl.utils.datetime import from_excel
            hasil = from_excel(value)
            if isinstance(hasil, datetime):
                return hasil.date().isoformat()
            if isinstance(hasil, date):
                return hasil.isoformat()
        except Exception:
            pass
    text = str(value).strip()
    if not text:
        raise ValueError("Tanggal masuk wajib diisi.")
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError as exc:
        raise ValueError(f"Format tanggal tidak dikenali: {text}") from exc


def _angka_import_exchange(value, *, label, default=0, uang=False):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise ValueError(f"{label} harus berupa angka.")
    if isinstance(value, (int, float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"{label} harus berupa angka.") from exc
    else:
        text = str(value).strip().replace(" ", "").replace("Rp", "").replace("rp", "")
        if not text:
            return default
        if "," in text and "." in text:
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif "," in text:
            if uang and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", text):
                text = text.replace(",", "")
            else:
                text = text.replace(",", ".")
        elif uang and re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", text):
            text = text.replace(".", "")
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{label} bukan angka yang valid: {value!r}.") from exc
    if not number.is_finite() or number < 0:
        raise ValueError(f"{label} harus berupa angka nol atau lebih.")
    if uang:
        return int(number.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return float(number)


def _teks_import_exchange(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _canonical_exchange_value(field, value):
    """Normalisasi nilai agar pembandingan Excel/SQLite stabil."""
    if field == "tanggal_masuk":
        if value in (None, ""):
            return ""
        return _tanggal_import_exchange(value)
    if field in {"ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "total_ongkir"}:
        return int(_angka_import_exchange(value, label=field.upper(), uang=True))
    if field == "pembayaran":
        return db_service.normalisasi_metode_pembayaran(value, default="")
    if field in {"hp_pengirim", "hp_penerima"}:
        return _teks_import_exchange(value)
    if field in {"pengirim", "alamat_pengirim", "kota_asal", "penerima", "alamat_penerima", "kota_tujuan"}:
        return _teks_import_exchange(value).upper()
    if field in {"berat", "cbm"}:
        return round(float(_angka_import_exchange(value, label=field.upper())), 6)
    return _teks_import_exchange(value)


def _canonical_detail_exchange(item):
    return {
        "nama": _teks_import_exchange(item.get("nama")).upper(),
        "qty": _teks_import_exchange(item.get("qty")),
        "berat": round(float(_angka_import_exchange(item.get("berat"), label="BERAT DETAIL")), 6),
        "cbm": round(float(_angka_import_exchange(item.get("cbm"), label="CBM DETAIL")), 6),
    }


def _pratinjau_import_data_resi_tabel_v2(source_path: str, kode_cabang: str) -> dict:
    """Baca workbook dan susun rencana Smart Merge tanpa menulis database.

    Resi lama dicocokkan memakai snapshot tersembunyi saat ekspor. Perubahan
    dibandingkan tiga arah: snapshot, Excel, dan kondisi database terkini.
    """
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError(
            "Library openpyxl belum terpasang. Jalankan: python -m pip install openpyxl"
        ) from exc

    path = Path(str(source_path or "")).expanduser()
    cabang = str(kode_cabang or "").strip().upper()
    if not path.is_file():
        raise FileNotFoundError(f"File Excel tidak ditemukan: {path}")
    if path.suffix.lower() != ".xlsx":
        raise ValueError("Import Resi hanya menerima file .xlsx.")
    if not cabang:
        raise ValueError("Kode cabang aktif tidak tersedia.")

    workbook = load_workbook(path, read_only=False, data_only=False)
    try:
        required_sheets = {"DATA_RESI", "DETAIL_BARANG", "PETUNJUK", BASELINE_SHEET_NAME}
        missing = sorted(required_sheets.difference(workbook.sheetnames))
        if missing:
            raise ValueError(
                "Workbook tidak memiliki sheet Smart Merge yang diperlukan: "
                + ", ".join(missing)
                + ". Ekspor ulang Data Resi dari versi Kargo terbaru."
            )

        ws_info = workbook["PETUNJUK"]
        if str(ws_info.cell(1, 2).value or "").strip() != DATA_RESI_EXCHANGE_MAGIC:
            raise ValueError("File bukan workbook pertukaran data Resi dari aplikasi Kargo.")
        try:
            version = int(ws_info.cell(2, 2).value or 0)
        except (TypeError, ValueError):
            version = 0
        if version != 2:
            raise ValueError(
                f"Versi template tidak didukung (ditemukan {version}, diperlukan {DATA_RESI_EXCHANGE_VERSION}). "
                "Ekspor ulang Data Resi dari versi Kargo terbaru."
            )
        branch_file = str(ws_info.cell(3, 2).value or "").strip().upper()
        if branch_file != cabang:
            raise ValueError(
                f"File ini dibuat untuk cabang {branch_file or '-'}, sedangkan cabang aktif adalah {cabang}. "
                "Pilih cabang yang sesuai sebelum mengimpor."
            )

        ws_baseline = workbook[BASELINE_SHEET_NAME]
        if (
            str(ws_baseline.cell(1, 1).value or "").strip() != "KARGO_RESI_BASELINE"
            or str(ws_baseline.cell(1, 2).value or "").strip() != DATA_RESI_EXCHANGE_MAGIC
        ):
            raise ValueError("Snapshot dasar workbook tidak ditemukan atau tidak valid.")
        try:
            baseline_version = int(ws_baseline.cell(2, 2).value or 0)
        except (TypeError, ValueError):
            baseline_version = 0
        baseline_branch = str(ws_baseline.cell(3, 2).value or "").strip().upper()
        if baseline_version != 2 or baseline_branch != cabang:
            raise ValueError("Identitas snapshot workbook tidak cocok dengan template/cabang aktif.")

        baseline_by_number = {}
        for row in ws_baseline.iter_rows(min_row=7, values_only=True):
            if not row or not row[0]:
                continue
            number = _teks_import_exchange(row[0]).upper()
            try:
                revision = int(row[1] or 0)
                snapshot = json.loads(str(row[2] or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"Snapshot untuk Resi {number or '-'} rusak. Ekspor ulang workbook."
                ) from exc
            if not isinstance(snapshot, dict) or number in baseline_by_number:
                raise ValueError(f"Snapshot Resi {number or '-'} tidak valid atau ganda.")
            snapshot["revision"] = revision
            baseline_by_number[number] = snapshot

        def read_header_map(ws, required):
            first_row = next(ws.iter_rows(min_row=1, max_row=1), ())
            mapping = {}
            for idx, cell in enumerate(first_row, start=1):
                name = _normalisasi_header_exchange(cell.value)
                if name:
                    if name in mapping:
                        raise ValueError(f"Header {name} muncul lebih dari sekali pada sheet {ws.title}.")
                    mapping[name] = idx
            missing_cols = [name for name in required if name not in mapping]
            if missing_cols:
                raise ValueError(
                    f"Header sheet {ws.title} tidak lengkap: " + ", ".join(missing_cols)
                )
            return mapping

        data_map = read_header_map(workbook["DATA_RESI"], KOLOM_DATA_RESI)
        detail_map = read_header_map(workbook["DETAIL_BARANG"], KOLOM_DETAIL_BARANG)

        def cell_value(row, mapping, name):
            cell = row[mapping[name] - 1] if mapping[name] - 1 < len(row) else None
            if cell is None:
                return None
            if cell.data_type == "f":
                raise ValueError(f"Kolom {name} tidak boleh berisi formula Excel.")
            return cell.value

        records = []
        header_by_number = {}
        headers_skipped = set()
        issues = []
        conflicts_file = []
        duplicates_file = []
        invalid_numbers = set()
        skipped_rows = 0
        total_data_rows = 0
        base_number_map = {}

        ws_data = workbook["DATA_RESI"]
        for row_number, row in enumerate(ws_data.iter_rows(min_row=2), start=2):
            if not any(cell.value not in (None, "") for cell in row):
                continue
            total_data_rows += 1
            number = ""
            try:
                number = _teks_import_exchange(cell_value(row, data_map, "NO_RESI")).upper()
                key_number = _teks_import_exchange(cell_value(row, data_map, "_KUNCI_RESI")).upper()
                action = _teks_import_exchange(cell_value(row, data_map, "AKSI")).upper() or "AUTO"
                if action not in {"AUTO", "LEWATI"}:
                    raise ValueError("AKSI pada DATA_RESI hanya boleh AUTO atau LEWATI.")
                if action == "LEWATI":
                    if number:
                        headers_skipped.add(number)
                    skipped_rows += 1
                    continue
                if not number:
                    raise ValueError("Nomor Resi wajib diisi.")
                headers_skipped.discard(number)
                if number in header_by_number:
                    duplicates_file.append({
                        "row": row_number,
                        "no_resi": number,
                        "reason": "Nomor Resi muncul lebih dari satu kali di DATA_RESI.",
                    })
                    invalid_numbers.add(number)
                    continue

                baseline = None
                if key_number:
                    if key_number != number:
                        raise ValueError(
                            "NO_RESI lama tidak boleh diganti. Kembalikan nomor ke nilai awal; "
                            "perubahan nomor harus dilakukan melalui aplikasi."
                        )
                    baseline = baseline_by_number.get(key_number)
                    if baseline is None:
                        raise ValueError("Kunci Resi tidak ditemukan pada snapshot workbook.")
                elif number in baseline_by_number:
                    raise ValueError(
                        "Kunci Resi tersembunyi kosong untuk nomor yang berasal dari ekspor. "
                        "Jangan menghapus atau menyalin kolom kunci Resi."
                    )

                raw_type = _teks_import_exchange(cell_value(row, data_map, "JENIS_PAJAK")).upper()
                jenis_pajak = raw_type or "NONPAJAK"
                if jenis_pajak not in {"PAJAK", "NONPAJAK"}:
                    raise ValueError("JENIS_PAJAK hanya boleh PAJAK atau NONPAJAK.")
                nomor_sesuai_pajak = db_service.sesuaikan_nomor_resi_dengan_pajak(number, jenis_pajak)
                if nomor_sesuai_pajak != number:
                    raise ValueError(
                        "NO_RESI tidak sesuai dengan JENIS_PAJAK. "
                        f"Untuk {jenis_pajak}, nomor yang diharapkan adalah {nomor_sesuai_pajak}."
                    )
                if baseline:
                    locked_type = str((baseline.get("locked") or {}).get("jenis_pajak") or "NONPAJAK").upper()
                    if jenis_pajak != locked_type:
                        raise ValueError(
                            "JENIS_PAJAK pada Resi lama dikunci karena mengubahnya dapat mengubah suffix nomor. "
                            "Lakukan koreksi melalui aplikasi."
                        )

                raw_payment = _teks_import_exchange(cell_value(row, data_map, "PEMBAYARAN"))
                payment = db_service.normalisasi_metode_pembayaran(raw_payment, default="")
                if payment and payment not in {"CASH", "TF (RESI)", "TF (INVOICE)"}:
                    raise ValueError("PEMBAYARAN harus CASH, TF (RESI), atau TF (INVOICE).")

                record = {
                    "no_resi": number,
                    "tanggal_masuk": _tanggal_import_exchange(cell_value(row, data_map, "TANGGAL_MASUK")),
                    "pengirim": _teks_import_exchange(cell_value(row, data_map, "PENGIRIM")).upper(),
                    "hp_pengirim": _teks_import_exchange(cell_value(row, data_map, "HP_PENGIRIM")),
                    "alamat_pengirim": _teks_import_exchange(cell_value(row, data_map, "ALAMAT_PENGIRIM")).upper(),
                    "kota_asal": _teks_import_exchange(cell_value(row, data_map, "KOTA_ASAL")).upper(),
                    "penerima": _teks_import_exchange(cell_value(row, data_map, "PENERIMA")).upper(),
                    "hp_penerima": _teks_import_exchange(cell_value(row, data_map, "HP_PENERIMA")),
                    "alamat_penerima": _teks_import_exchange(cell_value(row, data_map, "ALAMAT_PENERIMA")).upper(),
                    "kota_tujuan": _teks_import_exchange(cell_value(row, data_map, "KOTA_TUJUAN")).upper(),
                    "nama_barang": _teks_import_exchange(cell_value(row, data_map, "NAMA_BARANG")).upper(),
                    "koli": _teks_import_exchange(cell_value(row, data_map, "KOLI")),
                    "berat": _angka_import_exchange(cell_value(row, data_map, "BERAT"), label="BERAT"),
                    "cbm": _angka_import_exchange(cell_value(row, data_map, "CBM"), label="CBM"),
                    "ongkir_per_kg": _angka_import_exchange(cell_value(row, data_map, "ONGKIR_PER_KG"), label="ONGKIR_PER_KG", uang=True),
                    "ongkir_per_cbm": _angka_import_exchange(cell_value(row, data_map, "ONGKIR_PER_CBM"), label="ONGKIR_PER_CBM", uang=True),
                    "subtotal_ongkir": _angka_import_exchange(cell_value(row, data_map, "SUBTOTAL_ONGKIR"), label="SUBTOTAL_ONGKIR", uang=True),
                    "jenis_pajak": jenis_pajak,
                    "total_ongkir": _angka_import_exchange(cell_value(row, data_map, "TOTAL_ONGKIR"), label="TOTAL_ONGKIR", uang=True),
                    "pembayaran": payment,
                    "rincian": [],
                }
                header_by_number[number] = {
                    "row": row_number,
                    "record": record,
                    "key_number": key_number,
                    "baseline": baseline,
                    "action": action,
                    "detail_rows": [],
                    "summary_changed": [],
                }

                if baseline:
                    baseline_locked = baseline.get("locked") or {}
                    if str(baseline_locked.get("no_resi") or "").upper() != number:
                        raise ValueError("Identitas NO_RESI pada snapshot tidak cocok.")
                    baseline_summary = baseline.get("summary") or {}
                    for summary_field in FIELD_HEADER_EXCHANGE_SUMMARY:
                        excel_value = record.get(summary_field)
                        if _canonical_exchange_value(summary_field, excel_value) != _canonical_exchange_value(
                            summary_field, baseline_summary.get(summary_field)
                        ):
                            header_by_number[number]["summary_changed"].append(summary_field)

                base_number = db_service._nomor_dasar_resi_pajak(number)
                other_number = base_number_map.get(base_number)
                if other_number and other_number != number:
                    invalid_numbers.update((other_number, number))
                    reason = (
                        "Nomor dasar yang sama memiliki dua varian pajak dalam satu file. "
                        "Sisakan hanya satu nomor: PAJAK atau NONPAJAK."
                    )
                    if not any(str(item.get("no_resi") or "") == other_number for item in conflicts_file):
                        conflicts_file.append({
                            "row": header_by_number[other_number]["row"],
                            "no_resi": other_number,
                            "reason": reason,
                        })
                    conflicts_file.append({"row": row_number, "no_resi": number, "reason": reason})
                else:
                    base_number_map[base_number] = number
                records.append(record)
            except Exception as exc:
                if number:
                    invalid_numbers.add(number)
                issues.append({"row": row_number, "no_resi": number, "reason": str(exc)})

        total_detail_rows = 0
        detail_issues = []
        seen_detail_ids = set()
        seen_new_orders = {}
        for row_number, row in enumerate(workbook["DETAIL_BARANG"].iter_rows(min_row=2), start=2):
            if not any(cell.value not in (None, "") for cell in row):
                continue
            total_detail_rows += 1
            number = ""
            try:
                number = _teks_import_exchange(cell_value(row, detail_map, "NO_RESI")).upper()
                if not number:
                    raise ValueError("NO_RESI pada DETAIL_BARANG wajib diisi.")
                if number in headers_skipped:
                    continue
                header = header_by_number.get(number)
                if header is None:
                    raise ValueError(f"Nomor Resi {number} tidak ditemukan atau ditandai LEWATI pada DATA_RESI.")

                action = _teks_import_exchange(cell_value(row, detail_map, "AKSI")).upper() or "AUTO"
                if action not in {"AUTO", "HAPUS", "LEWATI"}:
                    raise ValueError("AKSI pada DETAIL_BARANG hanya boleh AUTO, HAPUS, atau LEWATI.")

                detail_id_raw = cell_value(row, detail_map, "ID_DETAIL")
                detail_id = None
                if detail_id_raw not in (None, ""):
                    detail_decimal = _angka_import_exchange(detail_id_raw, label="ID_DETAIL")
                    detail_id = int(detail_decimal)
                    if detail_decimal != detail_id or detail_id < 1:
                        raise ValueError("ID_DETAIL harus berupa bilangan bulat positif.")
                    if detail_id in seen_detail_ids:
                        raise ValueError(f"ID_DETAIL {detail_id} muncul lebih dari satu kali.")
                    seen_detail_ids.add(detail_id)

                order_raw = cell_value(row, detail_map, "URUTAN")
                order = None
                if order_raw not in (None, ""):
                    order_decimal = _angka_import_exchange(order_raw, label="URUTAN")
                    order = int(order_decimal)
                    if order_decimal != order or order < 1:
                        raise ValueError("URUTAN harus bilangan bulat positif.")

                item = {
                    "nama": _teks_import_exchange(cell_value(row, detail_map, "NAMA_BARANG")).upper(),
                    "qty": _teks_import_exchange(cell_value(row, detail_map, "KOLI")),
                    "berat": _angka_import_exchange(cell_value(row, detail_map, "BERAT"), label="BERAT DETAIL"),
                    "cbm": _angka_import_exchange(cell_value(row, detail_map, "CBM"), label="CBM DETAIL"),
                }
                has_value = _detail_berisi_data(item)
                if action == "HAPUS" and detail_id is None:
                    raise ValueError("AKSI=HAPUS hanya boleh digunakan untuk detail lama yang memiliki ID_DETAIL.")
                if detail_id is not None:
                    if not header.get("baseline"):
                        raise ValueError("Detail ID_DETAIL hanya boleh dipakai untuk Resi hasil ekspor.")
                    baseline_detail_ids = {
                        int(detail.get("id_detail") or 0)
                        for detail in (header["baseline"].get("details") or [])
                    }
                    if detail_id not in baseline_detail_ids:
                        raise ValueError(
                            f"ID_DETAIL {detail_id} bukan milik Resi {number} pada snapshot ekspor."
                        )
                    baseline_detail = next(
                        detail for detail in header["baseline"].get("details") or []
                        if int(detail.get("id_detail") or 0) == detail_id
                    )
                    if order is not None and order != int(baseline_detail.get("urutan") or 1):
                        raise ValueError(
                            "URUTAN item lama tidak boleh diubah. Untuk menambah item, gunakan baris baru."
                        )
                elif action == "HAPUS":
                    raise ValueError("Detail baru tidak dapat dihapus sebelum disimpan ke database.")

                if detail_id is not None or has_value:
                    header["detail_rows"].append({
                        "row": row_number,
                        "id_detail": detail_id,
                        "urutan": order,
                        "action": action,
                        "item": item,
                    })
            except Exception as exc:
                if number:
                    invalid_numbers.add(number)
                detail_issues.append({"row": row_number, "no_resi": number, "reason": str(exc)})

        issues.extend(detail_issues)

        # Resi baru tetap memakai jalur simpan resmi. Detail dengan ID kosong
        # adalah item baru dan urutannya mengikuti kolom URUTAN.
        for number, header in header_by_number.items():
            if header.get("baseline"):
                continue
            detail_rows = [item for item in header.get("detail_rows", []) if item.get("action") != "LEWATI"]
            orders = set()
            for item in detail_rows:
                order = item.get("urutan")
                if order is None:
                    order = len(orders) + 1
                    item["urutan"] = order
                if order in orders:
                    invalid_numbers.add(number)
                    issues.append({
                        "row": item.get("row"),
                        "no_resi": number,
                        "reason": f"URUTAN {order} duplikat untuk Resi baru {number}.",
                    })
                orders.add(order)
            ordered = sorted(detail_rows, key=lambda item: int(item.get("urutan") or 1))
            header["record"]["rincian"] = [item["item"] for item in ordered]
            if not header["record"]["rincian"]:
                invalid_numbers.add(number)
                issues.append({
                    "row": header["row"], "no_resi": number,
                    "reason": "Resi baru wajib memiliki minimal satu baris detail pada DETAIL_BARANG.",
                })

        # Baca keadaan DB sekali untuk klasifikasi seluruh Resi yang sudah ada.
        conn = db_service.get_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            records_new = []
            records_update = []
            duplicates_db = []
            conflicts_db = []
            unchanged = []
            warnings_summary = []
            warnings_invoice = []
            total_detail_updates = 0
            total_detail_adds = 0
            total_detail_deletes = 0

            for number, header in header_by_number.items():
                if number in invalid_numbers:
                    continue
                record = header["record"]
                baseline = header.get("baseline")

                current_row = cursor.execute(
                    "SELECT * FROM data_resi WHERE UPPER(TRIM(no_resi)) = ? LIMIT 1",
                    (number,),
                ).fetchone()

                if not baseline:
                    if current_row:
                        existing_branch = str(current_row["kode_cabang"] or "").strip().upper()
                        if existing_branch == cabang and not str(current_row["deleted_at"] or "").strip():
                            duplicates_db.append({
                                "row": header["row"], "no_resi": number,
                                "reason": "Nomor Resi sudah ada. Baris baru tidak dipakai untuk memperbarui Resi lama; gunakan baris hasil ekspor yang memiliki kunci."
                            })
                        else:
                            conflicts_db.append({
                                "row": header["row"], "no_resi": number,
                                "reason": f"Nomor Resi sudah dipakai cabang {existing_branch or '-'} atau sudah dihapus."
                            })
                        continue
                    variants = db_service._cari_varian_resi_lokal_cursor(cursor, number, cabang)
                    if variants:
                        conflicts_db.append({
                            "row": header["row"], "no_resi": number,
                            "reason": "Nomor dasar sudah digunakan oleh varian pajak/nonpajak: " + ", ".join(variants),
                        })
                        continue
                    records_new.append(record)
                    continue

                if current_row is None:
                    conflicts_db.append({
                        "row": header["row"], "no_resi": number,
                        "reason": "Resi pada snapshot sudah tidak ditemukan di database. Import tidak akan membuat ulang atau memulihkan Resi yang dihapus."
                    })
                    continue
                existing_branch = str(current_row["kode_cabang"] or "").strip().upper()
                if existing_branch != cabang or str(current_row["deleted_at"] or "").strip():
                    conflicts_db.append({
                        "row": header["row"], "no_resi": number,
                        "reason": f"Resi tidak lagi aktif pada cabang {cabang}."
                    })
                    continue

                baseline_header = baseline.get("header") or {}
                header_updates = {}
                header_diffs = {}
                header_conflicts = []
                for field in FIELD_HEADER_EXCHANGE_EDITABLE:
                    before = _canonical_exchange_value(field, baseline_header.get(field))
                    excel_value = _canonical_exchange_value(field, record.get(field))
                    current_value = _canonical_exchange_value(field, current_row[field])
                    if excel_value == before:
                        continue
                    if current_value == excel_value:
                        continue
                    if current_value == before:
                        header_updates[field] = record.get(field)
                        header_diffs[field] = {
                            "before": baseline_header.get(field),
                            "after": record.get(field),
                        }
                    else:
                        header_conflicts.append(field.upper())

                # Ringkasan barang bukan sumber data. Jika diedit, tampilkan
                # catatan dan abaikan; perubahan barang dilakukan di DETAIL_BARANG.
                if header.get("summary_changed"):
                    warnings_summary.append({
                        "row": header["row"], "no_resi": number,
                        "fields": list(header["summary_changed"]),
                        "reason": "Kolom ringkasan di DATA_RESI diabaikan; ubah item pada DETAIL_BARANG."
                    })

                current_details_rows = cursor.execute(
                    """
                    SELECT id_detail, urutan, nama_barang, koli, berat, cbm
                    FROM data_resi_detail
                    WHERE no_resi = ? AND deleted_at IS NULL
                    ORDER BY urutan ASC, id_detail ASC
                    """,
                    (number,),
                ).fetchall()
                current_details = {
                    int(row[0]): {
                        "urutan": int(row[1] or 1),
                        "nama": str(row[2] or "").strip().upper(),
                        "qty": str(row[3] or "").strip(),
                        "berat": float(row[4] or 0),
                        "cbm": float(row[5] or 0),
                    }
                    for row in current_details_rows
                }
                baseline_details = {
                    int(item.get("id_detail") or 0): {
                        "urutan": int(item.get("urutan") or 1),
                        "nama": item.get("nama") or "",
                        "qty": item.get("qty") or "",
                        "berat": item.get("berat") or 0,
                        "cbm": item.get("cbm") or 0,
                    }
                    for item in (baseline.get("details") or [])
                }
                # Idempotensi: detail tanpa ID yang sebelumnya sudah berhasil
                # ditambahkan dari workbook ini dikenali dari item yang identik
                # di luar snapshot awal. Gunakan satu-per-satu agar dua item
                # identik yang memang ditambahkan tetap dihitung terpisah.
                detail_baru_di_db = {
                    detail_id: item
                    for detail_id, item in current_details.items()
                    if detail_id not in baseline_details
                }
                detail_seen = set()
                detail_ops = {"update": [], "delete": [], "add": []}
                detail_diffs = []
                detail_conflicts = []
                for detail_row in header.get("detail_rows") or []:
                    detail_id = detail_row.get("id_detail")
                    action = detail_row.get("action") or "AUTO"
                    if detail_id is not None:
                        detail_seen.add(detail_id)
                    if action == "LEWATI":
                        continue
                    if detail_id is None:
                        if action == "HAPUS":
                            detail_conflicts.append("Detail baru tidak dapat dihapus.")
                            continue
                        item_baru = dict(detail_row.get("item") or {})
                        canonical_baru = _canonical_detail_exchange(item_baru)
                        sudah_ada_id = next((
                            current_id for current_id, current_item in detail_baru_di_db.items()
                            if _canonical_detail_exchange(current_item) == canonical_baru
                        ), None)
                        if sudah_ada_id is not None:
                            detail_baru_di_db.pop(sudah_ada_id, None)
                            warnings_summary.append({
                                "row": detail_row.get("row"), "no_resi": number,
                                "reason": f"Detail baru ini sudah ditemukan di database dengan ID_DETAIL {sudah_ada_id}; tidak akan ditambahkan ulang."
                            })
                        else:
                            detail_ops["add"].append(item_baru)
                            detail_diffs.append({"action": "ADD", "after": item_baru})
                        continue

                    before = baseline_details.get(detail_id)
                    current = current_details.get(detail_id)
                    if before is None:
                        detail_conflicts.append(f"ID_DETAIL {detail_id} tidak ditemukan pada snapshot.")
                        continue
                    if action == "HAPUS":
                        if current is None:
                            continue
                        if _canonical_detail_exchange(current) == _canonical_detail_exchange(before):
                            detail_ops["delete"].append(detail_id)
                            detail_diffs.append({"action": "DELETE", "id_detail": detail_id, "before": dict(before)})
                        else:
                            detail_conflicts.append(f"ID_DETAIL {detail_id} berubah di database sejak ekspor.")
                        continue

                    excel_item = _canonical_detail_exchange(detail_row.get("item") or {})
                    before_item = _canonical_detail_exchange(before)
                    if excel_item == before_item:
                        continue
                    if current is None:
                        detail_conflicts.append(f"ID_DETAIL {detail_id} sudah tidak aktif di database.")
                        continue
                    current_item = _canonical_detail_exchange(current)
                    if current_item == excel_item:
                        continue
                    if current_item == before_item:
                        item_baru = dict(detail_row.get("item") or {})
                        detail_ops["update"].append({
                            "id_detail": detail_id,
                            "item": item_baru,
                        })
                        detail_diffs.append({
                            "action": "UPDATE", "id_detail": detail_id,
                            "before": dict(before), "after": item_baru,
                        })
                    else:
                        detail_conflicts.append(f"ID_DETAIL {detail_id} juga diubah di database.")

                # Baris detail yang dihapus dari worksheet tidak dianggap hapus.
                omitted_ids = set(baseline_details).difference(detail_seen)
                if omitted_ids:
                    warnings_summary.append({
                        "row": header["row"], "no_resi": number,
                        "reason": f"{len(omitted_ids)} baris detail tidak ditemukan di sheet dan dipertahankan. Gunakan AKSI=HAPUS untuk menghapus item secara eksplisit."
                    })

                if len(detail_ops["delete"]) >= (
                    len(current_details) + len(detail_ops["add"])
                ) and detail_ops["delete"]:
                    detail_conflicts.append(
                        "Resi harus menyisakan minimal satu detail barang aktif."
                    )

                if header_conflicts:
                    conflicts_db.append({
                        "row": header["row"], "no_resi": number,
                        "reason": "Perubahan bersamaan pada field: " + ", ".join(header_conflicts) + ". Nilai Excel dan database berbeda dari snapshot ekspor."
                    })
                    continue
                if detail_conflicts:
                    conflicts_db.append({
                        "row": header["row"], "no_resi": number,
                        "reason": "Konflik detail: " + "; ".join(detail_conflicts)
                    })
                    continue

                if not header_updates and not any(detail_ops.values()):
                    unchanged.append({"row": header["row"], "no_resi": number, "reason": "Tidak ada perubahan untuk diterapkan."})
                    continue

                invoice_warning = None
                finance_fields = {"subtotal_ongkir", "total_ongkir", "pembayaran"}
                if finance_fields.intersection(header_updates):
                    try:
                        invoice_warning = db_service.cek_proteksi_invoice_resi(
                            number, perubahan=header_updates, kode_cabang=cabang
                        )
                    except Exception:
                        invoice_warning = None
                    if invoice_warning and invoice_warning.get("terkait"):
                        warnings_invoice.append({
                            "row": header["row"], "no_resi": number,
                            "invoices": invoice_warning.get("invoices") or [],
                            "reason": "Perubahan finansial pada Resi yang sudah terkait Invoice; Invoice adalah snapshot dan tidak diperbarui otomatis."
                        })

                plan = {
                    "no_resi": number,
                    "row": header["row"],
                    "expected_revision": int(current_row["revision"] or 0),
                    "header_updates": header_updates,
                    "header_diffs": header_diffs,
                    "detail_ops": detail_ops,
                    "detail_diffs": detail_diffs,
                    "changed_fields": sorted(header_updates),
                    "invoice_warning": bool(invoice_warning and invoice_warning.get("terkait")),
                }
                records_update.append(plan)
                total_detail_updates += len(detail_ops["update"])
                total_detail_adds += len(detail_ops["add"])
                total_detail_deletes += len(detail_ops["delete"])

            # Invaliditas pada salah satu detail membatalkan record terkait
            # sepenuhnya, bukan mengimpor detail valid sebagian.
            invalid_numbers.update(
                str(item.get("no_resi") or "").upper()
                for item in detail_issues if item.get("no_resi")
            )
            invalid_set = set(invalid_numbers)
            records_new = [record for record in records_new if record["no_resi"] not in invalid_set]
            records_update = [plan for plan in records_update if plan["no_resi"] not in invalid_set]

        finally:
            conn.close()

    finally:
        workbook.close()

    conflicts = conflicts_file + conflicts_db
    duplicates = duplicates_file + duplicates_db
    return {
        "path": str(path),
        "kode_cabang": cabang,
        "format_version": version,
        "total_baris": total_data_rows,
        "total_detail_dibaca": total_detail_rows,
        "records_ready": records_new,
        "records_new": records_new,
        "records_update": records_update,
        "jumlah_baru": len(records_new),
        "jumlah_update": len(records_update),
        "jumlah_detail_update": total_detail_updates,
        "jumlah_detail_tambah": total_detail_adds,
        "jumlah_detail_hapus": total_detail_deletes,
        "duplikat": duplicates,
        "jumlah_duplikat": len(duplicates),
        "konflik": conflicts,
        "jumlah_konflik": len(conflicts),
        "invalid": issues,
        "jumlah_invalid": len(issues),
        "tidak_berubah": unchanged,
        "jumlah_tidak_berubah": len(unchanged),
        "baris_dilewati": skipped_rows,
        "peringatan_ringkasan": warnings_summary,
        "peringatan_invoice": warnings_invoice,
        "total_detail": sum(len(record.get("rincian") or []) for record in records_new),
    }



def _nilai_sel_aman(cell, label):
    if cell.data_type == "f":
        raise ValueError(f"{label} tidak boleh berisi formula Excel.")
    return cell.value


def _angka_id_detail(value):
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"ID detail tidak valid: {value!r}.")
    if number < 1:
        raise ValueError(f"ID detail tidak valid: {value!r}.")
    return number


def _baca_kota_nota(value):
    text = str(value or "").strip()
    if ":" in text:
        text = text.split(":", 1)[1].strip()
    return text


def _baris_total_nota(ws):
    for row_no in range(1, ws.max_row + 1):
        value = str(ws.cell(row_no, 7).value or "").strip().upper()
        if value in {"TOTAL :", "TOTAL:"}:
            return row_no
    raise ValueError("Baris TOTAL tidak ditemukan. Jangan menghapus struktur tabel nota.")


def _baca_snapshot_exchange(ws_baseline, cabang):
    magic = str(ws_baseline.cell(1, 2).value or "").strip()
    if str(ws_baseline.cell(1, 1).value or "").strip() != "KARGO_RESI_BASELINE" or magic != DATA_RESI_EXCHANGE_MAGIC:
        raise ValueError("Snapshot Smart Merge tidak ditemukan atau tidak valid.")
    try:
        version = int(ws_baseline.cell(2, 2).value or 0)
    except (TypeError, ValueError):
        version = 0
    branch = str(ws_baseline.cell(3, 2).value or "").strip().upper()
    if version != DATA_RESI_EXCHANGE_VERSION:
        raise ValueError(
            f"Versi workbook tidak didukung (ditemukan {version}, diperlukan {DATA_RESI_EXCHANGE_VERSION}). "
            "Ekspor ulang Resi dari Kargo versi terbaru."
        )
    if branch != cabang:
        raise ValueError(
            f"File dibuat untuk cabang {branch or '-'}, sedangkan cabang aktif {cabang}."
        )

    result = {}
    for row in ws_baseline.iter_rows(min_row=7, values_only=True):
        if not row or not row[0]:
            continue
        number = _teks_import_exchange(row[0]).upper()
        try:
            revision = int(row[1] or 0)
            snapshot = json.loads(str(row[2] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"Snapshot Resi {number or '-'} rusak.") from exc
        if not isinstance(snapshot, dict) or number in result:
            raise ValueError(f"Snapshot Resi {number or '-'} tidak valid atau ganda.")
        snapshot["revision"] = revision
        result[number] = snapshot
    return result


def _tulis_baris_data_internal(ws_data, record, key_number):
    values = [
        record.get("no_resi"), record.get("tanggal_masuk"),
        record.get("pengirim"), record.get("hp_pengirim"),
        record.get("alamat_pengirim"), record.get("kota_asal"),
        record.get("penerima"), record.get("hp_penerima"),
        record.get("alamat_penerima"), record.get("kota_tujuan"),
        record.get("nama_barang"), record.get("koli"),
        record.get("berat"), record.get("cbm"),
        record.get("ongkir_per_kg"), record.get("ongkir_per_cbm"),
        record.get("subtotal_ongkir"), record.get("jenis_pajak"),
        record.get("total_ongkir"), record.get("pembayaran"),
        "AUTO", key_number or "",
    ]
    ws_data.append(values)
    row_no = ws_data.max_row
    for col_idx, value in enumerate(values, start=1):
        cell = ws_data.cell(row_no, col_idx)
        if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
            cell.data_type = "s"
    return row_no


def _pratinjau_workbook_nota_v3(source_path: str, kode_cabang: str) -> dict:
    """Konversi sheet nota cetak per Resi ke struktur internal Smart Merge v2."""
    import os
    import tempfile
    from openpyxl import Workbook, load_workbook

    path = Path(str(source_path or "")).expanduser()
    cabang = str(kode_cabang or "").strip().upper()
    if not path.is_file():
        raise FileNotFoundError(f"File Excel tidak ditemukan: {path}")
    if path.suffix.lower() != ".xlsx":
        raise ValueError("Import Resi hanya menerima file .xlsx.")
    if not cabang:
        raise ValueError("Kode cabang aktif tidak tersedia.")

    source = load_workbook(path, read_only=False, data_only=False)
    temp_path = None
    pre_issues = []
    invalid_numbers = set()
    sheet_count = 0
    detail_count = 0
    try:
        if "INDEX" not in source.sheetnames or "__KARGO_BASELINE" not in source.sheetnames:
            raise ValueError(
                "Workbook bukan format Data Resi nota cetak dari Kargo. "
                "Gunakan workbook dari menu Ekspor > Resi pada versi terbaru."
            )
        baseline_by_number = _baca_snapshot_exchange(source["__KARGO_BASELINE"], cabang)

        internal = Workbook()
        ws_data = internal.active
        ws_data.title = "DATA_RESI"
        ws_detail = internal.create_sheet("DETAIL_BARANG")
        ws_info = internal.create_sheet("PETUNJUK")
        ws_base = internal.create_sheet("__KARGO_BASELINE")
        ws_data.append(list(KOLOM_DATA_RESI))
        ws_detail.append(list(KOLOM_DETAIL_BARANG))
        ws_info.append(["KARGO_RESI_DATA_EXCHANGE", DATA_RESI_EXCHANGE_MAGIC])
        ws_info.append(["FORMAT_VERSION", 2])
        ws_info.append(["KODE_CABANG", cabang])
        ws_info.append(["WAKTU_EKSPOR", datetime.now().isoformat(timespec="seconds")])
        ws_base.append(["KARGO_RESI_BASELINE", DATA_RESI_EXCHANGE_MAGIC])
        ws_base.append(["FORMAT_VERSION", 2])
        ws_base.append(["KODE_CABANG", cabang])
        ws_base.append(["WAKTU_EKSPOR", str(source["__KARGO_BASELINE"].cell(4, 2).value or "")])
        ws_base.append([])
        ws_base.append(["NO_RESI", "REVISION", "SNAPSHOT_JSON"])
        for row in source["__KARGO_BASELINE"].iter_rows(min_row=7, values_only=True):
            if row and row[0]:
                ws_base.append(list(row[:3]))
        ws_base.sheet_state = "veryHidden"

        seen_numbers = set()
        for ws in source.worksheets:
            if ws.title in {"INDEX", "TEMPLATE_RESI", "__KARGO_BASELINE"}:
                continue
            sheet_count += 1
            number = ""
            try:
                marker = str(_nilai_sel_aman(ws.cell(1, 23), "Metadata sheet") or "").strip()
                key_number = str(_nilai_sel_aman(ws.cell(2, 23), "Kunci sheet") or "").strip().upper()
                if marker != SHEET_META_MARKER:
                    raise ValueError("Metadata identitas sheet hilang. Jangan menghapus kolom metadata tersembunyi.")
                number = _teks_import_exchange(_nilai_sel_aman(ws["S2"], "NO. RESI")).upper()
                if not number:
                    raise ValueError("NO. RESI wajib diisi pada kotak kanan atas nota.")
                if number in seen_numbers:
                    raise ValueError("NO. RESI muncul lebih dari satu kali di workbook.")
                seen_numbers.add(number)
                if key_number != "NEW":
                    if not key_number:
                        raise ValueError("Kunci Resi tersembunyi kosong. Ekspor ulang workbook.")
                    if key_number != number:
                        raise ValueError(
                            f"Nomor Resi lama terkunci ({key_number}). Mengganti nomor harus melalui aplikasi; "
                            "untuk menambah Resi baru, salin TEMPLATE_RESI."
                        )
                    baseline = baseline_by_number.get(key_number)
                    if baseline is None:
                        raise ValueError("Snapshot untuk Resi ini tidak ditemukan.")
                else:
                    baseline = None

                support_start = ws.cell(3, 23).value
                try:
                    support_start = int(support_start)
                except (TypeError, ValueError):
                    support_start = None
                if not support_start or str(ws.cell(support_start, 1).value or "").strip().upper() != "DATA PENDUKUNG IMPORT — BAGIAN INI TIDAK DICETAK":
                    support_start = next((r for r in range(1, ws.max_row + 1)
                                          if str(ws.cell(r, 1).value or "").strip().upper().startswith("DATA PENDUKUNG IMPORT")), None)
                if not support_start:
                    raise ValueError("Bagian DATA PENDUKUNG tidak ditemukan. Ekspor ulang workbook.")
                support_row1 = support_start + 1
                support_row2 = support_start + 2

                def value(cell_ref, label):
                    return _nilai_sel_aman(ws[cell_ref], label)

                date_value = value("P2", "TANGGAL MASUK")
                sender = _teks_import_exchange(value("A6", "PENGIRIM")).upper()
                sender_phone = _teks_import_exchange(value("A7", "HP PENGIRIM"))
                sender_address = _teks_import_exchange(value("A8", "ALAMAT PENGIRIM")).upper()
                receiver = _teks_import_exchange(value("K6", "PENERIMA")).upper()
                receiver_phone = _teks_import_exchange(value("K7", "HP PENERIMA"))
                receiver_address = _teks_import_exchange(value("K8", "ALAMAT PENERIMA")).upper()
                city = _baca_kota_nota(value("K11", "KOTA TUJUAN")).upper()

                origin_city = _teks_import_exchange(ws.cell(support_row1, 2).value).upper()
                province = _teks_import_exchange(ws.cell(support_row1, 6).value).upper()
                ongkir_kg = _nilai_sel_aman(ws.cell(support_row1, 10), "ONGKIR/KG")
                ongkir_cbm = _nilai_sel_aman(ws.cell(support_row1, 13), "ONGKIR/CBM")
                subtotal = _nilai_sel_aman(ws.cell(support_row1, 16), "SUBTOTAL ONGKIR")
                jenis_pajak = _teks_import_exchange(ws.cell(support_row2, 2).value).upper() or "NONPAJAK"
                total_ongkir = _nilai_sel_aman(ws.cell(support_row2, 5), "TOTAL ONGKIR")
                pembayaran = _teks_import_exchange(ws.cell(support_row2, 8).value)

                if baseline:
                    base_destination = str((baseline.get("header") or {}).get("kota_tujuan") or "").strip()
                    base_province = base_destination.split(" - ", 1)[0].strip() if " - " in base_destination else ""
                    if not province:
                        province = base_province
                destination = f"{province} - {city}".strip(" -") if province and city else city
                if not destination and baseline:
                    destination = str((baseline.get("header") or {}).get("kota_tujuan") or "")

                if baseline:
                    summary = baseline.get("summary") or {}
                else:
                    summary = {"nama_barang": "", "koli": "", "berat": 0, "cbm": 0}

                record = {
                    "no_resi": number,
                    "tanggal_masuk": date_value,
                    "pengirim": sender,
                    "hp_pengirim": sender_phone,
                    "alamat_pengirim": sender_address,
                    "kota_asal": origin_city,
                    "penerima": receiver,
                    "hp_penerima": receiver_phone,
                    "alamat_penerima": receiver_address,
                    "kota_tujuan": destination,
                    "nama_barang": summary.get("nama_barang", ""),
                    "koli": summary.get("koli", ""),
                    "berat": summary.get("berat", 0),
                    "cbm": summary.get("cbm", 0),
                    "ongkir_per_kg": ongkir_kg,
                    "ongkir_per_cbm": ongkir_cbm,
                    "subtotal_ongkir": subtotal,
                    "jenis_pajak": jenis_pajak,
                    "total_ongkir": total_ongkir,
                    "pembayaran": pembayaran,
                }

                # Data lama harus cocok dengan identitas pada snapshot. Sheet
                # TEMPLATE_RESI (yang disalin) menggunakan kunci NEW dan tidak
                # membawa ID detail milik Resi lain.
                _tulis_baris_data_internal(ws_data, record, key_number if key_number != "NEW" else "")

                total_row = _baris_total_nota(ws)
                baseline_details = (baseline or {}).get("details") or []
                baseline_by_id = {
                    int(item.get("id_detail") or 0): item
                    for item in baseline_details if item.get("id_detail") not in (None, "")
                }
                seen_existing_ids = []
                new_order = max([int(item.get("urutan") or 0) for item in baseline_details] or [0])
                for row_no in range(13, total_row):
                    name_value = _nilai_sel_aman(ws.cell(row_no, 2), "NAMA BARANG")
                    qty_value = _nilai_sel_aman(ws.cell(row_no, 13), "KOLI")
                    weight_value = _nilai_sel_aman(ws.cell(row_no, 15), "BERAT")
                    cbm_value = _nilai_sel_aman(ws.cell(row_no, 18), "CBM")
                    detail_id = _angka_id_detail(_nilai_sel_aman(ws.cell(row_no, 21), "ID DETAIL"))
                    action = _teks_import_exchange(_nilai_sel_aman(ws.cell(row_no, 22), "AKSI DETAIL")).upper() or "AUTO"
                    values_present = any(v not in (None, "") for v in (name_value, qty_value, weight_value, cbm_value))
                    if detail_id is not None:
                        if key_number == "NEW":
                            raise ValueError("Sheet Resi baru masih membawa ID detail dari sheet lain; gunakan TEMPLATE_RESI asli.")
                        if detail_id not in baseline_by_id:
                            raise ValueError(f"ID_DETAIL {detail_id} tidak cocok dengan snapshot Resi {number}.")
                        seen_existing_ids.append(detail_id)
                        detail_order = int(baseline_by_id[detail_id].get("urutan") or 1)
                        if not values_present:
                            action = "HAPUS"
                    elif values_present:
                        new_order += 1
                        detail_order = new_order
                    else:
                        continue

                    if key_number == "NEW" and detail_id is not None:
                        raise ValueError("Template Resi baru tidak boleh memakai ID detail lama.")
                    ws_detail.append([
                        number,
                        detail_order,
                        _teks_import_exchange(name_value).upper(),
                        _teks_import_exchange(qty_value),
                        _angka_import_exchange(weight_value, label="BERAT DETAIL"),
                        _angka_import_exchange(cbm_value, label="CBM DETAIL"),
                        detail_id if detail_id is not None else "",
                        action,
                    ])
                    detail_count += 1

                # Urutan relatif detail lama tidak boleh berubah. Baris yang
                # sengaja dihapus fisik dianggap omitted (dipertahankan), bukan
                # instruksi hapus.
                expected_order = [
                    int(item.get("id_detail") or 0)
                    for item in sorted(baseline_details, key=lambda x: (int(x.get("urutan") or 1), int(x.get("id_detail") or 0)))
                ]
                expected_present = [item for item in expected_order if item in set(seen_existing_ids)]
                if seen_existing_ids != expected_present:
                    raise ValueError("Urutan baris detail lama berubah. Pindahkan nilai pada barisnya tanpa mengurutkan ulang baris.")

            except Exception as exc:
                pre_issues.append({"row": ws.title, "no_resi": number, "reason": str(exc)})
                if number:
                    invalid_numbers.add(number)

        # Simpan workbook normalisasi sementara. Parser Smart Merge v2 yang
        # sudah teruji tetap menangani perbandingan tiga arah dan klasifikasi.
        with tempfile.NamedTemporaryFile(prefix="kargo_resi_preview_", suffix=".xlsx", delete=False) as handle:
            temp_path = handle.name
        internal.save(temp_path)
        internal.close()

    finally:
        source.close()

    try:
        preview = _pratinjau_import_data_resi_tabel_v2(temp_path, cabang)
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass

    preview["path"] = str(path)
    preview["format_version"] = DATA_RESI_EXCHANGE_VERSION
    preview["total_baris"] = sheet_count
    preview["total_detail_dibaca"] = detail_count
    if pre_issues:
        preview["invalid"].extend(pre_issues)
        invalid_numbers.update(str(item.get("no_resi") or "").upper() for item in pre_issues if item.get("no_resi"))
        preview["records_new"] = [
            item for item in preview.get("records_new", [])
            if str(item.get("no_resi") or "").upper() not in invalid_numbers
        ]
        preview["records_ready"] = preview["records_new"]
        preview["records_update"] = [
            item for item in preview.get("records_update", [])
            if str(item.get("no_resi") or "").upper() not in invalid_numbers
        ]
        preview["jumlah_baru"] = len(preview["records_new"])
        preview["jumlah_update"] = len(preview["records_update"])
        preview["jumlah_invalid"] = len(preview["invalid"])
        preview["total_detail"] = sum(len(item.get("rincian") or []) for item in preview["records_new"])
    preview["format_layout"] = "NOTA_PER_RESI"
    return preview


def pratinjau_import_data_resi_excel(source_path: str, kode_cabang: str) -> dict:
    """Preview Smart Merge untuk workbook nota cetak per Resi.

    Workbook tabel terpisah v2 tetap dibaca untuk kompatibilitas; ekspor baru
    menghasilkan layout nota cetak v3.
    """
    from openpyxl import load_workbook
    path = Path(str(source_path or "")).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"File Excel tidak ditemukan: {path}")
    probe = load_workbook(path, read_only=True, data_only=False)
    try:
        if "DATA_RESI" in probe.sheetnames and "DETAIL_BARANG" in probe.sheetnames:
            return _pratinjau_import_data_resi_tabel_v2(str(path), kode_cabang)
        if "__KARGO_BASELINE" not in probe.sheetnames:
            raise ValueError("Sheet snapshot Smart Merge tidak ditemukan. Gunakan workbook Arsip Resi hasil menu Ekspor > Resi.")
        try:
            version = int(probe["__KARGO_BASELINE"].cell(2, 2).value or 0)
        except (TypeError, ValueError):
            version = 0
        if version != DATA_RESI_EXCHANGE_VERSION:
            raise ValueError(
                f"Versi workbook tidak didukung (ditemukan {version}, diperlukan {DATA_RESI_EXCHANGE_VERSION}). "
                "Ekspor ulang Resi dari Kargo versi terbaru."
            )
    finally:
        probe.close()
    return _pratinjau_workbook_nota_v3(str(path), kode_cabang)


class ResiImporter:
    """Facade importer Resi untuk dipakai oleh DataImportManager/Worker."""

    def preview(self, source_path: str, kode_cabang: str) -> dict:
        return pratinjau_import_data_resi_excel(source_path, kode_cabang)

    def import_batch(
        self,
        records_new,
        selected_updates,
        kode_cabang: str,
        *,
        progress=None,
        cancelled=None,
    ) -> dict:
        return db_service.impor_transaksi_resi_smart_merge_batch(
            records_new,
            selected_updates,
            kode_cabang,
            progress=progress,
            cancelled=cancelled,
        )
