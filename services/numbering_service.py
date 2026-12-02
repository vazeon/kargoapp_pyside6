# services/numbering_service.py
"""Service penomoran fixed untuk Resi, Manifest, dan Invoice."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from audit_context import install_sqlite_audit_functions
from config import CURRENT_SESSION, cabang_boleh_tulis, ROLE_SUPER_APP

logger = logging.getLogger(__name__)
_OFFLINE_PREVIEW_WARNED_KEYS = set()

# Nomor resmi dialokasikan satu per satu secara atomik di Supabase saat Simpan.
# Tidak ada reservasi blok atau nomor resmi lokal untuk user produksi.
LEGACY_LOCAL_RESERVATION_TABLE = "numbering_local_reservations"

ALLOWED_DOCUMENT_TYPES = frozenset({"RESI", "MANIFEST", "INVOICE"})
DEFAULT_PADDING = {"RESI": 5, "MANIFEST": 4, "INVOICE": 4}
CENTRAL_INVOICE_BRANCH = "SBY"


class NumberingError(Exception):
    """Kesalahan konfigurasi atau alokasi nomor yang tidak boleh dianggap offline."""


class NumberingOfflineError(NumberingError):
    """Supabase tidak dapat dijangkau; transaksi boleh masuk antrean lokal."""


def _is_transport_error(exc: BaseException) -> bool:
    """Bedakan gangguan jaringan sementara dari error RPC/schema/permission."""
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    try:
        import httpx
        if isinstance(exc, httpx.TransportError):
            return True
    except Exception:
        pass
    status = getattr(exc, "status_code", None)
    if status is not None:
        try:
            return int(status) in {502, 503, 504}
        except (TypeError, ValueError):
            pass
    # PostgREST/Supabase wrappers may retain the original transport error as cause.
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if cause is not None and cause is not exc:
        return _is_transport_error(cause)
    return False


@dataclass(frozen=True)
class NumberingResult:
    document_type: str
    kode_cabang: str
    series_code: str
    sequence: int
    nomor: str
    starting_count: int
    padding: int


def _db_path(db_name: Optional[str] = None) -> str:
    target = str(db_name or "").strip()
    if target:
        return target
    try:
        return str(CURRENT_SESSION.get("db_name") or "database_cargo.db")
    except Exception:
        return "database_cargo.db"


def _conn(db_name: Optional[str] = None):
    conn = sqlite3.connect(_db_path(db_name), timeout=20.0)
    conn.execute("PRAGMA foreign_keys = ON")
    install_sqlite_audit_functions(conn)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def _as_date(value=None) -> date:
    if value is None:
        return datetime.now().date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "toString"):
        text = value.toString("yyyy-MM-dd")
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            pass
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return datetime.fromisoformat(text[:10]).date()
            except ValueError:
                pass
    raise NumberingError("Tanggal penomoran tidak valid.")


def normalize_document_type(document_type: str) -> str:
    doc = str(document_type or "").strip().upper()
    if doc not in ALLOWED_DOCUMENT_TYPES:
        raise NumberingError(f"Jenis dokumen tidak didukung: {doc or '-'}")
    return doc


def _load_branch(cursor, kode_cabang):
    branch = str(kode_cabang or "").strip().upper()
    if not branch:
        raise NumberingError("Kode cabang wajib diisi.")
    row = cursor.execute(
        "SELECT start_seq_json, aturan_prefix FROM data_cabang WHERE kode_cabang=? LIMIT 1",
        (branch,),
    ).fetchone()
    if not row:
        raise NumberingError(f"Cabang {branch} tidak ditemukan.")
    try:
        starts_raw = json.loads(row[0] or "{}") if row[0] else {}
    except Exception:
        starts_raw = {}
    try:
        rules_raw = json.loads(row[1] or "{}") if row[1] else {}
    except Exception:
        rules_raw = {}
    starts = {
        str(k).strip().upper(): int(v or 0)
        for k, v in starts_raw.items()
        if str(k).strip()
    }
    rules = {
        str(k).strip().upper(): str(v or "").strip().upper()
        for k, v in rules_raw.items()
        if str(k).strip()
    }
    return branch, starts, rules


def _normalize_wilayah(value: str) -> str:
    text = " ".join(str(value or "").strip().upper().split())
    if "KALIMANTAN TIMUR" in text:
        return "KALIMANTAN TIMUR"
    if "KALIMANTAN SELATAN" in text:
        return "KALIMANTAN SELATAN"
    return "DEFAULT"


def resolve_series(cursor, document_type: str, kode_cabang: str, wilayah: str = ""):
    doc = normalize_document_type(document_type)
    branch, starts, rules = _load_branch(cursor, kode_cabang)

    if doc == "INVOICE":
        branch = CENTRAL_INVOICE_BRANCH
        branch, starts, rules = _load_branch(cursor, branch)
        return branch, "INV", 1, DEFAULT_PADDING[doc]

    province = _normalize_wilayah(wilayah)
    if doc == "RESI":
        series = rules.get(province) or rules.get("DEFAULT") or "IND"
        start = starts.get(series, starts.get("DEFAULT", 1000))
        return branch, series, start, DEFAULT_PADDING[doc]

    base = {
        "KALIMANTAN TIMUR": "MT",
        "KALIMANTAN SELATAN": "MS",
    }.get(province, "MI")
    jmark = "J-" if rules.get("KALIMANTAN TIMUR", "").startswith("J-") else ""
    return branch, f"{jmark}{base}", 1, DEFAULT_PADDING[doc]


def _ensure_counter(cursor, branch, doc, series, default_start, default_padding):
    row = cursor.execute(
        """
        SELECT starting_count, current_count, padding, aktif
        FROM numbering_counters
        WHERE kode_cabang=? AND document_type=? AND series_code=?
          AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
        LIMIT 1
        """,
        (branch, doc, series),
    ).fetchone()
    if row:
        return row
    cursor.execute(
        """
        INSERT INTO numbering_counters(
            kode_cabang, document_type, series_code,
            starting_count, current_count, padding, aktif, sync_id
        ) VALUES (?, ?, ?, ?, 0, ?, 1, ?)
        """,
        (branch, doc, series, int(default_start), int(default_padding), str(uuid.uuid4())),
    )
    return int(default_start), 0, int(default_padding), 1


def _format_number(doc, series, sequence, padding, tanggal, suffix=""):
    seq = str(int(sequence)).zfill(max(1, int(padding)))
    if doc == "RESI":
        return f"{series}-{seq}{str(suffix or '').upper()}"
    if doc == "MANIFEST":
        return f"{series}-{seq}"
    yy = str(_as_date(tanggal).year % 100).zfill(2)
    return f"{seq}/INV/MKT-SUB/{yy}"


def _is_local_only_mode() -> bool:
    """DEV_SUPER harus tetap sepenuhnya lokal dan tidak memanggil Supabase."""
    role = str(CURRENT_SESSION.get("role") or "").strip().upper()
    return bool(
        CURRENT_SESSION.get("is_developer")
        or CURRENT_SESSION.get("is_dev_super")
        or CURRENT_SESSION.get("dev_super")
        or role in {"DEV_SUPER", "DEV SUPER"}
    )


def _online_supabase_client():
    """Ambil client hanya untuk sesi user normal yang sudah online."""
    if _is_local_only_mode() or bool(CURRENT_SESSION.get("is_offline_session")):
        return None
    if not str(CURRENT_SESSION.get("auth_email") or "").strip():
        return None
    try:
        from supabase_client import supabase
        if supabase.auth.get_session() is None:
            return None
        return supabase
    except Exception:
        return None


def _drop_legacy_local_reservation_table(cursor) -> None:
    """Buang sisa tabel cadangan dari versi lama; rentangnya tidak dipakai lagi.

    Counter Supabase sudah memajukan high-water saat blok lama dicadangkan.
    Karena itu nomor sisa dari blok lama sengaja tidak diklaim ulang agar tidak
    bertabrakan dengan PC yang mungkin masih menjalankan versi lama.
    """
    cursor.execute(f"DROP TABLE IF EXISTS {LEGACY_LOCAL_RESERVATION_TABLE}")


def _rpc_row(data):
    if isinstance(data, dict):
        return data
    if isinstance(data, (list, tuple)):
        for item in data:
            if isinstance(item, dict):
                return item
    return None


def _allocate_single_remote_sequence(
    cursor,
    branch: str,
    doc: str,
    series: str,
    *,
    local_starting_count: int,
    local_current_count: int,
    local_padding: int,
) -> tuple[int, int, int]:
    """Minta tepat satu nomor ke counter Supabase yang dikunci secara atomik.

    RPC meng-update satu row counter dalam satu statement PostgreSQL. Jika dua
    PC meminta nomor bersamaan, row lock membuat permintaan kedua membaca nilai
    current_count setelah permintaan pertama commit. Tidak ada rentang cadangan.
    """
    branch = str(branch or "").strip().upper()
    doc = normalize_document_type(doc)
    series = str(series or "").strip().upper()
    if not branch or not series:
        raise NumberingError("Cabang dan seri wajib diisi untuk penomoran.")

    client = _online_supabase_client()
    if client is None:
        raise NumberingOfflineError(
            f"Nomor resmi {doc} hanya dapat diterbitkan saat online. "
            "Draft dapat disimpan lokal dan akan diproses setelah koneksi pulih."
        )

    try:
        response = client.rpc(
            "allocate_next_number",
            {
                "p_kode_cabang": branch,
                "p_document_type": doc,
                "p_series_code": series,
                "p_local_starting_count": int(local_starting_count),
                "p_local_current_count": int(local_current_count),
            },
        ).execute()
    except Exception as exc:
        if _is_transport_error(exc):
            raise NumberingOfflineError(
                f"Koneksi ke Supabase terputus saat meminta nomor {doc}. "
                "Draft dapat disimpan lokal dan akan diproses setelah koneksi pulih."
            ) from exc
        raise NumberingError(
            f"Gagal meminta satu nomor {doc} {branch}/{series} ke Supabase. "
            "Data tidak disimpan agar nomor tidak berpotensi duplikat. "
            "Periksa konfigurasi RPC allocate_next_number dan izin counter."
        ) from exc

    row = _rpc_row(getattr(response, "data", None))
    if not row:
        raise NumberingError(
            f"Supabase tidak mengembalikan nomor {doc} untuk {branch}/{series}. "
            "Pastikan counter aktif, sudah tersinkron, dan RPC allocate_next_number tersedia."
        )

    try:
        sequence = int(row.get("sequence_value", row.get("sequence", row.get("current_count"))))
        effective_start = int(row.get("starting_count", local_starting_count))
        padding = max(1, int(row.get("padding", local_padding)))
        server_current = int(row.get("current_count", sequence))
    except (TypeError, ValueError) as exc:
        raise NumberingError("Respons nomor tunggal dari Supabase tidak valid.") from exc

    if sequence < 1 or server_current < sequence or effective_start < 0:
        raise NumberingError("Supabase mengembalikan sequence penomoran yang tidak valid.")

    # Simpan high-water server secara lokal di transaksi caller. Trigger outbox
    # yang ada akan mengirim nilai ini kembali secara monotonic saat sync; sync
    # tidak boleh menurunkan counter server yang mungkin sudah lebih tinggi.
    cursor.execute(
        """
        UPDATE numbering_counters
        SET starting_count=MAX(COALESCE(starting_count,0), ?),
            current_count=MAX(COALESCE(current_count,0), ?),
            padding=?, updated_at=CURRENT_TIMESTAMP
        WHERE kode_cabang=? AND document_type=? AND series_code=?
          AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
        """,
        (effective_start, server_current, padding, branch, doc, series),
    )
    if cursor.rowcount != 1:
        raise NumberingError(
            f"Counter lokal {branch}/{doc}/{series} berubah atau tidak aktif. "
            "Simpan dibatalkan; periksa konfigurasi penomoran dan sinkronkan ulang."
        )

    return sequence, effective_start, padding


def allocate_number_cursor(
    cursor,
    document_type,
    kode_cabang,
    *,
    wilayah="",
    tanggal=None,
    suffix="",
):
    """Alokasikan tepat satu nomor di transaksi SQLite caller.

    User normal wajib meminta nomor resmi ke Supabase saat transaksi disimpan.
    DEV_SUPER tetap lokal karena merupakan lingkungan terisolasi dan tidak
    menyinkronkan nomor produksi.
    """
    doc = normalize_document_type(document_type)
    branch, series, default_start, default_padding = resolve_series(
        cursor, doc, kode_cabang, wilayah
    )
    _pastikan_boleh_tulis_cabang(branch)
    start, current, padding, _aktif = _ensure_counter(
        cursor, branch, doc, series, default_start, default_padding
    )
    start = int(start or 0)
    current = int(current or 0)
    padding = max(1, int(padding or default_padding))

    # Bersihkan sisa rentang dari versi lama. Nomor yang sebelumnya telah
    # dicadangkan tetap dianggap terpakai pada high-water server dan tidak
    # pernah digunakan ulang.
    _drop_legacy_local_reservation_table(cursor)

    if _is_local_only_mode():
        sequence = max(start, current + 1)
        cursor.execute(
            """
            UPDATE numbering_counters
            SET current_count=?, updated_at=CURRENT_TIMESTAMP
            WHERE kode_cabang=? AND document_type=? AND series_code=?
              AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
            """,
            (sequence, branch, doc, series),
        )
        if cursor.rowcount != 1:
            raise NumberingError("Counter penomoran lokal gagal diperbarui.")
    else:
        sequence, start, padding = _allocate_single_remote_sequence(
            cursor,
            branch,
            doc,
            series,
            local_starting_count=start,
            local_current_count=current,
            local_padding=padding,
        )

    nomor = _format_number(doc, series, sequence, padding, tanggal, suffix)
    return NumberingResult(doc, branch, series, sequence, nomor, start, padding)


def peek_next_number(
    document_type,
    kode_cabang,
    *,
    wilayah="",
    tanggal=None,
    suffix="",
    db_name=None,
    allow_offline_preview=False,
):
    """Preview baca-saja; bukan reservasi dan bukan jaminan nomor final.

    Saat online, preview membaca current_count server. Bila diizinkan dan server
    tidak dapat diakses, gunakan high-water lokal hanya sebagai perkiraan UI.
    Nomor resmi tetap dialokasikan atomik dari Supabase saat Simpan.
    """
    doc = normalize_document_type(document_type)
    conn = _conn(db_name)
    try:
        cursor = conn.cursor()
        branch, series, default_start, default_padding = resolve_series(
            cursor, doc, kode_cabang, wilayah
        )
        row = cursor.execute(
            """
            SELECT starting_count,current_count,padding
            FROM numbering_counters
            WHERE kode_cabang=? AND document_type=? AND series_code=?
              AND COALESCE(aktif,0)=1 AND deleted_at IS NULL
            LIMIT 1
            """,
            (branch, doc, series),
        ).fetchone()
        if row is None:
            start, current, padding = default_start, 0, default_padding
        else:
            start, current, padding = row

        if not _is_local_only_mode():
            client = _online_supabase_client()
            remote = None
            if client is not None:
                try:
                    response = (
                        client.table("numbering_counters")
                        .select("starting_count,current_count,padding,aktif,deleted_at")
                        .eq("kode_cabang", branch)
                        .eq("document_type", doc)
                        .eq("series_code", series)
                        .limit(1)
                        .execute()
                    )
                    remote_rows = getattr(response, "data", None) or []
                    remote = _rpc_row(remote_rows)
                except Exception as exc:
                    if not allow_offline_preview:
                        raise NumberingError("Gagal membaca preview counter dari Supabase.") from exc
                    warning_key = (doc, branch, series)
                    if warning_key not in _OFFLINE_PREVIEW_WARNED_KEYS:
                        logger.warning(
                            "Preview %s %s/%s memakai counter lokal karena Supabase tidak dapat dibaca: %s",
                            doc, branch, series, exc,
                        )
                        _OFFLINE_PREVIEW_WARNED_KEYS.add(warning_key)
                else:
                    if not remote:
                        raise NumberingError(
                            f"Counter {branch}/{doc}/{series} belum tersedia di Supabase."
                        )
            elif not allow_offline_preview:
                raise NumberingError(
                    "Preview nomor resmi tidak tersedia saat offline. "
                    "Nomor final tetap dialokasikan saat transaksi disimpan ketika online."
                )

            if remote is not None:
                _OFFLINE_PREVIEW_WARNED_KEYS.discard((doc, branch, series))
                deleted_at = str(remote.get("deleted_at") or "").strip()
                if (
                    str(remote.get("aktif", True)).lower() not in {"true", "1", "t"}
                    or deleted_at
                ):
                    raise NumberingError(
                        f"Counter {branch}/{doc}/{series} tidak aktif di Supabase."
                    )
                start = max(int(start or 0), int(remote.get("starting_count") or 0))
                current = max(int(current or 0), int(remote.get("current_count") or 0))
                padding = max(1, int(remote.get("padding") or padding or default_padding))

        sequence = max(int(start or 0), int(current or 0) + 1)
        nomor = _format_number(doc, series, sequence, int(padding or default_padding), tanggal, suffix)
        return NumberingResult(
            doc,
            branch,
            series,
            sequence,
            nomor,
            int(start or 0),
            int(padding or default_padding),
        )
    finally:
        conn.close()


def _pastikan_boleh_tulis_cabang(kode_cabang):
    branch = str(kode_cabang or "").strip().upper()
    if not cabang_boleh_tulis(branch):
        raise NumberingError(
            f"Cabang {branch} sedang dalam mode VIEW ONLY. Penomoran tidak dapat diubah dari cabang ini."
        )
    return branch


def generate_number(
    document_type,
    kode_cabang,
    *,
    wilayah="",
    tanggal=None,
    suffix="",
    db_name=None,
):
    conn = _conn(db_name)
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = allocate_number_cursor(
            conn.cursor(),
            document_type,
            kode_cabang,
            wilayah=wilayah,
            tanggal=tanggal,
            suffix=suffix,
        )
        conn.commit()
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def update_counter_settings(
    kode_cabang,
    document_type,
    series_code,
    *,
    starting_count,
    padding,
    current_count=None,
    db_name=None,
):
    doc = normalize_document_type(document_type)
    branch = str(kode_cabang or "").strip().upper()
    series = str(series_code or "").strip().upper()
    if str(CURRENT_SESSION.get("role") or "").strip().upper() not in {ROLE_SUPER_APP, "SUPER"}:
        raise NumberingError("Hanya SUPER yang dapat mengubah konfigurasi penomoran.")
    if not branch or not series:
        raise NumberingError("Cabang dan seri wajib diisi.")
    start = int(starting_count)
    pad = max(1, int(padding))
    if start < 0:
        raise NumberingError("Starting Number tidak boleh negatif.")
    conn = _conn(db_name)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT sync_id,current_count FROM numbering_counters WHERE kode_cabang=? AND document_type=? AND series_code=?",
            (branch, doc, series),
        ).fetchone()
        current = int(current_count) if current_count is not None else int(row[1] if row else 0)
        if current < 0:
            raise NumberingError("CURRENT tidak boleh negatif.")
        if row:
            conn.execute(
                """
                UPDATE numbering_counters
                SET starting_count=?, padding=?, current_count=?, aktif=1,
                    deleted_at=NULL, updated_at=CURRENT_TIMESTAMP
                WHERE kode_cabang=? AND document_type=? AND series_code=?
                """,
                (start, pad, current, branch, doc, series),
            )
        else:
            conn.execute(
                """
                INSERT INTO numbering_counters(
                    kode_cabang,document_type,series_code,
                    starting_count,current_count,padding,aktif,sync_id
                ) VALUES (?,?,?,?,?,?,1,?)
                """,
                (branch, doc, series, start, current, pad, str(uuid.uuid4())),
            )
        # Hapus tabel cadangan versi lama bila masih ada. Tidak ada rentang
        # lokal yang digunakan oleh allocator baru.
        conn.execute(f"DROP TABLE IF EXISTS {LEGACY_LOCAL_RESERVATION_TABLE}")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


__all__ = [
    "ALLOWED_DOCUMENT_TYPES",
    "DEFAULT_PADDING",
    "CENTRAL_INVOICE_BRANCH",
    "NumberingError",
    "NumberingResult",
    "allocate_number_cursor",
    "generate_number",
    "peek_next_number",
    "normalize_document_type",
    "resolve_series",
    "update_counter_settings",
]