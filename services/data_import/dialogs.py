"""Dialog bersama untuk pemilihan file dan peninjauan proses import."""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QProgressDialog,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from utils.tooltip_helper import set_tooltip


class DataImportDialogs:
    """Kumpulan dialog import agar perilaku antar-modul konsisten."""

    @staticmethod
    def pilih_file_excel(parent, title="Pilih File Import", directory=None):
        initial = str(directory or "")
        if not initial or not os.path.isdir(initial):
            initial = os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            parent,
            str(title or "Pilih File Import"),
            initial,
            "Excel Workbook (*.xlsx)",
        )
        return str(path or "").strip()

    @staticmethod
    def buat_progress(parent, title, label, *, maximum=0, cancellable=False):
        progress = QProgressDialog(
            str(label or "Menyiapkan import..."),
            "Batalkan" if cancellable else "",
            0,
            max(0, int(maximum or 0)),
            parent,
        )
        progress.setWindowTitle(str(title or "Impor Data"))
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        if not cancellable:
            progress.setCancelButton(None)
            progress.setRange(0, 0)
        return progress

    @staticmethod
    def _contoh_issue(daftar, batas=5):
        hasil = []
        for item in (daftar or [])[:batas]:
            nomor = str(item.get("no_resi") or "-")
            baris = item.get("row") or "-"
            alasan = str(item.get("reason") or "")
            hasil.append(f"Baris {baris} · {nomor}: {alasan}")
        if len(daftar or []) > batas:
            hasil.append(f"...dan {len(daftar) - batas} baris lainnya.")
        return "\n".join(hasil)

    @staticmethod
    def _teks_perubahan_resi(plan):
        label_field = {
            "tanggal_masuk": "Tanggal masuk",
            "pengirim": "Pengirim",
            "hp_pengirim": "HP pengirim",
            "alamat_pengirim": "Alamat pengirim",
            "kota_asal": "Kota asal",
            "penerima": "Penerima",
            "hp_penerima": "HP penerima",
            "alamat_penerima": "Alamat penerima",
            "kota_tujuan": "Kota tujuan",
            "ongkir_per_kg": "Ongkir/kg",
            "ongkir_per_cbm": "Ongkir/CBM",
            "subtotal_ongkir": "Subtotal ongkir",
            "total_ongkir": "Total ongkir",
            "pembayaran": "Pembayaran",
        }
        lines = []
        for field, diff in (plan.get("header_diffs") or {}).items():
            before = str(diff.get("before") if diff.get("before") is not None else "(kosong)")
            after = str(diff.get("after") if diff.get("after") is not None else "(kosong)")
            lines.append(f"{label_field.get(field, field)}: {before} → {after}")
        for diff in plan.get("detail_diffs") or []:
            action = diff.get("action")
            if action == "UPDATE":
                before = diff.get("before") or {}
                after = diff.get("after") or {}
                lines.append(
                    f"Detail #{diff.get('id_detail')}: "
                    f"{before.get('nama') or '-'} | koli {before.get('qty') or '-'} | "
                    f"berat {before.get('berat') or 0} | CBM {before.get('cbm') or 0} → "
                    f"{after.get('nama') or '-'} | koli {after.get('qty') or '-'} | "
                    f"berat {after.get('berat') or 0} | CBM {after.get('cbm') or 0}"
                )
            elif action == "ADD":
                item = diff.get("after") or {}
                lines.append(
                    f"Tambah detail: {item.get('nama') or '-'} | koli {item.get('qty') or '-'} | "
                    f"berat {item.get('berat') or 0} | CBM {item.get('cbm') or 0}"
                )
            elif action == "DELETE":
                before = diff.get("before") or {}
                lines.append(
                    f"Hapus detail #{diff.get('id_detail')}: {before.get('nama') or '-'} | "
                    f"koli {before.get('qty') or '-'} | berat {before.get('berat') or 0} | "
                    f"CBM {before.get('cbm') or 0}"
                )
        if plan.get("invoice_warning"):
            lines.append(
                "PERHATIAN: Resi terkait Invoice; snapshot Invoice tidak berubah otomatis."
            )
        return "\n".join(lines) if lines else "Perubahan detail/header."

    @classmethod
    def pilih_update_resi(cls, parent, plans):
        """Tampilkan daftar update; semua checkbox OFF sampai dipilih pengguna."""
        if not plans:
            return []

        dialog = QDialog(parent)
        dialog.setWindowTitle("Tinjau Perubahan Resi Lama")
        dialog.resize(980, 620)
        layout = QVBoxLayout(dialog)
        label = QLabel(
            "Perubahan berikut terdeteksi pada Resi yang sudah ada. "
            "Centang hanya perubahan yang memang ingin diterapkan. "
            "Semua pilihan awalnya tidak dicentang untuk mencegah salah edit."
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        table = QTableWidget(len(plans), 3, dialog)
        table.setHorizontalHeaderLabels(
            ["Update", "No. Resi", "Perubahan yang terdeteksi"]
        )
        table.verticalHeader().setVisible(False)
        table.setWordWrap(True)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setColumnWidth(0, 72)
        table.setColumnWidth(1, 150)
        table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        for row_index, plan in enumerate(plans):
            check = QTableWidgetItem()
            check.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
            )
            check.setCheckState(Qt.CheckState.Unchecked)
            table.setItem(row_index, 0, check)
            table.setItem(
                row_index, 1, QTableWidgetItem(str(plan.get("no_resi") or "-"))
            )
            diff_item = QTableWidgetItem(cls._teks_perubahan_resi(plan))
            set_tooltip(diff_item, diff_item.text())
            table.setItem(row_index, 2, diff_item)
        table.resizeRowsToContents()
        layout.addWidget(table, 1)

        controls = QHBoxLayout()
        select_all = QPushButton("Pilih semua")
        clear_all = QPushButton("Kosongkan pilihan")
        controls.addWidget(select_all)
        controls.addWidget(clear_all)
        controls.addStretch(1)
        cancel_button = QPushButton("Batal")
        apply_button = QPushButton("Gunakan pilihan")
        apply_button.setDefault(True)
        controls.addWidget(cancel_button)
        controls.addWidget(apply_button)
        layout.addLayout(controls)

        select_all.clicked.connect(
            lambda: [
                table.item(index, 0).setCheckState(Qt.CheckState.Checked)
                for index in range(len(plans))
            ]
        )
        clear_all.clicked.connect(
            lambda: [
                table.item(index, 0).setCheckState(Qt.CheckState.Unchecked)
                for index in range(len(plans))
            ]
        )
        cancel_button.clicked.connect(dialog.reject)
        apply_button.clicked.connect(dialog.accept)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return [
            plan for index, plan in enumerate(plans)
            if table.item(index, 0).checkState() == Qt.CheckState.Checked
        ]

    @classmethod
    def konfirmasi_import_resi(cls, parent, preview, selected_updates, kode_cabang):
        records_new = list(preview.get("records_new") or preview.get("records_ready") or [])
        updates = list(selected_updates or [])
        duplicates = list(preview.get("duplikat") or [])
        conflicts = list(preview.get("konflik") or [])
        invalid = list(preview.get("invalid") or [])

        ringkasan = [
            f"Cabang tujuan: {kode_cabang}",
            f"Baris DATA_RESI dibaca: {int(preview.get('total_baris') or 0)}",
            f"Baris DETAIL_BARANG dibaca: {int(preview.get('total_detail_dibaca') or 0)}",
            "",
            f"Resi baru siap ditambahkan: {len(records_new)}",
            f"Resi lama terdeteksi berubah: {len(preview.get('records_update') or [])}",
            f"Update Resi lama yang dipilih: {len(updates)}",
            f"Detail diperbarui: {sum(len((p.get('detail_ops') or {}).get('update') or []) for p in updates)}",
            f"Detail ditambahkan: {sum(len((p.get('detail_ops') or {}).get('add') or []) for p in updates)}",
            f"Detail dihapus secara eksplisit: {sum(len((p.get('detail_ops') or {}).get('delete') or []) for p in updates)}",
            f"Duplikat baris file: {len(duplicates)}",
            f"Konflik dengan database: {len(conflicts)}",
            f"Data tidak valid: {len(invalid)}",
        ]
        if duplicates:
            ringkasan.extend(["", "Contoh duplikat:", cls._contoh_issue(duplicates)])
        if conflicts:
            ringkasan.extend([
                "", "Contoh konflik (tidak akan diterapkan):", cls._contoh_issue(conflicts)
            ])
        if invalid:
            ringkasan.extend([
                "", "Contoh data tidak valid (tidak akan diterapkan):", cls._contoh_issue(invalid)
            ])
        invoice_warnings = [p for p in updates if p.get("invoice_warning")]
        if invoice_warnings:
            ringkasan.extend([
                "",
                f"Perhatian: {len(invoice_warnings)} Resi terhubung ke Invoice. "
                "Perubahan finansial Resi tidak memperbarui snapshot Invoice secara otomatis.",
            ])
        summary_warnings = list(preview.get("peringatan_ringkasan") or [])
        if summary_warnings:
            ringkasan.extend([
                "",
                f"Catatan data/detail yang dipertahankan: {len(summary_warnings)}",
                cls._contoh_issue(summary_warnings),
            ])

        if not records_new and not updates:
            QMessageBox.information(
                parent,
                "Preview Import Resi",
                "Tidak ada penambahan atau update yang dipilih.\n\n" + "\n".join(ringkasan),
            )
            return False

        ringkasan.extend([
            "",
            "Data baru akan ditambahkan dengan status awal DI GUDANG.",
            "Hanya update Resi lama yang dicentang yang akan diterapkan.",
            "Penghapusan detail menggunakan soft-delete; detail lain dan riwayat status dipertahankan.",
            "Database akan di-backup otomatis dan seluruh batch diproses dalam satu transaksi.",
            "Lanjutkan?",
        ])
        answer = QMessageBox.question(
            parent,
            "Konfirmasi Smart Merge Resi",
            "\n".join(ringkasan),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes
