# services/sync_service.py
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from config import CURRENT_SESSION
from audit_context import install_sqlite_audit_functions, set_sqlite_audit_sync
from supabase_client import supabase

logger = logging.getLogger(__name__)

BATCH_SIZE = 50
TABLES = {"data_resi", "data_resi_detail", "cabang_wilayah", "numbering_settings", "numbering_counters", "master_penerima", "master_pengirim", "truk", "kapal", "buku_gudang", "manifest", "invoice_workbook", "invoice_header", "invoice_detail", "invoice_payment", "invoice_resi"}
MASTER_TABLES = {"cabang_wilayah", "numbering_settings", "numbering_counters", "master_penerima", "master_pengirim", "truk", "kapal", "buku_gudang", "manifest"}


class SyncConflictError(RuntimeError):
    """Push ditolak karena server sudah menerima perubahan yang lebih baru."""


class SyncOfflineError(RuntimeError):
    """Sinkronisasi tidak dapat dilakukan karena koneksi jaringan tidak tersedia."""


class SyncCancelledError(RuntimeError):
    """Siklus sinkronisasi dihentikan secara kooperatif saat aplikasi ditutup."""


def _check_sync_cancelled(cancel_event=None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SyncCancelledError("Sinkronisasi dihentikan karena aplikasi sedang ditutup.")


# Kolom yang benar-benar boleh keluar dari SQLite menuju Supabase.
# Jangan memakai TABLES sebagai penentu bentuk payload: kehadiran tabel di
# aplikasi bukan berarti setiap kolom tabel tersebut berlaku untuk payload lain.
SYNC_COLUMNS = {
    "data_resi": {
        "no_resi", "kode_cabang", "tanggal_masuk", "tanggal_keluar",
        "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
        "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
        "nama_barang", "koli", "berat", "cbm",
        "ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir",
        "jenis_pajak", "total_ongkir", "pembayaran", "tanggal_pembayaran_resi", "status_resi",
        "foto_bukti", "truk", "ket_buku_gudang", "no_manifest",
        "ket_manifest", "rincian_json", "revision",
        "created_at", "updated_at", "sync_id", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "data_resi_detail": {
        "no_resi", "urutan", "nama_barang", "koli", "berat", "cbm",
        "created_at", "updated_at", "sync_id", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },

    "cabang_wilayah": {
        "kode_cabang", "kode_wilayah", "prefix_resi", "aktif",
        "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "numbering_settings": {
        "kode_cabang", "document_type", "format_template",
        "starting_count", "current_count", "padding", "reset_rule",
        "aktif", "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "numbering_counters": {
        "kode_cabang", "document_type", "series_code",
        "starting_count", "current_count", "padding", "aktif",
        "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "master_penerima": {
        "id_penerima", "kode_cabang", "nama", "no_hp", "alamat", "kota", "provinsi",
        "total_transaksi", "pembayaran", "status_tagihan", "sync_id", "created_at",
        "updated_at", "deleted_at", "created_by_user_id", "created_by_username",
        "created_by_name", "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "master_pengirim": {
        "id_pengirim", "kode_cabang", "nama", "no_hp", "alamat", "kota", "sync_id",
        "created_at", "updated_at", "deleted_at", "created_by_user_id",
        "created_by_username", "created_by_name", "updated_by_user_id",
        "updated_by_username", "updated_by_name",
    },
    "truk": {
        "kode_cabang", "jenis_truk", "no_polisi", "nama_sopir", "hp_sopir", "ket_truk",
        "foto_truk", "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "kapal": {
        "nama_kapal", "tujuan", "ket_kapal", "foto_kapal", "sync_id", "created_at",
        "updated_at", "deleted_at", "created_by_user_id", "created_by_username",
        "created_by_name", "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "buku_gudang": {
        "id_gudang", "kode_cabang", "tanggal", "no_resi", "jenis", "status_resi",
        "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "manifest": {
        "id_manifest", "kode_cabang", "tanggal", "no_polisi", "nama_sopir",
        "nama_kapal", "note_manifest", "status_manifest", "sync_id",
        "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "invoice_workbook": {
        "workbook_id", "no_workbook", "client", "tanggal", "snapshot_json",
        "sheet_order_json", "metadata_json", "created_at", "updated_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "invoice_header": {
        "no_invoice", "tanggal", "client", "tipe_invoice", "jenis_pajak",
        "subtotal", "total_akhir", "status", "created_at", "metadata_json",
        "template_version", "updated_at", "workbook_id", "sheet_id",
        "sheet_name", "sheet_order", "created_by_user_id",
        "created_by_username", "created_by_name", "updated_by_user_id",
        "updated_by_username", "updated_by_name",
    },
    "invoice_detail": {
        "no_invoice", "nomor_urut", "data_kolom", "nominal_subtotal",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
    "invoice_payment": {
        "payment_id", "no_invoice", "tanggal", "nominal", "metode",
        "referensi", "catatan", "created_at", "created_by_user_id",
        "created_by_username", "created_by_name",
    },
    "invoice_resi": {
        "no_invoice", "no_resi", "kode_cabang", "created_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    },
}

SYNC_REQUIRED = {
    "data_resi": {"no_resi", "kode_cabang", "sync_id"},
    "data_resi_detail": {"no_resi", "sync_id"},
    "cabang_wilayah": {"kode_cabang", "kode_wilayah", "sync_id"},
    "numbering_settings": {"kode_cabang", "document_type", "sync_id"},
    "numbering_counters": {"kode_cabang", "document_type", "series_code", "sync_id"},
    "master_penerima": {"id_penerima", "kode_cabang", "sync_id"},
    "master_pengirim": {"id_pengirim", "kode_cabang", "sync_id"},
    "truk": {"kode_cabang", "no_polisi", "sync_id"},
    "kapal": {"nama_kapal", "sync_id"},
    "buku_gudang": {"id_gudang", "kode_cabang", "sync_id"},
    "manifest": {"id_manifest", "kode_cabang", "sync_id"},
    "invoice_workbook": {"workbook_id", "no_workbook"},
    "invoice_header": {"no_invoice"},
    "invoice_detail": {"no_invoice", "nomor_urut"},
    "invoice_payment": {"payment_id", "no_invoice"},
    "invoice_resi": {"no_invoice", "no_resi"},
}


MAHKOTA_FIXED_CABANG_WILAYAH = {
    ("SBY", "KALTIM"): "KT",
    ("SBY", "KALSEL"): "KS",
    ("SBY", "LAINNYA"): "IND",
    ("JKT", "KALTIM"): "J-KT",
    ("JKT", "KALSEL"): "J-KS",
    ("JKT", "LAINNYA"): "J-IND",
}

MAHKOTA_FIXED_BRANCH_RULES = {
    "SBY": {
        "KALIMANTAN TIMUR": "KT",
        "KALIMANTAN SELATAN": "KS",
        "DEFAULT": "IND",
    },
    "JKT": {
        "KALIMANTAN TIMUR": "J-KT",
        "KALIMANTAN SELATAN": "J-KS",
        "DEFAULT": "J-IND",
    },
}




def _db_path() -> str:
    return str(CURRENT_SESSION.get("db_name") or "database_cargo.db")


def _connect():
    conn = sqlite3.connect(_db_path(), timeout=20.0)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    install_sqlite_audit_functions(conn)

    # Safety net terawal: SEMUA jalur sync memakai _connect(), sehingga
    # schema Buku Gudang harus dipastikan siap sebelum caller menjalankan
    # query apa pun yang menyebut sync_id/deleted_at. Fungsi ini didefinisikan
    # di bawah tetapi sudah tersedia ketika module selesai di-import.
    try:
        _ensure_buku_gudang_local_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_state(conn, key: str, default: str = "") -> str:
    row = conn.execute(
        "SELECT nilai FROM sync_state WHERE kunci = ? LIMIT 1", (key,)
    ).fetchone()
    return str(row[0]) if row and row[0] is not None else default


def _set_state(conn, key: str, value: Any) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO sync_state(kunci, nilai) VALUES (?, ?)",
        (key, str(value)),
    )


def _set_suppress(conn, enabled: bool) -> None:
    conn.execute(
        "UPDATE sync_control SET suppress_outbox = ? WHERE id = 1",
        (1 if enabled else 0,),
    )
    set_sqlite_audit_sync(conn, enabled)


def _is_local_only_session() -> bool:
    """DEV_SUPER benar-benar lokal: semua jalur sync harus berhenti sebelum akses Supabase."""
    role = str(CURRENT_SESSION.get("role") or "").strip().upper()
    return bool(
        CURRENT_SESSION.get("is_developer")
        or CURRENT_SESSION.get("is_dev_super")
        or CURRENT_SESSION.get("dev_super")
        or role in {"DEV_SUPER", "DEV SUPER"}
    )


def _session_ready() -> bool:
    """True hanya bila sesi Supabase benar-benar aktif dan bukan DEV_SUPER lokal."""
    if _is_local_only_session():
        return False
    if not str(CURRENT_SESSION.get("auth_email") or "").strip():
        return False
    try:
        return supabase.auth.get_session() is not None
    except Exception:
        return False


def _ensure_online_session(cancel_event=None) -> bool:
    """Pulihkan sesi Supabase secara silent setelah aplikasi masuk mode offline.

    Offline-first tetap dipertahankan: user tidak dikeluarkan dari aplikasi dan
    data lokal tetap dapat dipakai. Saat koneksi tersedia lagi, kredensial
    last-session yang sudah terenkripsi dibaca dari session_store lalu dipakai
    untuk autentikasi ulang ke Supabase. Password tidak ditulis ulang ke file
    database atau log.
    """
    _check_sync_cancelled(cancel_event)
    if _is_local_only_session():
        return False

    if _session_ready():
        return True

    try:
        from session_store import load_last_login
        from config import verifikasi_login_sistem

        saved = load_last_login()
        if not isinstance(saved, dict):
            return False

        identifier = str(saved.get("identifier") or "").strip()
        password = str(saved.get("password") or "")
        if not identifier or not password:
            return False

        hasil = verifikasi_login_sistem(
            identifier,
            password,
            preserve_session_on_network_failure=True,
            allow_offline_fallback=False,
            cancel_event=cancel_event,
        )
        _check_sync_cancelled(cancel_event)
        if not isinstance(hasil, (tuple, list)) or len(hasil) < 1 or not bool(hasil[0]):
            return False

        # verifikasi_login_sistem juga dapat berhasil melalui cache offline.
        # Keberhasilan cache lokal bukan bukti bahwa token Supabase aktif;
        # jangan mengubah sesi offline menjadi seolah-olah sesi online.
        if bool(CURRENT_SESSION.get("is_offline_session")):
            return False

        ready = _session_ready()
        if ready:
            CURRENT_SESSION["is_offline_session"] = False
            print(
                "[SESSION] Koneksi Supabase pulih — sesi online berhasil dipulihkan.",
                flush=True,
            )
        return ready
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise SyncCancelledError("Pemulihan session dibatalkan saat shutdown.") from exc
        # Gangguan jaringan saat reconnect bukan error fatal. Worker berikutnya
        # akan mencoba lagi tanpa logout dan tanpa menghapus last-session.
        logger.debug("[SESSION] Reconnect Supabase tertunda: %s", exc)
        return False


def _to_int(value: Any, default: int = 0) -> int:
    """Normalisasi angka ke integer PostgreSQL; string kosong menjadi default."""
    if value is None:
        return int(default)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return int(default)
    try:
        return int(float(text))
    except (TypeError, ValueError):
        raise ValueError(f"Nilai integer tidak valid untuk sync: {value!r}")


def _to_float(value: Any, default: float = 0.0) -> float:
    """Normalisasi angka ke float; string kosong menjadi default."""
    if value is None:
        return float(default)
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return float(default)
    try:
        return float(text.replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"Nilai float tidak valid untuk sync: {value!r}")


def _to_date_or_none(value: Any):
    """Tanggal kosong dikirim sebagai NULL, bukan string kosong."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json_payload(table_name: str, value: Any) -> Dict[str, Any]:
    """Normalisasi payload secara eksplisit berdasarkan tabel tujuan.

    Payload SQLite boleh mempunyai metadata lokal, tetapi hanya kolom yang
    terdaftar untuk tabel Supabase yang boleh dikirim. Ini mencegah kolom lokal
    seperti ``aktif`` bocor ke ``data_resi`` hanya karena tabel master lain
    terdaftar di ``TABLES``.
    """
    table = str(table_name or "").strip()
    if table not in SYNC_COLUMNS:
        raise ValueError(f"Tabel sync tidak didukung: {table!r}")
    if not isinstance(value, dict):
        raise ValueError("Payload sync tidak berbentuk object JSON.")

    allowed = SYNC_COLUMNS[table]
    unknown = sorted(set(value) - allowed)
    if unknown:
        # Sengaja debug-level: kolom lokal memang boleh ada di payload outbox,
        # tetapi tidak boleh dikirim ke server. Tidak perlu membanjiri console.
        logger.debug(
            "[SYNC] %s: kolom lokal diabaikan saat push: %s",
            table,
            ", ".join(unknown),
        )

    payload = {key: value[key] for key in allowed if key in value}

    # SQLite CURRENT_TIMESTAMP menyimpan waktu UTC tanpa offset. Jangan kirim
    # string naif ke kolom timestamptz Supabase karena PostgreSQL dapat
    # menafsirkannya memakai timezone sesi (mis. Asia/Jakarta). Serialisasikan
    # semua timestamp sinkronisasi sebagai UTC eksplisit agar instant-nya tetap.
    for timestamp_key in ("created_at", "updated_at", "deleted_at"):
        raw_timestamp = payload.get(timestamp_key)
        if raw_timestamp in (None, ""):
            continue
        parsed_timestamp = _parse_dt(raw_timestamp)
        if parsed_timestamp is not None:
            payload[timestamp_key] = (
                parsed_timestamp.astimezone(timezone.utc)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )

    required = SYNC_REQUIRED.get(table, set())
    missing = sorted(key for key in required if not str(payload.get(key) or "").strip())
    if missing:
        raise ValueError(
            f"Payload {table} tidak lengkap; field wajib kosong: {', '.join(missing)}"
        )

    if table == "data_resi":
        for key in (
            "ongkir_per_kg",
            "ongkir_per_cbm",
            "subtotal_ongkir",
            "total_ongkir",
            "revision",
        ):
            if key in payload:
                payload[key] = _to_int(payload.get(key), 0)

        for key in ("berat", "cbm"):
            if key in payload:
                payload[key] = _to_float(payload.get(key), 0.0)

        for key in ("tanggal_masuk", "tanggal_keluar", "tanggal_pembayaran_resi"):
            if key in payload:
                payload[key] = _to_date_or_none(payload.get(key))

    elif table == "data_resi_detail":
        if "urutan" in payload:
            payload["urutan"] = _to_int(payload.get("urutan"), 1)
        for key in ("berat", "cbm"):
            if key in payload:
                payload[key] = _to_float(payload.get(key), 0.0)

    elif table == "cabang_wilayah":
        payload["aktif"] = 1 if payload.get("aktif", True) else 0

    elif table == "numbering_settings":
        for key in ("starting_count", "current_count", "padding"):
            if key in payload:
                payload[key] = _to_int(payload.get(key), 0)
        payload["aktif"] = 1 if payload.get("aktif", True) else 0

    elif table == "numbering_counters":
        for key in ("starting_count", "current_count", "padding"):
            if key in payload:
                payload[key] = _to_int(payload.get(key), 0)
        payload["aktif"] = 1 if payload.get("aktif", True) else 0

    elif table == "invoice_header":
        for key in ("subtotal", "total_akhir", "template_version", "sheet_order"):
            if key in payload:
                payload[key] = _to_int(payload.get(key), 0)

    elif table == "invoice_detail":
        payload["nomor_urut"] = _to_int(payload.get("nomor_urut"), 1)
        payload["nominal_subtotal"] = _to_int(payload.get("nominal_subtotal"), 0)

    elif table == "invoice_payment":
        payload["nominal"] = _to_int(payload.get("nominal"), 0)

    if isinstance(payload.get("rincian_json"), str):
        raw = payload.get("rincian_json") or "[]"
        try:
            payload["rincian_json"] = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            payload["rincian_json"] = []

    return payload


def _server_resi_row(sync_id: str) -> Optional[Dict[str, Any]]:
    if not sync_id:
        return None
    response = (
        supabase
        .table("data_resi")
        .select("*")
        .eq("sync_id", sync_id)
        .limit(1)
        .execute()
    )
    rows = response.data or []
    return rows[0] if rows else None


def _local_resi_tax_suffix() -> str:
    """Baca suffix pajak aktif dari setting lokal; fallback kompatibel ke -P."""
    conn = None
    try:
        conn = _connect()
        row = conn.execute(
            "SELECT nilai FROM pengaturan_sistem WHERE kunci=? LIMIT 1",
            ("kode_akhiran_pajak",),
        ).fetchone()
        suffix = str(row[0] or "").strip().upper() if row else ""
        return suffix or "-P"
    except sqlite3.Error:
        return "-P"
    finally:
        if conn is not None:
            conn.close()


def _resi_tax_base(no_resi: Any, suffix: Optional[str] = None) -> str:
    nomor = str(no_resi or "").strip().upper()
    suffix = str(suffix or _local_resi_tax_suffix() or "-P").strip().upper()
    if suffix and nomor.endswith(suffix):
        return nomor[:-len(suffix)].rstrip()
    return nomor


def _server_active_resi_variants(no_resi: str, kode_cabang: str) -> list[Dict[str, Any]]:
    """Ambil kedua varian aktif dari satu identitas Resi, tanpa mengubah server."""
    nomor = str(no_resi or "").strip().upper()
    cabang = str(kode_cabang or "").strip().upper()
    suffix = _local_resi_tax_suffix()
    base = _resi_tax_base(nomor, suffix)
    if not base or not cabang:
        return []
    variants = sorted({base, f"{base}{suffix}"})
    response = (
        supabase
        .table("data_resi")
        .select("no_resi,kode_cabang,sync_id,deleted_at,revision,updated_at")
        .eq("kode_cabang", cabang)
        .in_("no_resi", variants)
        .limit(10)
        .execute()
    )
    rows = response.data or []
    return [
        row for row in rows
        if not row.get("deleted_at")
        and str(row.get("kode_cabang") or "").strip().upper() == cabang
        and _resi_tax_base(row.get("no_resi"), suffix) == base
    ]


def _validate_resi_variant_transition(
    payload: Dict[str, Any], remote: Optional[Dict[str, Any]] = None
) -> None:
    """Tahan rename/insert yang akan membuat pasangan aktif -P dan non--P.

    Perubahan field biasa pada row yang sama tetap diizinkan. Pemeriksaan ini
    hanya berjalan untuk INSERT (belum ada row dengan sync_id tersebut) atau
    perubahan identitas nomor; pasangan yang sudah terlanjur ganda dilaporkan
    agar dibersihkan secara eksplisit, bukan dipilih/dihapus diam-diam.
    """
    target = str(payload.get("no_resi") or "").strip().upper()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    sync_id = str(payload.get("sync_id") or "").strip()
    current_number = str((remote or {}).get("no_resi") or "").strip().upper()
    if not target or not branch:
        return
    if remote is not None and target == current_number:
        return

    rows = _server_active_resi_variants(target, branch)
    conflicts = [
        row for row in rows
        if str(row.get("sync_id") or "").strip() != sync_id
    ]
    if not conflicts:
        return

    suffix = _local_resi_tax_suffix()
    base = _resi_tax_base(target, suffix)
    detail = ", ".join(
        f"{str(row.get('no_resi') or '').strip().upper()} "
        f"(sync_id={str(row.get('sync_id') or '').strip() or 'kosong'})"
        for row in conflicts
    )
    raise SyncConflictError(
        f"Perubahan Resi {target} ditahan: identitas dasar {base} masih memiliki "
        f"varian aktif lain di Supabase ({detail}). Rapikan pasangan lama terlebih "
        "dahulu agar nomor pajak dan nonpajak tidak menjadi dua Resi aktif."
    )


def _same_resi_business_state(
    local: Dict[str, Any],
    remote: Dict[str, Any],
    *,
    ignore_revision: bool = False,
) -> bool:
    """True jika isi bisnis Resi sudah sama di server, walau timestamp berbeda.

    Dipakai untuk membedakan retry idempoten dari dua edit berbeda yang kebetulan
    memiliki revision/timestamp sama (SQLite CURRENT_TIMESTAMP hanya sampai detik).
    Identitas sync, timestamp, dan metadata actor tidak menentukan isi bisnis.
    """
    ignored = {
        "sync_id", "created_at", "updated_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    }
    fields = set(SYNC_COLUMNS.get("data_resi", set())) - ignored
    if ignore_revision:
        fields.discard("revision")
    return all(
        _normalized_sync_value(local.get(field), field)
        == _normalized_sync_value(remote.get(field), field)
        for field in fields
    )



def _resi_push_conflict(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Deteksi edit Resi server yang lebih baru sebelum push lokal."""
    sync_id = str(payload.get("sync_id") or "").strip()
    if not sync_id:
        return None
    remote = _server_resi_row(sync_id)
    if not remote:
        return None

    local_revision = _to_int(payload.get("revision"), 0)
    remote_revision = _to_int(remote.get("revision"), 0)
    local_dt = _parse_dt(payload.get("updated_at"))
    remote_dt = _parse_dt(remote.get("updated_at"))

    # Respons push bisa hilang karena jaringan putus setelah server menerima
    # perubahan. Anggap retry aman HANYA bila isi bisnisnya memang sama.
    # Sebaliknya, revision dan updated_at yang sama tidak cukup: dua perangkat
    # dapat mengedit dalam detik yang sama dengan revision yang sama.
    if _same_resi_business_state(payload, remote, ignore_revision=True):
        return None

    if remote_revision >= local_revision:
        return remote

    # Timestamp server yang lebih baru tetap dihormati ketika payload bisnis
    # berbeda, walau revision lokal kebetulan lebih tinggi.
    if local_dt is not None and remote_dt is not None and remote_dt > local_dt:
        return remote
    return None


def _update_resi_with_cas(clean: Dict[str, Any]) -> None:
    """Push Resi dengan compare-and-swap berbasis revision server."""
    sync_id = str(clean.get("sync_id") or "").strip()
    if not sync_id:
        raise ValueError("data_resi tidak memiliki sync_id.")

    remote = _server_resi_row(sync_id)
    if remote is None:
        # Jangan pernah membuat row kedua hanya karena versi lama aplikasi
        # menghasilkan sync_id baru untuk nomor yang sama dengan suffix -P.
        _validate_resi_variant_transition(clean, remote=None)
        # Jangan pernah mengandalkan auth user yang sedang login untuk actor
        # sebuah insert offline. Payload harus sudah membawa snapshot pembuat asli.
        if not clean.get("created_by_user_id") and not clean.get("created_by_username"):
            raise ValueError("Resi offline tidak memiliki identitas pembuat pada payload sync.")
        response = supabase.table("data_resi").insert(clean).select("sync_id").execute()
        if getattr(response, "data", None) is None:
            raise RuntimeError("Insert Resi ke Supabase tidak mengembalikan data.")
        return

    # created_by adalah immutable. Pada update, selalu pertahankan nilai yang
    # sudah ada di server agar user yang sedang melakukan sync tidak mengambil
    # alih histori pembuat.
    for field in ("created_by_user_id", "created_by_username", "created_by_name"):
        if remote.get(field) not in (None, ""):
            clean[field] = remote.get(field)

    # Rename hanya suffix pajak/nonpajak. Jika target sudah ditempati oleh row
    # aktif lain dengan sync_id berbeda, tahan push sebagai CONFLICT daripada
    # membiarkan dua row aktif untuk satu identitas bisnis.
    _validate_resi_variant_transition(clean, remote=remote)

    # Idempotensi berbasis isi bisnis, bukan hanya timestamp/revision. Ini
    # mencegah edit perangkat lain yang berbeda tetapi memiliki updated_at sampai
    # detik dan revision yang sama dianggap sukses tanpa benar-benar tersimpan.
    if _same_resi_business_state(clean, remote, ignore_revision=True):
        return

    local_revision = _to_int(clean.get("revision"), 0)
    remote_revision = _to_int(remote.get("revision"), 0)
    if remote_revision >= local_revision:
        raise SyncConflictError(
            "Perubahan Resi lokal berbenturan dengan perubahan server pada revision "
            "yang sama atau lebih baru. Perubahan lokal ditahan agar tidak hilang."
        )

    # PENTING: updated_at lokal (SQLite CURRENT_TIMESTAMP) berbentuk string naif
    # tanpa zona waktu. _parse_dt membacanya sebagai UTC, tetapi filter PostgREST
    # akan ditafsirkan Postgres memakai timezone sesi database (mis. Asia/Jakarta),
    # sehingga filter .lte("updated_at") bisa meleset berjam-jam dan update
    # tidak mengenai baris apa pun. Karena itu kirim waktu eksplisit UTC.
    local_dt = _parse_dt(clean.get("updated_at"))
    local_updated_at = (
        local_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if local_dt is not None else None
    )
    if local_updated_at:
        clean["updated_at"] = local_updated_at

    query = (
        supabase
        .table("data_resi")
        .update(clean)
        .eq("sync_id", sync_id)
        .lt("revision", local_revision)
    )
    if local_updated_at:
        # Proteksi race kedua: bila revision server tidak berubah tetapi timestamp
        # server sempat maju, update ini tidak boleh menimpa perubahan tersebut.
        query = query.lte("updated_at", local_updated_at)
    response = query.select("sync_id").execute()
    if getattr(response, "data", None):
        return

    # Update tidak mengenai baris. Cek ulang server: apakah benar ada perangkat
    # lain yang menang, atau filter di atas saja yang meleset?
    latest = _server_resi_row(sync_id)
    if latest is None:
        raise SyncConflictError("Resi hilang dari server saat push berlangsung.")
    latest_revision = _to_int(latest.get("revision"), 0)
    latest_dt = _parse_dt(latest.get("updated_at"))
    if _same_resi_business_state(clean, latest, ignore_revision=True):
        # Server ternyata telah menerima payload yang sama meskipun respons
        # UPDATE tidak membawa representation (mis. reset koneksi sesudah commit).
        return
    if latest_revision >= local_revision or (
        local_dt is not None and latest_dt is not None and latest_dt > local_dt
    ):
        # Perangkat lain memang menang di antara SELECT dan UPDATE.
        raise SyncConflictError(
            "Perubahan Resi ditolak server karena perangkat lain lebih dulu menyimpan perubahan."
        )

    # Server tidak berubah (revision lebih kecil, timestamp tidak lebih baru),
    # jadi penolakan tadi bukan konflik nyata. Ulangi dengan compare-and-swap
    # murni pada revision yang baru saja kita lihat.
    retry = (
        supabase
        .table("data_resi")
        .update(clean)
        .eq("sync_id", sync_id)
        .eq("revision", latest_revision)
        .select("sync_id")
        .execute()
    )
    if getattr(retry, "data", None):
        return
    raise SyncConflictError(
        "Update Resi tidak mengenai baris di server; kemungkinan diblokir RLS atau diubah perangkat lain."
    )



def _server_buku_gudang_row(id_gudang: str) -> Optional[Dict[str, Any]]:
    """Ambil satu Buku Gudang dari server untuk idempotent push."""
    gid = str(id_gudang or "").strip().upper()
    if not gid:
        return None
    rows = (
        supabase
        .table("buku_gudang")
        .select("id_gudang,kode_cabang,tanggal,no_resi,jenis,status_resi,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name")
        .eq("id_gudang", gid)
        .limit(1)
        .execute()
    ).data or []
    return rows[0] if rows else None


def _server_buku_gudang_by_sync_id(sync_id: str) -> Optional[Dict[str, Any]]:
    """Cari Buku Gudang dengan identitas lintas perangkat yang stabil.

    `id_gudang` berisi GDG-<no_resi> dan memang berubah saat suffix pajak Resi
    berganti. `sync_id` tidak berubah; lookup berdasarkan id_gudang saja akan
    menganggap row yang sama tidak ada lalu mencoba INSERT dengan sync_id lama.
    """
    sid = str(sync_id or "").strip()
    if not sid:
        return None
    rows = (
        supabase
        .table("buku_gudang")
        .select("id_gudang,kode_cabang,tanggal,no_resi,jenis,status_resi,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name")
        .eq("sync_id", sid)
        .limit(1)
        .execute()
    ).data or []
    return rows[0] if rows else None


def _same_buku_gudang_business_state(local: Dict[str, Any], remote: Dict[str, Any]) -> bool:
    """Bandingkan field bisnis Buku Gudang, abaikan timestamp/aktor housekeeping."""
    fields = (
        "id_gudang", "kode_cabang", "tanggal", "no_resi", "jenis", "status_resi",
        "sync_id", "deleted_at",
    )
    for field in fields:
        lv = local.get(field)
        rv = remote.get(field)
        if field in {"id_gudang", "kode_cabang", "no_resi", "jenis", "status_resi", "sync_id"}:
            lv = str(lv or "").strip().upper()
            rv = str(rv or "").strip().upper()
        elif field == "deleted_at":
            lv = None if lv in (None, "") else str(lv)
            rv = None if rv in (None, "") else str(rv)
        if lv != rv:
            return False
    return True


def _same_buku_gudang_state_except_id(
    local: Dict[str, Any], remote: Dict[str, Any]
) -> bool:
    """Bandingkan isi Buku Gudang selain id_gudang yang diturunkan dari no_resi."""
    fields = ("kode_cabang", "tanggal", "no_resi", "jenis", "status_resi", "sync_id", "deleted_at")
    for field in fields:
        lv, rv = local.get(field), remote.get(field)
        if field in {"kode_cabang", "no_resi", "jenis", "status_resi", "sync_id"}:
            lv, rv = str(lv or "").strip().upper(), str(rv or "").strip().upper()
        elif field == "tanggal":
            lv, rv = str(lv or "").strip(), str(rv or "").strip()
        elif field == "deleted_at":
            lv = None if lv in (None, "") else str(lv).strip()
            rv = None if rv in (None, "") else str(rv).strip()
        if lv != rv:
            return False
    return True


def _buku_gudang_only_remote_key_mismatch(
    local: Dict[str, Any], remote: Optional[Dict[str, Any]]
) -> bool:
    """True only when the server's GDG key is malformed and every other business field matches.

    id_gudang is a derived key (GDG-<no_resi>). A legacy row can therefore be
    older by updated_at while its key is structurally inconsistent. In that narrow
    case, allow the normal verified UPDATE path to repair the key; real business
    differences such as status/date still go through the conflict guard.
    """
    if not isinstance(remote, dict) or not remote:
        return False
    sync_id = str(local.get("sync_id") or "").strip()
    if not sync_id or str(remote.get("sync_id") or "").strip() != sync_id:
        return False
    local_no = str(local.get("no_resi") or "").strip().upper()
    remote_no = str(remote.get("no_resi") or "").strip().upper()
    remote_gid = str(remote.get("id_gudang") or "").strip().upper()
    if not local_no or local_no != remote_no:
        return False
    if not remote_gid.startswith("GDG-") or remote_gid == f"GDG-{remote_no}":
        return False
    return _same_buku_gudang_state_except_id(local, remote)



def _requeue_buku_gudang_key_repairs(conn) -> int:
    """Queue a fresh canonical Buku Gudang UPDATE for safe, stuck key-only conflicts."""
    try:
        rows = conn.execute(
            """
            SELECT record_key FROM sync_conflicts
            WHERE table_name='buku_gudang' AND status='OPEN'
            UNION
            SELECT record_key FROM sync_outbox
            WHERE table_name='buku_gudang' AND status='CONFLICT'
            ORDER BY record_key
            LIMIT 100
            """
        ).fetchall()
    except sqlite3.Error:
        return 0

    queued = 0
    for row in rows:
        sync_id = str(row[0] or "").strip()
        if not sync_id:
            continue
        if conn.execute(
            """
            SELECT 1 FROM sync_outbox
            WHERE table_name='buku_gudang' AND record_key=? AND status='PENDING'
            LIMIT 1
            """,
            (sync_id,),
        ).fetchone():
            continue
        try:
            local = _local_row_json(conn, "buku_gudang", "sync_id=?", (sync_id,))
            if not local:
                continue
            remote = _server_buku_gudang_by_sync_id(sync_id)
            if not _buku_gudang_only_remote_key_mismatch(local, remote):
                continue
            no_resi = str(local.get("no_resi") or "").strip().upper()
            if not no_resi:
                continue
            payload = {
                field: local.get(field)
                for field in SYNC_COLUMNS["buku_gudang"]
                if field in local
            }
            # Do not trust a malformed local derived key either.
            payload["id_gudang"] = f"GDG-{no_resi}"
            conn.execute(
                """
                INSERT INTO sync_outbox(table_name, record_key, operation, payload_json)
                VALUES ('buku_gudang', ?, 'UPDATE', ?)
                """,
                (sync_id, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
            )
            queued += 1
            logger.warning(
                "[SYNC] Antrean perbaikan id_gudang dibuat untuk buku_gudang/%s (%s).",
                sync_id, payload["id_gudang"],
            )
        except Exception as exc:
            # A transient network issue or malformed legacy row must not block
            # unrelated outbox work. The original conflict remains for diagnosis.
            logger.debug(
                "[SYNC] Belum bisa menyiapkan perbaikan id_gudang %s: %s", sync_id, exc
            )
    return queued


def _same_manifest_business_state(local: Dict[str, Any], remote: Dict[str, Any]) -> bool:
    """Bandingkan field bisnis header Manifest, abaikan timestamp dan aktor."""
    fields = (
        "id_manifest", "kode_cabang", "tanggal", "no_polisi", "nama_sopir",
        "nama_kapal", "note_manifest", "status_manifest", "deleted_at",
    )
    uppercase_fields = {
        "id_manifest", "kode_cabang", "no_polisi", "nama_sopir",
        "nama_kapal", "status_manifest",
    }
    for field in fields:
        lv, rv = local.get(field), remote.get(field)
        if field in uppercase_fields:
            lv, rv = str(lv or "").strip().upper(), str(rv or "").strip().upper()
        elif field == "note_manifest":
            lv, rv = str(lv or "").strip(), str(rv or "").strip()
        else:
            lv = None if lv in (None, "") else str(lv).strip()
            rv = None if rv in (None, "") else str(rv).strip()
        if lv != rv:
            return False
    return True


def _server_upsert(table_name: str, operation: str, payload: Dict[str, Any]) -> None:
    clean = _json_payload(table_name, payload)

    # Modul operasional lama memakai soft-delete. Tabel Invoice memakai
    # DELETE fisik yang direkam oleh sync_changes, karena skema lokalnya tidak
    # mempunyai deleted_at dan child dapat diganti ulang dalam transaksi.
    if operation == "DELETE" and table_name in {
        "data_resi", "data_resi_detail", "cabang_wilayah", "numbering_settings",
        "numbering_counters", "master_penerima", "master_pengirim", "truk",
        "kapal", "buku_gudang", "manifest",
    }:
        clean["deleted_at"] = _utc_now()

    # Supabase menjaga kolom identitas internal. Untuk detail barang, `sync_id`
    # adalah conflict target agar id_detail boleh berbeda antar perangkat.
    if table_name == "data_resi":
        _update_resi_with_cas(clean)
        return
    elif table_name == "data_resi_detail":
        if not clean.get("sync_id"):
            raise ValueError("data_resi_detail tidak memiliki sync_id.")
        remote_detail = (
            supabase
            .table("data_resi_detail")
            .select("created_by_user_id,created_by_username,created_by_name")
            .eq("sync_id", clean.get("sync_id"))
            .limit(1)
            .execute()
        ).data or []
        if remote_detail:
            for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                if remote_detail[0].get(field) not in (None, ""):
                    clean[field] = remote_detail[0].get(field)
        if operation == "INSERT" and not (clean.get("created_by_user_id") or clean.get("created_by_username")):
            raise ValueError("Detail Resi offline tidak memiliki identitas pembuat pada payload sync.")
        # id_detail adalah identity server dan tidak boleh dipaksakan dari
        # perangkat lain; sync_id menjadi identitas lintas perangkat.
        clean.pop("id_detail", None)
        response = (
            supabase
            .table("data_resi_detail")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "cabang_wilayah":
        clean.pop("id", None)
        response = (
            supabase
            .table("cabang_wilayah")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "numbering_settings":
        clean.pop("id", None)
        response = (
            supabase
            .table("numbering_settings")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "numbering_counters":
        clean.pop("id", None)
        # Counter diidentifikasi dengan business key. Untuk current_count dan
        # starting_count, jangan gunakan UPDATE biasa tanpa guard: request dari
        # PC lain bisa menaikkan counter setelah SELECT dan lalu tertimpa nilai lama.
        branch = str(clean.get("kode_cabang") or "").strip().upper()
        document_type = str(clean.get("document_type") or "").strip().upper()
        series_code = str(clean.get("series_code") or "").strip().upper()
        if not branch or not document_type or not series_code:
            raise ValueError(
                "numbering_counters membutuhkan kode_cabang, document_type, dan series_code."
            )

        remote_rows = (
            supabase.table("numbering_counters")
            .select("sync_id,starting_count,current_count,padding,aktif,deleted_at,updated_at,created_by_user_id,created_by_username,created_by_name")
            .eq("kode_cabang", branch)
            .eq("document_type", document_type)
            .eq("series_code", series_code)
            .limit(1)
            .execute()
        ).data or []

        if remote_rows:
            response = None
            remote = remote_rows[0]
            remote_sid = str(remote.get("sync_id") or "").strip()
            requested_start = max(
                _to_int(clean.get("starting_count"), 0),
                _to_int(remote.get("starting_count"), 0),
            )
            requested_current = max(
                _to_int(clean.get("current_count"), 0),
                _to_int(remote.get("current_count"), 0),
            )

            # created_by immutable; timestamp server tidak boleh mundur karena
            # snapshot SQLite yang lebih lama. Sequence di-update terpisah dengan
            # filter < sehingga request lama tidak bisa menurunkan nilai server.
            metadata = {
                key: value for key, value in clean.items()
                if key not in {
                    "id", "sync_id", "starting_count", "current_count",
                    "created_at", "updated_at",
                    "created_by_user_id", "created_by_username", "created_by_name",
                }
            }
            row_query = supabase.table("numbering_counters")
            if metadata:
                response = row_query.update(metadata).eq("kode_cabang", branch).eq(
                    "document_type", document_type
                ).eq("series_code", series_code).execute()

            if requested_start > _to_int(remote.get("starting_count"), 0):
                response = supabase.table("numbering_counters").update(
                    {"starting_count": requested_start}
                ).eq("kode_cabang", branch).eq(
                    "document_type", document_type
                ).eq("series_code", series_code).lt(
                    "starting_count", requested_start
                ).execute()
            if requested_current > _to_int(remote.get("current_count"), 0):
                response = supabase.table("numbering_counters").update(
                    {"current_count": requested_current}
                ).eq("kode_cabang", branch).eq(
                    "document_type", document_type
                ).eq("series_code", series_code).lt(
                    "current_count", requested_current
                ).execute()
        else:
            # Counter baru disisipkan satu kali. Bila ada perangkat lain yang
            # lebih dahulu membuat business key sama, duplicate key ditahan dan
            # siklus berikutnya akan membaca baris server resmi sebelum update.
            response = supabase.table("numbering_counters").insert(clean).execute()
    elif table_name == "master_penerima":
        clean.pop("is_synced", None)
        response = (
            supabase
            .table("master_penerima")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "master_pengirim":
        clean.pop("is_synced", None)
        response = (
            supabase
            .table("master_pengirim")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "truk":
        clean.pop("is_synced", None)
        response = (
            supabase
            .table("truk")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "kapal":
        clean.pop("is_synced", None)
        response = (
            supabase
            .table("kapal")
            .upsert(clean, on_conflict="sync_id")
            .execute()
        )
    elif table_name == "buku_gudang":
        clean.pop("is_synced", None)
        # Kontrak aplikasi: id_gudang adalah key turunan GDG-<no_resi>.
        # Recovery/fallback ini penting untuk outbox legacy yang mungkin masih
        # membawa id_gudang lama meski no_resi sudah berubah (contoh KT-18042
        # menjadi KT-18042-P). Normalisasi hanya untuk ID dalam namespace GDG-;
        # identitas lintas perangkat sync_id tetap tidak berubah.
        no_resi = str(clean.get("no_resi") or "").strip().upper()
        gid = str(clean.get("id_gudang") or "").strip().upper()
        if no_resi and gid.startswith("GDG-"):
            canonical_gid = f"GDG-{no_resi}"
            if gid != canonical_gid:
                logger.warning(
                    "[SYNC] Memulihkan id_gudang %s menjadi %s berdasarkan no_resi %s.",
                    gid, canonical_gid, no_resi,
                )
                clean["id_gudang"] = canonical_gid
                gid = canonical_gid
        sid = str(clean.get("sync_id") or "").strip()
        if not gid or not sid:
            raise ValueError("buku_gudang membutuhkan id_gudang dan sync_id.")

        remote_by_gid = _server_buku_gudang_row(gid)
        remote_by_sid = _server_buku_gudang_by_sync_id(sid)

        # Jika gid baru belum ada tetapi sync_id sudah tersimpan pada row
        # dengan gid lama, ini adalah rename Buku Gudang (misalnya pajak toggle),
        # bukan INSERT baru. Jika kedua lookup menunjuk row berbeda, hentikan
        # sebagai konflik eksplisit daripada menimpa row yang tidak terkait.
        if (
            remote_by_gid
            and remote_by_sid
            and str(remote_by_gid.get("sync_id") or "").strip() != sid
            and str(remote_by_sid.get("sync_id") or "").strip() == sid
        ):
            raise SyncConflictError(
                "id_gudang tujuan sudah dipakai row Buku Gudang lain di server."
            )
        remote = remote_by_sid or remote_by_gid
        if remote_by_gid and str(remote_by_gid.get("sync_id") or "").strip() not in ("", sid):
            raise SyncConflictError(
                "Buku Gudang dengan id_gudang sama sudah dimiliki sync_id lain di server."
            )

        if operation == "INSERT":
            if remote:
                remote_sid = str(remote.get("sync_id") or "").strip()
                if remote_sid == sid:
                    # INSERT sebelumnya sudah sukses atau row yang sama sudah
                    # diperbarui lewat event rename. Jangan memutar state server
                    # kembali ke id_gudang lama hanya karena antrean INSERT lama.
                    return
                raise SyncConflictError(
                    "Buku Gudang dengan id_gudang sama sudah dimiliki sync_id lain di server."
                )
            response = supabase.table("buku_gudang").insert(clean).execute()
        elif operation == "UPDATE":
            if remote is None:
                # Update lokal terjadi sebelum row pertama kali berhasil dikirim.
                # Kirim state terkini sebagai INSERT, bukan UPDATE.
                response = supabase.table("buku_gudang").insert(clean).execute()
            else:
                remote_sid = str(remote.get("sync_id") or "").strip()
                if remote_sid and remote_sid != sid:
                    raise SyncConflictError(
                        "Buku Gudang yang sama memiliki sync_id berbeda di server."
                    )
                if _same_buku_gudang_business_state(clean, remote):
                    # Perubahan lokal hanya mengulang state yang sudah ada di server.
                    # Ini terutama menangani retry/housekeeping tanpa membutuhkan
                    # izin UPDATE dari RLS.
                    return
                # Update via sync_id agar perubahan id_gudang tidak menjadi
                # INSERT palsu dengan sync_id yang sudah unique di server.
                # Minta representation dan verifikasi hasilnya: UPDATE yang
                # terkena RLS/0 row tidak boleh dianggap sukses hanya karena
                # request HTTP tidak melempar exception.
                response = (
                    supabase.table("buku_gudang")
                    .update(clean)
                    .eq("sync_id", sid)
                    .select("sync_id,id_gudang,no_resi")
                    .execute()
                )
                updated_rows = getattr(response, "data", None) or []
                if updated_rows:
                    updated = updated_rows[0]
                    if (
                        str(updated.get("sync_id") or "").strip() == sid
                        and str(updated.get("id_gudang") or "").strip().upper() == gid
                        and str(updated.get("no_resi") or "").strip().upper() == no_resi
                    ):
                        return

                # Some deployments may not return representation despite the
                # select request. Re-read by stable identity before deciding.
                verified = _server_buku_gudang_by_sync_id(sid)
                if (
                    verified
                    and str(verified.get("sync_id") or "").strip() == sid
                    and str(verified.get("id_gudang") or "").strip().upper() == gid
                    and str(verified.get("no_resi") or "").strip().upper() == no_resi
                ):
                    return
                raise SyncConflictError(
                    "UPDATE Buku Gudang tidak terkonfirmasi: server belum menyimpan "
                    f"id_gudang={gid} dan no_resi={no_resi} untuk sync_id={sid}. "
                    "Periksa RLS, trigger, atau antrean konflik."
                )
        else:
            # DELETE/soft-delete memang merupakan UPDATE server. Biarkan RLS
            # memutuskan apakah user berwenang melakukan penghapusan.
            if remote is None:
                return
            remote_sid = str(remote.get("sync_id") or "").strip()
            if remote_sid and remote_sid != sid:
                raise SyncConflictError(
                    "Buku Gudang yang hendak dihapus memiliki sync_id berbeda di server."
                )
            response = supabase.table("buku_gudang").update(clean).eq("sync_id", sid).execute()
    elif table_name == "manifest":
        clean.pop("is_synced", None)
        manifest_id = str(clean.get("id_manifest") or "").strip().upper()
        branch = str(clean.get("kode_cabang") or "").strip().upper()
        local_sid = str(clean.get("sync_id") or "").strip()
        if not manifest_id or not branch or not local_sid:
            raise ValueError("manifest membutuhkan id_manifest, kode_cabang, dan sync_id.")

        # Header Manifest memiliki business key id_manifest. Cocokkan dengan
        # key tersebut juga agar row legacy tidak diduplikasi hanya karena UUID
        # sinkronisasi lokal dibuat pada migrasi v17.
        by_sync = (supabase.table("manifest").select("*")
                  .eq("sync_id", local_sid).limit(1).execute()).data or []
        remote = by_sync[0] if by_sync else None
        if remote is None:
            by_id = (supabase.table("manifest").select("*")
                     .eq("id_manifest", manifest_id).limit(1).execute()).data or []
            remote = by_id[0] if by_id else None

        if remote is None:
            if operation == "DELETE":
                return  # Retry-safe: the row was already absent on the server.
            response = supabase.table("manifest").insert(clean).select("sync_id").execute()
        else:
            remote_id = str(remote.get("id_manifest") or "").strip().upper()
            remote_branch = str(remote.get("kode_cabang") or "").strip().upper()
            remote_sid = str(remote.get("sync_id") or "").strip()
            if remote_id != manifest_id:
                raise SyncConflictError("sync_id Manifest sudah digunakan oleh id_manifest berbeda.")
            if remote_branch != branch:
                raise SyncConflictError(
                    f"Manifest {manifest_id} terdaftar pada cabang {remote_branch}, bukan {branch}."
                )

            # Retry INSERT/UPDATE yang sama harus idempotent meski timestamp
            # server sedikit lebih baru akibat trigger updated_at.
            if operation != "DELETE" and _same_manifest_business_state(clean, remote):
                return

            local_dt = _parse_dt(clean.get("updated_at"))
            remote_dt = _parse_dt(remote.get("updated_at"))
            if remote_dt is not None and local_dt is not None and remote_dt > local_dt:
                raise SyncConflictError(
                    f"Manifest {manifest_id} sudah berubah lebih baru di server."
                )
            if operation == "DELETE":
                clean["deleted_at"] = clean.get("deleted_at") or _utc_now()
                clean["updated_at"] = _utc_now()

            # Pertahankan identitas pembuat yang sudah disimpan server. Metadata
            # legacy kosong juga diisi dari row resmi sebelum update.
            for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                if remote.get(field) not in (None, ""):
                    clean[field] = remote.get(field)
            if clean.get("created_at") in (None, "") and remote.get("created_at") not in (None, ""):
                clean["created_at"] = remote.get("created_at")

            # UUID server adalah identitas kanonis jika row sudah lebih dahulu
            # ada di Supabase; generic snapshot kemudian menyelaraskan SQLite.
            if remote_sid:
                clean["sync_id"] = remote_sid
            query = supabase.table("manifest").update(clean)
            query = query.eq("sync_id", remote_sid) if remote_sid else query.eq("id_manifest", manifest_id)
            response = query.select("sync_id").execute()
        if not getattr(response, "data", None):
            raise RuntimeError(
                f"Push Manifest {manifest_id} tidak dikonfirmasi oleh server; periksa RLS dan row target."
            )
    elif table_name == "invoice_workbook":
        if operation == "DELETE":
            response = supabase.table("invoice_workbook").delete().eq(
                "workbook_id", clean["workbook_id"]
            ).execute()
        else:
            remote_rows = (supabase.table("invoice_workbook").select(
                "created_by_user_id,created_by_username,created_by_name"
            ).eq("workbook_id", clean["workbook_id"]).limit(1).execute()).data or []
            if remote_rows:
                for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                    if remote_rows[0].get(field) not in (None, ""):
                        clean[field] = remote_rows[0][field]
            response = supabase.table("invoice_workbook").upsert(
                clean, on_conflict="workbook_id"
            ).execute()
    elif table_name == "invoice_header":
        if operation == "DELETE":
            response = supabase.table("invoice_header").delete().eq(
                "no_invoice", clean["no_invoice"]
            ).execute()
        else:
            remote_rows = (supabase.table("invoice_header").select(
                "created_by_user_id,created_by_username,created_by_name"
            ).eq("no_invoice", clean["no_invoice"]).limit(1).execute()).data or []
            if remote_rows:
                for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                    if remote_rows[0].get(field) not in (None, ""):
                        clean[field] = remote_rows[0][field]
            clean.pop("id", None)
            response = supabase.table("invoice_header").upsert(
                clean, on_conflict="no_invoice"
            ).execute()
    elif table_name == "invoice_detail":
        if operation == "DELETE":
            response = (supabase.table("invoice_detail").delete()
                        .eq("no_invoice", clean["no_invoice"])
                        .eq("nomor_urut", clean["nomor_urut"]).execute())
        else:
            remote_rows = (supabase.table("invoice_detail").select(
                "created_by_user_id,created_by_username,created_by_name"
            ).eq("no_invoice", clean["no_invoice"])
             .eq("nomor_urut", clean["nomor_urut"]).limit(1).execute()).data or []
            if remote_rows:
                for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                    if remote_rows[0].get(field) not in (None, ""):
                        clean[field] = remote_rows[0][field]
            clean.pop("id", None)
            response = supabase.table("invoice_detail").upsert(
                clean, on_conflict="no_invoice,nomor_urut"
            ).execute()
    elif table_name == "invoice_payment":
        if operation == "DELETE":
            response = supabase.table("invoice_payment").delete().eq(
                "payment_id", clean["payment_id"]
            ).execute()
        else:
            remote_rows = (supabase.table("invoice_payment").select(
                "created_by_user_id,created_by_username,created_by_name"
            ).eq("payment_id", clean["payment_id"]).limit(1).execute()).data or []
            if remote_rows:
                for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                    if remote_rows[0].get(field) not in (None, ""):
                        clean[field] = remote_rows[0][field]
            response = supabase.table("invoice_payment").upsert(
                clean, on_conflict="payment_id"
            ).execute()
    elif table_name == "invoice_resi":
        if operation == "DELETE":
            response = (supabase.table("invoice_resi").delete()
                        .eq("no_invoice", clean["no_invoice"])
                        .eq("no_resi", clean["no_resi"]).execute())
        else:
            remote_rows = (supabase.table("invoice_resi").select(
                "created_by_user_id,created_by_username,created_by_name"
            ).eq("no_invoice", clean["no_invoice"])
             .eq("no_resi", clean["no_resi"]).limit(1).execute()).data or []
            if remote_rows:
                for field in ("created_by_user_id", "created_by_username", "created_by_name"):
                    if remote_rows[0].get(field) not in (None, ""):
                        clean[field] = remote_rows[0][field]
            clean.pop("id", None)
            response = supabase.table("invoice_resi").upsert(
                clean, on_conflict="no_invoice,no_resi"
            ).execute()
    else:
        raise ValueError(f"Tabel sync belum didukung: {table_name}")

    if table_name.startswith("invoice_"):
        verified = _server_invoice_row(table_name, clean)
        if operation == "DELETE":
            if verified is not None:
                raise RuntimeError(
                    f"Penghapusan {table_name} belum terkonfirmasi di Supabase; "
                    "periksa RLS dan hak DELETE."
                )
        elif verified is None or not _same_invoice_business_state(table_name, clean, verified):
            raise RuntimeError(
                f"Penyimpanan {table_name} belum terkonfirmasi di Supabase; "
                "periksa RLS, skema kolom, dan unique index."
            )
        return

    if getattr(response, "data", None) is None:
        # Client biasanya melempar exception bila HTTP/API gagal.
        # Tetap anggap response tanpa data sebagai sukses karena beberapa
        # konfigurasi return representation dapat kosong.
        return



def _invoice_text(value: Any, default: str = "") -> str:
    """Represent JSON-capable remote values as the TEXT format used by SQLite."""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _server_invoice_row(table_name: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read the current server row using stable Invoice business identity."""
    query = supabase.table(table_name).select("*")
    if table_name == "invoice_workbook":
        query = query.eq("workbook_id", str(payload.get("workbook_id") or "").strip())
    elif table_name == "invoice_header":
        query = query.eq("no_invoice", str(payload.get("no_invoice") or "").strip())
    elif table_name == "invoice_detail":
        query = query.eq("no_invoice", str(payload.get("no_invoice") or "").strip()).eq(
            "nomor_urut", _to_int(payload.get("nomor_urut"), 0)
        )
    elif table_name == "invoice_payment":
        query = query.eq("payment_id", str(payload.get("payment_id") or "").strip())
    elif table_name == "invoice_resi":
        query = query.eq("no_invoice", str(payload.get("no_invoice") or "").strip()).eq(
            "no_resi", str(payload.get("no_resi") or "").strip()
        )
    else:
        return None
    rows = query.limit(1).execute().data or []
    return rows[0] if rows and isinstance(rows[0], dict) else None


def _invoice_value_equal(left: Any, right: Any, field: str) -> bool:
    if field in {"created_at", "updated_at"}:
        left_dt, right_dt = _parse_dt(left), _parse_dt(right)
        if left_dt is not None and right_dt is not None:
            return left_dt == right_dt
    if field in {"metadata_json", "snapshot_json", "sheet_order_json", "data_kolom"}:
        def canonical(value):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return value.strip()
            if isinstance(value, (dict, list)):
                return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return value
        return canonical(left) == canonical(right)
    if left in (None, "") and right in (None, ""):
        return True
    if isinstance(left, (int, float)) or isinstance(right, (int, float)):
        try:
            return _to_float(left) == _to_float(right)
        except (TypeError, ValueError):
            pass
    return str(left).strip() == str(right).strip()


def _same_invoice_business_state(table_name: str, local: Dict[str, Any], remote: Dict[str, Any]) -> bool:
    ignored = {
        "created_at", "updated_at", "created_by_user_id", "created_by_username",
        "created_by_name", "updated_by_user_id", "updated_by_username", "updated_by_name",
    }
    fields = set(SYNC_COLUMNS[table_name]) - ignored
    return all(_invoice_value_equal(local.get(field), remote.get(field), field) for field in fields)


def _invoice_push_conflict(
    conn, table_name: str, operation: str, payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Protect concurrent edits; identical retries remain idempotent."""
    remote = _server_invoice_row(table_name, payload)
    if remote is None:
        return None

    # An identical DELETE means the row still exists unchanged on the server;
    # it is safe to replay the delete. This is important for detail rows that
    # are replaced atomically by simpan_workbook_invoice().
    if _same_invoice_business_state(table_name, payload, remote):
        return None

    # For detail/payment/Invoice-Resi, the parent header is the version fence.
    # Read its business fields as well as timestamp: a parent upsert originating
    # from this same local save must not make every child look remotely newer.
    if table_name in {"invoice_detail", "invoice_payment", "invoice_resi"}:
        no_invoice = str(payload.get("no_invoice") or "").strip().upper()
        parent_fields = tuple(sorted(SYNC_COLUMNS["invoice_header"]))
        parent_select = ",".join(parent_fields)
        local_row = conn.execute(
            f"SELECT {parent_select} FROM invoice_header WHERE UPPER(no_invoice)=? LIMIT 1",
            (no_invoice,),
        ).fetchone() if no_invoice else None
        remote_parent_rows = (supabase.table("invoice_header").select(
            parent_select
        ).eq("no_invoice", no_invoice).limit(1).execute()).data or [] if no_invoice else []
        if local_row and remote_parent_rows:
            local_parent = dict(zip(parent_fields, local_row))
            remote_parent = remote_parent_rows[0]
            local_dt = _parse_dt(local_parent.get("updated_at"))
            remote_dt = _parse_dt(remote_parent.get("updated_at"))
            if remote_dt is not None and local_dt is not None:
                if remote_dt > local_dt:
                    # A newer parent timestamp is a reliable version fence;
                    # retain both snapshots even if the header fields happen
                    # to be unchanged (another PC may have edited only details).
                    return remote_parent
                if local_dt > remote_dt:
                    return None
            if _same_invoice_business_state(
                "invoice_header", local_parent, remote_parent
            ):
                return None
            return remote_parent
        # Missing parent on either side is unusual; fail closed as a conflict.
        return remote

    local_dt = _parse_dt(payload.get("updated_at"))
    remote_dt = _parse_dt(remote.get("updated_at"))
    if remote_dt is not None and local_dt is not None:
        if remote_dt > local_dt:
            return remote
        if local_dt > remote_dt:
            return None
    # Equal/missing timestamps plus different contents is ambiguous. Preserve
    # both snapshots as a conflict instead of silently choosing either side.
    return remote


def _apply_remote_invoice_row(
    conn, table_name: str, payload: Dict[str, Any], operation: str = "UPSERT"
) -> bool:
    """Apply one remote Invoice row without copying SQLite-local integer IDs."""
    if table_name not in {
        "invoice_workbook", "invoice_header", "invoice_detail",
        "invoice_payment", "invoice_resi",
    }:
        return False

    if table_name == "invoice_workbook":
        key = str(payload.get("workbook_id") or "").strip()
        if not key:
            return False
        if operation == "DELETE":
            conn.execute("DELETE FROM invoice_workbook WHERE workbook_id=?", (key,))
            return True
        fields = (
            "no_workbook", "client", "tanggal", "snapshot_json", "sheet_order_json",
            "metadata_json", "created_at", "updated_at", "created_by_user_id",
            "created_by_username", "created_by_name", "updated_by_user_id",
            "updated_by_username", "updated_by_name",
        )
        values = {
            "workbook_id": key,
            **{field: _invoice_text(payload.get(field)) if field in {
                "snapshot_json", "sheet_order_json", "metadata_json"
            } else payload.get(field) for field in fields},
        }
        existing = conn.execute(
            "SELECT 1 FROM invoice_workbook WHERE workbook_id=? LIMIT 1", (key,)
        ).fetchone()
        if existing:
            assignments = ", ".join(f'"{field}"=?' for field in fields)
            conn.execute(
                f"UPDATE invoice_workbook SET {assignments} WHERE workbook_id=?",
                tuple(values[field] for field in fields) + (key,),
            )
        else:
            columns = ("workbook_id",) + fields
            conn.execute(
                f"INSERT INTO invoice_workbook ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(values[field] for field in columns),
            )
        return True

    if table_name == "invoice_header":
        key = str(payload.get("no_invoice") or "").strip().upper()
        if not key:
            return False
        if operation == "DELETE":
            conn.execute("DELETE FROM invoice_header WHERE no_invoice=?", (key,))
            return True
        fields = (
            "tanggal", "client", "tipe_invoice", "jenis_pajak", "subtotal",
            "total_akhir", "status", "created_at", "metadata_json", "template_version",
            "updated_at", "workbook_id", "sheet_id", "sheet_name", "sheet_order",
            "created_by_user_id", "created_by_username", "created_by_name",
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        )
        values = {
            field: _invoice_text(payload.get(field)) if field == "metadata_json" else payload.get(field)
            for field in fields
        }
        existing = conn.execute(
            "SELECT 1 FROM invoice_header WHERE no_invoice=? LIMIT 1", (key,)
        ).fetchone()
        if existing:
            assignments = ", ".join(f'"{field}"=?' for field in fields)
            conn.execute(
                f"UPDATE invoice_header SET {assignments} WHERE no_invoice=?",
                tuple(values[field] for field in fields) + (key,),
            )
        else:
            columns = ("no_invoice",) + fields
            conn.execute(
                f"INSERT INTO invoice_header ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                (key,) + tuple(values[field] for field in fields),
            )
        return True

    no_invoice = str(payload.get("no_invoice") or "").strip().upper()
    if not no_invoice:
        return False
    parent = conn.execute(
        "SELECT 1 FROM invoice_header WHERE no_invoice=? LIMIT 1", (no_invoice,)
    ).fetchone()
    if not parent and operation != "DELETE":
        # The event stream is ordered, but recover safely if an older/missing
        # parent event was not present in this device's cursor window.
        parent_rows = (supabase.table("invoice_header").select(
            ",".join(sorted(SYNC_COLUMNS["invoice_header"]))
        ).eq("no_invoice", no_invoice).limit(1).execute()).data or []
        if not parent_rows:
            return False
        if not _apply_remote_invoice_row(conn, "invoice_header", parent_rows[0], "UPSERT"):
            return False

    if table_name == "invoice_detail":
        try:
            order = _to_int(payload.get("nomor_urut"), 0)
        except (TypeError, ValueError):
            return False
        if operation == "DELETE":
            conn.execute(
                "DELETE FROM invoice_detail WHERE no_invoice=? AND nomor_urut=?",
                (no_invoice, order),
            )
            return True
        fields = (
            "created_by_user_id", "created_by_username", "created_by_name",
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        )
        values = (
            _invoice_text(payload.get("data_kolom"), "{}"),
            _to_int(payload.get("nominal_subtotal"), 0),
            *(payload.get(field) for field in fields),
        )
        existing = conn.execute(
            "SELECT id FROM invoice_detail WHERE no_invoice=? AND nomor_urut=? ORDER BY id LIMIT 1",
            (no_invoice, order),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE invoice_detail SET data_kolom=?, nominal_subtotal=?, "
                "created_by_user_id=?, created_by_username=?, created_by_name=?, "
                "updated_by_user_id=?, updated_by_username=?, updated_by_name=? WHERE id=?",
                values + (existing[0],),
            )
        else:
            conn.execute(
                "INSERT INTO invoice_detail("
                "no_invoice,nomor_urut,data_kolom,nominal_subtotal,"
                "created_by_user_id,created_by_username,created_by_name,"
                "updated_by_user_id,updated_by_username,updated_by_name"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (no_invoice, order) + values,
            )
        return True

    if table_name == "invoice_payment":
        payment_id = str(payload.get("payment_id") or "").strip()
        if not payment_id:
            return False
        if operation == "DELETE":
            conn.execute("DELETE FROM invoice_payment WHERE payment_id=?", (payment_id,))
            return True
        fields = (
            "no_invoice", "tanggal", "nominal", "metode", "referensi", "catatan",
            "created_at", "created_by_user_id", "created_by_username", "created_by_name",
        )
        values = {field: payload.get(field) for field in fields}
        existing = conn.execute(
            "SELECT 1 FROM invoice_payment WHERE payment_id=? LIMIT 1", (payment_id,)
        ).fetchone()
        if existing:
            assignments = ", ".join(f'"{field}"=?' for field in fields)
            conn.execute(
                f"UPDATE invoice_payment SET {assignments} WHERE payment_id=?",
                tuple(values[field] for field in fields) + (payment_id,),
            )
        else:
            columns = ("payment_id",) + fields
            conn.execute(
                f"INSERT INTO invoice_payment ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                (payment_id,) + tuple(values[field] for field in fields),
            )
        return True

    if table_name == "invoice_resi":
        no_resi = str(payload.get("no_resi") or "").strip().upper()
        if not no_resi:
            return False
        if operation == "DELETE":
            conn.execute(
                "DELETE FROM invoice_resi WHERE no_invoice=? AND no_resi=?",
                (no_invoice, no_resi),
            )
            return True
        kode_cabang = str(payload.get("kode_cabang") or "").strip().upper() or None
        created_at = payload.get("created_at")
        existing = conn.execute(
            "SELECT id FROM invoice_resi WHERE no_invoice=? AND no_resi=? ORDER BY id LIMIT 1",
            (no_invoice, no_resi),
        ).fetchone()
        actor_fields = (
            "created_by_user_id", "created_by_username", "created_by_name",
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        )
        actor_values = tuple(payload.get(field) for field in actor_fields)
        if existing:
            conn.execute(
                "UPDATE invoice_resi SET kode_cabang=?, created_at=?, "
                "created_by_user_id=?, created_by_username=?, created_by_name=?, "
                "updated_by_user_id=?, updated_by_username=?, updated_by_name=? WHERE id=?",
                (kode_cabang, created_at) + actor_values + (existing[0],),
            )
        else:
            conn.execute(
                "INSERT INTO invoice_resi("
                "no_invoice,no_resi,kode_cabang,created_at,"
                "created_by_user_id,created_by_username,created_by_name,"
                "updated_by_user_id,updated_by_username,updated_by_name"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (no_invoice, no_resi, kode_cabang, created_at) + actor_values,
            )
        return True

    return False


def _is_missing_invoice_remote_table(error: BaseException) -> bool:
    code = str(getattr(error, "code", "") or "").strip().upper()
    message = str(error or "").casefold()
    return (
        code in {"42P01", "PGRST205"}
        or "could not find the table" in message
        or ("relation" in message and "does not exist" in message)
    )


def initial_sync_invoice_tables() -> Dict[str, int]:
    """One-time full pull of Invoice tables, including on already-bootstrapped PCs."""
    empty = {
        "invoice_workbook": 0, "invoice_header": 0, "invoice_detail": 0,
        "invoice_payment": 0, "invoice_resi": 0,
    }
    if not _session_ready():
        return empty

    conn = _connect()
    try:
        if _get_state(conn, "initial_invoice_sync_done", "0").strip() == "1":
            return empty
    finally:
        conn.close()

    remote_rows: Dict[str, list[Dict[str, Any]]] = {}
    order = (
        "invoice_workbook", "invoice_header", "invoice_detail",
        "invoice_payment", "invoice_resi",
    )
    for table in order:
        columns = ",".join(sorted(SYNC_COLUMNS[table]))
        try:
            remote_rows[table] = _fetch_all(table, columns=columns, page_size=500)
        except Exception as exc:
            if _is_missing_invoice_remote_table(exc):
                # Keep all local Invoice outbox rows queued and let the other
                # modules continue syncing. Once the SQL migration is installed,
                # the next cycle performs this full Invoice bootstrap.
                logger.warning(
                    "[SYNC] Initial Invoice pull ditunda: tabel Supabase %s belum tersedia. "
                    "Jalankan supabase_invoice_sync.sql terlebih dahulu. Error: %s",
                    table, exc,
                )
                return empty
            raise

    conn = _connect()
    counts = dict(empty)
    try:
        _set_suppress(conn, True)
        for table in order:
            for payload in remote_rows[table]:
                record_key = _record_key_from_remote(table, payload)
                if not record_key:
                    raise RuntimeError(
                        f"Initial pull {table} menerima baris tanpa identitas bisnis."
                    )
                if _local_has_pending_or_conflict(conn, table, record_key):
                    _store_pull_conflict(
                        conn,
                        f"INITIAL-INVOICE:{table}:{record_key}:{payload.get('updated_at') or ''}",
                        table,
                        record_key,
                        payload,
                    )
                    continue
                if _apply_remote_invoice_row(conn, table, payload, "UPSERT"):
                    counts[table] += 1
                else:
                    raise RuntimeError(
                        f"Initial pull {table}/{record_key} gagal: header Invoice induk belum tersedia."
                    )
        _set_suppress(conn, False)
        _set_state(conn, "initial_invoice_sync_done", "1")
        _set_state(conn, "initial_invoice_sync_at", _utc_now())
        conn.commit()
        return counts
    except Exception:
        _set_suppress(conn, False)
        conn.rollback()
        raise
    finally:
        conn.close()

def _server_detail_position_conflict(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Cari detail remote yang sudah memakai pasangan (no_resi, urutan).

    UNIQUE(no_resi, urutan) berarti dua perangkat tidak boleh membuat detail
    berbeda pada slot urutan yang sama. Konflik ini harus ditahan sebagai
    CONFLICT, bukan diulang terus sampai log penuh.
    """
    if not payload.get("no_resi") or payload.get("urutan") is None:
        return None
    try:
        rows = (
            supabase
            .table("data_resi_detail")
            .select("*")
            .eq("no_resi", str(payload.get("no_resi") or "").strip().upper())
            .eq("urutan", int(payload.get("urutan")))
            .limit(2)
            .execute()
        ).data or []
    except Exception:
        # Kegagalan network ditangani oleh push_pending/_is_offline_network_error.
        raise

    local_sync_id = str(payload.get("sync_id") or "").strip()
    for remote in rows:
        remote_sync_id = str(remote.get("sync_id") or "").strip()
        if remote_sync_id and remote_sync_id != local_sync_id:
            return remote
    return None


def _detail_row_from_sync_id(conn, sync_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM data_resi_detail WHERE sync_id=? AND deleted_at IS NULL LIMIT 1",
        (sync_id,),
    ).fetchone()
    if row is None:
        return None
    columns = [str(item[1]) for item in conn.execute("PRAGMA table_info(data_resi_detail)").fetchall()]
    return dict(zip(columns, row))


def _remote_detail_by_sync_id(sync_id: str) -> Optional[Dict[str, Any]]:
    """Baca identitas detail live dari server; bukan dari snapshot konflik lama."""
    sid = str(sync_id or "").strip()
    if not sid:
        return None
    result = (
        supabase.table("data_resi_detail")
        .select("*")
        .eq("sync_id", sid)
        .limit(1)
        .execute()
    ).data or []
    return result[0] if result and isinstance(result[0], dict) else None


def _heal_tombstoned_detail_slot_conflicts(conn) -> Dict[str, set[str]]:
    """Adopsi kembali sync_id remote bila edit lama menciptakan alias detail.

    Kasus yang ditangani sangat spesifik: konflik OPEN menyimpan bukti bahwa
    payload lokal aktif dan payload remote bertombstone memakai slot yang sama,
    identitas remote masih bertombstone saat dibaca ulang, dan identitas remote
    belum ada di cache lokal. Karena UNIQUE(no_resi, urutan) juga mencakup
    tombstone, detail lokal harus memakai kembali sync_id remote tersebut agar
    UPDATE dapat menghidupkan baris yang sama, bukan mencoba INSERT baris kedua.

    Fungsi hanya mengubah cache/outbox lokal. Konflik lama baru ditutup setelah
    UPDATE kanonis berhasil dikirim ke Supabase.
    """
    try:
        conflicts = conn.execute(
            """
            SELECT id, record_key, local_payload, remote_payload
            FROM sync_conflicts
            WHERE table_name='data_resi_detail'
              AND status='OPEN'
              AND local_payload IS NOT NULL
              AND remote_payload IS NOT NULL
            ORDER BY id DESC
            LIMIT 100
            """
        ).fetchall()
    except sqlite3.Error:
        return {}

    aliases_by_canonical: Dict[str, set[str]] = {}
    processed_aliases: set[str] = set()
    for _conflict_id, record_key, local_raw, remote_raw in conflicts:
        try:
            local_snapshot = json.loads(local_raw or "{}")
            remote_snapshot = json.loads(remote_raw or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(local_snapshot, dict) or not isinstance(remote_snapshot, dict):
            continue

        local_sid = str(local_snapshot.get("sync_id") or record_key or "").strip()
        remote_sid = str(remote_snapshot.get("sync_id") or "").strip()
        if (
            not local_sid or not remote_sid or local_sid == remote_sid
            or local_sid in processed_aliases
            or not remote_snapshot.get("deleted_at")
        ):
            continue

        local = _detail_row_from_sync_id(conn, local_sid)
        if not local:
            continue

        try:
            remote = _remote_detail_by_sync_id(remote_sid)
        except Exception as exc:
            # Offline/network errors must not mutate local identity or queue.
            logger.debug(
                "[SYNC] Pemeriksaan alias detail %s ditunda; server tidak bisa dibaca: %s",
                local_sid, exc,
            )
            continue
        if not isinstance(remote, dict) or not remote.get("deleted_at"):
            # Jangan memakai tombstone snapshot yang sudah kedaluwarsa.
            continue
        if str(remote.get("sync_id") or "").strip() != remote_sid:
            continue

        local_no = str(local.get("no_resi") or "").strip().upper()
        remote_no = str(remote.get("no_resi") or "").strip().upper()
        try:
            local_order = int(local.get("urutan") or 0)
            remote_order = int(remote.get("urutan") or 0)
        except (TypeError, ValueError):
            continue
        if not local_no or local_no != remote_no or local_order <= 0 or local_order != remote_order:
            continue

        # Remote sync_id harus benar-benar belum terwakili di cache lokal.
        if conn.execute(
            "SELECT 1 FROM data_resi_detail WHERE sync_id=? LIMIT 1", (remote_sid,)
        ).fetchone():
            continue
        # Jangan memilih alias bila ada row lokal lain di slot yang sama.
        other_slot = conn.execute(
            """
            SELECT sync_id FROM data_resi_detail
            WHERE UPPER(no_resi)=? AND urutan=? AND id_detail<>?
            LIMIT 1
            """,
            (local_no, local_order, local.get("id_detail")),
        ).fetchone()
        if other_slot:
            continue
        # Parent lokal yang aktif harus masih tersedia.
        parent = conn.execute(
            "SELECT 1 FROM data_resi WHERE UPPER(no_resi)=? LIMIT 1", (local_no,)
        ).fetchone()
        if not parent:
            continue

        # Lakukan perubahan identitas tanpa menambah event trigger baru.
        control = conn.execute(
            "SELECT suppress_outbox FROM sync_control WHERE id=1 LIMIT 1"
        ).fetchone()
        was_suppressed = bool(control[0]) if control else False
        assignments = ["sync_id=?", "deleted_at=NULL"]
        values: list[Any] = [remote_sid]
        local_columns = {
            str(item[1]) for item in conn.execute("PRAGMA table_info(data_resi_detail)").fetchall()
        }
        # created_at dan created_by bersifat immutable: pulihkan dari identitas
        # server kanonis, sementara isi barang serta updated_at tetap dari lokal.
        for field in ("created_at", "created_by_user_id", "created_by_username", "created_by_name"):
            if field in local_columns and remote.get(field) not in (None, ""):
                assignments.append(f'"{field}"=?')
                values.append(remote[field])
        values.extend((local.get("id_detail"), local_sid))
        try:
            if not was_suppressed:
                _set_suppress(conn, True)
            updated = conn.execute(
                f"UPDATE data_resi_detail SET {', '.join(assignments)} "
                "WHERE id_detail=? AND sync_id=? AND deleted_at IS NULL",
                values,
            )
            if updated.rowcount != 1:
                continue
        except sqlite3.Error as exc:
            logger.warning(
                "[SYNC] Pemulihan identitas detail %s ditunda: %s", local_sid, exc
            )
            continue
        finally:
            if not was_suppressed:
                _set_suppress(conn, False)

        payload = _local_row_json(conn, "data_resi_detail", "sync_id=?", (remote_sid,))
        if not payload:
            continue
        payload["sync_id"] = remote_sid
        payload["deleted_at"] = None
        reason = f"Superseded by canonical detail sync_id {remote_sid}; see newer UPDATE."
        placeholders = ",".join("?" for _ in (local_sid, remote_sid))
        conn.execute(
            f"""
            UPDATE sync_outbox
            SET status='SYNCED', last_error=?
            WHERE table_name='data_resi_detail'
              AND record_key IN ({placeholders})
              AND status IN ('PENDING','CONFLICT')
            """,
            (reason, local_sid, remote_sid),
        )
        conn.execute(
            """
            INSERT INTO sync_outbox(table_name, record_key, operation, payload_json, status)
            VALUES ('data_resi_detail', ?, 'UPDATE', ?, 'PENDING')
            """,
            (remote_sid, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
        )
        aliases_by_canonical.setdefault(remote_sid, set()).add(local_sid)
        processed_aliases.add(local_sid)
        logger.warning(
            "[SYNC] Identitas detail lama dipulihkan: %s -> %s pada %s urutan %s; "
            "UPDATE kanonis diantrikan.",
            local_sid, remote_sid, local_no, local_order,
        )

    return aliases_by_canonical


def _resolve_rebound_detail_conflicts(conn, canonical_sync_id: str, aliases: set[str]) -> int:
    """Tutup hanya konflik identitas detail yang sudah berhasil dipush kanonis."""
    keys = {str(canonical_sync_id or "").strip()}
    keys.update(str(item or "").strip() for item in (aliases or set()))
    keys.discard("")
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    params = tuple(sorted(keys))
    alias_ids = set(keys) - {str(canonical_sync_id or "").strip()}
    if alias_ids:
        alias_placeholders = ",".join("?" for _ in alias_ids)
        conn.execute(
            f"""
            UPDATE sync_outbox
            SET status='SYNCED', last_error=NULL
            WHERE table_name='data_resi_detail'
              AND record_key IN ({alias_placeholders})
              AND status IN ('PENDING','CONFLICT')
            """,
            tuple(sorted(alias_ids)),
        )
    cur = conn.execute(
        f"""
        UPDATE sync_conflicts
        SET status='RESOLVED'
        WHERE table_name='data_resi_detail'
          AND status='OPEN'
          AND record_key IN ({placeholders})
        """,
        params,
    )
    return int(cur.rowcount or 0)


def _mark_success(conn, outbox_id: int, table_name: str, record_key: str) -> None:
    conn.execute(
        """
        UPDATE sync_outbox
        SET status = 'SYNCED', last_error = NULL
        WHERE id = ?
        """,
        (outbox_id,),
    )
    if table_name == "data_resi":
        conn.execute(
            "UPDATE data_resi SET is_synced = 1 WHERE no_resi = ?",
            (record_key,),
        )
    elif table_name == "buku_gudang":
        conn.execute(
            "UPDATE buku_gudang SET is_synced = 1 WHERE sync_id = ? OR id_gudang = ?",
            (record_key, record_key),
        )
    elif table_name in {"master_penerima", "master_pengirim", "truk", "kapal", "manifest"}:
        # Migration v16 memasang trigger outbox master sebagai AFTER UPDATE ON
        # tanpa filter kolom. Karena itu UPDATE housekeeping is_synced=1 akan
        # membuat antrean UPDATE baru, push lagi, lalu mengulang tanpa henti.
        # Suppress outbox hanya selama penandaan housekeeping ini, lalu pulihkan
        # kondisi sebelumnya agar perubahan data pengguna tetap masuk outbox.
        table_trigger_always_fires = table_name in {
            "master_penerima", "master_pengirim", "truk", "kapal"
        }
        suppress_row = conn.execute(
            "SELECT suppress_outbox FROM sync_control WHERE id = 1 LIMIT 1"
        ).fetchone()
        was_suppressed = bool(suppress_row[0]) if suppress_row else False
        if table_trigger_always_fires and not was_suppressed:
            _set_suppress(conn, True)
        try:
            conn.execute(
                f"UPDATE {table_name} SET is_synced = 1 WHERE sync_id = ?",
                (record_key,),
            )
        finally:
            if table_trigger_always_fires and not was_suppressed:
                _set_suppress(conn, False)


def _mark_error(conn, outbox_id: int, error: Exception) -> None:
    conn.execute(
        """
        UPDATE sync_outbox
        SET status = 'PENDING', retry_count = retry_count + 1,
            last_error = ?
        WHERE id = ?
        """,
        (str(error)[:2000], outbox_id),
    )


def _is_offline_network_error(error: BaseException) -> bool:
    """Kenali error jaringan/DNS yang berarti Supabase sedang tidak terjangkau.

    Error semacam ini bukan bug aplikasi dan antrean sync harus tetap PENDING.
    Kita sengaja tidak bergantung pada class exception httpx agar tetap robust
    terhadap perubahan versi dependency.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = error
    network_markers = (
        "connecterror",
        "connecttimeout",
        "connectionerror",
        "readerror",
        "writeerror",
        "readtimeout",
        "writetimeout",
        "pooltimeout",
        "proxyerror",
        "getaddrinfo failed",
        "name or service not known",
        "temporary failure in name resolution",
        "network is unreachable",
        "connection reset",
        "connection was reset",
        "connection refused",
        "connection aborted",
        "remoteprotocolerror",
        "server disconnected",
        "remote end closed connection",
        "peer closed connection",
        "connection closed unexpectedly",
        "brokenpipeerror",
        "broken pipe",
        "socket is closed",
        "clientconnectorerror",
        "sslerror",
        "ssl eof",
        "eof occurred in violation of protocol",
        "unexpected eof while reading",
        "winerror 10054",
        "winerror 10060",
        "errno 11001",
        "errno 10054",
        "errno 10060",
        "timed out",
    )

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__.lower()
        text = str(current).lower()
        if any(marker in name or marker in text for marker in network_markers):
            return True
        try:
            status = int(getattr(current, "status_code", 0) or 0)
        except (TypeError, ValueError):
            status = 0
        if status in {408, 425, 429, 500, 502, 503, 504, 522, 523, 524}:
            return True
        current = current.__cause__ or current.__context__
    return False


def _parse_dt(value: Any):
    """Parse timestamps into comparable timezone-aware UTC datetimes.

    SQLite often returns CURRENT_TIMESTAMP as a naive UTC string, while
    PostgreSQL/Supabase returns timestamptz values with an explicit offset.
    Normalizing both to UTC prevents "offset-naive and offset-aware" errors.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None

    if dt.tzinfo is None:
        # SQLite CURRENT_TIMESTAMP is UTC but stored without tzinfo.
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _same_master_creation_timestamp(local_value: Any, remote_value: Any) -> bool:
    """Kenali created_at master yang sama meski offset legacy berbeda.

    Versi lama mengirim SQLite CURRENT_TIMESTAMP (UTC tanpa offset) langsung
    ke Supabase. Pada sesi PostgreSQL Asia/Jakarta, string itu dapat tersimpan
    sebagai timestamptz +07 dengan jam dinding yang sama. Keduanya menunjuk
    instant berbeda akibat interpretasi timezone, tetapi merupakan snapshot
    INSERT lokal yang sama. Cocokkan wall-clock hanya untuk pasangan naif/aware;
    timestamp aware/aware tetap harus cocok sebagai instant UTC.
    """
    if local_value in (None, "") or remote_value in (None, ""):
        return False
    try:
        local_raw = datetime.fromisoformat(str(local_value).strip().replace("Z", "+00:00"))
        remote_raw = datetime.fromisoformat(str(remote_value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False

    if local_raw.tzinfo is None and remote_raw.tzinfo is not None:
        return local_raw == remote_raw.replace(tzinfo=None)
    if remote_raw.tzinfo is None and local_raw.tzinfo is not None:
        return remote_raw == local_raw.replace(tzinfo=None)

    local_utc = _parse_dt(local_value)
    remote_utc = _parse_dt(remote_value)
    return local_utc is not None and remote_utc is not None and local_utc == remote_utc


def _server_master_row(table_name: str, sync_id: str) -> Optional[Dict[str, Any]]:
    if table_name not in MASTER_TABLES or not sync_id:
        return None
    response = (
        supabase
        .table(table_name)
        .select("*")
        .eq("sync_id", sync_id)
        .limit(1)
        .execute()
    )
    rows = response.data or []
    return rows[0] if rows else None


def _master_remote_newer_than_payload(
    payload: Dict[str, Any], remote: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Compare a local outbox snapshot with a row already fetched from Supabase."""
    if not isinstance(remote, dict) or not remote:
        return None

    local_updated = _parse_dt(payload.get("updated_at"))
    remote_updated = _parse_dt(remote.get("updated_at"))

    # A freshly inserted master can get a slightly newer server-side updated_at
    # while still being the exact same record we just pushed. Do not manufacture
    # a conflict in that case.
    if _same_master_creation_timestamp(
        payload.get("created_at"), remote.get("created_at")
    ):
        return None

    if local_updated is None or remote_updated is None:
        return None

    return remote if remote_updated > local_updated else None


def _local_master_is_older_than_server(
    table_name: str,
    payload: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Detect a genuine remote-newer master conflict without flagging our own INSERT.

    Supabase may stamp/update ``updated_at`` a little later when the INSERT reaches
    the server. For a brand-new row, ``created_at`` remains the same identity
    timestamp that came from the local payload. Therefore a later server
    ``updated_at`` on a row with the same ``created_at`` is not a remote edit; it
    is normally the server acknowledgement/normalization of our own write.
    """
    if table_name not in MASTER_TABLES:
        return None
    sync_id = str(payload.get("sync_id") or "").strip()
    if not sync_id:
        return None
    return _master_remote_newer_than_payload(
        payload, _server_master_row(table_name, sync_id)
    )


def _mark_conflict(
    conn,
    outbox_id: int,
    table_name: str,
    record_key: str,
    local_payload: Dict[str, Any],
    remote_payload: Dict[str, Any],
) -> None:
    event_key = f"PUSH-CONFLICT:{table_name}:{record_key}:{remote_payload.get('updated_at') or ''}"
    conn.execute(
        """
        INSERT OR IGNORE INTO sync_conflicts(
            event_key, table_name, record_key, local_payload, remote_payload, status
        ) VALUES (?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            event_key,
            table_name,
            record_key,
            json.dumps(local_payload, ensure_ascii=False),
            json.dumps(remote_payload, ensure_ascii=False),
        ),
    )
    conn.execute(
        """
        UPDATE sync_outbox
        SET status = 'CONFLICT',
            retry_count = retry_count + 1,
            last_error = ?
        WHERE id = ?
        """,
        (
            "Perubahan lokal kalah dari perubahan server yang lebih baru.",
            outbox_id,
        ),
    )


def _heal_false_master_conflicts(conn) -> int:
    """Reopen legacy master conflicts that were caused by server-side timestamp drift.

    A master row inserted locally carries its original created_at into Supabase.
    Older sync attempts could nevertheless mark a follow-up local UPDATE as a
    conflict because the naive SQLite UTC timestamp was interpreted in the
    Supabase session timezone. When sync_id and creation timestamp fingerprint
    match, reopen the local outbox entry; the next push sends explicit UTC.
    """
    rows = conn.execute(
        """
        SELECT id, table_name, record_key, local_payload, remote_payload
        FROM sync_conflicts
        WHERE status = 'OPEN'
          AND table_name IN ('master_penerima','master_pengirim','truk','kapal')
        ORDER BY id ASC
        """
    ).fetchall()
    healed = 0
    for conflict_id, table_name, record_key, local_raw, remote_raw in rows:
        try:
            local = json.loads(local_raw or '{}')
            remote = json.loads(remote_raw or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

        local_sid = str(local.get('sync_id') or '').strip()
        remote_sid = str(remote.get('sync_id') or '').strip()
        if not local_sid or not remote_sid or local_sid != remote_sid:
            continue
        if not _same_master_creation_timestamp(
            local.get('created_at'), remote.get('created_at')
        ):
            continue

        # Reopen only the affected local outbox rows; they will be rechecked by
        # _local_master_is_older_than_server(), which now ignores this timestamp
        # drift case but still detects a genuine later remote edit.
        conn.execute(
            """
            UPDATE sync_outbox
            SET status = 'PENDING',
                last_error = NULL
            WHERE table_name = ?
              AND record_key = ?
              AND status = 'CONFLICT'
            """,
            (table_name, record_key),
        )
        conn.execute(
            "UPDATE sync_conflicts SET status = 'RESOLVED' WHERE id = ?",
            (conflict_id,),
        )
        healed += 1

    return healed


def _hydrate_immutable_created_by(conn, table_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Pastikan actor pembuat di outbox berasal dari row lokal, bukan session saat sync.

    Ini juga memperbaiki antrean lama yang dibuat sebelum snapshot audit dimasukkan
    ke payload outbox. ``created_by_*`` bersifat immutable; user login saat push
    tidak boleh menggantikan identitas pembuat asli.
    """
    result = dict(payload)
    if table_name == "data_resi":
        key = str(result.get("no_resi") or "").strip().upper()
        if not key:
            return result
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name FROM data_resi WHERE UPPER(no_resi)=? LIMIT 1",
            (key,),
        ).fetchone()
    elif table_name == "data_resi_detail":
        key = str(result.get("sync_id") or "").strip()
        if not key:
            return result
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name FROM data_resi_detail WHERE sync_id=? LIMIT 1",
            (key,),
        ).fetchone()
    elif table_name in {"master_penerima", "master_pengirim", "truk", "kapal", "manifest"}:
        key = str(result.get("sync_id") or "").strip()
        if not key:
            return result
        row = conn.execute(
            f"SELECT created_by_user_id, created_by_username, created_by_name FROM {table_name} WHERE sync_id=? LIMIT 1",
            (key,),
        ).fetchone()
    elif table_name == "invoice_workbook":
        key = str(result.get("workbook_id") or "").strip()
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name FROM invoice_workbook WHERE workbook_id=? LIMIT 1",
            (key,),
        ).fetchone() if key else None
    elif table_name == "invoice_header":
        key = str(result.get("no_invoice") or "").strip()
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name FROM invoice_header WHERE no_invoice=? LIMIT 1",
            (key,),
        ).fetchone() if key else None
    elif table_name == "invoice_payment":
        key = str(result.get("payment_id") or "").strip()
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name FROM invoice_payment WHERE payment_id=? LIMIT 1",
            (key,),
        ).fetchone() if key else None
    elif table_name == "invoice_detail":
        no_invoice = str(result.get("no_invoice") or "").strip().upper()
        try:
            nomor_urut = int(result.get("nomor_urut"))
        except (TypeError, ValueError):
            return result
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name "
            "FROM invoice_detail WHERE UPPER(no_invoice)=? AND nomor_urut=? ORDER BY id LIMIT 1",
            (no_invoice, nomor_urut),
        ).fetchone() if no_invoice else None
    elif table_name == "invoice_resi":
        no_invoice = str(result.get("no_invoice") or "").strip().upper()
        no_resi = str(result.get("no_resi") or "").strip().upper()
        row = conn.execute(
            "SELECT created_by_user_id, created_by_username, created_by_name "
            "FROM invoice_resi WHERE UPPER(no_invoice)=? AND UPPER(no_resi)=? ORDER BY id LIMIT 1",
            (no_invoice, no_resi),
        ).fetchone() if no_invoice and no_resi else None
    else:
        return result

    if not row:
        return result
    for field, value in zip(("created_by_user_id", "created_by_username", "created_by_name"), row):
        if value not in (None, ""):
            # created_by adalah histori immutable; row lokal menjadi sumber kebenaran.
            result[field] = value
    return result

def _supersede_obsolete_pending_resi_updates(conn) -> int:
    """Coalesce intermediate full-row Resi UPDATE snapshots before pushing.

    Editing a Resi from Buku Gudang can update the Resi header/ringkasan and
    then increment revision in the same SQLite transaction. The local outbox
    trigger records each intermediate full-row snapshot. Only the newest
    PENDING UPDATE for the same no_resi + sync_id is needed; sending an older
    snapshot first can create a false server-newer conflict even though the
    final snapshot will sync successfully. INSERT/DELETE events, different
    Resi keys and different sync_id values are never coalesced.

    Superseded events remain in sync_outbox for audit; no row is deleted and
    no CONFLICT event is silently resolved here.
    """
    rows = conn.execute(
        """
        SELECT id, record_key, payload_json
        FROM sync_outbox
        WHERE table_name = 'data_resi'
          AND operation = 'UPDATE'
          AND status = 'PENDING'
        ORDER BY id ASC
        """
    ).fetchall()

    groups = {}
    for row in rows:
        try:
            outbox_id = int(row[0])
            record_key = str(row[1] or '').strip().upper()
            payload = json.loads(row[2] or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        sync_id = str(payload.get('sync_id') or '').strip()
        payload_no_resi = str(payload.get('no_resi') or '').strip().upper()
        # Only complete, full-row snapshots with consistent keys are safe to
        # fold. Leave malformed/legacy partial payloads untouched.
        if not record_key or not sync_id or payload_no_resi != record_key:
            continue
        if 'revision' not in payload or 'updated_at' not in payload:
            continue
        groups.setdefault((record_key, sync_id), []).append(outbox_id)

    superseded = 0
    for (record_key, sync_id), ids in groups.items():
        if len(ids) < 2:
            continue
        latest_id = max(ids)
        old_ids = [item_id for item_id in ids if item_id < latest_id]
        if not old_ids:
            continue
        placeholders = ','.join('?' for _ in old_ids)
        cur = conn.execute(
            f"""
            UPDATE sync_outbox
            SET status = 'SUPERSEDED',
                last_error = ?
            WHERE id IN ({placeholders})
              AND table_name = 'data_resi'
              AND operation = 'UPDATE'
              AND status = 'PENDING'
            """,
            (
                f'Snapshot UPDATE Resi perantara digabung ke event terbaru #{latest_id} '
                f'(no_resi={record_key}, sync_id={sync_id}); histori dipertahankan.',
                *old_ids,
            ),
        )
        superseded += int(cur.rowcount or 0)

    if superseded:
        logger.info(
            "[SYNC] Melewati %s snapshot UPDATE Resi perantara; snapshot terbaru akan dikirim. Histori outbox dipertahankan.",
            superseded,
        )
    return superseded


def push_pending(limit: int = BATCH_SIZE, *, include_draft_stats: bool = False):
    if not _session_ready():
        return (0, 0) if include_draft_stats else 0

    # Draft Resi offline tidak masuk sync_outbox dan belum memiliki nomor resmi.
    # Promosikan terlebih dahulu: minta tepat satu nomor ke Supabase, buat parent,
    # detail, dan Buku Gudang lokal, lalu trigger outbox mengantrekan payload resmi.
    # Import lokal menghindari siklus import antara database_service dan sync_service.
    promoted = 0
    try:
        from services.database_service import proses_draft_resi_offline
        promoted = proses_draft_resi_offline(limit=max(1, min(int(limit), 100)))
        if promoted:
            logger.info(
                "[SYNC] %s draft Resi offline berhasil memperoleh nomor resmi dan siap disinkronkan.",
                promoted,
            )
    except Exception:
        # Kegagalan mempromosikan draft tidak boleh membatalkan sinkronisasi
        # Resi dan master lain yang sudah memiliki identitas resmi.
        logger.exception("[SYNC] Gagal memproses antrean draft Resi offline.")

    conn = _connect()
    berhasil = 0
    try:
        healed = _heal_false_master_conflicts(conn)
        if healed:
            conn.commit()
            logger.info("[SYNC] Memulihkan %s konflik master lama yang ternyata hanya timestamp server.", healed)

        detail_aliases_by_canonical = _heal_tombstoned_detail_slot_conflicts(conn)
        if detail_aliases_by_canonical:
            conn.commit()
            repaired_count = sum(len(v) for v in detail_aliases_by_canonical.values())
            logger.warning(
                "[SYNC] Memulihkan %s alias identitas detail lama; data bisnis lokal dipertahankan.",
                repaired_count,
            )

        # Coalesce intermediate full-row Resi updates produced by one edit before
        # running revision/timestamp conflict checks. Keep the final snapshot and
        # preserve older queue history with status SUPERSEDED.
        coalesced_resi = _supersede_obsolete_pending_resi_updates(conn)
        # A legacy Buku Gudang conflict may be stuck because the server row's
        # id_gudang is inconsistent with its own no_resi. Requeue a verified,
        # idempotent UPDATE only when every other business field matches; real
        # status/date/branch conflicts remain untouched.
        repaired_buku_keys = _requeue_buku_gudang_key_repairs(conn)
        if coalesced_resi or repaired_buku_keys:
            conn.commit()

        rows = conn.execute(
            """
            SELECT id, table_name, record_key, operation, payload_json
            FROM sync_outbox
            WHERE status = 'PENDING'
              AND table_name IN (
                  'cabang_wilayah',
                  'numbering_settings', 'numbering_counters',
                  'master_penerima', 'master_pengirim', 'truk', 'kapal',
                  'buku_gudang', 'manifest',
                  'data_resi', 'data_resi_detail',
                  'invoice_workbook', 'invoice_header', 'invoice_detail',
                  'invoice_payment', 'invoice_resi'
              )
              AND (
                  table_name NOT IN (
                      'invoice_workbook', 'invoice_header', 'invoice_detail',
                      'invoice_payment', 'invoice_resi'
                  )
                  OR COALESCE((
                      SELECT nilai FROM sync_state
                      WHERE kunci='initial_invoice_sync_done' LIMIT 1
                  ), '0') = '1'
              )
            ORDER BY
                CASE
                    WHEN operation = 'DELETE' AND table_name = 'invoice_detail' THEN 1
                    WHEN operation = 'DELETE' AND table_name = 'invoice_resi' THEN 2
                    WHEN operation = 'DELETE' AND table_name = 'invoice_payment' THEN 3
                    WHEN operation = 'DELETE' AND table_name = 'invoice_header' THEN 4
                    WHEN operation = 'DELETE' AND table_name = 'invoice_workbook' THEN 5
                    WHEN table_name = 'cabang_wilayah' THEN 6
                    WHEN table_name = 'numbering_settings' THEN 7
                    WHEN table_name = 'numbering_counters' THEN 8
                    WHEN table_name = 'master_penerima' THEN 9
                    WHEN table_name = 'master_pengirim' THEN 10
                    WHEN table_name = 'truk' THEN 11
                    WHEN table_name = 'kapal' THEN 12
                    WHEN table_name = 'manifest' THEN 13
                    WHEN table_name = 'data_resi' THEN 14
                    WHEN table_name = 'data_resi_detail' THEN 15
                    WHEN table_name = 'buku_gudang' THEN 16
                    WHEN table_name = 'invoice_workbook' THEN 17
                    WHEN table_name = 'invoice_header' THEN 18
                    WHEN table_name = 'invoice_detail' THEN 19
                    WHEN table_name = 'invoice_payment' THEN 20
                    WHEN table_name = 'invoice_resi' THEN 21
                    ELSE 99
                END, id ASC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()

        for outbox_id, table_name, record_key, operation, payload_json in rows:
            try:
                payload = json.loads(payload_json)
                payload = _hydrate_immutable_created_by(conn, table_name, payload)

                # Detail memiliki UNIQUE(no_resi, urutan). Bila slot tersebut
                # sudah dipakai oleh sync_id lain di server, jangan retry terus.
                if table_name == "data_resi_detail" and operation != "DELETE":
                    remote_detail = _server_detail_position_conflict(payload)
                    if remote_detail:
                        _mark_conflict(
                            conn, outbox_id, table_name, record_key, payload, remote_detail
                        )
                        conn.commit()
                        logger.warning(
                            "[SYNC] Konflik detail %s/%s urutan %s: slot sudah dipakai server.",
                            payload.get("no_resi"), record_key, payload.get("urutan"),
                        )
                        continue

                # Resi wajib melalui pemeriksaan revision/timestamp sebelum push.
                if table_name == "data_resi":
                    remote_newer = _resi_push_conflict(payload)
                    if remote_newer:
                        _mark_conflict(
                            conn, outbox_id, table_name, record_key, payload, remote_newer
                        )
                        conn.commit()
                        logger.warning(
                            "[SYNC] Konflik Resi %s: server lebih baru, perubahan lokal ditahan.",
                            record_key,
                        )
                        continue
                elif table_name in MASTER_TABLES and table_name != 'numbering_counters' and operation in {'UPDATE', 'DELETE'}:
                    if table_name == "buku_gudang" and operation == "UPDATE":
                        remote_book = _server_buku_gudang_by_sync_id(
                            str(payload.get("sync_id") or "").strip()
                        )
                        if _buku_gudang_only_remote_key_mismatch(payload, remote_book):
                            # id_gudang is derived from no_resi. Repair a malformed
                            # server key when all other business fields agree, even
                            # if server updated_at is newer due to prior housekeeping.
                            remote_newer = None
                            logger.warning(
                                "[SYNC] Memulihkan id_gudang Buku Gudang %s agar sesuai dengan no_resi %s.",
                                remote_book.get("id_gudang"), payload.get("no_resi"),
                            )
                        else:
                            remote_newer = _master_remote_newer_than_payload(payload, remote_book)
                    else:
                        remote_newer = _local_master_is_older_than_server(table_name, payload)
                    if remote_newer:
                        _mark_conflict(
                            conn, outbox_id, table_name, record_key, payload, remote_newer
                        )
                        conn.commit()
                        logger.warning(
                            "[SYNC] Konflik %s/%s: server lebih baru, perubahan lokal ditahan.",
                            table_name, record_key,
                        )
                        continue

                if table_name.startswith("invoice_"):
                    invoice_remote_conflict = _invoice_push_conflict(
                        conn, table_name, operation, payload
                    )
                    if invoice_remote_conflict:
                        _mark_conflict(
                            conn, outbox_id, table_name, record_key, payload,
                            invoice_remote_conflict,
                        )
                        conn.commit()
                        logger.warning(
                            "[SYNC] Konflik %s/%s: perubahan Invoice di server lebih baru atau berbeda.",
                            table_name, record_key,
                        )
                        continue

                _server_upsert(table_name, operation, payload)
                _mark_success(conn, outbox_id, table_name, record_key)
                if table_name == "data_resi_detail":
                    aliases = detail_aliases_by_canonical.get(str(record_key), set())
                    if aliases:
                        resolved = _resolve_rebound_detail_conflicts(
                            conn, str(record_key), aliases
                        )
                        if resolved:
                            logger.info(
                                "[SYNC] Menutup %s konflik detail lama setelah sync_id kanonis %s berhasil.",
                                resolved, record_key,
                            )
                conn.commit()
                berhasil += 1
            except SyncConflictError as exc:
                conn.rollback()
                if table_name.startswith("invoice_"):
                    remote = _server_invoice_row(table_name, payload) or {}
                else:
                    remote = _server_resi_row(str(payload.get("sync_id") or "").strip()) or {}
                _mark_conflict(conn, outbox_id, table_name, record_key, payload, remote)
                conn.commit()
                logger.warning(
                    "[SYNC] Push konflik #%s %s/%s: %s",
                    outbox_id, table_name, record_key, exc,
                )
                continue
            except Exception as exc:
                conn.rollback()

                # Proteksi race: slot detail bisa diambil perangkat lain setelah
                # preflight tetapi sebelum upsert. 23505 tidak boleh di-retry terus.
                is_detail_unique_conflict = (
                    table_name == "data_resi_detail"
                    and "23505" in str(exc)
                    and "data_resi_detail_no_resi_urutan_key" in str(exc)
                )
                if is_detail_unique_conflict:
                    try:
                        remote_detail = _server_detail_position_conflict(payload) or {}
                    except Exception:
                        remote_detail = {}
                    _mark_conflict(
                        conn, outbox_id, table_name, record_key, payload, remote_detail
                    )
                    conn.commit()
                    logger.warning(
                        "[SYNC] Konflik detail #%s %s/%s: pasangan no_resi+urutan sudah dipakai server.",
                        outbox_id, table_name, record_key,
                    )
                    continue

                _mark_error(conn, outbox_id, exc)
                conn.commit()
                if _is_offline_network_error(exc):
                    # Jangan menghapus antrean. Perubahan lokal tetap PENDING dan
                    # akan dicoba lagi saat koneksi kembali. Logging dipindahkan
                    # ke level worker agar offline tidak memenuhi log per item.
                    raise SyncOfflineError(str(exc)) from exc
                logger.warning(
                    "[SYNC] Push gagal #%s %s %s/%s: %s",
                    outbox_id, operation, table_name, record_key, exc,
                )
                # Jangan menerobos antrean. Urutan perubahan satu per satu lebih aman.
                break
        return (berhasil, promoted) if include_draft_stats else berhasil
    finally:
        conn.close()


def _has_pending(conn, table_name: str, record_key: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM sync_outbox
        WHERE status = 'PENDING'
          AND table_name = ?
          AND record_key = ?
        LIMIT 1
        """,
        (table_name, record_key),
    ).fetchone()
    return row is not None



_INVOICE_SYNC_TABLES = {
    "invoice_workbook", "invoice_header", "invoice_detail",
    "invoice_payment", "invoice_resi",
}

def _invoice_local_row_for_conflict(conn, table_name: str, record_key: str) -> Optional[Dict[str, Any]]:
    """Baca row lokal untuk dibandingkan dengan payload PULL terbaru."""
    if table_name not in _INVOICE_SYNC_TABLES:
        return None
    key = str(record_key or "").strip()
    if not key:
        return None
    if table_name == "invoice_workbook":
        where, params = "workbook_id = ?", (key,)
    elif table_name == "invoice_header":
        where, params = "UPPER(no_invoice) = UPPER(?)", (key,)
    elif table_name == "invoice_detail":
        if ":" not in key:
            return None
        no_invoice, sequence = key.rsplit(":", 1)
        try:
            sequence_number = int(sequence)
        except (TypeError, ValueError):
            return None
        where, params = "UPPER(no_invoice) = UPPER(?) AND nomor_urut = ?", (no_invoice, sequence_number)
    elif table_name == "invoice_payment":
        where, params = "payment_id = ?", (key,)
    else:  # invoice_resi
        if ":" not in key:
            return None
        no_invoice, no_resi = key.rsplit(":", 1)
        where, params = "UPPER(no_invoice) = UPPER(?) AND UPPER(no_resi) = UPPER(?)", (no_invoice, no_resi)

    fields = sorted(SYNC_COLUMNS[table_name])
    columns = ", ".join('"' + field.replace('"', '""') + '"' for field in fields)
    row = conn.execute(
        f"SELECT {columns} FROM {table_name} WHERE {where} LIMIT 1", params
    ).fetchone()
    if row is None:
        return None
    return dict(zip(fields, row))

def _resolve_matching_invoice_pull_conflicts(
    conn, table_name: str, record_key: str, remote_payload: Dict[str, Any]
) -> int:
    """Tutup hanya konflik PULL usang bila data bisnis lokal sama dengan PULL terbaru.

    Histori sync_conflicts tetap dipertahankan. Konflik PUSH, antrean PENDING,
    dan outbox CONFLICT tidak pernah diselesaikan oleh helper ini.
    """
    if table_name not in _INVOICE_SYNC_TABLES or not isinstance(remote_payload, dict):
        return 0
    has_pull_conflict = conn.execute(
        """SELECT 1 FROM sync_conflicts
           WHERE table_name = ? AND record_key = ? AND status = 'OPEN'
             AND COALESCE(event_key, '') NOT LIKE 'PUSH-CONFLICT:%'
           LIMIT 1""",
        (table_name, record_key),
    ).fetchone()
    if not has_pull_conflict:
        return 0
    outstanding = conn.execute(
        """SELECT 1 FROM sync_outbox
           WHERE table_name = ? AND record_key = ?
             AND status IN ('PENDING', 'CONFLICT') LIMIT 1""",
        (table_name, record_key),
    ).fetchone()
    if outstanding:
        return 0
    local = _invoice_local_row_for_conflict(conn, table_name, record_key)
    if not isinstance(local, dict):
        return 0
    compare_fields = set(SYNC_COLUMNS[table_name]) - {
        "created_at", "updated_at", "created_by_user_id", "created_by_username",
        "created_by_name", "updated_by_user_id", "updated_by_username", "updated_by_name",
    }
    if any(field not in remote_payload for field in compare_fields):
        return 0
    if not _same_invoice_business_state(table_name, local, remote_payload):
        return 0
    cur = conn.execute(
        """UPDATE sync_conflicts SET status = 'RESOLVED'
           WHERE table_name = ? AND record_key = ? AND status = 'OPEN'
             AND COALESCE(event_key, '') NOT LIKE 'PUSH-CONFLICT:%'""",
        (table_name, record_key),
    )
    return int(cur.rowcount or 0)


def _resolve_reconciled_invoice_pull_conflicts_from_history() -> int:
    """Rekonsiliasi OPEN konflik PULL Invoice dari snapshot server terakhir tersimpan.

    Hanya konflik yang tidak memiliki outbox PENDING/CONFLICT dan data bisnis
    lokalnya identik dengan remote_payload terbaru yang ditutup. Histori tetap ada.
    """
    conn = _connect()
    try:
        rows = conn.execute(
            """SELECT c.table_name, c.record_key,
                      (SELECT c2.remote_payload FROM sync_conflicts c2
                       WHERE c2.table_name=c.table_name AND c2.record_key=c.record_key
                         AND c2.status='OPEN'
                       ORDER BY c2.id DESC LIMIT 1) AS latest_remote_payload
                 FROM sync_conflicts c
                WHERE c.status='OPEN'
                  AND c.table_name IN ('invoice_workbook','invoice_header','invoice_detail','invoice_payment','invoice_resi')
                  AND COALESCE(c.event_key,'') NOT LIKE 'PUSH-CONFLICT:%'
                GROUP BY c.table_name, c.record_key
                ORDER BY c.table_name, c.record_key"""
        ).fetchall()
        resolved = 0
        for table_name, record_key, raw_payload in rows:
            if not raw_payload:
                continue
            try:
                remote_payload = json.loads(raw_payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            resolved += _resolve_matching_invoice_pull_conflicts(
                conn, str(table_name), str(record_key), remote_payload
            )
        conn.commit()
        return resolved
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def _has_unresolved_conflict(conn, table_name: str, record_key: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM sync_conflicts
        WHERE table_name = ? AND record_key = ? AND status = 'OPEN'
        LIMIT 1
        """,
        (table_name, record_key),
    ).fetchone()
    if row is not None:
        return True
    row = conn.execute(
        """
        SELECT 1 FROM sync_outbox
        WHERE table_name = ? AND record_key = ? AND status = 'CONFLICT'
        LIMIT 1
        """,
        (table_name, record_key),
    ).fetchone()
    return row is not None


def _store_pull_conflict(conn, event_id: str, table_name: str, record_key: str, payload: Dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO sync_conflicts(
            event_key, table_name, record_key, local_payload, remote_payload
        ) VALUES (?, ?, ?,
            (SELECT payload_json FROM sync_outbox
             WHERE table_name=? AND record_key=? AND status IN ('PENDING','CONFLICT')
             ORDER BY id DESC LIMIT 1),
            ?
        )
        """,
        (
            event_id or f"PULL-CONFLICT:{table_name}:{record_key}",
            table_name, record_key, table_name, record_key,
            json.dumps(payload, ensure_ascii=False),
        ),
    )


def _numbering_counter_business_key(payload: Any) -> tuple[str, str, str] | None:
    """Bentuk identitas bisnis counter yang stabil meski sync_id lokal berbeda."""
    if not isinstance(payload, dict):
        return None
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    document_type = str(payload.get("document_type") or "").strip().upper()
    series_code = str(payload.get("series_code") or "").strip().upper()
    if not branch or not document_type or not series_code:
        return None
    return branch, document_type, series_code


def _resolve_merged_numbering_counter_pull_conflicts(
    conn, payload: Dict[str, Any]
) -> int:
    """Tutup konflik PULL counter lama setelah snapshot berhasil di-merge.

    numbering_counters punya aturan resolusi khusus: sequence digabung dengan
    MAX sehingga tidak turun, sedangkan metadata mengikuti snapshot server.
    Konflik PULL yang pernah dibuat oleh guard umum sudah tidak diperlukan setelah
    snapshot counter dengan business key yang sama berhasil diterapkan. Konflik
    PUSH eksplisit tetap disimpan untuk audit dan tidak disentuh.
    """
    business_key = _numbering_counter_business_key(payload)
    if business_key is None:
        return 0

    rows = conn.execute(
        """
        SELECT event_key, record_key, local_payload, remote_payload
        FROM sync_conflicts
        WHERE table_name = 'numbering_counters' AND status = 'OPEN'
        """
    ).fetchall()
    remote_sync_id = str(payload.get("sync_id") or "").strip()
    resolved = 0

    for event_key, record_key, local_raw, remote_raw in rows:
        # PUSH-CONFLICT menandai konflik eksplisit dari push dan tidak boleh
        # dianggap selesai hanya karena sebuah snapshot PULL berhasil digabung.
        if str(event_key or "").startswith("PUSH-CONFLICT:"):
            continue

        matches = bool(remote_sync_id and str(record_key or "").strip() == remote_sync_id)
        for raw in (local_raw, remote_raw):
            if not raw:
                continue
            try:
                candidate = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if _numbering_counter_business_key(candidate) == business_key:
                matches = True
                break

        if not matches:
            continue

        cur = conn.execute(
            """
            UPDATE sync_conflicts
            SET status = 'RESOLVED'
            WHERE event_key = ?
              AND table_name = 'numbering_counters'
              AND status = 'OPEN'
            """,
            (event_key,),
        )
        resolved += int(cur.rowcount or 0)

    return resolved


def _record_key_from_remote(table_name: str, payload: Dict[str, Any]) -> str:
    if table_name == "data_resi":
        return str(payload.get("no_resi") or "").strip().upper()
    if table_name == "invoice_workbook":
        return str(payload.get("workbook_id") or "").strip()
    if table_name == "invoice_header":
        return str(payload.get("no_invoice") or "").strip().upper()
    if table_name == "invoice_detail":
        no_invoice = str(payload.get("no_invoice") or "").strip().upper()
        nomor_urut = payload.get("nomor_urut")
        return f"{no_invoice}:{nomor_urut}" if no_invoice and nomor_urut is not None else ""
    if table_name == "invoice_payment":
        return str(payload.get("payment_id") or "").strip()
    if table_name == "invoice_resi":
        no_invoice = str(payload.get("no_invoice") or "").strip().upper()
        no_resi = str(payload.get("no_resi") or "").strip().upper()
        return f"{no_invoice}:{no_resi}" if no_invoice and no_resi else ""
    return str(payload.get("sync_id") or "").strip()


def _manifest_local_key_by_id(conn, payload: Dict[str, Any]) -> str:
    """Lookup local canonical sync key for a Manifest by its business ID.

    Older local Manifest headers may receive a UUID during v17 migration while
    an existing server row already has a different canonical sync_id. Pending
    protection must therefore check both remote sync_id and local id_manifest.
    """
    manifest_id = str(payload.get("id_manifest") or "").strip().upper()
    if not manifest_id:
        return ""
    row = conn.execute(
        "SELECT sync_id FROM manifest WHERE UPPER(id_manifest)=? LIMIT 1",
        (manifest_id,),
    ).fetchone()
    return str(row[0] or "").strip() if row else ""


def _delete_local_resi(conn, no_resi: str) -> None:
    """Hapus resi beserta tabel child lokal yang memiliki FK ke data_resi.

    data_resi_detail memakai ON DELETE CASCADE, tetapi buku_gudang pada
    database lokal tidak memakai CASCADE. Karena itu child harus dihapus
    eksplisit sebelum parent agar SQLite tidak memblokir DELETE.
    """
    no_resi = str(no_resi or "").strip().upper()
    if not no_resi:
        return

    # Child tanpa CASCADE pada schema lokal.
    conn.execute("DELETE FROM buku_gudang WHERE no_resi = ?", (no_resi,))

    # Tetap eksplisit supaya aman bila schema lama belum memiliki ON DELETE CASCADE.
    conn.execute("DELETE FROM data_resi_detail WHERE no_resi = ?", (no_resi,))

    # Parent terakhir.
    conn.execute("DELETE FROM data_resi WHERE no_resi = ?", (no_resi,))


def _local_active_resi_variant_conflicts(
    conn, no_resi: str, kode_cabang: str, sync_id: str = ""
) -> list[dict[str, str]]:
    """Find another active local Resi using the same base number with the tax suffix toggled."""
    target = str(no_resi or "").strip().upper()
    branch = str(kode_cabang or "").strip().upper()
    suffix_row = conn.execute(
        "SELECT nilai FROM pengaturan_sistem WHERE kunci=? LIMIT 1",
        ("kode_akhiran_pajak",),
    ).fetchone()
    suffix = str(suffix_row[0] or "").strip().upper() if suffix_row else ""
    suffix = suffix or "-P"
    base = target[:-len(suffix)].rstrip() if suffix and target.endswith(suffix) else target
    if not target or not base or not branch:
        return []
    variants = sorted({base, f"{base}{suffix}"})
    placeholders = ",".join("?" for _ in variants)
    rows = conn.execute(
        f"""
        SELECT no_resi, sync_id
        FROM data_resi
        WHERE UPPER(TRIM(COALESCE(kode_cabang, ''))) = ?
          AND UPPER(TRIM(COALESCE(no_resi, ''))) IN ({placeholders})
          AND COALESCE(TRIM(deleted_at), '') = ''
        """,
        (branch, *variants),
    ).fetchall()
    return [
        {"no_resi": str(row[0] or "").strip().upper(), "sync_id": str(row[1] or "").strip()}
        for row in rows
        if str(row[0] or "").strip().upper() != target
        and str(row[1] or "").strip() != str(sync_id or "").strip()
    ]


def _apply_remote_resi(conn, payload: Dict[str, Any]) -> None:
    target_no = str(payload.get("no_resi") or "").strip().upper()
    target_branch = str(payload.get("kode_cabang") or "").strip().upper()
    target_sid = str(payload.get("sync_id") or "").strip()

    # no_resi is mutable when the tax suffix is toggled. Before upserting by the
    # visible number, reconcile by stable sync_id so an old sync_changes event
    # cannot recreate the previous number as a second Resi.
    if target_no and target_sid:
        local_by_sid = conn.execute(
            """
            SELECT no_resi, kode_cabang, revision, updated_at
            FROM data_resi WHERE sync_id=? LIMIT 1
            """,
            (target_sid,),
        ).fetchone()
        if local_by_sid:
            current_no = str(local_by_sid[0] or "").strip().upper()
            current_branch = str(local_by_sid[1] or "").strip().upper()
            local_revision = _to_int(local_by_sid[2], 0)
            remote_revision = _to_int(payload.get("revision"), 0)
            local_updated = _parse_dt(local_by_sid[3])
            remote_updated = _parse_dt(payload.get("updated_at"))

            if current_no and current_no != target_no:
                # A newer local revision means this remote row is a stale snapshot
                # of the same record under its old business key. Never insert it as
                # a second history item.
                local_is_newer = local_revision > remote_revision or (
                    local_revision == remote_revision
                    and local_updated is not None
                    and remote_updated is not None
                    and local_updated >= remote_updated
                )
                if local_is_newer:
                    logger.info(
                        "[SYNC] Mengabaikan snapshot Resi lama %s; sync_id yang sama sudah berada pada %s.",
                        target_no, current_no,
                    )
                    return

                if _local_has_pending_or_conflict(conn, "data_resi", current_no):
                    current_payload = _local_row_json(
                        conn, "data_resi", "no_resi=?", (current_no,)
                    )
                    _record_recovery_conflict(
                        conn, "data_resi", current_no, current_payload, payload,
                        "REMOTE_RENAME_VS_LOCAL_PENDING",
                    )
                    logger.warning(
                        "[SYNC] Rename Resi remote %s ditahan; sync_id yang sama masih punya perubahan lokal pada %s.",
                        target_no, current_no,
                    )
                    return

                if current_branch != target_branch:
                    _record_recovery_conflict(
                        conn, "data_resi", current_no,
                        _local_row_json(conn, "data_resi", "no_resi=?", (current_no,)),
                        payload, "REMOTE_RENAME_BRANCH_MISMATCH",
                    )
                    logger.warning(
                        "[SYNC] Rename Resi %s -> %s ditahan karena cabang berbeda.",
                        current_no, target_no,
                    )
                    return

                occupied = conn.execute(
                    "SELECT sync_id FROM data_resi WHERE no_resi=? LIMIT 1",
                    (target_no,),
                ).fetchone()
                if occupied:
                    occupied_sid = str(occupied[0] or "").strip()
                    if occupied_sid != target_sid:
                        _record_recovery_conflict(
                            conn, "data_resi", target_no,
                            _local_row_json(conn, "data_resi", "no_resi=?", (target_no,)),
                            payload, "REMOTE_RENAME_KEY_COLLISION",
                        )
                        logger.warning(
                            "[SYNC] Rename Resi %s -> %s ditahan; nomor tujuan sudah dimiliki sync_id lain.",
                            current_no, target_no,
                        )
                        return
                    _record_recovery_conflict(
                        conn, "data_resi", target_no,
                        _local_row_json(conn, "data_resi", "no_resi=?", (target_no,)),
                        payload, "DUPLICATE_LOCAL_SYNC_ID",
                    )
                    logger.warning(
                        "[SYNC] Ditemukan dua row lokal untuk sync_id Resi %s; tidak ada row yang dihapus otomatis.",
                        target_sid,
                    )
                    return

                sibling_conflicts = _local_active_resi_variant_conflicts(
                    conn, target_no, target_branch, target_sid
                )
                if sibling_conflicts:
                    _record_recovery_conflict(
                        conn, "data_resi", target_no, sibling_conflicts, payload,
                        "REMOTE_RENAME_TAX_VARIANT_COLLISION",
                    )
                    logger.warning(
                        "[SYNC] Rename Resi %s -> %s ditahan; varian aktif lain sudah ada lokal (%s).",
                        current_no, target_no,
                        ", ".join(item["no_resi"] for item in sibling_conflicts),
                    )
                    return

                # Reuse the database service's already-tested copy/move/delete
                # transaction so FK children, Buku Gudang, invoice relations, and
                # original history rowid follow the same sync_id safely.
                from services.database_service import _rename_resi_aman
                _rename_resi_aman(
                    conn.cursor(), current_no, target_no, target_branch
                )
                logger.info(
                    "[SYNC] Resi remote direkonsiliasi berdasarkan sync_id: %s -> %s.",
                    current_no, target_no,
                )

        else:
            # A different sync_id must not overwrite the existing row or introduce
            # the other tax variant into the local active history.
            target_row = conn.execute(
                "SELECT sync_id FROM data_resi WHERE no_resi=? LIMIT 1",
                (target_no,),
            ).fetchone()
            if target_row and str(target_row[0] or "").strip() != target_sid:
                existing_payload = _local_row_json(
                    conn, "data_resi", "no_resi=?", (target_no,)
                )
                _record_recovery_conflict(
                    conn, "data_resi", target_no, existing_payload, payload,
                    "REMOTE_KEY_DIFFERENT_SYNC_ID",
                )
                logger.warning(
                    "[SYNC] Resi remote %s ditahan: nomor lokal sudah dimiliki sync_id berbeda.",
                    target_no,
                )
                return

            if not target_row:
                sibling_conflicts = _local_active_resi_variant_conflicts(
                    conn, target_no, target_branch, target_sid
                )
                if sibling_conflicts:
                    _record_recovery_conflict(
                        conn, "data_resi", target_no, sibling_conflicts, payload,
                        "REMOTE_TAX_VARIANT_COLLISION",
                    )
                    logger.warning(
                        "[SYNC] Resi remote %s tidak dimasukkan; varian aktif lain sudah ada lokal (%s).",
                        target_no,
                        ", ".join(item["no_resi"] for item in sibling_conflicts),
                    )
                    return

    columns = [
        "no_resi", "kode_cabang", "tanggal_masuk", "tanggal_keluar", "pengirim",
        "hp_pengirim", "alamat_pengirim", "kota_asal", "penerima", "hp_penerima",
        "alamat_penerima", "kota_tujuan", "nama_barang", "koli", "berat", "cbm",
        "ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "jenis_pajak",
        "total_ongkir", "pembayaran", "tanggal_pembayaran_resi", "status_resi", "foto_bukti", "truk",
        "ket_buku_gudang", "no_manifest", "ket_manifest", "rincian_json", "is_synced",
        "revision", "created_at", "updated_at", "sync_id", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name",
    ]
    values = [payload.get(c) for c in columns]
    index_rincian = columns.index("rincian_json")
    index_synced = columns.index("is_synced")
    if isinstance(values[index_rincian], (dict, list)):
        values[index_rincian] = json.dumps(values[index_rincian], ensure_ascii=False)
    values[index_synced] = 1
    conn.execute(
        f"""
        INSERT INTO data_resi ({', '.join(columns)})
        VALUES ({', '.join('?' for _ in columns)})
        ON CONFLICT(no_resi) DO UPDATE SET
            {', '.join(
                (
                    f"{c}=COALESCE(excluded.{c}, data_resi.{c})"
                    if c in {
                        'created_by_user_id', 'created_by_username', 'created_by_name',
                        'updated_by_user_id', 'updated_by_username', 'updated_by_name',
                    }
                    else f"{c}=excluded.{c}"
                )
                for c in columns if c != 'no_resi'
            )}
        """,
        values,
    )


def _apply_remote_detail(conn, payload: Dict[str, Any], operation: str) -> None:
    sync_id = str(payload.get("sync_id") or "").strip()
    if not sync_id:
        raise ValueError("Perubahan detail dari server tidak memiliki sync_id.")

    if operation == "DELETE":
        conn.execute(
            "DELETE FROM data_resi_detail WHERE sync_id = ?",
            (sync_id,),
        )
        return

    existing = conn.execute(
        "SELECT id_detail FROM data_resi_detail WHERE sync_id = ? LIMIT 1",
        (sync_id,),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE data_resi_detail
            SET no_resi=?, urutan=?, nama_barang=?, koli=?, berat=?, cbm=?,
                created_at=?, updated_at=?, deleted_at=?,
                created_by_user_id=?, created_by_username=?, created_by_name=?,
                updated_by_user_id=?, updated_by_username=?, updated_by_name=?
            WHERE sync_id=?
            """,
            (
                payload.get("no_resi"), payload.get("urutan"), payload.get("nama_barang"),
                payload.get("koli"), payload.get("berat", 0), payload.get("cbm", 0),
                payload.get("created_at"), payload.get("updated_at"), payload.get("deleted_at"),
                payload.get("created_by_user_id"), payload.get("created_by_username"), payload.get("created_by_name"),
                payload.get("updated_by_user_id"), payload.get("updated_by_username"), payload.get("updated_by_name"),
                sync_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO data_resi_detail
            (no_resi, urutan, nama_barang, koli, berat, cbm, created_at, updated_at, sync_id, deleted_at,
             created_by_user_id, created_by_username, created_by_name,
             updated_by_user_id, updated_by_username, updated_by_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.get("no_resi"), payload.get("urutan"), payload.get("nama_barang"),
                payload.get("koli"), payload.get("berat", 0), payload.get("cbm", 0),
                payload.get("created_at"), payload.get("updated_at"), sync_id, payload.get("deleted_at"),
                payload.get("created_by_user_id"), payload.get("created_by_username"), payload.get("created_by_name"),
                payload.get("updated_by_user_id"), payload.get("updated_by_username"), payload.get("updated_by_name"),
            ),
        )


def _apply_remote_numbering(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    sid = str(payload.get("sync_id") or "").strip()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    doc = str(payload.get("document_type") or "").strip().upper()
    if not sid or not branch or not doc:
        return False
    if not _ensure_local_branch_dependency(conn, branch):
        logger.warning("[SYNC] numbering_settings/%s ditahan: cabang %s belum tersedia lokal.", sid, branch)
        return False
    local = conn.execute("SELECT updated_at FROM numbering_settings WHERE sync_id=? LIMIT 1", (sid,)).fetchone()
    if not force and local and _parse_dt(local[0]) and _parse_dt(payload.get("updated_at")) and _parse_dt(payload.get("updated_at")) <= _parse_dt(local[0]):
        return False
    conn.execute("""
        INSERT INTO numbering_settings(kode_cabang,document_type,format_template,starting_count,current_count,padding,reset_rule,aktif,sync_id,created_at,updated_at,deleted_at,
                                       created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(kode_cabang,document_type) DO UPDATE SET
          format_template=excluded.format_template, starting_count=excluded.starting_count, current_count=excluded.current_count,
          padding=excluded.padding, reset_rule=excluded.reset_rule, aktif=excluded.aktif, sync_id=excluded.sync_id,
          created_at=excluded.created_at, updated_at=excluded.updated_at, deleted_at=excluded.deleted_at,
          created_by_user_id=excluded.created_by_user_id, created_by_username=excluded.created_by_username, created_by_name=excluded.created_by_name,
          updated_by_user_id=excluded.updated_by_user_id, updated_by_username=excluded.updated_by_username, updated_by_name=excluded.updated_by_name
    """, (branch,doc,str(payload.get("format_template") or "{SEQ}"),_to_int(payload.get("starting_count"),1),_to_int(payload.get("current_count"),0),_to_int(payload.get("padding"),5),str(payload.get("reset_rule") or "NONE"),1 if payload.get("aktif",True) else 0,sid,payload.get("created_at"),payload.get("updated_at"),payload.get("deleted_at"),
           payload.get("created_by_user_id"),payload.get("created_by_username"),payload.get("created_by_name"),payload.get("updated_by_user_id"),payload.get("updated_by_username"),payload.get("updated_by_name")))
    return True


def _apply_remote_numbering_counter(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    """Terapkan counter server tanpa pernah menurunkan sequence lokal.

    Counter diidentifikasi oleh business key (kode_cabang, document_type,
    series_code), bukan sync_id saja. Ini penting karena DB lokal baru/seed lama
    dapat memiliki UUID berbeda dari counter resmi di Supabase.

    Untuk counter berlaku aturan khusus: current_count dan starting_count
    monotonic. Timestamp bukan alasan untuk menolak snapshot server ketika local
    row baru saja dibuat. Jika server=18023 dan local=0, local menjadi 18023.
    Jika local sudah 18025 karena offline, angka 18025 dipertahankan dan akan
    dipush kembali sebagai nilai yang lebih tinggi.
    """
    sid = str(payload.get("sync_id") or "").strip()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    doc = str(payload.get("document_type") or "").strip().upper()
    series = str(payload.get("series_code") or "").strip().upper()
    if not sid or not branch or not doc or not series:
        return False
    if not _ensure_local_branch_dependency(conn, branch):
        logger.warning(
            "[SYNC] numbering_counters/%s ditahan: cabang %s belum tersedia lokal.",
            sid, branch,
        )
        return False

    local = conn.execute(
        """
        SELECT starting_count, current_count, padding, aktif, sync_id, updated_at
        FROM numbering_counters
        WHERE kode_cabang=? AND document_type=? AND series_code=?
        LIMIT 1
        """,
        (branch, doc, series),
    ).fetchone()

    remote_start = _to_int(payload.get("starting_count"), 1)
    remote_current = _to_int(payload.get("current_count"), 0)
    remote_padding = max(1, _to_int(payload.get("padding"), 5))
    remote_aktif = 1 if payload.get("aktif", True) else 0

    local_start = _to_int(local[0], 0) if local else 0
    local_current = _to_int(local[1], 0) if local else 0
    local_padding = _to_int(local[2], 0) if local else 0
    local_aktif = _to_int(local[3], 0) if local else 0

    # Counter tidak pernah turun. Metadata non-sequence mengikuti server.
    starting_count = max(local_start, remote_start)
    current_count = max(local_current, remote_current)
    padding = remote_padding or local_padding or 5

    conn.execute(
        """
        INSERT INTO numbering_counters(
            kode_cabang,document_type,series_code,starting_count,current_count,padding,aktif,sync_id,created_at,updated_at,deleted_at,
            created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(kode_cabang,document_type,series_code) DO UPDATE SET
            starting_count=MAX(numbering_counters.starting_count, excluded.starting_count),
            current_count=MAX(numbering_counters.current_count, excluded.current_count),
            padding=excluded.padding,
            aktif=excluded.aktif,
            sync_id=excluded.sync_id,
            created_at=excluded.created_at,
            updated_at=excluded.updated_at,
            deleted_at=excluded.deleted_at,
            created_by_user_id=excluded.created_by_user_id,
            created_by_username=excluded.created_by_username,
            created_by_name=excluded.created_by_name,
            updated_by_user_id=excluded.updated_by_user_id,
            updated_by_username=excluded.updated_by_username,
            updated_by_name=excluded.updated_by_name
        """,
        (
            branch, doc, series, starting_count, current_count, padding, remote_aktif, sid,
            payload.get("created_at"), payload.get("updated_at"), payload.get("deleted_at"),
            payload.get("created_by_user_id"), payload.get("created_by_username"), payload.get("created_by_name"),
            payload.get("updated_by_user_id"), payload.get("updated_by_username"), payload.get("updated_by_name"),
        ),
    )

    if local is not None and (local_start != starting_count or local_current != current_count or local[4] != sid):
        logger.info(
            "[SYNC] numbering_counters %s/%s/%s: local=%s → server-baseline=%s (sid=%s)",
            branch, doc, series, local_current, current_count, sid,
        )
    return True


def _master_remote_is_newer(local_updated_at, remote_updated_at, force: bool) -> bool:
    if force:
        return True
    local_dt = _parse_dt(local_updated_at)
    remote_dt = _parse_dt(remote_updated_at)
    if local_dt is None or remote_dt is None:
        return True
    return remote_dt > local_dt


def _sqlite_master_upsert(conn, table_name, columns, values, conflict_columns, update_columns):
    """Safe local SQLite upsert with runtime column/value validation."""
    table = str(table_name or "").strip()
    columns = list(columns or [])
    values = tuple(values or ())
    if not table:
        raise ValueError("Nama tabel master kosong.")
    if len(columns) != len(values):
        raise RuntimeError(
            f"Internal sync SQL mismatch {table}: {len(values)} values untuk {len(columns)} kolom."
        )
    local_columns = {str(r[1]).strip() for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    missing = [c for c in columns if c not in local_columns]
    if missing:
        raise RuntimeError(
            f"Schema SQLite {table} belum lengkap; kolom hilang: {', '.join(missing)}"
        )
    if not conflict_columns:
        raise ValueError(f"Conflict target kosong untuk {table}.")
    placeholders = ",".join("?" for _ in columns)
    assignments = ",".join(f"{c}=excluded.{c}" for c in update_columns)
    sql = (
        f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders}) "
        f"ON CONFLICT({','.join(conflict_columns)}) DO UPDATE SET {assignments}"
    )
    conn.execute(sql, values)

def _apply_remote_master_penerima(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    sid = str(payload.get("sync_id") or "").strip()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    if not sid or not branch or not _ensure_local_branch_dependency(conn, branch):
        return False
    local = conn.execute("SELECT id_penerima, updated_at FROM master_penerima WHERE sync_id=? LIMIT 1", (sid,)).fetchone()
    if payload.get("deleted_at"):
        if local:
            conn.execute("DELETE FROM master_penerima WHERE sync_id=?", (sid,))
            return True
        return False
    if local and not _master_remote_is_newer(local[1], payload.get("updated_at"), force):
        return False
    name = str(payload.get("nama") or "").strip().upper()
    existing = conn.execute("SELECT id_penerima FROM master_penerima WHERE kode_cabang=? AND TRIM(UPPER(COALESCE(nama,'')))=TRIM(UPPER(?)) LIMIT 1", (branch, name)).fetchone()
    id_penerima = str(payload.get("id_penerima") or "").strip() or (local[0] if local else None) or f"CNE-{uuid.uuid4().hex[:12].upper()}"
    if existing and existing[0] != id_penerima:
        id_penerima = existing[0]
    columns = ["id_penerima","kode_cabang","nama","no_hp","alamat","kota","provinsi","total_transaksi","pembayaran","status_tagihan","sync_id","created_at","updated_at","deleted_at","created_by_user_id","created_by_username","created_by_name","updated_by_user_id","updated_by_username","updated_by_name","is_synced"]
    values = (id_penerima, branch, name, payload.get("no_hp"), payload.get("alamat"), payload.get("kota"), payload.get("provinsi"), _to_int(payload.get("total_transaksi"),0), str(payload.get("pembayaran") or "TF (INVOICE)").strip().upper().replace("TF / INVOICE", "TF (INVOICE)"), str(payload.get("status_tagihan") or "NORMAL"), sid, payload.get("created_at"), payload.get("updated_at"), payload.get("deleted_at"), payload.get("created_by_user_id"), payload.get("created_by_username"), payload.get("created_by_name"), payload.get("updated_by_user_id"), payload.get("updated_by_username"), payload.get("updated_by_name"), 1)
    _sqlite_master_upsert(conn,"master_penerima",columns,values,["id_penerima"],[c for c in columns if c != "id_penerima"])
    return True



def _apply_remote_master_pengirim(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    sid = str(payload.get("sync_id") or "").strip()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    if not sid or not branch or not _ensure_local_branch_dependency(conn, branch):
        return False
    local = conn.execute("SELECT id_pengirim, updated_at FROM master_pengirim WHERE sync_id=? LIMIT 1", (sid,)).fetchone()
    if payload.get("deleted_at"):
        if local:
            conn.execute("DELETE FROM master_pengirim WHERE sync_id=?", (sid,))
            return True
        return False
    if local and not _master_remote_is_newer(local[1], payload.get("updated_at"), force):
        return False
    name = str(payload.get("nama") or "").strip().upper()
    existing = conn.execute("SELECT id_pengirim FROM master_pengirim WHERE kode_cabang=? AND TRIM(UPPER(COALESCE(nama,'')))=TRIM(UPPER(?)) LIMIT 1", (branch, name)).fetchone()
    id_pengirim = str(payload.get("id_pengirim") or "").strip() or (local[0] if local else None) or f"SHP-{uuid.uuid4().hex[:12].upper()}"
    if existing and existing[0] != id_pengirim:
        id_pengirim = existing[0]
    columns=["id_pengirim","kode_cabang","nama","no_hp","alamat","kota","sync_id","created_at","updated_at","deleted_at","created_by_user_id","created_by_username","created_by_name","updated_by_user_id","updated_by_username","updated_by_name","is_synced"]
    values=(id_pengirim,branch,name,payload.get("no_hp"),payload.get("alamat"),payload.get("kota"),sid,payload.get("created_at"),payload.get("updated_at"),payload.get("deleted_at"),payload.get("created_by_user_id"),payload.get("created_by_username"),payload.get("created_by_name"),payload.get("updated_by_user_id"),payload.get("updated_by_username"),payload.get("updated_by_name"),1)
    _sqlite_master_upsert(conn,"master_pengirim",columns,values,["id_pengirim"],[c for c in columns if c != "id_pengirim"])
    return True



def _apply_remote_truk(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    sid=str(payload.get("sync_id") or "").strip(); branch=str(payload.get("kode_cabang") or "").strip().upper(); nopol=str(payload.get("no_polisi") or "").strip().upper()
    if not sid or not branch or not nopol or not _ensure_local_branch_dependency(conn, branch): return False
    local=conn.execute("SELECT updated_at FROM truk WHERE sync_id=? LIMIT 1",(sid,)).fetchone()
    if payload.get("deleted_at"):
        if local: conn.execute("DELETE FROM truk WHERE sync_id=?",(sid,)); return True
        return False
    if local and not _master_remote_is_newer(local[0],payload.get("updated_at"),force): return False
    columns=["kode_cabang","jenis_truk","no_polisi","nama_sopir","hp_sopir","ket_truk","foto_truk","sync_id","created_at","updated_at","deleted_at","created_by_user_id","created_by_username","created_by_name","updated_by_user_id","updated_by_username","updated_by_name","is_synced"]
    values=(branch,str(payload.get("jenis_truk") or ""),nopol,str(payload.get("nama_sopir") or ""),payload.get("hp_sopir"),payload.get("ket_truk"),payload.get("foto_truk"),sid,payload.get("created_at"),payload.get("updated_at"),payload.get("deleted_at"),payload.get("created_by_user_id"),payload.get("created_by_username"),payload.get("created_by_name"),payload.get("updated_by_user_id"),payload.get("updated_by_username"),payload.get("updated_by_name"),1)
    _sqlite_master_upsert(conn,"truk",columns,values,["kode_cabang","no_polisi"],[c for c in columns if c not in {"kode_cabang","no_polisi"}])
    return True



def _apply_remote_kapal(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    sid=str(payload.get("sync_id") or "").strip(); name=str(payload.get("nama_kapal") or "").strip().upper()
    if not sid or not name: return False
    local=conn.execute("SELECT updated_at FROM kapal WHERE sync_id=? LIMIT 1",(sid,)).fetchone()
    if payload.get("deleted_at"):
        if local: conn.execute("DELETE FROM kapal WHERE sync_id=?",(sid,)); return True
        return False
    if local and not _master_remote_is_newer(local[0],payload.get("updated_at"),force): return False
    columns=["nama_kapal","tujuan","ket_kapal","foto_kapal","sync_id","created_at","updated_at","deleted_at","created_by_user_id","created_by_username","created_by_name","updated_by_user_id","updated_by_username","updated_by_name","is_synced"]
    values=(name,payload.get("tujuan"),payload.get("ket_kapal"),payload.get("foto_kapal"),sid,payload.get("created_at"),payload.get("updated_at"),payload.get("deleted_at"),payload.get("created_by_user_id"),payload.get("created_by_username"),payload.get("created_by_name"),payload.get("updated_by_user_id"),payload.get("updated_by_username"),payload.get("updated_by_name"),1)
    _sqlite_master_upsert(conn,"kapal",columns,values,["nama_kapal"],[c for c in columns if c != "nama_kapal"])
    return True



def _apply_remote_buku_gudang(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    """Terapkan snapshot Buku Gudang berdasarkan sync_id yang stabil.

    ``id_gudang`` dibentuk dari nomor resi sehingga dapat berubah saat suffix
    pajak berubah. Karena itu, row yang sudah ada harus diperbarui berdasarkan
    ``sync_id``; UPSERT yang hanya menargetkan ``id_gudang`` akan mencoba INSERT
    dengan sync_id lama dan melanggar unique index lokal.
    """
    sid = str(payload.get("sync_id") or "").strip()
    gid = str(payload.get("id_gudang") or "").strip().upper()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    if not sid or not gid or not branch:
        return False
    if not _ensure_local_branch_dependency(conn, branch):
        logger.warning("[SYNC] buku_gudang/%s ditahan: cabang %s belum tersedia lokal.", sid, branch)
        return False

    local_by_sid = conn.execute(
        "SELECT id_gudang, updated_at FROM buku_gudang WHERE sync_id=? LIMIT 1",
        (sid,),
    ).fetchone()
    local_by_gid = conn.execute(
        "SELECT sync_id FROM buku_gudang WHERE id_gudang=? LIMIT 1",
        (gid,),
    ).fetchone()

    # Tombstone hanya boleh menghapus identitas yang cocok. Menghapus dengan
    # ``id_gudang OR sync_id`` dapat menghapus dua row berbeda saat cache lama
    # sudah memiliki pemetaan id_gudang/sync_id yang tidak konsisten.
    if payload.get("deleted_at"):
        if local_by_sid:
            conn.execute("DELETE FROM buku_gudang WHERE sync_id=?", (sid,))
        # Tombstone yang sudah tidak ada di cache tetap dianggap telah diterapkan.
        return True

    # Buku Gudang mempunyai relasi ke data_resi pada SQLite. Snapshot master
    # generik berjalan sebelum pull_server_changes(), sehingga row Buku Gudang
    # yang baru dibuat langsung di Supabase dapat tiba lebih dahulu daripada
    # parent Resinya. Tunda row ini tanpa memajukan cursor atau mematikan FK;
    # pull incremental akan menerapkannya setelah event data_resi masuk.
    parent_no_resi = str(payload.get("no_resi") or "").strip().upper()
    if parent_no_resi and not conn.execute(
        "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1",
        (parent_no_resi,),
    ).fetchone():
        logger.debug(
            "[SYNC] buku_gudang/%s ditunda: parent data_resi/%s belum tersedia lokal.",
            sid,
            parent_no_resi,
        )
        return False

    identity_changed = bool(
        local_by_sid and str(local_by_sid[0] or "").strip().upper() != gid
    )
    if (
        local_by_sid
        and not identity_changed
        and not _master_remote_is_newer(local_by_sid[1], payload.get("updated_at"), force)
    ):
        return False

    # Jika id_gudang tujuan masih ditempati sync_id lain, itu adalah row cache
    # yang tertinggal dari pemetaan sebelumnya karena PK id_gudang unik di server.
    # Hapus hanya bila row tersebut tidak punya perubahan lokal/conflict pending.
    if local_by_gid and str(local_by_gid[0] or "").strip() != sid:
        occupying_sid = str(local_by_gid[0] or "").strip()
        if occupying_sid and _local_has_pending_or_conflict(
            conn, "buku_gudang", occupying_sid
        ):
            logger.warning(
                "[SYNC] buku_gudang/%s ditahan: id_gudang %s ditempati row %s "
                "yang masih memiliki perubahan/conflict lokal.",
                sid, gid, occupying_sid,
            )
            return False
        conn.execute(
            "DELETE FROM buku_gudang WHERE id_gudang=? AND COALESCE(sync_id, '')=?",
            (gid, occupying_sid),
        )

    columns = [
        "id_gudang", "kode_cabang", "tanggal", "no_resi", "jenis", "status_resi",
        "sync_id", "created_at", "updated_at", "deleted_at",
        "created_by_user_id", "created_by_username", "created_by_name",
        "updated_by_user_id", "updated_by_username", "updated_by_name", "is_synced",
    ]
    values = (
        gid,
        branch,
        payload.get("tanggal"),
        str(payload.get("no_resi") or "").strip().upper() or None,
        payload.get("jenis"),
        payload.get("status_resi"),
        sid,
        payload.get("created_at"),
        payload.get("updated_at"),
        payload.get("deleted_at"),
        payload.get("created_by_user_id"),
        payload.get("created_by_username"),
        payload.get("created_by_name"),
        payload.get("updated_by_user_id"),
        payload.get("updated_by_username"),
        payload.get("updated_by_name"),
        1,
    )

    if local_by_sid:
        # Update tepat pada row canonical: sync_id dipakai sebagai identitas
        # lintas perangkat, sementara id_gudang boleh berubah mengikuti no_resi.
        assignments = ", ".join(f"{column}=?" for column in columns)
        conn.execute(
            f"UPDATE buku_gudang SET {assignments} WHERE sync_id=?",
            values + (sid,),
        )
    else:
        _sqlite_master_upsert(
            conn,
            "buku_gudang",
            columns,
            values,
            ["id_gudang"],
            [column for column in columns if column != "id_gudang"],
        )
    return True



def _apply_remote_manifest(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    """Apply server Manifest header; note_manifest is not data_resi.ket_manifest."""
    sid = str(payload.get("sync_id") or "").strip()
    manifest_id = str(payload.get("id_manifest") or "").strip().upper()
    branch = str(payload.get("kode_cabang") or "").strip().upper()
    if not sid or not manifest_id or not branch:
        return False

    local = conn.execute(
        "SELECT id_manifest, kode_cabang, updated_at, sync_id FROM manifest "
        "WHERE sync_id=? OR id_manifest=? LIMIT 1", (sid, manifest_id)
    ).fetchone()
    if payload.get("deleted_at"):
        if local:
            conn.execute("DELETE FROM manifest WHERE sync_id=? OR id_manifest=?", (sid, manifest_id))
            return True
        return False

    if not _ensure_local_branch_dependency(conn, branch):
        logger.warning("[SYNC] manifest/%s ditahan: cabang %s belum tersedia lokal.", sid, branch)
        return False

    identity_changed = bool(local and str(local[3] or "").strip() != sid)
    if local and not identity_changed and not _master_remote_is_newer(
        local[2], payload.get("updated_at"), force
    ):
        return False

    columns = [
        "id_manifest", "kode_cabang", "tanggal", "no_polisi", "nama_sopir",
        "nama_kapal", "note_manifest", "status_manifest", "sync_id", "created_at",
        "updated_at", "deleted_at", "created_by_user_id", "created_by_username",
        "created_by_name", "updated_by_user_id", "updated_by_username",
        "updated_by_name", "is_synced",
    ]
    values = (
        manifest_id, branch, payload.get("tanggal"), payload.get("no_polisi"),
        payload.get("nama_sopir"), payload.get("nama_kapal"), payload.get("note_manifest"),
        payload.get("status_manifest"), sid, payload.get("created_at"), payload.get("updated_at"),
        payload.get("deleted_at"), payload.get("created_by_user_id"),
        payload.get("created_by_username"), payload.get("created_by_name"),
        payload.get("updated_by_user_id"), payload.get("updated_by_username"),
        payload.get("updated_by_name"), 1,
    )
    _sqlite_master_upsert(
        conn, "manifest", columns, values, ["id_manifest"],
        [column for column in columns if column != "id_manifest"],
    )
    return True


def _delete_local_manifest(conn, payload: Dict[str, Any], record_key: str = "") -> None:
    sid = str(payload.get("sync_id") or record_key or "").strip()
    manifest_id = str(payload.get("id_manifest") or "").strip().upper()
    if sid and manifest_id:
        conn.execute("DELETE FROM manifest WHERE sync_id=? OR id_manifest=?", (sid, manifest_id))
    elif sid:
        conn.execute("DELETE FROM manifest WHERE sync_id=?", (sid,))
    elif manifest_id:
        conn.execute("DELETE FROM manifest WHERE id_manifest=?", (manifest_id,))


def _ensure_buku_gudang_local_schema(conn) -> None:
    """Pastikan schema Buku Gudang tersedia sebelum sync menyentuh row lokal.

    Ini sengaja berada di sync_service sebagai safety net. Bila aplikasi startup
    menjalankan worker sync lebih cepat daripada bootstrap/migration database,
    pull tidak boleh langsung gagal hanya karena kolom sync_id belum ada.
    """
    table = "buku_gudang"
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table,),
    ).fetchone()
    if not exists:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS buku_gudang (
                id_gudang TEXT PRIMARY KEY,
                kode_cabang TEXT NOT NULL,
                tanggal DATE,
                no_resi TEXT,
                jenis TEXT,
                status_resi TEXT,
                is_synced INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                sync_id TEXT,
                deleted_at TEXT,
                created_by_user_id TEXT,
                created_by_username TEXT,
                created_by_name TEXT,
                updated_by_user_id TEXT,
                updated_by_username TEXT,
                updated_by_name TEXT
            )
        """)

    actual = {
        str(row[1]).strip()
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    additions = {
        "sync_id": "TEXT",
        "deleted_at": "TEXT",
        "created_by_user_id": "TEXT",
        "created_by_username": "TEXT",
        "created_by_name": "TEXT",
        "updated_by_user_id": "TEXT",
        "updated_by_username": "TEXT",
        "updated_by_name": "TEXT",
    }
    for column, ddl in additions.items():
        if column not in actual:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # Backfill identity for legacy/local rows exactly once.
    rows = conn.execute(
        f"SELECT rowid FROM {table} WHERE sync_id IS NULL OR TRIM(sync_id) = ''"
    ).fetchall()
    for (rowid,) in rows:
        conn.execute(
            f"UPDATE {table} SET sync_id=? WHERE rowid=?",
            (str(uuid.uuid4()), rowid),
        )

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_buku_gudang_sync_id "
        "ON buku_gudang(sync_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_buku_gudang_cabang_sync "
        "ON buku_gudang(kode_cabang, sync_id)"
    )

    # Pastikan infra outbox tersedia even bila DB bootstrap terlewat.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            record_key TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('INSERT','UPDATE','DELETE')),
            payload_json TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            status TEXT NOT NULL DEFAULT 'PENDING',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_control (
            id INTEGER PRIMARY KEY CHECK(id=1),
            suppress_outbox INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("INSERT OR IGNORE INTO sync_control(id,suppress_outbox) VALUES(1,0)")

    payload_new = "json_object(" + ", ".join([
        "'id_gudang', NEW.id_gudang",
        "'kode_cabang', NEW.kode_cabang",
        "'tanggal', NEW.tanggal",
        "'no_resi', NEW.no_resi",
        "'jenis', NEW.jenis",
        "'status_resi', NEW.status_resi",
        "'sync_id', NEW.sync_id",
        "'created_at', NEW.created_at",
        "'updated_at', NEW.updated_at",
        "'deleted_at', NEW.deleted_at",
        "'created_by_user_id', NEW.created_by_user_id",
        "'created_by_username', NEW.created_by_username",
        "'created_by_name', NEW.created_by_name",
        "'updated_by_user_id', NEW.updated_by_user_id",
        "'updated_by_username', NEW.updated_by_username",
        "'updated_by_name', NEW.updated_by_name",
    ]) + ")"
    payload_old = payload_new.replace("NEW.", "OLD.")

    changed = " OR ".join(
        f"NEW.{c} IS NOT OLD.{c}" for c in (
            "id_gudang", "kode_cabang", "tanggal", "no_resi", "jenis",
            "status_resi", "sync_id", "created_at", "deleted_at",
            "created_by_user_id", "created_by_username", "created_by_name",
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        )
    )

    # Buat trigger hanya jika belum ada atau definisinya berubah. _connect()
    # dipakai oleh banyak jalur sync; DROP/CREATE setiap koneksi menaikkan
    # schema_version SQLite dan menambah penulisan schema yang tidak perlu.
    trigger_definitions = {
        "trg_local_buku_gudang_outbox_insert": f"""
            CREATE TRIGGER trg_local_buku_gudang_outbox_insert
            AFTER INSERT ON buku_gudang
            WHEN COALESCE((SELECT suppress_outbox FROM sync_control WHERE id=1),0)=0
            BEGIN
                INSERT INTO sync_outbox(table_name,record_key,operation,payload_json)
                VALUES('buku_gudang',NEW.sync_id,'INSERT',{payload_new});
            END
        """,
        "trg_local_buku_gudang_outbox_update": f"""
            CREATE TRIGGER trg_local_buku_gudang_outbox_update
            AFTER UPDATE ON buku_gudang
            WHEN COALESCE((SELECT suppress_outbox FROM sync_control WHERE id=1),0)=0
             AND ({changed})
            BEGIN
                INSERT INTO sync_outbox(table_name,record_key,operation,payload_json)
                VALUES('buku_gudang',NEW.sync_id,'UPDATE',{payload_new});
            END
        """,
        "trg_local_buku_gudang_outbox_delete": f"""
            CREATE TRIGGER trg_local_buku_gudang_outbox_delete
            AFTER DELETE ON buku_gudang
            WHEN COALESCE((SELECT suppress_outbox FROM sync_control WHERE id=1),0)=0
            BEGIN
                INSERT INTO sync_outbox(table_name,record_key,operation,payload_json)
                VALUES('buku_gudang',OLD.sync_id,'DELETE',{payload_old});
            END
        """,
    }

    trigger_names = tuple(trigger_definitions)
    placeholders = ",".join("?" for _ in trigger_names)
    existing_triggers = {
        str(name): sql
        for name, sql in conn.execute(
            f"SELECT name, sql FROM sqlite_master "
            f"WHERE type='trigger' AND name IN ({placeholders})",
            trigger_names,
        ).fetchall()
    }

    def _normalize_trigger_sql(sql: str) -> str:
        return " ".join(str(sql or "").strip().rstrip(";").split()).casefold()

    for name, definition in trigger_definitions.items():
        current_definition = existing_triggers.get(name)
        if current_definition and (
            _normalize_trigger_sql(current_definition)
            == _normalize_trigger_sql(definition)
        ):
            continue
        if current_definition:
            # Hanya trigger yang definisinya berbeda yang diperbarui.
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(definition)
    conn.commit()


def _validate_local_master_sync_schema(conn):
    expected={
        "master_penerima":{"id_penerima","kode_cabang","nama","sync_id","updated_at","deleted_at"},
        "master_pengirim":{"id_pengirim","kode_cabang","nama","sync_id","updated_at","deleted_at"},
        "truk":{"kode_cabang","no_polisi","sync_id","updated_at","deleted_at"},
        "kapal":{"nama_kapal","sync_id","updated_at","deleted_at"},
        "buku_gudang":{"id_gudang","kode_cabang","no_resi","sync_id","updated_at","deleted_at"},
        "manifest":{"id_manifest","kode_cabang","sync_id","updated_at","deleted_at","note_manifest"},
    }
    for table, required in expected.items():
        actual={str(r[1]).strip() for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing=sorted(required-actual)
        if missing:
            raise RuntimeError(f"Schema SQLite {table} belum siap untuk sync; kolom hilang: {', '.join(missing)}")


def sync_generic_masters() -> Dict[str, int]:
    if not _session_ready():
        return {
            "numbering": 0, "numbering_counters": 0,
            "master_penerima": 0, "master_pengirim": 0, "truk": 0, "kapal": 0, "manifest": 0,
        }

    numbering = _fetch_all(
        "numbering_settings",
        columns="kode_cabang,document_type,format_template,starting_count,current_count,padding,reset_rule,aktif,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )
    counters = _fetch_all(
        "numbering_counters",
        columns="kode_cabang,document_type,series_code,starting_count,current_count,padding,aktif,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=1000,
    )
    penerima = _fetch_all(
        "master_penerima",
        columns="id_penerima,kode_cabang,nama,no_hp,alamat,kota,provinsi,total_transaksi,pembayaran,status_tagihan,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )
    pengirim = _fetch_all(
        "master_pengirim",
        columns="id_pengirim,kode_cabang,nama,no_hp,alamat,kota,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )
    truk = _fetch_all(
        "truk",
        columns="kode_cabang,jenis_truk,no_polisi,nama_sopir,hp_sopir,ket_truk,foto_truk,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )
    kapal = _fetch_all(
        "kapal",
        columns="nama_kapal,tujuan,ket_kapal,foto_kapal,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )
    manifest_rows = _fetch_all(
        "manifest",
        columns="id_manifest,kode_cabang,tanggal,no_polisi,nama_sopir,nama_kapal,note_manifest,status_manifest,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )

    conn = _connect()
    _ensure_buku_gudang_local_schema(conn)
    # buku_gudang ditarik satu kali bersama snapshot operasional, bukan di sini.
    counts = {"numbering": 0, "numbering_counters": 0, "master_penerima": 0, "master_pengirim": 0, "truk": 0, "kapal": 0, "buku_gudang": 0, "manifest": 0}
    try:
        _set_suppress(conn, True)
        repaired = _repair_unqueued_local_sync_rows(conn, {
            "master_penerima": penerima,
            "master_pengirim": pengirim,
            "truk": truk,
            "kapal": kapal,
            "manifest": manifest_rows,
        })
        if repaired["queued"] or repaired["conflicts"]:
            logger.warning(
                "[SYNC] Pemulihan outbox legacy master: queued=%s, marked_synced=%s, conflicts=%s",
                repaired["queued"], repaired["marked_synced"], repaired["conflicts"],
            )
        for row in numbering:
            if _apply_remote_numbering(conn, row, force=False): counts["numbering"] += 1
        for row in counters:
            if _apply_remote_numbering_counter(conn, row, force=False): counts["numbering_counters"] += 1
        for row in penerima:
            key = str(row.get("sync_id") or "").strip()
            if key and _local_has_pending_or_conflict(conn, "master_penerima", key):
                continue
            if _apply_remote_master_penerima(conn, row, force=False): counts["master_penerima"] += 1
        for row in pengirim:
            key = str(row.get("sync_id") or "").strip()
            if key and _local_has_pending_or_conflict(conn, "master_pengirim", key):
                continue
            if _apply_remote_master_pengirim(conn, row, force=False): counts["master_pengirim"] += 1
        for row in truk:
            key = str(row.get("sync_id") or "").strip()
            if key and _local_has_pending_or_conflict(conn, "truk", key):
                continue
            if _apply_remote_truk(conn, row, force=False): counts["truk"] += 1
        for row in kapal:
            key = str(row.get("sync_id") or "").strip()
            if key and _local_has_pending_or_conflict(conn, "kapal", key):
                continue
            if _apply_remote_kapal(conn, row, force=False): counts["kapal"] += 1
        for row in manifest_rows:
            key = str(row.get("sync_id") or "").strip()
            local_key = _manifest_local_key_by_id(conn, row)
            if (
                (key and _local_has_pending_or_conflict(conn, "manifest", key))
                or (local_key and _local_has_pending_or_conflict(conn, "manifest", local_key))
            ):
                continue
            if _apply_remote_manifest(conn, row, force=False): counts["manifest"] += 1

        # Supabase authoritative: row master/config yang sudah hilang di server
        # ikut dihapus dari cache lokal, kecuali perubahan offline masih pending
        # atau sedang conflict.
        for table_name, rows in (
            ("numbering_settings", numbering),
            ("numbering_counters", counters),
            ("master_penerima", penerima),
            ("master_pengirim", pengirim),
            ("truk", truk),
            ("kapal", kapal),
            ("manifest", manifest_rows),
        ):
            _reconcile_authoritative_table(conn, table_name, rows)

        _set_suppress(conn, False)
        conn.commit()
        return counts
    except Exception:
        _set_suppress(conn, False)
        conn.rollback()
        raise
    finally:
        conn.close()


def _resolve_superseded_buku_gudang_conflicts(conn) -> int:
    """Resolve stale Buku Gudang conflicts only when a newer push succeeded.

    Conflict payloads are historical snapshots. If the current local row is
    marked synced, a later outbox event succeeded, there are no newer pending
    changes, and the current live Supabase row has the same business state, the
    older conflict is superseded. Preserve audit/conflict rows but mark them
    RESOLVED; never use the historical remote_payload as the source of truth.
    """
    open_rows = conn.execute(
        """
        SELECT record_key FROM sync_conflicts
        WHERE table_name = 'buku_gudang' AND status = 'OPEN'
        UNION
        SELECT record_key FROM sync_outbox
        WHERE table_name = 'buku_gudang' AND status = 'CONFLICT'
        ORDER BY record_key
        """
    ).fetchall()

    healed = 0
    local_columns = {
        str(row[1]).strip()
        for row in conn.execute("PRAGMA table_info(buku_gudang)").fetchall()
    }
    if not {"sync_id", "is_synced"}.issubset(local_columns):
        return 0

    for (record_key_raw,) in open_rows:
        sync_id = str(record_key_raw or "").strip()
        if not sync_id:
            continue

        local = _local_row_json(conn, "buku_gudang", "sync_id = ?", (sync_id,))
        if not local or int(local.get("is_synced") or 0) != 1:
            continue

        success_row = conn.execute(
            """
            SELECT MAX(id) FROM sync_outbox
            WHERE table_name = 'buku_gudang' AND record_key = ? AND status = 'SYNCED'
            """,
            (sync_id,),
        ).fetchone()
        latest_success_id = int(success_row[0] or 0) if success_row else 0
        if not latest_success_id:
            # No confirmed successful push means historical conflict cannot be
            # safely inferred as resolved from the local cache alone.
            continue

        conflict_row = conn.execute(
            """
            SELECT MAX(id) FROM sync_outbox
            WHERE table_name = 'buku_gudang' AND record_key = ? AND status = 'CONFLICT'
            """,
            (sync_id,),
        ).fetchone()
        latest_conflict_id = int(conflict_row[0] or 0) if conflict_row else 0
        if latest_conflict_id >= latest_success_id:
            continue

        newer_unsettled = conn.execute(
            """
            SELECT 1 FROM sync_outbox
            WHERE table_name = 'buku_gudang' AND record_key = ?
              AND status IN ('PENDING', 'CONFLICT') AND id > ?
            LIMIT 1
            """,
            (sync_id, latest_success_id),
        ).fetchone()
        if newer_unsettled:
            continue

        try:
            remote = _server_buku_gudang_by_sync_id(sync_id)
        except Exception as exc:
            logger.debug(
                "[SYNC] Belum bisa merekonsiliasi konflik Buku Gudang %s; pembacaan server gagal: %s",
                sync_id, exc,
            )
            continue
        if not isinstance(remote, dict) or not remote:
            continue
        if not _same_buku_gudang_business_state(local, remote):
            continue

        # The latest successful event is newer than all conflicted outbox events
        # and live server state now matches. Retain queue/history rows for audit.
        conn.execute(
            """
            UPDATE sync_outbox
            SET status = 'SYNCED', last_error = NULL
            WHERE table_name = 'buku_gudang' AND record_key = ?
              AND status = 'CONFLICT' AND id < ?
            """,
            (sync_id, latest_success_id),
        )
        conn.execute(
            """
            UPDATE sync_conflicts
            SET status = 'RESOLVED'
            WHERE table_name = 'buku_gudang' AND record_key = ? AND status = 'OPEN'
            """,
            (sync_id,),
        )
        healed += 1

    if healed:
        logger.info(
            "[SYNC] Menutup %s konflik Buku Gudang lama setelah push sukses terbaru "
            "dan state bisnis cocok dengan Supabase; histori konflik dipertahankan.",
            healed,
        )
    return healed


def _resolve_superseded_data_resi_conflicts(conn) -> int:
    """Resolve stale Resi conflicts only after comparing against live Supabase state.

    A conflict's remote_payload is a historical snapshot; it may be older than a
    later successful edit. This routine checks the CURRENT server row rather than
    trusting the stored snapshot and compares the complete business state before
    changing only sync metadata plus queue/history status.

    A later successful outbox event is sufficient evidence that a local edit was
    superseded. A synchronized local row with no pending/conflicted outbox is also
    safe to reconcile, but only when every business field matches the live server.
    If the live server cannot be read, is deleted, or differs in any business
    field, the conflict is left untouched.
    """
    open_rows = conn.execute(
        """
        SELECT record_key FROM sync_conflicts
        WHERE table_name = 'data_resi' AND status = 'OPEN'
        UNION
        SELECT record_key FROM sync_outbox
        WHERE table_name = 'data_resi' AND status = 'CONFLICT'
        ORDER BY record_key
        """
    ).fetchall()

    # Compare the full Resi business state, not just Manifest fields. Revision,
    # timestamps and actor metadata are synchronization/audit metadata and are
    # reconciled only after the business values are proven equal.
    compare_fields = (
        "no_resi", "kode_cabang", "tanggal_masuk", "tanggal_keluar",
        "pengirim", "hp_pengirim", "alamat_pengirim", "kota_asal",
        "penerima", "hp_penerima", "alamat_penerima", "kota_tujuan",
        "nama_barang", "koli", "berat", "cbm", "ongkir_per_kg",
        "ongkir_per_cbm", "subtotal_ongkir", "jenis_pajak", "total_ongkir",
        "pembayaran", "status_resi", "foto_bukti", "truk",
        "ket_buku_gudang", "no_manifest", "ket_manifest", "rincian_json",
        "deleted_at",
    )
    upper_fields = {"no_resi", "kode_cabang", "status_resi", "no_manifest"}
    integer_fields = {"koli", "ongkir_per_kg", "ongkir_per_cbm", "subtotal_ongkir", "total_ongkir"}
    float_fields = {"berat", "cbm"}

    def normalize(field, value):
        if value is None or value == "":
            return None
        if field in integer_fields:
            try:
                return int(float(value))
            except (TypeError, ValueError):
                return str(value).strip()
        if field in float_fields:
            try:
                # Round insignificant SQLite/Postgres float representation drift.
                return round(float(value), 8)
            except (TypeError, ValueError):
                return str(value).strip()
        if field == "rincian_json":
            try:
                parsed = json.loads(value) if isinstance(value, str) else value
                return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError, json.JSONDecodeError):
                return str(value).strip()
        text = str(value).strip()
        return text.upper() if field in upper_fields else text

    healed = 0
    local_columns = {
        str(row[1]).strip()
        for row in conn.execute("PRAGMA table_info(data_resi)").fetchall()
    }

    for (record_key_raw,) in open_rows:
        record_key = str(record_key_raw or "").strip().upper()
        if not record_key:
            continue

        local = _local_row_json(conn, "data_resi", "UPPER(no_resi) = ?", (record_key,))
        if not local or int(local.get("is_synced") or 0) != 1:
            continue

        local_sid = str(local.get("sync_id") or "").strip()
        if not local_sid:
            continue

        success_row = conn.execute(
            """
            SELECT MAX(id) FROM sync_outbox
            WHERE table_name = 'data_resi' AND record_key = ? AND status = 'SYNCED'
            """,
            (record_key,),
        ).fetchone()
        latest_success_id = int(success_row[0] or 0) if success_row else 0

        if latest_success_id:
            conflict_row = conn.execute(
                """
                SELECT MAX(id) FROM sync_outbox
                WHERE table_name = 'data_resi' AND record_key = ? AND status = 'CONFLICT'
                """,
                (record_key,),
            ).fetchone()
            latest_conflict_id = int(conflict_row[0] or 0) if conflict_row else 0
            if latest_conflict_id >= latest_success_id:
                continue

            newer_local_change = conn.execute(
                """
                SELECT 1 FROM sync_outbox
                WHERE table_name = 'data_resi' AND record_key = ?
                  AND status IN ('PENDING', 'CONFLICT') AND id > ?
                LIMIT 1
                """,
                (record_key, latest_success_id),
            ).fetchone()
            if newer_local_change:
                continue
        else:
            # Legacy pull-only conflict: local row is marked synced but no outbox
            # history exists (for example, an older initial sync). It can only be
            # closed if there is absolutely no outstanding local operation and
            # the full business payload matches the live server below.
            outstanding = conn.execute(
                """
                SELECT 1 FROM sync_outbox
                WHERE table_name='data_resi' AND record_key=?
                  AND status IN ('PENDING','CONFLICT')
                LIMIT 1
                """,
                (record_key,),
            ).fetchone()
            if outstanding:
                continue

        # Read the live row from Supabase. A stale sync_conflicts.remote_payload
        # is intentionally not used here because a later successful push can
        # legitimately supersede it.
        try:
            remote = _server_resi_row(local_sid)
        except Exception as exc:
            logger.debug(
                "[SYNC] Belum bisa merekonsiliasi konflik Resi %s; pembacaan server gagal: %s",
                record_key, exc,
            )
            continue
        if not isinstance(remote, dict) or not remote or remote.get("deleted_at"):
            continue
        if str(remote.get("sync_id") or "").strip() != local_sid:
            continue
        if any(
            field not in remote
            or normalize(field, local.get(field)) != normalize(field, remote.get(field))
            for field in compare_fields
        ):
            continue

        # Business state matches the CURRENT server row. Align only sync/audit
        # metadata so the next edit starts from the server's canonical revision.
        metadata = {}
        for field in (
            "revision", "updated_at", "deleted_at",
            "created_by_user_id", "created_by_username", "created_by_name",
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        ):
            if field in local_columns and field in remote:
                value = remote.get(field)
                if field == "revision" and value is not None:
                    value = _to_int(value, 0)
                if field.startswith("created_by_") and value in (None, ""):
                    # Keep a non-empty immutable local creator if legacy server
                    # metadata is blank; do not erase attribution during repair.
                    continue
                metadata[field] = value
        if "is_synced" in local_columns:
            metadata["is_synced"] = 1

        if metadata:
            suppress_row = conn.execute(
                "SELECT suppress_outbox FROM sync_control WHERE id = 1 LIMIT 1"
            ).fetchone()
            was_suppressed = bool(suppress_row[0]) if suppress_row else False
            if not was_suppressed:
                _set_suppress(conn, True)
            try:
                assignments = ", ".join(f'"{field}" = ?' for field in metadata)
                conn.execute(
                    f"UPDATE data_resi SET {assignments} WHERE UPPER(no_resi) = ?",
                    (*metadata.values(), record_key),
                )
            finally:
                if not was_suppressed:
                    _set_suppress(conn, False)

        # Mark only older conflict outbox entries as superseded by this successful
        # push. Keep rows and conflict JSON for audit; do not delete queue history.
        conn.execute(
            """
            UPDATE sync_outbox
            SET status = 'SYNCED', last_error = NULL
            WHERE table_name = 'data_resi' AND record_key = ?
              AND status = 'CONFLICT' AND id < ?
            """,
            (record_key, latest_success_id),
        )
        conn.execute(
            """
            UPDATE sync_conflicts
            SET status = 'RESOLVED'
            WHERE table_name = 'data_resi' AND record_key = ? AND status = 'OPEN'
            """,
            (record_key,),
        )
        healed += 1

    if healed:
        logger.info(
            "[SYNC] Menutup %s konflik Resi lama setelah state bisnis cocok dengan kondisi Supabase terbaru; "
            "histori konflik dipertahankan.",
            healed,
        )
    return healed


def pull_server_changes(limit: int = BATCH_SIZE) -> int:
    if not _session_ready():
        return 0

    conn = _connect()
    diterapkan = 0
    try:
        _ensure_buku_gudang_local_schema(conn)
        _validate_local_master_sync_schema(conn)
        # Resolve stale conflicts only after a newer successful push exists and
        # the current live server business state matches the local row.
        _resolve_superseded_buku_gudang_conflicts(conn)
        _resolve_superseded_data_resi_conflicts(conn)
        conn.commit()
        cursor = int(_get_state(conn, "last_server_change_id", "0") or 0)
        response = (
            supabase
            .table("sync_changes")
            .select("id,event_id,table_name,record_sync_id,operation,row_data,changed_at")
            .gt("id", cursor)
            .in_("table_name", [
                "data_resi", "data_resi_detail", "numbering_settings", "numbering_counters",
                "cabang_wilayah", "master_penerima", "master_pengirim", "truk", "kapal", "buku_gudang", "manifest",
                "invoice_workbook", "invoice_header", "invoice_detail", "invoice_payment", "invoice_resi"
            ])
            .order("id", desc=False)
            .limit(int(limit))
            .execute()
        )
        events = response.data or []

        for event in events:
            event_id = str(event.get("event_id") or "")
            table_name = str(event.get("table_name") or "").strip()
            operation = str(event.get("operation") or "").strip().upper()
            payload = event.get("row_data")
            if table_name not in TABLES or not isinstance(payload, dict):
                _set_state(conn, "last_server_change_id", event.get("id", cursor))
                conn.commit()
                continue

            record_key = _record_key_from_remote(table_name, payload)
            if not record_key:
                _set_state(conn, "last_server_change_id", event.get("id", cursor))
                conn.commit()
                continue

            manifest_local_key = (
                _manifest_local_key_by_id(conn, payload)
                if table_name == "manifest" else ""
            )
            # Konflik PULL Invoice lama bersifat self-locking: setiap event baru
            # akan kembali ditolak selama record OPEN masih ada. Tutup hanya
            # konflik PULL lama ketika tidak ada outbox lokal tertunda dan row
            # bisnis lokal identik dengan payload server terbaru. Konflik PUSH
            # tetap dibiarkan untuk rekonsiliasi manual.
            if table_name in _INVOICE_SYNC_TABLES and operation != "DELETE" and not payload.get("deleted_at"):
                try:
                    resolved_invoice_conflicts = _resolve_matching_invoice_pull_conflicts(
                        conn, table_name, record_key, payload
                    )
                    if resolved_invoice_conflicts:
                        logger.info(
                            "[SYNC] Menutup %s konflik PULL Invoice lama untuk %s/%s; "
                            "data bisnis lokal sama dengan snapshot server terbaru.",
                            resolved_invoice_conflicts, table_name, record_key,
                        )
                except Exception as exc:
                    logger.warning(
                        "[SYNC] Rekonsiliasi konflik PULL Invoice %s/%s ditunda: %s",
                        table_name, record_key, exc,
                    )
            # numbering_counters tidak memakai strategi konflik umum. Sequence
            # digabung secara monotonic (MAX), jadi snapshot server tetap aman
            # diterapkan walau ada event counter lokal yang masih pending.
            # Event pending tersebut tidak dihapus; push berikutnya tetap mengirim
            # nilai terbesar melalui _server_upsert().
            if table_name != "numbering_counters" and (
                _has_pending(conn, table_name, record_key)
                or _has_unresolved_conflict(conn, table_name, record_key)
                or (
                    manifest_local_key
                    and _local_has_pending_or_conflict(conn, "manifest", manifest_local_key)
                )
            ):
                _store_pull_conflict(
                    conn, event_id or str(uuid.uuid4()), table_name, record_key, payload
                )
                logger.warning(
                    "[SYNC] Conflict %s/%s; perubahan remote disimpan di sync_conflicts.",
                    table_name, record_key,
                )
                _set_state(conn, "last_server_change_id", event.get("id", cursor))
                conn.commit()
                continue

            try:
                _set_suppress(conn, True)
                if table_name == "data_resi":
                    if operation == "DELETE":
                        _delete_local_resi(conn, record_key)
                    elif payload.get("deleted_at"):
                        _delete_local_resi(conn, record_key)
                    else:
                        if not _ensure_local_branch_for_resi(conn, str(payload.get("kode_cabang") or "")):
                            _record_sync_dependency_conflict(
                                conn, "data_resi", record_key, payload, "MISSING_BRANCH"
                            )
                            _set_suppress(conn, False)
                            _set_state(conn, "last_server_change_id", event.get("id", cursor))
                            conn.commit()
                            continue
                        _apply_remote_resi(conn, payload)
                elif table_name == "numbering_settings":
                    _apply_remote_numbering(conn, payload, force=True)
                elif table_name == "numbering_counters":
                    counter_applied = _apply_remote_numbering_counter(
                        conn, payload, force=True
                    )
                    if counter_applied:
                        healed_counter_conflicts = _resolve_merged_numbering_counter_pull_conflicts(
                            conn, payload
                        )
                        if healed_counter_conflicts:
                            logger.info(
                                "[SYNC] Menutup %s konflik PULL numbering_counters lama setelah merge monotonic berhasil.",
                                healed_counter_conflicts,
                            )
                elif table_name == "cabang_wilayah":
                    applied_wilayah = _apply_remote_cabang_wilayah(conn, payload, force=True)
                    if not applied_wilayah:
                        _record_sync_dependency_conflict(
                            conn, "cabang_wilayah", record_key, payload, "MISSING_LOCAL_DEPENDENCY"
                        )
                        _set_suppress(conn, False)
                        _set_state(conn, "last_server_change_id", event.get("id", cursor))
                        conn.commit()
                        continue
                elif table_name == "manifest":
                    if operation == "DELETE":
                        _delete_local_manifest(conn, payload, record_key)
                    else:
                        applied_manifest = _apply_remote_manifest(conn, payload, force=True)
                        if not applied_manifest:
                            _set_suppress(conn, False)
                            conn.rollback()
                            logger.warning(
                                "[SYNC] manifest/%s ditahan; cabang belum siap. Cursor tetap di %s.",
                                record_key, cursor,
                            )
                            break
                elif table_name in {"master_penerima", "master_pengirim", "truk", "kapal", "buku_gudang"}:
                    if table_name == "buku_gudang" and operation != "DELETE":
                        parent_no_resi = str(payload.get("no_resi") or "").strip().upper()
                        if parent_no_resi and not conn.execute(
                            "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1",
                            (parent_no_resi,),
                        ).fetchone():
                            response_parent = (
                                supabase.table("data_resi").select("*").eq("no_resi", parent_no_resi).limit(1).execute()
                            )
                            parent_rows = response_parent.data or []
                            if parent_rows:
                                parent_payload = parent_rows[0]
                                if _ensure_local_branch_for_resi(conn, str(parent_payload.get("kode_cabang") or "")):
                                    _apply_remote_resi(conn, parent_payload)
                    handlers = {
                        "master_penerima": _apply_remote_master_penerima,
                        "master_pengirim": _apply_remote_master_pengirim,
                        "truk": _apply_remote_truk,
                        "kapal": _apply_remote_kapal,
                        "buku_gudang": _apply_remote_buku_gudang,
                    }
                    applied_master = handlers[table_name](conn, payload, force=True)
                    if not applied_master:
                        # Dependency failure is retryable. Do not advance the cursor;
                        # the next sync cycle will retry after branch/bootstrap repair.
                        _set_suppress(conn, False)
                        conn.rollback()
                        logger.warning(
                            "[SYNC] %s/%s ditahan; dependency belum siap. Cursor tetap di %s.",
                            table_name, record_key, cursor,
                        )
                        break
                elif table_name.startswith("invoice_"):
                    applied_invoice = _apply_remote_invoice_row(
                        conn, table_name, payload, operation
                    )
                    if not applied_invoice:
                        _set_suppress(conn, False)
                        conn.rollback()
                        logger.warning(
                            "[SYNC] %s/%s ditahan; header Invoice induk belum tersedia. Cursor tetap di %s.",
                            table_name, record_key, cursor,
                        )
                        break
                else:
                    if operation != "DELETE":
                        parent_no_resi = str(payload.get("no_resi") or "").strip().upper()
                        if parent_no_resi and not conn.execute(
                            "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1",
                            (parent_no_resi,),
                        ).fetchone():
                            response_parent = (
                                supabase.table("data_resi")
                                .select("*")
                                .eq("no_resi", parent_no_resi)
                                .limit(1)
                                .execute()
                            )
                            parent_rows = response_parent.data or []
                            if parent_rows:
                                parent_payload = parent_rows[0]
                                _ensure_local_branch_for_resi(
                                    conn, str(parent_payload.get("kode_cabang") or "")
                                )
                                _apply_remote_resi(conn, parent_payload)
                    _apply_remote_detail(conn, payload, operation)
                _set_suppress(conn, False)
                _set_state(conn, "last_server_change_id", event.get("id", cursor))
                conn.commit()
                diterapkan += 1
            except sqlite3.IntegrityError as exc:
                _set_suppress(conn, False)
                conn.rollback()
                # Umgeleitete/poisoned remote event: simpan sebagai conflict dan
                # majukan cursor agar satu event rusak tidak membuat seluruh sync
                # gagal berulang-ulang. Payload tetap tersimpan untuk rekonsiliasi.
                _record_recovery_conflict(
                    conn,
                    table_name,
                    record_key or event_id or str(event.get("id") or ""),
                    _local_row_json(
                        conn,
                        table_name,
                        "sync_id=?" if table_name != "data_resi" else "no_resi=?",
                        (record_key,),
                    ) if table_name in TABLES else None,
                    payload,
                    f"PULL_FK_OR_INTEGRITY: {exc}",
                )
                _set_state(conn, "last_server_change_id", event.get("id", cursor))
                conn.commit()
                logger.warning(
                    "[SYNC] Pull conflict %s/%s event #%s: %s",
                    table_name, record_key, event.get("id"), exc,
                )
                continue
            except Exception as exc:
                _set_suppress(conn, False)
                raise RuntimeError(
                    f"pull_server_changes: tabel={table_name}, operation={operation}, record={record_key}, event_id={event.get('id')}: {type(exc).__name__}: {exc}"
                ) from exc
        return diterapkan
    finally:
        conn.close()



def _fetch_all(table_name: str, *, columns: str = "*", page_size: int = 500):
    """Ambil seluruh isi tabel Supabase secara bertahap agar tidak bergantung pada satu page."""
    offset = 0
    rows = []
    while True:
        response = (
            supabase
            .table(table_name)
            .select(columns)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        page = response.data or []
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return rows


def _bootstrap_state(conn) -> str:
    return _get_state(conn, "initial_sync_done", "0").strip()


def _local_is_safe_for_initial_sync(conn) -> bool:
    """True bila DB lokal masih layak dianggap *fresh* untuk initial snapshot.

    Jangan memakai tabel metadata/bootstrap sebagai penentu DB "sudah berisi data".
    database_manager dan seed client memang boleh membuat baris default seperti:
    - cabang_wilayah
    - numbering_settings / numbering_counters
    - cabang internal DEV_SYS

    Baris-baris tersebut bukan bukti bahwa perangkat sudah memiliki data
    operasional lokal. Bila kita menganggapnya sebagai DB lama, initial snapshot
    bisa salah dilewati lalu recovery langsung masuk ke incremental history.
    Itu dapat membuat parent/reference belum terpasang ketika event child ditarik
    dan memicu FOREIGN KEY constraint failed.

    Untuk membedakan DB fresh vs DB yang benar-benar sudah dipakai, gunakan
    indikator yang kuat: data Resi/detail dan antrean sync/conflict lokal.
    Perubahan metadata lokal yang sah juga akan masuk ke sync_outbox melalui trigger.
    """
    operational_tables = (
        "data_resi",
        "data_resi_detail",
        "manifest",
        "invoice_workbook",
        "invoice_header",
        "invoice_detail",
        "invoice_payment",
        "invoice_resi",
    )
    for table in operational_tables:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        if int(row[0] or 0) != 0:
            return False

    # Schema v16 added outbox triggers for four masters, but existing v16
    # databases do not rerun that migration. Treat their unmarked rows as legacy
    # local changes so recovery can compare them with the server before pruning.
    for table in (
        "data_resi", "buku_gudang", "master_penerima", "master_pengirim", "truk", "kapal", "manifest",
    ):
        columns = {
            str(row[1]).strip()
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if "is_synced" in columns:
            dirty = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE COALESCE(is_synced, 0) = 0"
            ).fetchone()
            if int(dirty[0] or 0) > 0:
                return False

    pending = conn.execute(
        "SELECT COUNT(*) FROM sync_outbox WHERE status IN ('PENDING','CONFLICT')"
    ).fetchone()
    if int(pending[0] or 0) != 0:
        return False

    conflicts = conn.execute(
        "SELECT COUNT(*) FROM sync_conflicts WHERE status='OPEN'"
    ).fetchone()
    if int(conflicts[0] or 0) != 0:
        return False

    return True


def _snapshot_change_id() -> int:
    response = (
        supabase
        .table("sync_changes")
        .select("id")
        .order("id", desc=True)
        .limit(1)
        .execute()
    )
    rows = response.data or []
    if not rows:
        return 0
    try:
        return int(rows[0].get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _apply_remote_branch(conn, payload: Dict[str, Any]) -> None:
    kode = str(payload.get("kode_cabang") or "").strip().upper()
    if not kode:
        return
    start_seq = payload.get("start_seq_json")
    aturan_prefix = payload.get("aturan_prefix")
    if isinstance(start_seq, (dict, list)):
        start_seq = json.dumps(start_seq, ensure_ascii=False)
    if isinstance(aturan_prefix, (dict, list)):
        aturan_prefix = json.dumps(aturan_prefix, ensure_ascii=False)

    if str(CURRENT_SESSION.get("client_code") or "MAHKOTA").strip().upper() == "MAHKOTA" and kode in MAHKOTA_FIXED_BRANCH_RULES:
        aturan_prefix = json.dumps(MAHKOTA_FIXED_BRANCH_RULES[kode], ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO data_cabang(
            kode_cabang, nama_cabang, resi_prefix,
            start_seq_json, aturan_prefix, created_at,
            created_by_user_id, created_by_username, created_by_name,
            updated_by_user_id, updated_by_username, updated_by_name
        ) VALUES (?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kode_cabang) DO UPDATE SET
            nama_cabang=excluded.nama_cabang,
            resi_prefix=excluded.resi_prefix,
            start_seq_json=excluded.start_seq_json,
            aturan_prefix=excluded.aturan_prefix,
            created_by_user_id=excluded.created_by_user_id,
            created_by_username=excluded.created_by_username,
            created_by_name=excluded.created_by_name,
            updated_by_user_id=excluded.updated_by_user_id,
            updated_by_username=excluded.updated_by_username,
            updated_by_name=excluded.updated_by_name
        """,
        (
            kode,
            str(payload.get("nama_cabang") or kode),
            str(payload.get("resi_prefix") or "INV"),
            json.dumps(start_seq, ensure_ascii=False) if isinstance(start_seq, dict) else (start_seq or "{}"),
            json.dumps(aturan_prefix, ensure_ascii=False) if isinstance(aturan_prefix, dict) else (aturan_prefix or "{}"),
            payload.get("created_at"),
            payload.get("created_by_user_id"), payload.get("created_by_username"), payload.get("created_by_name"),
            payload.get("updated_by_user_id"), payload.get("updated_by_username"), payload.get("updated_by_name"),
        ),
    )



def _apply_remote_cabang_wilayah(conn, payload: Dict[str, Any], *, force: bool = False) -> bool:
    kode_cabang = str(payload.get("kode_cabang") or "").strip().upper()
    kode_wilayah = str(payload.get("kode_wilayah") or "").strip().upper()
    if not kode_cabang or not kode_wilayah:
        return False

    if not _ensure_local_branch_dependency(conn, kode_cabang):
        logger.warning("[SYNC] cabang_wilayah %s/%s ditahan: cabang parent belum tersedia lokal.", kode_cabang, kode_wilayah)
        return False

    if not _ensure_local_wilayah_dependency(conn, kode_wilayah):
        logger.warning("[SYNC] cabang_wilayah %s/%s ditahan: master wilayah %s belum tersedia lokal.", kode_cabang, kode_wilayah, kode_wilayah)
        return False

    if str(CURRENT_SESSION.get("client_code") or "MAHKOTA").strip().upper() == "MAHKOTA":
        fixed_prefix = MAHKOTA_FIXED_CABANG_WILAYAH.get((kode_cabang, kode_wilayah))
        if fixed_prefix is None:
            # Mahkota hanya mengenal 6 mapping resmi. Jangan masukkan row asing.
            return False
        payload = dict(payload)
        payload["prefix_resi"] = fixed_prefix
        payload["aktif"] = 1

    if not force:
        local = conn.execute(
            "SELECT updated_at FROM cabang_wilayah WHERE kode_cabang = ? AND kode_wilayah = ? LIMIT 1",
            (kode_cabang, kode_wilayah),
        ).fetchone()
        local_dt = _parse_dt(local[0]) if local and local[0] else None
        remote_dt = _parse_dt(payload.get("updated_at"))
        if local_dt is not None and remote_dt is not None and remote_dt <= local_dt:
            return False
    conn.execute(
        """
        INSERT INTO cabang_wilayah(
            kode_cabang, kode_wilayah, prefix_resi, aktif,
            sync_id, created_at, updated_at, deleted_at,
            created_by_user_id, created_by_username, created_by_name,
            updated_by_user_id, updated_by_username, updated_by_name
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kode_cabang, kode_wilayah) DO UPDATE SET
            prefix_resi=excluded.prefix_resi,
            aktif=excluded.aktif,
            sync_id=excluded.sync_id,
            created_at=excluded.created_at,
            updated_at=excluded.updated_at,
            deleted_at=excluded.deleted_at
        """,
        (
            kode_cabang,
            kode_wilayah,
            (str(payload.get("prefix_resi") or "").strip().upper() or None),
            1 if payload.get("aktif", True) else 0,
            str(payload.get("sync_id") or uuid.uuid4()),
            payload.get("created_at"),
            payload.get("updated_at"),
            payload.get("deleted_at"),
            payload.get("created_by_user_id"),
            payload.get("created_by_username"),
            payload.get("created_by_name"),
            payload.get("updated_by_user_id"),
            payload.get("updated_by_username"),
            payload.get("updated_by_name"),
        ),
    )
    return True



def sync_cabang_wilayah() -> Dict[str, int]:
    """Tarik aturan prefix cabang; daftar wilayah sendiri tetap lokal dan fixed."""
    if not _session_ready():
        return {"cabang_wilayah": 0}

    cabang_wilayah_rows = _fetch_all(
        "cabang_wilayah",
        columns=(
            "kode_cabang,kode_wilayah,prefix_resi,aktif,sync_id,"
            "created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,"
            "updated_by_user_id,updated_by_username,updated_by_name"
        ),
        page_size=500,
    )
    conn = _connect()
    applied = 0
    try:
        _set_suppress(conn, True)
        for payload in cabang_wilayah_rows:
            if _apply_remote_cabang_wilayah(conn, payload, force=False):
                applied += 1

        # Supabase authoritative untuk mapping cabang-wilayah juga: row yang
        # sudah tidak ada di server dibersihkan dari cache lokal, kecuali masih
        # ada perubahan lokal yang belum terselesaikan.
        _reconcile_authoritative_table(conn, "cabang_wilayah", cabang_wilayah_rows)

        _set_suppress(conn, False)
        conn.commit()
        return {"cabang_wilayah": applied}
    except Exception:
        _set_suppress(conn, False)
        conn.rollback()
        raise
    finally:
        conn.close()

def sync_all_branches() -> int:
    """Cabang adalah master kecil; sinkronkan seluruh daftar agar Ganti Cabang selalu terbaru."""
    if not _session_ready():
        return 0
    rows = _fetch_all(
        "data_cabang",
        columns="kode_cabang,nama_cabang,resi_prefix,start_seq_json,aturan_prefix,created_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=250,
    )
    conn = _connect()
    count = 0
    try:
        _set_suppress(conn, True)
        for payload in rows:
            _apply_remote_branch(conn, payload)
            count += 1
        _set_suppress(conn, False)
        conn.commit()
        return count
    except Exception:
        _set_suppress(conn, False)
        conn.rollback()
        raise
    finally:
        conn.close()



def _local_row_json(conn, table_name: str, where_sql: str, params=()):
    row = conn.execute(f"SELECT * FROM {table_name} WHERE {where_sql} LIMIT 1", params).fetchone()
    if row is None:
        return None
    cols = [d[1] for d in conn.execute(f"PRAGMA table_info({table_name})").fetchall()]
    return dict(zip(cols, row))


def _ensure_local_wilayah_dependency(conn, kode_wilayah: str) -> bool:
    """Pastikan master_wilayah lokal tersedia sebelum insert cabang_wilayah.

    master_wilayah memang master lokal fixed untuk Mahkota dan tidak di-pull dari
    sync_changes. DB lama/recovery bisa saja kehilangan salah satu dari tiga
    kode wilayah fixed, sehingga insert cabang_wilayah akan memicu FK.
    """
    kode = str(kode_wilayah or "").strip().upper()
    if not kode:
        return False

    if conn.execute(
        "SELECT 1 FROM master_wilayah WHERE kode_wilayah=? LIMIT 1",
        (kode,),
    ).fetchone():
        return True

    client = str(CURRENT_SESSION.get("client_code") or "MAHKOTA").strip().upper()
    fixed = {
        "KALTIM": ("KALIMANTAN TIMUR", 10),
        "KALSEL": ("KALIMANTAN SELATAN", 20),
        "LAINNYA": ("PROVINSI LAINNYA", 30),
    }
    if client != "MAHKOTA" or kode not in fixed:
        return False

    nama, urutan = fixed[kode]
    conn.execute(
        """
        INSERT OR IGNORE INTO master_wilayah(
            kode_wilayah, nama_wilayah, tipe_wilayah, aktif, urutan, sync_id,
            created_at, updated_at, deleted_at
        ) VALUES (?, ?, 'PROVINSI', 1, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, NULL)
        """,
        (
            kode,
            nama,
            urutan,
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"kargo:mahkota:wilayah:{kode}")),
        ),
    )
    return conn.execute(
        "SELECT 1 FROM master_wilayah WHERE kode_wilayah=? LIMIT 1",
        (kode,),
    ).fetchone() is not None


def _ensure_local_branch_for_resi(conn, kode_cabang: str) -> bool:
    """Pastikan FK data_resi -> data_cabang tersedia sebelum recovery/pull detail."""
    kode = str(kode_cabang or "").strip().upper()
    if not kode:
        return False
    if conn.execute("SELECT 1 FROM data_cabang WHERE kode_cabang=? LIMIT 1", (kode,)).fetchone():
        return True
    response = (
        supabase.table("data_cabang")
        .select("kode_cabang,nama_cabang,resi_prefix,start_seq_json,aturan_prefix,created_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name")
        .eq("kode_cabang", kode)
        .limit(1)
        .execute()
    )
    rows = response.data or []
    if not rows:
        return False
    _apply_remote_branch(conn, rows[0])
    return conn.execute("SELECT 1 FROM data_cabang WHERE kode_cabang=? LIMIT 1", (kode,)).fetchone() is not None


def _ensure_local_branch_dependency(conn, kode_cabang: str) -> bool:
    """Pastikan parent data_cabang ada sebelum menerapkan tabel yang ber-FK ke cabang.

    Recovery/sync harus tahan terhadap DB lokal yang lebih lama atau snapshot server
    yang datang dalam urutan berbeda. Jangan biarkan FOREIGN KEY menghentikan seluruh
    siklus sync hanya karena parent cabang belum ada.
    """
    return _ensure_local_branch_for_resi(conn, kode_cabang)


def _record_sync_dependency_conflict(
    conn, table_name: str, record_key: str, payload: Dict[str, Any], reason: str
) -> None:
    _record_recovery_conflict(
        conn, table_name, record_key, None, payload, reason
    )


def _record_recovery_conflict(conn, table_name: str, record_key: str, local_payload, remote_payload, reason: str):
    event_key = f"RECOVERY-CONFLICT:{table_name}:{record_key}:{reason}"
    conn.execute(
        """
        INSERT OR IGNORE INTO sync_conflicts(
            event_key, table_name, record_key, local_payload, remote_payload, status
        ) VALUES (?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            event_key,
            table_name,
            record_key,
            json.dumps(local_payload or {}, ensure_ascii=False),
            json.dumps(remote_payload or {}, ensure_ascii=False),
        ),
    )


def _authoritative_allowed_branches() -> set[str]:
    """Cabang yang terlihat oleh sesi online; pruning hanya dilakukan di scope ini."""
    codes = {
        str(item.get("kode_cabang") or "").strip().upper()
        for item in (CURRENT_SESSION.get("allowed_branches") or [])
        if isinstance(item, dict) and str(item.get("kode_cabang") or "").strip()
    }
    current = str(CURRENT_SESSION.get("kode_cabang") or "").strip().upper()
    if current:
        codes.add(current)
    codes.discard("DEV_SYS")
    return codes


def _remote_identity(table_name: str, payload: Dict[str, Any]) -> str:
    if table_name == "data_resi":
        return str(payload.get("no_resi") or "").strip().upper()
    return str(payload.get("sync_id") or "").strip()


def _local_has_pending_or_conflict(conn, table_name: str, record_key: str) -> bool:
    return _has_pending(conn, table_name, record_key) or _has_unresolved_conflict(conn, table_name, record_key)


def _legacy_row_key(table_name: str, payload: Dict[str, Any]) -> str:
    if table_name == "data_resi":
        return str(payload.get("no_resi") or "").strip().upper()
    return str(payload.get("sync_id") or "").strip()


def _normalized_sync_value(value: Any, field: Optional[str] = None) -> Any:
    if value is None or value == "":
        return None
    if field == "rincian_json":
        # SQLite stores this field as JSON text while PostgREST may return a
        # decoded JSON array/object. Compare canonical JSON, not Python types.
        parsed = value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError, json.JSONDecodeError):
                parsed = value.strip()
        if isinstance(parsed, (dict, list)):
            return json.dumps(
                parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        return parsed
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value.strip()
    return value


def _legacy_business_state_matches(
    table_name: str,
    local: Dict[str, Any],
    remote: Dict[str, Any],
    *,
    ignore_updated_by: bool = True,
) -> bool:
    """Compare material fields; optionally require unchanged updater metadata."""
    ignored = {"created_at", "updated_at"}
    if ignore_updated_by:
        ignored.update({
            "updated_by_user_id", "updated_by_username", "updated_by_name",
        })
    fields = SYNC_COLUMNS.get(table_name, set()) - ignored
    return all(
        _normalized_sync_value(local.get(field), field)
        == _normalized_sync_value(remote.get(field), field)
        for field in fields
    )


def _legacy_business_identity(table_name: str, payload: Dict[str, Any]) -> tuple:
    if table_name in {"master_penerima", "master_pengirim"}:
        return (
            str(payload.get("kode_cabang") or "").strip().upper(),
            str(payload.get("nama") or "").strip().casefold(),
        )
    if table_name == "truk":
        return (
            str(payload.get("kode_cabang") or "").strip().upper(),
            str(payload.get("no_polisi") or "").strip().upper(),
        )
    if table_name == "kapal":
        return (str(payload.get("nama_kapal") or "").strip().casefold(),)
    if table_name == "buku_gudang":
        return (str(payload.get("id_gudang") or "").strip().upper(),)
    if table_name == "data_resi":
        return (str(payload.get("no_resi") or "").strip().upper(),)
    if table_name == "manifest":
        return (str(payload.get("kode_cabang") or "").strip().upper(),
                str(payload.get("id_manifest") or "").strip().upper())
    return ()


def _repair_unqueued_local_sync_rows(
    conn, remote_rows_by_table: Dict[str, list[Dict[str, Any]]]
) -> Dict[str, int]:
    """Recover dirty local rows missed by legacy outbox triggers before pruning.

    A row is only requeued when its local ``is_synced`` marker says it is dirty
    and it has no existing PENDING/CONFLICT protection. A matching server row is
    compared by business fields and timestamps first, so rows downloaded by older
    code are marked synced instead of being blindly pushed back to Supabase.
    """
    stats = {"queued": 0, "marked_synced": 0, "conflicts": 0}
    eligible = (
        "data_resi", "buku_gudang", "master_penerima", "master_pengirim", "truk", "kapal", "manifest",
    )

    for table_name in eligible:
        remote_rows = remote_rows_by_table.get(table_name)
        if remote_rows is None or table_name not in SYNC_COLUMNS:
            continue
        local_columns = [
            str(row[1]).strip()
            for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        ]
        if "is_synced" not in local_columns or "sync_id" not in local_columns:
            continue

        key_column = "no_resi" if table_name == "data_resi" else "sync_id"
        if key_column not in local_columns:
            continue

        remote_by_key = {}
        remote_by_business = {}
        for remote in remote_rows:
            key = _legacy_row_key(table_name, remote)
            if key:
                remote_by_key[key] = remote
            business_key = _legacy_business_identity(table_name, remote)
            if business_key and all(business_key):
                remote_by_business[business_key] = remote

        query_columns = list(dict.fromkeys(local_columns))
        quoted = ", ".join(f'"{column}"' for column in query_columns)
        local_rows = conn.execute(
            f"SELECT {quoted} FROM {table_name} WHERE COALESCE(is_synced, 0) = 0"
        ).fetchall()
        allowed_branches = _authoritative_allowed_branches()

        for raw_row in local_rows:
            if not _row_in_authoritative_scope(
                conn, table_name, raw_row, query_columns, allowed_branches
            ):
                continue
            local = dict(zip(query_columns, raw_row))
            record_key = _legacy_row_key(table_name, local)
            sync_id = str(local.get("sync_id") or "").strip()
            if not record_key:
                continue
            if _local_has_pending_or_conflict(conn, table_name, record_key):
                continue
            if not sync_id:
                # Resi is reconciled by no_resi, so a legacy row missing sync_id
                # would otherwise still be eligible for deletion. Preserve it for
                # explicit repair instead of silently losing its business data.
                if table_name == "data_resi":
                    _record_recovery_conflict(
                        conn, table_name, record_key, local,
                        remote_by_key.get(record_key), "LEGACY_SYNC_ID_MISSING",
                    )
                    stats["conflicts"] += 1
                continue

            remote = remote_by_key.get(record_key)
            if remote is None and table_name != "data_resi":
                business_key = _legacy_business_identity(table_name, local)
                candidate = remote_by_business.get(business_key) if business_key and all(business_key) else None
                if candidate is not None:
                    remote_sid = str(candidate.get("sync_id") or "").strip()
                    if remote_sid != sync_id:
                        _record_recovery_conflict(
                            conn, table_name, record_key, local, candidate,
                            "BUSINESS_IDENTITY_COLLISION",
                        )
                        stats["conflicts"] += 1
                        continue
                    remote = candidate

            # Older local caches can miss immutable metadata even when the row
            # already exists remotely. Fill only empty local fields; never replace
            # a non-empty creator identity with the currently logged-in user.
            if remote is not None:
                metadata_updates = {}
                for field in (
                    "created_at", "created_by_user_id", "created_by_username", "created_by_name",
                ):
                    if local.get(field) in (None, "") and remote.get(field) not in (None, ""):
                        local[field] = remote[field]
                        if field in local_columns:
                            metadata_updates[field] = remote[field]
                if metadata_updates:
                    assignments = ", ".join(f'"{field}" = ?' for field in metadata_updates)
                    conn.execute(
                        f"UPDATE {table_name} SET {assignments} WHERE {key_column} = ?",
                        tuple(metadata_updates.values()) + (record_key,),
                    )

            local_updated = _parse_dt(local.get("updated_at"))
            remote_updated = _parse_dt(remote.get("updated_at")) if remote else None
            local_deleted = bool(local.get("deleted_at"))
            remote_deleted = bool(remote and remote.get("deleted_at"))

            operation = None
            if remote is None:
                # Old v16 clients did not reliably mark rows downloaded from the
                # server as synced. Therefore an unqueued dirty row missing from
                # the current snapshot is ambiguous: it may be an offline insert,
                # or a stale cache entry for a row deleted in Supabase. Never
                # resurrect/delete that row automatically without provenance.
                if local_deleted:
                    conn.execute(
                        f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                        (record_key,),
                    )
                    stats["marked_synced"] += 1
                    continue

                previous = conn.execute(
                    """
                    SELECT payload_json
                    FROM sync_outbox
                    WHERE table_name = ? AND record_key = ? AND status = 'SYNCED'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (table_name, record_key),
                ).fetchone()
                previous_payload = {}
                if previous:
                    try:
                        previous_payload = json.loads(previous[0] or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        previous_payload = {}

                previous_updated = _parse_dt(previous_payload.get("updated_at"))
                local_updated = _parse_dt(local.get("updated_at"))
                previous_state_unchanged = (
                    bool(previous_payload)
                    and _legacy_business_state_matches(
                        table_name, local, previous_payload, ignore_updated_by=False
                    )
                    and local_updated is not None
                    and previous_updated is not None
                    and local_updated <= previous_updated
                )
                if previous_state_unchanged:
                    # Only allow authoritative pruning when outbox history proves
                    # that the row was synced before and neither its material data,
                    # updater metadata, nor updated_at indicates a later local edit.
                    conn.execute(
                        f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                        (record_key,),
                    )
                    stats["marked_synced"] += 1
                    continue

                reason = (
                    "LOCAL_EDIT_AFTER_LAST_SYNC_SERVER_MISSING"
                    if previous_payload else "LEGACY_LOCAL_ROW_ABSENT_SERVER"
                )
                _record_recovery_conflict(
                    conn, table_name, record_key, local, previous_payload, reason
                )
                stats["conflicts"] += 1
                continue
            elif local_deleted and remote_deleted:
                conn.execute(
                    f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                    (record_key,),
                )
                stats["marked_synced"] += 1
                continue
            elif remote_deleted and not local_deleted:
                # Avoid silently resurrecting a record deleted remotely. A newer
                # local edit must be resolved explicitly; otherwise server wins.
                if local_updated is not None and remote_updated is not None and local_updated > remote_updated:
                    _record_recovery_conflict(
                        conn, table_name, record_key, local, remote,
                        "REMOTE_DELETE_LOCAL_EDIT",
                    )
                    stats["conflicts"] += 1
                    continue
                conn.execute(
                    f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                    (record_key,),
                )
                stats["marked_synced"] += 1
                continue
            elif local_deleted and not remote_deleted:
                if remote_updated is not None and (local_updated is None or remote_updated > local_updated):
                    _record_recovery_conflict(
                        conn, table_name, record_key, local, remote,
                        "REMOTE_UPDATE_LOCAL_DELETE",
                    )
                    stats["conflicts"] += 1
                    continue
                operation = "DELETE"
            elif _legacy_business_state_matches(table_name, local, remote):
                conn.execute(
                    f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                    (record_key,),
                )
                stats["marked_synced"] += 1
                continue
            elif local_updated is not None and remote_updated is not None and remote_updated > local_updated:
                # Server has a strictly later business snapshot; let the normal
                # pull apply it instead of sending stale local values back.
                conn.execute(
                    f"UPDATE {table_name} SET is_synced = 1 WHERE {key_column} = ?",
                    (record_key,),
                )
                stats["marked_synced"] += 1
                continue
            else:
                operation = "UPDATE"

            payload = {
                field: local.get(field)
                for field in SYNC_COLUMNS[table_name]
                if field in local
            }
            if remote is not None:
                for field in (
                    "created_at", "created_by_user_id", "created_by_username", "created_by_name",
                ):
                    if payload.get(field) in (None, "") and remote.get(field) not in (None, ""):
                        payload[field] = remote[field]
            if table_name == "data_resi":
                payload["no_resi"] = record_key
            payload["sync_id"] = sync_id
            conn.execute(
                """
                INSERT INTO sync_outbox(table_name, record_key, operation, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    table_name,
                    record_key,
                    operation,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            stats["queued"] += 1

    return stats


def _delete_local_by_server_absence(conn, table_name: str, record_key: str) -> None:
    """Hapus cache lokal row yang sudah hilang/terhapus di server."""
    if table_name == "data_resi":
        _delete_local_resi(conn, record_key)
        return
    key_col = {
        "data_resi_detail": "sync_id",
        "cabang_wilayah": "sync_id",
        "numbering_settings": "sync_id",
        "numbering_counters": "sync_id",
        "master_penerima": "sync_id",
        "master_pengirim": "sync_id",
        "truk": "sync_id",
        "kapal": "sync_id",
        "buku_gudang": "sync_id",
        "manifest": "sync_id",
    }.get(table_name)
    if key_col:
        conn.execute(f"DELETE FROM {table_name} WHERE {key_col}=?", (record_key,))


def _row_in_authoritative_scope(conn, table_name: str, row: tuple, columns: list[str], allowed_branches: set[str]) -> bool:
    """True bila row lokal berada di cabang yang memang terlihat user."""
    if not allowed_branches:
        return False
    data = dict(zip(columns, row))
    if table_name == "data_resi_detail":
        no_resi = str(data.get("no_resi") or "").strip().upper()
        if not no_resi:
            return False
        parent = conn.execute(
            "SELECT kode_cabang FROM data_resi WHERE no_resi=? LIMIT 1", (no_resi,)
        ).fetchone()
        return bool(parent and str(parent[0] or "").strip().upper() in allowed_branches)
    if table_name == "kapal":
        return True
    branch = str(data.get("kode_cabang") or "").strip().upper()
    return branch in allowed_branches


def _reconcile_authoritative_table(conn, table_name: str, remote_rows: list[dict[str, Any]]) -> dict[str, int]:
    """Mirror snapshot server ke cache lokal tanpa membuang perubahan offline."""
    result = {"deleted": 0, "protected": 0}
    remote_live = set()
    remote_deleted = set()
    for payload in remote_rows:
        key = _remote_identity(table_name, payload)
        if not key:
            continue
        if payload.get("deleted_at"):
            remote_deleted.add(key)
        else:
            remote_live.add(key)

    for key in remote_deleted:
        if not _local_has_pending_or_conflict(conn, table_name, key):
            before = conn.total_changes
            _delete_local_by_server_absence(conn, table_name, key)
            if conn.total_changes > before:
                result["deleted"] += 1

    columns = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()]
    key_column = "no_resi" if table_name == "data_resi" else "sync_id"
    if key_column not in columns:
        return result

    rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table_name}").fetchall()
    allowed_branches = _authoritative_allowed_branches()
    for row in rows:
        data = dict(zip(columns, row))
        raw_key = str(data.get(key_column) or "").strip()
        key = raw_key.upper() if key_column == "no_resi" else raw_key
        if not key or key in remote_live or key in remote_deleted:
            continue
        if not _row_in_authoritative_scope(conn, table_name, row, columns, allowed_branches):
            continue
        if _local_has_pending_or_conflict(conn, table_name, key):
            result["protected"] += 1
            continue
        _delete_local_by_server_absence(conn, table_name, key)
        result["deleted"] += 1
    return result


def _authoritative_reconcile_operational_snapshot(conn) -> dict[str, int]:
    """Reconcile full operational snapshot agar hard-delete Supabase ikut lokal."""
    resi_rows = _fetch_all("data_resi", page_size=500)
    detail_rows = _fetch_all("data_resi_detail", page_size=500)
    buku_rows = _fetch_all(
        "buku_gudang",
        columns="id_gudang,kode_cabang,tanggal,no_resi,jenis,status_resi,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=500,
    )

    totals = {"resi": 0, "details": 0, "buku_gudang": 0, "deleted": 0, "protected": 0}
    _set_suppress(conn, True)
    try:
        repaired = _repair_unqueued_local_sync_rows(conn, {
            "data_resi": resi_rows,
            "buku_gudang": buku_rows,
        })
        if repaired["queued"] or repaired["conflicts"]:
            logger.warning(
                "[SYNC] Pemulihan outbox legacy operasional: queued=%s, marked_synced=%s, conflicts=%s",
                repaired["queued"], repaired["marked_synced"], repaired["conflicts"],
            )
        for payload in resi_rows:
            key = _remote_identity("data_resi", payload)
            if not key:
                continue
            if payload.get("deleted_at"):
                if not _local_has_pending_or_conflict(conn, "data_resi", key):
                    _delete_local_resi(conn, key)
                    totals["deleted"] += 1
                else:
                    totals["protected"] += 1
                continue
            if _local_has_pending_or_conflict(conn, "data_resi", key):
                totals["protected"] += 1
                continue
            if _ensure_local_branch_for_resi(conn, str(payload.get("kode_cabang") or "")):
                _apply_remote_resi(conn, payload)
                totals["resi"] += 1

        for payload in detail_rows:
            key = _remote_identity("data_resi_detail", payload)
            if not key:
                continue
            if payload.get("deleted_at"):
                if not _local_has_pending_or_conflict(conn, "data_resi_detail", key):
                    _delete_local_by_server_absence(conn, "data_resi_detail", key)
                    totals["deleted"] += 1
                else:
                    totals["protected"] += 1
                continue
            if _local_has_pending_or_conflict(conn, "data_resi_detail", key):
                totals["protected"] += 1
                continue
            no_resi = str(payload.get("no_resi") or "").strip().upper()
            if no_resi and conn.execute(
                "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1", (no_resi,)
            ).fetchone():
                _apply_remote_detail(conn, payload, "UPSERT")
                totals["details"] += 1

        for payload in buku_rows:
            key = _remote_identity("buku_gudang", payload)
            if not key:
                continue
            if payload.get("deleted_at"):
                if not _local_has_pending_or_conflict(conn, "buku_gudang", key):
                    _delete_local_by_server_absence(conn, "buku_gudang", key)
                    totals["deleted"] += 1
                else:
                    totals["protected"] += 1
                continue
            if _local_has_pending_or_conflict(conn, "buku_gudang", key):
                totals["protected"] += 1
                continue
            no_resi = str(payload.get("no_resi") or "").strip().upper()
            if no_resi and not conn.execute(
                "SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1", (no_resi,)
            ).fetchone():
                continue
            if _apply_remote_buku_gudang(conn, payload, force=True):
                totals["buku_gudang"] += 1

        for table_name, rows in (
            ("data_resi", resi_rows),
            ("data_resi_detail", detail_rows),
            ("buku_gudang", buku_rows),
        ):
            pruned = _reconcile_authoritative_table(conn, table_name, rows)
            totals["deleted"] += pruned["deleted"]
            totals["protected"] += pruned["protected"]
        return totals
    finally:
        _set_suppress(conn, False)


def _reconcile_recovery_resi(conn, payload: Dict[str, Any]) -> str:
    """Merge snapshot Resi tanpa menimpa data lokal yang identitasnya berbeda."""
    no_resi = str(payload.get("no_resi") or "").strip().upper()
    sync_id = str(payload.get("sync_id") or "").strip()
    if not no_resi or not sync_id:
        return "SKIP"

    local_by_sync = conn.execute(
        "SELECT no_resi, sync_id, updated_at FROM data_resi WHERE sync_id=? LIMIT 1",
        (sync_id,),
    ).fetchone()
    if local_by_sync:
        if _has_pending(conn, "data_resi", no_resi) or _has_unresolved_conflict(conn, "data_resi", no_resi):
            return "PENDING"
        local_dt = _parse_dt(local_by_sync[2])
        remote_dt = _parse_dt(payload.get("updated_at"))
        if remote_dt is None or local_dt is None or remote_dt > local_dt:
            _ensure_local_branch_for_resi(conn, str(payload.get("kode_cabang") or ""))
            _apply_remote_resi(conn, payload)
            return "UPDATED"
        return "UNCHANGED"

    local_by_no = conn.execute(
        "SELECT sync_id FROM data_resi WHERE no_resi=? LIMIT 1",
        (no_resi,),
    ).fetchone()
    if local_by_no:
        local_payload = _local_row_json(conn, "data_resi", "no_resi=?", (no_resi,))
        if _has_pending(conn, "data_resi", no_resi) or _has_unresolved_conflict(conn, "data_resi", no_resi):
            reason = "LOCAL_PENDING"
        else:
            reason = "DIFFERENT_SYNC_ID"
        _record_recovery_conflict(conn, "data_resi", no_resi, local_payload, payload, reason)
        return "CONFLICT"

    if payload.get("deleted_at"):
        return "SKIP"

    if not _ensure_local_branch_for_resi(conn, str(payload.get("kode_cabang") or "")):
        _record_recovery_conflict(
            conn, "data_resi", no_resi, None, payload, "MISSING_BRANCH"
        )
        return "CONFLICT"

    _apply_remote_resi(conn, payload)
    return "INSERTED"


def _reconcile_recovery_detail(conn, payload: Dict[str, Any]) -> str:
    """Merge snapshot detail setelah parent Resi tersedia; tahan collision slot."""
    sync_id = str(payload.get("sync_id") or "").strip()
    no_resi = str(payload.get("no_resi") or "").strip().upper()
    urutan = _to_int(payload.get("urutan"), 1)
    if not sync_id or not no_resi:
        return "SKIP"

    # Bila parent sendiri sedang conflict, jangan memasukkan child remote ke
    # parent lokal yang identitasnya berbeda. Tahan child sampai conflict parent
    # diselesaikan.
    if _has_unresolved_conflict(conn, "data_resi", no_resi):
        _record_recovery_conflict(
            conn, "data_resi_detail", sync_id, None, payload, "PARENT_CONFLICT"
        )
        return "CONFLICT"

    # Parent wajib ada terlebih dahulu. Ambil dari server bila DB recovery belum memilikinya.
    parent = conn.execute("SELECT 1 FROM data_resi WHERE no_resi=? LIMIT 1", (no_resi,)).fetchone()
    if not parent:
        response = (
            supabase.table("data_resi")
            .select("*")
            .eq("no_resi", no_resi)
            .limit(1)
            .execute()
        )
        rows = response.data or []
        if rows:
            parent_payload = rows[0]
            if not _ensure_local_branch_for_resi(conn, str(parent_payload.get("kode_cabang") or "")):
                _record_recovery_conflict(conn, "data_resi_detail", sync_id, None, payload, "MISSING_BRANCH")
                return "CONFLICT"
            _apply_remote_resi(conn, parent_payload)
        else:
            # Parent sudah tidak ada di server; jangan memaksakan orphan FK lokal.
            _record_recovery_conflict(conn, "data_resi_detail", sync_id, None, payload, "MISSING_PARENT")
            return "CONFLICT"

    existing = conn.execute(
        "SELECT id_detail, no_resi, urutan, updated_at FROM data_resi_detail WHERE sync_id=? LIMIT 1",
        (sync_id,),
    ).fetchone()
    if existing:
        if _has_pending(conn, "data_resi_detail", sync_id) or _has_unresolved_conflict(conn, "data_resi_detail", sync_id):
            return "PENDING"
        local_dt = _parse_dt(existing[3])
        remote_dt = _parse_dt(payload.get("updated_at"))
        if remote_dt is None or local_dt is None or remote_dt > local_dt:
            _apply_remote_detail(conn, payload, "UPSERT")
            return "UPDATED"
        return "UNCHANGED"

    slot = conn.execute(
        "SELECT sync_id FROM data_resi_detail WHERE no_resi=? AND urutan=? LIMIT 1",
        (no_resi, urutan),
    ).fetchone()
    if slot:
        local_payload = _local_row_json(
            conn,
            "data_resi_detail",
            "no_resi=? AND urutan=?",
            (no_resi, urutan),
        )
        _record_recovery_conflict(
            conn, "data_resi_detail", sync_id, local_payload, payload, "SLOT_TAKEN"
        )
        return "CONFLICT"

    if payload.get("deleted_at"):
        return "SKIP"

    _apply_remote_detail(conn, payload, "UPSERT")
    return "INSERTED"


def _reconcile_existing_db_snapshot(conn) -> Dict[str, int]:
    """Bootstrap DB lama memakai snapshot server authoritative + offline-safe."""
    # Ambil watermark SEBELUM membaca snapshot tabel. Jika ada perubahan server
    # selama snapshot berlangsung, event-nya harus tetap berada di atas cursor
    # agar ditangkap oleh pull incremental berikutnya.
    baseline_id = _snapshot_change_id()
    generic = sync_generic_masters()
    operational = _authoritative_reconcile_operational_snapshot(conn)
    return {
        "resi": int(operational.get("resi", 0)),
        "details": int(operational.get("details", 0)),
        "conflicts": 0,
        "skipped": 0,
        "buku_gudang": int(operational.get("buku_gudang", 0)),
        "deleted": int(operational.get("deleted", 0)),
        "protected": int(operational.get("protected", 0)),
        "baseline_id": int(baseline_id),
        "generic": generic,
    }


def initial_sync() -> Dict[str, int]:
    """Isi SQLite baru dari snapshot Supabase sebelum incremental sync dimulai."""
    if not _session_ready():
        return {"branches": 0, "wilayah": 0, "cabang_wilayah": 0, "numbering": 0, "master_penerima": 0, "master_pengirim": 0, "truk": 0, "kapal": 0, "buku_gudang": 0, "manifest": 0, "resi": 0, "details": 0}

    conn = _connect()
    try:
        if _bootstrap_state(conn) == "1":
            return {"branches": 0, "wilayah": 0, "cabang_wilayah": 0, "numbering": 0, "master_penerima": 0, "master_pengirim": 0, "truk": 0, "kapal": 0, "buku_gudang": 0, "manifest": 0, "resi": 0, "details": 0}

        if not _local_is_safe_for_initial_sync(conn):
            # DB lama/non-kosong kini disamakan dengan snapshot server terkini.
            # Row yang hilang di server ikut dihapus lokal, sedangkan perubahan
            # offline PENDING/CONFLICT tetap dilindungi agar offline-first tidak
            # kehilangan pekerjaan yang belum terkirim.
            recovery = _reconcile_existing_db_snapshot(conn)
            # Nilai 0 adalah watermark valid bila sync_changes masih kosong;
            # jangan mengambil watermark baru setelah snapshot hanya karena 0 falsy.
            baseline_raw = recovery.get("baseline_id")
            baseline_id = int(baseline_raw) if baseline_raw is not None else _snapshot_change_id()
            _set_state(conn, "initial_sync_done", "1")
            _set_state(conn, "last_server_change_id", str(baseline_id))
            _set_state(conn, "initial_sync_mode", "AUTHORITATIVE_SNAPSHOT")
            _set_state(conn, "recovery_snapshot_at", _utc_now())
            conn.commit()
            logger.warning(
                "[SYNC] Authoritative snapshot diterapkan pada DB lokal lama "
                "(resi=%s, detail=%s, buku=%s, deleted=%s, protected=%s); "
                "incremental dimulai dari change_id=%s.",
                recovery.get("resi", 0),
                recovery.get("details", 0),
                recovery.get("buku_gudang", 0),
                recovery.get("deleted", 0),
                recovery.get("protected", 0),
                baseline_id,
            )
            return {
                "branches": 0,
                "wilayah": 0,
                "cabang_wilayah": 0,
                "numbering": 0,
                "resi": int(recovery.get("resi", 0)),
                "details": int(recovery.get("details", 0)),
            }

    finally:
        conn.close()

    # _connect() sudah menjamin schema Buku Gudang siap. Validasi eksplisit
    # tetap dipertahankan di titik sebelum snapshot sebagai guard tambahan.
    conn = _connect()
    conn.close()

    # Ambil posisi perubahan sebelum snapshot data. Perubahan yang terjadi
    # selama bootstrap akan ditarik pada incremental sync berikutnya.
    snapshot_id = _snapshot_change_id()

    branches = _fetch_all(
        "data_cabang",
        columns="kode_cabang,nama_cabang,resi_prefix,start_seq_json,aturan_prefix,created_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name",
        page_size=250,
    )
    cabang_wilayah_rows = _fetch_all(
        "cabang_wilayah",
        columns=(
            "kode_cabang,kode_wilayah,prefix_resi,aktif,sync_id,"
            "created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,"
            "updated_by_user_id,updated_by_username,updated_by_name"
        ),
        page_size=500,
    )
    numbering_rows = _fetch_all("numbering_settings", columns="kode_cabang,document_type,format_template,starting_count,current_count,padding,reset_rule,aktif,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    penerima_rows = _fetch_all("master_penerima", columns="id_penerima,kode_cabang,nama,no_hp,alamat,kota,provinsi,total_transaksi,pembayaran,status_tagihan,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    pengirim_rows = _fetch_all("master_pengirim", columns="id_pengirim,kode_cabang,nama,no_hp,alamat,kota,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    truk_rows = _fetch_all("truk", columns="kode_cabang,jenis_truk,no_polisi,nama_sopir,hp_sopir,ket_truk,foto_truk,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    kapal_rows = _fetch_all("kapal", columns="nama_kapal,tujuan,ket_kapal,foto_kapal,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    buku_gudang_rows = _fetch_all("buku_gudang", columns="id_gudang,kode_cabang,tanggal,no_resi,jenis,status_resi,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    manifest_rows = _fetch_all("manifest", columns="id_manifest,kode_cabang,tanggal,no_polisi,nama_sopir,nama_kapal,note_manifest,status_manifest,sync_id,created_at,updated_at,deleted_at,created_by_user_id,created_by_username,created_by_name,updated_by_user_id,updated_by_username,updated_by_name", page_size=500)
    resi_rows = _fetch_all("data_resi", page_size=500)
    detail_rows = _fetch_all("data_resi_detail", page_size=500)

    conn = _connect()
    _ensure_buku_gudang_local_schema(conn)
    applied_branches = applied_cabang_wilayah = 0
    applied_numbering = 0
    applied_master_penerima = applied_master_pengirim = 0
    applied_truk = applied_kapal = applied_buku_gudang = applied_manifest = 0
    applied_resi = applied_details = 0
    try:
        _set_suppress(conn, True)

        for payload in branches:
            _apply_remote_branch(conn, payload)
            applied_branches += 1

        # master_wilayah adalah master lokal fixed; hanya tarik relasi prefix cabang.
        for payload in cabang_wilayah_rows:
            if _apply_remote_cabang_wilayah(conn, payload, force=True):
                applied_cabang_wilayah += 1

        for payload in numbering_rows:
            if _apply_remote_numbering(conn, payload, force=True):
                applied_numbering += 1

        for payload in penerima_rows:
            if _apply_remote_master_penerima(conn, payload, force=True):
                applied_master_penerima += 1
        for payload in pengirim_rows:
            if _apply_remote_master_pengirim(conn, payload, force=True):
                applied_master_pengirim += 1
        for payload in truk_rows:
            if _apply_remote_truk(conn, payload, force=True):
                applied_truk += 1
        for payload in kapal_rows:
            if _apply_remote_kapal(conn, payload, force=True):
                applied_kapal += 1

        for payload in manifest_rows:
            if payload.get("deleted_at"):
                continue
            if _apply_remote_manifest(conn, payload, force=True):
                applied_manifest += 1

        # Buku Gudang bergantung pada Resi, jadi parent Resi dipasang lebih dulu.
        for payload in resi_rows:
            if payload.get("deleted_at"):
                continue
            _apply_remote_resi(conn, payload)
            applied_resi += 1

        for payload in buku_gudang_rows:
            if payload.get("deleted_at"):
                continue
            if _apply_remote_buku_gudang(conn, payload, force=True):
                applied_buku_gudang += 1

        for payload in detail_rows:
            if payload.get("deleted_at"):
                continue
            _apply_remote_detail(conn, payload, "UPSERT")
            applied_details += 1

        _set_suppress(conn, False)
        _set_state(conn, "last_server_change_id", snapshot_id)
        _set_state(conn, "initial_sync_done", "1")
        _set_state(conn, "initial_sync_at", _utc_now())
        conn.commit()
        return {
            "branches": applied_branches,
            "cabang_wilayah": applied_cabang_wilayah,
            "numbering": applied_numbering,
            "master_penerima": applied_master_penerima,
            "master_pengirim": applied_master_pengirim,
            "truk": applied_truk,
            "kapal": applied_kapal,
            "buku_gudang": applied_buku_gudang,
            "manifest": applied_manifest,
            "resi": applied_resi,
            "details": applied_details,
        }
    except Exception:
        _set_suppress(conn, False)
        conn.rollback()
        raise
    finally:
        conn.close()

def _preflight_repair_legacy_outbox() -> Dict[str, int]:
    eligible = (
        "data_resi", "buku_gudang", "master_penerima", "master_pengirim", "truk", "kapal", "manifest",
    )
    candidate_tables = []
    conn = _connect()
    try:
        allowed_branches = _authoritative_allowed_branches()
        for table_name in eligible:
            columns = [
                str(row[1]).strip()
                for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            ]
            if "is_synced" not in columns or "sync_id" not in columns:
                continue
            key_column = "no_resi" if table_name == "data_resi" else "sync_id"
            if key_column not in columns:
                continue
            quoted = ", ".join(f'"{column}"' for column in columns)
            rows = conn.execute(
                f"SELECT {quoted} FROM {table_name} WHERE COALESCE(is_synced, 0) = 0"
            ).fetchall()
            for raw_row in rows:
                if not _row_in_authoritative_scope(
                    conn, table_name, raw_row, columns, allowed_branches
                ):
                    continue
                local = dict(zip(columns, raw_row))
                key = _legacy_row_key(table_name, local)
                if key and not _local_has_pending_or_conflict(conn, table_name, key):
                    candidate_tables.append(table_name)
                    break
    finally:
        conn.close()

    candidate_tables = list(dict.fromkeys(candidate_tables))
    if not candidate_tables:
        return {"queued": 0, "marked_synced": 0, "conflicts": 0}

    remote_rows = {}
    for table_name in candidate_tables:
        columns = ",".join(sorted(SYNC_COLUMNS[table_name]))
        remote_rows[table_name] = _fetch_all(
            table_name, columns=columns, page_size=500
        )

    conn = _connect()
    try:
        _set_suppress(conn, True)
        try:
            stats = _repair_unqueued_local_sync_rows(conn, remote_rows)
            _set_suppress(conn, False)
            conn.commit()
        except Exception:
            _set_suppress(conn, False)
            conn.rollback()
            raise
        if stats["queued"] or stats["conflicts"]:
            logger.warning(
                "[SYNC] Pemulihan outbox legacy: queued=%s, marked_synced=%s, conflicts=%s, tables=%s",
                stats["queued"], stats["marked_synced"], stats["conflicts"],
                ",".join(candidate_tables),
            )
        return stats
    finally:
        conn.close()


# Incremental sync tetap berjalan setiap 15 detik. Snapshot penuh hanya menjadi
# jalur rekonsiliasi/pemulihan berkala, bukan bagian dari setiap polling.
_FULL_RECONCILE_INTERVAL_SECONDS = 15 * 60
_FULL_RECONCILE_STATE_KEY = "authoritative_sync_at"


def _full_reconcile_is_due() -> bool:
    """Periksa apakah snapshot authoritative berkala sudah waktunya dijalankan."""
    conn = _connect()
    try:
        last_value = _get_state(conn, _FULL_RECONCILE_STATE_KEY, "")
    finally:
        conn.close()

    last_run = _parse_dt(last_value)
    if last_run is None:
        return True

    elapsed = (datetime.now(timezone.utc) - last_run).total_seconds()
    return elapsed >= _FULL_RECONCILE_INTERVAL_SECONDS


def _mark_full_reconcile_complete() -> None:
    """Simpan waktu hanya setelah seluruh rangkaian rekonsiliasi berhasil."""
    conn = _connect()
    try:
        _set_state(conn, _FULL_RECONCILE_STATE_KEY, _utc_now())
        conn.commit()
    finally:
        conn.close()


def sync_once(cancel_event=None) -> Dict[str, int]:
    _check_sync_cancelled(cancel_event)
    if not _ensure_online_session(cancel_event=cancel_event):
        _check_sync_cancelled(cancel_event)
        return {"pushed": 0, "pulled": 0}

    try:
        _check_sync_cancelled(cancel_event)
        try:
            _preflight_repair_legacy_outbox()
        except Exception as exc:
            if _is_offline_network_error(exc):
                raise SyncOfflineError(str(exc)) from exc
            raise RuntimeError(
                f"legacy_outbox_preflight: {type(exc).__name__}: {exc}"
            ) from exc

        _check_sync_cancelled(cancel_event)
        try:
            reconciled_invoice_conflicts = _resolve_reconciled_invoice_pull_conflicts_from_history()
            if reconciled_invoice_conflicts:
                logger.info(
                    "[SYNC] Menutup %s konflik PULL Invoice lama setelah data bisnis lokal cocok dengan remote_payload terbaru.",
                    reconciled_invoice_conflicts,
                )
        except Exception as exc:
            # Rekonsiliasi hanya pemulihan tambahan; bila gagal, lanjutkan siklus sync.
            logger.warning("[SYNC] Rekonsiliasi konflik PULL Invoice ditunda: %s", exc)

        _check_sync_cancelled(cancel_event)
        bootstrap = initial_sync()
        _check_sync_cancelled(cancel_event)

        try:
            invoice_bootstrap = initial_sync_invoice_tables()
        except Exception as exc:
            if _is_offline_network_error(exc):
                raise SyncOfflineError(str(exc)) from exc
            raise RuntimeError(f"initial_sync_invoice_tables: {type(exc).__name__}: {exc}") from exc
        _check_sync_cancelled(cancel_event)

        try:
            pushed, resi_drafts_promoted = push_pending(include_draft_stats=True)
        except Exception as exc:
            if _is_offline_network_error(exc):
                raise SyncOfflineError(str(exc)) from exc
            raise RuntimeError(f"push_pending: {type(exc).__name__}: {exc}") from exc

        _check_sync_cancelled(cancel_event)
        try:
            pulled = pull_server_changes()
        except Exception as exc:
            if _is_offline_network_error(exc):
                raise SyncOfflineError(str(exc)) from exc
            raise RuntimeError(f"pull_server_changes: {type(exc).__name__}: {exc}") from exc

        # Perubahan normal tetap tiba melalui sync_changes pada siklus 15 detik.
        # Download seluruh tabel hanya dijalankan berkala sebagai pengaman untuk
        # drift, hard-delete lama, serta master data yang tidak punya event stream.
        branches = 0
        wilayah = {"cabang_wilayah": 0}
        generic = {
            "numbering": 0, "numbering_counters": 0,
            "master_penerima": 0, "master_pengirim": 0,
            "truk": 0, "kapal": 0, "buku_gudang": 0, "manifest": 0,
        }
        operational_snapshot = {"buku_gudang": 0, "deleted": 0, "protected": 0}

        if _full_reconcile_is_due():
            _check_sync_cancelled(cancel_event)
            try:
                branches = sync_all_branches()
                _check_sync_cancelled(cancel_event)
                wilayah = sync_cabang_wilayah()
                _check_sync_cancelled(cancel_event)
                generic = sync_generic_masters()
                _check_sync_cancelled(cancel_event)

                conn = _connect()
                try:
                    operational_snapshot = _authoritative_reconcile_operational_snapshot(conn)
                    conn.commit()
                finally:
                    conn.close()

                # Tandai selesai hanya sesudah SEMUA snapshot berhasil. Jika ada
                # kegagalan di tengah jalan, siklus berikutnya akan mencoba lagi.
                _mark_full_reconcile_complete()
                logger.info(
                    "[SYNC] Full reconciliation selesai; jadwal berikutnya dalam %s menit.",
                    _FULL_RECONCILE_INTERVAL_SECONDS // 60,
                )
            except Exception as exc:
                if _is_offline_network_error(exc):
                    raise SyncOfflineError(str(exc)) from exc
                raise RuntimeError(f"periodic_full_reconcile: {type(exc).__name__}: {exc}") from exc
    except SyncCancelledError:
        raise
    except SyncOfflineError:
        raise
    except Exception as exc:
        if _is_offline_network_error(exc):
            raise SyncOfflineError(str(exc)) from exc
        raise

    # Nomor Resi, Manifest, dan Invoice kini diminta satu per satu ke Supabase
    # saat transaksi disimpan. Siklus sync tidak lagi melakukan prefetch blok.
    _check_sync_cancelled(cancel_event)

    return {
        "pushed": pushed,
        "resi_drafts_promoted": int(resi_drafts_promoted),
        "pulled": pulled,
        "authoritative_deleted": int(operational_snapshot.get("deleted", 0)),
        "authoritative_protected": int(operational_snapshot.get("protected", 0)),
        "initial_resi": int(bootstrap.get("resi", 0)),
        "initial_details": int(bootstrap.get("details", 0)),
        "initial_invoice_workbooks": int(invoice_bootstrap.get("invoice_workbook", 0)),
        "initial_invoice_headers": int(invoice_bootstrap.get("invoice_header", 0)),
        "initial_invoice_details": int(invoice_bootstrap.get("invoice_detail", 0)),
        "initial_invoice_payments": int(invoice_bootstrap.get("invoice_payment", 0)),
        "initial_invoice_resi": int(invoice_bootstrap.get("invoice_resi", 0)),
        "branches": int(branches),
        "cabang_wilayah": int(wilayah.get("cabang_wilayah", 0)),
        "numbering": int(generic.get("numbering", 0)),
        "numbering_counters": int(generic.get("numbering_counters", 0)),
        "master_penerima": int(generic.get("master_penerima", 0)),
        "master_pengirim": int(generic.get("master_pengirim", 0)),
        "truk": int(generic.get("truk", 0)),
        "kapal": int(generic.get("kapal", 0)),
        "buku_gudang": int(operational_snapshot.get("buku_gudang", 0)),
        "manifest": int(generic.get("manifest", 0)),
    }


# Retry singkat untuk gangguan jaringan sementara. Retry dilakukan di worker
# background dan tetap memakai outbox/cursor yang sama; jangan retry konflik
# data, constraint lokal, atau error autentikasi.
_SYNC_RETRY_DELAYS_SECONDS = (0.8, 1.8)


def _sync_once_with_network_retry(cancel_event=None) -> Dict[str, int]:
    """Jalankan satu siklus sync dengan retry terbatas untuk error jaringan.

    sync_once dirancang agar dapat dilanjutkan: event outbox yang sudah berhasil
    ditandai selesai, sedangkan event yang gagal tetap pending. Karena itu retry
    pada level siklus hanya dilakukan untuk SyncOfflineError, bukan error umum.
    """
    for attempt in range(len(_SYNC_RETRY_DELAYS_SECONDS) + 1):
        _check_sync_cancelled(cancel_event)
        try:
            return sync_once(cancel_event=cancel_event)
        except SyncCancelledError:
            raise
        except SyncOfflineError:
            if attempt >= len(_SYNC_RETRY_DELAYS_SECONDS):
                raise
            delay = _SYNC_RETRY_DELAYS_SECONDS[attempt]
            logger.warning(
                "[SYNC] Koneksi sementara terputus; percobaan ulang %s/%s dalam %.1f detik.",
                attempt + 1,
                len(_SYNC_RETRY_DELAYS_SECONDS) + 1,
                delay,
            )
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    raise SyncCancelledError("Retry sinkronisasi dibatalkan saat shutdown.")
            else:
                time.sleep(delay)

    # Defensive fallback: loop selalu return atau raise.
    raise SyncOfflineError("Sync gagal setelah percobaan ulang jaringan.")


class AutoSyncController:
    def __init__(self, parent, interval_ms: int = 15_000, on_success=None):
        from PySide6.QtCore import QTimer

        self.parent = parent
        self.interval_ms = int(interval_ms)
        self.on_success = on_success
        self.timer = QTimer(parent)
        self.timer.setInterval(self.interval_ms)
        self.timer.timeout.connect(self._start_worker)

        self._worker_lock = threading.Lock()
        self._worker_thread = None
        self._cancel_event = threading.Event()
        self._stopping = False
        self._offline_logged = False

        self.timer.start()
        self._start_worker()

    def _run_worker(self):
        try:
            result = _sync_once_with_network_retry(cancel_event=self._cancel_event)
            # sync_once() mengembalikan dua counter saja bila sesi Supabase
            # belum dapat dipulihkan. Perlakukan ini sebagai offline, bukan
            # siklus sync sukses. Pemeriksaan sesi berlangsung di worker ini.
            if set(result) == {"pushed", "pulled"}:
                if not self._offline_logged:
                    print(
                        "[SYNC] Offline — perubahan disimpan lokal, akan disinkronkan saat online.",
                        flush=True,
                    )
                    self._offline_logged = True
                return
            self._offline_logged = False
            print(f"[SYNC] {result}", flush=True)
            callback = self.on_success
            if callable(callback):
                try:
                    callback(result)
                except Exception:
                    logger.exception("[SYNC] Callback hasil sync gagal dikirim ke UI.")
        except SyncCancelledError:
            logger.debug("[SYNC] Worker dihentikan secara terkoordinasi.")
        except SyncOfflineError:
            if not self._offline_logged:
                print(
                    "[SYNC] Offline — perubahan disimpan lokal, akan disinkronkan saat online.",
                    flush=True,
                )
                self._offline_logged = True
        except Exception as exc:
            print(f"[SYNC] Gagal: {type(exc).__name__}: {exc}", flush=True)
        finally:
            # Kosongkan referensi selagi lock masih dipegang. Dengan urutan ini,
            # worker berikutnya tidak bisa mulai lalu kehilangan referensinya
            # karena worker lama mengosongkan _worker_thread belakangan.
            if self._worker_thread is threading.current_thread():
                self._worker_thread = None
            try:
                self._worker_lock.release()
            except RuntimeError:
                pass

    def _start_worker(self):
        if self._stopping:
            return

        # Lock memastikan hanya satu sync berjalan pada satu waktu.
        if not self._worker_lock.acquire(blocking=False):
            return

        worker_started = False
        try:
            # Jangan melakukan request Supabase di callback QTimer/GUI thread.
            # sync_once() menjalankan pemulihan sesi di dalam worker,
            # sehingga timeout jaringan tidak membekukan event loop Qt.
            worker = threading.Thread(
                target=self._run_worker,
                name="KargoSyncWorker",
                daemon=True,
            )
            self._worker_thread = worker
            worker.start()
            worker_started = True
        except Exception:
            self._worker_thread = None
            raise
        finally:
            # Jika belum ada worker yang benar-benar berjalan, lock dimiliki
            # oleh pemanggil ini dan harus selalu dilepas di sini.
            if not worker_started:
                self._worker_thread = None
                try:
                    self._worker_lock.release()
                except RuntimeError:
                    pass

    def is_running(self) -> bool:
        worker = self._worker_thread
        # Lock juga mencakup fase akhir worker, sampai cleanup thread selesai.
        return bool(
            (worker is not None and worker.is_alive())
            or self._worker_lock.locked()
        )

    def stop(self, *, wait: bool = False, timeout: float = 5.0):
        self._stopping = True
        self.timer.stop()
        self._cancel_event.set()

        worker = self._worker_thread
        if wait and worker is not None and worker.is_alive():
            worker.join(timeout=max(0.0, float(timeout)))

        if worker is None or not worker.is_alive():
            self._worker_thread = None
