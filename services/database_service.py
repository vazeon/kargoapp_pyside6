# services/database_service.py

import sqlite3
import json
import logging
import os
import re
import sys
import uuid
import time
from datetime import datetime
import urllib.error
import urllib.request
from contextlib import contextmanager
from functools import wraps
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from audit_context import install_sqlite_audit_functions
from config import CURRENT_SESSION, DATA_CLIENT, CENTRAL_BRANCH_ROLES, CENTRAL_FULL_ACCESS_HOME_BRANCHES, BRANCH_ACCESS_VIEW, cabang_boleh_tulis, mode_akses_cabang, boleh_edit_pengaturan_session, hash_password_lokal
from supabase_client import SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY, supabase
import services.numbering_service as numbering_service

logger = logging.getLogger(__name__)

_AUTOCOMPLETE_CACHE = {}
_AUTOCOMPLETE_CACHE_TTL = 5.0


# ==============================================================================
# 01. ERROR TERSTRUKTUR
# Dipakai supaya caller (mis. tab_resi.py) tidak perlu cocokkan string pesan
# mentah dari SQLite untuk menentukan jenis kegagalan — cukup cek `.kode`.
# ==============================================================================

class KesalahanTransaksiResi(Exception):
    def __init__(self, kode, pesan):
        self.kode = kode
        self.pesan = pesan
        super().__init__(pesan)

    def __str__(self):
        return self.pesan

KODE_RESI_DUPLIKAT = "RESI_DUPLIKAT"
KODE_RESI_KONFLIK = "RESI_KONFLIK_EDIT"
KODE_DB_ERROR = "DB_ERROR"

# ==============================================================================
# 02. DATABASE CORE & GLOBAL UTILITIES
# ==============================================================================

def get_db_connection(db_name=None):
    """Membuka koneksi SQLite aktif dengan foreign key dan timeout."""
    target_db = db_name or CURRENT_SESSION.get("db_name", "database_cargo.db")
    conn = sqlite3.connect(str(target_db), timeout=20.0)
    conn.execute("PRAGMA foreign_keys = ON")
    install_sqlite_audit_functions(conn)
    # SQLite performance tuning (safe for existing schema)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn

@contextmanager
def _db_transaction(db_name=None, *, immediate=False, write=False):
    """Kelola transaksi SQLite dan cegah mutation saat cabang aktif VIEW ONLY.

    ``write=True`` menyatakan transaksi ini mengubah data: ia mengambil
    BEGIN IMMEDIATE dan tunduk pada blokir VIEW ONLY, sama seperti
    ``immediate=True``. Transaksi baca murni memakai keduanya False.
    """
    immediate = immediate or write
    if immediate and str(CURRENT_SESSION.get("active_access_mode") or "FULL").strip().upper() == BRANCH_ACCESS_VIEW:
        raise PermissionError(
            "Cabang aktif sedang dalam mode VIEW ONLY. Operasi perubahan data tidak diizinkan."
        )
    conn = get_db_connection(db_name)
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn, conn.cursor()
        if conn.in_transaction:
            conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()

def _text(value):
    return str(value or "").strip()

def _upper(value):
    return _text(value).upper()


def normalisasi_metode_pembayaran(value, default="TF (INVOICE)"):
    """Normalisasi label metode pembayaran, termasuk label lama tanpa migrasi."""
    raw = _upper(value)
    aliases = {
        "TF / INVOICE": "TF (INVOICE)",
        "TF/INVOICE": "TF (INVOICE)",
        "TRANSFER / INVOICE": "TF (INVOICE)",
        "TF / RESI": "TF (RESI)",
        "TF/RESI": "TF (RESI)",
    }
    normalized = aliases.get(raw, raw)
    if normalized:
        return normalized
    return _upper(default) if default is not None else ""

def _audit_actor_values():
    """Ambil snapshot user aktif untuk penulisan record lokal.

    Identitas ini harus menempel pada record saat dibuat, sehingga tetap benar
    ketika antrean offline baru dikirim setelah user berganti akun.
    """
    user_id = str(CURRENT_SESSION.get("id_user") or "").strip() or None
    username = str(CURRENT_SESSION.get("username") or "").strip().upper() or None
    name = str(CURRENT_SESSION.get("nama_lengkap") or "").strip() or username
    return user_id, username, name

def _rollback(conn):
    if conn:
        conn.rollback()

def _close(conn):
    if conn:
        conn.close()

def _kode_cabang_aktif(kode_cabang=None):
    """Ambil cabang pada scope sesi; tidak menebak PUSAT atau cabang lain."""
    kode = _upper(kode_cabang or CURRENT_SESSION.get("kode_cabang"))
    if not kode:
        return ""

    daftar_akses = CURRENT_SESSION.get("allowed_branches") or []
    kode_diizinkan = {
        _upper(item.get("kode_cabang"))
        for item in daftar_akses
        if isinstance(item, dict) and _upper(item.get("kode_cabang"))
    }
    if kode_diizinkan:
        return kode if kode in kode_diizinkan else ""

    # Mode sesi yang belum membawa daftar akses hanya boleh memakai cabang
    # yang benar-benar ditetapkan sebagai cabang aktif, bukan kode lain dari caller.
    cabang_aktif_sesi = _upper(CURRENT_SESSION.get("kode_cabang"))
    return kode if cabang_aktif_sesi and kode == cabang_aktif_sesi else ""


def _pastikan_boleh_tulis_cabang(kode_cabang=None):
    """Blok mutation bila cabang tidak valid atau sesi hanya memiliki akses baca."""
    kode = _kode_cabang_aktif(kode_cabang)
    if not kode:
        raise PermissionError(
            "Kode cabang aktif tidak tersedia. Silakan pilih cabang yang valid atau login ulang."
        )
    if not cabang_boleh_tulis(kode):
        raise PermissionError(
            f"Cabang {kode} sedang dalam mode VIEW ONLY. Data cabang ini tidak dapat diubah oleh akun ini."
        )
    return kode


def boleh_kelola_master_kapal():
    """True hanya untuk akun dengan home branch kantor pusat Surabaya (SBY)."""
    home_branch = _upper(CURRENT_SESSION.get("home_kode_cabang"))
    return home_branch in CENTRAL_FULL_ACCESS_HOME_BRANCHES


def _pastikan_boleh_kelola_master_kapal():
    """Lindungi mutasi master kapal pada lapisan database, bukan hanya UI."""
    if not boleh_kelola_master_kapal():
        raise PermissionError(
            "Master Kapal hanya dapat dikelola oleh Admin Pusat Surabaya."
        )



def boleh_kelola_penagihan():
    """True hanya untuk akun non-developer dengan home branch kantor pusat Surabaya."""
    if bool(CURRENT_SESSION.get("is_developer")):
        return False
    home_branch = _upper(CURRENT_SESSION.get("home_kode_cabang"))
    return home_branch in CENTRAL_FULL_ACCESS_HOME_BRANCHES


def _pastikan_boleh_kelola_penagihan():
    """Pastikan penagihan dan Invoice hanya dapat dikelola dari home branch SBY."""
    if not boleh_kelola_penagihan():
        raise PermissionError(
            "Penagihan dan pembuatan Invoice hanya dapat dilakukan oleh Admin Pusat Surabaya."
        )


def simpan_detail_penagihan_manifest(no_resi, kode_cabang, field, value):
    """Simpan override detail Manifest Penagihan melalui service yang terproteksi."""
    field = str(field or "").strip()
    if field not in {"kg_m3_manual"}:
        raise ValueError("Kolom rekap penagihan tidak dikenal.")

    nomor = _upper(no_resi)
    cabang = _kode_cabang_aktif(kode_cabang)
    if not nomor or not cabang:
        raise ValueError("Nomor Resi atau kode cabang tidak valid.")

    _pastikan_boleh_kelola_penagihan()
    _pastikan_boleh_tulis_cabang(cabang)

    with _db_transaction(immediate=True) as (_, cursor):
        cursor.execute(
            f"""
            INSERT INTO manifest_penagihan_detail (
                kode_cabang, no_resi, {field}, updated_at
            ) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(kode_cabang, no_resi) DO UPDATE SET
                {field} = excluded.{field}, updated_at = CURRENT_TIMESTAMP
            """,
            (cabang, nomor, value),
        )
    return True

def _fetchall(query, params=(), *, db_name=None):
    """Eksekusi query baca dan selalu tutup koneksi setelah fetchall."""
    conn = get_db_connection(db_name)
    try:
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()

def _fetchone(query, params=(), *, db_name=None):
    """Eksekusi query baca dan selalu tutup koneksi setelah fetchone."""
    conn = get_db_connection(db_name)
    try:
        return conn.execute(query, params).fetchone()
    finally:
        conn.close()

def get_setting(key):
    """
    Mengambil satu pengaturan dari database.
    Jika belum tersedia, gunakan DATA_CLIENT dari config.py.
    """
    try:
        row = _fetchone(
            "SELECT nilai FROM pengaturan_sistem WHERE kunci = ?",
            (str(key),),
        )
        if row is not None:
            return row[0]
    except sqlite3.Error as exc:
        logger.warning("[Setting] Gagal membaca %s: %s", key, exc)
    return DATA_CLIENT.get(key, "")

def ambil_persen_ppn_resi():
    """Ambil persentase PPN Resi untuk kalkulasi/preview cetak.

    Nilai setting diperlakukan sebagai persen (contoh: ``1,1`` berarti 1,1%).
    Beberapa nama key lama tetap dibaca agar konfigurasi existing kompatibel.
    Bila setting tidak tersedia/tidak valid, gunakan default operasional 1,1%.
    """
    from decimal import Decimal, InvalidOperation

    for key in ("persen_ppn_resi", "ppn_persen", "persen_ppn"):
        raw = get_setting(key)
        if raw in (None, ""):
            continue

        teks = str(raw).strip().replace("%", "").replace(",", ".")
        try:
            nilai = Decimal(teks)
        except (InvalidOperation, ValueError, TypeError):
            continue

        if nilai.is_finite() and Decimal("0") <= nilai <= Decimal("100"):
            return nilai

    return Decimal("1.1")


def sesuaikan_nomor_resi_dengan_pajak(no_resi, jenis_pajak):
    """Sesuaikan hanya suffix pajak tanpa membuat ulang prefix/counter resi.

    Dipakai saat Edit Resi agar perubahan NONPAJAK <-> PAJAK tetap menjaga
    nomor dasar yang sama. Suffix mengikuti pengaturan white-label
    ``kode_akhiran_pajak`` (fallback ``-P``).
    """
    nomor = str(no_resi or "").strip().upper()
    if not nomor:
        return ""

    suffix = str(get_setting("kode_akhiran_pajak") or "-P").strip().upper()
    if not suffix:
        return nomor

    is_pajak = str(jenis_pajak or "NONPAJAK").strip().upper().startswith("PAJAK")
    punya_suffix = nomor.endswith(suffix)

    if is_pajak:
        return nomor if punya_suffix else f"{nomor}{suffix}"

    if punya_suffix:
        nomor_dasar = nomor[:-len(suffix)].rstrip()
        return nomor_dasar or nomor
    return nomor

def _nomor_dasar_resi_pajak(no_resi):
    """Normalisasi identitas bisnis Resi dengan mengabaikan suffix pajak."""
    nomor = str(no_resi or "").strip().upper()
    suffix = str(get_setting("kode_akhiran_pajak") or "-P").strip().upper()
    if suffix and nomor.endswith(suffix):
        nomor = nomor[:-len(suffix)].rstrip()
    return nomor


def _cari_varian_resi_lokal_cursor(cursor, no_resi, kode_cabang):
    """Cari row aktif lokal yang hanya berbeda pada suffix pajak/nonpajak."""
    nomor = str(no_resi or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    basis = _nomor_dasar_resi_pajak(nomor)
    if not basis:
        return []
    suffix = str(get_setting("kode_akhiran_pajak") or "-P").strip().upper()
    variants = sorted({basis, f"{basis}{suffix}"})
    placeholders = ", ".join("?" for _ in variants)
    rows = cursor.execute(
        f"""
        SELECT no_resi FROM data_resi
        WHERE kode_cabang = ?
          AND UPPER(TRIM(COALESCE(no_resi, ''))) IN ({placeholders})
        """,
        (cabang, *variants),
    ).fetchall()
    return [
        str(row[0] or "").strip().upper()
        for row in rows
        if str(row[0] or "").strip().upper() != nomor
    ]

def _sinkronkan_metadata_invoice_resi_cursor(
    cursor, no_resi_lama, no_resi_baru, kode_cabang
):
    """Perbarui referensi source_resi Invoice setelah suffix Resi berubah.

    Detail Invoice sengaja tetap menjadi snapshot historis. Metadata sumber
    harus menunjuk ke nomor aktif agar Invoice lama masih dapat dibuka dan
    validasi revision berikutnya tidak menganggap Resi menghilang.
    """
    lama = str(no_resi_lama or "").strip().upper()
    baru = str(no_resi_baru or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    if not lama or not baru or lama == baru:
        return 0

    try:
        rows = cursor.execute(
            """
            SELECT DISTINCT h.no_invoice, h.metadata_json
            FROM invoice_header AS h
            INNER JOIN invoice_resi AS ir ON ir.no_invoice = h.no_invoice
            WHERE UPPER(ir.no_resi) = UPPER(?)
              AND (ir.kode_cabang IS NULL OR UPPER(ir.kode_cabang) = ?)
            """,
            (lama, cabang),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table: invoice_resi" not in str(exc).lower():
            raise
        return 0

    diperbarui = 0
    for no_invoice, metadata_json in rows:
        try:
            metadata = json.loads(metadata_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning(
                "[Invoice] Metadata %s tidak valid; referensi Resi tidak diubah.",
                no_invoice,
            )
            continue
        if not isinstance(metadata, dict):
            continue

        sumber = metadata.get("source_resi")
        if not isinstance(sumber, list):
            continue

        berubah = False
        for item in sumber:
            if not isinstance(item, dict):
                continue
            nomor_key = next(
                (
                    key for key in ("no_resi", "resi", "nomor_resi")
                    if str(item.get(key) or "").strip()
                ),
                None,
            )
            if not nomor_key or str(item[nomor_key]).strip().upper() != lama:
                continue
            item[nomor_key] = baru
            if "kode_cabang" in item and not item.get("kode_cabang"):
                item["kode_cabang"] = cabang
            berubah = True

        if not berubah:
            continue
        cursor.execute(
            """
            UPDATE invoice_header
            SET metadata_json = ?, updated_at = CURRENT_TIMESTAMP
            WHERE no_invoice = ?
            """,
            (json.dumps(metadata, ensure_ascii=False), no_invoice),
        )
        diperbarui += cursor.rowcount
    return diperbarui


def _rename_resi_aman(cursor, no_resi_lama, no_resi_baru, kode_cabang):
    """Ganti primary key resi sambil menjaga seluruh FK internal tetap valid.

    Strategi copy -> pindah child -> hapus parent lama dipertahankan agar
    identitas Resi dan seluruh relasi transaksional dapat dipindahkan secara
    eksplisit dalam satu transaksi tanpa bergantung pada cascade legacy.
    """
    lama = str(no_resi_lama or "").strip().upper()
    baru = str(no_resi_baru or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    if not lama or not baru or lama == baru:
        return lama or baru

    if cursor.execute(
        "SELECT 1 FROM data_resi WHERE no_resi = ? LIMIT 1",
        (baru,),
    ).fetchone():
        raise KesalahanTransaksiResi(
            KODE_RESI_DUPLIKAT,
            f"Nomor resi {baru} sudah ada di database.",
        )

    # Histori lokal memakai rowid sebagai urutan stabil saat tanggal masuk sama.
    # Simpan rowid asli karena strategi copy/pindah-child/hapus-parent akan
    # menghasilkan rowid baru dan membuat Resi yang diedit tampak sebagai entri
    # paling akhir, padahal created_at dan urutan bisnisnya tidak berubah.
    rowid_lama_row = cursor.execute(
        "SELECT rowid FROM data_resi WHERE no_resi = ? AND kode_cabang = ? LIMIT 1",
        (lama, cabang),
    ).fetchone()
    if rowid_lama_row is None:
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Resi lama {lama} tidak ditemukan untuk mempertahankan urutan histori."
        )
    rowid_histori_asli = int(rowid_lama_row[0])

    columns = [
        str(row[1])
        for row in cursor.execute("PRAGMA table_info(data_resi)").fetchall()
    ]
    if "no_resi" not in columns:
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR, "Schema data_resi tidak memiliki kolom no_resi."
        )

    quoted_columns = ", ".join(f'"{column}"' for column in columns)
    # `sync_id` adalah identitas lintas perangkat yang stabil. Menghasilkan UUID
    # baru setiap kali suffix pajak berubah membuat Supabase menganggapnya sebagai
    # Resi baru dan meninggalkan row lama aktif. Salin identitas yang sama ke row
    # sementara; setelah row lama dihapus, satu-satunya row lokal tetap memakai
    # sync_id kanonis. Trigger INSERT/DELETE internal dihapus dari outbox di bawah,
    # sedangkan UPDATE final setelah fungsi ini akan dikirim sebagai satu perubahan.
    outbox_row = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_outbox' LIMIT 1"
    ).fetchone()
    outbox_start_id = None
    if outbox_row:
        outbox_start_id = int(
            cursor.execute("SELECT COALESCE(MAX(id), 0) FROM sync_outbox").fetchone()[0]
            or 0
        )

    select_parts = []
    for column in columns:
        if column == "no_resi":
            select_parts.append("?")
        elif column == "sync_id":
            select_parts.append('COALESCE(NULLIF("sync_id", \'\'), ?)')
        else:
            select_parts.append(f'"{column}"')
    cursor.execute(
        f"""
        INSERT INTO data_resi ({quoted_columns})
        SELECT {', '.join(select_parts)}
        FROM data_resi
        WHERE no_resi = ? AND kode_cabang = ?
        """,
        (baru, str(uuid.uuid4()), lama, cabang),
    )
    if cursor.rowcount != 1:
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Resi {lama} gagal disalin ke nomor baru {baru}."
        )

    # Parent baru sudah ada, sehingga child aman dipindahkan tanpa mematikan FK.
    cursor.execute(
        "UPDATE data_resi_detail SET no_resi = ?, updated_at = CURRENT_TIMESTAMP WHERE no_resi = ?",
        (baru, lama),
    )

    # Metadata Invoice masih menunjuk nomor lama pada titik ini; perbarui
    # sebelum relasi invoice_resi dipindahkan ke nomor baru.
    _sinkronkan_metadata_invoice_resi_cursor(
        cursor, lama, baru, cabang
    )

    # invoice_detail tetap menjadi snapshot historis. invoice_resi adalah relasi
    # operasional ke nomor Resi aktif, sehingga ikut bergerak saat nomor berubah.
    try:
        cursor.execute(
            """
            DELETE FROM invoice_resi
            WHERE UPPER(no_resi) = UPPER(?)
              AND no_invoice IN (
                  SELECT no_invoice
                  FROM invoice_resi
                  WHERE UPPER(no_resi) = UPPER(?)
              )
            """,
            (lama, baru),
        )
        cursor.execute(
            """
            UPDATE invoice_resi
            SET no_resi = ?, kode_cabang = ?
            WHERE UPPER(no_resi) = UPPER(?)
            """,
            (baru, cabang, lama),
        )
    except sqlite3.OperationalError as exc:
        # Kompatibilitas hanya untuk database legacy yang memang belum
        # memiliki tabel relasi. Error SQL lain harus membatalkan transaksi.
        if "no such table: invoice_resi" not in str(exc).lower():
            raise

    cursor.execute(
        "DELETE FROM data_resi WHERE no_resi = ? AND kode_cabang = ?",
        (lama, cabang),
    )
    if cursor.rowcount != 1:
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Resi lama {lama} gagal diselesaikan saat perubahan nomor."
        )

    # Slot rowid lama sudah bebas setelah parent lama dihapus. Kembalikan rowid
    # tersebut ke parent baru agar histori Resi tetap pada posisi semula. Ini
    # hanya housekeeping SQLite; identitas sinkronisasi tetap memakai sync_id.
    cursor.execute(
        "UPDATE data_resi SET rowid = ? WHERE no_resi = ? AND kode_cabang = ?",
        (rowid_histori_asli, baru, cabang),
    )
    if cursor.rowcount != 1:
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR,
            f"Urutan histori Resi {baru} gagal dipertahankan saat perubahan nomor.",
        )

    # Penyalinan parent di atas hanya strategi teknis untuk menjaga foreign key
    # SQLite. Secara bisnis ini BUKAN INSERT Resi baru dan BUKAN DELETE Resi lama.
    # Hapus hanya event parent yang baru dibuat oleh strategi copy/delete ini;
    # jangan menyentuh outbox lama atau event anak (detail/Buku Gudang). Setelah
    # fungsi kembali, UPDATE final di _update_transaksi_resi_cursor akan membuat
    # satu event UPDATE dengan no_resi dan sync_id kanonis.
    if outbox_start_id is not None:
        cursor.execute(
            """
            DELETE FROM sync_outbox
            WHERE id > ?
              AND table_name = 'data_resi'
              AND record_key IN (?, ?)
            """,
            (outbox_start_id, lama, baru),
        )

    return baru

# ==============================================================================
# 03. RESI — FORM INPUT, HISTORI, DETAIL, AUDIT & TRANSAKSI
# ==============================================================================

def cari_histori_resi(keyword, kode_cabang):
    """Pencarian live histori resi pada cabang aktif."""

    keyword = str(keyword or "").strip().lower()
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not kode_cabang:
        return []
    pattern = f"%{keyword}%"
    try:
        return _fetchall(
            """
            SELECT no_resi, penerima
            FROM data_resi
            WHERE kode_cabang = ?
              AND COALESCE(TRIM(deleted_at), '') = ''
              AND (
                  LOWER(COALESCE(no_resi, '')) LIKE ?
                  OR LOWER(COALESCE(pengirim, '')) LIKE ?
                  OR LOWER(COALESCE(penerima, '')) LIKE ?
              )
            ORDER BY rowid DESC
            LIMIT 50
            """,
            (kode_cabang, pattern, pattern, pattern),
        )
    except sqlite3.Error as exc:
        logger.error("[Resi] Gagal mencari histori: %s", exc)
        return []

def _normalisasi_preview_draft_resi_cursor(cursor, kode_cabang):
    """Beri label preview berurutan dan unik untuk draft lokal pada PC ini.

    Preview tidak menaikkan counter resmi. Urutan dihitung dari high-water
    lokal terakhir ditambah jumlah draft PENDING dalam seri yang sama.
    Label hanya untuk Histori Resi dan akan diganti nomor resmi saat promosi.
    """
    cabang = str(kode_cabang or "").strip().upper()
    if not cabang:
        return 0

    rows = cursor.execute(
        """
        SELECT draft_id, wilayah, suffix
        FROM resi_offline_drafts
        WHERE kode_cabang=? AND status='PENDING'
        ORDER BY created_at ASC, rowid ASC
        """,
        (cabang,),
    ).fetchall()
    if not rows:
        return 0

    groups = {}
    for draft_id, wilayah, suffix in rows:
        try:
            branch, series, default_start, default_padding = numbering_service.resolve_series(
                cursor, "RESI", cabang, str(wilayah or "")
            )
        except Exception:
            logger.exception(
                "[Resi Offline] Gagal menentukan seri preview draft %s.", draft_id
            )
            continue
        groups.setdefault((branch, series), []).append(
            (str(draft_id), str(suffix or "").strip().upper(),
             int(default_start or 0), int(default_padding or 5))
        )

    changed = 0
    for (branch, series), drafts in groups.items():
        counter = cursor.execute(
            """
            SELECT starting_count, current_count, padding
            FROM numbering_counters
            WHERE kode_cabang=? AND document_type='RESI' AND series_code=?
              AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
            LIMIT 1
            """,
            (branch, series),
        ).fetchone()
        if counter:
            starting_count, current_count, padding = counter
        else:
            starting_count, current_count, padding = (
                drafts[0][2], 0, drafts[0][3]
            )
        base_sequence = max(
            int(starting_count or 0), int(current_count or 0) + 1
        )
        padding = max(1, int(padding or drafts[0][3] or 5))

        for offset, (draft_id, suffix, _default_start, _default_padding) in enumerate(drafts):
            nomor_preview = numbering_service._format_number(
                "RESI", series, base_sequence + offset, padding, None, suffix
            )
            current = cursor.execute(
                "SELECT preview_no_resi FROM resi_offline_drafts WHERE draft_id=? LIMIT 1",
                (draft_id,),
            ).fetchone()
            if current and str(current[0] or "").strip().upper() == nomor_preview:
                continue
            cursor.execute(
                "UPDATE resi_offline_drafts SET preview_no_resi=?, updated_at=CURRENT_TIMESTAMP WHERE draft_id=?",
                (nomor_preview, draft_id),
            )
            changed += int(cursor.rowcount or 0)
    return changed


def _normalisasi_preview_draft_resi(kode_cabang):
    """Normalisasi label draft saat Histori dibaca; tidak mengubah counter resmi."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        changed = _normalisasi_preview_draft_resi_cursor(cursor, kode_cabang)
        if changed:
            conn.commit()
        else:
            conn.rollback()
        return changed
    except Exception:
        _rollback(conn)
        logger.exception("[Resi Offline] Gagal menormalisasi nomor preview draft.")
        return 0
    finally:
        _close(conn)


def _hitung_draft_resi_pending_cursor(cursor, kode_cabang, wilayah=""):
    """Hitung draft pending pada seri Resi yang sama untuk offset preview UI."""
    cabang_target, seri_target, _start, _padding = numbering_service.resolve_series(
        cursor, "RESI", kode_cabang, wilayah
    )
    rows = cursor.execute(
        "SELECT wilayah FROM resi_offline_drafts WHERE kode_cabang=? AND status='PENDING'",
        (str(kode_cabang or "").strip().upper(),),
    ).fetchall()
    jumlah = 0
    for (wilayah_draft,) in rows:
        try:
            cabang_draft, seri_draft, _s, _p = numbering_service.resolve_series(
                cursor, "RESI", kode_cabang, str(wilayah_draft or "")
            )
            if (cabang_draft, seri_draft) == (cabang_target, seri_target):
                jumlah += 1
        except Exception:
            continue
    return jumlah


def _preview_nomor_resi_lokal(kode_cabang, wilayah="", suffix=""):
    """Baca nomor Resi perkiraan dari counter lokal tanpa alokasi/reservasi.

    Digunakan hanya untuk menampilkan draft lama yang dibuat sebelum kolom
    preview_no_resi tersedia. Nomor ini bukan nomor resmi dan tidak menaikkan
    current_count.
    """
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        branch, series, default_start, default_padding = numbering_service.resolve_series(
            cursor, "RESI", kode_cabang, wilayah
        )
        row = cursor.execute(
            """SELECT starting_count, current_count, padding
               FROM numbering_counters
               WHERE kode_cabang=? AND document_type='RESI' AND series_code=?
                 AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
               LIMIT 1""",
            (branch, series),
        ).fetchone()
        if row:
            starting_count, current_count, padding = row
        else:
            starting_count, current_count, padding = (
                default_start, 0, default_padding
            )
        sequence = max(int(starting_count or 0), int(current_count or 0) + 1)
        return numbering_service._format_number(
            "RESI", series, sequence, max(1, int(padding or default_padding)),
            None, suffix,
        )
    except Exception:
        logger.exception(
            "[Resi Offline] Gagal menghitung label preview lokal untuk histori."
        )
        return ""
    finally:
        _close(conn)

def _lengkapi_preview_histori_draft(rows):
    """Tambahkan preview lokal untuk draft lama yang belum menyimpan preview.

    Bentuk hasil untuk renderer tetap (nomor tampil, penerima, tanggal, item_key).
    """
    hasil = []
    cache = {}
    for raw in rows or []:
        row = tuple(raw or ())
        if len(row) < 4:
            continue
        preview = str(row[0] or "").strip().upper()
        if not preview:
            key = (
                str(row[4] or "").strip().upper() if len(row) > 4 else "",
                str(row[5] or "").strip().upper() if len(row) > 5 else "",
                str(row[6] or "").strip().upper() if len(row) > 6 else "",
            )
            if key not in cache:
                cache[key] = _preview_nomor_resi_lokal(*key) if key[0] else ""
            preview = cache[key]
        hasil.append((preview, str(row[1] or ""), str(row[2] or ""), str(row[3] or "")))
    return hasil


def ambil_histori_resi_by_tanggal(tgl_pilih, kode_cabang):
    """Memuat Resi resmi dan draft offline yang menunggu nomor untuk tanggal pilihan."""
    try:
        _normalisasi_preview_draft_resi(kode_cabang)
        resmi = _fetchall(
            "SELECT no_resi, penerima, tanggal_masuk FROM data_resi "
            "WHERE tanggal_masuk = ? AND kode_cabang = ? "
            "AND COALESCE(TRIM(deleted_at), '') = '' ORDER BY rowid ASC",
            (tgl_pilih, kode_cabang),
        )
        draft = _fetchall(
            """SELECT COALESCE(NULLIF(preview_no_resi, ''), ''),
                      COALESCE(penerima, ''),
                      tanggal_masuk,
                      'DRAFT-OFFLINE-' || draft_id AS item_key,
                      kode_cabang, wilayah, suffix
               FROM resi_offline_drafts
               WHERE tanggal_masuk=? AND kode_cabang=? AND status='PENDING'
               ORDER BY created_at ASC""",
            (tgl_pilih, kode_cabang),
        )
        resmi = [tuple(row) + ("",) for row in (resmi or [])]
        return list(resmi or []) + _lengkapi_preview_histori_draft(draft)
    except sqlite3.Error as exc:
        logger.error("[Resi] Gagal mengambil histori tanggal/draft offline: %s", exc)
        return []

def ambil_histori_resi_by_rentang(
    tanggal_awal, tanggal_akhir, keyword="", kode_cabang=None
):
    """Ambil histori Resi dalam satu rentang tanggal, opsional berdasarkan keyword.

    Filter periode dan pencarian dikerjakan langsung di SQLite agar caller tidak
    perlu mengambil data di luar rentang lalu memfilternya di Python. Tanggal
    disertakan pada hasil untuk kebutuhan grouping bulan di panel histori.
    """

    tanggal_awal = str(tanggal_awal or "").strip()
    tanggal_akhir = str(tanggal_akhir or "").strip()
    cabang = _kode_cabang_aktif(kode_cabang)
    keyword = str(keyword or "").strip().casefold()

    if not tanggal_awal or not tanggal_akhir or tanggal_awal > tanggal_akhir:
        return []

    _normalisasi_preview_draft_resi(cabang)
    query = [
        "SELECT no_resi, penerima, tanggal_masuk, '' AS item_key",
        "FROM data_resi",
        "WHERE kode_cabang = ?",
        "  AND COALESCE(TRIM(deleted_at), '') = ''",
        "  AND tanggal_masuk BETWEEN ? AND ?",
    ]
    params = [cabang, tanggal_awal, tanggal_akhir]

    if keyword:
        pola = f"%{keyword}%"
        query.append(
            "  AND (LOWER(COALESCE(no_resi, '')) LIKE ? "
            "OR LOWER(COALESCE(pengirim, '')) LIKE ? "
            "OR LOWER(COALESCE(penerima, '')) LIKE ?)"
        )
        params.extend((pola, pola, pola))

    query.append("ORDER BY tanggal_masuk ASC, rowid ASC")

    try:
        hasil = _fetchall("\n".join(query), tuple(params))
        draft_query = [
            "SELECT COALESCE(NULLIF(preview_no_resi, ''), '') AS no_resi,",
            "       COALESCE(penerima, '') AS penerima,",
            "       tanggal_masuk,",
            "       'DRAFT-OFFLINE-' || draft_id AS item_key,",
            "       kode_cabang, wilayah, suffix",
            "FROM resi_offline_drafts",
            "WHERE kode_cabang = ? AND status = 'PENDING'",
            "  AND tanggal_masuk BETWEEN ? AND ?",
        ]
        draft_params = [cabang, tanggal_awal, tanggal_akhir]
        draft_rows = _fetchall("\n".join(draft_query), tuple(draft_params))
        # Draft lama yang belum punya preview tersimpan memakai pembacaan lokal
        # read-only. Hasil renderer tetap empat kolom seperti Resi resmi.
        draft_rows = _lengkapi_preview_histori_draft(draft_rows)
        if keyword:
            draft_rows = [
                row for row in draft_rows
                if keyword in str(row[0] or "").casefold()
                or keyword in str(row[1] or "").casefold()
                or keyword in str(row[3] or "").casefold()
            ]
        hasil.extend(draft_rows)
        hasil.sort(key=lambda row: (str(row[2] or ""), str(row[0] or "")))
        return hasil
    except sqlite3.Error as exc:
        logger.error("[Resi] Gagal mengambil histori rentang/draft offline: %s", exc)
        return []

def ambil_identitas_pembuat_resi(no_resi):
    """Ambil snapshot identitas pembuat/perubahan Resi."""
    try:
        row = _fetchone(
            """
            SELECT created_by_user_id, created_by_username, created_by_name,
                   updated_by_user_id, updated_by_username, updated_by_name
            FROM data_resi
            WHERE no_resi = ?
            LIMIT 1
            """,
            (str(no_resi or "").strip().upper(),),
        )
        if not row:
            return {}
        return {
            "created_by_user_id": row[0],
            "created_by_username": row[1],
            "created_by_name": row[2],
            "updated_by_user_id": row[3],
            "updated_by_username": row[4],
            "updated_by_name": row[5],
        }
    except sqlite3.Error:
        logger.exception("[Resi] Gagal membaca identitas pembuat %s", no_resi)
        return {}

def ambil_detail_resi(no_resi):
    """Mengambil data lengkap satu resi untuk keperluan Cetak / Preview Nota.

    Detail barang dibaca dari data_resi_detail. Nilai ringkasan yang masih
    dibutuhkan UI lama dihitung oleh view v_data_resi, bukan disimpan di header.
    """

    conn = None
    try:
        conn = get_db_connection()
        row = conn.execute(
            """
            SELECT tanggal_masuk,
                   pengirim,
                   hp_pengirim,
                   alamat_pengirim,
                   penerima,
                   hp_penerima,
                   alamat_penerima,
                   kota_tujuan,
                   nama_barang,
                   berat,
                   koli,
                   cbm,
                   total_ongkir,
                   pembayaran,
                   rincian_json,
                   ongkir_per_kg,
                   ongkir_per_cbm,
                   kota_asal,
                   jenis_pajak,
                   subtotal_ongkir,
                   revision,
                   created_by_user_id,
                   created_by_username,
                   created_by_name,
                   updated_by_user_id,
                   updated_by_username,
                   updated_by_name
            FROM v_data_resi
            WHERE no_resi = ?
            """,
            (no_resi,),
        ).fetchone()
        if row is None:
            return None

        rincian = _ambil_rincian_resi_cursor(conn.cursor(), no_resi)
        if rincian:
            hasil = list(row)
            hasil[14] = json.dumps(rincian, ensure_ascii=False)
            return tuple(hasil)
        return row
    finally:
        _close(conn)

def _autocomplete_db_fingerprint(cursor, kode_cabang):
    """Fingerprint ringan untuk mendeteksi master yang berubah di SQLite.

    Sync worker menulis langsung ke SQLite, sehingga cache Python tidak menerima
    callback. Kombinasi jumlah + MAX(updated_at) + MAX(sync_id) cukup murah dan
    menangkap insert/update/delete/sync ulang tanpa menghapus cache setiap query.
    """
    row = cursor.execute(
        """
        SELECT
            (
                SELECT COUNT(*)
                FROM master_pengirim
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ) AS pengirim_count,
            COALESCE((
                SELECT MAX(updated_at)
                FROM master_pengirim
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ), '') AS pengirim_updated,
            COALESCE((
                SELECT MAX(sync_id)
                FROM master_pengirim
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ), '') AS pengirim_sync,
            (
                SELECT COUNT(*)
                FROM master_penerima
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ) AS penerima_count,
            COALESCE((
                SELECT MAX(updated_at)
                FROM master_penerima
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ), '') AS penerima_updated,
            COALESCE((
                SELECT MAX(sync_id)
                FROM master_penerima
                WHERE kode_cabang = ?
                  AND TRIM(COALESCE(nama, '')) <> ''
            ), '') AS penerima_sync
        """,
        (kode_cabang,) * 6,
    ).fetchone()
    return tuple(row or ())


def clear_autocomplete_cache(kode_cabang=None):
    """Invalidate cache autocomplete global atau hanya satu cabang."""
    if kode_cabang is None:
        _AUTOCOMPLETE_CACHE.clear()
        return
    _AUTOCOMPLETE_CACHE.pop(
        str(kode_cabang or '').strip().upper(),
        None,
    )


def ambil_data_autocomplete(kode_cabang):
    """Menyediakan daftar Pengirim/Penerima yang selalu konsisten dengan SQLite lokal."""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not kode_cabang:
        return [], []

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        fingerprint = _autocomplete_db_fingerprint(cursor, kode_cabang)
        cache_key = kode_cabang
        sekarang = time.monotonic()
        cached = _AUTOCOMPLETE_CACHE.get(cache_key)
        if cached:
            cache_time, cache_fingerprint, cache_data = cached
            if (
                sekarang - cache_time < _AUTOCOMPLETE_CACHE_TTL
                and cache_fingerprint == fingerprint
            ):
                return cache_data

        pengirim, penerima = [], []
        load_ok = True

        try:
            cursor.execute("""
                SELECT DISTINCT TRIM(nama)
                FROM master_pengirim
                WHERE TRIM(COALESCE(nama, '')) != ''
                  AND kode_cabang = ?
                ORDER BY TRIM(nama) COLLATE NOCASE ASC
            """, (kode_cabang,))
            pengirim = [str(r[0]).strip().upper() for r in cursor.fetchall() if r[0]]
        except sqlite3.OperationalError as e:
            load_ok = False
            logger.warning("[Autocomplete Service] Gagal memuat pengirim: %s", e)

        try:
            cursor.execute("""
                SELECT DISTINCT TRIM(nama)
                FROM master_penerima
                WHERE TRIM(COALESCE(nama, '')) != ''
                  AND kode_cabang = ?
                ORDER BY TRIM(nama) COLLATE NOCASE ASC
            """, (kode_cabang,))
            penerima = [str(r[0]).strip().upper() for r in cursor.fetchall() if r[0]]
        except sqlite3.OperationalError as e:
            load_ok = False
            logger.warning("[Autocomplete Service] Gagal memuat penerima: %s", e)

        hasil = (pengirim, penerima)
        if load_ok:
            _AUTOCOMPLETE_CACHE[cache_key] = (
                time.monotonic(),
                fingerprint,
                hasil,
            )
        return hasil

    except Exception as e:
        logger.exception("[Autocomplete Service] Critical Error")
        return [], []
    finally:
        _close(conn)

def ambil_detail_pengirim(name_clean, kode_cabang):
    """Autofill detail profil pengirim saat nama dipilih di form resi"""
    return _fetchone(
        """
        SELECT no_hp, alamat, kota
        FROM master_pengirim
        WHERE TRIM(UPPER(nama)) = TRIM(UPPER(?))
          AND kode_cabang = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (name_clean, kode_cabang),
    )

def ambil_detail_penerima(nama_penerima, kode_cabang):
    """Autofill detail profil penerima saat nama dipilih di form resi"""
    return _fetchone(
        """
        SELECT no_hp, alamat, kota, provinsi
        FROM master_penerima
        WHERE TRIM(UPPER(nama)) = TRIM(UPPER(?))
          AND kode_cabang = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (nama_penerima, kode_cabang),
    )

def _ambil_sekuens_resi_cursor(cursor, kode_cabang, pref):
    """Hitung sequence Resi memakai cursor aktif agar dapat dipakai secara atomic."""
    base_number = 0
    cursor.execute(
        "SELECT start_seq_json FROM data_cabang WHERE kode_cabang = ?",
        (kode_cabang,),
    )
    row = cursor.fetchone()
    if row and row[0]:
        try:
            seq_dict = json.loads(row[0])
            base_number = seq_dict.get(pref, seq_dict.get("DEFAULT", 0))
        except Exception:
            pass

    cursor.execute(
        "SELECT no_resi FROM data_resi WHERE no_resi LIKE ? AND kode_cabang = ?",
        (f"{pref}%", kode_cabang),
    )
    rows = cursor.fetchall()

    max_num = 0
    for r in rows:
        no_resi_db = str(r[0] or "").strip()
        if no_resi_db.upper().startswith(str(pref).upper()):
            bagian_counter = no_resi_db[len(str(pref)):]
        else:
            bagian_counter = no_resi_db

        m = re.findall(r'\d+', bagian_counter)
        if m:
            try:
                max_num = max(max_num, int(m[-1]))
            except ValueError:
                pass

    return base_number, max_num


def ambil_sekuens_resi(kode_cabang, pref):
    """Menghitung nomor urut/counter resi otomatis berdasarkan cabang dan tipe transaksi."""

    conn = None
    try:
        conn = get_db_connection()
        return _ambil_sekuens_resi_cursor(conn.cursor(), kode_cabang, pref)
    finally:
        _close(conn)


def dapatkan_preview_nomor_resi(kode_cabang, wilayah="", suffix=""):
    """Kembalikan preview berikutnya setelah antrean draft lokal yang pending.

    Preview memakai counter server saat online atau high-water lokal saat offline,
    lalu melewati jumlah draft lokal pada seri yang sama agar beberapa draft di
    satu PC tidak menampilkan nomor perkiraan identik. Nilai ini bukan reservasi.
    """
    preview = numbering_service.peek_next_number(
        "RESI",
        kode_cabang,
        wilayah=wilayah,
        suffix=suffix,
        allow_offline_preview=True,
    )
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        pending_count = _hitung_draft_resi_pending_cursor(
            cursor, kode_cabang, wilayah
        )
        sequence = int(preview.sequence) + int(pending_count)
        nomor = numbering_service._format_number(
            "RESI", preview.series_code, sequence, preview.padding, None, suffix
        )
        return str(nomor or "").strip().upper()
    except Exception:
        logger.exception(
            "[Resi] Gagal menambahkan offset draft lokal pada preview nomor."
        )
        return str(preview.nomor or "").strip().upper()
    finally:
        _close(conn)


def _nomor_resi_atomic_cursor(cursor, data, kode_cabang, fallback_no_resi):
    """Alokasikan nomor RESI fixed di dalam transaction penyimpanan."""
    cfg = data.get("_atomic_resi")
    if not isinstance(cfg, dict):
        return fallback_no_resi
    wilayah = str(cfg.get("wilayah") or data.get("provinsi_tujuan") or "").strip().upper()
    suffix = str(cfg.get("suffix") or "").strip().upper()
    try:
        result = numbering_service.allocate_number_cursor(
            cursor, "RESI", kode_cabang,
            wilayah=wilayah, tanggal=data.get("tanggal_masuk"), suffix=suffix,
        )
        nomor = str(getattr(result, "nomor", "") or "").strip().upper()
        if not nomor:
            raise ValueError("allocator tidak mengembalikan nomor Resi.")
        return nomor
    except numbering_service.NumberingOfflineError:
        # Offline adalah kondisi yang boleh masuk antrean lokal tersendiri.
        # Jangan membuat ID sementara di data_resi atau mengirimnya ke outbox.
        raise
    except Exception as exc:
        # Error RPC/schema/permission bukan dianggap offline. Tolak agar masalah
        # konfigurasi tidak tersembunyi sebagai draft yang tertunda.
        logger.exception("[Resi] Gagal alokasi numbering fixed; transaksi dibatalkan.")
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR,
            "Nomor Resi gagal dialokasikan dengan aman. Data tidak disimpan; "
            "periksa koneksi, RPC penomoran, dan izin counter.",
        ) from exc

def _insert_resi_baru(cursor, data, no_resi, kode_cabang):
    metode_pembayaran = normalisasi_metode_pembayaran(
        data.get("pembayaran"), default=""
    )
    tanggal_pembayaran_resi = (
        datetime.now().strftime("%Y-%m-%d") if metode_pembayaran == "CASH" else None
    )
    cursor.execute(
        """
        INSERT INTO data_resi (
            no_resi, kode_cabang, tanggal_masuk,
            pengirim, hp_pengirim, alamat_pengirim, kota_asal,
            penerima, hp_penerima, alamat_penerima, kota_tujuan,
            ongkir_per_kg, ongkir_per_cbm, subtotal_ongkir, jenis_pajak, total_ongkir,
            pembayaran, tanggal_pembayaran_resi, status_resi, foto_bukti, sync_id,
            created_by_user_id, created_by_username, created_by_name,
            updated_by_user_id, updated_by_username, updated_by_name, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                'DI GUDANG', 'BELUM', ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (
            no_resi, kode_cabang, data.get("tanggal_masuk"),
            str(data.get("pengirim", "")).strip().upper(),
            str(data.get("hp_pengirim", "")).strip(),
            str(data.get("alamat_pengirim", "")).strip().upper(),
            str(data.get("kota_asal", "")).strip().upper(),
            str(data.get("penerima", "")).strip().upper(),
            str(data.get("hp_penerima", "")).strip(),
            str(data.get("alamat_penerima", "")).strip().upper(),
            str(data.get("kota_tujuan", "")).strip().upper(),
            data.get("ongkir_per_kg", 0), data.get("ongkir_per_cbm", 0),
            data.get("subtotal_ongkir", 0),
            str(data.get("jenis_pajak", "NONPAJAK")).strip().upper() or "NONPAJAK",
            data.get("total_ongkir", 0),
            metode_pembayaran,
            tanggal_pembayaran_resi,
            str(data.get("sync_id") or uuid.uuid4()),
            *tuple(
                data.get(key) if data.get(key) not in (None, "") else fallback
                for key, fallback in zip(
                    ("created_by_user_id", "created_by_username", "created_by_name"),
                    _audit_actor_values(),
                )
            ),
            *tuple(
                data.get(key) if data.get(key) not in (None, "") else fallback
                for key, fallback in zip(
                    ("updated_by_user_id", "updated_by_username", "updated_by_name"),
                    _audit_actor_values(),
                )
            ),
        ),
    )

def _upsert_master_pengirim_resi(cursor, data, kode_cabang):
    """Upsert master pengirim tanpa menghapus detail lama atau menulis ulang nilai sama.

    Field kosong mempertahankan nilai master lama. UPDATE hanya dijalankan jika
    ada nilai kontak yang benar-benar berubah atau sync_id lama belum tersedia.
    """
    nama = str(data.get("pengirim", "")).strip().upper()
    if not nama:
        return

    no_hp_input = str(data.get("hp_pengirim", "")).strip() or None
    alamat_input = str(data.get("alamat_pengirim", "")).strip().upper() or None
    kota_input = str(data.get("kota_asal", "")).strip().upper() or None

    row = cursor.execute(
        """
        SELECT id_pengirim, nama, no_hp, alamat, kota, sync_id
        FROM master_pengirim
        WHERE kode_cabang = ? AND TRIM(UPPER(nama)) = TRIM(UPPER(?))
        ORDER BY updated_at DESC LIMIT 1
        """,
        (kode_cabang, nama),
    ).fetchone()

    if row:
        id_pengirim, nama_lama, hp_lama, alamat_lama, kota_lama, sync_id_lama = row
        # COALESCE secara konseptual: input kosong tidak menghapus data master.
        no_hp = no_hp_input if no_hp_input is not None else hp_lama
        alamat = alamat_input if alamat_input is not None else alamat_lama
        kota = kota_input if kota_input is not None else kota_lama
        sync_id = str(sync_id_lama or uuid.uuid4())

        def _norm_hp(value):
            return str(value or "").strip() or None

        def _norm_upper(value):
            return str(value or "").strip().upper() or None

        nilai_lama = (
            _norm_upper(nama_lama),
            _norm_hp(hp_lama),
            _norm_upper(alamat_lama),
            _norm_upper(kota_lama),
        )
        nilai_baru = (
            nama,
            _norm_hp(no_hp),
            _norm_upper(alamat),
            _norm_upper(kota),
        )

        if nilai_lama != nilai_baru or not sync_id_lama:
            cursor.execute(
                """
                UPDATE master_pengirim
                SET nama = ?, no_hp = ?, alamat = ?, kota = ?, sync_id = ?,
                    is_synced = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id_pengirim = ? AND kode_cabang = ?
                """,
                (nama, no_hp, alamat, kota, sync_id, id_pengirim, kode_cabang),
            )
        return

    cursor.execute(
        """
        INSERT INTO master_pengirim (
            id_pengirim, kode_cabang, nama, no_hp, alamat, kota,
            is_synced, sync_id
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            f"SHP-{uuid.uuid4().hex[:12].upper()}", kode_cabang, nama,
            no_hp_input, alamat_input, kota_input, str(uuid.uuid4()),
        ),
    )

def set_tanggal_pembayaran_tf_resi(
    no_resi, kode_cabang, tanggal=None, *, expected_revision=None
):
    """Tandai/lepaskan pelunasan TF (RESI) satu kali, dengan audit dan Sync.

    ``tanggal`` harus ISO YYYY-MM-DD untuk menandai lunas. Nilai None mengoreksi
    penandaan menjadi menunggu. API menolak Resi yang sudah terhubung ke Invoice.
    """
    nomor = str(no_resi or "").strip().upper()
    cabang = _kode_cabang_aktif(kode_cabang)
    if not nomor or not cabang:
        return False
    tanggal_baru = str(tanggal or "").strip() or None
    if tanggal_baru:
        try:
            tanggal_terpilih = datetime.strptime(tanggal_baru, "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("Tanggal pembayaran harus berformat YYYY-MM-DD.")
        if tanggal_terpilih > datetime.now().date():
            raise ValueError("Tanggal pembayaran tidak boleh lebih dari hari ini.")
    try:
        _pastikan_boleh_kelola_penagihan()
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError:
        return False

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        row = cursor.execute(
            """SELECT pembayaran, tanggal_pembayaran_resi, revision, deleted_at
               FROM data_resi WHERE no_resi=? AND kode_cabang=? LIMIT 1""",
            (nomor, cabang),
        ).fetchone()
        if row is None or str(row[3] or "").strip():
            conn.rollback()
            return False
        metode = normalisasi_metode_pembayaran(row[0], default="")
        if metode != "TF (RESI)":
            conn.rollback()
            raise ValueError(
                f"Resi {nomor} tidak menggunakan metode TF (RESI). Status pembayaran tidak diubah."
            )

        invoice_aktif = cursor.execute(
            """SELECT 1
               FROM invoice_resi ir
               JOIN invoice_header ih ON ih.no_invoice = ir.no_invoice
               WHERE UPPER(TRIM(ir.no_resi)) = ?
                 AND (ir.kode_cabang IS NULL OR UPPER(TRIM(ir.kode_cabang)) = ?)
                 AND UPPER(TRIM(COALESCE(ih.status, ''))) <> 'BATAL'
               LIMIT 1""",
            (nomor, cabang),
        ).fetchone()
        if invoice_aktif:
            conn.rollback()
            raise ValueError(
                f"Resi {nomor} sudah terhubung ke Invoice aktif. Pelunasannya mengikuti Invoice."
            )

        revision_lama = int(row[2] or 0)
        if expected_revision is not None:
            try:
                expected = int(expected_revision)
            except (TypeError, ValueError):
                conn.rollback()
                return False
            if revision_lama != expected:
                conn.rollback()
                return False

        tanggal_lama = str(row[1] or "").strip() or None
        if tanggal_lama == tanggal_baru:
            conn.commit()
            return True

        snapshot_lama = _snapshot_resi_untuk_audit(cursor, nomor, cabang)
        cursor.execute(
            """UPDATE data_resi
               SET tanggal_pembayaran_resi=?, revision=revision+1,
                   is_synced=0, updated_at=CURRENT_TIMESTAMP
               WHERE no_resi=? AND kode_cabang=? AND revision=?""",
            (tanggal_baru, nomor, cabang, revision_lama),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return False
        snapshot_baru = _snapshot_resi_untuk_audit(cursor, nomor, cabang)
        _catat_audit_resi(
            cursor,
            kode_cabang=cabang,
            no_resi_lama=nomor,
            no_resi_baru=nomor,
            sumber="MANIFEST_PENAGIHAN_PEMBAYARAN_RESI",
            snapshot_lama=snapshot_lama,
            snapshot_baru=snapshot_baru,
        )
        conn.commit()
        return True
    except Exception:
        if conn and conn.in_transaction:
            conn.rollback()
        raise
    finally:
        _close(conn)


def _hitung_total_transaksi_penerima_cursor(cursor, nama, kode_cabang):
    """Hitung transaksi penerima yang masih aktif pada cabang terkait.

    Resi soft-delete tetap disimpan untuk sinkronisasi/audit, tetapi tidak lagi
    dihitung sebagai transaksi aktif pada Master Penerima.
    """
    nama = _upper(nama)
    cabang = _kode_cabang_aktif(kode_cabang)
    if not nama:
        return 0
    row = cursor.execute(
        """
        SELECT COUNT(*)
        FROM data_resi
        WHERE kode_cabang = ?
          AND TRIM(UPPER(COALESCE(penerima, ''))) = ?
          AND COALESCE(TRIM(deleted_at), '') = ''
        """,
        (cabang, nama),
    ).fetchone()
    return int((row[0] if row else 0) or 0)


def _upsert_master_penerima_resi(cursor, data, kode_cabang):
    """Upsert master penerima tanpa menghapus detail lama atau menulis ulang nilai sama.

    Field kontak/pembayaran kosong mempertahankan nilai master lama. UPDATE hanya
    dijalankan jika kontak, pembayaran, total transaksi, atau sync_id berubah.
    """
    nama = str(data.get("penerima", "")).strip().upper()
    if not nama:
        return

    kota_tujuan = str(data.get("kota_tujuan", "")).strip().upper()
    if " - " in kota_tujuan:
        provinsi_dari_kota, kota = [bagian.strip() for bagian in kota_tujuan.split(" - ", 1)]
    else:
        provinsi_dari_kota, kota = "", kota_tujuan

    provinsi_input = (
        str(data.get("provinsi_tujuan", "")).strip().upper()
        or provinsi_dari_kota
        or None
    )
    hp_input = str(data.get("hp_penerima", "")).strip() or None
    alamat_input = str(data.get("alamat_penerima", "")).strip().upper() or None
    kota_input = kota or None
    pembayaran_input = normalisasi_metode_pembayaran(data.get("pembayaran"), default="") or None

    row = cursor.execute(
        """
        SELECT id_penerima, nama, no_hp, alamat, kota, provinsi,
               pembayaran, total_transaksi, sync_id
        FROM master_penerima
        WHERE kode_cabang = ? AND TRIM(UPPER(nama)) = TRIM(UPPER(?))
        ORDER BY updated_at DESC LIMIT 1
        """,
        (kode_cabang, nama),
    ).fetchone()
    total_transaksi = _hitung_total_transaksi_penerima_cursor(
        cursor, nama, kode_cabang
    )

    if row:
        (
            id_penerima, nama_lama, hp_lama, alamat_lama, kota_lama,
            provinsi_lama, pembayaran_lama, total_lama, sync_id_lama,
        ) = row
        hp = hp_input if hp_input is not None else hp_lama
        alamat = alamat_input if alamat_input is not None else alamat_lama
        kota = kota_input if kota_input is not None else kota_lama
        provinsi = provinsi_input if provinsi_input is not None else provinsi_lama
        pembayaran = pembayaran_input if pembayaran_input is not None else pembayaran_lama
        sync_id = str(sync_id_lama or uuid.uuid4())

        def _norm_hp(value):
            return str(value or "").strip() or None

        def _norm_upper(value):
            return str(value or "").strip().upper() or None

        nilai_lama = (
            _norm_upper(nama_lama),
            _norm_hp(hp_lama),
            _norm_upper(alamat_lama),
            _norm_upper(kota_lama),
            _norm_upper(provinsi_lama),
            _norm_upper(normalisasi_metode_pembayaran(pembayaran_lama, default="")),
            int(total_lama or 0),
        )
        nilai_baru = (
            nama,
            _norm_hp(hp),
            _norm_upper(alamat),
            _norm_upper(kota),
            _norm_upper(provinsi),
            _norm_upper(pembayaran),
            total_transaksi,
        )

        if nilai_lama != nilai_baru or not sync_id_lama:
            cursor.execute(
                """
                UPDATE master_penerima
                SET nama = ?, no_hp = ?, alamat = ?, kota = ?, provinsi = ?,
                    pembayaran = ?, total_transaksi = ?, sync_id = ?,
                    is_synced = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id_penerima = ? AND kode_cabang = ?
                """,
                (
                    nama, hp, alamat, kota, provinsi, pembayaran,
                    total_transaksi, sync_id, id_penerima, kode_cabang,
                ),
            )
        return

    pembayaran_baru = pembayaran_input or "TF (INVOICE)"
    cursor.execute(
        """
        INSERT INTO master_penerima (
            id_penerima, kode_cabang, nama, no_hp, alamat, kota,
            provinsi, total_transaksi, pembayaran, is_synced, sync_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            f"CNE-{uuid.uuid4().hex[:12].upper()}", kode_cabang, nama,
            hp_input, alamat_input, kota_input, provinsi_input,
            total_transaksi, pembayaran_baru, str(uuid.uuid4()),
        ),
    )

def _refresh_total_transaksi_master_penerima(cursor, nama, kode_cabang):
    """Sinkronkan counter master penerima setelah nama penerima resi berubah."""
    nama = _upper(nama)
    if not nama:
        return

    total = _hitung_total_transaksi_penerima_cursor(
        cursor, nama, kode_cabang
    )
    cursor.execute(
        """
        UPDATE master_penerima
        SET total_transaksi = ?, is_synced = 0, updated_at = CURRENT_TIMESTAMP
        WHERE kode_cabang = ? AND TRIM(UPPER(COALESCE(nama, ''))) = ?
          AND COALESCE(total_transaksi, 0) <> ?
        """,
        (total, kode_cabang, nama, total),
    )

def _upsert_master_pengirim_dari_buku_gudang(cursor, data, kode_cabang):
    """Upsert kontak pengirim dari popup tanpa menghapus field master yang kosong.

    Nilai HP, alamat, dan kota yang tidak diisi mempertahankan nilai master lama.
    """
    nama = str(data.get("pengirim") or "").strip().upper()
    if not nama:
        return

    no_hp_input = str(data.get("hp_pengirim") or "").strip() or None
    alamat_input = str(data.get("alamat_pengirim") or "").strip().upper() or None
    kota_input = str(data.get("kota_asal") or "").strip().upper() or None
    row = cursor.execute(
        """
        SELECT id_pengirim, no_hp, alamat, kota, sync_id
        FROM master_pengirim
        WHERE kode_cabang = ? AND TRIM(UPPER(COALESCE(nama, ''))) = ?
        ORDER BY updated_at DESC LIMIT 1
        """,
        (kode_cabang, nama),
    ).fetchone()
    if row:
        id_pengirim, hp_lama, alamat_lama, kota_lama, sync_id_lama = row
        no_hp = no_hp_input or (str(hp_lama or "").strip() or None)
        alamat = alamat_input or (str(alamat_lama or "").strip().upper() or None)
        kota = kota_input or (str(kota_lama or "").strip().upper() or None)
        sync_id = str(sync_id_lama or uuid.uuid4())
        berubah = (
            (str(hp_lama or "").strip() or None,
             str(alamat_lama or "").strip().upper() or None,
             str(kota_lama or "").strip().upper() or None)
            != (no_hp, alamat, kota)
            or not sync_id_lama
        )
        if berubah:
            cursor.execute(
                """
                UPDATE master_pengirim
                SET nama = ?, no_hp = ?, alamat = ?, kota = ?, sync_id = ?,
                    is_synced = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id_pengirim = ? AND kode_cabang = ?
                """,
                (nama, no_hp, alamat, kota, sync_id, id_pengirim, kode_cabang),
            )
        return

    cursor.execute(
        """
        INSERT INTO master_pengirim (
            id_pengirim, kode_cabang, nama, no_hp, alamat, kota, is_synced, sync_id
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            f"SHP-{uuid.uuid4().hex[:12].upper()}", kode_cabang, nama,
            no_hp_input, alamat_input, kota_input, str(uuid.uuid4()),
        ),
    )

def _upsert_master_penerima_dari_buku_gudang(cursor, data, kode_cabang):
    """Upsert kontak penerima dari popup tanpa menghapus field master yang kosong."""
    nama = str(data.get("penerima") or "").strip().upper()
    if not nama:
        return

    tujuan = str(data.get("kota_tujuan") or "").strip().upper()
    if " - " in tujuan:
        provinsi_input, kota_input = [part.strip() for part in tujuan.split(" - ", 1)]
    else:
        provinsi_input, kota_input = "", tujuan
    kota_input = kota_input or None
    provinsi_input = provinsi_input or None
    no_hp_input = str(data.get("hp_penerima") or "").strip() or None
    alamat_input = str(data.get("alamat_penerima") or "").strip().upper() or None

    total = _hitung_total_transaksi_penerima_cursor(
        cursor, nama, kode_cabang
    )
    row = cursor.execute(
        """
        SELECT id_penerima, no_hp, alamat, kota, provinsi,
               total_transaksi, sync_id
        FROM master_penerima
        WHERE kode_cabang = ? AND TRIM(UPPER(COALESCE(nama, ''))) = ?
        ORDER BY updated_at DESC LIMIT 1
        """,
        (kode_cabang, nama),
    ).fetchone()
    if row:
        (
            id_penerima, hp_lama, alamat_lama, kota_lama, provinsi_lama,
            total_lama, sync_id_lama,
        ) = row
        no_hp = no_hp_input or (str(hp_lama or "").strip() or None)
        alamat = alamat_input or (str(alamat_lama or "").strip().upper() or None)
        kota = kota_input or (str(kota_lama or "").strip().upper() or None)
        provinsi = provinsi_input or (str(provinsi_lama or "").strip().upper() or None)
        sync_id = str(sync_id_lama or uuid.uuid4())
        nilai_lama = (
            str(hp_lama or "").strip() or None,
            str(alamat_lama or "").strip().upper() or None,
            str(kota_lama or "").strip().upper() or None,
            str(provinsi_lama or "").strip().upper() or None,
            int(total_lama or 0),
        )
        nilai_baru = (no_hp, alamat, kota, provinsi, int(total or 0))
        if nilai_lama != nilai_baru or not sync_id_lama:
            cursor.execute(
                """
                UPDATE master_penerima
                SET nama = ?, no_hp = ?, alamat = ?, kota = ?, provinsi = ?,
                    total_transaksi = ?, sync_id = ?, is_synced = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id_penerima = ? AND kode_cabang = ?
                """,
                (
                    nama, no_hp, alamat, kota, provinsi, int(total or 0),
                    sync_id, id_penerima, kode_cabang,
                ),
            )
        return

    cursor.execute(
        """
        INSERT INTO master_penerima (
            id_penerima, kode_cabang, nama, no_hp, alamat, kota, provinsi,
            total_transaksi, pembayaran, is_synced, sync_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            f"CNE-{uuid.uuid4().hex[:12].upper()}", kode_cabang, nama,
            no_hp_input, alamat_input, kota_input, provinsi_input, int(total or 0),
            normalisasi_metode_pembayaran(data.get("pembayaran")),
            str(uuid.uuid4()),
        ),
    )

def _normalisasi_rincian_resi(data):
    """Ambil rincian barang terstruktur, termasuk baris parsial tanpa nama.

    Sebuah baris dipertahankan bila salah satu dari nama/qty/berat/cbm berisi
    data. Ini memungkinkan Tab Resi menyimpan kombinasi input apa pun tanpa
    memaksa nama barang sebagai kunci keberadaan detail.
    """
    rincian = data.get("rincian")
    if not isinstance(rincian, list):
        raw = data.get("rincian_json")
        if raw:
            try:
                rincian = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                rincian = []
        else:
            rincian = []

    hasil = []
    for item in rincian or []:
        if not isinstance(item, dict):
            continue
        nama = str(item.get("nama", item.get("nama_barang", "")) or "").strip().upper()
        qty = str(item.get("qty", item.get("koli", "")) or "").strip()
        berat = item.get("berat", 0) or 0
        cbm = item.get("cbm", 0) or 0
        if not nama and not qty and _angka_detail(berat) == 0 and _angka_detail(cbm) == 0:
            continue
        hasil.append({
            "nama": nama,
            "qty": qty,
            "berat": berat,
            "cbm": cbm,
        })

    if hasil:
        return hasil

    nama_ringkas = str(data.get("nama_barang", "") or "").strip().upper()
    qty_ringkas = str(data.get("koli", "") or "").strip()
    berat_ringkas = data.get("berat", 0) or 0
    cbm_ringkas = data.get("cbm", 0) or 0
    if (
        not nama_ringkas
        and not qty_ringkas
        and _angka_detail(berat_ringkas) == 0
        and _angka_detail(cbm_ringkas) == 0
    ):
        return []
    return [{
        "nama": nama_ringkas,
        "qty": qty_ringkas,
        "berat": berat_ringkas,
        "cbm": cbm_ringkas,
    }]

def _ganti_rincian_resi(cursor, no_resi, data):
    """Rekonsiliasi detail sambil mempertahankan identitas sinkronisasi.

    Jangan DELETE lalu INSERT semua baris saat edit. Di Supabase detail yang
    dihapus disimpan sebagai soft-delete, dan UNIQUE(no_resi, urutan) tetap
    menahan slotnya. Memakai kembali row per urutan membuat edit detail menjadi
    UPDATE atas sync_id yang sama dan mencegah konflik slot di server.
    """
    rincian = _normalisasi_rincian_resi(data)
    nomor = str(no_resi or "").strip().upper()
    creator_values = tuple(
        data.get(key) if data.get(key) not in (None, "") else fallback
        for key, fallback in zip(
            ("created_by_user_id", "created_by_username", "created_by_name"),
            _audit_actor_values(),
        )
    )
    updater_values = tuple(
        data.get(key) if data.get(key) not in (None, "") else fallback
        for key, fallback in zip(
            ("updated_by_user_id", "updated_by_username", "updated_by_name"),
            _audit_actor_values(),
        )
    )
    rows = cursor.execute(
        """
        SELECT id_detail, urutan, sync_id, deleted_at
        FROM data_resi_detail
        WHERE no_resi = ?
        ORDER BY urutan ASC, id_detail ASC
        """,
        (nomor,),
    ).fetchall()
    by_order = {int(row[1] or 0): row for row in rows}

    for urutan, item in enumerate(rincian, start=1):
        existing = by_order.get(urutan)
        sync_id_fallback = str(uuid.uuid4())
        if existing:
            cursor.execute(
                """
                UPDATE data_resi_detail
                SET nama_barang = ?, koli = ?, berat = ?, cbm = ?,
                    sync_id = COALESCE(NULLIF(sync_id, ''), ?),
                    deleted_at = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id_detail = ? AND no_resi = ?
                """,
                (
                    item["nama"], item["qty"], item["berat"], item["cbm"],
                    sync_id_fallback, existing[0], nomor,
                ),
            )
        else:
            cursor.execute(
                """
                INSERT INTO data_resi_detail (
                    no_resi, urutan, nama_barang, koli, berat, cbm, sync_id,
                    created_by_user_id, created_by_username, created_by_name,
                    updated_by_user_id, updated_by_username, updated_by_name, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    nomor, urutan, item["nama"], item["qty"],
                    item["berat"], item["cbm"], sync_id_fallback,
                    *creator_values,
                    *updater_values,
                ),
            )

    # Baris di luar panjang detail baru dipertahankan sebagai soft-delete.
    # Bila urutan itu dipakai lagi, loop di atas akan mengaktifkan row yang sama.
    for row in rows:
        urutan = int(row[1] or 0)
        if urutan > len(rincian) and row[3] is None:
            cursor.execute(
                """
                UPDATE data_resi_detail
                SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE id_detail = ? AND no_resi = ? AND deleted_at IS NULL
                """,
                (row[0], nomor),
            )
    return rincian

def _ambil_rows_rincian_resi(cursor, no_resi):
    return cursor.execute(
        """
        SELECT nama_barang, koli, berat, cbm
        FROM data_resi_detail
        WHERE no_resi = ? AND deleted_at IS NULL
        ORDER BY urutan ASC, id_detail ASC
        """,
        (no_resi,),
    ).fetchall()

def _rows_ke_rincian_resi(rows):
    return [
        {
            "nama": str(row[0] or "").strip().upper(),
            "qty": str(row[1] or "").strip(),
            "berat": str(row[2] or "") if row[2] not in (None, 0, 0.0) else "",
            "cbm": str(row[3] or "") if row[3] not in (None, 0, 0.0) else "",
        }
        for row in rows
    ]

def _ambil_rincian_resi_cursor(cursor, no_resi):
    return _rows_ke_rincian_resi(_ambil_rows_rincian_resi(cursor, no_resi))

def _angka_detail(nilai):
    try:
        return float(nilai or 0)
    except (TypeError, ValueError):
        return 0.0

def _koli_detail(nilai):
    teks = str(nilai or "").strip().replace(".", "").replace(",", ".")
    try:
        return int(float(teks)) if teks else 0
    except (TypeError, ValueError):
        return 0

_AUDIT_RESI_HEADER_FIELDS = (
    "tanggal_masuk", "tanggal_keluar", "status_resi", "truk",
    "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
    "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
    "ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "jenis_pajak",
    "total_ongkir", "pembayaran", "tanggal_pembayaran_resi", "ket_buku_gudang",
    "no_manifest", "ket_manifest",
)

_AUDIT_RESI_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS resi_audit (
    id_audit INTEGER PRIMARY KEY AUTOINCREMENT,
    kode_cabang TEXT NOT NULL,
    no_resi_lama TEXT NOT NULL,
    no_resi_baru TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT 'SYSTEM',
    sumber TEXT NOT NULL,
    revision_sebelum INTEGER,
    revision_sesudah INTEGER,
    perubahan_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

def _pastikan_tabel_audit_resi(cursor):
    """Pastikan tabel audit tersedia juga pada database testing yang sudah ada."""
    cursor.execute(_AUDIT_RESI_SCHEMA_SQL)
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_resi_audit_nomor_lama
        ON resi_audit (no_resi_lama, kode_cabang, created_at)
        """
    )
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_resi_audit_nomor_baru
        ON resi_audit (no_resi_baru, kode_cabang, created_at)
        """
    )

def _snapshot_resi_untuk_audit(cursor, no_resi, kode_cabang):
    """Ambil snapshot field editable + detail barang tanpa field turunan ringkasan."""
    nomor = str(no_resi or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    if not nomor or not cabang:
        return None

    kolom = ", ".join(_AUDIT_RESI_HEADER_FIELDS)
    row = cursor.execute(
        f"SELECT {kolom}, revision FROM data_resi WHERE no_resi = ? AND kode_cabang = ? LIMIT 1",
        (nomor, cabang),
    ).fetchone()
    if row is None:
        return None

    header = {
        field: row[index]
        for index, field in enumerate(_AUDIT_RESI_HEADER_FIELDS)
    }
    revision = int(row[len(_AUDIT_RESI_HEADER_FIELDS)] or 0)
    detail_rows = cursor.execute(
        """
        SELECT urutan, nama_barang, koli, berat, cbm
        FROM data_resi_detail
        WHERE no_resi = ? AND deleted_at IS NULL
        ORDER BY urutan ASC, id_detail ASC
        """,
        (nomor,),
    ).fetchall()
    barang = [
        {
            "urutan": int(detail[0] or 0),
            "nama_barang": detail[1],
            "koli": detail[2],
            "berat": detail[3],
            "cbm": detail[4],
        }
        for detail in detail_rows
    ]
    return {
        "header": header,
        "barang": barang,
        "revision": revision,
    }

def _perubahan_snapshot_resi(snapshot_lama, snapshot_baru):
    """Hasilkan hanya field yang benar-benar berubah untuk disimpan sebagai JSON."""
    if not snapshot_lama or not snapshot_baru:
        return {}

    perubahan_header = {}
    header_lama = snapshot_lama.get("header", {})
    header_baru = snapshot_baru.get("header", {})
    for field in _AUDIT_RESI_HEADER_FIELDS:
        sebelum = header_lama.get(field)
        sesudah = header_baru.get(field)
        if sebelum != sesudah:
            perubahan_header[field] = {
                "sebelum": sebelum,
                "sesudah": sesudah,
            }

    perubahan = {}
    if perubahan_header:
        perubahan["header"] = perubahan_header

    barang_lama = snapshot_lama.get("barang", [])
    barang_baru = snapshot_baru.get("barang", [])
    if barang_lama != barang_baru:
        perubahan["barang"] = {
            "sebelum": barang_lama,
            "sesudah": barang_baru,
        }
    return perubahan

def _catat_audit_resi(
    cursor, *, kode_cabang, no_resi_lama, no_resi_baru,
    sumber, snapshot_lama, snapshot_baru,
):
    """Catat audit di transaksi DB yang sama; tidak membuat log bila data identik."""
    nomor_lama = str(no_resi_lama or "").strip().upper()
    nomor_baru = str(no_resi_baru or no_resi_lama or "").strip().upper()
    perubahan = _perubahan_snapshot_resi(snapshot_lama, snapshot_baru)
    if not perubahan and nomor_lama == nomor_baru:
        return False

    _pastikan_tabel_audit_resi(cursor)
    username = str(CURRENT_SESSION.get("username") or "SYSTEM").strip().upper() or "SYSTEM"
    cursor.execute(
        """
        INSERT INTO resi_audit (
            kode_cabang, no_resi_lama, no_resi_baru,
            username, sumber, revision_sebelum, revision_sesudah,
            perubahan_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(kode_cabang or "").strip().upper(),
            nomor_lama,
            nomor_baru,
            username,
            str(sumber or "SYSTEM").strip().upper() or "SYSTEM",
            snapshot_lama.get("revision") if snapshot_lama else None,
            snapshot_baru.get("revision") if snapshot_baru else None,
            json.dumps(perubahan, ensure_ascii=False, separators=(",", ":")),
        ),
    )
    return True

def ambil_audit_resi(no_resi, kode_cabang=None, limit=200):
    """Ambil audit manual Edit Resi/Buku Gudang untuk nomor atau varian suffix pajaknya."""

    cabang = _kode_cabang_aktif(kode_cabang)
    kandidat = sorted(_varian_nomor_resi_pajak(no_resi))
    if not kandidat or not cabang:
        return []
    try:
        batas = max(1, min(int(limit or 200), 2000))
    except (TypeError, ValueError):
        batas = 200

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        _pastikan_tabel_audit_resi(cursor)
        placeholders = ",".join("?" for _ in kandidat)
        params = [cabang] + kandidat + kandidat + [batas]
        return cursor.execute(
            f"""
            SELECT id_audit, no_resi_lama, no_resi_baru, username, sumber,
                   revision_sebelum, revision_sesudah, perubahan_json, created_at
            FROM resi_audit
            WHERE kode_cabang = ?
              AND (
                    no_resi_lama IN ({placeholders})
                 OR no_resi_baru IN ({placeholders})
              )
            ORDER BY id_audit DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    except sqlite3.Error as exc:
        logger.error("[Audit Resi] Gagal mengambil histori %s: %s", no_resi, exc)
        return []
    finally:
        if conn:
            conn.commit()
            conn.close()

def _simpan_resi_draft_offline_cursor(cursor, data, kode_cabang):
    """Simpan payload Resi ke antrean lokal, tanpa nomor/record operasional.

    Draft offline tidak masuk data_resi, Buku Gudang, atau sync_outbox sebelum
    nomor resmi berhasil dialokasikan. Ini mencegah identitas sementara bocor
    ke modul lain atau ke Supabase.
    """
    cfg = data.get("_atomic_resi")
    if not isinstance(cfg, dict):
        raise KesalahanTransaksiResi(
            KODE_DB_ERROR,
            "Draft offline hanya didukung untuk form Resi dengan penomoran otomatis.",
        )
    draft_id = str(uuid.uuid4())
    payload = dict(data)
    preview_no_resi = str(payload.get("no_resi") or "").strip().upper()
    if preview_no_resi in {"—", "-", "DIBERIKAN SAAT SIMPAN"}:
        preview_no_resi = ""
    payload["no_resi"] = ""
    payload["kode_cabang"] = str(kode_cabang or "").strip().upper()
    payload["sync_id"] = str(payload.get("sync_id") or uuid.uuid4())
    payload["_atomic_resi"] = {
        "wilayah": str(cfg.get("wilayah") or payload.get("provinsi_tujuan") or "").strip().upper(),
        "suffix": str(cfg.get("suffix") or "").strip().upper(),
    }
    actor = _audit_actor_values()
    for field, value in zip(
        ("created_by_user_id", "created_by_username", "created_by_name"), actor
    ):
        payload[field] = payload.get(field) or value
    for field, value in zip(
        ("updated_by_user_id", "updated_by_username", "updated_by_name"), actor
    ):
        payload[field] = payload.get(field) or value

    cfg_saved = payload["_atomic_resi"]
    cursor.execute(
        """
        INSERT INTO resi_offline_drafts(
            draft_id, kode_cabang, tanggal_masuk, pengirim, penerima,
            wilayah, suffix, payload_json, preview_no_resi, status, attempt_count,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0,
                  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        (
            draft_id,
            payload["kode_cabang"],
            str(payload.get("tanggal_masuk") or ""),
            str(payload.get("pengirim") or "").strip().upper(),
            str(payload.get("penerima") or "").strip().upper(),
            cfg_saved["wilayah"],
            cfg_saved["suffix"],
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
            preview_no_resi,
        ),
    )
    # Normalisasi seluruh draft dalam seri yang sama, termasuk draft lama yang
    # mungkin tersimpan dengan preview identik. Ini hanya label lokal; counter
    # resmi tidak dinaikkan dan nomor tetap diminta satu per satu saat promosi.
    try:
        _normalisasi_preview_draft_resi_cursor(cursor, kode_cabang)
    except Exception:
        logger.exception(
            "[Resi Offline] Draft %s tersimpan, tetapi label preview belum dapat dinormalisasi.",
            draft_id,
        )
    return draft_id


def proses_draft_resi_offline(limit=20):
    """Terbitkan nomor dan promosikan draft offline setelah sesi Supabase online.

    Masing-masing draft diproses dalam satu transaksi SQLite. Nomor Supabase
    dialokasikan satu-per-satu. Jika penulisan lokal gagal setelah alokasi,
    nomor boleh menjadi gap, tetapi draft tetap tersimpan dan tidak ada nomor
    yang akan digunakan ulang.
    """
    if numbering_service._online_supabase_client() is None:
        return 0
    try:
        batas = max(1, min(int(limit or 20), 100))
    except (TypeError, ValueError):
        batas = 20

    conn = None
    dipromosikan = 0
    try:
        conn = get_db_connection()
        daftar = conn.execute(
            """
            SELECT draft_id
            FROM resi_offline_drafts
            WHERE status='PENDING'
            ORDER BY created_at ASC, rowid ASC
            LIMIT ?
            """,
            (batas,),
        ).fetchall()

        for (draft_id,) in daftar:
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.cursor()
                row = cursor.execute(
                    """
                    SELECT kode_cabang, payload_json
                    FROM resi_offline_drafts
                    WHERE draft_id=? AND status='PENDING'
                    LIMIT 1
                    """,
                    (draft_id,),
                ).fetchone()
                if not row:
                    conn.rollback()
                    continue

                kode_cabang = str(row[0] or "").strip().upper()
                payload = json.loads(row[1] or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("Payload draft Resi offline tidak valid.")
                payload["kode_cabang"] = kode_cabang
                payload["no_resi"] = ""
                nomor = _nomor_resi_atomic_cursor(cursor, payload, kode_cabang, "")
                if not nomor:
                    raise numbering_service.NumberingError("Allocator tidak mengembalikan nomor Resi.")

                if cursor.execute(
                    "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1", (nomor,)
                ).fetchone():
                    raise KesalahanTransaksiResi(
                        KODE_RESI_DUPLIKAT,
                        f"Nomor Resi hasil alokasi {nomor} sudah ada di database lokal. Draft ditahan untuk pemeriksaan counter.",
                    )
                varian = _cari_varian_resi_lokal_cursor(cursor, nomor, kode_cabang)
                if varian:
                    raise KesalahanTransaksiResi(
                        KODE_RESI_DUPLIKAT,
                        f"Nomor dasar {nomor} memiliki varian Resi aktif: {', '.join(varian)}. Draft ditahan agar tidak membuat duplikasi.",
                    )

                _insert_resi_baru(cursor, payload, nomor, kode_cabang)
                _ganti_rincian_resi(cursor, nomor, payload)
                _upsert_master_pengirim_resi(cursor, payload, kode_cabang)
                _upsert_master_penerima_resi(cursor, payload, kode_cabang)
                cursor.execute(
                    "DELETE FROM resi_offline_drafts WHERE draft_id=?",
                    (draft_id,),
                )
                # Counter lokal sudah diperbarui dari alokasi server. Geser label
                # sementara draft yang tersisa agar tetap mengikuti high-water baru.
                try:
                    _normalisasi_preview_draft_resi_cursor(cursor, kode_cabang)
                except Exception:
                    logger.exception(
                        "[Resi Offline] Gagal memperbarui label draft tersisa setelah promosi %s.",
                        draft_id,
                    )
                conn.commit()
                dipromosikan += 1
                logger.info(
                    "[Resi Offline] Draft %s dipromosikan menjadi %s.",
                    draft_id, nomor,
                )
            except numbering_service.NumberingOfflineError as exc:
                _rollback(conn)
                try:
                    conn.execute(
                        """UPDATE resi_offline_drafts
                           SET attempt_count=attempt_count+1, last_error=?,
                               updated_at=CURRENT_TIMESTAMP
                           WHERE draft_id=?""",
                        (str(exc)[:1000], draft_id),
                    )
                    conn.commit()
                except sqlite3.Error:
                    _rollback(conn)
                # Jaringan hilang: jangan mencoba draft berikutnya pada siklus ini.
                break
            except Exception as exc:
                _rollback(conn)
                try:
                    conn.execute(
                        """UPDATE resi_offline_drafts
                           SET attempt_count=attempt_count+1, last_error=?,
                               updated_at=CURRENT_TIMESTAMP
                           WHERE draft_id=?""",
                        (str(exc)[:1000], draft_id),
                    )
                    conn.commit()
                except sqlite3.Error:
                    _rollback(conn)
                logger.exception(
                    "[Resi Offline] Draft %s belum dapat dipromosikan; tetap disimpan lokal.",
                    draft_id,
                )
                # Isolasi per-draft: satu payload bermasalah tidak menghapus draft lain.
                continue
    except sqlite3.Error:
        _rollback(conn)
        logger.exception("[Resi Offline] Gagal membaca antrean draft lokal.")
    finally:
        _close(conn)
    return dipromosikan


def ambil_detail_draft_resi_offline(draft_id):
    """Ambil snapshot draft offline untuk inspeksi; bukan dokumen siap cetak."""
    try:
        row = _fetchone(
            "SELECT payload_json, status, last_error, preview_no_resi "
            "FROM resi_offline_drafts WHERE draft_id=? LIMIT 1",
            (str(draft_id or "").strip(),),
        )
        if not row:
            return None
        payload = json.loads(row[0] or "{}")
        payload["_draft_status"] = row[1]
        payload["_draft_error"] = row[2]
        payload["_preview_no_resi"] = row[3] or ""
        return payload
    except Exception:
        logger.exception("[Resi Offline] Gagal membaca draft %s.", draft_id)
        return None


def simpan_transaksi_resi(data, *, return_final_number=False, return_status=False):
    """Simpan Resi dan, bila diminta, kembalikan nomor final hasil allocator.

    Kontrak lama ``(sukses, error)`` tetap dipertahankan untuk caller lain.
    Caller yang perlu mencetak nomor yang benar-benar tersimpan dapat meminta
    ``return_final_number=True`` untuk menerima ``(sukses, error, no_resi_final)``.
    """
    def _hasil(sukses, error, nomor_final=None, status="SAVED"):
        if return_final_number and return_status:
            return sukses, error, nomor_final, status
        if return_final_number:
            return sukses, error, nomor_final
        return sukses, error

    no_resi = str(data.get("no_resi", "")).strip().upper()
    kode_cabang = str(
        data.get("kode_cabang") or CURRENT_SESSION.get("kode_cabang") or ""
    ).strip().upper()
    has_atomic_numbering = isinstance(data.get("_atomic_resi"), dict)
    if not no_resi and not has_atomic_numbering:
        return _hasil(False, KesalahanTransaksiResi(KODE_DB_ERROR, "Nomor resi tidak boleh kosong."))
    if not kode_cabang:
        return _hasil(False, KesalahanTransaksiResi(KODE_DB_ERROR, "Kode cabang tidak boleh kosong."))
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return _hasil(False, KesalahanTransaksiResi(KODE_DB_ERROR, str(exc)))

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        # Bila caller mengirim konteks atomic, nomor final baru ditentukan
        # setelah write-lock SQLite didapat. Caller lama tetap memakai no_resi
        # yang dikirim sehingga kontrak fungsi ini tetap kompatibel.
        try:
            no_resi = _nomor_resi_atomic_cursor(
                cursor, data, kode_cabang, no_resi
            )
        except numbering_service.NumberingOfflineError:
            # Hanya kegagalan transport/session yang masuk antrean lokal.
            # Error RPC/schema/izin tetap ditampilkan sebagai kegagalan simpan.
            if not has_atomic_numbering or numbering_service._is_local_only_mode():
                raise
            draft_id = _simpan_resi_draft_offline_cursor(cursor, data, kode_cabang)
            conn.commit()
            return _hasil(True, "", None, "PENDING_OFFLINE")
        if not no_resi:
            conn.rollback()
            return _hasil(False, KesalahanTransaksiResi(
                KODE_DB_ERROR, "Nomor resi tidak boleh kosong."
            ))

        if cursor.execute(
            "SELECT 1 FROM data_resi WHERE no_resi = ? LIMIT 1", (no_resi,)
        ).fetchone():
            conn.rollback()
            return _hasil(False, KesalahanTransaksiResi(
                KODE_RESI_DUPLIKAT, "Nomor resi sudah ada di database."
            ))

        varian_aktif = _cari_varian_resi_lokal_cursor(
            cursor, no_resi, kode_cabang
        )
        if varian_aktif:
            conn.rollback()
            return _hasil(False, KesalahanTransaksiResi(
                KODE_RESI_DUPLIKAT,
                "Resi dengan nomor dasar yang sama sudah ada sebagai varian "
                f"pajak/nonpajak: {', '.join(varian_aktif)}. Satu nomor dasar hanya boleh memiliki satu Resi aktif.",
            ))

        _insert_resi_baru(cursor, data, no_resi, kode_cabang)
        _ganti_rincian_resi(cursor, no_resi, data)
        _upsert_master_pengirim_resi(cursor, data, kode_cabang)
        _upsert_master_penerima_resi(cursor, data, kode_cabang)
        conn.commit()
        return _hasil(True, "", no_resi)

    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        message = str(exc)
        if "data_resi.no_resi" in message:
            return _hasil(False, KesalahanTransaksiResi(
                KODE_RESI_DUPLIKAT, "Nomor resi sudah ada di database."
            ))
        logger.exception("IntegrityError saat menyimpan transaksi resi")
        return _hasil(False, KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Gagal menyimpan karena aturan database: {message}"
        ))
    except Exception as exc:
        _rollback(conn)
        logger.exception("Gagal menyimpan transaksi resi")
        return _hasil(False, KesalahanTransaksiResi(KODE_DB_ERROR, f"Gagal menyimpan resi: {exc}"))
    finally:
        _close(conn)


def _buat_backup_db_sebelum_import_resi():
    """Buat snapshot SQLite konsisten sebelum transaksi import Resi."""
    db_path = str(CURRENT_SESSION.get("db_name") or "database_cargo.db").strip()
    if not db_path or db_path == ":memory:":
        return ""

    sumber_path = os.path.abspath(os.path.expanduser(db_path))
    if not os.path.isfile(sumber_path):
        raise FileNotFoundError(
            f"Database aktif tidak ditemukan untuk backup sebelum import: {sumber_path}"
        )

    folder_backup = os.path.join(os.path.dirname(sumber_path), "backup_import")
    os.makedirs(folder_backup, exist_ok=True)
    nama_db = os.path.splitext(os.path.basename(sumber_path))[0] or "database_cargo"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = os.path.join(
        folder_backup,
        f"{nama_db}_sebelum_import_resi_{timestamp}.sqlite3",
    )

    source_conn = None
    backup_conn = None
    try:
        source_conn = sqlite3.connect(sumber_path, timeout=20.0)
        backup_conn = sqlite3.connect(backup_path, timeout=20.0)
        source_conn.backup(backup_conn, pages=1000, sleep=0.05)
        backup_conn.commit()
        return backup_path
    except Exception:
        if backup_conn:
            backup_conn.rollback()
        try:
            if os.path.exists(backup_path):
                os.remove(backup_path)
        except OSError:
            pass
        raise
    finally:
        if backup_conn:
            backup_conn.close()
        if source_conn:
            source_conn.close()


def buat_backup_harian_otomatis(retensi_hari=14):
    """Snapshot database lokal sekali sehari ke folder backup_harian/.

    Dipanggil saat aplikasi start dan sesudah login. Kegagalan backup
    tidak boleh menghalangi aplikasi berjalan, jadi semua error dicatat
    di log dan fungsi mengembalikan string kosong. Backup hari yang sama
    tidak ditimpa; backup lebih tua dari retensi_hari dihapus.
    """
    db_path = str(CURRENT_SESSION.get("db_name") or "database_cargo.db").strip()
    if not db_path or db_path == ":memory:":
        return ""

    sumber_path = os.path.abspath(os.path.expanduser(db_path))
    if not os.path.isfile(sumber_path):
        return ""

    folder_backup = os.path.join(os.path.dirname(sumber_path), "backup_harian")
    nama_db = os.path.splitext(os.path.basename(sumber_path))[0] or "database_cargo"
    hari_ini = datetime.now().strftime("%Y-%m-%d")
    backup_path = os.path.join(folder_backup, f"{nama_db}_{hari_ini}.sqlite3")

    try:
        os.makedirs(folder_backup, exist_ok=True)
        if not os.path.exists(backup_path):
            source_conn = None
            backup_conn = None
            try:
                source_conn = sqlite3.connect(sumber_path, timeout=20.0)
                backup_conn = sqlite3.connect(backup_path, timeout=20.0)
                source_conn.backup(backup_conn, pages=1000, sleep=0.05)
                backup_conn.commit()
                hasil = backup_conn.execute("PRAGMA integrity_check").fetchone()
                if not hasil or str(hasil[0]).lower() != "ok":
                    raise RuntimeError(f"integrity_check backup gagal: {hasil}")
            except Exception:
                if backup_conn:
                    backup_conn.rollback()
                try:
                    if os.path.exists(backup_path):
                        os.remove(backup_path)
                except OSError:
                    pass
                raise
            finally:
                if backup_conn:
                    backup_conn.close()
                if source_conn:
                    source_conn.close()
            logger.info("[BackupHarian] Snapshot dibuat: %s", backup_path)

        # Retensi: hapus backup harian yang lebih tua dari batas.
        batas = datetime.now().timestamp() - max(1, int(retensi_hari)) * 86400
        for nama_file in os.listdir(folder_backup):
            if not (nama_file.startswith(f"{nama_db}_") and nama_file.endswith(".sqlite3")):
                continue
            path_file = os.path.join(folder_backup, nama_file)
            try:
                if os.path.isfile(path_file) and os.path.getmtime(path_file) < batas:
                    os.remove(path_file)
                    logger.info("[BackupHarian] Backup lama dihapus: %s", path_file)
            except OSError:
                logger.exception("[BackupHarian] Gagal menghapus backup lama %s", path_file)
        return backup_path
    except Exception:
        logger.exception("[BackupHarian] Backup harian gagal")
        return ""


def _folder_backup_harian():
    db_path = str(CURRENT_SESSION.get("db_name") or "database_cargo.db").strip()
    if not db_path or db_path == ":memory:":
        return "", ""
    sumber_path = os.path.abspath(os.path.expanduser(db_path))
    folder = os.path.join(os.path.dirname(sumber_path), "backup_harian")
    return sumber_path, folder


def daftar_backup_harian():
    """Daftar file backup harian database aktif, terbaru dulu."""
    sumber_path, folder = _folder_backup_harian()
    if not folder or not os.path.isdir(folder):
        return []
    nama_db = os.path.splitext(os.path.basename(sumber_path))[0] or "database_cargo"
    hasil = []
    for nama_file in os.listdir(folder):
        if not (nama_file.startswith(f"{nama_db}_") and nama_file.endswith(".sqlite3")):
            continue
        path_file = os.path.join(folder, nama_file)
        if os.path.isfile(path_file):
            hasil.append({
                "path": path_file,
                "nama": nama_file,
                "ukuran": os.path.getsize(path_file),
                "mtime": os.path.getmtime(path_file),
            })
    hasil.sort(key=lambda item: item["mtime"], reverse=True)
    return hasil


def restore_backup_harian(backup_path):
    """Pulihkan database aktif dari file backup harian terpilih.

    Database aktif saat ini disimpan dulu sebagai
    ``<nama>_sebelum_restore_<timestamp>.sqlite3`` di folder yang sama,
    lalu isi backup disalin ke database aktif memakai API backup SQLite
    (aman walau file sedang terbuka). Mengembalikan path cadangan
    sebelum restore. Aplikasi wajib di-restart sesudahnya.
    """
    sumber_path, folder = _folder_backup_harian()
    if not sumber_path or not os.path.isfile(sumber_path):
        raise FileNotFoundError("Database aktif tidak ditemukan.")
    backup_path = os.path.abspath(os.path.expanduser(str(backup_path or "")))
    if os.path.dirname(backup_path) != folder or not os.path.isfile(backup_path):
        raise ValueError("File backup tidak valid atau bukan dari folder backup_harian.")
    if os.path.abspath(backup_path) == sumber_path:
        raise ValueError("File backup sama dengan database aktif.")

    nama_db = os.path.splitext(os.path.basename(sumber_path))[0] or "database_cargo"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    cadangan_path = os.path.join(
        folder, f"{nama_db}_sebelum_restore_{timestamp}.sqlite3"
    )

    # Validasi backup dulu sebelum menyentuh database aktif.
    cek_conn = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True, timeout=20.0)
    try:
        hasil = cek_conn.execute("PRAGMA integrity_check").fetchone()
        if not hasil or str(hasil[0]).lower() != "ok":
            raise RuntimeError(f"File backup rusak (integrity_check: {hasil}).")
    finally:
        cek_conn.close()

    # Cadangkan database aktif saat ini.
    aktif_conn = sqlite3.connect(sumber_path, timeout=20.0)
    cadangan_conn = sqlite3.connect(cadangan_path, timeout=20.0)
    try:
        aktif_conn.backup(cadangan_conn, pages=1000, sleep=0.05)
        cadangan_conn.commit()
    finally:
        cadangan_conn.close()
        aktif_conn.close()

    # Salin isi backup ke database aktif.
    backup_conn = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True, timeout=20.0)
    aktif_conn = sqlite3.connect(sumber_path, timeout=20.0)
    try:
        backup_conn.backup(aktif_conn, pages=1000, sleep=0.05)
        aktif_conn.commit()
    finally:
        aktif_conn.close()
        backup_conn.close()

    logger.info(
        "[BackupHarian] Restore dari %s; cadangan sebelum restore: %s",
        backup_path, cadangan_path,
    )
    return cadangan_path


def _naikkan_counter_resi_import_cursor(cursor, no_resi, data, kode_cabang):
    """Naikkan high-water counter lokal bila nomor impor cocok dengan seri aktif.

    Counter lokal disinkronkan melalui outbox yang sudah ada. Tidak ada alokasi
    nomor baru atau panggilan RPC selama proses import.
    """
    nomor = str(no_resi or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    tujuan = str(data.get("kota_tujuan") or "").strip().upper()
    wilayah = tujuan.split(" - ", 1)[0].strip() if tujuan else ""
    if not nomor or not cabang:
        return False

    try:
        suffix = str(get_setting("kode_akhiran_pajak") or "-P").strip().upper()
        nomor_dasar = nomor[:-len(suffix)] if suffix and nomor.endswith(suffix) else nomor
        match = re.fullmatch(r"(.+)-(\d+)", nomor_dasar)
        if not match:
            return False
        series = match.group(1).strip().upper()
        sequence = int(match.group(2))
        if not series or sequence < 1:
            return False

        # Utamakan seri yang benar-benar tercantum pada nomor Resi dan aktif
        # untuk cabang ini. Ini lebih andal daripada menebak prefix dari teks
        # kota tujuan, yang kadang hanya berisi nama kota tanpa provinsi.
        counter_branch = cabang
        counter_row = cursor.execute(
            """
            SELECT starting_count, padding
            FROM numbering_counters
            WHERE kode_cabang = ? AND document_type = 'RESI'
              AND UPPER(series_code) = ? AND COALESCE(aktif, 0) = 1
              AND deleted_at IS NULL
            LIMIT 1
            """,
            (counter_branch, series),
        ).fetchone()
        if counter_row:
            default_start = int(counter_row[0] or 0)
            default_padding = int(counter_row[1] or numbering_service.DEFAULT_PADDING["RESI"])
        else:
            counter_branch, configured_series, default_start, default_padding = (
                numbering_service.resolve_series(cursor, "RESI", cabang, wilayah)
            )
            if str(configured_series or "").strip().upper() != series:
                return False

        _start, current, _padding, _active = numbering_service._ensure_counter(
            cursor, counter_branch, "RESI", series, default_start, default_padding
        )
        if sequence > int(current or 0):
            cursor.execute(
                """
                UPDATE numbering_counters
                SET current_count = MAX(COALESCE(current_count, 0), ?),
                    updated_at = CURRENT_TIMESTAMP
                WHERE kode_cabang = ? AND document_type = 'RESI'
                  AND series_code = ? AND COALESCE(aktif, 0) = 1
                  AND deleted_at IS NULL
                """,
                (sequence, counter_branch, series),
            )
            return cursor.rowcount == 1
        return True
    except Exception:
        logger.exception(
            "[Import Resi] Gagal menyesuaikan counter untuk nomor %s; seluruh batch harus dibatalkan.",
            nomor,
        )
        raise


def impor_transaksi_resi_batch(
    records,
    kode_cabang,
    *,
    progress=None,
    cancelled=None,
):
    """Tambahkan banyak Resi baru secara atomic melalui jalur simpan resmi.

    Record yang telah ada tidak diubah. Jika satu operasi insert gagal atau
    worker dibatalkan, seluruh batch di-rollback sehingga tidak ada import
    setengah jalan.
    """
    progress = progress or (lambda *_args: None)
    cancelled = cancelled or (lambda: False)
    cabang = str(kode_cabang or "").strip().upper()
    items = list(records or [])
    if not cabang:
        raise ValueError("Kode cabang aktif tidak tersedia.")
    if not items:
        return {
            "cancelled": False,
            "imported": 0,
            "skipped_existing": 0,
            "skipped_conflict": 0,
            "backup_path": "",
            "counter_updated": 0,
            "counter_not_updated": 0,
        }

    _pastikan_boleh_tulis_cabang(cabang)
    for index, data in enumerate(items, start=1):
        if not isinstance(data, dict):
            raise ValueError(f"Data Resi pada urutan {index} tidak valid.")
        nomor = str(data.get("no_resi") or "").strip().upper()
        tanggal = str(data.get("tanggal_masuk") or "").strip()
        if not nomor:
            raise ValueError(f"Nomor Resi pada urutan {index} kosong.")
        if not tanggal:
            raise ValueError(f"Tanggal masuk Resi {nomor} kosong.")

    # Pemeriksaan awal menghindari backup penuh bila semua nomor ternyata
    # sudah ada. Pemeriksaan yang sama tetap diulang di dalam write-lock.
    kandidat_baru = 0
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        nomor_diproses = set()
        for data in items:
            nomor = str(data.get("no_resi") or "").strip().upper()
            if nomor in nomor_diproses:
                continue
            nomor_diproses.add(nomor)
            existing = cursor.execute(
                "SELECT kode_cabang FROM data_resi WHERE UPPER(TRIM(no_resi)) = ? LIMIT 1",
                (nomor,),
            ).fetchone()
            if existing:
                continue
            if _cari_varian_resi_lokal_cursor(cursor, nomor, cabang):
                continue
            kandidat_baru += 1
    finally:
        conn.close()

    if cancelled():
        return {
            "cancelled": True,
            "imported": 0,
            "skipped_existing": 0,
            "skipped_conflict": 0,
            "backup_path": "",
            "counter_updated": 0,
            "counter_not_updated": 0,
        }

    backup_path = _buat_backup_db_sebelum_import_resi() if kandidat_baru else ""

    conn = None
    imported = 0
    skipped_existing = 0
    skipped_conflict = 0
    counter_updated = 0
    counter_not_updated = 0
    nomor_diproses = set()
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        total = len(items)
        for index, source_data in enumerate(items, start=1):
            if cancelled():
                conn.rollback()
                return {
                    "cancelled": True,
                    "imported": 0,
                    "skipped_existing": skipped_existing,
                    "skipped_conflict": skipped_conflict,
                    "backup_path": backup_path,
                    "counter_updated": 0,
                    "counter_not_updated": 0,
                }

            data = dict(source_data)
            nomor = str(data.get("no_resi") or "").strip().upper()
            if nomor in nomor_diproses:
                skipped_existing += 1
                continue
            nomor_diproses.add(nomor)

            existing = cursor.execute(
                "SELECT kode_cabang FROM data_resi WHERE UPPER(TRIM(no_resi)) = ? LIMIT 1",
                (nomor,),
            ).fetchone()
            if existing:
                existing_branch = str(existing[0] or "").strip().upper()
                if existing_branch == cabang:
                    skipped_existing += 1
                else:
                    skipped_conflict += 1
                continue

            variants = _cari_varian_resi_lokal_cursor(cursor, nomor, cabang)
            if variants:
                skipped_conflict += 1
                continue

            data["kode_cabang"] = cabang
            data["no_resi"] = nomor
            data["jenis_pajak"] = (
                str(data.get("jenis_pajak") or "NONPAJAK").strip().upper()
                or "NONPAJAK"
            )
            data["pembayaran"] = normalisasi_metode_pembayaran(
                data.get("pembayaran"), default=""
            )
            data["rincian"] = list(data.get("rincian") or [])
            data["rincian_json"] = json.dumps(
                data["rincian"], ensure_ascii=False
            )

            _insert_resi_baru(cursor, data, nomor, cabang)
            _ganti_rincian_resi(cursor, nomor, data)
            _upsert_master_pengirim_resi(cursor, data, cabang)
            _upsert_master_penerima_resi(cursor, data, cabang)

            if _naikkan_counter_resi_import_cursor(cursor, nomor, data, cabang):
                counter_updated += 1
            else:
                counter_not_updated += 1
            imported += 1
            progress(index, total, f"Mengimpor Resi {index}/{total}: {nomor}")

        if cancelled():
            conn.rollback()
            return {
                "cancelled": True,
                "imported": 0,
                "skipped_existing": skipped_existing,
                "skipped_conflict": skipped_conflict,
                "backup_path": backup_path,
                "counter_updated": 0,
                "counter_not_updated": 0,
            }

        conn.commit()
        return {
            "cancelled": False,
            "imported": imported,
            "skipped_existing": skipped_existing,
            "skipped_conflict": skipped_conflict,
            "backup_path": backup_path,
            "counter_updated": counter_updated,
            "counter_not_updated": counter_not_updated,
        }
    except Exception:
        _rollback(conn)
        raise
    finally:
        _close(conn)

def _terapkan_operasi_detail_resi_cursor(cursor, no_resi, operations):
    """Terapkan perubahan detail terpilih dengan mempertahankan ID_DETAIL lama."""
    nomor = str(no_resi or "").strip().upper()
    operations = operations or {}
    updater = _audit_actor_values()
    creator = _audit_actor_values()

    for entry in operations.get("update") or []:
        detail_id = int(entry.get("id_detail") or 0)
        item = dict(entry.get("item") or {})
        if detail_id < 1 or not str(item.get("nama") or "").strip():
            raise ValueError(f"Perubahan detail Resi {nomor} tidak valid.")
        cursor.execute(
            """
            UPDATE data_resi_detail
            SET nama_barang = ?, koli = ?, berat = ?, cbm = ?,
                sync_id = COALESCE(NULLIF(sync_id, ''), ?),
                updated_by_user_id = ?, updated_by_username = ?, updated_by_name = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id_detail = ? AND no_resi = ? AND deleted_at IS NULL
            """,
            (
                str(item.get("nama") or "").strip().upper(),
                str(item.get("qty") or "").strip(),
                float(item.get("berat") or 0),
                float(item.get("cbm") or 0),
                str(uuid.uuid4()), *updater, detail_id, nomor,
            ),
        )
        if cursor.rowcount != 1:
            raise KesalahanTransaksiResi(
                KODE_RESI_KONFLIK,
                f"Detail {detail_id} pada Resi {nomor} berubah atau tidak lagi aktif. Preview ulang sebelum import.",
            )

    for detail_id_raw in operations.get("delete") or []:
        detail_id = int(detail_id_raw or 0)
        if detail_id < 1:
            raise ValueError(f"ID_DETAIL untuk penghapusan Resi {nomor} tidak valid.")
        cursor.execute(
            """
            UPDATE data_resi_detail
            SET deleted_at = CURRENT_TIMESTAMP,
                updated_by_user_id = ?, updated_by_username = ?, updated_by_name = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id_detail = ? AND no_resi = ? AND deleted_at IS NULL
            """,
            (*updater, detail_id, nomor),
        )
        if cursor.rowcount != 1:
            raise KesalahanTransaksiResi(
                KODE_RESI_KONFLIK,
                f"Detail {detail_id} pada Resi {nomor} sudah berubah atau dihapus. Preview ulang sebelum import.",
            )

    for item_raw in operations.get("add") or []:
        item = dict(item_raw or {})
        nama = str(item.get("nama") or "").strip().upper()
        if not nama:
            raise ValueError(f"Nama barang baru pada Resi {nomor} wajib diisi.")
        row = cursor.execute(
            "SELECT COALESCE(MAX(urutan), 0) FROM data_resi_detail WHERE no_resi = ?",
            (nomor,),
        ).fetchone()
        urutan = int(row[0] or 0) + 1
        cursor.execute(
            """
            INSERT INTO data_resi_detail (
                no_resi, urutan, nama_barang, koli, berat, cbm, sync_id,
                created_by_user_id, created_by_username, created_by_name,
                updated_by_user_id, updated_by_username, updated_by_name,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                nomor, urutan, nama, str(item.get("qty") or "").strip(),
                float(item.get("berat") or 0), float(item.get("cbm") or 0),
                str(uuid.uuid4()), *creator, *updater,
            ),
        )

    if operations.get("delete"):
        active_count = cursor.execute(
            "SELECT COUNT(*) FROM data_resi_detail WHERE no_resi = ? AND deleted_at IS NULL",
            (nomor,),
        ).fetchone()[0]
        if int(active_count or 0) < 1:
            raise ValueError(
                f"Resi {nomor} harus memiliki minimal satu detail barang aktif. "
                "Penghapusan seluruh detail dibatalkan."
            )


def _update_transaksi_resi_cursor(
    cursor, data, no_resi_lama, no_resi_baru, kode_cabang, jenis_pajak, *,
    detail_operations=None, audit_source="TAB_RESI",
):
    """Jalankan isi transaksi edit Resi memakai cursor aktif."""
    if str(audit_source or "").strip().upper() == "MANIFEST_PENAGIHAN":
        try:
            _pastikan_boleh_kelola_penagihan()
        except PermissionError:
            return None, None, KesalahanTransaksiResi(
                KODE_DB_ERROR,
                "Penagihan hanya dapat dikelola oleh Admin Pusat Surabaya.",
            )

    row_lama = cursor.execute(
        """
        SELECT penerima, revision, pembayaran, tanggal_pembayaran_resi
        FROM data_resi
        WHERE no_resi = ? AND kode_cabang = ?
        LIMIT 1
        """,
        (no_resi_lama, kode_cabang),
    ).fetchone()
    if row_lama is None:
        return None, None, KesalahanTransaksiResi(
            KODE_DB_ERROR,
            f"Resi {no_resi_lama} tidak ditemukan pada cabang {kode_cabang}.",
        )

    revision_db = int(row_lama[1] or 0)
    snapshot_audit_lama = _snapshot_resi_untuk_audit(
        cursor, no_resi_lama, kode_cabang
    )
    revision_diharapkan = data.get("revision")
    if revision_diharapkan is not None:
        try:
            revision_diharapkan = int(revision_diharapkan)
        except (TypeError, ValueError):
            return None, None, KesalahanTransaksiResi(
                KODE_DB_ERROR, "Revision Resi tidak valid."
            )
        if revision_db != revision_diharapkan:
            return None, None, KesalahanTransaksiResi(
                KODE_RESI_KONFLIK,
                "Data Resi telah berubah dari modul lain. Muat ulang data sebelum menyimpan.",
            )

    no_resi = no_resi_lama
    if no_resi_baru != no_resi_lama:
        no_resi = _rename_resi_aman(
            cursor, no_resi_lama, no_resi_baru, kode_cabang
        )

    metode_pembayaran_baru = normalisasi_metode_pembayaran(
        data.get("pembayaran"), default=""
    )
    metode_pembayaran_lama = normalisasi_metode_pembayaran(
        row_lama[2], default=""
    )
    tanggal_pembayaran_lama = str(row_lama[3] or "").strip() or None
    if metode_pembayaran_baru == "CASH":
        tanggal_pembayaran_baru = (
            tanggal_pembayaran_lama
            if metode_pembayaran_lama == "CASH" and tanggal_pembayaran_lama
            else datetime.now().strftime("%Y-%m-%d")
        )
    elif metode_pembayaran_baru == "TF (RESI)":
        tanggal_pembayaran_baru = (
            tanggal_pembayaran_lama
            if metode_pembayaran_lama == "TF (RESI)" else None
        )
    else:
        tanggal_pembayaran_baru = None

    cursor.execute(
        """
        UPDATE data_resi
        SET tanggal_masuk = ?,
            pengirim = ?, hp_pengirim = ?, alamat_pengirim = ?, kota_asal = ?,
            penerima = ?, hp_penerima = ?, alamat_penerima = ?, kota_tujuan = ?,
            ongkir_per_kg = ?, ongkir_per_cbm = ?, subtotal_ongkir = ?,
            jenis_pajak = ?, total_ongkir = ?,
            pembayaran = ?, tanggal_pembayaran_resi = ?,
            is_synced = 0, revision = revision + 1,
            updated_at = CURRENT_TIMESTAMP
        WHERE no_resi = ? AND kode_cabang = ?
        """,
        (
            data.get("tanggal_masuk"),
            str(data.get("pengirim", "")).strip().upper(),
            str(data.get("hp_pengirim", "")).strip(),
            str(data.get("alamat_pengirim", "")).strip().upper(),
            str(data.get("kota_asal", "")).strip().upper(),
            str(data.get("penerima", "")).strip().upper(),
            str(data.get("hp_penerima", "")).strip(),
            str(data.get("alamat_penerima", "")).strip().upper(),
            str(data.get("kota_tujuan", "")).strip().upper(),
            data.get("ongkir_per_kg", 0),
            data.get("ongkir_per_cbm", 0),
            data.get("subtotal_ongkir", 0),
            jenis_pajak,
            data.get("total_ongkir", 0),
            metode_pembayaran_baru,
            tanggal_pembayaran_baru,
            no_resi,
            kode_cabang,
        ),
    )
    if cursor.rowcount == 0:
        return None, None, KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Resi {no_resi} tidak berhasil diperbarui."
        )

    if detail_operations is None:
        _ganti_rincian_resi(cursor, no_resi, data)
    else:
        _terapkan_operasi_detail_resi_cursor(cursor, no_resi, detail_operations)
    _upsert_master_pengirim_resi(cursor, data, kode_cabang)
    _upsert_master_penerima_resi(cursor, data, kode_cabang)

    penerima_lama = str(row_lama[0] or "").strip().upper()
    penerima_baru = str(data.get("penerima", "") or "").strip().upper()
    if penerima_lama and penerima_lama != penerima_baru:
        _refresh_total_transaksi_master_penerima(cursor, penerima_lama, kode_cabang)
    if penerima_baru:
        _refresh_total_transaksi_master_penerima(cursor, penerima_baru, kode_cabang)

    snapshot_audit_baru = _snapshot_resi_untuk_audit(cursor, no_resi, kode_cabang)
    _catat_audit_resi(
        cursor,
        kode_cabang=kode_cabang,
        no_resi_lama=no_resi_lama,
        no_resi_baru=no_resi,
        sumber=audit_source,
        snapshot_lama=snapshot_audit_lama,
        snapshot_baru=snapshot_audit_baru,
    )
    return no_resi, revision_db, None

def update_transaksi_resi(data):
    """Perbarui data input Resi dan suffix pajaknya secara atomic."""

    no_resi_lama = str(
        data.get("no_resi_lama") or data.get("no_resi") or ""
    ).strip().upper()
    kode_cabang = str(
        data.get("kode_cabang") or CURRENT_SESSION.get("kode_cabang") or ""
    ).strip().upper()
    jenis_pajak = (
        str(data.get("jenis_pajak", "NONPAJAK")).strip().upper() or "NONPAJAK"
    )
    no_resi_baru = sesuaikan_nomor_resi_dengan_pajak(no_resi_lama, jenis_pajak)

    if not kode_cabang:
        return False, KesalahanTransaksiResi(
            KODE_DB_ERROR, "Kode cabang tidak boleh kosong."
        )
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, KesalahanTransaksiResi(KODE_DB_ERROR, str(exc))

    if not no_resi_lama:
        return False, KesalahanTransaksiResi(
            KODE_DB_ERROR, "Nomor resi tidak boleh kosong."
        )
    if not no_resi_baru:
        return False, KesalahanTransaksiResi(
            KODE_DB_ERROR, "Nomor resi hasil edit tidak valid."
        )

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        no_resi, revision_db, error = _update_transaksi_resi_cursor(
            cursor,
            data,
            no_resi_lama,
            no_resi_baru,
            kode_cabang,
            jenis_pajak,
        )
        if error is not None:
            conn.rollback()
            return False, error

        conn.commit()
        data["no_resi"] = no_resi
        data["revision"] = revision_db + 1
        return True, ""
    except KesalahanTransaksiResi as exc:
        _rollback(conn)
        return False, exc
    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        message = str(exc)
        if (
            "data_resi.no_resi" in message
            or "UNIQUE constraint failed: data_resi.no_resi" in message
        ):
            return False, KesalahanTransaksiResi(
                KODE_RESI_DUPLIKAT,
                f"Nomor resi {no_resi_baru} sudah ada di database.",
            )
        logger.exception("IntegrityError saat memperbarui transaksi resi")
        return False, KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Gagal memperbarui karena aturan database: {message}"
        )
    except Exception as exc:
        _rollback(conn)
        logger.exception("Gagal memperbarui transaksi resi")
        return False, KesalahanTransaksiResi(
            KODE_DB_ERROR, f"Gagal memperbarui resi: {exc}"
        )
    finally:
        _close(conn)

# ==============================================================================

def impor_transaksi_resi_smart_merge_batch(
    records_new,
    records_update,
    kode_cabang,
    *,
    progress=None,
    cancelled=None,
):
    """Impor Resi baru dan update terpilih secara atomic.

    Update memakai revision check dan helper edit Resi existing. Detail lama
    diperbarui/dihapus berdasarkan ID_DETAIL agar identitas sync tidak berubah.
    Jika database berubah setelah preview, seluruh batch dibatalkan.
    """
    progress = progress or (lambda *_args: None)
    cancelled = cancelled or (lambda: False)
    cabang = str(kode_cabang or "").strip().upper()
    new_items = [dict(item or {}) for item in (records_new or [])]
    update_items = [dict(item or {}) for item in (records_update or [])]
    if not cabang:
        raise ValueError("Kode cabang aktif tidak tersedia.")
    if not new_items and not update_items:
        return {
            "cancelled": False, "imported": 0, "updated": 0,
            "details_updated": 0, "details_added": 0, "details_deleted": 0,
            "backup_path": "", "counter_updated": 0, "counter_not_updated": 0,
        }

    _pastikan_boleh_tulis_cabang(cabang)
    allowed_header_fields = {
        "tanggal_masuk", "pengirim", "hp_pengirim", "alamat_pengirim",
        "kota_asal", "penerima", "hp_penerima", "alamat_penerima",
        "kota_tujuan", "ongkir_per_kg", "ongkir_per_cbm",
        "subtotal_ongkir", "total_ongkir", "pembayaran",
    }
    seen_numbers = set()
    for index, data in enumerate(new_items, start=1):
        number = str(data.get("no_resi") or "").strip().upper()
        if not number or not str(data.get("tanggal_masuk") or "").strip():
            raise ValueError(f"Nomor dan tanggal Resi pada data baru urutan {index} wajib diisi.")
        if number in seen_numbers:
            raise ValueError(f"Nomor Resi {number} muncul lebih dari sekali dalam rencana import.")
        seen_numbers.add(number)
        if not list(data.get("rincian") or []):
            raise ValueError(f"Resi baru {number} wajib memiliki minimal satu detail barang.")

    for index, plan in enumerate(update_items, start=1):
        number = str(plan.get("no_resi") or "").strip().upper()
        if not number:
            raise ValueError(f"Nomor Resi pada rencana update urutan {index} kosong.")
        if number in seen_numbers:
            raise ValueError(f"Nomor Resi {number} tercantum lebih dari sekali dalam rencana import.")
        seen_numbers.add(number)
        try:
            int(plan.get("expected_revision"))
        except (TypeError, ValueError):
            raise ValueError(f"Revision Resi {number} tidak valid.")
        updates = dict(plan.get("header_updates") or {})
        unexpected = set(updates).difference(allowed_header_fields)
        if unexpected:
            raise ValueError(
                f"Field update tidak diizinkan pada Resi {number}: {', '.join(sorted(unexpected))}."
            )
        ops = plan.get("detail_ops") or {}
        if not isinstance(ops, dict):
            raise ValueError(f"Operasi detail Resi {number} tidak valid.")
        for key in ("update", "add", "delete"):
            if not isinstance(ops.get(key, []), list):
                raise ValueError(f"Daftar operasi detail {key} pada Resi {number} tidak valid.")

    if cancelled():
        return {
            "cancelled": True, "imported": 0, "updated": 0,
            "details_updated": 0, "details_added": 0, "details_deleted": 0,
            "backup_path": "", "counter_updated": 0, "counter_not_updated": 0,
        }

    backup_path = _buat_backup_db_sebelum_import_resi()
    conn = None
    imported = 0
    updated = 0
    details_updated = 0
    details_added = 0
    details_deleted = 0
    counter_updated = 0
    counter_not_updated = 0
    total = len(new_items) + len(update_items)
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        sequence = 0
        for source_data in new_items:
            sequence += 1
            if cancelled():
                conn.rollback()
                return {
                    "cancelled": True, "imported": 0, "updated": 0,
                    "details_updated": 0, "details_added": 0, "details_deleted": 0,
                    "backup_path": backup_path, "counter_updated": 0,
                    "counter_not_updated": 0,
                }

            data = dict(source_data)
            number = str(data.get("no_resi") or "").strip().upper()
            existing = cursor.execute(
                "SELECT kode_cabang, deleted_at FROM data_resi WHERE UPPER(TRIM(no_resi)) = ? LIMIT 1",
                (number,),
            ).fetchone()
            if existing:
                raise KesalahanTransaksiResi(
                    KODE_RESI_KONFLIK,
                    f"Resi baru {number} sudah muncul di database sejak preview. Seluruh import dibatalkan; jalankan preview kembali.",
                )
            variants = _cari_varian_resi_lokal_cursor(cursor, number, cabang)
            if variants:
                raise KesalahanTransaksiResi(
                    KODE_RESI_KONFLIK,
                    f"Nomor dasar Resi {number} sudah dipakai varian lain: {', '.join(variants)}. Seluruh import dibatalkan.",
                )

            data["kode_cabang"] = cabang
            data["no_resi"] = number
            data["jenis_pajak"] = (
                str(data.get("jenis_pajak") or "NONPAJAK").strip().upper() or "NONPAJAK"
            )
            data["pembayaran"] = normalisasi_metode_pembayaran(
                data.get("pembayaran"), default=""
            )
            data["rincian"] = list(data.get("rincian") or [])
            if not data["rincian"]:
                raise ValueError(f"Resi baru {number} tidak memiliki detail barang.")
            data["rincian_json"] = json.dumps(data["rincian"], ensure_ascii=False)

            _insert_resi_baru(cursor, data, number, cabang)
            _ganti_rincian_resi(cursor, number, data)
            _upsert_master_pengirim_resi(cursor, data, cabang)
            _upsert_master_penerima_resi(cursor, data, cabang)
            if _naikkan_counter_resi_import_cursor(cursor, number, data, cabang):
                counter_updated += 1
            else:
                counter_not_updated += 1
            imported += 1
            progress(sequence, total, f"Menambahkan Resi {number} ({sequence}/{total})...")

        for plan in update_items:
            sequence += 1
            if cancelled():
                conn.rollback()
                return {
                    "cancelled": True, "imported": 0, "updated": 0,
                    "details_updated": 0, "details_added": 0, "details_deleted": 0,
                    "backup_path": backup_path, "counter_updated": 0,
                    "counter_not_updated": 0,
                }

            number = str(plan.get("no_resi") or "").strip().upper()
            row = cursor.execute(
                "SELECT * FROM data_resi WHERE UPPER(TRIM(no_resi)) = ? LIMIT 1",
                (number,),
            ).fetchone()
            if row is None or str(row["kode_cabang"] or "").strip().upper() != cabang or str(row["deleted_at"] or "").strip():
                raise KesalahanTransaksiResi(
                    KODE_RESI_KONFLIK,
                    f"Resi {number} tidak lagi aktif pada cabang {cabang}. Seluruh import dibatalkan; jalankan preview kembali.",
                )
            expected_revision = int(plan.get("expected_revision"))
            current_revision = int(row["revision"] or 0)
            if current_revision != expected_revision:
                raise KesalahanTransaksiResi(
                    KODE_RESI_KONFLIK,
                    f"Resi {number} berubah setelah preview (revision {expected_revision} menjadi {current_revision}). Seluruh import dibatalkan; jalankan preview kembali.",
                )

            data = dict(row)
            data.update(dict(plan.get("header_updates") or {}))
            data["no_resi"] = number
            data["kode_cabang"] = cabang
            data["revision"] = expected_revision
            data["rincian"] = _ambil_rincian_resi_cursor(cursor, number)
            data["rincian_json"] = json.dumps(data["rincian"], ensure_ascii=False)
            ops = plan.get("detail_ops") or {"update": [], "add": [], "delete": []}
            jenis_pajak = str(row["jenis_pajak"] or "NONPAJAK").strip().upper()
            _updated_number, _old_revision, error = _update_transaksi_resi_cursor(
                cursor,
                data,
                number,
                number,
                cabang,
                jenis_pajak,
                detail_operations=ops,
                audit_source="IMPORT_RESI",
            )
            if error is not None:
                raise error

            updated += 1
            details_updated += len(ops.get("update") or [])
            details_added += len(ops.get("add") or [])
            details_deleted += len(ops.get("delete") or [])
            progress(sequence, total, f"Memperbarui Resi {number} ({sequence}/{total})...")

        if cancelled():
            conn.rollback()
            return {
                "cancelled": True, "imported": 0, "updated": 0,
                "details_updated": 0, "details_added": 0, "details_deleted": 0,
                "backup_path": backup_path, "counter_updated": 0,
                "counter_not_updated": 0,
            }

        conn.commit()
        return {
            "cancelled": False,
            "imported": imported,
            "updated": updated,
            "details_updated": details_updated,
            "details_added": details_added,
            "details_deleted": details_deleted,
            "backup_path": backup_path,
            "counter_updated": counter_updated,
            "counter_not_updated": counter_not_updated,
        }
    except Exception:
        _rollback(conn)
        raise
    finally:
        _close(conn)

# 04. BUKU GUDANG — MONITORING RESI MASUK & KELUAR
# ==============================================================================

class BukuGudangFilter:
    """Nama field filter resmi untuk komunikasi UI dan database Buku Gudang."""

    NO_RESI = "no_resi"
    TANGGAL_MASUK = "tanggal_masuk"
    TANGGAL_KELUAR = "tanggal_keluar"
    STATUS_RESI = "status_resi"
    TRUK = "truk"
    PENGIRIM = "pengirim"
    KOTA_ASAL = "kota_asal"
    PENERIMA = "penerima"
    KOTA_TUJUAN = "kota_tujuan"
    NAMA_BARANG = "nama_barang"
    KOLI = "koli"
    BERAT = "berat"
    CBM = "cbm"
    ONGKIR = "ongkir"
    PEMBAYARAN = "pembayaran"
    KETERANGAN = "keterangan"
    BULAN = "bulan"


BUKU_GUDANG_SQL_FILTER_MAPPING = {
    BukuGudangFilter.NO_RESI: "r.no_resi",
    BukuGudangFilter.TANGGAL_MASUK: "r.tanggal_masuk",
    BukuGudangFilter.TANGGAL_KELUAR: "r.tanggal_keluar",
    BukuGudangFilter.STATUS_RESI: "r.status_resi",
    BukuGudangFilter.TRUK: "r.truk",
    BukuGudangFilter.PENGIRIM: "r.pengirim",
    BukuGudangFilter.KOTA_ASAL: "r.kota_asal",
    BukuGudangFilter.PENERIMA: "r.penerima",
    BukuGudangFilter.KOTA_TUJUAN: "r.kota_tujuan",
    BukuGudangFilter.NAMA_BARANG: "COALESCE(d.nama_barang, '')",
    BukuGudangFilter.KOLI: "COALESCE(d.koli, '')",
    BukuGudangFilter.BERAT: "COALESCE(d.berat, 0)",
    BukuGudangFilter.CBM: "COALESCE(d.cbm, 0)",
    BukuGudangFilter.ONGKIR: "r.total_ongkir",
    BukuGudangFilter.PEMBAYARAN: "CASE WHEN UPPER(TRIM(COALESCE(r.pembayaran, ''))) IN ('TF / INVOICE', 'TF/INVOICE') THEN 'TF (INVOICE)' ELSE UPPER(TRIM(COALESCE(r.pembayaran, ''))) END",
    BukuGudangFilter.KETERANGAN: "r.ket_buku_gudang",
}


def _normalisasi_filter_bulan(value):
    if value in (None, ""):
        return []

    sumber = value if isinstance(value, (list, tuple, set, frozenset)) else (value,)
    hasil = []
    for item in sumber:
        try:
            nomor = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= nomor <= 12 and nomor not in hasil:
            hasil.append(nomor)
    return sorted(hasil)

def _ambil_peta_status_penagihan_batch(no_resi_list):
    """Baca status terbaru secara batch setiap reload, tanpa cache lintas edit."""
    daftar = list(dict.fromkeys(
        str(no_resi or "").strip().upper()
        for no_resi in (no_resi_list or [])
        if str(no_resi or "").strip()
    ))
    if not daftar:
        return {}

    hasil = {}
    conn = None
    try:
        conn = get_db_connection()
        # Batasi parameter IN agar ekspor seluruh wilayah tidak melewati
        # batas variabel SQLite ketika satu bulan berisi banyak Resi.
        ukuran_batch = 500
        for awal in range(0, len(daftar), ukuran_batch):
            batch = daftar[awal:awal + ukuran_batch]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"""
                SELECT h.no_invoice, h.status, h.tanggal, h.created_at, ir.no_resi
                FROM invoice_resi ir
                INNER JOIN invoice_header h ON h.no_invoice = ir.no_invoice
                WHERE ir.no_resi COLLATE NOCASE IN ({placeholders})
                  AND UPPER(COALESCE(h.status, '')) <> 'BATAL'
                ORDER BY h.updated_at DESC, h.id DESC
                """,
                batch,
            ).fetchall()

            for no_invoice, status, tanggal, created_at, no_resi in rows:
                key = str(no_resi or "").strip().upper()
                if key and key not in hasil:
                    hasil[key] = {
                        "no_invoice": str(no_invoice or "").strip().upper(),
                        "status": str(status or "").strip().upper(),
                        "tanggal": str(tanggal or "").strip(),
                        "created_at": str(created_at or "").strip(),
                        "jumlah_invoice": 1,
                    }

        for key in daftar:
            value = hasil.get(key, {
                "no_invoice": "",
                "status": "",
                "tanggal": "",
                "created_at": "",
                "jumlah_invoice": 0,
            })
            hasil[key] = value

        return hasil
    except sqlite3.Error as exc:
        logger.error("[Invoice] Gagal membangun status penagihan Buku Gudang: %s", exc)
        return {}
    finally:
        _close(conn)


def ambil_fingerprint_data_buku_gudang(kode_cabang, wilayah, tahun_terpilih):
    """Baca fingerprint murah untuk memvalidasi cache Buku Gudang.

    Fingerprint mencakup seluruh sumber tampilan Buku Gudang:
    - data_resi dan data_resi_detail untuk cabang/wilayah/tahun terkait;
    - manifest yang direferensikan oleh resi tersebut (metadata nama kapal);
    - invoice yang terhubung ke resi tersebut (status penagihan).

    Fungsi ini tidak mengubah database dan tidak menyimpan cache global. Ia
    sengaja dipanggil saat cache wilayah akan digunakan kembali, bukan pada
    setiap repaint atau scroll tabel.
    """
    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return None
    wilayah = str(wilayah or "")
    tahun = str(tahun_terpilih or "").strip()
    pola_wilayah = f"%{wilayah}%"

    filter_tahun = "r.tanggal_masuk LIKE ?"
    params_tahun = (f"{tahun}%",)
    if len(tahun) == 4 and tahun.isdigit():
        filter_tahun = "r.tanggal_masuk >= ? AND r.tanggal_masuk < ?"
        tahun_int = int(tahun)
        params_tahun = (f"{tahun_int:04d}-01-01", f"{tahun_int + 1:04d}-01-01")

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        resi = cursor.execute(
            f"""
            SELECT COUNT(*),
                   COALESCE(MAX(r.updated_at), ''),
                   COALESCE(SUM(COALESCE(r.revision, 0)), 0),
                   COALESCE(MAX(r.rowid), 0)
            FROM data_resi AS r
            WHERE r.kode_cabang = ?
              AND r.kota_tujuan LIKE ?
              AND {filter_tahun}
            """,
            (cabang, pola_wilayah, *params_tahun),
        ).fetchone()

        detail = cursor.execute(
            f"""
            SELECT COUNT(*),
                   COALESCE(MAX(d.updated_at), ''),
                   COALESCE(MAX(d.rowid), 0),
                   COALESCE(SUM(LENGTH(COALESCE(d.nama_barang, ''))), 0),
                   COALESCE(SUM(LENGTH(COALESCE(d.koli, ''))), 0),
                   COALESCE(SUM(CAST(COALESCE(d.berat, 0) AS REAL)), 0),
                   COALESCE(SUM(CAST(COALESCE(d.cbm, 0) AS REAL)), 0)
            FROM data_resi_detail AS d
            INNER JOIN data_resi AS r ON r.no_resi = d.no_resi
            WHERE r.kode_cabang = ?
              AND r.kota_tujuan LIKE ?
              AND {filter_tahun}
              AND d.deleted_at IS NULL
            """,
            (cabang, pola_wilayah, *params_tahun),
        ).fetchone()

        manifest = cursor.execute(
            f"""
            SELECT COUNT(*),
                   COALESCE(MAX(m.updated_at), ''),
                   COALESCE(MAX(m.id_manifest), ''),
                   COALESCE(MAX(m.nama_kapal), '')
            FROM manifest AS m
            WHERE m.kode_cabang = ?
              AND EXISTS (
                  SELECT 1
                  FROM data_resi AS r
                  WHERE r.no_manifest = m.id_manifest
                    AND r.kode_cabang = ?
                    AND r.kota_tujuan LIKE ?
                    AND {filter_tahun}
              )
            """,
            (cabang, cabang, pola_wilayah, *params_tahun),
        ).fetchone()

        invoice = cursor.execute(
            f"""
            SELECT COUNT(*),
                   COALESCE(MAX(h.updated_at), ''),
                   COALESCE(MAX(ir.created_at), ''),
                   COALESCE(SUM(CASE WHEN UPPER(COALESCE(h.status, '')) = 'LUNAS'
                                     THEN h.id ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN UPPER(COALESCE(h.status, '')) = 'MACET'
                                     THEN h.id ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN UPPER(COALESCE(h.status, '')) NOT IN ('LUNAS', 'MACET')
                                     THEN h.id ELSE 0 END), 0)
            FROM invoice_resi AS ir
            INNER JOIN invoice_header AS h ON h.no_invoice = ir.no_invoice
            WHERE (ir.kode_cabang = ? OR ir.kode_cabang IS NULL)
              AND UPPER(COALESCE(h.status, '')) <> 'BATAL'
              AND EXISTS (
                  SELECT 1
                  FROM data_resi AS r
                  WHERE r.no_resi = ir.no_resi
                    AND r.kode_cabang = ?
                    AND r.kota_tujuan LIKE ?
                    AND {filter_tahun}
              )
            """,
            (cabang, cabang, pola_wilayah, *params_tahun),
        ).fetchone()

        return (
            tuple(resi or ()),
            tuple(detail or ()),
            tuple(manifest or ()),
            tuple(invoice or ()),
        )
    except sqlite3.Error as exc:
        logger.warning(
            "[Buku Gudang] Gagal memeriksa fingerprint data %s/%s/%s: %s",
            cabang, wilayah, tahun, exc,
        )
        return None
    finally:
        _close(conn)


def ambil_data_buku_gudang(kode_cabang, wilayah, tahun_terpilih, filters=None):
    """Ambil data Buku Gudang grouped multi-row dan metadata status invoice.

    Metadata invoice tetap disertakan untuk mempertahankan pewarnaan status
    baris pada UI. Filter tampilan tidak lagi mencakup status penagihan.
    """

    incoming_filters = dict(filters or {})
    bulan_terpilih = incoming_filters.pop(BukuGudangFilter.BULAN, None)

    unknown_filters = set(incoming_filters) - set(BUKU_GUDANG_SQL_FILTER_MAPPING)
    if unknown_filters:
        nama_filter = ", ".join(sorted(str(key) for key in unknown_filters))
        raise ValueError(f"Key filter Buku Gudang tidak dikenal: {nama_filter}")

    bulan_pilihan = _normalisasi_filter_bulan(bulan_terpilih)

    query = """
        SELECT r.no_resi, r.tanggal_masuk, r.tanggal_keluar, r.status_resi, r.truk,
               r.pengirim, r.kota_asal, r.penerima, r.kota_tujuan,
               COALESCE(d.nama_barang, ''),
               COALESCE(d.koli, ''), COALESCE(d.berat, 0),
               COALESCE(d.cbm, 0), r.total_ongkir, r.pembayaran,
               r.ket_buku_gudang, d.id_detail, COALESCE(d.urutan, 1),
               r.revision
        FROM data_resi r
        LEFT JOIN data_resi_detail d
          ON d.no_resi = r.no_resi AND d.deleted_at IS NULL
        WHERE r.kode_cabang = ?
    """
    params = [kode_cabang]
    # Wildcard wilayah hanya dipakai untuk permintaan semua wilayah (misalnya
    # ekspor tahunan). Tanpa pembatas ini, Resi dengan kota_tujuan NULL/kosong
    # ikut terlewat oleh ekspresi LIKE meskipun ekspor meminta seluruh data.
    wilayah_filter = str(wilayah or "").strip()
    if wilayah_filter:
        query += " AND r.kota_tujuan LIKE ?"
        params.append(f"%{wilayah_filter}%")

    # Bentuk rentang tanggal ISO memungkinkan SQLite memakai kedua kolom
    # index (kode_cabang, tanggal_masuk). LIKE 'YYYY%' pada kolom BINARY
    # cenderung hanya memakai bagian kode_cabang dari index.
    tahun_teks = str(tahun_terpilih or "").strip()
    if len(tahun_teks) == 4 and tahun_teks.isdigit():
        tahun_int = int(tahun_teks)
        query += " AND r.tanggal_masuk >= ? AND r.tanggal_masuk < ?"
        params.extend((f"{tahun_int:04d}-01-01", f"{tahun_int + 1:04d}-01-01"))
    else:
        # Pertahankan perilaku lama untuk input tahun non-standar.
        query += " AND r.tanggal_masuk LIKE ?"
        params.append(f"{tahun_terpilih}%")

    if bulan_pilihan and len(bulan_pilihan) < 12:
        placeholders = ", ".join("?" for _ in bulan_pilihan)
        query += f" AND substr(r.tanggal_masuk, 6, 2) IN ({placeholders})"
        params.extend(f"{bulan:02d}" for bulan in bulan_pilihan)

    for filter_key, val in incoming_filters.items():
        expression = BUKU_GUDANG_SQL_FILTER_MAPPING[filter_key]
        if filter_key == BukuGudangFilter.ONGKIR:
            val = str(val).replace(".", "")
        query += f" AND {expression} LIKE ?"
        params.append(f"%{val}%")

    query += " ORDER BY r.tanggal_masuk ASC, r.rowid ASC, COALESCE(d.urutan, 1) ASC, d.id_detail ASC"
    rows = _fetchall(query, params) or []
    if not rows:
        return []

    daftar_resi = list(dict.fromkeys(
        str(row[0] or "").strip().upper() for row in rows if str(row[0] or "").strip()
    ))
    peta_invoice = _ambil_peta_status_penagihan_batch(daftar_resi)

    hasil = []
    for row in rows:
        no_resi = str(row[0] or "").strip().upper()
        info = peta_invoice.get(no_resi) or {}
        hasil.append(tuple(row) + (
            str(info.get("no_invoice", "") or ""),
            str(info.get("status", "") or "").upper(),
            str(info.get("created_at", "") or info.get("tanggal", "") or ""),
            int(info.get("jumlah_invoice", 0) or 0),
        ))
    return hasil

_BUKU_GUDANG_HEADER_FIELDS = {
    "tanggal_masuk", "tanggal_keluar", "status_resi", "truk",
    "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
    "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
    "ongkir_per_kg", "ongkir_per_cbm", "jenis_pajak",
    "total_ongkir", "pembayaran", "tanggal_pembayaran_resi", "ket_buku_gudang",
    "no_manifest", "ket_manifest",
}
_BUKU_GUDANG_ITEM_FIELDS = {"nama_barang", "koli", "berat", "cbm"}

def _siapkan_update_buku_gudang(updates_dict, barang_payload):
    incoming = dict(updates_dict or {})
    item_updates = {
        key: incoming.get(key)
        for key in _BUKU_GUDANG_ITEM_FIELDS
        if key in incoming
    }
    for key in _BUKU_GUDANG_ITEM_FIELDS:
        if barang_payload and key in barang_payload:
            item_updates[key] = barang_payload[key]
    safe_updates = {
        key: value
        for key, value in incoming.items()
        if key in _BUKU_GUDANG_HEADER_FIELDS
    }
    return safe_updates, item_updates

def _sesuaikan_subtotal_buku_gudang(safe_updates, jenis_pajak):
    if "total_ongkir" not in safe_updates or "subtotal_ongkir" in safe_updates:
        # Bila pemanggil menyediakan keduanya, subtotal tersebut adalah nilai
        # eksplisit dan tidak boleh ditimpa hasil kalkulasi balik dari total.
        return
    try:
        total_baru = max(0, int(float(safe_updates.get("total_ongkir") or 0)))
    except (TypeError, ValueError):
        total_baru = 0

    if str(jenis_pajak or "").strip().upper().startswith("PAJAK"):
        from decimal import Decimal, ROUND_HALF_UP
        safe_updates["subtotal_ongkir"] = int(
            (Decimal(str(total_baru)) / Decimal("1.011")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
    else:
        safe_updates["subtotal_ongkir"] = total_baru

def _update_detail_buku_gudang(
    cursor, no_resi, kode_cabang, item_updates, detail_id
):
    target_detail_id = detail_id
    if target_detail_id in (None, "", 0, "0"):
        row_detail = cursor.execute(
            """
            SELECT id_detail FROM data_resi_detail
            WHERE no_resi = ? AND deleted_at IS NULL
            ORDER BY urutan ASC, id_detail ASC LIMIT 1
            """,
            (no_resi,),
        ).fetchone()
        target_detail_id = row_detail[0] if row_detail else None

        # Jika satu-satunya detail slot pertama sebelumnya dihapus, gunakan
        # kembali row soft-delete itu alih-alih mencoba INSERT pada UNIQUE
        # (no_resi, urutan) yang masih ditempati row lama.
        if target_detail_id is None:
            row_detail = cursor.execute(
                """
                SELECT id_detail FROM data_resi_detail
                WHERE no_resi = ? AND urutan = 1
                ORDER BY id_detail ASC LIMIT 1
                """,
                (no_resi,),
            ).fetchone()
            target_detail_id = row_detail[0] if row_detail else None

    if target_detail_id is None:
        cursor.execute(
            """
            INSERT INTO data_resi_detail (
                no_resi, urutan, nama_barang, koli, berat, cbm, sync_id, updated_at
            ) VALUES (?, 1, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                no_resi,
                str(item_updates.get("nama_barang", "") or "").strip().upper(),
                str(item_updates.get("koli", "") or "").strip(),
                item_updates.get("berat", 0) or 0,
                item_updates.get("cbm", 0) or 0,
                str(uuid.uuid4()),
            ),
        )
    else:
        detail_fields = [f"{column} = ?" for column in item_updates]
        detail_values = list(item_updates.values()) + [target_detail_id, no_resi]
        cursor.execute(
            f"""
            UPDATE data_resi_detail
            SET {", ".join(detail_fields)}, deleted_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id_detail = ? AND no_resi = ?
            """,
            detail_values,
        )
        if cursor.rowcount == 0:
            return False
    return True

def _update_buku_gudang_cursor(
    cursor,
    no_resi,
    kode_cabang,
    safe_updates,
    item_updates,
    detail_id,
    expected_revision,
    detail_barang=None,
    audit_source="BUKU_GUDANG",
):
    """Terapkan edit dari layar Buku Gudang langsung ke source of truth data_resi."""
    no_resi_lama = str(no_resi or "").strip().upper()
    no_resi = no_resi_lama
    row_lama = cursor.execute(
        """
        SELECT tanggal_masuk, status_resi, penerima, jenis_pajak, revision,
               pembayaran, tanggal_pembayaran_resi
        FROM data_resi
        WHERE no_resi = ? AND kode_cabang = ?
        LIMIT 1
        """,
        (no_resi, kode_cabang),
    ).fetchone()
    if row_lama is None:
        return False

    lama = {
        "tanggal_masuk": row_lama[0],
        "status_resi": row_lama[1],
        "penerima": row_lama[2],
        "jenis_pajak": str(row_lama[3] or "NONPAJAK").strip().upper(),
        "revision": int(row_lama[4] or 0),
        "pembayaran": normalisasi_metode_pembayaran(row_lama[5], default=""),
        "tanggal_pembayaran_resi": str(row_lama[6] or "").strip() or None,
    }
    snapshot_audit_lama = _snapshot_resi_untuk_audit(
        cursor, no_resi, kode_cabang
    )

    if expected_revision is not None:
        try:
            expected_revision = int(expected_revision)
        except (TypeError, ValueError):
            return False
        if lama["revision"] != expected_revision:
            return False

    jenis_pajak_efektif = safe_updates.get("jenis_pajak", lama["jenis_pajak"])
    _sesuaikan_subtotal_buku_gudang(safe_updates, jenis_pajak_efektif)

    # Samakan perilaku popup Buku Gudang dengan Tab Resi: suffix nomor Resi
    # mengikuti jenis pajak. Rename dilakukan dalam transaksi yang sama agar
    # parent, detail, Buku Gudang, relasi Invoice, dan outbox tetap konsisten.
    # Jalankan hanya ketika field jenis_pajak memang dikirim oleh editor.
    if "jenis_pajak" in safe_updates:
        no_resi_target = sesuaikan_nomor_resi_dengan_pajak(
            no_resi_lama, jenis_pajak_efektif
        )
        if no_resi_target and no_resi_target != no_resi_lama:
            no_resi = _rename_resi_aman(
                cursor, no_resi_lama, no_resi_target, kode_cabang
            )

    if "pembayaran" in safe_updates:
        metode_baru = normalisasi_metode_pembayaran(
            safe_updates.get("pembayaran"), default=""
        )
        metode_lama = lama["pembayaran"]
        tanggal_lama = lama["tanggal_pembayaran_resi"]
        if metode_baru == "CASH":
            tanggal_pembayaran_baru = (
                tanggal_lama if metode_lama == "CASH" and tanggal_lama
                else datetime.now().strftime("%Y-%m-%d")
            )
        elif metode_baru == "TF (RESI)":
            tanggal_pembayaran_baru = (
                tanggal_lama if metode_lama == "TF (RESI)" else None
            )
        else:
            tanggal_pembayaran_baru = None
        safe_updates["tanggal_pembayaran_resi"] = tanggal_pembayaran_baru

    if safe_updates:
        fields = [f"{column} = ?" for column in safe_updates]
        values = list(safe_updates.values()) + [no_resi, kode_cabang]
        cursor.execute(
            f"""
            UPDATE data_resi
            SET {", ".join(fields)}, is_synced = 0,
                updated_at = CURRENT_TIMESTAMP
            WHERE no_resi = ? AND kode_cabang = ?
            """,
            values,
        )
        if cursor.rowcount == 0:
            return False

    if item_updates and not _update_detail_buku_gudang(
        cursor, no_resi, kode_cabang, item_updates, detail_id
    ):
        return False

    if detail_barang is not None:
        _ganti_rincian_resi(cursor, no_resi, {"rincian": detail_barang})
        # Detail rows are the only goods data; no parent summary is written.

    cursor.execute(
        """
        UPDATE data_resi
        SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
        WHERE no_resi = ? AND kode_cabang = ? AND revision = ?
        """,
        (no_resi, kode_cabang, lama["revision"]),
    )
    if cursor.rowcount == 0:
        return False

    penerima_lama = str(lama["penerima"] or "").strip().upper()
    penerima_baru = str(
        safe_updates.get("penerima", lama["penerima"]) or ""
    ).strip().upper()

    # Popup Buku Gudang menjadi sumber data kontak master juga. Field nama,
    # HP, alamat, dan kota yang diedit di popup disinkronkan ke master dalam
    # transaksi yang sama. Jalur update status massal tidak menyentuh master.
    master_fields = {
        "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
        "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
    }
    if master_fields.intersection(safe_updates):
        master_row = cursor.execute(
            """
            SELECT pengirim, hp_pengirim, alamat_pengirim, kota_asal,
                   penerima, hp_penerima, alamat_penerima, kota_tujuan, pembayaran
            FROM data_resi
            WHERE no_resi = ? AND kode_cabang = ?
            LIMIT 1
            """,
            (no_resi, kode_cabang),
        ).fetchone()
        if master_row:
            master_data = dict(zip(
                (
                    "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
                    "penerima", "hp_penerima", "alamat_penerima",
                    "kota_tujuan", "pembayaran",
                ),
                master_row,
            ))
            _upsert_master_pengirim_dari_buku_gudang(
                cursor, master_data, kode_cabang
            )
            _upsert_master_penerima_dari_buku_gudang(
                cursor, master_data, kode_cabang
            )

    # Saat nama penerima berubah, hitung ulang master lama. Master penerima
    # baru sudah dihitung satu kali oleh helper di atas.
    if penerima_lama and penerima_lama != penerima_baru:
        _refresh_total_transaksi_master_penerima(
            cursor, penerima_lama, kode_cabang
        )

    snapshot_audit_baru = _snapshot_resi_untuk_audit(
        cursor, no_resi, kode_cabang
    )
    _catat_audit_resi(
        cursor,
        kode_cabang=kode_cabang,
        no_resi_lama=no_resi_lama,
        no_resi_baru=no_resi,
        sumber=audit_source,
        snapshot_lama=snapshot_audit_lama,
        snapshot_baru=snapshot_audit_baru,
    )
    return True

def update_detail_barang_dari_buku_gudang(no_resi, kode_cabang, detail_barang):
    """Sinkronkan seluruh detail barang dari popup Buku Gudang ke data_resi_detail.

    Buku Gudang hanya menjadi editor operasional; sumber detail tetap data_resi_detail.
    """

    no_resi = str(no_resi or "").strip().upper()
    kode_cabang = _kode_cabang_aktif(kode_cabang)

    if not no_resi or not kode_cabang:
        return False
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError:
        return False

    try:
        with _db_transaction(immediate=True) as (conn, cursor):
            row_resi = cursor.execute(
                """
                SELECT revision
                FROM data_resi
                WHERE no_resi = ? AND kode_cabang = ?
                LIMIT 1
                """,
                (no_resi, kode_cabang),
            ).fetchone()
            if row_resi is None:
                return False

            revision_lama = int(row_resi[0] or 0)
            payload_rincian = {
                "rincian": [
                    {
                        "nama": str(item.get("nama_barang", "") or "").strip().upper(),
                        "qty": str(item.get("koli", "") or "").strip(),
                        "berat": item.get("berat", 0) or 0,
                        "cbm": item.get("cbm", 0) or 0,
                    }
                    for item in (detail_barang or [])
                    if isinstance(item, dict)
                ]
            }
            rincian_tersimpan = _ganti_rincian_resi(cursor, no_resi, payload_rincian)

            # Goods are stored only in data_resi_detail; nothing is mirrored to header.
            cursor.execute(
                """
                UPDATE data_resi
                SET revision = revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE no_resi = ? AND kode_cabang = ? AND revision = ?
                """,
                (no_resi, kode_cabang, revision_lama),
            )
            if cursor.rowcount != 1:
                raise sqlite3.DatabaseError("Revision Resi berubah saat detail disimpan.")
        return True
    except Exception as exc:
        logger.error("[Buku Gudang] Sinkron detail gagal: %s", exc)
        return False


def ambil_data_edit_buku_gudang(no_resi, kode_cabang):
    """Baca header dan seluruh detail dalam satu snapshot, tanpa filter tabel."""
    with _db_transaction() as (_, cursor):
        cursor.execute("BEGIN")
        snapshot = _snapshot_resi_untuk_audit(cursor, no_resi, kode_cabang)
        return snapshot


def _siapkan_daftar_detail_buku_gudang(detail_barang):
    """API menerima angka kanonik; format lokal ditangani editor."""
    from math import isfinite
    hasil = []
    for detail in detail_barang:
        koli = str(detail.get("koli", "") or "").strip()
        if koli and (not koli.isascii() or not koli.isdecimal()):
            raise ValueError("Koli harus angka bulat positif atau kosong.")
        berat = float(detail.get("berat", 0) or 0)
        cbm = float(detail.get("cbm", 0) or 0)
        if any(not isfinite(value) or value < 0 for value in (berat, cbm)):
            raise ValueError("Berat dan kubik harus angka nonnegatif.")
        hasil.append({
            "nama_barang": str(detail.get("nama_barang", "") or "").strip().upper(),
            "koli": koli,
            "berat": berat,
            "cbm": cbm,
        })
    return hasil


def update_baris_buku_gudang(
    no_resi, kode_cabang, updates_dict, barang_payload=None, detail_id=None,
    expected_revision=None, *, detail_barang=None, audit_source="BUKU_GUDANG",
):
    """Simpan perubahan Resi dari layar Buku Gudang secara atomic dan revision-safe."""

    no_resi = str(no_resi or "").strip().upper()
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not no_resi or not kode_cabang:
        return False
    safe_updates, item_updates = _siapkan_update_buku_gudang(
        updates_dict, barang_payload
    )
    if detail_barang is not None:
        if item_updates or detail_id is not None or not isinstance(detail_barang, list):
            return False
        try:
            detail_barang = _siapkan_daftar_detail_buku_gudang(detail_barang)
        except (ValueError, TypeError, AttributeError, OverflowError):
            return False
    if not safe_updates and not item_updates and detail_barang is None:
        return True
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError:
        return False

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        berhasil = _update_buku_gudang_cursor(
            cursor,
            no_resi,
            kode_cabang,
            safe_updates,
            item_updates,
            detail_id,
            expected_revision,
            detail_barang,
            audit_source=audit_source,
        )
        if not berhasil:
            conn.rollback()
            return False
        conn.commit()
        return True
    except KesalahanTransaksiResi as exc:
        _rollback(conn)
        logger.warning("[Buku Gudang] Perubahan nomor Resi ditolak: %s", exc)
        raise
    except sqlite3.Error as exc:
        _rollback(conn)
        logger.error("[Buku Gudang] Gagal memperbarui resi: %s", exc)
        return False
    finally:
        _close(conn)

def tandai_resi_selesai_massal(resi_terpilih, kode_cabang):

    daftar_resi = list(dict.fromkeys(
        str(no_resi).strip().upper()
        for no_resi in (resi_terpilih or [])
        if str(no_resi).strip()
    ))
    if not daftar_resi:
        return True
    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return False
    try:
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError:
        return False

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        for no_resi in daftar_resi:
            if not _update_buku_gudang_cursor(
                cursor, no_resi, cabang, {"status_resi": "SELESAI"}, {}, None, None
            ):
                conn.rollback()
                return False
        conn.commit()
        return True
    except sqlite3.Error as exc:
        _rollback(conn)
        logger.error("[Buku Gudang] Gagal menyelesaikan resi massal: %s", exc)
        return False
    finally:
        _close(conn)

# ==============================================================================
# 05. MANIFEST — PEMBERANGKATAN & TRACKING
# ==============================================================================

# Pilihan awal disimpan di satu tempat. Jenis tambahan berasal dari data truk
# yang benar-benar tersimpan, sehingga Manifest dan Subtab Truk selalu memakai
# daftar yang sama tanpa menambah tabel lokal/remote baru.
JENIS_TRUK_DEFAULT = ("TB", "TR", "CDD", "Pick-up")


def ambil_daftar_jenis_truk(kode_cabang=None):
    """Ambil jenis truk baku dan jenis tambahan yang sudah dipakai cabang aktif."""
    cabang = _kode_cabang_aktif(kode_cabang)
    try:
        rows = _fetchall(
            """
            SELECT DISTINCT TRIM(jenis_truk)
            FROM truk
            WHERE kode_cabang = ?
              AND TRIM(COALESCE(jenis_truk, '')) <> ''
            ORDER BY UPPER(TRIM(jenis_truk)) ASC
            """,
            (cabang,),
        )
    except sqlite3.Error as exc:
        logger.warning("[Truk] Gagal memuat daftar jenis truk cabang %s: %s", cabang, exc)
        rows = []

    hasil = []
    seen = set()

    def tambah(nilai):
        teks = str(nilai or "").strip()
        kunci = teks.casefold()
        if not teks or kunci in {"- pilih jenis -", "lainnya..."} or kunci in seen:
            return
        seen.add(kunci)
        hasil.append(teks)

    for jenis in JENIS_TRUK_DEFAULT:
        tambah(jenis)

    tambahan = []
    for row in rows:
        jenis = str(row[0] or "").strip() if row else ""
        if jenis and jenis.casefold() not in seen and jenis.casefold() != "lainnya...":
            tambahan.append(jenis)
    for jenis in sorted(tambahan, key=str.casefold):
        tambah(jenis)

    return hasil


def ambil_truk_list(kode_cabang=None):
    """Daftar nomor polisi dan sopir milik cabang aktif."""
    return _fetchall(
        """
        SELECT no_polisi, nama_sopir
        FROM truk
        WHERE kode_cabang = ?
        ORDER BY no_polisi ASC
        """,
        (_kode_cabang_aktif(kode_cabang),),
    )

def ambil_detail_truk_by_nopol(nopol, kode_cabang=None):
    """Detail truk berdasarkan nomor polisi pada cabang aktif."""
    return _fetchone(
        """
        SELECT nama_sopir, jenis_truk
        FROM truk
        WHERE kode_cabang = ? AND no_polisi = ?
        LIMIT 1
        """,
        (_kode_cabang_aktif(kode_cabang), str(nopol or "").strip().upper()),
    )

def ambil_detail_truk_by_sopir(sopir, kode_cabang=None):
    """Detail truk berdasarkan nama sopir pada cabang aktif."""
    return _fetchone(
        """
        SELECT no_polisi, jenis_truk, ket_truk
        FROM truk
        WHERE kode_cabang = ? AND nama_sopir = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (_kode_cabang_aktif(kode_cabang), str(sopir or "").strip().upper()),
    )


def ambil_detail_truk_jakarta_by_nopol(no_polisi, kode_cabang="JKT"):
    """Lookup detail truk milik master cabang Jakarta berdasarkan nomor polisi."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if cabang != "JKT":
        return None
    return _fetchone(
        """SELECT COALESCE(jenis_truk, ''), COALESCE(no_polisi, ''),
                  COALESCE(nama_sopir, ''), COALESCE(ket_truk, '')
           FROM truk
           WHERE UPPER(kode_cabang)='JKT' AND UPPER(TRIM(no_polisi))=?
           LIMIT 1""",
        (str(no_polisi or "").strip().upper(),),
    )


def ambil_detail_truk_jakarta_by_sopir(nama_sopir, kode_cabang="JKT"):
    """Lookup detail truk milik master cabang Jakarta berdasarkan nama sopir."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if cabang != "JKT":
        return None
    return _fetchone(
        """SELECT COALESCE(jenis_truk, ''), COALESCE(no_polisi, ''),
                  COALESCE(nama_sopir, ''), COALESCE(ket_truk, '')
           FROM truk
           WHERE UPPER(kode_cabang)='JKT' AND UPPER(TRIM(nama_sopir))=?
           ORDER BY updated_at DESC
           LIMIT 1""",
        (str(nama_sopir or "").strip().upper(),),
    )


def ambil_detail_truk_manifest_jakarta(manifest_id, kode_cabang="JKT"):
    """Ambil snapshot header armada Manifest Jakarta beserta master truk JKT."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if cabang != "JKT":
        return None
    return _fetchone(
        """
        SELECT COALESCE(m.no_polisi, ''),
               COALESCE(m.nama_sopir, ''),
               COALESCE(t.jenis_truk, ''),
               COALESCE(t.ket_truk, '')
        FROM manifest AS m
        LEFT JOIN truk AS t
               ON t.kode_cabang = m.kode_cabang
              AND UPPER(TRIM(t.no_polisi)) = UPPER(TRIM(COALESCE(m.no_polisi, '')))
        WHERE m.id_manifest = ?
          AND UPPER(m.kode_cabang) = 'JKT'
          AND UPPER(COALESCE(m.status_manifest, '')) = 'FORWARDING'
          AND COALESCE(TRIM(m.deleted_at), '') = ''
        LIMIT 1
        """,
        (str(manifest_id or "").strip().upper(),),
    )


def ambil_no_manifest_list_by_prefix(prefix, kode_cabang):
    return _fetchall(
        "SELECT no_manifest FROM data_resi WHERE no_manifest LIKE ? AND kode_cabang = ?",
        (f"{prefix}-%", kode_cabang),
    )

def ambil_daftar_tahun_manifest(kode_cabang):
    """Tahun Manifest cabang aktif, termasuk Manifest SBY dari forwarding JKT."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return []
    if cabang != "SBY":
        return _fetchall(
            """SELECT DISTINCT substr(tanggal_keluar, 1, 4)
               FROM data_resi
               WHERE no_manifest IS NOT NULL AND tanggal_keluar IS NOT NULL
                 AND kode_cabang = ?""",
            (cabang,),
        )
    return _fetchall(
        """SELECT DISTINCT tahun FROM (
               SELECT substr(r.tanggal_keluar, 1, 4) AS tahun
               FROM data_resi AS r
               WHERE r.no_manifest IS NOT NULL AND r.tanggal_keluar IS NOT NULL
                 AND UPPER(r.kode_cabang) = 'SBY'
               UNION
               SELECT substr(m.tanggal, 1, 4) AS tahun
               FROM manifest_jakarta_detail AS f
               INNER JOIN manifest AS m
                       ON m.id_manifest = f.manifest_surabaya_id
                      AND UPPER(m.kode_cabang) = 'SBY'
               WHERE COALESCE(TRIM(f.deleted_at), '') = ''
                 AND COALESCE(TRIM(f.manifest_surabaya_id), '') <> ''
                 AND COALESCE(TRIM(m.tanggal), '') <> ''
           ) WHERE tahun GLOB '[0-9][0-9][0-9][0-9]'
           ORDER BY tahun DESC"""
    )

def ambil_rincian_resi_batch(no_resi_list):
    """Rincian barang per Resi dari data_resi_detail, urut urutan/id_detail.

    Mengembalikan dict no_resi -> list dict {urutan, id_detail, nama_barang,
    koli, berat, cbm}. Resi tanpa baris detail tidak ada di dict; pemanggil
    memakai ringkasan view sebagai fallback satu baris.
    """
    daftar = list(dict.fromkeys(
        str(nomor or "").strip().upper()
        for nomor in (no_resi_list or [])
        if str(nomor or "").strip()
    ))
    hasil = {}
    for awal in range(0, len(daftar), 500):
        chunk = daftar[awal:awal + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = _fetchall(
            f"""
            SELECT no_resi, urutan, id_detail, COALESCE(nama_barang, ''),
                   COALESCE(koli, ''), COALESCE(berat, 0), COALESCE(cbm, 0)
            FROM data_resi_detail
            WHERE UPPER(no_resi) IN ({placeholders})
              AND deleted_at IS NULL
            ORDER BY UPPER(no_resi) ASC, urutan ASC, id_detail ASC
            """,
            chunk,
        ) or []
        for row in rows:
            nomor = str(row[0] or "").strip().upper()
            hasil.setdefault(nomor, []).append({
                "urutan": int(row[1] or 0),
                "id_detail": int(row[2] or 0),
                "nama_barang": str(row[3] or ""),
                "koli": str(row[4] if row[4] is not None else ""),
                "berat": float(row[5] or 0),
                "cbm": float(row[6] or 0),
            })
    return hasil

def _tambah_rincian_ke_rows(rows, indeks_no_resi=0):
    """Tambahkan list rincian sebagai elemen terakhir tiap tuple row."""
    rows = [tuple(row) for row in (rows or [])]
    if not rows:
        return rows
    rincian = ambil_rincian_resi_batch([row[indeks_no_resi] for row in rows])
    return [
        row + (rincian.get(str(row[indeks_no_resi] or "").strip().upper(), []),)
        for row in rows
    ]

def ambil_resi_untuk_manifest(kode_cabang, wilayah, is_edit_mode, edit_manifest_id):
    """Ambil Resi lokal SBY dan Resi JKT yang sudah diteruskan melalui Manifest Jakarta."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return []
    manifest_id = str(edit_manifest_id or '').strip().upper()
    if is_edit_mode and not manifest_id:
        return []

    if is_edit_mode:
        query = """SELECT no_resi, tanggal_masuk, pengirim, penerima, kota_tujuan,
                          nama_barang, koli, berat, cbm, no_manifest,
                          total_ongkir, ket_manifest
                   FROM v_data_resi
                   WHERE kode_cabang = ?
                     AND (no_manifest = ? OR (kota_tujuan LIKE ? AND (no_manifest IS NULL OR TRIM(no_manifest) = '')))
                   ORDER BY CASE WHEN no_manifest = ? THEN 0 ELSE 1 END, tanggal_masuk ASC"""
        params = (cabang, manifest_id, f"%{wilayah}%", manifest_id)
    else:
        query = """SELECT no_resi, tanggal_masuk, pengirim, penerima, kota_tujuan,
                          nama_barang, koli, berat, cbm, NULL as no_manifest,
                          total_ongkir, NULL as ket_manifest
                   FROM v_data_resi
                   WHERE kode_cabang = ?
                     AND kota_tujuan LIKE ?
                     AND (no_manifest IS NULL OR TRIM(no_manifest) = '')
                   ORDER BY tanggal_masuk ASC"""
        params = (cabang, f"%{wilayah}%")

    hasil = list(_fetchall(query, params) or [])
    if cabang != 'SBY':
        return _tambah_rincian_ke_rows(hasil)

    # Forwarding Jakarta menjadi sumber Resi tambahan di daftar SBY. Resi yang
    # sudah masuk Manifest SBY lain tidak ditampilkan; saat edit, Resi yang
    # sedang berada di Manifest ini tetap tampil agar dapat dipertahankan/dikeluarkan.
    forwarded_query = """SELECT r.no_resi, r.tanggal_masuk, r.pengirim, r.penerima,
                               r.kota_tujuan, r.nama_barang, r.koli, r.berat, r.cbm,
                               f.manifest_surabaya_id, r.total_ongkir,
                               COALESCE(f.ket_manifest_surabaya, '')
                        FROM v_data_resi AS r
                        INNER JOIN manifest_jakarta_detail AS f ON f.no_resi = r.no_resi
                        WHERE UPPER(r.kode_cabang) = 'JKT'
                          AND COALESCE(TRIM(r.deleted_at), '') = ''
                          AND COALESCE(TRIM(f.deleted_at), '') = ''
                          AND r.kota_tujuan LIKE ?
                          AND (COALESCE(TRIM(f.manifest_surabaya_id), '') = '' OR f.manifest_surabaya_id = ?)
                        ORDER BY CASE WHEN f.manifest_surabaya_id = ? THEN 0 ELSE 1 END,
                                 r.tanggal_masuk ASC, r.no_resi ASC"""
    forwarded = _fetchall(
        forwarded_query,
        (f"%{wilayah}%", manifest_id if is_edit_mode else "", manifest_id),
    ) or []
    hasil.extend(forwarded)
    return _tambah_rincian_ke_rows(hasil)

def ambil_histori_manifest(kode_cabang, tahun_terpilih):
    """Riwayat Manifest cabang, termasuk jumlah Resi forwarding Jakarta untuk Manifest SBY."""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    query = """
        SELECT DISTINCT r1.tanggal_keluar, r1.no_manifest, r1.truk,
                        COALESCE(m.nama_kapal, ''),
                        (SELECT COUNT(*)
                         FROM data_resi r2
                         WHERE r2.no_manifest = r1.no_manifest
                           AND r2.kode_cabang = r1.kode_cabang)
                        + (SELECT COUNT(*)
                           FROM manifest_jakarta_detail f2
                           WHERE f2.manifest_surabaya_id = r1.no_manifest
                             AND COALESCE(TRIM(f2.deleted_at), '') = ''),
                        COALESCE(m.note_manifest, '')
        FROM data_resi r1
        LEFT JOIN manifest m
          ON m.id_manifest = r1.no_manifest
         AND m.kode_cabang = r1.kode_cabang
        WHERE r1.no_manifest IS NOT NULL
          AND r1.kode_cabang = ?
    """
    params = [kode_cabang]
    if tahun_terpilih and tahun_terpilih != "Semua":
        query += " AND r1.tanggal_keluar LIKE ?"
        params.append(f"{tahun_terpilih}-%")
    query += " ORDER BY r1.tanggal_keluar ASC, r1.no_manifest ASC"
    hasil = list(_fetchall(query, params) or [])

    if kode_cabang == 'SBY':
        forwarding_rows = _fetchall(
            """SELECT m.tanggal, f.manifest_surabaya_id, f.truk_surabaya,
                      COALESCE(m.nama_kapal, ''),
                      (SELECT COUNT(*) FROM manifest_jakarta_detail f2
                       WHERE f2.manifest_surabaya_id=f.manifest_surabaya_id
                         AND COALESCE(TRIM(f2.deleted_at),'')=''),
                      COALESCE(m.note_manifest, '')
               FROM manifest_jakarta_detail f
               INNER JOIN manifest m ON m.id_manifest=f.manifest_surabaya_id
                                    AND UPPER(m.kode_cabang)='SBY'
               WHERE COALESCE(TRIM(f.deleted_at),'')=''
               GROUP BY f.manifest_surabaya_id
               """
        ) or []
        for row in forwarding_rows:
            tanggal = str(row[0] or '')
            if tahun_terpilih and tahun_terpilih != 'Semua' and not tanggal.startswith(f"{tahun_terpilih}-"):
                continue
            if not any(str(item[1] or '').upper() == str(row[1] or '').upper() for item in hasil):
                hasil.append(row)
        hasil.sort(key=lambda row: (str(row[0] or ''), str(row[1] or '')))
    return hasil

def ambil_opsi_ekspor_manifest(kode_cabang):
    """Daftar pasangan tahun/provinsi, termasuk forwarding JKT di Manifest SBY."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return []
    if cabang != "SBY":
        return _fetchall(
            """SELECT DISTINCT
                   SUBSTR(COALESCE(NULLIF(r.tanggal_keluar, ''), NULLIF(m.tanggal, '')), 1, 4) AS tahun,
                   CASE WHEN INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') > 0
                        THEN SUBSTR(UPPER(TRIM(r.kota_tujuan)), 1,
                                    INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') - 1)
                        ELSE UPPER(TRIM(r.kota_tujuan)) END AS provinsi
               FROM data_resi r
               LEFT JOIN manifest m ON m.id_manifest = r.no_manifest AND m.kode_cabang = r.kode_cabang
               WHERE r.kode_cabang = ? AND r.no_manifest IS NOT NULL
                 AND TRIM(r.no_manifest) <> '' AND TRIM(COALESCE(r.kota_tujuan, '')) <> ''
                 AND SUBSTR(COALESCE(NULLIF(r.tanggal_keluar, ''), NULLIF(m.tanggal, '')), 1, 4)
                     GLOB '[0-9][0-9][0-9][0-9]'
               ORDER BY tahun DESC, provinsi COLLATE NOCASE ASC""",
            (cabang,),
        )
    return _fetchall(
        """SELECT DISTINCT tahun, provinsi FROM (
               SELECT
                   SUBSTR(COALESCE(NULLIF(r.tanggal_keluar, ''), NULLIF(m.tanggal, '')), 1, 4) AS tahun,
                   CASE WHEN INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') > 0
                        THEN SUBSTR(UPPER(TRIM(r.kota_tujuan)), 1,
                                    INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') - 1)
                        ELSE UPPER(TRIM(r.kota_tujuan)) END AS provinsi
               FROM data_resi r
               LEFT JOIN manifest m ON m.id_manifest = r.no_manifest AND m.kode_cabang = r.kode_cabang
               WHERE UPPER(r.kode_cabang)='SBY' AND r.no_manifest IS NOT NULL
                 AND TRIM(r.no_manifest)<>'' AND TRIM(COALESCE(r.kota_tujuan,''))<>''
                 AND SUBSTR(COALESCE(NULLIF(r.tanggal_keluar,''),NULLIF(m.tanggal,'')),1,4)
                     GLOB '[0-9][0-9][0-9][0-9]'
               UNION
               SELECT
                   SUBSTR(COALESCE(NULLIF(f.tanggal_keluar_surabaya,''), NULLIF(m.tanggal,'')),1,4),
                   CASE WHEN INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') > 0
                        THEN SUBSTR(UPPER(TRIM(r.kota_tujuan)),1,
                                    INSTR(UPPER(TRIM(r.kota_tujuan)), ' - ') - 1)
                        ELSE UPPER(TRIM(r.kota_tujuan)) END
               FROM manifest_jakarta_detail f
               JOIN manifest m ON m.id_manifest=f.manifest_surabaya_id AND UPPER(m.kode_cabang)='SBY'
               JOIN data_resi r ON r.no_resi=f.no_resi AND UPPER(r.kode_cabang)='JKT'
               WHERE COALESCE(TRIM(f.deleted_at),'')=''
                 AND COALESCE(TRIM(f.manifest_surabaya_id),'')<>''
                 AND TRIM(COALESCE(r.kota_tujuan,''))<>''
           ) WHERE tahun GLOB '[0-9][0-9][0-9][0-9]'
             AND TRIM(COALESCE(provinsi,''))<>''
           ORDER BY tahun DESC, provinsi COLLATE NOCASE ASC"""
    )


def ambil_data_manifest_untuk_ekspor(kode_cabang, tahun, provinsi):
    """Ambil detail seluruh Resi untuk satu provinsi/tahun Manifest.

    Satu baris hasil adalah satu Resi. Header Manifest digabung dari tabel
    ``manifest`` agar workbook tetap bisa dibentuk walaupun metadata lama hanya
    tersedia pada tabel ``data_resi``.
    """
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    tahun = str(tahun or '').strip()
    provinsi = _upper(provinsi)
    if not kode_cabang or not tahun or not provinsi:
        return []

    hasil = list(_fetchall(
        """
        SELECT
            r.no_manifest,
            COALESCE(NULLIF(m.tanggal, ''), r.tanggal_keluar, ''),
            COALESCE(r.truk, ''),
            COALESCE(m.no_polisi, ''),
            COALESCE(m.nama_sopir, ''),
            COALESCE(m.nama_kapal, ''),
            COALESCE(m.note_manifest, ''),
            r.no_resi,
            COALESCE(r.pengirim, ''),
            COALESCE(r.penerima, ''),
            COALESCE(r.kota_tujuan, ''),
            COALESCE(r.nama_barang, ''),
            COALESCE(r.koli, ''),
            COALESCE(r.berat, 0),
            COALESCE(r.cbm, 0),
            COALESCE(r.total_ongkir, 0),
            COALESCE(r.ket_manifest, '')
        FROM v_data_resi r
        LEFT JOIN manifest m
          ON m.id_manifest = r.no_manifest
         AND m.kode_cabang = r.kode_cabang
        WHERE r.kode_cabang = ?
          AND r.no_manifest IS NOT NULL
          AND TRIM(r.no_manifest) <> ''
          AND SUBSTR(
                COALESCE(NULLIF(r.tanggal_keluar, ''), NULLIF(m.tanggal, '')),
                1, 4
              ) = ?
          AND (
                UPPER(TRIM(r.kota_tujuan)) = ?
                OR SUBSTR(
                    UPPER(TRIM(r.kota_tujuan)),
                    1,
                    LENGTH(?) + 3
                   ) = ? || ' - '
              )
        ORDER BY r.no_manifest DESC, r.tanggal_masuk ASC, r.no_resi ASC
        """,
        (kode_cabang, tahun, provinsi, provinsi, provinsi),
    ) or [])
    if kode_cabang == "SBY":
        forwarded = _fetchall(
            """SELECT f.manifest_surabaya_id,
                      COALESCE(NULLIF(f.tanggal_keluar_surabaya,''), m.tanggal, ''),
                      COALESCE(f.truk_surabaya,''), COALESCE(m.no_polisi,''),
                      COALESCE(m.nama_sopir,''), COALESCE(m.nama_kapal,''),
                      COALESCE(m.note_manifest,''), r.no_resi,
                      COALESCE(r.pengirim,''), COALESCE(r.penerima,''),
                      COALESCE(r.kota_tujuan,''), COALESCE(r.nama_barang,''),
                      COALESCE(r.koli,''), COALESCE(r.berat,0), COALESCE(r.cbm,0),
                      COALESCE(r.total_ongkir,0), COALESCE(f.ket_manifest_surabaya,'')
               FROM manifest_jakarta_detail f
               INNER JOIN manifest m ON m.id_manifest=f.manifest_surabaya_id
                                    AND UPPER(m.kode_cabang)='SBY'
               INNER JOIN v_data_resi r ON r.no_resi=f.no_resi
                                       AND UPPER(r.kode_cabang)='JKT'
               WHERE COALESCE(TRIM(f.deleted_at),'')=''
                 AND SUBSTR(COALESCE(NULLIF(f.tanggal_keluar_surabaya,''),m.tanggal,''),1,4)=?
                 AND (UPPER(TRIM(r.kota_tujuan))=? OR SUBSTR(UPPER(TRIM(r.kota_tujuan)),1,LENGTH(?) + 3)=? || ' - ')
               ORDER BY f.manifest_surabaya_id DESC, r.tanggal_masuk ASC, r.no_resi ASC""",
            (tahun, provinsi, provinsi, provinsi),
        ) or []
        hasil.extend(forwarded)
    return _tambah_rincian_ke_rows(hasil, indeks_no_resi=7)

def ambil_resi_untuk_manifest_jakarta(kode_cabang, is_edit_mode=False, edit_manifest_id=None):
    """Ambil semua Resi JKT lintas wilayah untuk Manifest forwarding Jakarta."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if cabang != "JKT":
        return []
    manifest_id = str(edit_manifest_id or "").strip().upper()
    if is_edit_mode and not manifest_id:
        return []
    return _tambah_rincian_ke_rows(_fetchall(
        """
        SELECT
            r.no_resi, r.tanggal_masuk, COALESCE(r.pengirim, ''),
            COALESCE(r.penerima, ''), COALESCE(r.kota_tujuan, ''),
            COALESCE(r.nama_barang, ''), COALESCE(r.koli, ''),
            COALESCE(r.berat, 0), COALESCE(r.cbm, 0),
            CASE WHEN f.manifest_jakarta_id = ? THEN 1 ELSE 0 END AS dipilih
        FROM v_data_resi AS r
        LEFT JOIN manifest_jakarta_detail AS f
               ON f.no_resi = r.no_resi
              AND COALESCE(TRIM(f.deleted_at), '') = ''
        WHERE UPPER(r.kode_cabang) = 'JKT'
          AND COALESCE(TRIM(r.deleted_at), '') = ''
          AND (r.no_manifest IS NULL OR TRIM(r.no_manifest) = '')
          AND (
                f.sync_id IS NULL
                OR f.manifest_jakarta_id = ?
              )
        ORDER BY r.tanggal_masuk ASC, r.no_resi ASC
        """,
        (manifest_id, manifest_id),
    ))


def ambil_histori_manifest_jakarta(kode_cabang):
    """Daftar header Manifest forwarding Jakarta beserta jumlah Resi aktif."""
    if _kode_cabang_aktif(kode_cabang) != "JKT":
        return []
    return _fetchall(
        """
        SELECT m.id_manifest, COALESCE(m.tanggal, ''),
               COUNT(f.no_resi) AS jumlah_resi
        FROM manifest AS m
        LEFT JOIN manifest_jakarta_detail AS f
               ON f.manifest_jakarta_id = m.id_manifest
              AND COALESCE(TRIM(f.deleted_at), '') = ''
        WHERE UPPER(m.kode_cabang) = 'JKT'
          AND UPPER(COALESCE(m.status_manifest, '')) = 'FORWARDING'
          AND COALESCE(TRIM(m.deleted_at), '') = ''
        GROUP BY m.id_manifest, m.tanggal
        ORDER BY m.tanggal DESC, m.created_at DESC, m.id_manifest DESC
        """
    )


def ambil_resi_detail_by_manifest_jakarta(manifest_id, kode_cabang='JKT'):
    """Ambil snapshot detail Resi untuk cetak/preview Manifest forwarding Jakarta."""
    if _kode_cabang_aktif(kode_cabang) != "JKT":
        return []
    return _fetchall(
        """SELECT r.no_resi, COALESCE(r.pengirim,''), COALESCE(r.penerima,''),
                  COALESCE(r.kota_tujuan,''), COALESCE(r.nama_barang,''),
                  COALESCE(r.koli,''), COALESCE(r.berat,0), COALESCE(r.cbm,0),
                  COALESCE(r.total_ongkir,0), ''
           FROM manifest_jakarta_detail f
           INNER JOIN v_data_resi r ON r.no_resi=f.no_resi
           WHERE f.manifest_jakarta_id=?
             AND COALESCE(TRIM(f.deleted_at),'')=''
             AND UPPER(r.kode_cabang)='JKT'
           ORDER BY f.created_at ASC, r.no_resi ASC""",
        (str(manifest_id or '').strip().upper(),),
    )


def ambil_resi_list_by_manifest_jakarta(manifest_id, kode_cabang='JKT'):
    if _kode_cabang_aktif(kode_cabang) != "JKT":
        return []
    rows = _fetchall(
        """
        SELECT no_resi FROM manifest_jakarta_detail
        WHERE manifest_jakarta_id = ?
          AND COALESCE(TRIM(deleted_at), '') = ''
        ORDER BY created_at ASC, no_resi ASC
        """,
        (str(manifest_id or '').strip().upper(),),
    )
    return [str(row[0] or '').strip().upper() for row in rows]


def simpan_atau_update_manifest_jakarta(
    manifest_id, kode_cabang, resi_list, is_edit_mode, tanggal,
    *, konfirmasi_tarik_dari_surabaya=False, truk_payload=None,
):
    """Simpan forwarding Jakarta dan tarik relasi Surabaya secara atomik saat Resi dikeluarkan."""
    cabang = _kode_cabang_aktif(kode_cabang)
    if cabang != "JKT":
        return False, "Manifest Jakarta hanya dapat dikelola saat cabang aktif JKT."
    try:
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError as exc:
        return False, str(exc)

    pilihan = []
    seen = set()
    for item in resi_list or []:
        nomor = str(item[0] if isinstance(item, (tuple, list)) and item else item or '').strip().upper()
        if nomor and nomor not in seen:
            seen.add(nomor)
            pilihan.append(nomor)
    if not pilihan:
        return False, "Pilih minimal satu Resi untuk Manifest Jakarta."

    payload_truk = dict(truk_payload or {})
    no_polisi = str(payload_truk.get("no_polisi") or "").strip().upper()
    nama_sopir = str(payload_truk.get("nama_sopir") or "").strip().upper()
    jenis_truk = str(payload_truk.get("jenis_truk") or "").strip().upper()
    ket_truk = str(payload_truk.get("ket_truk") or "").strip().upper()
    ada_detail_truk = any((no_polisi, nama_sopir, jenis_truk, ket_truk))
    if ada_detail_truk and not no_polisi:
        return False, "Nomor polisi wajib diisi agar armada Jakarta dapat disimpan ke master Truk."
    if ada_detail_truk and not jenis_truk:
        return False, "Pilih jenis truk untuk menyimpan detail armada Jakarta."

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        manifest_id = str(manifest_id or '').strip().upper()
        is_edit = bool(is_edit_mode)

        if is_edit:
            if not manifest_id:
                conn.rollback()
                return False, "Nomor Manifest Jakarta tidak tersedia."
            header = cursor.execute(
                """SELECT sync_id FROM manifest
                   WHERE id_manifest=? AND UPPER(kode_cabang)='JKT'
                     AND UPPER(COALESCE(status_manifest,''))='FORWARDING'
                     AND COALESCE(TRIM(deleted_at),'')=''
                   LIMIT 1""",
                (manifest_id,),
            ).fetchone()
            if not header:
                conn.rollback()
                return False, "Manifest Jakarta tidak ditemukan atau sudah tidak aktif."
        else:
            allocated = numbering_service.allocate_number_cursor(
                cursor, "MANIFEST", cabang, tanggal=tanggal
            )
            manifest_id = str(allocated.nomor or '').strip().upper()
            if not manifest_id:
                raise ValueError("Nomor Manifest Jakarta gagal dialokasikan.")

        placeholders = ','.join('?' for _ in pilihan)
        valid = {
            str(row[0] or '').strip().upper()
            for row in cursor.execute(
                f"""SELECT no_resi FROM data_resi
                    WHERE UPPER(kode_cabang)='JKT'
                      AND COALESCE(TRIM(deleted_at),'')=''
                      AND UPPER(no_resi) IN ({placeholders})""",
                tuple(pilihan),
            ).fetchall()
        }
        missing = [nomor for nomor in pilihan if nomor not in valid]
        if missing:
            conn.rollback()
            return False, "Resi berikut tidak ditemukan/aktif di Jakarta: " + ', '.join(missing[:10])

        existing_rows = cursor.execute(
            """SELECT no_resi FROM manifest_jakarta_detail
               WHERE manifest_jakarta_id=? AND COALESCE(TRIM(deleted_at),'')=''
            """,
            (manifest_id,),
        ).fetchall() if is_edit else []
        existing = {str(row[0] or '').strip().upper() for row in existing_rows}
        removed = sorted(existing - set(pilihan))

        assigned_to_sby = []
        if removed:
            placeholders_removed = ','.join('?' for _ in removed)
            assigned_to_sby = [
                (str(row[0] or '').strip().upper(), str(row[1] or '').strip().upper())
                for row in cursor.execute(
                    f"""SELECT no_resi, manifest_surabaya_id
                        FROM manifest_jakarta_detail
                        WHERE no_resi IN ({placeholders_removed})
                          AND manifest_jakarta_id=?
                          AND COALESCE(TRIM(deleted_at),'')=''
                          AND COALESCE(TRIM(manifest_surabaya_id),'')<>''""",
                    (*removed, manifest_id),
                ).fetchall()
            ]
        if assigned_to_sby and not konfirmasi_tarik_dari_surabaya:
            conn.rollback()
            return False, {
                "requires_confirmation": [
                    {"no_resi": nomor, "manifest_surabaya_id": manifest_sby}
                    for nomor, manifest_sby in assigned_to_sby
                ]
            }

        actor_id, actor_username, actor_name = _audit_actor_values()
        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        if is_edit:
            cursor.execute(
                """UPDATE manifest SET tanggal=?, no_polisi=?, nama_sopir=?,
                       status_manifest='FORWARDING',
                       note_manifest='FORWARDING JAKARTA KE SURABAYA',
                       updated_at=?, updated_by_user_id=?, updated_by_username=?, updated_by_name=?,
                       is_synced=0, deleted_at=NULL
                   WHERE id_manifest=? AND UPPER(kode_cabang)='JKT'""",
                (tanggal, no_polisi or None, nama_sopir or None,
                 now, actor_id, actor_username, actor_name, manifest_id),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return False, "Manifest Jakarta berubah atau tidak ditemukan. Muat ulang lalu coba lagi."
        else:
            cursor.execute(
                """INSERT INTO manifest (
                       id_manifest, kode_cabang, tanggal, no_polisi, nama_sopir,
                       nama_kapal, note_manifest, status_manifest, sync_id,
                       created_at, updated_at, deleted_at, created_by_user_id,
                       created_by_username, created_by_name, updated_by_user_id,
                       updated_by_username, updated_by_name, is_synced
                   ) VALUES (?, 'JKT', ?, ?, ?, NULL,
                       'FORWARDING JAKARTA KE SURABAYA', 'FORWARDING', ?, ?, ?, NULL,
                       ?, ?, ?, ?, ?, ?, 0)""",
                (
                    manifest_id, tanggal, no_polisi or None, nama_sopir or None,
                    str(uuid.uuid4()), now, now,
                    actor_id, actor_username, actor_name,
                    actor_id, actor_username, actor_name,
                ),
            )

        # Master armada dibatasi ke data cabang Jakarta. Header Manifest juga
        # menyimpan nomor polisi dan sopir sebagai snapshot dokumen forwarding.
        if no_polisi:
            _upsert_truk_manifest(
                cursor, "JKT", no_polisi, nama_sopir, jenis_truk, ket_truk
            )

        # Resi yang di-uncheck ditarik dari forwarding; assignment SBY ikut
        # dihapus otomatis dalam transaksi yang sama. data_resi tidak disentuh.
        if removed:
            placeholders_removed = ','.join('?' for _ in removed)
            cursor.execute(
                f"""UPDATE manifest_jakarta_detail
                    SET deleted_at=?, manifest_surabaya_id=NULL,
                        truk_surabaya=NULL, tanggal_keluar_surabaya=NULL,
                        ket_manifest_surabaya=NULL, status_surabaya='DI GUDANG',
                        revision=COALESCE(revision,0)+1, updated_at=?,
                        updated_by_user_id=?, updated_by_username=?, updated_by_name=?
                    WHERE no_resi IN ({placeholders_removed})
                      AND manifest_jakarta_id=?
                      AND COALESCE(TRIM(deleted_at),'')=''""",
                (now, now, actor_id, actor_username, actor_name, *removed, manifest_id),
            )

        for nomor in pilihan:
            if nomor in existing:
                continue
            current = cursor.execute(
                "SELECT sync_id, manifest_jakarta_id, deleted_at FROM manifest_jakarta_detail WHERE no_resi=? LIMIT 1",
                (nomor,),
            ).fetchone()
            if current:
                sync_id_lama, manifest_lama, deleted_lama = current
                if not deleted_lama and str(manifest_lama or '').strip().upper() != manifest_id:
                    conn.rollback()
                    return False, f"Resi {nomor} sudah terdaftar pada Manifest Jakarta {manifest_lama}."
                cursor.execute(
                    """UPDATE manifest_jakarta_detail
                       SET manifest_jakarta_id=?, kode_cabang_asal='JKT',
                           manifest_surabaya_id=NULL, truk_surabaya=NULL,
                           tanggal_keluar_surabaya=NULL, ket_manifest_surabaya=NULL,
                           status_surabaya='DI GUDANG', revision=COALESCE(revision,0)+1,
                           deleted_at=NULL, updated_at=?, updated_by_user_id=?,
                           updated_by_username=?, updated_by_name=?, is_synced=0
                       WHERE sync_id=?""",
                    (manifest_id, now, actor_id, actor_username, actor_name, sync_id_lama),
                )
            else:
                cursor.execute(
                    """INSERT INTO manifest_jakarta_detail (
                           sync_id, manifest_jakarta_id, no_resi, kode_cabang_asal,
                           status_surabaya, revision, created_at, updated_at,
                           created_by_user_id, created_by_username, created_by_name,
                           updated_by_user_id, updated_by_username, updated_by_name, is_synced
                       ) VALUES (?, ?, ?, 'JKT', 'DI GUDANG', 0, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                    (
                        str(uuid.uuid4()), manifest_id, nomor, now, now,
                        actor_id, actor_username, actor_name,
                        actor_id, actor_username, actor_name,
                    ),
                )

        conn.commit()
        return True, manifest_id
    except Exception as exc:
        _rollback(conn)
        logger.exception("[Manifest Jakarta] Gagal menyimpan forwarding.")
        return False, str(exc)
    finally:
        _close(conn)


def _normalisasi_payload_manifest(truk_payload):
    nopol = str(truk_payload.get("no_polisi", "")).strip().upper()
    sopir = str(truk_payload.get("nama_sopir", "")).strip().upper()
    jenis = str(truk_payload.get("jenis_truk", "")).strip()
    ket_truk = str(truk_payload.get("ket_truk", "")).strip().upper()
    nama_truk = str(truk_payload.get("nama_truk", "")).strip()
    nama_kapal = str(truk_payload.get("nama_kapal", "")).strip().upper()
    note_manifest = str(truk_payload.get("note_manifest", "")).strip().upper()
    if not nama_truk and note_manifest:
        nama_truk = note_manifest
    return nopol, sopir, jenis, ket_truk, nama_truk, nama_kapal, note_manifest

def _upsert_truk_manifest(cursor, kode_cabang, nopol, sopir, jenis, ket_truk):
    if not nopol:
        return
    cursor.execute(
        """
        INSERT INTO truk (
            kode_cabang, no_polisi, jenis_truk, nama_sopir,
            ket_truk, sync_id, is_synced, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(kode_cabang, no_polisi) DO UPDATE SET
            jenis_truk = CASE WHEN TRIM(excluded.jenis_truk) <> ''
                              THEN excluded.jenis_truk ELSE truk.jenis_truk END,
            nama_sopir = CASE WHEN TRIM(excluded.nama_sopir) <> ''
                              THEN excluded.nama_sopir ELSE truk.nama_sopir END,
            ket_truk = CASE WHEN TRIM(excluded.ket_truk) <> ''
                            THEN excluded.ket_truk ELSE truk.ket_truk END,
            is_synced = 0,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            kode_cabang,
            nopol,
            jenis or "BELUM DIKETAHUI",
            sopir,
            ket_truk,
            str(uuid.uuid4()),
        ),
    )

def _reset_manifest_lama(cursor, manifest_id, kode_cabang, resi_list=None):
    """Lepas hanya Resi yang dikeluarkan dari Manifest saat edit.

    Resi yang tetap dipilih tidak di-reset dahulu karena itu akan membuat dua
    update/outbox untuk satu penyimpanan Manifest. Setiap perubahan operasional
    pada data_resi menaikkan revision agar CAS sinkronisasi dapat menerimanya.
    """
    selected_resi = []
    for item in (resi_list or []):
        no_resi = str(item[0] if item else "").strip()
        if no_resi:
            selected_resi.append(no_resi)

    sql = """
        UPDATE data_resi
        SET truk = NULL, status_resi = 'DI GUDANG', tanggal_keluar = NULL,
            no_manifest = NULL, ket_manifest = NULL,
            revision = COALESCE(revision, 0) + 1,
            is_synced = 0,
            updated_at = CURRENT_TIMESTAMP
        WHERE no_manifest = ? AND kode_cabang = ?
    """
    params = [manifest_id, kode_cabang]
    if selected_resi:
        placeholders = ",".join("?" for _ in selected_resi)
        sql += f" AND no_resi NOT IN ({placeholders})"
        params.extend(selected_resi)
    cursor.execute(sql, tuple(params))

    # Resi forwarding dari Jakarta memakai relasi terpisah, bukan data_resi.no_manifest.
    sql_forward = """UPDATE manifest_jakarta_detail
                     SET manifest_surabaya_id=NULL, truk_surabaya=NULL,
                         tanggal_keluar_surabaya=NULL, ket_manifest_surabaya=NULL,
                         status_surabaya='DI GUDANG', revision=COALESCE(revision,0)+1,
                         is_synced=0, updated_at=CURRENT_TIMESTAMP
                     WHERE manifest_surabaya_id=? AND COALESCE(TRIM(deleted_at),'')=''"""
    params_forward = [manifest_id]
    if selected_resi:
        placeholders = ",".join("?" for _ in selected_resi)
        sql_forward += f" AND no_resi NOT IN ({placeholders})"
        params_forward.extend(selected_resi)
    cursor.execute(sql_forward, tuple(params_forward))

def _upsert_header_manifest(cursor, manifest_id, kode_cabang, tgl_k,
                            nopol, sopir, nama_kapal, note_manifest):
    cursor.execute(
        """
        INSERT INTO manifest (
            id_manifest, kode_cabang, tanggal, no_polisi, nama_sopir,
            nama_kapal, note_manifest, status_manifest, sync_id, deleted_at,
            is_synced, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PERJALANAN', ?, NULL, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(id_manifest) DO UPDATE SET
            kode_cabang = excluded.kode_cabang,
            tanggal = excluded.tanggal,
            no_polisi = excluded.no_polisi,
            nama_sopir = excluded.nama_sopir,
            nama_kapal = excluded.nama_kapal,
            note_manifest = excluded.note_manifest,
            status_manifest = excluded.status_manifest,
            deleted_at = NULL,
            is_synced = 0,
            updated_at = CURRENT_TIMESTAMP
        """,
        (manifest_id, kode_cabang, tgl_k, nopol or None, sopir,
         nama_kapal or None, note_manifest or None, str(uuid.uuid4())),
    )

def _pasang_resi_ke_manifest(cursor, resi_list, nama_truk, tgl_k,
                             manifest_id, kode_cabang):
    for resi_data in resi_list:
        no_resi = str(resi_data[0] if resi_data else "").strip().upper()
        ket_manifest = (
            str(resi_data[1]).strip()
            if len(resi_data) > 1 and resi_data[1] is not None
            else ""
        )
        if not no_resi:
            continue

        forwarded = None
        if str(kode_cabang or '').strip().upper() == 'SBY':
            forwarded = cursor.execute(
                """SELECT sync_id, manifest_surabaya_id
                   FROM manifest_jakarta_detail
                   WHERE UPPER(no_resi)=? AND COALESCE(TRIM(deleted_at),'')=''
                   LIMIT 1""",
                (no_resi,),
            ).fetchone()
        if forwarded:
            sync_id_forward, manifest_sby_lama = forwarded
            manifest_sby_lama = str(manifest_sby_lama or '').strip().upper()
            manifest_sby_target = str(manifest_id or '').strip().upper()
            if manifest_sby_lama and manifest_sby_lama != manifest_sby_target:
                raise ValueError(
                    f"Resi forwarding {no_resi} sudah berada pada Manifest Surabaya "
                    f"{manifest_sby_lama}. Muat ulang daftar Resi sebelum menyimpan."
                )
            cursor.execute(
                """UPDATE manifest_jakarta_detail
                   SET manifest_surabaya_id=?, truk_surabaya=?, tanggal_keluar_surabaya=?,
                       ket_manifest_surabaya=?, status_surabaya='PERJALANAN',
                       revision=COALESCE(revision,0)+1, updated_at=CURRENT_TIMESTAMP,
                       is_synced=0
                   WHERE sync_id=? AND COALESCE(TRIM(deleted_at),'')=''
                     AND (manifest_surabaya_id IS NULL
                          OR TRIM(manifest_surabaya_id)=''
                          OR UPPER(TRIM(manifest_surabaya_id))=?)""",
                (manifest_id, nama_truk, tgl_k, ket_manifest, sync_id_forward, manifest_sby_target),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    f"Resi forwarding {no_resi} sudah berubah pada perangkat lain. "
                    "Muat ulang daftar Resi sebelum menyimpan Manifest Surabaya."
                )
            continue

        cursor.execute(
            """UPDATE data_resi
               SET truk = ?, status_resi = 'PERJALANAN', tanggal_keluar = ?,
                   no_manifest = ?, ket_manifest = ?,
                   revision = COALESCE(revision, 0) + 1,
                   is_synced = 0,
                   updated_at = CURRENT_TIMESTAMP
               WHERE no_resi = ? AND kode_cabang = ?""",
            (nama_truk, tgl_k, manifest_id, ket_manifest, no_resi, kode_cabang),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"Resi {no_resi} tidak ditemukan pada cabang {kode_cabang} atau bukan forwarding aktif.")

def simpan_atau_update_manifest_data(
    manifest_id,
    kode_cabang,
    truk_payload,
    resi_list,
    is_edit_mode,
    tgl_k,
):

    manifest_id = str(manifest_id or "").strip().upper()
    kode_cabang = str(kode_cabang or "").strip().upper()
    if not kode_cabang:
        return False, "Kode cabang tidak boleh kosong."
    if not resi_list:
        return False, "Pilih minimal satu resi."
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, str(exc)

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        payload = _normalisasi_payload_manifest(truk_payload)
        nopol, sopir, jenis, ket_truk, nama_truk, nama_kapal, note_manifest = payload
        if not nama_truk:
            return False, "Detail truk atau Note manifest tidak boleh kosong."

        if is_edit_mode:
            if not manifest_id:
                return False, "Nomor manifest tidak boleh kosong."
        else:
            wilayah = str(
                truk_payload.get("wilayah") or truk_payload.get("provinsi") or ""
            ).strip().upper()
            allocated = numbering_service.allocate_number_cursor(
                cursor, "MANIFEST", kode_cabang,
                wilayah=wilayah, tanggal=tgl_k,
            )
            manifest_id = allocated.nomor

        _upsert_truk_manifest(cursor, kode_cabang, nopol, sopir, jenis, ket_truk)
        if is_edit_mode:
            _reset_manifest_lama(cursor, manifest_id, kode_cabang, resi_list=resi_list)
        _upsert_header_manifest(
            cursor, manifest_id, kode_cabang, tgl_k,
            nopol, sopir, nama_kapal, note_manifest,
        )
        _pasang_resi_ke_manifest(
            cursor, resi_list, nama_truk, tgl_k, manifest_id, kode_cabang
        )
        conn.commit()
        return True, manifest_id
    except Exception as exc:
        _rollback(conn)
        return False, str(exc)
    finally:
        _close(conn)

def _ambil_teks_manifest(kolom, manifest_id, kode_cabang, label_error):
    kolom_sql = {"note_manifest": "note_manifest", "nama_kapal": "nama_kapal"}[kolom]
    manifest_id = str(manifest_id or "").strip().upper()
    kode_cabang = str(kode_cabang or "").strip().upper()
    if not manifest_id or not kode_cabang:
        return ""
    try:
        row = _fetchone(
            f"""
            SELECT COALESCE({kolom_sql}, '') FROM manifest
            WHERE id_manifest = ? AND kode_cabang = ? LIMIT 1
            """,
            (manifest_id, kode_cabang),
        )
        return str(row[0] or "").strip() if row else ""
    except sqlite3.Error as exc:
        logger.error(label_error, exc)
        return ""

def ambil_note_manifest(manifest_id, kode_cabang):
    """Mengambil Note umum yang tersimpan pada satu Manifest."""
    return _ambil_teks_manifest(
        "note_manifest", manifest_id, kode_cabang,
        "[Manifest] Gagal mengambil Note manifest: %s",
    )

def ambil_nama_kapal_manifest(manifest_id, kode_cabang):
    """Mengambil hanya nama kapal yang tersimpan pada satu Manifest."""
    return _ambil_teks_manifest(
        "nama_kapal", manifest_id, kode_cabang,
        "[Manifest] Gagal mengambil nama kapal: %s",
    )

def ambil_resi_detail_untuk_cetak(kode_cabang, resi_list, manifest_id=None):
    daftar_resi = [str(no_resi).strip().upper() for no_resi in (resi_list or []) if str(no_resi).strip()]
    if not daftar_resi:
        return []
    placeholders = ",".join("?" for _ in daftar_resi)
    params = [str(kode_cabang or '').strip().upper(), *daftar_resi]
    return _tambah_rincian_ke_rows(_fetchall(
        f"""SELECT r.no_resi, r.pengirim, r.penerima, r.kota_tujuan,
                   r.nama_barang, r.koli, r.berat, r.cbm,
                   r.total_ongkir,
                   CASE WHEN r.kode_cabang=? THEN COALESCE(r.ket_manifest,'')
                        ELSE COALESCE(f.ket_manifest_surabaya,'') END AS ket_manifest
            FROM v_data_resi AS r
            LEFT JOIN manifest_jakarta_detail AS f
                   ON f.no_resi=r.no_resi
                  AND COALESCE(TRIM(f.deleted_at),'')=''
                  AND f.manifest_surabaya_id=?
            WHERE r.no_resi IN ({placeholders})
              AND (
                    r.kode_cabang=?
                    OR (UPPER(r.kode_cabang)='JKT' AND f.manifest_surabaya_id=?)
                  )""",
        (str(kode_cabang or '').strip().upper(), str(manifest_id or '').strip().upper(), *daftar_resi,
         str(kode_cabang or '').strip().upper(), str(manifest_id or '').strip().upper()),
    ))


def ambil_resi_list_by_manifest(manifest_id, kode_cabang):
    cabang = _kode_cabang_aktif(kode_cabang)
    normal = _fetchall(
        "SELECT no_resi FROM data_resi WHERE no_manifest = ? AND kode_cabang = ?",
        (manifest_id, cabang),
    )
    hasil = [str(row[0] or '').strip().upper() for row in (normal or [])]
    if cabang == 'SBY':
        forwarded = _fetchall(
            """SELECT no_resi FROM manifest_jakarta_detail
               WHERE manifest_surabaya_id=? AND COALESCE(TRIM(deleted_at),'')=''
               ORDER BY no_resi""",
            (str(manifest_id or '').strip().upper(),),
        )
        hasil.extend(
            nomor for (nomor,) in forwarded
            if str(nomor or '').strip().upper() not in set(hasil)
        )
    return hasil

def _varian_nomor_resi_pajak(no_resi):
    """Nomor yang dianggap identitas Resi sama untuk pencarian snapshot Invoice.

    Nomor Resi dapat berubah hanya pada suffix PAJAK/NONPAJAK. Karena Invoice
    bersifat snapshot dan tidak ikut diubah ketika suffix Resi dikoreksi, lookup
    harus mengenali kedua bentuk nomor tersebut.
    """
    nomor = str(no_resi or "").strip().upper()
    if not nomor:
        return set()
    return {
        nomor,
        sesuaikan_nomor_resi_dengan_pajak(nomor, "PAJAK"),
        sesuaikan_nomor_resi_dengan_pajak(nomor, "NONPAJAK"),
    } - {""}

def _json_memuat_nomor_resi(value, kandidat):
    """True bila JSON/list/dict berisi scalar nomor Resi secara persis."""
    if isinstance(value, dict):
        return any(_json_memuat_nomor_resi(v, kandidat) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_json_memuat_nomor_resi(v, kandidat) for v in value)
    return str(value if value is not None else "").strip().upper() in kandidat

def _teks_memuat_nomor_resi(teks, kandidat):
    """Fallback untuk data_kolom lama yang mungkin bukan JSON valid."""
    raw = str(teks or "")
    for nomor in kandidat:
        if re.search(rf"(?<![A-Z0-9]){re.escape(nomor)}(?![A-Z0-9])", raw, re.I):
            return True
    return False

def _kumpulkan_nomor_resi_snapshot(value, *, izinkan_fallback=True):
    """Ambil kandidat nomor Resi dari snapshot JSON Invoice.

    Field eksplisit ``resi``/``no_resi`` diprioritaskan. Untuk snapshot lama
    yang tidak memiliki key baku, scalar tetap dikumpulkan sebagai fallback dan
    baru dicocokkan secara exact terhadap nomor Resi aktif.
    """
    eksplisit = set()
    fallback = set()

    def walk(node):
        if isinstance(node, dict):
            for key, val in node.items():
                key_norm = str(key or "").strip().casefold()
                if key_norm in {"resi", "no_resi", "nomor_resi"} and not isinstance(
                    val, (dict, list, tuple)
                ):
                    text = str(val if val is not None else "").strip().upper()
                    if text:
                        eksplisit.add(text)
                walk(val)
            return
        if isinstance(node, (list, tuple)):
            for val in node:
                walk(val)
            return
        text = str(node if node is not None else "").strip().upper()
        if text:
            fallback.add(text)

    walk(value)
    if eksplisit:
        return eksplisit
    return fallback if izinkan_fallback else set()

def ambil_invoice_terkait_resi(no_resi):
    """Ambil Invoice terkait Resi; error baca harus diteruskan ke pemanggil.

    Relasi ``invoice_resi`` adalah sumber utama. Fallback snapshot hanya dipakai
    untuk database legacy yang memang belum memiliki tabel ``invoice_resi`` atau
    ketika relasi tersedia tetapi belum berisi hasil. Kesalahan database lain
    tidak boleh disamarkan sebagai daftar kosong karena dapat membuka edit Resi
    yang sebenarnya sudah dipakai pada Invoice.
    """

    kandidat = _varian_nomor_resi_pajak(no_resi)
    if not kandidat:
        return []

    conn = None
    try:
        conn = get_db_connection()
        placeholders = ",".join("?" for _ in kandidat)
        try:
            rows_relasi = conn.execute(
                f"""
                SELECT DISTINCT h.no_invoice, h.status, h.tanggal,
                       h.updated_at, h.id
                FROM invoice_header AS h
                INNER JOIN invoice_resi AS ir ON ir.no_invoice = h.no_invoice
                WHERE UPPER(ir.no_resi) IN ({placeholders})
                  AND UPPER(COALESCE(h.status, '')) <> 'BATAL'
                ORDER BY h.updated_at DESC, h.id DESC
                """,
                tuple(kandidat),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            pesan_error = str(exc).lower()
            tabel_relasi_belum_tersedia = (
                "no such table" in pesan_error
                and "invoice_resi" in pesan_error
            )
            if not tabel_relasi_belum_tersedia:
                raise
            logger.info(
                "[Invoice] Tabel invoice_resi belum tersedia; memakai fallback snapshot legacy."
            )
            rows_relasi = None

        if rows_relasi:
            return [
                {
                    "no_invoice": str(row[0] or "").strip(),
                    "status": str(row[1] or "").strip().upper(),
                    "tanggal": str(row[2] or "").strip(),
                }
                for row in rows_relasi
                if str(row[0] or "").strip()
            ]

        # Fallback kompatibilitas untuk invoice legacy yang belum berhasil dibackfill.
        # Semua error pada query ini diteruskan; hasil kosong hanya berarti query
        # berhasil dan memang tidak menemukan snapshot yang memuat nomor Resi.
        rows = conn.execute(
            """
            SELECT h.no_invoice, h.status, h.tanggal,
                   d.data_kolom, h.metadata_json
            FROM invoice_header AS h
            INNER JOIN invoice_detail AS d
                ON d.no_invoice = h.no_invoice
            WHERE UPPER(COALESCE(h.status, '')) <> 'BATAL'
            ORDER BY h.updated_at DESC, h.id DESC, d.nomor_urut ASC
            """
        ).fetchall()

        hasil = []
        sudah = set()
        for no_invoice, status, tanggal, data_kolom, metadata_json in rows:
            cocok = False
            for raw in (data_kolom, metadata_json):
                if raw in (None, ""):
                    continue
                try:
                    parsed = json.loads(str(raw))
                except (TypeError, ValueError, json.JSONDecodeError):
                    parsed = None

                if parsed is not None and _json_memuat_nomor_resi(parsed, kandidat):
                    cocok = True
                    break
                if parsed is None and _teks_memuat_nomor_resi(raw, kandidat):
                    cocok = True
                    break

            invoice = str(no_invoice or "").strip()
            if cocok and invoice and invoice not in sudah:
                sudah.add(invoice)
                hasil.append({
                    "no_invoice": invoice,
                    "status": str(status or "").strip().upper(),
                    "tanggal": str(tanggal or "").strip(),
                })
        return hasil
    except sqlite3.Error as exc:
        logger.error(
            "[Invoice] Verifikasi keterkaitan Resi %s gagal; pemeriksaan harus dibatalkan: %s",
            no_resi,
            exc,
        )
        raise
    finally:
        _close(conn)

def _nomor_resi_snapshot_invoice_cursor(cursor, no_invoice):
    try:
        rows_relasi = cursor.execute(
            "SELECT no_resi FROM invoice_resi WHERE no_invoice = ? ORDER BY id ASC",
            (no_invoice,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows_relasi = []

    hasil = {
        str(row[0] or "").strip().upper()
        for row in rows_relasi
        if row and str(row[0] or "").strip()
    }
    if hasil:
        return hasil

    rows = cursor.execute(
        "SELECT data_kolom FROM invoice_detail WHERE no_invoice = ?",
        (no_invoice,),
    ).fetchall()
    for row in rows:
        raw = row[0] if row else None
        if raw in (None, ""):
            continue
        try:
            parsed = json.loads(str(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = None
        if parsed is not None:
            hasil.update(_kumpulkan_nomor_resi_snapshot(parsed, izinkan_fallback=False))
    return hasil

def _relasi_resi_invoice_cursor(cursor, no_invoice):
    """Relasi operasional Invoice-Resi sebagai pasangan (no_resi, kode_cabang).

    Mengembalikan None bila tidak ada baris relasi, supaya pemanggil dapat
    memakai fallback snapshot legacy yang memang tidak membawa cabang.
    """
    try:
        rows = cursor.execute(
            "SELECT no_resi, kode_cabang FROM invoice_resi "
            "WHERE no_invoice = ? ORDER BY id ASC",
            (no_invoice,),
        ).fetchall()
    except sqlite3.OperationalError:
        try:
            rows = [
                (row[0], None)
                for row in cursor.execute(
                    "SELECT no_resi FROM invoice_resi "
                    "WHERE no_invoice = ? ORDER BY id ASC",
                    (no_invoice,),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            return None
    hasil = []
    seen = set()
    for row in rows or []:
        nomor = str(row[0] or "").strip().upper() if row else ""
        cabang = str(row[1] or "").strip().upper() if row and len(row) > 1 else ""
        if not nomor or (nomor, cabang) in seen:
            continue
        seen.add((nomor, cabang))
        hasil.append((nomor, cabang or None))
    return hasil or None

def _selesaikan_resi_invoice_cursor(cursor, no_invoice):
    """Tandai Resi terkait Invoice sebagai SELESAI, tepat pada cabangnya.

    Nomor Resi yang sama dapat ada di cabang berbeda, jadi target tidak
    boleh dicari hanya dari nomor. Bila cabang tidak diketahui (relasi
    lama/snapshot legacy) dan nomor ditemukan di lebih dari satu cabang,
    Resi itu dilewati dan dicatat di log daripada menyentuh cabang yang
    salah. Resi yang sudah SELESAI tidak ditulis ulang agar revision dan
    antrean sync tidak churn.

    Return (True, "") atau (False, pesan) bila update target gagal.
    """
    relasi = _relasi_resi_invoice_cursor(cursor, no_invoice)
    if relasi is None:
        relasi = [
            (nomor, None)
            for nomor in sorted(_nomor_resi_snapshot_invoice_cursor(cursor, no_invoice))
        ]

    for nomor, cabang in relasi:
        if cabang:
            targets = cursor.execute(
                """
                SELECT no_resi, kode_cabang, status_resi FROM data_resi
                WHERE UPPER(no_resi) = UPPER(?) AND UPPER(kode_cabang) = UPPER(?)
                """,
                (nomor, cabang),
            ).fetchall()
        else:
            targets = cursor.execute(
                """
                SELECT no_resi, kode_cabang, status_resi FROM data_resi
                WHERE UPPER(no_resi) = UPPER(?)
                """,
                (nomor,),
            ).fetchall()
            if not targets:
                # Snapshot legacy dapat menyimpan varian PAJAK/NONPAJAK.
                kandidat = sorted(_varian_nomor_resi_pajak(nomor))
                if kandidat:
                    placeholders = ",".join("?" for _ in kandidat)
                    targets = cursor.execute(
                        f"""
                        SELECT no_resi, kode_cabang, status_resi FROM data_resi
                        WHERE UPPER(no_resi) IN ({placeholders})
                        """,
                        kandidat,
                    ).fetchall()
            cabang_target = {
                str(row[1] or "").strip().upper() for row in targets if row
            }
            if len(cabang_target) > 1:
                logger.warning(
                    "[Invoice] Resi %s pada Invoice %s ditemukan di cabang %s "
                    "tanpa cabang relasi yang jelas; penandaan SELESAI dilewati "
                    "agar cabang lain tidak ikut berubah.",
                    nomor, no_invoice, ", ".join(sorted(cabang_target)),
                )
                continue
        for nomor_aktif, cabang_aktif, status_aktif in targets:
            if str(status_aktif or "").strip().upper() == "SELESAI":
                continue
            if not _update_buku_gudang_cursor(
                cursor, nomor_aktif, cabang_aktif,
                {"status_resi": "SELESAI"}, {}, None, None,
            ):
                return False, f"Status Resi {nomor_aktif} gagal diperbarui."
    return True, ""

def _sinkronkan_status_sheet_snapshot_cursor(
    cursor, workbook_id, sheet_id, no_invoice, status, extra_meta=None
):
    """Samakan metadata sheet pada snapshot Workbook dengan status database.

    Tanpa sinkronisasi ini sheet yang statusnya diubah di luar jalur Simpan
    Workbook (mis. dibatalkan) dapat tampil seolah masih aktif saat Workbook
    dibuka kembali, karena UI membaca status dari metadata snapshot.
    """
    if not workbook_id:
        return
    wb_row = cursor.execute(
        "SELECT snapshot_json FROM invoice_workbook WHERE workbook_id = ? LIMIT 1",
        (workbook_id,),
    ).fetchone()
    snapshot_raw = str(wb_row[0] or "") if wb_row else ""
    try:
        snapshot_data = json.loads(snapshot_raw) if snapshot_raw else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        snapshot_data = {}
    if not isinstance(snapshot_data, dict) or not snapshot_data:
        cursor.execute(
            "UPDATE invoice_workbook SET updated_at = CURRENT_TIMESTAMP "
            "WHERE workbook_id = ?",
            (workbook_id,),
        )
        return
    custom = snapshot_data.get("custom")
    if not isinstance(custom, dict):
        custom = {}
        snapshot_data["custom"] = custom
    all_meta = custom.get("kargoInvoiceSheets")
    if not isinstance(all_meta, dict):
        all_meta = {}
        custom["kargoInvoiceSheets"] = all_meta
    sheet_key = str(sheet_id or "")
    sheet_meta = all_meta.get(sheet_key)
    if not isinstance(sheet_meta, dict):
        sheet_meta = {}
        all_meta[sheet_key] = sheet_meta
    sheet_meta.update({
        "no_invoice": str(no_invoice or "").strip().upper(),
        "status": str(status or "").strip().upper(),
    })
    if isinstance(extra_meta, dict):
        sheet_meta.update(extra_meta)
    cursor.execute(
        "UPDATE invoice_workbook SET snapshot_json = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE workbook_id = ?",
        (json.dumps(snapshot_data, ensure_ascii=False), workbook_id),
    )


def ambil_info_pembatalan_invoice(no_invoice):
    """Info terkini untuk dialog Batalkan Invoice, langsung dari database.

    Mengembalikan dict berisi status, client, total, total pembayaran, dan
    daftar Resi yang akan dilepas, atau None bila Invoice tidak ditemukan.
    """
    invoice = str(no_invoice or "").strip().upper()
    if not invoice:
        return None
    conn = None
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT status, client, total_akhir, workbook_id, sheet_id "
            "FROM invoice_header WHERE no_invoice = ? LIMIT 1",
            (invoice,),
        ).fetchone()
        if not row:
            return None
        pembayaran = conn.execute(
            "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment "
            "WHERE no_invoice = ?",
            (invoice,),
        ).fetchone()
        try:
            relasi = conn.execute(
                "SELECT no_resi, kode_cabang FROM invoice_resi "
                "WHERE no_invoice = ? ORDER BY no_resi",
                (invoice,),
            ).fetchall()
        except sqlite3.Error:
            relasi = []
        return {
            "no_invoice": invoice,
            "status": str(row[0] or "").strip().upper(),
            "client": str(row[1] or "").strip(),
            "total_akhir": max(0, int(row[2] or 0)),
            "total_pembayaran": int(pembayaran[0] or 0) if pembayaran else 0,
            "workbook_id": str(row[3] or "").strip(),
            "sheet_id": str(row[4] or "").strip(),
            "daftar_resi": [
                {
                    "no_resi": str(item[0] or "").strip().upper(),
                    "kode_cabang": str(item[1] or "").strip().upper(),
                }
                for item in relasi
                if str(item[0] or "").strip()
            ],
        }
    finally:
        _close(conn)


def ubah_status_penagihan_invoice(
    no_invoice, status_baru, kode_cabang=None,
    kategori_batal="", catatan_batal="",
):
    """Ubah status Invoice secara atomic.

    ``LUNAS`` menandai Resi terkait sebagai ``SELESAI``. ``BATAL`` melepas
    relasi operasional Resi, tetapi tetap mempertahankan header, detail, dan
    metadata Invoice sebagai arsip. ``LUNAS`` dan ``BATAL`` bersifat terminal.
    Pembatalan wajib menyertakan kategori alasan; siapa/kapan/alasannya
    disimpan pada metadata Invoice dan metadata sheet snapshot Workbook.
    """

    invoice = str(no_invoice or "").strip().upper()
    status = str(status_baru or "").strip().upper()
    if not invoice:
        return False, "Nomor invoice tidak boleh kosong."
    if status not in {"BELUM LUNAS", "LUNAS", "MACET", "BATAL"}:
        return False, "Status penagihan tidak valid."
    kategori_batal = " ".join(str(kategori_batal or "").split())
    catatan_batal = str(catatan_batal or "").strip()
    if status == "BATAL" and not kategori_batal:
        return False, "Alasan pembatalan Invoice wajib diisi."

    cabang = _kode_cabang_aktif(kode_cabang)
    try:
        _pastikan_boleh_kelola_penagihan()
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError as exc:
        return False, str(exc)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        existing = cursor.execute(
            "SELECT status, workbook_id, total_akhir, sheet_id, metadata_json "
            "FROM invoice_header WHERE no_invoice = ? LIMIT 1",
            (invoice,),
        ).fetchone()
        if not existing:
            conn.rollback()
            return False, f"Invoice {invoice} tidak ditemukan."

        status_lama = str(existing[0] or "").strip().upper()
        workbook_id = str(existing[1] or "").strip()
        total_tagihan = max(0, int(existing[2] or 0))
        sheet_id = str(existing[3] or "").strip()
        metadata_lama = existing[4]
        if status_lama == status:
            conn.rollback()
            return True, f"Invoice {invoice} sudah berstatus {status}."
        if status_lama == "LUNAS":
            conn.rollback()
            return False, (
                f"Invoice {invoice} sudah LUNAS dan tidak dapat dibatalkan "
                "atau dikembalikan ke status penagihan sebelumnya."
            )
        if status_lama == "BATAL":
            conn.rollback()
            return False, (
                f"Invoice {invoice} sudah BATAL dan statusnya tidak dapat diaktifkan kembali."
            )
        pembayaran = cursor.execute(
            "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
            (invoice,),
        ).fetchone()
        total_pembayaran = int(pembayaran[0] or 0) if pembayaran else 0
        if status == "LUNAS" and not (
            total_tagihan > 0 and total_pembayaran >= total_tagihan
        ):
            # LUNAS harus berasal dari pembayaran nyata, sama seperti
            # _status_invoice_berdasarkan_pembayaran. Tanpa cek ini invoice
            # dapat ditutup dan Resi diselesaikan tanpa uang masuk.
            conn.rollback()
            return False, (
                f"Invoice {invoice} belum dapat ditandai LUNAS: pembayaran "
                f"tercatat Rp {total_pembayaran:,} dari total "
                f"Rp {total_tagihan:,}. Catat pembayaran pelunasannya "
                "terlebih dahulu."
            )
        if status == "BELUM LUNAS" and total_pembayaran > 0:
            conn.rollback()
            return False, (
                f"Invoice {invoice} sudah menerima pembayaran "
                f"Rp {total_pembayaran:,}, sehingga statusnya mengikuti "
                "pembayaran tersebut dan tidak dapat dikembalikan ke "
                "BELUM LUNAS secara manual."
            )
        if status == "MACET" and total_tagihan > 0 and total_pembayaran >= total_tagihan:
            conn.rollback()
            return False, (
                f"Invoice {invoice} sudah terbayar penuh "
                f"Rp {total_pembayaran:,}; statusnya LUNAS, bukan MACET."
            )
        if status == "BATAL" and total_pembayaran > 0:
            conn.rollback()
            return False, (
                f"Invoice {invoice} sudah menerima pembayaran Rp {total_pembayaran:,}. "
                "Catat pengembalian dana terlebih dahulu sebelum membatalkan invoice."
            )

        actor_id, actor_username, actor_name = _audit_actor_values()
        pembatalan = None
        jumlah_resi_dilepas = 0
        if status == "BATAL":
            pembatalan = {
                "kategori": kategori_batal,
                "catatan": catatan_batal,
                "oleh_user_id": actor_id,
                "oleh_username": actor_username,
                "oleh_nama": actor_name,
                "pada": datetime.now().isoformat(timespec="seconds"),
            }
            try:
                metadata = json.loads(str(metadata_lama or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            metadata["pembatalan"] = pembatalan
            cursor.execute(
                """
                UPDATE invoice_header
                SET status = ?, metadata_json = ?,
                    updated_at = CURRENT_TIMESTAMP,
                    updated_by_user_id = ?, updated_by_username = ?,
                    updated_by_name = ?
                WHERE no_invoice = ?
                """,
                (
                    status, json.dumps(metadata, ensure_ascii=False),
                    actor_id, actor_username, actor_name, invoice,
                ),
            )
        else:
            cursor.execute(
                """
                UPDATE invoice_header
                SET status = ?, updated_at = CURRENT_TIMESTAMP,
                    updated_by_user_id = ?, updated_by_username = ?,
                    updated_by_name = ?
                WHERE no_invoice = ?
                """,
                (status, actor_id, actor_username, actor_name, invoice),
            )

        _sinkronkan_status_sheet_snapshot_cursor(
            cursor, workbook_id, sheet_id, invoice, status,
            {"pembatalan": pembatalan} if pembatalan else None,
        )

        if status == "BATAL":
            # invoice_detail dan metadata_json tetap menjadi arsip snapshot.
            # Relasi invoice_resi adalah relasi operasional aktif, sehingga dilepas
            # agar Resi dapat kembali ke Billing Queue dan ditautkan ke Invoice baru.
            cursor.execute(
                "DELETE FROM invoice_resi WHERE no_invoice = ?",
                (invoice,),
            )
            jumlah_resi_dilepas = max(0, cursor.rowcount)

        if status == "LUNAS":
            selesai, pesan_selesai = _selesaikan_resi_invoice_cursor(cursor, invoice)
            if not selesai:
                conn.rollback()
                return False, pesan_selesai

        conn.commit()
        if status == "BATAL":
            return True, (
                f"Invoice {invoice} berhasil dibatalkan. "
                f"{jumlah_resi_dilepas} Resi dilepas dan kembali dapat "
                "ditagihkan melalui Manifest Penagihan."
            )
        return True, f"Invoice {invoice} berhasil ditandai {status}."
    except sqlite3.Error as exc:
        _rollback(conn)
        logger.error("[Invoice] Gagal mengubah status penagihan %s: %s", invoice, exc)
        return False, f"Gagal mengubah status penagihan: {exc}"
    finally:
        _close(conn)

def cek_proteksi_invoice_resi(no_resi, perubahan=None, kode_cabang=None):
    """Klasifikasikan warning Edit Resi yang sudah masuk Invoice.

    Return dict tidak memblokir update di backend. Keputusan lanjut/batal tetap
    berada di UI supaya koreksi Resi sah masih dimungkinkan. Invoice tetap
    merupakan snapshot dan tidak diubah otomatis.
    """
    invoices = ambil_invoice_terkait_resi(no_resi)
    hasil = {
        "terkait": bool(invoices),
        "invoices": invoices,
        "perubahan_finansial": False,
    }
    if not invoices or not perubahan:
        return hasil

    row = _fetchone(
        """
        SELECT jenis_pajak, subtotal_ongkir, total_ongkir, pembayaran
        FROM data_resi
        WHERE no_resi = ? AND kode_cabang = ?
        LIMIT 1
        """,
        (
            str(no_resi or "").strip().upper(),
            _kode_cabang_aktif(kode_cabang),
        ),
    )
    if row is None:
        return hasil

    lama = {
        "jenis_pajak": str(row[0] or "NONPAJAK").strip().upper(),
        "subtotal_ongkir": int(row[1] or 0),
        "total_ongkir": int(row[2] or 0),
        "pembayaran": str(row[3] or "").strip().upper(),
    }

    for key in ("jenis_pajak", "pembayaran"):
        if key in perubahan:
            baru = str(perubahan.get(key) or "").strip().upper()
            if baru != lama[key]:
                hasil["perubahan_finansial"] = True
                return hasil

    for key in ("subtotal_ongkir", "total_ongkir"):
        if key in perubahan:
            try:
                baru = int(float(perubahan.get(key) or 0))
            except (TypeError, ValueError):
                baru = 0
            if baru != lama[key]:
                hasil["perubahan_finansial"] = True
                return hasil

    return hasil

# ==============================================================================
# 06. INVOICE — TAGIHAN & TEMPLATE JSON
# ==============================================================================

def ambil_daftar_cabang_billing():
    """Daftar cabang untuk filter Billing Queue."""
    try:
        return _fetchall(
            """
            SELECT kode_cabang, nama_cabang
            FROM data_cabang
            ORDER BY nama_cabang COLLATE NOCASE ASC, kode_cabang ASC
            """
        )
    except sqlite3.Error as exc:
        logger.error("[Invoice] Gagal memuat daftar cabang billing: %s", exc)
        return []


def cek_revision_resi(no_resi, expected_revision, kode_cabang=None):
    """Memastikan Resi masih pada revision yang dilihat saat dipilih untuk Invoice."""
    nomor = str(no_resi or "").strip().upper()
    if not nomor:
        return False, None
    try:
        revision_diharapkan = int(expected_revision)
    except (TypeError, ValueError):
        return False, None

    cabang = _kode_cabang_aktif(kode_cabang)
    if not cabang:
        return False, None
    try:
        conn = get_db_connection()
        row = conn.execute(
            """
            SELECT revision
            FROM data_resi
            WHERE UPPER(no_resi) = UPPER(?) AND kode_cabang = ?
            LIMIT 1
            """,
            (nomor, cabang),
        ).fetchone()
        if row is None:
            return False, None
        revision_sekarang = int(row[0] or 0)
        return revision_sekarang == revision_diharapkan, revision_sekarang
    except (sqlite3.Error, TypeError, ValueError) as exc:
        logger.error("[Invoice] Gagal cek revision Resi %s: %s", nomor, exc)
        return False, None
    finally:
        _close(locals().get("conn"))


def ambil_resi_belum_ditagihkan(
    kode_cabang=None,
    *,
    semua_cabang=False,
    kode_cabang_list=None,
    keyword="",
    tanggal_awal=None,
    tanggal_akhir=None,
    limit=1000,
):
    """Ambil Resi yang belum terhubung ke Invoice aktif untuk Billing Queue."""

    cabang = _kode_cabang_aktif(kode_cabang) if not semua_cabang else ""
    keyword = str(keyword or "").strip().casefold()
    try:
        batas = max(1, min(int(limit), 5000))
    except (TypeError, ValueError):
        batas = 1000

    where = [
        "COALESCE(TRIM(r.deleted_at), '') = ''",
        """
        NOT EXISTS (
            SELECT 1
            FROM invoice_resi AS ir
            LEFT JOIN invoice_header AS ih ON ih.no_invoice = ir.no_invoice
            WHERE UPPER(ir.no_resi) = UPPER(r.no_resi)
              AND (
                  UPPER(COALESCE(ir.kode_cabang, '')) = UPPER(r.kode_cabang)
                  OR ir.kode_cabang IS NULL
              )
              AND (
                  ih.no_invoice IS NULL
                  OR UPPER(COALESCE(ih.status, '')) <> 'BATAL'
              )
        )
        """
    ]
    params = []

    session_allowed = {
        _upper(item.get("kode_cabang"))
        for item in (CURRENT_SESSION.get("allowed_branches") or [])
        if isinstance(item, dict) and _upper(item.get("kode_cabang"))
    }
    if not session_allowed:
        cabang_sesi = _kode_cabang_aktif()
        if cabang_sesi:
            session_allowed = {cabang_sesi}

    if semua_cabang:
        requested = [
            _upper(item)
            for item in (kode_cabang_list or [])
            if _upper(item)
        ]
        requested = list(dict.fromkeys(requested))
        if not requested:
            raise ValueError(
                "Daftar cabang yang diizinkan kosong; Billing Queue lintas cabang dibatalkan."
            )
        if not session_allowed:
            raise PermissionError(
                "Daftar akses cabang sesi tidak tersedia. Billing Queue lintas cabang dibatalkan."
            )
        tidak_diizinkan = set(requested) - session_allowed
        if tidak_diizinkan:
            raise PermissionError(
                "Billing Queue meminta cabang di luar akses sesi: "
                + ", ".join(sorted(tidak_diizinkan))
            )
        placeholders = ",".join("?" for _ in requested)
        where.append(f"r.kode_cabang IN ({placeholders})")
        params.extend(requested)
    else:
        if not cabang:
            raise ValueError(
                "Kode cabang aktif tidak tersedia. Pilih cabang yang valid atau login ulang."
            )
        if session_allowed and cabang not in session_allowed:
            raise PermissionError(
                f"Cabang {cabang} tidak tercantum dalam akses cabang sesi."
            )
        where.append("r.kode_cabang = ?")
        params.append(cabang)
    if tanggal_awal:
        where.append("DATE(r.tanggal_masuk) >= DATE(?)")
        params.append(str(tanggal_awal))
    if tanggal_akhir:
        where.append("DATE(r.tanggal_masuk) <= DATE(?)")
        params.append(str(tanggal_akhir))
    if keyword:
        pola = f"%{keyword}%"
        where.append(
            """
            (
                LOWER(COALESCE(r.no_resi, '')) LIKE ? OR
                LOWER(COALESCE(r.pengirim, '')) LIKE ? OR
                LOWER(COALESCE(r.penerima, '')) LIKE ? OR
                LOWER(COALESCE(r.kota_tujuan, '')) LIKE ? OR
                LOWER(COALESCE(r.nama_barang, '')) LIKE ?
            )
            """
        )
        params.extend([pola] * 5)

    params.append(batas)
    conn = None
    try:
        conn = get_db_connection()
        rows = conn.execute(
            f"""
            SELECT r.no_resi, r.kode_cabang, r.tanggal_masuk,
                   COALESCE(r.pengirim, ''), COALESCE(r.penerima, ''),
                   COALESCE(r.kota_tujuan, ''), COALESCE(r.nama_barang, ''),
                   COALESCE(r.koli, 0), COALESCE(r.berat, 0),
                   COALESCE(r.cbm, 0),
                   COALESCE(r.total_ongkir, 0),
                   COALESCE(r.jenis_pajak, 'NONPAJAK'),
                   r.subtotal_ongkir,
                   COALESCE(r.status_resi, ''),
                   COALESCE(r.revision, 0)
            FROM v_data_resi AS r
            WHERE {' AND '.join(where)}
            ORDER BY DATE(r.tanggal_masuk) DESC, r.no_resi DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        rincian_per_resi = ambil_rincian_resi_batch([row[0] for row in rows])
        return [
            {
                "no_resi": str(row[0] or "").strip().upper(),
                "kode_cabang": str(row[1] or "").strip().upper(),
                "tanggal": str(row[2] or "").strip(),
                "pengirim": str(row[3] or "").strip().upper(),
                "penerima": str(row[4] or "").strip().upper(),
                "tujuan": str(row[5] or "").strip().upper(),
                "nama_barang": str(row[6] or "").strip().upper(),
                "koli": str(row[7] if row[7] is not None else "0"),
                "berat": str(row[8] if row[8] is not None else "0"),
                "kubik": str(row[9] if row[9] is not None else "0"),
                # Tetap expose total untuk kebutuhan tampilan Billing Queue,
                # tetapi Invoice akan memakai subtotal_ongkir sebagai dasar pajak.
                "ongkir": str(row[10] if row[10] is not None else "0"),
                "jenis_pajak": str(row[11] or "NONPAJAK").strip().upper(),
                "subtotal_ongkir": (
                    None if row[12] is None else str(row[12])
                ),
                "status_resi": str(row[13] or "").strip().upper(),
                "revision": int(row[14] or 0),
                "rincian": rincian_per_resi.get(
                    str(row[0] or "").strip().upper(), []
                ),
            }
            for row in rows
        ]
    except sqlite3.Error as exc:
        logger.error("[Invoice] Gagal memuat Billing Queue: %s", exc)
        raise
    finally:
        _close(conn)


def _item_invoice_memiliki_kolom_resi(items):
    """True jika snapshot detail memuat field identitas Resi."""
    for item in items or []:
        raw = item.get("data_kolom") if isinstance(item, dict) else None
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                data = {}
        if isinstance(data, dict) and any(
            str(key or "").strip().casefold() in {"resi", "no_resi", "nomor_resi"}
            for key in data
        ):
            return True
    return False


def _sumber_resi_dari_item_invoice(items):
    """Ambil nomor Resi eksplisit dari kolom RESI pada detail Invoice."""
    hasil = {}
    for item in items or []:
        raw = item.get("data_kolom") if isinstance(item, dict) else None
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        if not isinstance(data, dict):
            continue
        for key, value in data.items():
            if str(key or "").strip().casefold() not in {"resi", "no_resi", "nomor_resi"}:
                continue
            nomor = str(value or "").strip().upper()
            if nomor:
                hasil[nomor] = {"no_resi": nomor, "kode_cabang": None, "revision": None}
    return list(hasil.values())


def _resolve_resi_aktif_cursor(cursor, nomor_resi, kode_cabang=None):
    nomor = str(nomor_resi or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    if not nomor:
        return None
    kandidat = [nomor]
    kandidat.extend(
        varian for varian in sorted(_varian_nomor_resi_pajak(nomor))
        if varian not in kandidat
    )
    for kandidat_nomor in kandidat:
        query = """
            SELECT no_resi, kode_cabang
            FROM data_resi
            WHERE UPPER(no_resi) = UPPER(?)
              AND COALESCE(TRIM(deleted_at), '') = ''
        """
        params = [kandidat_nomor]
        if cabang:
            query += " AND UPPER(kode_cabang) = ?"
            params.append(cabang)
        rows = cursor.execute(query, params).fetchall()
        if len(rows) > 1:
            raise ValueError(
                f"Nomor Resi {nomor} ditemukan di beberapa cabang. Cantumkan cabang sumber yang benar."
            )
        if rows:
            return (
                str(rows[0][0] or "").strip().upper(),
                str(rows[0][1] or "").strip().upper() or None,
            )
    return None


def _sinkronkan_invoice_resi_cursor(cursor, no_invoice, items, source_resi=None):
    """Sinkronkan relasi Invoice-Resi secara diferensial.

    Hanya relasi yang benar-benar ditambah, dihapus, atau berubah cabang yang
    ditulis. Menghapus lalu memasukkan ulang seluruh relasi setiap kali Workbook
    disimpan akan membuat outbox menghasilkan DELETE+INSERT untuk semua Resi,
    termasuk pada sheet yang tidak diedit, dan memicu konflik sync yang tidak perlu.
    """
    sumber = source_resi if isinstance(source_resi, (list, tuple, set)) else []
    if not sumber and _item_invoice_memiliki_kolom_resi(items):
        sumber = _sumber_resi_dari_item_invoice(items)
    if not sumber and not _item_invoice_memiliki_kolom_resi(items):
        return False

    desired = {}
    for item in sumber:
        if isinstance(item, dict):
            nomor_snapshot = str(
                item.get("no_resi") or item.get("resi") or item.get("nomor_resi") or ""
            ).strip().upper()
            kode_cabang_snapshot = str(item.get("kode_cabang") or "").strip().upper() or None
        else:
            nomor_snapshot = str(item or "").strip().upper()
            kode_cabang_snapshot = None
        if not nomor_snapshot:
            continue
        resolved = _resolve_resi_aktif_cursor(
            cursor, nomor_snapshot, kode_cabang_snapshot
        )
        if resolved:
            resolved_no = str(resolved[0] or "").strip().upper()
            if resolved_no:
                desired[resolved_no] = (
                    resolved_no,
                    str(resolved[1] or "").strip().upper() or None,
                )

    rows = cursor.execute(
        "SELECT no_resi, kode_cabang FROM invoice_resi WHERE no_invoice = ?",
        (no_invoice,),
    ).fetchall()
    existing = {
        str(row[0] or "").strip().upper(): (
            str(row[0] or "").strip().upper(),
            str(row[1] or "").strip().upper() or None,
        )
        for row in rows
        if str(row[0] or "").strip()
    }

    changed = False
    # Hapus hanya relasi yang memang sudah tidak ada pada data invoice terbaru.
    for no_resi in sorted(set(existing) - set(desired)):
        cursor.execute(
            "DELETE FROM invoice_resi WHERE no_invoice = ? AND UPPER(no_resi) = ?",
            (no_invoice, no_resi),
        )
        changed = changed or cursor.rowcount > 0

    for no_resi in sorted(desired):
        desired_row = desired[no_resi]
        current_row = existing.get(no_resi)
        if current_row is None:
            cursor.execute(
                """
                INSERT INTO invoice_resi (no_invoice, no_resi, kode_cabang)
                VALUES (?, ?, ?)
                """,
                (
                    no_invoice, desired_row[0], desired_row[1],
                ),
            )
            changed = changed or cursor.rowcount > 0
            continue

        if current_row[1] != desired_row[1]:
            cursor.execute(
                """
                UPDATE invoice_resi
                SET kode_cabang = ?
                WHERE no_invoice = ? AND UPPER(no_resi) = ?
                """,
                (
                    desired_row[1], no_invoice, no_resi,
                ),
            )
            changed = changed or cursor.rowcount > 0

    return changed


def dapatkan_sequence_invoice_baru(prefix=None):
    """Preview sequence Invoice dari counter server; bukan reservasi/nomor final."""
    try:
        preview = numbering_service.peek_next_number(
            "INVOICE",
            numbering_service.CENTRAL_INVOICE_BRANCH,
            tanggal=datetime.now().strftime("%Y-%m-%d"),
        )
        return int(preview.sequence)
    except Exception as exc:
        logger.warning("[Invoice] Preview sequence tidak tersedia: %s", exc)
        return None

def _alokasikan_nomor_invoice_otomatis_cursor(cursor, header):
    result = numbering_service.allocate_number_cursor(
        cursor, "INVOICE", numbering_service.CENTRAL_INVOICE_BRANCH,
        tanggal=header.get("tanggal"),
    )
    return result.nomor

def _validasi_source_resi_invoice_cursor(cursor, source_resi, no_invoice=None):
    """Validasi Resi sumber, revision, status aktif, dan eksklusivitas Invoice."""
    sumber = source_resi if isinstance(source_resi, (list, tuple, set)) else []
    sudah_diperiksa = set()
    for item in sumber:
        if isinstance(item, dict):
            nomor = str(item.get("no_resi") or item.get("resi") or item.get("nomor_resi") or "").strip().upper()
            kode_cabang = str(item.get("kode_cabang") or "").strip().upper()
            raw_revision = item.get("revision")
        else:
            nomor = str(item or "").strip().upper()
            kode_cabang = ""
            raw_revision = None
        if not nomor or nomor in sudah_diperiksa:
            continue
        sudah_diperiksa.add(nomor)

        kandidat = sorted(_varian_nomor_resi_pajak(nomor))
        placeholders = ",".join("?" for _ in kandidat)
        query = f"""
            SELECT no_resi, kode_cabang, revision
            FROM data_resi
            WHERE UPPER(no_resi) IN ({placeholders})
              AND COALESCE(TRIM(deleted_at), '') = ''
        """
        params = list(kandidat)
        if kode_cabang:
            query += " AND UPPER(kode_cabang) = ?"
            params.append(kode_cabang)
        rows = cursor.execute(query, params).fetchall()

        revision_diharapkan = None
        if raw_revision not in (None, ""):
            try:
                revision_diharapkan = int(raw_revision)
            except (TypeError, ValueError):
                return f"Revision Resi {nomor} tidak valid. Muat ulang Billing Queue."

        if not rows:
            # Resi dari Billing Queue wajib masih aktif. Referensi manual yang
            # bukan Resi lokal tetap boleh ditulis sebagai informasi eksternal.
            if revision_diharapkan is not None:
                return f"Resi sumber {nomor} tidak ditemukan atau sudah dihapus. Muat ulang Billing Queue."
            continue
        if len(rows) > 1:
            return f"Nomor Resi {nomor} ditemukan di beberapa cabang. Pilih Resi berdasarkan cabang yang benar."

        no_resi_aktif, cabang_aktif, revision_sekarang = rows[0]
        if revision_diharapkan is not None and int(revision_sekarang or 0) != revision_diharapkan:
            return (
                f"Resi {nomor} sudah berubah sejak dipilih. "
                "Muat ulang Billing Queue sebelum menyimpan Invoice."
            )

        # Satu Resi aktif hanya boleh terhubung ke satu Invoice yang belum BATAL.
        query_relasi = f"""
            SELECT ir.no_invoice
            FROM invoice_resi AS ir
            LEFT JOIN invoice_header AS ih ON ih.no_invoice = ir.no_invoice
            WHERE UPPER(ir.no_resi) IN ({placeholders})
              AND (UPPER(ir.kode_cabang) = UPPER(?) OR ir.kode_cabang IS NULL)
              AND (
                  ih.no_invoice IS NULL
                  OR UPPER(COALESCE(ih.status, '')) <> 'BATAL'
              )
        """
        params_relasi = [*kandidat, str(cabang_aktif or "").strip().upper()]
        if no_invoice:
            query_relasi += " AND UPPER(ir.no_invoice) <> UPPER(?)"
            params_relasi.append(str(no_invoice).strip().upper())
        query_relasi += " LIMIT 1"
        relasi = cursor.execute(query_relasi, params_relasi).fetchone()
        if relasi:
            return (
                f"Resi {no_resi_aktif} sudah terhubung dengan Invoice {relasi[0]}. "
                "Resi yang sama tidak dapat ditagihkan ke Invoice lain."
            )
    return None


def _upsert_invoice_workbook_cursor(cursor, workbook_data, now):
    """Upsert Workbook hanya jika payload atau metadata memang berubah."""
    workbook_id = str(workbook_data.get("workbook_id") or "").strip()
    no_workbook = str(workbook_data.get("no_workbook") or "").strip().upper()
    if not workbook_id:
        workbook_id = "WB-" + uuid.uuid4().hex[:20].upper()
        workbook_data["workbook_id"] = workbook_id
    if not no_workbook:
        no_workbook = "WB-" + uuid.uuid4().hex[:10].upper()
        workbook_data["no_workbook"] = no_workbook

    desired = {
        "no_workbook": no_workbook,
        "client": str(workbook_data.get("client") or "").strip().upper(),
        "tanggal": str(workbook_data.get("tanggal") or "").strip(),
        "snapshot_json": str(workbook_data.get("snapshot_json") or ""),
        "sheet_order_json": str(workbook_data.get("sheet_order_json") or "[]"),
        "metadata_json": str(workbook_data.get("metadata_json") or "{}"),
    }

    existing = cursor.execute(
        """SELECT no_workbook, client, tanggal, snapshot_json,
                  sheet_order_json, metadata_json
           FROM invoice_workbook WHERE workbook_id = ? LIMIT 1""",
        (workbook_id,),
    ).fetchone()

    def _canonical_json_text(value):
        text = str(value or "")
        try:
            parsed = json.loads(text) if text else {}
            return json.dumps(
                parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return text

    if existing:
        current = {
            "no_workbook": str(existing[0] or "").strip().upper(),
            "client": str(existing[1] or "").strip().upper(),
            "tanggal": str(existing[2] or "").strip(),
            "snapshot_json": str(existing[3] or ""),
            "sheet_order_json": str(existing[4] or "[]"),
            "metadata_json": str(existing[5] or "{}"),
        }
        if (
            current["no_workbook"] == desired["no_workbook"]
            and current["client"] == desired["client"]
            and current["tanggal"] == desired["tanggal"]
            and _canonical_json_text(current["snapshot_json"]) == _canonical_json_text(desired["snapshot_json"])
            and _canonical_json_text(current["sheet_order_json"]) == _canonical_json_text(desired["sheet_order_json"])
            and _canonical_json_text(current["metadata_json"]) == _canonical_json_text(desired["metadata_json"])
        ):
            # Hindari UPDATE timestamp/audit yang memicu outbox baru ketika
            # admin menyimpan Workbook tanpa perubahan isi yang persisten.
            return workbook_id

        actor_id, actor_username, actor_name = _audit_actor_values()
        cursor.execute(
            """UPDATE invoice_workbook
               SET no_workbook = ?, client = ?, tanggal = ?, snapshot_json = ?,
                   sheet_order_json = ?, metadata_json = ?, updated_at = ?,
                   updated_by_user_id = ?, updated_by_username = ?, updated_by_name = ?
               WHERE workbook_id = ?""",
            (
                desired["no_workbook"], desired["client"], desired["tanggal"],
                desired["snapshot_json"], desired["sheet_order_json"],
                desired["metadata_json"], now,
                actor_id, actor_username, actor_name, workbook_id,
            ),
        )
        return workbook_id

    actor_id, actor_username, actor_name = _audit_actor_values()
    cursor.execute(
        """INSERT INTO invoice_workbook (
               workbook_id, no_workbook, client, tanggal, snapshot_json,
               sheet_order_json, metadata_json, updated_at,
               created_by_user_id, created_by_username, created_by_name,
               updated_by_user_id, updated_by_username, updated_by_name
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            workbook_id, desired["no_workbook"], desired["client"], desired["tanggal"],
            desired["snapshot_json"], desired["sheet_order_json"], desired["metadata_json"],
            now, actor_id, actor_username, actor_name,
            actor_id, actor_username, actor_name,
        ),
    )
    return workbook_id


def _label_sheet_invoice(no_invoice, fallback_order=0):
    """Buat label sheet Univer dari bagian nomor urut invoice.

    Nomor invoice resmi tetap disimpan lengkap (mis. 0004/INV/MKT-SUB/26).
    Nama sheet hanya label pendek yang mewakili bagian nomor urutnya (0004).
    """
    nomor = str(no_invoice or "").strip().upper()
    if not nomor:
        return ""

    # Format aktif numbering_service: SEQUENCE/INV/MKT-SUB/YY.
    # Ambil bagian pertama agar suffix tahun (mis. 26) tidak terbaca sebagai
    # nomor sheet.
    bagian = re.split(r"[/\\]", nomor, maxsplit=1)[0].strip()
    if bagian.isdigit() and len(bagian) >= 4:
        return bagian.zfill(4)

    # Kompatibilitas format lama: INV/YY/SEQUENCE atau INV-YY-SEQUENCE.
    angka = re.findall(r"\d+", nomor)
    urutan = ""
    if angka:
        if len(angka) >= 2 and len(angka[-1]) <= 2:
            # Bila format lama mengakhiri nomor dengan tahun dua digit,
            # gunakan komponen numeric tepat sebelumnya.
            urutan = angka[-2]
        else:
            urutan = angka[-1]

    if urutan:
        return urutan.zfill(4)

    # Nomor invoice yang tidak mengikuti pola numerik hanya mungkin berasal
    # dari data legacy/manual. Gunakan urutan sheet sebagai fallback aman,
    # bukan nama invoice lengkap yang mungkin mengandung karakter '/'.
    try:
        fallback = max(1, int(fallback_order) + 1)
    except (TypeError, ValueError):
        fallback = 1
    return str(fallback).zfill(4)



def _status_invoice_berdasarkan_pembayaran(total_tagihan, total_dibayar, status_sebelumnya=""):
    """Turunkan status invoice dari total dan transaksi pembayaran yang nyata.

    Status LUNAS hanya sah bila total tagihan positif dan pembayaran tersimpan
    telah mencapai total tersebut. BATAL/MACET legacy tetap dipertahankan; fungsi
    ini tidak membuat status BATAL baru.
    """
    status_lama = str(status_sebelumnya or "").strip().upper()
    if status_lama in {"BATAL", "MACET"}:
        return status_lama
    try:
        total = max(0, int(total_tagihan or 0))
    except (TypeError, ValueError):
        total = 0
    try:
        dibayar = max(0, int(total_dibayar or 0))
    except (TypeError, ValueError):
        dibayar = 0
    if total > 0 and dibayar >= total:
        return "LUNAS"
    if dibayar > 0:
        return "CICILAN"
    return "BELUM LUNAS"

def _simpan_header_invoice(cursor, header, no_invoice, now, is_update):
    workbook_id = str(header.get("workbook_id") or "").strip()
    sheet_id = str(header.get("sheet_id") or "").strip()
    sheet_name = _label_sheet_invoice(
        no_invoice, header.get("sheet_order", 0)
    ) if no_invoice else (str(header.get("sheet_name") or "Sheet 1").strip() or "Sheet 1")
    header["sheet_name"] = sheet_name
    try:
        sheet_order = max(0, int(header.get("sheet_order", 0) or 0))
    except (TypeError, ValueError):
        sheet_order = 0

    if is_update:
        existing = cursor.execute(
            """SELECT status, total_akhir, tanggal, client, tipe_invoice,
                      jenis_pajak, subtotal, metadata_json, template_version,
                      workbook_id, sheet_id, sheet_name, sheet_order
               FROM invoice_header WHERE no_invoice = ? LIMIT 1""",
            (no_invoice,),
        ).fetchone()
        if not existing:
            return "Invoice yang akan diperbarui tidak ditemukan."

        status_existing = str(existing[0] or "").strip().upper()
        total_existing = max(0, int(existing[1] or 0))
        paid_row = cursor.execute(
            "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
            (no_invoice,),
        ).fetchone()
        paid_existing = max(0, int(paid_row[0] or 0)) if paid_row else 0
        if status_existing == "BATAL":
            return "Invoice berstatus BATAL merupakan arsip dan tidak dapat diubah."
        effective_status = _status_invoice_berdasarkan_pembayaran(
            total_existing, paid_existing, status_existing
        )
        if status_existing == "LUNAS" and effective_status == "LUNAS":
            return "Invoice berstatus LUNAS tidak dapat diubah."
        # Status header lama tidak boleh mengunci invoice bila tidak ada
        # transaksi pembayaran yang benar-benar melunasi totalnya. Ini juga
        # memulihkan false-LUNAS pada invoice bertotal positif maupun Rp0.
        if status_existing in {"LUNAS", "CICILAN", "BELUM LUNAS", "DRAFT", ""}:
            header["status"] = effective_status

        desired = (
            str(header.get("tanggal") or "").strip(),
            str(header.get("client") or "").strip().upper(),
            str(header.get("tipe_invoice") or "").strip(),
            str(header.get("jenis_pajak") or "").strip().upper(),
            max(0, int(header.get("subtotal") or 0)),
            max(0, int(header.get("total_akhir") or 0)),
            str(header.get("status") or "BELUM LUNAS").strip().upper(),
            str(header.get("metadata_json") or "{}"),
            max(1, int(header.get("template_version") or 1)),
            workbook_id,
            sheet_id,
            sheet_name,
            sheet_order,
        )
        current = (
            str(existing[2] or "").strip(),
            str(existing[3] or "").strip().upper(),
            str(existing[4] or "").strip(),
            str(existing[5] or "").strip().upper(),
            max(0, int(existing[6] or 0)),
            max(0, int(existing[1] or 0)),
            status_existing,
            str(existing[7] or "{}"),
            max(1, int(existing[8] or 1)),
            str(existing[9] or "").strip(),
            str(existing[10] or "").strip(),
            str(existing[11] or "").strip(),
            max(0, int(existing[12] or 0)),
        )
        desired_compare = desired[:7] + (_canonical_data_kolom_invoice(desired[7]),) + desired[8:]
        current_compare = current[:7] + (_canonical_data_kolom_invoice(current[7]),) + current[8:]
        if desired_compare == current_compare:
            # Jangan ubah updated_at untuk sheet yang tidak diedit. Timestamp
            # header menjadi version fence bagi invoice_detail/invoice_resi
            # pada proses sync multi-perangkat.
            return None

        cursor.execute(
            """
            UPDATE invoice_header
            SET tanggal = ?, client = ?, tipe_invoice = ?, jenis_pajak = ?,
                subtotal = ?, total_akhir = ?, status = ?, metadata_json = ?,
                template_version = ?, workbook_id = ?, sheet_id = ?,
                sheet_name = ?, sheet_order = ?, updated_at = ?
            WHERE no_invoice = ?
            """,
            desired + (now, no_invoice),
        )
        if cursor.rowcount == 0:
            return "Invoice yang akan diperbarui tidak ditemukan."
        return None

    if cursor.execute(
        "SELECT 1 FROM invoice_header WHERE no_invoice = ?", (no_invoice,)
    ).fetchone():
        return "Nomor invoice sudah digunakan."

    cursor.execute(
        """
        INSERT INTO invoice_header (
            no_invoice, tanggal, client, tipe_invoice, jenis_pajak,
            subtotal, total_akhir, status, created_at,
            metadata_json, template_version, updated_at,
            workbook_id, sheet_id, sheet_name, sheet_order
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            no_invoice, header["tanggal"], header["client"], header["tipe_invoice"],
            header["jenis_pajak"], header["subtotal"], header["total_akhir"],
            header["status"], now, header["metadata_json"],
            header["template_version"], now, workbook_id, sheet_id,
            sheet_name, sheet_order,
        ),
    )
    return None

def _simpan_detail_invoice(cursor, no_invoice, items):
    """Rekonsiliasi detail berdasarkan nomor_urut, hanya menulis delta.

    nomor_urut adalah kunci bisnis yang juga dipakai sync_outbox. Row yang
    identik dibiarkan utuh agar penyimpanan satu sheet tidak membuat konflik
    outbox untuk seluruh detail dari semua sheet lain di Workbook.
    """
    incoming = {}
    for item in items or []:
        try:
            nomor_urut = int(item.get("nomor_urut"))
            nominal = max(0, int(item.get("nominal") or 0))
        except (TypeError, ValueError):
            raise ValueError("Nomor urut atau nominal detail Invoice tidak valid.")
        if nomor_urut <= 0:
            raise ValueError("Nomor urut detail Invoice harus lebih besar dari nol.")
        if nomor_urut in incoming:
            raise ValueError(f"Nomor urut detail Invoice duplikat: {nomor_urut}.")
        incoming[nomor_urut] = (
            str(item.get("data_kolom") or "{}"),
            nominal,
        )

    existing_rows = cursor.execute(
        """SELECT nomor_urut, data_kolom, nominal_subtotal
           FROM invoice_detail WHERE no_invoice = ?""",
        (no_invoice,),
    ).fetchall()
    existing = {
        int(row[0]): (str(row[1] or "{}"), max(0, int(row[2] or 0)))
        for row in existing_rows
    }

    changed = False
    # Hapus hanya baris yang memang sudah dihapus oleh admin.
    for nomor_urut in sorted(set(existing) - set(incoming)):
        cursor.execute(
            "DELETE FROM invoice_detail WHERE no_invoice = ? AND nomor_urut = ?",
            (no_invoice, nomor_urut),
        )
        changed = changed or cursor.rowcount > 0

    actor_id, actor_username, actor_name = _audit_actor_values()
    for nomor_urut in sorted(incoming):
        data_kolom, nominal = incoming[nomor_urut]
        old = existing.get(nomor_urut)
        if old is None:
            cursor.execute(
                """INSERT INTO invoice_detail (
                       no_invoice, nomor_urut, data_kolom, nominal_subtotal
                   ) VALUES (?, ?, ?, ?)""",
                (no_invoice, nomor_urut, data_kolom, nominal),
            )
            changed = changed or cursor.rowcount > 0
            continue

        old_data, old_nominal = old
        same_data = _canonical_data_kolom_invoice(old_data) == _canonical_data_kolom_invoice(data_kolom)
        if same_data and old_nominal == nominal:
            continue

        cursor.execute(
            """UPDATE invoice_detail
               SET data_kolom = ?, nominal_subtotal = ?,
                   updated_by_user_id = ?, updated_by_username = ?, updated_by_name = ?
               WHERE no_invoice = ? AND nomor_urut = ?""",
            (
                data_kolom, nominal, actor_id, actor_username, actor_name,
                no_invoice, nomor_urut,
            ),
        )
        changed = changed or cursor.rowcount > 0

    return changed


def _canonical_data_kolom_invoice(value):
    """Bentuk pembanding stabil untuk data detail Invoice yang tersimpan sebagai JSON."""
    if isinstance(value, dict):
        data = dict(value)
    else:
        try:
            data = json.loads(str(value or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return str(value or "")
    if isinstance(data, dict):
        # ID teknis row dapat dibuat ulang oleh editor dan bukan bagian dari isi tagihan.
        data.pop("__row_id__", None)
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _touch_invoice_header_after_child_change(cursor, no_invoice, now):
    """Advance the parent version fence when invoice_detail/invoice_resi changed.

    Sync conflict detection compares child rows against their parent invoice_header
    timestamp. A detail-only edit must therefore advance the header timestamp once,
    otherwise the remote parent may look newer and the changed child is treated as
    a concurrent edit from another device.
    """
    actor_id, actor_username, actor_name = _audit_actor_values()
    cursor.execute(
        """UPDATE invoice_header
           SET updated_at = ?, updated_by_user_id = ?,
               updated_by_username = ?, updated_by_name = ?
           WHERE no_invoice = ? AND COALESCE(updated_at, '') <> ?""",
        (now, actor_id, actor_username, actor_name, no_invoice, now),
    )
    return cursor.rowcount > 0


def _terminal_invoice_payload_unchanged_cursor(cursor, no_invoice, header, items):
    """Cegah snapshot Workbook menyimpang dari detail Invoice LUNAS/BATAL.

    Workbook tetap boleh disimpan untuk perubahan pada sheet lain atau urutan
    sheet. Namun isi bisnis sheet terminal harus identik dengan database.
    """
    existing = cursor.execute(
        """SELECT tanggal, client, tipe_invoice, jenis_pajak, subtotal,
                  total_akhir, metadata_json
           FROM invoice_header WHERE no_invoice = ? LIMIT 1""",
        (no_invoice,),
    ).fetchone()
    if not existing:
        return False

    def _text(value):
        return " ".join(str(value or "").strip().upper().split())

    def _amount(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return None

    incoming_header = (
        str(header.get("tanggal") or "").strip(),
        _text(header.get("client")),
        _text(header.get("tipe_invoice")),
        _text(header.get("jenis_pajak")),
        _amount(header.get("subtotal")),
        _amount(header.get("total_akhir")),
    )
    persisted_header = (
        str(existing[0] or "").strip(),
        _text(existing[1]),
        _text(existing[2]),
        _text(existing[3]),
        _amount(existing[4]),
        _amount(existing[5]),
    )
    if incoming_header != persisted_header:
        return False

    try:
        incoming_meta = json.loads(str(header.get("metadata_json") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        incoming_meta = {}
    try:
        persisted_meta = json.loads(str(existing[6] or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        persisted_meta = {}
    if not isinstance(incoming_meta, dict):
        incoming_meta = {}
    if not isinstance(persisted_meta, dict):
        persisted_meta = {}
    for key in ("ship_to", "payment_info"):
        # Sebagian Invoice lama menyimpan nilai metadata kosong, sementara
        # versi aplikasi baru dapat mengisi default otomatis. Bandingkan hanya
        # snapshot lama yang memang memiliki nilai eksplisit.
        if str(persisted_meta.get(key) or "").strip():
            if _text(incoming_meta.get(key)) != _text(persisted_meta.get(key)):
                return False

    def _canonical_rows(rows, persisted=False):
        result = []
        for item in rows or []:
            if not isinstance(item, dict):
                return None
            raw_order = item.get("nomor_urut")
            try:
                row_order = int(raw_order)
                nominal = int(item.get("nominal_subtotal" if persisted else "nominal") or 0)
            except (TypeError, ValueError):
                return None
            raw_data = item.get("data_kolom")
            result.append((row_order, _canonical_data_kolom_invoice(raw_data), nominal))
        return sorted(result, key=lambda row: row[0])

    persisted_rows = cursor.execute(
        """SELECT nomor_urut, data_kolom, nominal_subtotal
           FROM invoice_detail WHERE no_invoice = ? ORDER BY nomor_urut ASC""",
        (no_invoice,),
    ).fetchall()
    stored_items = [
        {
            "nomor_urut": row[0],
            "data_kolom": row[1],
            "nominal_subtotal": row[2],
        }
        for row in persisted_rows
    ]
    return _canonical_rows(items, persisted=False) == _canonical_rows(stored_items, persisted=True)


def _snapshot_metadata_invoice(metadata_json):
    try:
        metadata = json.loads(str(metadata_json or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    snapshot = metadata.get("univer_snapshot")
    return snapshot if isinstance(snapshot, dict) else {}


def _sumber_resi_dari_header_items(items):
    sumber = []
    seen = set()
    for item in items or []:
        try:
            data = json.loads(str(item.get("data_kolom") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            continue
        source = data.get("__source_resi__")
        if not isinstance(source, dict):
            continue
        nomor = str(source.get("no_resi") or "").strip().upper()
        cabang = str(source.get("kode_cabang") or "").strip().upper() or None
        if not nomor or (nomor, cabang) in seen:
            continue
        seen.add((nomor, cabang))
        sumber.append({
            "no_resi": nomor,
            "kode_cabang": cabang,
            "revision": source.get("revision"),
        })
    return sumber


def _metadata_kolom_invoice(metadata_json):
    """Ambil definisi kolom template Invoice untuk memetakan data operasional."""
    try:
        metadata = json.loads(str(metadata_json or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        metadata = {}
    if not isinstance(metadata, dict):
        return []
    template = metadata.get("template_config")
    if not isinstance(template, dict):
        return []
    columns = template.get("columns")
    return [column for column in columns if isinstance(column, dict)] if isinstance(columns, list) else []


def _semantic_key_invoice(columns, semantic):
    """Cari key kolom invoice berdasarkan key baku atau judul kolom template."""
    aliases = {
        "resi": {"resi", "no_resi", "nomor_resi"},
        "koli": {"package", "koli", "packages", "quantity", "qty", "jumlah_koli"},
        "berat": {"weight", "berat", "berat_kg", "kg"},
        "cbm": {"volume", "cbm", "kubik", "kubikasi", "m3", "m³"},
        "tagihan": {"amount", "tagihan", "ongkir", "total_ongkir", "total_amount"},
    }
    title_tokens = {
        "resi": ("RESI",),
        "koli": ("KOLI", "PAKET", "QUANTITY", "QTY"),
        "berat": ("BERAT", "WEIGHT"),
        "cbm": ("KUBIK", "VOLUME", "CBM", "M3", "M³"),
        "tagihan": ("AMOUNT", "TAGIHAN", "ONGKIR", "TOTAL"),
    }
    for column in columns:
        key = str(column.get("key") or "").strip()
        title = str(column.get("title") or "").strip().upper()
        key_normal = key.casefold()
        if key_normal in aliases.get(semantic, set()):
            return key
        if any(token in title for token in title_tokens.get(semantic, ())):
            return key
    return ""


def _nilai_semantik_invoice(data, columns, semantic):
    """Baca isi kolom Invoice, termasuk template khusus yang mengganti key."""
    aliases = {
        "resi": ("resi", "no_resi", "nomor_resi"),
        "koli": ("package", "koli", "packages", "quantity", "qty", "jumlah_koli"),
        "berat": ("weight", "berat", "berat_kg", "kg"),
        "cbm": ("volume", "cbm", "kubik", "kubikasi", "m3", "m³"),
        "tagihan": ("amount", "tagihan", "ongkir", "total_ongkir", "total_amount"),
    }
    for key in aliases.get(semantic, ()):
        if key in data and str(data.get(key) or "").strip():
            return data.get(key)
    custom_key = _semantic_key_invoice(columns, semantic)
    if custom_key and custom_key in data:
        return data.get(custom_key)
    return None


def _decimal_invoice_operasional(value):
    """Parse angka Invoice gaya Indonesia tanpa mengubah nilai kosong menjadi nol."""
    text = str(value or "").strip()
    if not text or text in {"-", "—"}:
        return None
    text = re.sub(r"^Rp\s*", "", text, flags=re.IGNORECASE).strip()
    text = text.replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        text = text.replace(".", "")
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() and number > 0 else None


def _kumpulkan_detail_invoice_per_resi(metadata_json, items, source_resi=None):
    """Petakan detail Invoice per Resi; kolom kosong sengaja tidak diisi."""
    columns = _metadata_kolom_invoice(metadata_json)
    sources = [item for item in (source_resi or []) if isinstance(item, dict)]
    gunakan_sumber_berurutan = len(sources) == len(items or []) and bool(sources)
    hasil = {}

    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        raw = item.get("data_kolom")
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                data = {}
        if not isinstance(data, dict):
            continue

        nomor_resi = str(_nilai_semantik_invoice(data, columns, "resi") or "").strip().upper()
        sumber = data.get("__source_resi__")
        if not nomor_resi and isinstance(sumber, dict):
            nomor_resi = str(sumber.get("no_resi") or "").strip().upper()
        if not nomor_resi and gunakan_sumber_berurutan:
            nomor_resi = str(sources[index].get("no_resi") or "").strip().upper()
        if not nomor_resi:
            continue

        entry = hasil.setdefault(nomor_resi, {
            "kode_cabang": "",
            "koli": None,
            "berat": None,
            "cbm": None,
            "tagihan": Decimal(0),
        })
        source_item = sumber if isinstance(sumber, dict) else (
            sources[index] if gunakan_sumber_berurutan else {}
        )
        if not entry["kode_cabang"]:
            entry["kode_cabang"] = str(source_item.get("kode_cabang") or "").strip().upper()

        for semantic in ("koli", "berat", "cbm"):
            if entry[semantic] is not None:
                continue
            value = _decimal_invoice_operasional(
                _nilai_semantik_invoice(data, columns, semantic)
            )
            if value is None:
                continue
            if semantic == "koli":
                if value != value.to_integral_value():
                    continue
                entry[semantic] = str(int(value))
            else:
                entry[semantic] = float(value)

        amount_raw = _nilai_semantik_invoice(data, columns, "tagihan")
        amount = _decimal_invoice_operasional(amount_raw)
        if amount is None:
            amount = _decimal_invoice_operasional(item.get("nominal"))
        if amount is not None:
            entry["tagihan"] += amount

    return hasil


def _sinkronkan_data_resi_dari_invoice_cursor(
    cursor, no_invoice, header, items, source_resi=None
):
    """Isi ongkir data_resi dari nominal Invoice yang baru disimpan.

    Hanya ongkir yang ditulis kembali; informasi barang tetap milik Resi.
    Nominal kolom amount Invoice adalah subtotal sebelum PPN, jadi
    subtotal_ongkir = jumlah amount semua baris Resi tersebut (admin boleh
    mengisi ongkir per item rincian, yang tersimpan jumlah akhirnya) dan
    total_ongkir = subtotal (+ PPN 1,1% bila Invoice PAJAK). Nominal kosong
    atau nol tidak menimpa ongkir Resi yang sudah ada. Tarif per kg/cbm
    tidak diubah karena Invoice hanya mengetahui nominal akhir.

    revision sengaja tidak dinaikkan: revision adalah pagar "data Resi
    berubah sejak dipilih ke Invoice", sedangkan ongkir ini baru saja
    ditulis oleh Invoice itu sendiri. is_synced tetap 0 agar ikut tersinkron.
    """
    header = header if isinstance(header, dict) else {}
    if str(header.get("status") or "").strip().upper() in {"LUNAS", "BATAL"}:
        return
    per_resi = _kumpulkan_detail_invoice_per_resi(
        header.get("metadata_json"), items, source_resi
    )
    if not per_resi:
        return
    # Hanya Resi yang benar-benar terhubung ke Invoice ini yang boleh
    # diperbarui, dicocokkan per nomor + cabang sumber.
    terhubung = {}
    for sumber in (source_resi or []):
        if not isinstance(sumber, dict):
            continue
        nomor = str(sumber.get("no_resi") or "").strip().upper()
        if nomor:
            terhubung[nomor] = str(sumber.get("kode_cabang") or "").strip().upper()
    for item in (items or []):
        if not isinstance(item, dict):
            continue
        raw = item.get("data_kolom")
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        sumber = data.get("__source_resi__") if isinstance(data, dict) else None
        if isinstance(sumber, dict):
            nomor = str(sumber.get("no_resi") or "").strip().upper()
            if nomor and nomor not in terhubung:
                terhubung[nomor] = str(
                    sumber.get("kode_cabang") or ""
                ).strip().upper()

    jenis_pajak = str(header.get("jenis_pajak") or "NONPAJAK").strip().upper()
    for nomor, entry in per_resi.items():
        tagihan = entry.get("tagihan") or Decimal(0)
        if tagihan <= 0:
            continue
        kode_cabang = (
            terhubung.get(nomor)
            or str(entry.get("kode_cabang") or "").strip().upper()
            or None
        )
        if nomor not in terhubung and not kode_cabang:
            # Baris tanpa source metadata dan tanpa cabang tidak cukup
            # pasti identitasnya untuk menulis ongkir Resi.
            continue
        resolved = _resolve_resi_aktif_cursor(cursor, nomor, kode_cabang)
        if not resolved:
            continue
        no_resi_aktif, cabang_aktif = resolved
        subtotal = int(tagihan.quantize(Decimal("1")))
        if subtotal <= 0:
            continue
        if jenis_pajak == "PAJAK":
            total = subtotal + int(
                (Decimal(subtotal) * Decimal("0.011")).quantize(Decimal("1"))
            )
        else:
            total = subtotal
        cursor.execute(
            """
            UPDATE data_resi
            SET subtotal_ongkir = ?,
                total_ongkir = ?,
                is_synced = 0,
                updated_at = CURRENT_TIMESTAMP
            WHERE UPPER(no_resi) = UPPER(?)
              AND UPPER(kode_cabang) = UPPER(?)
              AND (
                    COALESCE(subtotal_ongkir, -1) <> ?
                    OR COALESCE(total_ongkir, -1) <> ?
                  )
            """,
            (
                subtotal, total, no_resi_aktif, cabang_aktif or "",
                subtotal, total,
            ),
        )

def simpan_workbook_invoice(workbook_data, daftar_sheet):
    """Simpan satu workbook beserta semua invoice-sheet dalam satu transaksi."""
    sheets = [dict(item) for item in (daftar_sheet or []) if isinstance(item, dict)]
    if not sheets:
        return False, "Workbook harus memiliki minimal satu sheet invoice."

    sheet_ids = [str(item.get("sheet_id") or "").strip() for item in sheets]
    if any(not item for item in sheet_ids) or len(set(sheet_ids)) != len(sheet_ids):
        return False, "Identitas sheet Workbook kosong atau duplikat."
    submitted_invoice_numbers = [
        str((item.get("header") or {}).get("no_invoice") or "").strip().upper()
        for item in sheets
    ]
    submitted_invoice_numbers = [item for item in submitted_invoice_numbers if item]
    if len(set(submitted_invoice_numbers)) != len(submitted_invoice_numbers):
        return False, "Satu nomor invoice tidak boleh dipakai oleh lebih dari satu sheet."

    # Setiap invoice-sheet boleh memiliki Bill To sendiri. Kolom client pada
    # invoice_workbook hanya menyimpan default untuk pembuatan invoice berikutnya.
    clients = {
        " ".join(str((item.get("header") or {}).get("client") or "").strip().upper().split())
        for item in sheets
    }
    clients.discard("")
    if not clients:
        return False, "Nama customer / Bill To tidak boleh kosong."

    invoice_branch = str(numbering_service.CENTRAL_INVOICE_BRANCH).strip().upper()
    try:
        # Samakan dengan simpan_atau_update_invoice/catat_pembayaran:
        # penagihan hanya Admin Pusat Surabaya, bukan sekadar akses
        # tulis cabang SBY.
        _pastikan_boleh_kelola_penagihan()
        _pastikan_boleh_tulis_cabang(invoice_branch)
    except PermissionError as exc:
        return False, str(exc)

    conn = None
    try:
        from datetime import datetime
        from copy import deepcopy

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        workbook = dict(workbook_data or {})
        workbook_client = " ".join(
            str(workbook.get("client") or next(iter(clients))).strip().upper().split()
        )
        if not workbook_client:
            conn.rollback()
            return False, "Default nama customer / Bill To Workbook tidak boleh kosong."
        workbook["client"] = workbook_client
        workbook_id = str(workbook.get("workbook_id") or "").strip()
        if not workbook_id:
            workbook_id = "WB-" + uuid.uuid4().hex[:20].upper()
            workbook["workbook_id"] = workbook_id
        order = []
        hasil_sheet = []

        # Identitas sheet adalah pasangan tetap untuk setiap invoice yang sudah
        # tersimpan. Validasi berdasarkan sheet_id, bukan hanya kumpulan nomor,
        # agar nomor invoice tidak dapat tertukar antar-sheet dalam workbook.
        existing_sheet_records = {
            str(row[0] or "").strip(): {
                "no_invoice": str(row[1] or "").strip().upper(),
                "sheet_name": str(row[2] or "").strip(),
                "client": " ".join(str(row[3] or "").strip().upper().split()),
            }
            for row in cursor.execute(
                "SELECT sheet_id, no_invoice, sheet_name, client "
                "FROM invoice_header WHERE workbook_id = ?",
                (workbook_id,),
            ).fetchall()
            if str(row[0] or "").strip()
        }
        existing_by_sheet = {
            sheet_id: record["no_invoice"]
            for sheet_id, record in existing_sheet_records.items()
        }
        submitted_by_sheet = {
            str(item.get("sheet_id") or "").strip(): str(
                (item.get("header") or {}).get("no_invoice") or ""
            ).strip().upper()
            for item in sheets
        }
        for existing_sheet_id, existing_no in existing_by_sheet.items():
            if existing_sheet_id not in submitted_by_sheet:
                conn.rollback()
                return False, (
                    f"Invoice {existing_no} tidak ditemukan pada sheet asalnya. "
                    "Tidak ada data yang diubah."
                )
            submitted_no = submitted_by_sheet[existing_sheet_id]
            if submitted_no and submitted_no != existing_no:
                conn.rollback()
                return False, (
                    f"Nomor invoice {existing_no} tidak boleh dipindahkan ke sheet lain. "
                    "Pulihkan metadata sheet lalu coba simpan kembali."
                )

        for order_index, sheet in enumerate(sheets):
            header = deepcopy(sheet.get("header") or {})
            items = [dict(item) for item in (sheet.get("items") or []) if isinstance(item, dict)]

            header["workbook_id"] = workbook_id
            header["sheet_id"] = str(sheet.get("sheet_id") or "").strip()
            if not header["sheet_id"]:
                conn.rollback()
                return False, f"Identitas sheet {order_index + 1} tidak valid."
            header["sheet_name"] = str(sheet.get("sheet_name") or f"Sheet {order_index + 1}").strip()
            header["sheet_order"] = order_index
            header["client"] = str(header.get("client") or workbook.get("client") or "").strip().upper()
            is_empty_draft = (
                not str(header.get("no_invoice") or "").strip()
                and not items
            )
            header["status"] = str(header.get("status") or "BELUM LUNAS").strip().upper()
            if is_empty_draft:
                header["status"] = "DRAFT"
            else:
                if header["status"] in {"DRAFT", "BELUM DITAGIH", ""}:
                    header["status"] = "BELUM LUNAS"
                if header["status"] not in {"BELUM LUNAS", "CICILAN", "LUNAS", "BATAL", "MACET"}:
                    header["status"] = "BELUM LUNAS"
            if not header["client"]:
                conn.rollback()
                return False, f"Customer pada sheet {header['sheet_name']} kosong."

            sheet_id = header["sheet_id"]
            no_invoice = str(header.get("no_invoice") or "").strip().upper()
            nomor_tersimpan_sheet_ini = existing_by_sheet.get(sheet_id, "")
            is_new_invoice = False

            if nomor_tersimpan_sheet_ini:
                if no_invoice and no_invoice != nomor_tersimpan_sheet_ini:
                    conn.rollback()
                    return False, (
                        f"Sheet {header['sheet_name']} sudah terikat dengan invoice "
                        f"{nomor_tersimpan_sheet_ini}; nomor invoice tidak boleh diganti."
                    )
                no_invoice = nomor_tersimpan_sheet_ini
                header["no_invoice"] = no_invoice
                # Bill To invoice yang sudah memiliki nomor resmi adalah
                # snapshot historis. Perubahan default pada invoice_workbook
                # hanya berlaku untuk draft/invoice baru, bukan header lama.
                persisted_client = existing_sheet_records.get(sheet_id, {}).get("client")
                if persisted_client:
                    header["client"] = persisted_client
                # Nama sheet adalah label numeric singkat yang mewakili
                # nomor urut Invoice, bukan nomor invoice lengkap.
                header["sheet_name"] = _label_sheet_invoice(no_invoice, order_index)
            elif no_invoice:
                owner = cursor.execute(
                    "SELECT workbook_id, sheet_id FROM invoice_header WHERE no_invoice = ? LIMIT 1",
                    (no_invoice,),
                ).fetchone()
                if (
                    not owner
                    or str(owner[0] or "") != workbook_id
                    or str(owner[1] or "") != sheet_id
                ):
                    conn.rollback()
                    return False, (
                        f"Invoice {no_invoice} tidak terdaftar pada sheet ini di Workbook tersebut."
                    )
            elif not items:
                # Sheet baru boleh disimpan sebagai draft kosong di snapshot workbook.
                # Kolom NO otomatis tidak dihitung sebagai rincian transaksi.
                order.append(header["sheet_id"])
                hasil_sheet.append({
                    "sheet_id": header["sheet_id"],
                    "sheet_name": header["sheet_name"],
                    "no_invoice": "",
                    "client": header["client"],
                    "status": "DRAFT",
                    "total_akhir": 0,
                    "paid_total": 0,
                    "created": False,
                })
                continue
            else:
                # Tandai sebagai Invoice baru, tetapi jangan alokasikan nomor
                # sebelum validasi sumber Resi dan nilai transaksi selesai.
                is_new_invoice = True

            # Untuk Invoice lama label bisa divalidasi sekarang. Invoice baru
            # mendapat label sesudah RPC mengembalikan nomor final.
            label_sheet = _label_sheet_invoice(no_invoice, order_index) if no_invoice else ""
            if label_sheet:
                konflik_nama = ""
                for other_index, other_sheet in enumerate(sheets):
                    other_id = str(other_sheet.get("sheet_id") or "").strip()
                    if other_id == sheet_id:
                        continue
                    other_no = submitted_by_sheet.get(other_id) or existing_by_sheet.get(other_id) or ""
                    if other_no:
                        other_name = _label_sheet_invoice(other_no, other_index)
                    else:
                        other_name = str(other_sheet.get("sheet_name") or "").strip()
                    if other_name.casefold() == label_sheet.casefold():
                        konflik_nama = other_name
                        break
                if konflik_nama:
                    conn.rollback()
                    return False, (
                        f"Nama sheet {label_sheet} sudah digunakan oleh sheet lain. "
                        "Ubah nama draft yang bentrok, lalu simpan kembali."
                    )
                header["sheet_name"] = label_sheet

            # Nomor hasil alokasi baru belum memiliki baris invoice_header;
            # hanya nomor yang sudah terdaftar yang boleh masuk jalur UPDATE.
            is_update = bool(no_invoice) and not is_new_invoice

            if is_update and not items:
                conn.rollback()
                return False, f"Rincian {no_invoice} tidak boleh dikosongkan. Tambahkan rincian kembali sebelum menyimpan."

            terminal_row = cursor.execute(
                "SELECT status, total_akhir FROM invoice_header WHERE no_invoice = ? LIMIT 1",
                (no_invoice,),
            ).fetchone() if is_update else None
            terminal_status = str(terminal_row[0] or "").strip().upper() if terminal_row else ""
            persisted_total = max(0, int(terminal_row[1] or 0)) if terminal_row else 0
            persisted_paid = 0
            if is_update:
                persisted_paid_row = cursor.execute(
                    "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
                    (no_invoice,),
                ).fetchone()
                persisted_paid = max(0, int(persisted_paid_row[0] or 0)) if persisted_paid_row else 0
            if is_update and terminal_status == "LUNAS":
                effective_terminal_status = _status_invoice_berdasarkan_pembayaran(
                    persisted_total, persisted_paid, terminal_status
                )
                if effective_terminal_status != "LUNAS":
                    # Header status lama menyebut LUNAS, tetapi belum ada
                    # pembayaran yang mencapai total. Perlakukan sebagai invoice
                    # terbuka dan pulihkan status dari invoice_payment.
                    terminal_status = ""
                    header["status"] = effective_terminal_status
            if is_update and terminal_status in {"LUNAS", "BATAL"}:
                # Isi Invoice terminal immutable. Workbook masih boleh disimpan
                # karena sheet lain/urutan berubah, tetapi payload sheet ini harus
                # identik dengan record database agar snapshot tidak menyimpan
                # detail baru yang tidak pernah masuk ke invoice_detail.
                if not _terminal_invoice_payload_unchanged_cursor(
                    cursor, no_invoice, header, items
                ):
                    conn.rollback()
                    return False, (
                        f"Invoice {no_invoice} sudah berstatus {terminal_status} di database. "
                        "Isi sheet ini berubah sejak Workbook dibuka, sehingga penyimpanan "
                        "dibatalkan agar snapshot dan detail Invoice tidak berbeda. "
                        "Tutup lalu buka kembali Workbook sebelum melanjutkan."
                    )
                header["status"] = terminal_status
                header["paid_total"] = persisted_paid
                # Variabel lokal ini juga dipakai sebagai default saat
                # menyusun hasil_sheet; cabang terminal harus mengisinya
                # agar sheet terminal pertama tidak memicu NameError.
                paid_total = persisted_paid
                actor_id, actor_username, actor_name = _audit_actor_values()
                current_position = cursor.execute(
                    "SELECT sheet_name, sheet_order FROM invoice_header WHERE no_invoice = ? LIMIT 1",
                    (no_invoice,),
                ).fetchone()
                current_sheet_name = str(current_position[0] or "") if current_position else ""
                current_sheet_order = int(current_position[1] or 0) if current_position else 0
                if (
                    current_position
                    and (current_sheet_name != str(header["sheet_name"] or "")
                         or current_sheet_order != int(order_index))
                ):
                    cursor.execute(
                        """UPDATE invoice_header
                           SET sheet_name = ?, sheet_order = ?, updated_at = ?,
                               updated_by_user_id = ?, updated_by_username = ?, updated_by_name = ?
                           WHERE no_invoice = ? AND workbook_id = ? AND sheet_id = ?""",
                        (
                            header["sheet_name"], order_index, now,
                            actor_id, actor_username, actor_name,
                            no_invoice, workbook_id, sheet_id,
                        ),
                    )
            else:
                source_resi = header.get("source_resi") or _sumber_resi_dari_header_items(items)
                pesan = _validasi_source_resi_invoice_cursor(cursor, source_resi, no_invoice)
                if pesan:
                    conn.rollback()
                    return False, pesan
                paid_row = cursor.execute(
                    "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
                    (no_invoice,),
                ).fetchone() if is_update else (0,)
                paid_total = int(paid_row[0] or 0) if paid_row else 0
                header["paid_total"] = paid_total
                invoice_total = max(0, int(header.get("total_akhir") or 0))
                if paid_total > invoice_total:
                    conn.rollback()
                    return False, (
                        f"Total invoice {no_invoice} tidak boleh lebih kecil dari pembayaran "
                        f"yang sudah dicatat (Rp {paid_total:,})."
                    )
                header["status"] = _status_invoice_berdasarkan_pembayaran(
                    invoice_total, paid_total, header.get("status")
                )

                if is_new_invoice:
                    no_invoice = _alokasikan_nomor_invoice_otomatis_cursor(cursor, header)
                    if not no_invoice:
                        conn.rollback()
                        return False, f"Nomor invoice untuk sheet {header['sheet_name']} gagal dibuat."
                    header["no_invoice"] = no_invoice
                    label_sheet = _label_sheet_invoice(no_invoice, order_index)
                    konflik_nama = ""
                    for other_index, other_sheet in enumerate(sheets):
                        other_id = str(other_sheet.get("sheet_id") or "").strip()
                        if other_id == sheet_id:
                            continue
                        other_no = submitted_by_sheet.get(other_id) or existing_by_sheet.get(other_id) or ""
                        if other_no:
                            other_name = _label_sheet_invoice(other_no, other_index)
                        else:
                            other_name = str(other_sheet.get("sheet_name") or "").strip()
                        if other_name.casefold() == label_sheet.casefold():
                            konflik_nama = other_name
                            break
                    if konflik_nama:
                        conn.rollback()
                        return False, (
                            f"Nama sheet {label_sheet} sudah digunakan oleh sheet lain. "
                            "Ubah nama draft yang bentrok, lalu simpan kembali."
                        )
                    header["sheet_name"] = label_sheet

                pesan = _simpan_header_invoice(cursor, header, no_invoice, now, is_update)
                if pesan:
                    conn.rollback()
                    return False, pesan
                detail_changed = _simpan_detail_invoice(cursor, no_invoice, items)
                relation_changed = _sinkronkan_invoice_resi_cursor(
                    cursor, no_invoice, items, source_resi
                )
                _sinkronkan_data_resi_dari_invoice_cursor(
                    cursor, no_invoice, header, items, source_resi
                )
                if is_update and (detail_changed or relation_changed):
                    _touch_invoice_header_after_child_change(cursor, no_invoice, now)

            order.append(header["sheet_id"])
            hasil_sheet.append({
                "sheet_id": header["sheet_id"],
                "sheet_name": header["sheet_name"],
                "no_invoice": no_invoice,
                "client": header["client"],
                "status": header["status"],
                "total_akhir": int(header.get("total_akhir") or 0),
                "paid_total": int(header.get("paid_total", paid_total) or 0),
                "created": is_new_invoice,
            })

        # Pertahankan default Workbook yang dipilih admin. Client setiap
        # invoice_header tetap berasal dari metadata sheet masing-masing.
        workbook["client"] = workbook_client
        workbook["sheet_order_json"] = json.dumps(order, ensure_ascii=False)

        # Simpan nama final dan nomor hasil alokasi ke metadata custom serta
        # snapshot native Univer. Dengan demikian nama sheet tetap benar saat
        # Workbook ditutup lalu dibuka kembali, bukan hanya pada sesi aktif.
        snapshot_text = str(workbook.get("snapshot_json") or "")
        try:
            snapshot = json.loads(snapshot_text) if snapshot_text else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            snapshot = {}
        if isinstance(snapshot, dict) and snapshot:
            snapshot_custom = snapshot.get("custom")
            if not isinstance(snapshot_custom, dict):
                snapshot_custom = {}
                snapshot["custom"] = snapshot_custom
            snapshot_meta = snapshot_custom.get("kargoInvoiceSheets")
            if not isinstance(snapshot_meta, dict):
                snapshot_meta = {}
            snapshot_sheets = snapshot.get("sheets")
            if not isinstance(snapshot_sheets, dict):
                snapshot_sheets = {}
            for result_sheet in hasil_sheet:
                result_id = str(result_sheet.get("sheet_id") or "")
                if not result_id:
                    continue
                sheet_meta = snapshot_meta.get(result_id)
                if not isinstance(sheet_meta, dict):
                    sheet_meta = {}
                sheet_meta.update({
                    "no_invoice": str(result_sheet.get("no_invoice") or ""),
                    "client": str(result_sheet.get("client") or sheet_meta.get("client") or "").strip().upper(),
                    "status": str(result_sheet.get("status") or "DRAFT"),
                    "sheet_name": str(result_sheet.get("sheet_name") or "Sheet"),
                    "total_akhir": int(result_sheet.get("total_akhir") or 0),
                    "paid_total": int(result_sheet.get("paid_total") or 0),
                })
                sheet_meta.pop("is_new_sheet", None)
                snapshot_meta[result_id] = sheet_meta
                sheet_snapshot = snapshot_sheets.get(result_id)
                if isinstance(sheet_snapshot, dict):
                    sheet_snapshot["name"] = str(result_sheet.get("sheet_name") or "Sheet")
            snapshot_custom["kargoInvoiceSheets"] = snapshot_meta
            workbook["snapshot_json"] = json.dumps(snapshot, ensure_ascii=False)
        else:
            workbook["snapshot_json"] = snapshot_text

        _upsert_invoice_workbook_cursor(cursor, workbook, now)
        conn.commit()
        return True, {
            "workbook_id": workbook_id,
            "no_workbook": workbook.get("no_workbook"),
            "sheets": hasil_sheet,
        }
    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        if "invoice_header.no_invoice" in str(exc):
            return False, "Nomor invoice sudah digunakan."
        logger.exception("[InvoiceWorkbook] Integrity error")
        return False, str(exc)
    except Exception as exc:
        _rollback(conn)
        logger.exception("[InvoiceWorkbook] Gagal menyimpan workbook")
        return False, str(exc)
    finally:
        _close(conn)


def ambil_workbook_invoice(workbook_id):
    """Ambil workbook dan seluruh invoice-sheet, detail, serta pembayaran."""
    workbook_key = str(workbook_id or "").strip()
    if not workbook_key:
        return None
    conn = None
    try:
        conn = get_db_connection()
        workbook = conn.execute(
            """
            SELECT workbook_id, no_workbook, client, tanggal, snapshot_json,
                   sheet_order_json, metadata_json, created_at, updated_at
            FROM invoice_workbook WHERE workbook_id = ? OR no_workbook = ? LIMIT 1
            """,
            (workbook_key, workbook_key.upper()),
        ).fetchone()
        if not workbook:
            return None
        wb = dict(zip(("workbook_id", "no_workbook", "client", "tanggal",
                       "snapshot_json", "sheet_order_json", "metadata_json",
                       "created_at", "updated_at"), workbook))
        rows = conn.execute(
            """
            SELECT no_invoice, tanggal, client, tipe_invoice, jenis_pajak,
                   subtotal, total_akhir, status, metadata_json, template_version,
                   sheet_id, sheet_name, sheet_order, created_by_user_id,
                   created_by_username, created_by_name
            FROM invoice_header
            WHERE workbook_id = ?
            ORDER BY sheet_order ASC, id ASC
            """,
            (wb["workbook_id"],),
        ).fetchall()
        sheets = []
        for row in rows:
            fields = ("no_invoice", "tanggal", "client", "tipe_invoice", "jenis_pajak",
                      "subtotal", "total_akhir", "status", "metadata_json", "template_version",
                      "sheet_id", "sheet_name", "sheet_order", "created_by_user_id",
                      "created_by_username", "created_by_name")
            sheet = dict(zip(fields, row))
            if str(sheet.get("no_invoice") or "").strip():
                sheet["sheet_name"] = _label_sheet_invoice(
                    sheet.get("no_invoice"), sheet.get("sheet_order", 0)
                )
            sheet["details"] = conn.execute(
                "SELECT data_kolom, nomor_urut, nominal_subtotal FROM invoice_detail "
                "WHERE no_invoice = ? ORDER BY nomor_urut ASC",
                (sheet["no_invoice"],),
            ).fetchall()
            paid = conn.execute(
                "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
                (sheet["no_invoice"],),
            ).fetchone()
            paid_total_db = max(0, int(paid[0] or 0)) if paid else 0
            total_sheet = max(0, int(sheet.get("total_akhir") or 0))
            status_sheet = _status_invoice_berdasarkan_pembayaran(
                total_sheet, paid_total_db, sheet.get("status")
            )
            sheet["status"] = status_sheet
            # paid_total selalu berasal dari invoice_payment; jangan membuat
            # pembayaran sintetis hanya karena header lama berstatus LUNAS.
            sheet["paid_total"] = paid_total_db
            sheet["payments"] = conn.execute(
                "SELECT payment_id, tanggal, nominal, metode, referensi, catatan, created_at "
                "FROM invoice_payment WHERE no_invoice = ? ORDER BY tanggal, rowid",
                (sheet["no_invoice"],),
            ).fetchall()
            sheets.append(sheet)
        return {"workbook": wb, "sheets": sheets}
    finally:
        _close(conn)


def catat_pembayaran_invoice(no_invoice, nominal, tanggal, metode="TRANSFER", referensi="", catatan="", lunasi_sisa=False):
    """Catat pembayaran satu invoice; opsi lunasi_sisa menghitung saldo atomik di DB."""
    invoice = str(no_invoice or "").strip().upper()
    lunasi_sisa = bool(lunasi_sisa)
    if lunasi_sisa:
        amount = None
    else:
        try:
            if isinstance(nominal, bool):
                raise ValueError("Nilai boolean bukan nominal pembayaran.")
            nominal_decimal = Decimal(str(nominal).strip())
            if (
                not nominal_decimal.is_finite()
                or nominal_decimal != nominal_decimal.to_integral_value()
            ):
                raise ValueError("Nominal pembayaran harus berupa angka bulat.")
            amount = int(nominal_decimal)
        except (InvalidOperation, TypeError, ValueError):
            return False, "Nominal pembayaran tidak valid. Gunakan angka bulat Rupiah."
    if not invoice or (not lunasi_sisa and (amount is None or amount <= 0)):
        return False, "Nomor invoice dan nominal pembayaran harus valid."

    metode = str(metode or "").strip().upper()
    if not metode:
        return False, "Metode pembayaran wajib dipilih."

    tanggal = str(tanggal or "").strip()
    if tanggal:
        try:
            tanggal = datetime.strptime(tanggal, "%Y-%m-%d").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return False, "Tanggal pembayaran harus menggunakan format YYYY-MM-DD."
    else:
        tanggal = datetime.now().strftime("%Y-%m-%d")
    if tanggal > datetime.now().strftime("%Y-%m-%d"):
        return False, "Tanggal pembayaran tidak boleh lebih dari hari ini."

    try:
        _pastikan_boleh_kelola_penagihan()
        _pastikan_boleh_tulis_cabang(str(numbering_service.CENTRAL_INVOICE_BRANCH).strip().upper())
    except PermissionError as exc:
        return False, str(exc)

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        row = cursor.execute(
            "SELECT total_akhir, status, tanggal FROM invoice_header WHERE no_invoice = ? LIMIT 1",
            (invoice,),
        ).fetchone()
        if not row:
            conn.rollback()
            return False, f"Invoice {invoice} tidak ditemukan."
        total = max(0, int(row[0] or 0))
        status_now = str(row[1] or "").strip().upper()
        tanggal_invoice = str(row[2] or "").strip()
        paid_row = cursor.execute(
            "SELECT COALESCE(SUM(nominal), 0) FROM invoice_payment WHERE no_invoice = ?",
            (invoice,),
        ).fetchone()
        paid_before = int(paid_row[0] or 0) if paid_row else 0
        if status_now == "BATAL":
            conn.rollback()
            return False, f"Invoice {invoice} berstatus BATAL dan tidak menerima pembayaran baru."
        effective_status = _status_invoice_berdasarkan_pembayaran(
            total, paid_before, status_now
        )
        if effective_status == "LUNAS":
            # Perbaiki status header yang tertinggal bila transaksi pembayaran
            # sebenarnya sudah melunasi invoice, lalu tolak pembayaran tambahan.
            if status_now != "LUNAS":
                cursor.execute(
                    "UPDATE invoice_header SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE no_invoice = ?",
                    (effective_status, invoice),
                )
                conn.commit()
            else:
                conn.rollback()
            return False, f"Invoice {invoice} sudah LUNAS dan tidak menerima pembayaran baru."
        if total <= 0:
            conn.rollback()
            return False, (
                f"Invoice {invoice} belum dapat menerima pembayaran karena total tagihannya Rp0. "
                "Isi nominal pada sheet Invoice dan simpan Workbook terlebih dahulu."
            )
        sisa_saat_ini = max(0, total - paid_before)
        if lunasi_sisa:
            # Hitung saldo di dalam BEGIN IMMEDIATE agar opsi pelunasan tetap
            # tepat meskipun pembayaran lain masuk setelah dialog dibuka.
            amount = sisa_saat_ini
            if amount <= 0:
                conn.rollback()
                return False, f"Invoice {invoice} sudah tidak memiliki sisa tagihan."
        elif paid_before + amount > total:
            conn.rollback()
            return False, (
                f"Pembayaran melebihi sisa tagihan. Sisa saat ini Rp {sisa_saat_ini:,} "
                f"(nominal invoice Rp {total:,})."
            )
        payment_id = uuid.uuid4().hex
        actor_id, actor_username, actor_name = _audit_actor_values()
        cursor.execute(
            """
            INSERT INTO invoice_payment (
                payment_id, no_invoice, tanggal, nominal, metode, referensi, catatan,
                created_by_user_id, created_by_username, created_by_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (payment_id, invoice, tanggal,
             amount, metode,
             str(referensi or "").strip(), str(catatan or "").strip(),
             actor_id, actor_username, actor_name),
        )
        paid_after = paid_before + amount
        status_new = "LUNAS" if total > 0 and paid_after >= total else "CICILAN"
        cursor.execute(
            "UPDATE invoice_header SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE no_invoice = ?",
            (status_new, invoice),
        )
        # Sinkronkan status dan total pembayaran aktual ke metadata sheet pada
        # snapshot Workbook. Jangan menulis paid_total sintetis ke snapshot.
        invoice_row = cursor.execute(
            "SELECT workbook_id, sheet_id FROM invoice_header WHERE no_invoice = ? LIMIT 1",
            (invoice,),
        ).fetchone()
        if invoice_row and invoice_row[0]:
            wb_row = cursor.execute(
                "SELECT snapshot_json FROM invoice_workbook WHERE workbook_id = ? LIMIT 1",
                (invoice_row[0],),
            ).fetchone()
            snapshot_raw = str(wb_row[0] or "") if wb_row else ""
            try:
                snapshot_data = json.loads(snapshot_raw) if snapshot_raw else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                snapshot_data = {}
            if isinstance(snapshot_data, dict) and snapshot_data:
                custom = snapshot_data.setdefault("custom", {})
                if not isinstance(custom, dict):
                    custom = {}
                    snapshot_data["custom"] = custom
                all_meta = custom.setdefault("kargoInvoiceSheets", {})
                if not isinstance(all_meta, dict):
                    all_meta = {}
                    custom["kargoInvoiceSheets"] = all_meta
                sheet_meta = all_meta.setdefault(str(invoice_row[1] or ""), {})
                if not isinstance(sheet_meta, dict):
                    sheet_meta = {}
                    all_meta[str(invoice_row[1] or "")] = sheet_meta
                sheet_meta.update({
                    "no_invoice": invoice,
                    "status": status_new,
                    "paid_total": paid_after,
                    "total_akhir": total,
                })
                cursor.execute(
                    "UPDATE invoice_workbook SET snapshot_json = ?, updated_at = CURRENT_TIMESTAMP WHERE workbook_id = ?",
                    (json.dumps(snapshot_data, ensure_ascii=False), invoice_row[0]),
                )
            else:
                cursor.execute(
                    "UPDATE invoice_workbook SET updated_at = CURRENT_TIMESTAMP WHERE workbook_id = ?",
                    (invoice_row[0],),
                )

        if status_new == "LUNAS":
            selesai, pesan_selesai = _selesaikan_resi_invoice_cursor(cursor, invoice)
            if not selesai:
                conn.rollback()
                return False, pesan_selesai

        conn.commit()
        return True, {
            "payment_id": payment_id,
            "no_invoice": invoice,
            "nominal": amount,
            "total_tagihan": total,
            "paid_total": paid_after,
            "remaining": max(0, total - paid_after),
            "status": status_new,
        }
    except Exception as exc:
        _rollback(conn)
        logger.exception("[Invoice] Gagal mencatat pembayaran %s", invoice)
        return False, str(exc)
    finally:
        _close(conn)


def ambil_ringkasan_pembayaran_invoice(no_invoice):
    """Ambil total invoice dan saldo pembayaran terkini dari database.

    Ringkasan ini dipakai dialog Catat Pembayaran untuk menawarkan pengisian
    nominal pelunasan tanpa mengandalkan total/status yang mungkin masih cache
    pada editor Workbook.
    """
    invoice = str(no_invoice or "").strip().upper()
    if not invoice:
        return None
    row = _fetchone(
        """
        SELECT
            COALESCE(h.total_akhir, 0) AS total_tagihan,
            UPPER(COALESCE(h.status, '')) AS status,
            COALESCE(SUM(p.nominal), 0) AS total_dibayar
        FROM invoice_header AS h
        LEFT JOIN invoice_payment AS p ON p.no_invoice = h.no_invoice
        WHERE UPPER(h.no_invoice) = ?
        GROUP BY h.no_invoice, h.total_akhir, h.status
        LIMIT 1
        """,
        (invoice,),
    )
    if not row:
        return None
    total_tagihan = max(0, int(row[0] or 0))
    total_dibayar = max(0, int(row[2] or 0))
    status = _status_invoice_berdasarkan_pembayaran(
        total_tagihan, total_dibayar, row[1]
    )
    return {
        "no_invoice": invoice,
        "total_tagihan": total_tagihan,
        "total_dibayar": total_dibayar,
        "sisa_tagihan": max(0, total_tagihan - total_dibayar),
        "status": status,
    }


def ambil_pembayaran_invoice(no_invoice):
    invoice = str(no_invoice or "").strip().upper()
    return _fetchall(
        """
        SELECT payment_id, tanggal, nominal, metode, referensi, catatan, created_at,
               created_by_username, created_by_name
        FROM invoice_payment WHERE no_invoice = ?
        ORDER BY tanggal ASC, rowid ASC
        """,
        (invoice,),
    )

def ambil_data_dialog_pembayaran_invoice(no_invoice):
    """Ambil ringkasan dan riwayat pembayaran dalam satu snapshot SQLite.

    Satu transaksi baca mencegah ringkasan saldo dan daftar transaksi berasal
    dari waktu yang berbeda ketika admin lain mencatat pembayaran bersamaan.
    Fungsi ini hanya membaca; tidak mengubah header, pembayaran, atau sync state.
    """
    invoice = str(no_invoice or "").strip().upper()
    if not invoice:
        return None

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN")
        summary_row = cursor.execute(
            """
            SELECT
                COALESCE(h.total_akhir, 0) AS total_tagihan,
                UPPER(COALESCE(h.status, '')) AS status,
                COALESCE(SUM(p.nominal), 0) AS total_dibayar
            FROM invoice_header AS h
            LEFT JOIN invoice_payment AS p ON p.no_invoice = h.no_invoice
            WHERE UPPER(h.no_invoice) = ?
            GROUP BY h.no_invoice, h.total_akhir, h.status
            LIMIT 1
            """,
            (invoice,),
        ).fetchone()
        if not summary_row:
            conn.rollback()
            return None

        payment_rows = cursor.execute(
            """
            SELECT payment_id, tanggal, nominal, metode, referensi, catatan, created_at,
                   created_by_username, created_by_name
            FROM invoice_payment
            WHERE no_invoice = ?
            ORDER BY tanggal ASC, rowid ASC
            """,
            (invoice,),
        ).fetchall()

        total_tagihan = max(0, int(summary_row[0] or 0))
        total_dibayar = max(0, int(summary_row[2] or 0))
        status = _status_invoice_berdasarkan_pembayaran(
            total_tagihan, total_dibayar, summary_row[1]
        )
        summary = {
            "no_invoice": invoice,
            "total_tagihan": total_tagihan,
            "total_dibayar": total_dibayar,
            "sisa_tagihan": max(0, total_tagihan - total_dibayar),
            "status": status,
        }
        conn.commit()
        return {"summary": summary, "payments": list(payment_rows or ())}
    except Exception:
        _rollback(conn)
        raise
    finally:
        _close(conn)


def simpan_atau_update_invoice(header, items, is_update=False):
    """Menyimpan atau memperbarui invoice beserta detailnya secara atomic."""

    no_invoice = str(header.get("no_invoice", "")).strip().upper()
    auto_prefix = str(header.get("auto_invoice_prefix") or "").strip().upper()
    if is_update and not no_invoice:
        return False, "Nomor invoice tidak boleh kosong."
    if str(header.get("status") or "").strip().upper() == "BATAL":
        return False, "Status BATAL hanya dapat ditetapkan melalui aksi Batalkan Invoice."
    if not items:
        return False, "Item invoice tidak boleh kosong."
    # Invoice terpusat di SBY; hak tulis diperiksa pada branch efektif.
    invoice_branch = str(numbering_service.CENTRAL_INVOICE_BRANCH).strip().upper()
    try:
        _pastikan_boleh_kelola_penagihan()
        _pastikan_boleh_tulis_cabang(invoice_branch)
    except PermissionError as exc:
        return False, str(exc)

    conn = None
    try:
        from datetime import datetime

        creator_name = str(
            CURRENT_SESSION.get("nama_lengkap")
            or CURRENT_SESSION.get("username")
            or "ADMIN"
        ).strip()
        if not is_update:
            try:
                metadata_obj = json.loads(str(header.get("metadata_json") or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata_obj = {}
            if not isinstance(metadata_obj, dict):
                metadata_obj = {}
            if not str(metadata_obj.get("signer") or "").strip():
                metadata_obj["signer"] = creator_name.upper()
                header["metadata_json"] = json.dumps(metadata_obj, ensure_ascii=False)

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        if is_update and no_invoice:
            existing_link = cursor.execute(
                "SELECT workbook_id, sheet_id, sheet_name, sheet_order FROM invoice_header WHERE no_invoice = ? LIMIT 1",
                (no_invoice,),
            ).fetchone()
            if existing_link:
                header.setdefault("workbook_id", existing_link[0])
                header.setdefault("sheet_id", existing_link[1])
                header.setdefault("sheet_name", existing_link[2])
                header.setdefault("sheet_order", existing_link[3])
        if not header.get("workbook_id"):
            header["workbook_id"] = "WB-" + uuid.uuid4().hex[:20].upper()
        if not header.get("sheet_id"):
            header["sheet_id"] = "SHEET-" + uuid.uuid4().hex[:20].upper()
        header.setdefault("sheet_name", "Sheet 1")
        header.setdefault("sheet_order", 0)

        snapshot = _snapshot_metadata_invoice(header.get("metadata_json"))
        workbook_payload = {
            "workbook_id": header["workbook_id"],
            "no_workbook": header.get("no_workbook"),
            "client": header.get("client", ""),
            "tanggal": header.get("tanggal", ""),
            "snapshot_json": json.dumps(snapshot, ensure_ascii=False) if snapshot else "",
            "sheet_order_json": json.dumps([header["sheet_id"]], ensure_ascii=False),
        }
        _upsert_invoice_workbook_cursor(cursor, workbook_payload, now)

        source_resi = header.get("source_resi")
        if not source_resi:
            source_resi = _sumber_resi_dari_item_invoice(items)
        pesan = _validasi_source_resi_invoice_cursor(
            cursor, source_resi, no_invoice
        )
        if pesan:
            conn.rollback()
            return False, pesan

        if not is_update:
            no_invoice = _alokasikan_nomor_invoice_otomatis_cursor(cursor, header)
            if not no_invoice:
                conn.rollback()
                return False, "Nomor invoice tidak berhasil dibuat."
            header["no_invoice"] = no_invoice

        pesan = _simpan_header_invoice(cursor, header, no_invoice, now, is_update)
        if pesan:
            conn.rollback()
            return False, pesan

        detail_changed = _simpan_detail_invoice(cursor, no_invoice, items)
        relation_changed = _sinkronkan_invoice_resi_cursor(
            cursor, no_invoice, items, source_resi
        )
        _sinkronkan_data_resi_dari_invoice_cursor(
            cursor, no_invoice, header, items, source_resi
        )
        if is_update and (detail_changed or relation_changed):
            _touch_invoice_header_after_child_change(cursor, no_invoice, now)
        conn.commit()
        return True, "Sukses"
    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        if "invoice_header.no_invoice" in str(exc):
            return False, "Nomor invoice sudah digunakan."
        logger.exception("[Invoice] Integrity error")
        return False, str(exc)
    except Exception as exc:
        _rollback(conn)
        logger.exception("[Invoice] Gagal simpan/update")
        return False, str(exc)
    finally:
        _close(conn)

def ambil_histori_invoice(limit=300, keyword=""):
    """Ambil satu baris histori per Workbook tanpa agregasi status Workbook."""
    keyword = str(keyword or "").strip().casefold()
    query = """
        SELECT w.workbook_id, w.no_workbook, w.tanggal, w.client,
               COUNT(h.no_invoice) AS jumlah_sheet,
               COALESCE(SUM(COALESCE(h.total_akhir, 0)), 0) AS total_tagihan,
               COALESCE(SUM(CASE
                   WHEN UPPER(COALESCE(h.status, '')) = 'LUNAS'
                       THEN COALESCE(h.total_akhir, 0)
                   ELSE COALESCE(p.total_bayar, 0)
               END), 0) AS total_dibayar,
               w.sheet_order_json,
               COALESCE(w.updated_at, w.created_at, w.tanggal, '') AS terakhir_diubah
        FROM invoice_workbook w
        LEFT JOIN invoice_header h ON h.workbook_id = w.workbook_id
        LEFT JOIN (
            SELECT no_invoice, SUM(nominal) AS total_bayar
            FROM invoice_payment GROUP BY no_invoice
        ) p ON p.no_invoice = h.no_invoice
    """
    params = []
    if keyword:
        pola = f"%{keyword}%"
        query += (
            " WHERE LOWER(COALESCE(w.no_workbook, '')) LIKE ?"
            " OR LOWER(COALESCE(w.client, '')) LIKE ?"
            " OR LOWER(COALESCE(w.tanggal, '')) LIKE ?"
            " OR LOWER(COALESCE(h.no_invoice, '')) LIKE ?"
            " OR LOWER(COALESCE(h.sheet_name, '')) LIKE ?"
        )
        params.extend((pola, pola, pola, pola, pola))
    query += " GROUP BY w.workbook_id ORDER BY w.updated_at DESC, w.created_at DESC"
    if not keyword:
        query += " LIMIT ?"
        params.append(max(1, int(limit)))

    rows = _fetchall(query, tuple(params)) or []
    hasil = []
    for row in rows:
        (
            workbook_id, no_workbook, tanggal, client, jumlah, total, paid,
            order_json, terakhir_diubah,
        ) = row
        try:
            ordered_sheet_ids = json.loads(order_json or "[]")
            jumlah_sheet = (
                len(ordered_sheet_ids)
                if isinstance(ordered_sheet_ids, list)
                else int(jumlah or 0)
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            jumlah_sheet = int(jumlah or 0)

        total_tagihan = int(total or 0)
        total_dibayar = int(paid or 0)
        hasil.append((
            workbook_id,
            no_workbook,
            tanggal,
            client,
            int(jumlah_sheet or 0),
            total_tagihan,
            total_dibayar,
            max(0, total_tagihan - total_dibayar),
            str(terakhir_diubah or ""),
        ))
    return hasil

def cari_workbook_invoice_untuk_customer(nama_customer, limit=25):
    """Cari Workbook tersimpan yang memiliki Invoice untuk Bill To persis sama.

    Pencocokan dilakukan pada invoice_header.client (identitas Bill To per-sheet),
    bukan hanya invoice_workbook.client yang merupakan default workbook. Hanya
    Invoice bernomor yang dihitung; draft kosong dan Invoice BATAL diabaikan.
    Hasil diurutkan dari Workbook yang terakhir diperbarui.
    """
    customer = " ".join(str(nama_customer or "").strip().upper().split())
    if not customer:
        return []
    try:
        batas = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        batas = 25

    rows = _fetchall(
        """
        SELECT
            w.workbook_id,
            COALESCE(w.no_workbook, ''),
            COALESCE(w.client, ''),
            COALESCE(w.updated_at, w.created_at, ''),
            COUNT(DISTINCT h.no_invoice)
        FROM invoice_workbook AS w
        JOIN invoice_header AS h ON h.workbook_id = w.workbook_id
        WHERE UPPER(TRIM(COALESCE(h.client, ''))) = ?
          AND TRIM(COALESCE(h.no_invoice, '')) <> ''
          AND UPPER(COALESCE(h.status, '')) <> 'BATAL'
        GROUP BY w.workbook_id
        ORDER BY COALESCE(w.updated_at, w.created_at) DESC,
                 COALESCE(w.no_workbook, '') DESC
        LIMIT ?
        """,
        (customer, batas),
    ) or []
    return [
        {
            "workbook_id": str(row[0] or "").strip(),
            "no_workbook": str(row[1] or "").strip(),
            "client": str(row[2] or "").strip().upper(),
            "updated_at": str(row[3] or "").strip(),
            "invoice_count": int(row[4] or 0),
        }
        for row in rows
        if str(row[0] or "").strip()
    ]


def ambil_workbook_id_untuk_invoice(no_invoice):
    """Ambil ID induk Workbook dari salah satu nomor invoice-sheet."""
    invoice = str(no_invoice or "").strip().upper()
    if not invoice:
        return None
    row = _fetchone(
        "SELECT workbook_id FROM invoice_header WHERE UPPER(no_invoice) = ? LIMIT 1",
        (invoice,),
    )
    return str(row[0] or "").strip() if row and row[0] else None


def ambil_invoice_by_no(no_invoice):
    """Membaca data lengkap invoice (header & detail) untuk ditampilkan ke editor."""

    conn = None
    try:
        conn = get_db_connection()
        header = conn.execute(
            """
            SELECT client, tipe_invoice, jenis_pajak, status, tanggal, metadata_json,
                   created_by_user_id, created_by_username, created_by_name,
                   updated_by_user_id, updated_by_username, updated_by_name
            FROM invoice_header
            WHERE no_invoice = ?
            """,
            (no_invoice,)
        ).fetchone()

        if not header:
            return None, None

        details = conn.execute(
            "SELECT data_kolom FROM invoice_detail WHERE no_invoice = ? ORDER BY nomor_urut ASC",
            (no_invoice,)
        ).fetchall()

        return header, details
    except Exception:
        logger.exception(
            "[Invoice] Gagal baca detail invoice %s",
            no_invoice,
        )
        raise
    finally:
        _close(conn)

# ==============================================================================
# 07. MASTER PENGIRIM (SHIPPER)
# ==============================================================================

def ambil_semua_master_pengirim(kode_cabang):
    """Menarik semua data pelanggan tetap pengirim di cabang saat ini"""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not kode_cabang:
        return []
    try:
        return _fetchall(
            """
            SELECT id_pengirim, kode_cabang,
                   COALESCE(nama, '') AS nama,
                   COALESCE(no_hp, '') AS no_hp,
                   COALESCE(alamat, '') AS alamat,
                   COALESCE(kota, '') AS kota
            FROM master_pengirim
            WHERE kode_cabang = ?
            ORDER BY TRIM(COALESCE(nama, '')) COLLATE NOCASE ASC
            """,
            (kode_cabang,),
        )
    except Exception as e:
        logger.error("[Master Pengirim] Gagal mengambil data: %s", e)
        return []

def ambil_histori_transaksi_by_pengirim(nama_pengirim, kode_cabang):
    """Melacak histori pengiriman dari view ringkasan Resi.

    Koli, berat, dan CBM berasal dari data_resi_detail dan hanya tersedia
    sebagai kolom turunan pada v_data_resi, bukan pada tabel data_resi.
    """
    nama_pengirim = str(nama_pengirim or "").strip()
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not nama_pengirim or not kode_cabang:
        return []
    try:
        return _fetchall(
            """
            SELECT COALESCE(tanggal_masuk, '') AS tanggal_masuk,
                   COALESCE(no_resi, '') AS no_resi,
                   COALESCE(penerima, '') AS penerima,
                   COALESCE(koli, 0) AS koli,
                   COALESCE(berat, 0) AS berat,
                   COALESCE(cbm, 0) AS cbm,
                   COALESCE(total_ongkir, 0) AS total_ongkir
            FROM v_data_resi
            WHERE TRIM(UPPER(COALESCE(pengirim, ''))) = TRIM(UPPER(?))
              AND TRIM(UPPER(COALESCE(kode_cabang, ''))) = TRIM(UPPER(?))
            ORDER BY tanggal_masuk DESC, rowid DESC
            """,
            (nama_pengirim, kode_cabang),
        )
    except sqlite3.Error as exc:
        logger.exception("[Histori Pengirim] Gagal mengambil data: %s", exc)
        return []

def tambah_master_pengirim(kode_cabang, nama, no_hp="", kota="", alamat=""):
    """Menambah master pengirim baru tanpa mengubah data master yang sudah ada."""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    nama, no_hp, kota, alamat = (
        _upper(nama), _text(no_hp), _upper(kota), _upper(alamat)
    )
    if not nama:
        return False, "Nama pengirim tidak boleh kosong."
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, str(exc)

    try:
        with _db_transaction(immediate=True) as (conn, cursor):
            sudah_ada = cursor.execute(
                """
                SELECT id_pengirim FROM master_pengirim
                WHERE kode_cabang = ?
                  AND TRIM(UPPER(COALESCE(nama, ''))) = TRIM(UPPER(?))
                LIMIT 1
                """,
                (kode_cabang, nama),
            ).fetchone()
            if sudah_ada:
                conn.rollback()
                return False, f"Pengirim '{nama}' sudah terdaftar di cabang ini."

            cursor.execute(
                """
                INSERT INTO master_pengirim (
                    id_pengirim, kode_cabang, nama, no_hp, alamat, kota,
                    is_synced, sync_id
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    f"SHP-{uuid.uuid4().hex[:12].upper()}",
                    kode_cabang, nama, no_hp if no_hp else None, alamat, kota,
                    str(uuid.uuid4()),
                ),
            )
        return True, "Pengirim berhasil ditambahkan."
    except Exception as exc:
        return False, str(exc)

def update_master_pengirim_dari_tabel(
    id_pengirim, kode_cabang, nama, no_hp, kota, alamat
):
    nama, no_hp, kota, alamat = (
        _upper(nama), _text(no_hp), _upper(kota), _upper(alamat)
    )
    if not nama:
        return False, "Nama pengirim tidak boleh kosong."
    try:
        kode_cabang = _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, str(exc)

    try:
        with _db_transaction(write=True) as (conn, cursor):
            cursor.execute(
                """
                UPDATE master_pengirim
                SET nama = ?, no_hp = ?, kota = ?, alamat = ?,
                    is_synced = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id_pengirim = ? AND kode_cabang = ?
                """,
                (nama, no_hp if no_hp else None, kota, alamat,
                 id_pengirim, kode_cabang),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return False, "Data pengirim tidak ditemukan atau sudah berubah. Muat ulang daftar lalu coba lagi."
        return True, ""
    except Exception as exc:
        return False, str(exc)

# ==============================================================================
# 08. MASTER PENERIMA (CONSIGNEE)
# ==============================================================================

def ambil_semua_master_penerima(kode_cabang):
    """Menarik semua data pelanggan tetap penerima di cabang saat ini untuk ditampilkan di tabel"""
    return _fetchall(
        """
        SELECT id_penerima, kode_cabang, nama, no_hp, alamat, kota
        FROM master_penerima
        WHERE kode_cabang = ?
        ORDER BY nama ASC
        """,
        (kode_cabang,),
    )

def ambil_histori_transaksi_by_penerima(nama_penerima, kode_cabang):
    """Melacak histori penerimaan dari view ringkasan Resi."""
    nama_penerima = str(nama_penerima or "").strip()
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not nama_penerima or not kode_cabang:
        return []
    try:
        return _fetchall(
            """
            SELECT COALESCE(tanggal_masuk, '') AS tanggal_masuk,
                   COALESCE(no_resi, '') AS no_resi,
                   COALESCE(pengirim, '') AS pengirim,
                   COALESCE(koli, 0) AS koli,
                   COALESCE(berat, 0) AS berat,
                   COALESCE(cbm, 0) AS cbm,
                   COALESCE(kota_asal, '') AS kota_asal,
                   COALESCE(total_ongkir, 0) AS total_ongkir
            FROM v_data_resi
            WHERE TRIM(UPPER(COALESCE(penerima, ''))) = TRIM(UPPER(?))
              AND TRIM(UPPER(COALESCE(kode_cabang, ''))) = TRIM(UPPER(?))
            ORDER BY tanggal_masuk DESC, rowid DESC
            """,
            (nama_penerima, kode_cabang),
        )
    except sqlite3.Error as exc:
        logger.exception("[Histori Penerima] Gagal mengambil data: %s", exc)
        return []

def ambil_semua_master_penerima_full(kode_cabang):
    """Mengambil data lengkap master penerima ter-optimasi dengan GROUP BY."""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    if not kode_cabang:
        return []
    try:
        return _fetchall(
            """
            SELECT p.id_penerima,
                   COALESCE(p.nama, ''),
                   COALESCE(p.no_hp, ''),
                   COALESCE(p.alamat, ''),
                   COALESCE(p.kota, ''),
                   COALESCE(p.provinsi, ''),
                   COUNT(r.no_resi) AS total_transaksi,
                   COALESCE(p.pembayaran, 'TF (INVOICE)'),
                   COALESCE(p.status_tagihan, 'NORMAL')
            FROM master_penerima p
            LEFT JOIN data_resi r
                   ON r.kode_cabang = p.kode_cabang
                  AND TRIM(UPPER(COALESCE(r.penerima, ''))) = TRIM(UPPER(COALESCE(p.nama, '')))
                  AND COALESCE(TRIM(r.deleted_at), '') = ''
            WHERE p.kode_cabang = ?
            GROUP BY p.id_penerima
            ORDER BY TRIM(COALESCE(p.nama, '')) COLLATE NOCASE ASC
            """,
            (kode_cabang,),
        )
    except sqlite3.Error as exc:
        logger.error("[Master Penerima] Gagal mengambil data: %s", exc)
        return []

def tambah_master_penerima(
    kode_cabang,
    nama,
    no_hp="",
    alamat="",
    kota="",
    provinsi="",
    pembayaran="TF (INVOICE)",
):
    """Menambah master penerima baru tanpa mengubah data master yang sudah ada."""
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    nama, no_hp, alamat, kota, provinsi = (
        _upper(nama), _text(no_hp), _upper(alamat), _upper(kota), _upper(provinsi)
    )
    pembayaran = normalisasi_metode_pembayaran(pembayaran)
    if not nama:
        return False, "Nama penerima tidak boleh kosong."
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, str(exc)

    try:
        with _db_transaction(immediate=True) as (conn, cursor):
            sudah_ada = cursor.execute(
                """
                SELECT id_penerima FROM master_penerima
                WHERE kode_cabang = ?
                  AND TRIM(UPPER(COALESCE(nama, ''))) = TRIM(UPPER(?))
                LIMIT 1
                """,
                (kode_cabang, nama),
            ).fetchone()
            if sudah_ada:
                conn.rollback()
                return False, f"Penerima '{nama}' sudah terdaftar di cabang ini."

            cursor.execute(
                """
                INSERT INTO master_penerima (
                    id_penerima, kode_cabang, nama, no_hp, alamat, kota,
                    provinsi, total_transaksi, pembayaran, status_tagihan,
                    is_synced, sync_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'NORMAL', 0, ?)
                """,
                (
                    f"CNE-{uuid.uuid4().hex[:12].upper()}",
                    kode_cabang, nama, no_hp if no_hp else None, alamat, kota,
                    provinsi if provinsi else None, pembayaran, str(uuid.uuid4()),
                ),
            )
        return True, "Penerima berhasil ditambahkan."
    except Exception as exc:
        return False, str(exc)

def ubah_status_tagihan_penerima(id_penerima, status_baru, kode_cabang):
    """Mengubah status tagihan penerima."""
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
        with _db_transaction(write=True) as (_, cursor):
            cursor.execute(
                """
                UPDATE master_penerima
                SET status_tagihan = ?, is_synced = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id_penerima = ? AND kode_cabang = ?
                """,
                (status_baru, id_penerima, kode_cabang),
            )
            berubah = cursor.rowcount > 0
        return berubah
    except PermissionError as exc:
        # Kontrak fungsi ini bool; penolakan izin bukan exception ke UI.
        logger.warning("[Master Penerima] Ubah status ditolak: %s", exc)
        return False
    except sqlite3.Error as exc:
        logger.error("[Master Penerima] Gagal mengubah status: %s", exc)
        return False

def update_master_penerima_dari_tabel(
    id_penerima, kode_cabang, nama, no_hp, alamat, kota, provinsi, pembayaran
):
    id_penerima = _text(id_penerima)
    kode_cabang = _kode_cabang_aktif(kode_cabang)
    nama, no_hp, alamat, kota, provinsi = (
        _upper(nama), _text(no_hp), _upper(alamat), _upper(kota), _upper(provinsi)
    )
    pembayaran = normalisasi_metode_pembayaran(pembayaran)
    if not nama:
        return False, "Nama penerima tidak boleh kosong."
    try:
        _pastikan_boleh_tulis_cabang(kode_cabang)
    except PermissionError as exc:
        return False, str(exc)

    try:
        with _db_transaction(write=True) as (conn, cursor):
            cursor.execute(
                """
                UPDATE master_penerima
                SET nama = ?, no_hp = ?, alamat = ?, kota = ?, provinsi = ?,
                    pembayaran = ?, is_synced = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id_penerima = ? AND kode_cabang = ?
                """,
                (
                    nama, no_hp if no_hp else None, alamat, kota,
                    provinsi if provinsi else None, pembayaran,
                    id_penerima, kode_cabang,
                ),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return False, "Data penerima tidak ditemukan atau sudah berubah. Muat ulang daftar lalu coba lagi."
        return True, ""
    except Exception as exc:
        return False, str(exc)

# ==============================================================================
# 09. MASTER TRUK & SOPIR
# ==============================================================================

def _normalisasi_input_truk(nopol, jenis, sopir, hp, ket, foto):
    return (
        str(nopol or "").strip().upper(),
        str(jenis or "").strip(),
        str(sopir or "").strip().upper(),
        str(hp or "").strip(),
        str(ket or "").strip().upper(),
        str(foto or "").strip(),
    )

def simpan_atau_update_truk(
    db_name,
    no_polisi,
    nama_sopir,
    jenis_truk,
    hp_sopir,
    ket_truk,
    foto_truk="",
    kode_cabang=None,
):
    """Menambah atau memperbarui truk pada cabang aktif."""
    cabang = _kode_cabang_aktif(kode_cabang)
    nopol, jenis, sopir, hp, ket, foto = _normalisasi_input_truk(
        no_polisi, jenis_truk, nama_sopir, hp_sopir, ket_truk, foto_truk
    )
    if not cabang:
        return False, "Kode cabang tidak tersedia. Silakan login ulang."
    if not nopol:
        return False, "No. Polisi wajib diisi."
    if not jenis:
        return False, "Jenis truk wajib diisi."
    try:
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError as exc:
        return False, str(exc)

    try:
        with _db_transaction(db_name, immediate=True) as (_, cursor):
            cursor.execute(
                """
                INSERT INTO truk (
                    kode_cabang, no_polisi, jenis_truk,
                    nama_sopir, hp_sopir, ket_truk,
                    foto_truk, sync_id, is_synced, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)
                ON CONFLICT(kode_cabang, no_polisi) DO UPDATE SET
                    sync_id = COALESCE(NULLIF(truk.sync_id, ''), excluded.sync_id),
                    jenis_truk = CASE WHEN TRIM(excluded.jenis_truk) <> ''
                                      THEN excluded.jenis_truk ELSE truk.jenis_truk END,
                    nama_sopir = CASE WHEN TRIM(excluded.nama_sopir) <> ''
                                      THEN excluded.nama_sopir ELSE truk.nama_sopir END,
                    hp_sopir = CASE WHEN TRIM(excluded.hp_sopir) <> ''
                                    THEN excluded.hp_sopir ELSE truk.hp_sopir END,
                    ket_truk = CASE WHEN TRIM(excluded.ket_truk) <> ''
                                    THEN excluded.ket_truk ELSE truk.ket_truk END,
                    foto_truk = CASE WHEN TRIM(excluded.foto_truk) <> ''
                                     THEN excluded.foto_truk ELSE truk.foto_truk END,
                    is_synced = 0,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (cabang, nopol, jenis, sopir, hp, ket, foto, str(uuid.uuid4())),
            )
        return True, ""
    except sqlite3.Error as exc:
        return False, str(exc)

def ambil_semua_truk(db_name=None, kode_cabang=None):
    """Menampilkan daftar truk milik cabang aktif."""
    try:
        return _fetchall(
            """
            SELECT no_polisi, nama_sopir, jenis_truk, hp_sopir, ket_truk
            FROM truk
            WHERE kode_cabang = ?
            ORDER BY no_polisi ASC
            """,
            (_kode_cabang_aktif(kode_cabang),),
            db_name=db_name,
        )
    except sqlite3.Error as exc:
        logger.error("[Truk] Gagal mengambil data: %s", exc)
        return []

def ambil_semua_truk_full(kode_cabang=None):
    """Mengambil seluruh data truk milik cabang aktif untuk tabel UI."""
    try:
        return _fetchall(
            """
            SELECT no_polisi, jenis_truk, nama_sopir,
                   hp_sopir, ket_truk, foto_truk
            FROM truk
            WHERE kode_cabang = ?
            ORDER BY no_polisi ASC
            """,
            (_kode_cabang_aktif(kode_cabang),),
        )
    except sqlite3.Error as exc:
        logger.error("[Truk] Gagal mengambil data lengkap: %s", exc)
        return []

def simpan_atau_update_truk_full(
    nopol, jenis, sopir, hp, ket, foto, mode="TAMBAH", kode_cabang=None
):
    """Tambah/edit master Truk hanya pada cabang login aktif."""
    cabang = _kode_cabang_aktif(kode_cabang)
    nopol, jenis, sopir, hp, ket, foto = _normalisasi_input_truk(
        nopol, jenis, sopir, hp, ket, foto
    )
    mode = _upper(mode or "TAMBAH")
    if not cabang:
        return False, "Kode cabang tidak tersedia. Silakan login ulang."
    if not nopol:
        return False, "No. Polisi wajib diisi."
    if not jenis:
        return False, "Jenis truk wajib diisi."
    try:
        _pastikan_boleh_tulis_cabang(cabang)
    except PermissionError as exc:
        return False, str(exc)

    sync_id_baru = str(uuid.uuid4())
    try:
        with _db_transaction(immediate=True) as (conn, cursor):
            ada = cursor.execute(
                "SELECT 1 FROM truk WHERE kode_cabang = ? AND no_polisi = ?",
                (cabang, nopol),
            ).fetchone() is not None

            if mode == "TAMBAH":
                if ada:
                    conn.rollback()
                    return False, (
                        f"No. Polisi {nopol} sudah terdaftar pada "
                        f"cabang {cabang}. Gunakan menu Edit untuk memperbarui data."
                    )
                cursor.execute(
                    """
                    INSERT INTO truk (
                        kode_cabang, no_polisi, jenis_truk,
                        nama_sopir, hp_sopir, ket_truk,
                        foto_truk, sync_id, is_synced, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)
                    """,
                    (cabang, nopol, jenis, sopir, hp, ket, foto, sync_id_baru),
                )
            elif mode == "EDIT":
                if not ada:
                    conn.rollback()
                    return False, (
                        f"Data truk {nopol} tidak ditemukan pada cabang {cabang}."
                    )
                cursor.execute(
                    """
                    UPDATE truk
                    SET jenis_truk = ?, nama_sopir = ?, hp_sopir = ?,
                        ket_truk = ?, foto_truk = ?,
                        sync_id = COALESCE(NULLIF(sync_id, ''), ?),
                        is_synced = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE kode_cabang = ? AND no_polisi = ?
                    """,
                    (jenis, sopir, hp, ket, foto, sync_id_baru, cabang, nopol),
                )
            else:
                conn.rollback()
                return False, f"Mode penyimpanan truk tidak dikenal: {mode}"
        return True, ""
    except sqlite3.Error as exc:
        return False, str(exc)

# ==============================================================================
# 10. MASTER KAPAL
# ==============================================================================

def ambil_semua_kapal_full():
    """Menarik semua kolom data kapal kargo terdaftar untuk di-render ke UI"""
    try:
        return _fetchall(
            """
            SELECT COALESCE(nama_kapal,''), COALESCE(tujuan,''),
                   COALESCE(ket_kapal,''), COALESCE(foto_kapal,'')
            FROM kapal
            ORDER BY nama_kapal ASC
            """
        )
    except Exception as e:
        logger.error(f"[Kapal] Gagal mengambil data: {e}")
        return []

def simpan_atau_update_kapal_full(nama_kapal, tujuan, ket, foto, mode="TAMBAH"):
    """Menyimpan atau memperbarui master kapal; khusus home branch Surabaya."""
    try:
        _pastikan_boleh_kelola_master_kapal()
    except PermissionError as exc:
        return False, str(exc)

    nama_kapal, tujuan, ket, foto = (
        _upper(nama_kapal), _upper(tujuan), _upper(ket), _text(foto)
    )
    mode = _upper(mode or "TAMBAH")
    if not nama_kapal:
        return False, "Nama Kapal wajib diisi."

    sync_id_baru = str(uuid.uuid4())
    try:
        with _db_transaction(immediate=True) as (conn, cursor):
            ada = cursor.execute(
                "SELECT 1 FROM kapal WHERE nama_kapal = ?", (nama_kapal,)
            ).fetchone() is not None
            if mode == "TAMBAH":
                if ada:
                    conn.rollback()
                    return (
                        False,
                        f"Kapal '{nama_kapal}' sudah terdaftar. Gunakan menu Edit untuk memperbarui data.",
                    )
                cursor.execute(
                    """
                    INSERT INTO kapal (
                        nama_kapal, tujuan, ket_kapal, foto_kapal,
                        sync_id, is_synced, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)
                    """,
                    (nama_kapal, tujuan, ket, foto, sync_id_baru),
                )
            elif mode == "EDIT":
                if not ada:
                    conn.rollback()
                    return False, f"Data Kapal '{nama_kapal}' tidak ditemukan."
                cursor.execute(
                    """
                    UPDATE kapal
                    SET tujuan = ?, ket_kapal = ?, foto_kapal = ?,
                        sync_id = COALESCE(NULLIF(sync_id, ''), ?),
                        is_synced = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE nama_kapal = ?
                    """,
                    (tujuan, ket, foto, sync_id_baru, nama_kapal),
                )
            else:
                conn.rollback()
                return False, f"Mode penyimpanan Kapal tidak dikenal: {mode}"
        return True, ""
    except Exception as exc:
        return False, str(exc)

# ==============================================================================
# 11. SETTING SISTEM & CABANG
# ==============================================================================

def ambil_semua_data_cabang(limit=10):
    """Mengambil daftar kantor cabang dari database."""
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 10
    try:
        return _fetchall(
            """
            SELECT kode_cabang, nama_cabang, resi_prefix,
                   start_seq_json, aturan_prefix
            FROM data_cabang
            ORDER BY kode_cabang ASC
            LIMIT ?
            """,
            (limit,),
        )
    except sqlite3.Error as exc:
        logger.error("[Setting] Gagal mengambil cabang: %s", exc)
        return []

_ADMIN_USER_FUNCTION = "admin-user-management"


def _online_user_management_active() -> bool:
    """True hanya untuk akun Supabase aktif; DEV_SUPER tetap lokal."""
    return (
        not bool(CURRENT_SESSION.get("is_developer"))
        and bool(str(CURRENT_SESSION.get("auth_email") or "").strip())
    )


def _invoke_user_management(action: str, payload: dict | None = None) -> dict:
    """Panggil Edge Function manajemen user dengan JWT sesi aktif.

    Dipanggil langsung via HTTP agar error body dari Edge Function dapat
    diteruskan ke UI/log secara jelas, tanpa bergantung pada formatting
    exception versi supabase-py. Tidak pernah menggunakan service-role key.
    """
    if not _online_user_management_active():
        raise RuntimeError("Manajemen user Supabase hanya tersedia untuk akun online.")

    token = _supabase_access_token()
    if not token:
        raise RuntimeError("Sesi Supabase tidak aktif. Silakan login ulang.")

    endpoint = (
        f"{str(SUPABASE_URL or '').rstrip('/')}/functions/v1/"
        f"{_ADMIN_USER_FUNCTION}"
    )
    if not endpoint.startswith("http"):
        raise RuntimeError("SUPABASE_URL belum dikonfigurasi.")

    body = {"action": str(action or '').strip().lower()}
    if isinstance(payload, dict):
        body.update(payload)

    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "apikey": str(SUPABASE_PUBLISHABLE_KEY or ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8", errors="replace")
            status_code = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        detail = str(
            data.get("error")
            or data.get("message")
            or raw
            or f"HTTP {exc.code}"
        ).strip()
        raise RuntimeError(
            f"Edge Function {_ADMIN_USER_FUNCTION} mengembalikan HTTP "
            f"{exc.code}: {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Tidak dapat menghubungi Edge Function {_ADMIN_USER_FUNCTION}: {exc.reason}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"Gagal memanggil Edge Function {_ADMIN_USER_FUNCTION}: {exc}"
        ) from exc

    try:
        data = json.loads(raw) if raw else {}
    except Exception as exc:
        raise RuntimeError(
            f"Respons Edge Function {_ADMIN_USER_FUNCTION} bukan JSON yang valid "
            f"(HTTP {status_code})."
        ) from exc

    if not isinstance(data, dict):
        raise RuntimeError(
            f"Respons Edge Function {_ADMIN_USER_FUNCTION} tidak valid "
            f"(HTTP {status_code})."
        )
    if not bool(data.get("ok", False)):
        raise RuntimeError(
            str(data.get("error") or data.get("message") or
                f"Operasi manajemen user gagal (HTTP {status_code}).")
        )
    return data


def _cache_remote_user_data(payload: dict) -> None:
    """Cerminkan data user remote ke SQLite hanya sebagai cache/UI offline."""
    branches = list(payload.get("branches") or [])
    users = list(payload.get("users") or [])
    with _db_transaction(immediate=True) as (_, cursor):
        valid_branches = {
            _upper(item.get("kode_cabang"))
            for item in branches
            if _upper(item.get("kode_cabang"))
        }
        # Data user online adalah cache; jangan sentuh DEV_SYS/local sandbox.
        cursor.execute(
            "DELETE FROM user_cabang_access WHERE id_user IN (SELECT id_user FROM manajemen_user WHERE UPPER(kode_cabang) <> 'DEV_SYS')"
        )
        cursor.execute("DELETE FROM manajemen_user WHERE UPPER(kode_cabang) <> 'DEV_SYS'")

        for user in users:
            user_id = _text(user.get("id_user"))
            username = _upper(user.get("username"))
            home = _upper(user.get("kode_cabang"))
            if not user_id or not username or not home:
                continue
            if home not in valid_branches:
                continue
            role_remote = _upper(user.get("role") or "ADMIN") or "ADMIN"
            role_local = "SUPER_ADMIN" if role_remote == "SUPER" else role_remote
            status = _upper(user.get("status_user") or "AKTIF") or "AKTIF"
            cursor.execute(
                """
                INSERT INTO manajemen_user(
                    id_user, username, password, role, nama_lengkap,
                    kode_cabang, status_user
                ) VALUES (?, ?, '', ?, ?, ?, ?)
                """
                , (
                    user_id,
                    username,
                    role_local,
                    _text(user.get("nama_lengkap")) or username,
                    home,
                    status,
                ),
            )
            akses = {
                _upper(code)
                for code in (user.get("akses_cabang") or [])
                if _upper(code) and _upper(code) in valid_branches
            }
            akses.add(home)
            if bool(user.get("akses_otomatis")):
                akses = set(valid_branches)
            cursor.executemany(
                "INSERT OR IGNORE INTO user_cabang_access(id_user, kode_cabang) VALUES (?, ?)",
                [(user_id, code) for code in sorted(akses)],
            )


def _remote_user_list() -> dict:
    payload = _invoke_user_management("list")
    _cache_remote_user_data(payload)
    return {
        "branches": list(payload.get("branches") or []),
        "users": list(payload.get("users") or []),
    }


def ambil_user_pengelola_setting() -> str:
    """Ambil ID satu user aktif yang diberi izin edit Pengaturan dari Supabase."""
    _pastikan_super_admin()
    if not _online_user_management_active():
        raise RuntimeError(
            "Penetapan pengguna pengelola Pengaturan memerlukan sesi Supabase online."
        )
    response = supabase.rpc("kargo_get_settings_editor_user").execute()
    value = getattr(response, "data", None)
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("kargo_get_settings_editor_user", value.get("user_id"))
    return _text(value)


def simpan_user_pengelola_setting(id_user=None):
    """Tetapkan/cabut satu user aktif sebagai editor Pengaturan melalui Supabase RPC."""
    try:
        _pastikan_super_admin()
        if not _online_user_management_active():
            raise RuntimeError(
                "Penetapan pengguna pengelola Pengaturan hanya tersedia saat online."
            )
        target_id = _text(id_user) or None
        supabase.rpc(
            "kargo_set_settings_editor_user",
            {"p_user_id": target_id},
        ).execute()
        return True, (
            "Izin edit Pengaturan dicabut; hanya SUPER_ADMIN yang dapat mengedit."
            if not target_id
            else "Pengguna terpilih berhasil diberi izin edit Pengaturan."
        )
    except Exception as exc:
        logger.exception("[Setting] Gagal menetapkan pengguna pengelola Pengaturan")
        return False, str(exc)


def ambil_data_akses_cabang_user():
    """Ambil daftar akses user remote-first, tetapi langsung gunakan cache saat offline."""
    # Sesi offline hasil pemulihan cache masih dapat menyimpan auth_email, tetapi
    # tidak memiliki sesi/token Supabase aktif. Jangan panggil Edge Function pada
    # kondisi ini; baca cache SQLite langsung agar tidak menghasilkan warning palsu
    # "Sesi Supabase tidak aktif" setiap dialog manajemen user dibuka.
    if bool(CURRENT_SESSION.get("is_offline_session")):
        return _ambil_data_akses_cabang_user_local()

    if _online_user_management_active():
        try:
            return _remote_user_list()
        except Exception as exc:
            logger.warning("[User] Remote list gagal, memakai cache lokal: %s", exc)
    return _ambil_data_akses_cabang_user_local()


def simpan_akses_cabang_users(user_access_rows):
    """Simpan branch scope ke Supabase untuk akun online, lalu refresh cache lokal."""
    try:
        _pastikan_super_admin()
        rows = list(user_access_rows or [])
        if _online_user_management_active():
            result = _invoke_user_management(
                "access",
                {"rows": [
                    {
                        "id_user": _text(row.get("id_user")),
                        "kode_cabang": [
                            _upper(code)
                            for code in (row.get("kode_cabang") or [])
                            if _upper(code)
                        ],
                    }
                    for row in rows
                ]},
            )
            _cache_remote_user_data(result)
            return True, str(result.get("message") or "Akses cabang user berhasil disimpan di Supabase.")
        return _simpan_akses_cabang_users_local(rows)
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal menyimpan akses cabang")
        return False, str(exc)


def buat_user_baru(data_user):
    """Buat user online di Supabase/Auth + profile + branch access; developer tetap lokal."""
    try:
        _pastikan_super_admin()
        if _online_user_management_active():
            data = dict(data_user or {})
            username = _upper(data.get("username"))
            if "@" not in username:
                return False, "Username akun online harus berupa email Supabase (contoh: user@mkt.log)."
            result = _invoke_user_management(
                "create",
                {
                    "username": username,
                    "nama_lengkap": _text(data.get("nama_lengkap")),
                    "password": str(data.get("password") or ""),
                    "role": _upper(data.get("role") or "ADMIN"),
                    "kode_cabang": _upper(data.get("kode_cabang")),
                    "akses_cabang": [_upper(code) for code in (data.get("akses_cabang") or []) if _upper(code)],
                },
            )
            _cache_remote_user_data(result)
            return True, str(result.get("message") or f"User {username} berhasil dibuat di Supabase.")
        return _buat_user_baru_local(data_user)
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal membuat user")
        return False, str(exc)


def ubah_user(data_user):
    """Update profile/role/home/access di Supabase untuk akun online."""
    try:
        _pastikan_super_admin()
        data = dict(data_user or {})
        if _online_user_management_active():
            result = _invoke_user_management(
                "update",
                {
                    "id_user": _text(data.get("id_user")),
                    "nama_lengkap": _text(data.get("nama_lengkap")),
                    "role": _upper(data.get("role") or "ADMIN"),
                    "kode_cabang": _upper(data.get("kode_cabang")),
                    "akses_cabang": [_upper(code) for code in (data.get("akses_cabang") or []) if _upper(code)],
                },
            )
            _cache_remote_user_data(result)
            updated = next(
                (
                    item for item in result.get("users", [])
                    if _text(item.get("id_user")) == _text(data.get("id_user"))
                ),
                None,
            )
            if updated and _text(updated.get("id_user")) == _text(CURRENT_SESSION.get("id_user")):
                CURRENT_SESSION["nama_lengkap"] = _text(updated.get("nama_lengkap"))
                CURRENT_SESSION["home_kode_cabang"] = _upper(updated.get("kode_cabang"))
                CURRENT_SESSION["home_nama_cabang"] = _text(updated.get("nama_cabang"))
                CURRENT_SESSION["kode_cabang"] = _upper(updated.get("kode_cabang"))
                CURRENT_SESSION["role"] = "SUPER_ADMIN" if _upper(updated.get("role")) == "SUPER" else _upper(updated.get("role") or "ADMIN")
                refresh_session = globals().get("_refresh_current_session_access")
                if callable(refresh_session):
                    refresh_session()
            return True, str(result.get("message") or "User berhasil diperbarui di Supabase.")
        return _ubah_user_local(data_user)
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal mengubah user")
        return False, str(exc)


def _refresh_current_session_access() -> None:
    """Refresh helper lokal agar tidak menambah dependency import config secara global."""
    try:
        from config import refresh_akses_cabang_session
        refresh_akses_cabang_session()
    except Exception as exc:
        logger.warning("[User] Gagal refresh branch scope sesi aktif: %s", exc)


def _ambil_data_akses_cabang_user_local():
    """Data user dan branch scope untuk UI Manajemen Akses Cabang."""

    try:
        branches = _fetchall(
            """
            SELECT kode_cabang, nama_cabang
            FROM data_cabang
            WHERE UPPER(kode_cabang) <> 'DEV_SYS'
            ORDER BY nama_cabang COLLATE NOCASE, kode_cabang
            """
        )
        users = _fetchall(
            """
            SELECT
                u.id_user, u.username, u.role, u.nama_lengkap,
                u.kode_cabang, COALESCE(c.nama_cabang, u.kode_cabang),
                COALESCE(u.status_user, 'AKTIF'),
                GROUP_CONCAT(a.kode_cabang, ',')
            FROM manajemen_user AS u
            LEFT JOIN data_cabang AS c
                ON c.kode_cabang = u.kode_cabang
            LEFT JOIN user_cabang_access AS a
                ON a.id_user = u.id_user
            GROUP BY
                u.id_user, u.username, u.role, u.nama_lengkap,
                u.kode_cabang, c.nama_cabang, u.status_user
            ORDER BY u.username COLLATE NOCASE, u.id_user
            """
        )
    except sqlite3.Error as exc:
        logger.error("[Setting] Gagal mengambil akses cabang user: %s", exc)
        return {"branches": [], "users": []}

    branch_rows = [
        {
            "kode_cabang": _upper(kode),
            "nama_cabang": _text(nama) or _upper(kode),
        }
        for kode, nama in branches
        if _upper(kode)
    ]

    user_rows = []
    for (
        id_user, username, role, nama_lengkap,
        kode_cabang, nama_cabang, status_user, akses_csv,
    ) in users:
        akses = {
            _upper(kode)
            for kode in str(akses_csv or "").split(",")
            if _upper(kode)
        }
        home = _upper(kode_cabang)
        if home:
            akses.add(home)
        role_bersih = _upper(role or "ADMIN") or "ADMIN"
        akses_otomatis = (
            role_bersih in CENTRAL_BRANCH_ROLES
            or home == "PUSAT"
        )
        user_rows.append({
            "id_user": _text(id_user),
            "username": _upper(username),
            "role": role_bersih,
            "nama_lengkap": _text(nama_lengkap),
            "kode_cabang": home,
            "nama_cabang": _text(nama_cabang) or home,
            "status_user": _upper(status_user or "AKTIF") or "AKTIF",
            "akses_cabang": sorted(akses),
            "akses_otomatis": akses_otomatis,
        })

    return {"branches": branch_rows, "users": user_rows}


def _simpan_akses_cabang_users_local(user_access_rows):
    """
    Menyimpan branch scope user secara atomic.

    Home branch selalu dipertahankan. Role pusat dan user ber-home PUSAT
    selalu memperoleh seluruh cabang bisnis, sesuai policy login di config.py.
    """

    try:
        _pastikan_super_admin()
    except Exception as exc:
        return False, str(exc)

    rows = list(user_access_rows or [])
    try:
        with _db_transaction(immediate=True) as (_, cursor):
            valid_branches = {
                _upper(row[0])
                for row in cursor.execute(
                    "SELECT kode_cabang FROM data_cabang"
                ).fetchall()
                if _upper(row[0])
            }
            business_branches = {
                kode for kode in valid_branches
                if kode != "DEV_SYS"
            }

            for entry in rows:
                id_user = _text(entry.get("id_user"))
                if not id_user:
                    continue

                user_row = cursor.execute(
                    """
                    SELECT role, kode_cabang
                    FROM manajemen_user
                    WHERE id_user = ?
                    LIMIT 1
                    """,
                    (id_user,),
                ).fetchone()
                if user_row is None:
                    raise ValueError(
                        f"User dengan ID '{id_user}' tidak ditemukan."
                    )

                role = _upper(user_row[0] or "ADMIN") or "ADMIN"
                home = _upper(user_row[1])
                akses_otomatis = (
                    role in CENTRAL_BRANCH_ROLES
                    or home == "PUSAT"
                )

                if akses_otomatis:
                    desired = set(business_branches)
                    if home in valid_branches:
                        desired.add(home)
                else:
                    requested = {
                        _upper(kode)
                        for kode in entry.get("kode_cabang", [])
                        if _upper(kode)
                    }
                    unknown = requested - valid_branches
                    if unknown:
                        raise ValueError(
                            "Cabang tidak dikenal pada akses user "
                            f"{id_user}: {', '.join(sorted(unknown))}."
                        )
                    desired = requested & business_branches
                    if home in valid_branches:
                        desired.add(home)

                cursor.execute(
                    "DELETE FROM user_cabang_access WHERE id_user = ?",
                    (id_user,),
                )
                cursor.executemany(
                    """
                    INSERT INTO user_cabang_access (id_user, kode_cabang)
                    VALUES (?, ?)
                    """,
                    [(id_user, kode) for kode in sorted(desired)],
                )

        return True, "Akses cabang user berhasil disimpan."
    except Exception as exc:
        logger.exception("[Setting] Gagal menyimpan akses cabang user")
        return False, str(exc)


_VALID_USER_ROLES = {"SUPER_ADMIN", "OWNER", "ADMIN_PUSAT", "FINANCE", "ADMIN"}


def _pastikan_super_admin():
    role = _upper(CURRENT_SESSION.get("role"))
    if role != "SUPER_ADMIN":
        raise PermissionError("Hanya SUPER_ADMIN yang dapat mengelola akun user.")


def _ambil_cabang_bisnis_cursor(cursor):
    rows = cursor.execute(
        """
        SELECT kode_cabang
        FROM data_cabang
        WHERE UPPER(kode_cabang) <> 'DEV_SYS'
        """
    ).fetchall()
    return {_upper(row[0]) for row in rows if _upper(row[0])}


def _normalisasi_role_user(role):
    role_bersih = _upper(role or "ADMIN") or "ADMIN"
    if role_bersih not in _VALID_USER_ROLES:
        raise ValueError(f"Role user tidak valid: {role_bersih}.")
    return role_bersih


def _set_akses_user_cursor(cursor, id_user, role, home, requested=None):
    valid_branches = _ambil_cabang_bisnis_cursor(cursor)
    home = _upper(home)
    if home not in valid_branches:
        raise ValueError(f"Home branch '{home}' tidak ditemukan/valid.")

    otomatis = role in CENTRAL_BRANCH_ROLES or home == "PUSAT"
    if otomatis:
        desired = set(valid_branches)
    else:
        requested_set = {_upper(kode) for kode in (requested or []) if _upper(kode)}
        unknown = requested_set - valid_branches
        if unknown:
            raise ValueError(
                "Cabang akses tidak dikenal: " + ", ".join(sorted(unknown))
            )
        desired = requested_set
        desired.add(home)

    cursor.execute("DELETE FROM user_cabang_access WHERE id_user = ?", (id_user,))
    cursor.executemany(
        """
        INSERT INTO user_cabang_access (id_user, kode_cabang)
        VALUES (?, ?)
        """,
        [(id_user, kode) for kode in sorted(desired)],
    )


def _buat_user_baru_local(data_user):
    """Membuat akun + branch access dalam satu transaksi. Khusus SUPER_ADMIN."""
    try:
        _pastikan_super_admin()
        data = dict(data_user or {})
        username = _upper(data.get("username"))
        nama = _text(data.get("nama_lengkap"))
        password = str(data.get("password") or "")
        role = _normalisasi_role_user(data.get("role"))
        home = _upper(data.get("kode_cabang"))
        akses = list(data.get("akses_cabang") or [])

        if not username:
            raise ValueError("Username wajib diisi.")
        if not re.fullmatch(r"[A-Z0-9._-]{3,32}", username):
            raise ValueError(
                "Username minimal 3 karakter dan hanya boleh berisi huruf, angka, titik, garis bawah, atau strip."
            )
        if not nama:
            raise ValueError("Nama lengkap wajib diisi.")
        if not password:
            raise ValueError("Password wajib diisi.")

        id_user = f"USR-{uuid.uuid4().hex[:12].upper()}"
        with _db_transaction(immediate=True) as (_, cursor):
            if cursor.execute(
                "SELECT 1 FROM manajemen_user WHERE UPPER(username) = ? LIMIT 1",
                (username,),
            ).fetchone():
                raise ValueError(f"Username '{username}' sudah digunakan.")
            if home not in _ambil_cabang_bisnis_cursor(cursor):
                raise ValueError(f"Home branch '{home}' tidak valid.")

            cursor.execute(
                """
                INSERT INTO manajemen_user (
                    id_user, username, password, role, nama_lengkap,
                    kode_cabang, status_user
                ) VALUES (?, ?, ?, ?, ?, ?, 'AKTIF')
                """,
                (id_user, username, hash_password_lokal(password), role, nama, home),
            )
            _set_akses_user_cursor(cursor, id_user, role, home, akses)
        return True, f"User {username} berhasil dibuat."
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal membuat user")
        return False, str(exc)


def _ubah_user_local(data_user):
    """Mengubah profil/role/home branch tanpa mengubah username/password."""
    try:
        _pastikan_super_admin()
        data = dict(data_user or {})
        id_user = _text(data.get("id_user"))
        nama = _text(data.get("nama_lengkap"))
        role_baru = _normalisasi_role_user(data.get("role"))
        home_baru = _upper(data.get("kode_cabang"))
        akses = list(data.get("akses_cabang") or [])
        if not id_user:
            raise ValueError("ID user tidak valid.")
        if not nama:
            raise ValueError("Nama lengkap wajib diisi.")

        with _db_transaction(immediate=True) as (_, cursor):
            existing = cursor.execute(
                """
                SELECT username, role, kode_cabang, COALESCE(status_user, 'AKTIF')
                FROM manajemen_user
                WHERE id_user = ?
                LIMIT 1
                """,
                (id_user,),
            ).fetchone()
            if existing is None:
                raise ValueError("User tidak ditemukan.")
            if home_baru not in _ambil_cabang_bisnis_cursor(cursor):
                raise ValueError(f"Home branch '{home_baru}' tidak valid.")

            current_id = _text(CURRENT_SESSION.get("id_user"))
            if id_user == current_id and role_baru != "SUPER_ADMIN":
                raise ValueError(
                    "SUPER_ADMIN yang sedang login tidak dapat menurunkan role dirinya sendiri."
                )

            cursor.execute(
                """
                UPDATE manajemen_user
                SET nama_lengkap = ?, role = ?, kode_cabang = ?
                WHERE id_user = ?
                """,
                (nama, role_baru, home_baru, id_user),
            )
            _set_akses_user_cursor(cursor, id_user, role_baru, home_baru, akses)
        return True, f"User {_upper(existing[0])} berhasil diperbarui."
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal mengubah user")
        return False, str(exc)


def _supabase_access_token() -> str:
    """Ambil access token session Supabase saat ini dari client session."""
    try:
        session_result = supabase.auth.get_session()
    except Exception:
        return ""
    session_obj = getattr(session_result, "session", None) or session_result
    return str(getattr(session_obj, "access_token", "") or "").strip()


def _resolve_supabase_target_user_id(local_id_user: str) -> tuple[str, str]:
    """Resolve ID user lokal ke UUID Auth Supabase + username.

    Local SQLite dapat memakai id seperti ``USR-...`` untuk akun yang dibuat
    dari menu aplikasi, sementara Supabase Auth memakai UUID. Untuk akun online,
    cari username lokal lalu cocokkan ke public.user_profiles.id.
    """
    local_id = _text(local_id_user)
    if not local_id:
        return "", ""

    # UUID Supabase dapat dipakai langsung.
    try:
        uuid.UUID(local_id)
        row = _fetchone(
            "SELECT username FROM manajemen_user WHERE id_user = ? LIMIT 1",
            (local_id,),
        )
        return local_id, _upper(row[0]) if row else ""
    except (ValueError, AttributeError, TypeError):
        pass

    local_row = _fetchone(
        "SELECT username FROM manajemen_user WHERE id_user = ? LIMIT 1",
        (local_id,),
    )
    username = _upper(local_row[0]) if local_row else ""
    if not username:
        return "", ""

    try:
        response = (
            supabase
            .table("user_profiles")
            .select("id, username")
            .eq("username", username)
            .limit(1)
            .execute()
        )
        profile = (response.data or [None])[0]
        if isinstance(profile, dict):
            return _text(profile.get("id")), _upper(profile.get("username") or username)
    except Exception as exc:
        logger.warning("[User] Gagal resolve user Supabase %s: %s", username, exc)
    return "", username


def _reset_password_supabase(id_user: str, password_baru: str) -> tuple[bool, str]:
    """Reset password user online melalui Edge Function.

    Service-role key tetap hanya berada di Edge Function; desktop app hanya
    mengirim access token user yang sedang login (SUPER) dan target Auth UUID.
    """
    token = _supabase_access_token()
    if not token:
        return False, "Session Supabase tidak aktif. Silakan login ulang."

    target_user_id, username = _resolve_supabase_target_user_id(id_user)
    if not target_user_id:
        return False, (
            f"User {username or id_user} belum memiliki ID Auth Supabase yang valid. "
            "Pastikan user tersebut sudah dibuat di Supabase Authentication dan "
            "sudah terpetakan di public.user_profiles."
        )

    endpoint = f"{str(SUPABASE_URL or '').rstrip('/')}/functions/v1/admin-reset-password"
    if not endpoint.startswith("http"):
        return False, "SUPABASE_URL belum dikonfigurasi."

    body = json.dumps({
        "target_user_id": target_user_id,
        "new_password": str(password_baru),
    }).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "apikey": str(SUPABASE_PUBLISHABLE_KEY or ""),
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            message = str(data.get("error") or data.get("message") or raw).strip()
        except Exception:
            message = raw.strip() or f"HTTP {exc.code}"
        return False, message
    except urllib.error.URLError as exc:
        return False, f"Tidak dapat menghubungi Supabase: {exc.reason}"
    except Exception as exc:
        return False, f"Reset password gagal: {exc}"

    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    if isinstance(data, dict) and data.get("error"):
        return False, str(data["error"])
    return True, str(data.get("message") or "Password user berhasil diubah di Supabase.")


def reset_password_user(id_user, password_baru):
    """Reset password user: offline developer ke SQLite, online ke Supabase Auth."""
    try:
        _pastikan_super_admin()
        user_id = _text(id_user)
        password = str(password_baru or "")
        if not user_id:
            raise ValueError("ID user tidak valid.")
        if not password:
            raise ValueError("Password baru wajib diisi.")

        # Akun developer tetap memakai database sandbox offline.
        if bool(CURRENT_SESSION.get("is_developer")):
            with _db_transaction(immediate=True) as (_, cursor):
                row = cursor.execute(
                    "SELECT username FROM manajemen_user WHERE id_user = ? LIMIT 1",
                    (user_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("User tidak ditemukan.")
                cursor.execute(
                    "UPDATE manajemen_user SET password = ? WHERE id_user = ?",
                    (hash_password_lokal(password), user_id),
                )
            return True, f"Password user {_upper(row[0])} berhasil direset di database offline."

        # Online: sumber password adalah Supabase Auth.
        return _reset_password_supabase(user_id, password)
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal reset password")
        return False, str(exc)


def set_status_user(id_user, aktif):
    """Aktif/nonaktif user; online melalui Supabase, developer melalui SQLite."""
    try:
        _pastikan_super_admin()
        user_id = _text(id_user)
        status_baru = "AKTIF" if bool(aktif) else "NONAKTIF"
        if not user_id:
            return False, "ID user tidak valid."
        if user_id == _text(CURRENT_SESSION.get("id_user")) and status_baru != "AKTIF":
            return False, "Akun SUPER_ADMIN yang sedang login tidak dapat dinonaktifkan."

        if _online_user_management_active():
            result = _invoke_user_management(
                "status",
                {"id_user": user_id, "status_user": status_baru},
            )
            _cache_remote_user_data(result)
            return True, str(result.get("message") or f"User sekarang {status_baru}.")
        return _set_status_user_local(user_id, aktif)
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal mengubah status user")
        return False, str(exc)


def _set_status_user_local(id_user, aktif):
    """Aktif/nonaktifkan akun tanpa menghapus row user dan histori terkait."""
    try:
        _pastikan_super_admin()
        user_id = _text(id_user)
        status_baru = "AKTIF" if bool(aktif) else "NONAKTIF"
        if not user_id:
            raise ValueError("ID user tidak valid.")
        if user_id == _text(CURRENT_SESSION.get("id_user")) and status_baru != "AKTIF":
            raise ValueError("Akun SUPER_ADMIN yang sedang login tidak dapat dinonaktifkan.")

        with _db_transaction(immediate=True) as (_, cursor):
            row = cursor.execute(
                """
                SELECT username, role, COALESCE(status_user, 'AKTIF')
                FROM manajemen_user
                WHERE id_user = ?
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            if row is None:
                raise ValueError("User tidak ditemukan.")

            role = _upper(row[1])
            if status_baru == "NONAKTIF" and role == "SUPER_ADMIN":
                count_other = cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM manajemen_user
                    WHERE id_user <> ?
                      AND UPPER(role) = 'SUPER_ADMIN'
                      AND UPPER(COALESCE(status_user, 'AKTIF')) = 'AKTIF'
                    """,
                    (user_id,),
                ).fetchone()[0]
                if int(count_other or 0) <= 0 and not bool(CURRENT_SESSION.get("is_developer")):
                    raise ValueError("Minimal satu SUPER_ADMIN database harus tetap aktif.")

            cursor.execute(
                "UPDATE manajemen_user SET status_user = ? WHERE id_user = ?",
                (status_baru, user_id),
            )
        return True, f"User {_upper(row[0])} sekarang {status_baru}."
    except PermissionError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("[User] Gagal mengubah status user")
        return False, str(exc)


def _normalisasi_data_cabang(branch):
    kode = str(branch.get("kode_cabang", "")).strip().upper()
    nama = str(branch.get("nama_cabang", "")).strip().upper()
    prefix = str(branch.get("resi_prefix", "")).strip().upper()
    start_seq = str(branch.get("start_seq_json", '{"DEFAULT": 0}')).strip()
    aturan = str(branch.get("aturan_prefix", '{"DEFAULT": "INV"}')).strip()
    if not kode or not nama or not prefix:
        raise ValueError("Kode, nama, dan prefix cabang wajib diisi.")
    json.loads(start_seq)
    aturan_dict = json.loads(aturan)
    return kode, nama, prefix, start_seq, aturan, aturan_dict

def _upsert_data_cabang(cursor, data_cabang):
    kode, nama, prefix, start_seq, aturan, _aturan_dict = data_cabang
    cursor.execute(
        """
        INSERT INTO data_cabang (
            kode_cabang, nama_cabang, resi_prefix, start_seq_json, aturan_prefix
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(kode_cabang) DO UPDATE SET
            nama_cabang = excluded.nama_cabang,
            resi_prefix = excluded.resi_prefix,
            start_seq_json = excluded.start_seq_json,
            aturan_prefix = excluded.aturan_prefix
        """,
        (kode, nama, prefix, start_seq, aturan),
    )

def simpan_semua_pengaturan_dan_cabang(settings_to_save, branches_to_save):
    """Menyimpan pengaturan dan cabang secara atomic tanpa REPLACE parent row."""

    try:
        if not boleh_edit_pengaturan_session():
            raise PermissionError(
                "Akun ini tidak memiliki izin untuk mengubah Pengaturan Sistem."
            )
        with _db_transaction(immediate=True) as (_, cursor):
            for kunci, nilai in settings_to_save:
                cursor.execute(
                    """
                    INSERT INTO pengaturan_sistem (kunci, nilai) VALUES (?, ?)
                    ON CONFLICT(kunci) DO UPDATE SET nilai = excluded.nilai
                    """,
                    (str(kunci), str(nilai)),
                )

            seen_codes = set()
            cabang_aktif = _upper(CURRENT_SESSION.get("kode_cabang", ""))
            for branch in branches_to_save:
                data_cabang = _normalisasi_data_cabang(branch)
                kode, nama, prefix, _start_seq, _aturan, aturan_dict = data_cabang
                if kode in seen_codes:
                    raise ValueError(
                        f"Kode cabang {kode} digunakan lebih dari sekali."
                    )
                seen_codes.add(kode)
                _upsert_data_cabang(cursor, data_cabang)
                if kode == cabang_aktif:
                    CURRENT_SESSION.update({
                        "nama_cabang": nama,
                        "resi_prefix": prefix,
                        "aturan_prefix": aturan_dict,
                    })
        return True, "Sukses"
    except Exception as exc:
        logger.exception("[Setting] Gagal menyimpan pengaturan/cabang")
        return False, str(exc)
# ==============================================================================
# PERFORMANCE MONITORING & CACHE HELPERS
# Internal optimization helpers. Public behavior preserved.
# ==============================================================================

_PERFORMANCE_REPORT = False
_PERFORMANCE_LOGGER = logging.getLogger("kargo.performance")
_PERFORMANCE_LOGGER.propagate = False

_PERFORMANCE_CACHE = {
    "invoice_status": {},
    "autocomplete": {},
}


def set_performance_report(enabled=True):
    """Aktifkan log pengukuran performa tanpa mengubah perilaku aplikasi."""
    global _PERFORMANCE_REPORT
    _PERFORMANCE_REPORT = bool(enabled)
    if not _PERFORMANCE_REPORT:
        return

    # Satu handler khusus mencegah log database lain ikut menjadi ramai.
    if not any(getattr(handler, "_kargo_performance_handler", False)
               for handler in _PERFORMANCE_LOGGER.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._kargo_performance_handler = True
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [PERF] %(message)s", "%H:%M:%S"
        ))
        _PERFORMANCE_LOGGER.addHandler(handler)
    _PERFORMANCE_LOGGER.setLevel(logging.INFO)


def log_performance_duration(label, elapsed, threshold=0.05):
    """Tulis durasi jika profiling aktif dan ambang batas terlampaui."""
    if _PERFORMANCE_REPORT and elapsed >= threshold:
        _PERFORMANCE_LOGGER.info("%s | %.4f s", label, elapsed)


def profile_performance(label, threshold=0.05):
    """Decorator pengukuran untuk operasi UI/database sinkron.

    Saat KARGO_PERF_LOG tidak diaktifkan, fungsi berjalan normal tanpa timer.
    Label dapat berupa teks atau callable yang menerima argumen fungsi.
    """
    def decorator(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            if not _PERFORMANCE_REPORT:
                return func(*args, **kwargs)

            started = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                if callable(label):
                    try:
                        label_text = str(label(*args, **kwargs))
                    except Exception:
                        label_text = func.__qualname__
                else:
                    label_text = str(label or func.__qualname__)
                log_performance_duration(label_text, elapsed, threshold)
        return wrapped
    return decorator


@contextmanager
def performance_timer(label, threshold=0.5):
    """Ukur satu blok proses dan catat hanya saat profiling diaktifkan."""
    if not _PERFORMANCE_REPORT:
        yield
        return

    start = time.perf_counter()
    try:
        yield
    finally:
        log_performance_duration(label, time.perf_counter() - start, threshold)


def clear_performance_cache():
    """Membersihkan seluruh cache runtime tanpa mengubah data database."""
    for cache in _PERFORMANCE_CACHE.values():
        cache.clear()
    clear_autocomplete_cache()


def clear_invoice_cache():
    """Membersihkan cache status invoice."""
    _PERFORMANCE_CACHE["invoice_status"].clear()


def get_performance_cache():
    """Expose cache read-only untuk modul internal."""
    return _PERFORMANCE_CACHE


def get_cached_invoice_status(key):
    """Internal getter status invoice."""
    return _PERFORMANCE_CACHE["invoice_status"].get(str(key))


def set_cached_invoice_status(key, value):
    """Internal setter status invoice."""
    _PERFORMANCE_CACHE["invoice_status"][str(key)] = value


def get_cached_autocomplete(key):
    """Internal getter autocomplete."""
    return _PERFORMANCE_CACHE["autocomplete"].get(str(key))


def set_cached_autocomplete(key, value):
    """Internal setter autocomplete."""
    _PERFORMANCE_CACHE["autocomplete"][str(key)] = value