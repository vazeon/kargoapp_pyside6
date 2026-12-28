# config.py
import base64
import copy
import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from supabase_client import supabase


def _is_network_error(exc: BaseException) -> bool:
    """Kenali kegagalan jaringan sementara, termasuk exception yang dibungkus SDK."""
    current = exc
    visited = set()
    markers = (
        "connecterror", "connecttimeout", "connectionerror", "readerror",
        "writeerror", "pooltimeout", "proxyerror", "remoteprotocolerror",
        "networkerror", "getaddrinfo failed", "name or service not known",
        "temporary failure in name resolution", "network is unreachable",
        "connection reset", "connection refused", "connection aborted",
        "remote end closed", "winerror 10054", "winerror 10060",
        "errno 11001", "errno 10054", "errno 10060", "timed out",
        "timeout", "forcibly closed",
    )
    transient_http_statuses = {408, 425, 429, 500, 502, 503, 504, 522, 523, 524}

    while current is not None and id(current) not in visited:
        visited.add(id(current))
        text = str(current).lower()
        name = type(current).__name__.lower()
        if any(marker in text or marker in name for marker in markers):
            return True
        try:
            status = int(getattr(current, "status_code", 0) or 0)
        except (TypeError, ValueError):
            status = 0
        if status in transient_http_statuses:
            return True
        current = current.__cause__ or current.__context__
    return False


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATABASE_NAME = "database_cargo.db"
# sandbox db file
DEVELOPER_DATABASE_NAME = "database_cargo_dev.db"


def _normalisasi_path_database(path_value: Any) -> str:
    """Menghasilkan path database absolut relatif terhadap folder aplikasi."""
    raw_path = str(path_value or "").strip() or DEFAULT_DATABASE_NAME
    database_path = Path(raw_path)
    if not database_path.is_absolute():
        database_path = BASE_DIR / database_path
    return str(database_path.resolve())

db_aktif = _normalisasi_path_database(
    os.getenv("KARGO_DATABASE_PATH", DEFAULT_DATABASE_NAME)
)

# Hak akses cabang operasional Mahkota:
# - SUPER dan user home SURABAYA (SBY): FULL ke seluruh cabang.
# - User home cabang lain: FULL ke home, VIEW ONLY ke semua cabang lainnya.
CENTRAL_BRANCH_ROLES = {"SUPER_ADMIN"}
CENTRAL_FULL_ACCESS_HOME_BRANCHES = {"SBY"}
# Master kapal adalah data master global yang hanya dikelola dari kantor pusat Surabaya.
MASTER_KAPAL_ADMIN_HOME_BRANCHES = {"SBY"}
BRANCH_ACCESS_FULL = "FULL"
BRANCH_ACCESS_VIEW = "VIEW"

def _session_default(database_path: str) -> Dict[str, Any]:
    return {
        "id_user": "",
        "username": "",
        "nama_lengkap": "",
        "auth_email": "",
        "role": "",
        "kode_cabang": "",
        "nama_cabang": "",
        "home_kode_cabang": "",
        "home_nama_cabang": "",
        "allowed_branches": [],
        "active_access_mode": BRANCH_ACCESS_FULL,
        "db_name": database_path,
        "resi_prefix": "INV",
        "aturan_prefix": {},
        "is_developer": False,
        "is_offline_session": False,
        "can_edit_settings": False,
    }


CURRENT_SESSION = _session_default(db_aktif)


def reset_current_session() -> None:
    """Mengosongkan sesi login dan kembali ke database online/default."""
    CURRENT_SESSION.clear()
    CURRENT_SESSION.update(_session_default(db_aktif))


def refresh_settings_permission() -> bool:
    role = str(CURRENT_SESSION.get("role") or "").strip().upper()
    if bool(CURRENT_SESSION.get("is_developer")) or role in {"SUPER", "SUPER_ADMIN"}:
        CURRENT_SESSION["can_edit_settings"] = True
        return True

    CURRENT_SESSION["can_edit_settings"] = False
    if bool(CURRENT_SESSION.get("is_offline_session")):
        return False
    if not str(CURRENT_SESSION.get("auth_email") or "").strip():
        return False
    if not str(CURRENT_SESSION.get("id_user") or "").strip():
        return False

    try:
        response = supabase.rpc("kargo_user_can_edit_settings").execute()
        value = getattr(response, "data", False)
        if isinstance(value, list):
            value = value[0] if value else False
        if isinstance(value, dict):
            value = value.get("kargo_user_can_edit_settings", value.get("can_edit_settings", False))
        if isinstance(value, str):
            value = value.strip().lower() in {"true", "1", "yes", "t"}
        allowed = bool(value)
    except Exception as exc:
        print(f"INFO: Izin edit Pengaturan tidak dapat diverifikasi; akses dikunci: {exc}")
        allowed = False

    CURRENT_SESSION["can_edit_settings"] = allowed
    return allowed


def boleh_edit_pengaturan_session() -> bool:
    """Hak edit Pengaturan untuk sesi aktif; SUPER_ADMIN tetap selalu penuh."""
    role = str(CURRENT_SESSION.get("role") or "").strip().upper()
    return (
        bool(CURRENT_SESSION.get("is_developer"))
        or role in {"SUPER", "SUPER_ADMIN"}
        or bool(CURRENT_SESSION.get("can_edit_settings"))
    )


def _performance_phase(label: str):
    """Timer opsional yang memakai reporter performa yang sudah tersedia.

    Saat profiling nonaktif, fungsi langsung mengembalikan nullcontext sehingga
    perilaku normal tetap sama dan tidak menambah import service saat startup.
    """
    if os.environ.get("KARGO_PERF_LOG", "").strip() != "1":
        return nullcontext()
    try:
        from services.database_service import performance_timer
        return performance_timer(label, threshold=0.02)
    except Exception:
        # Alat ukur tidak boleh mengubah hasil autentikasi atau branch access.
        return nullcontext()


def _emit_login_progress(callback: Any, message: str) -> None:
    """Kirim status login secara best-effort tanpa memengaruhi autentikasi."""
    if not callable(callback):
        return
    try:
        callback(str(message or "").strip())
    except Exception:
        # Callback UI hanya peningkatan UX; kegagalannya tidak boleh menggagalkan login.
        pass


# Akun developer opsional; username dapat dioverride melalui environment.
DEVELOPER_USERNAME = str(
    os.getenv("KARGO_DEV_USERNAME", "DEV_SUPER") or "DEV_SUPER"
).strip().upper()
# Password developer hanya dibaca dari environment, bukan dari file konfigurasi.
# .env lokal tetap dibaca oleh supabase_client.py melalui load_dotenv().
DEVELOPER_PASSWORD = str(os.getenv("KARGO_DEV_PASSWORD", "") or "")

DEVELOPER_ACCOUNTS = (
    {DEVELOPER_USERNAME: DEVELOPER_PASSWORD}
    if DEVELOPER_PASSWORD
    else {}
)
DEV_PREFIX_RULES = {
    "PROVINSI A": "A",
    "PROVINSI B": "B",
    "PROVINSI C": "C",
    "DEFAULT": "SYS",
}

ROLE_SUPER_DB = "SUPER"
ROLE_SUPER_APP = "SUPER_ADMIN"
ROLE_ADMIN_APP = "ADMIN"


_PASSWORD_HASH_PREFIX = "pbkdf2_sha256$"
_PASSWORD_HASH_ITERATIONS = 310_000


def hash_password_lokal(password: Any) -> str:
    """Hash password akun lokal untuk kolom manajemen_user.password.

    Format: pbkdf2_sha256$<iterasi>$<salt b64>$<digest b64>. Password
    asli tidak pernah disimpan, sehingga kebocoran file database tidak
    langsung membocorkan password user lokal.
    """
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(password or "").encode("utf-8"),
        salt,
        _PASSWORD_HASH_ITERATIONS,
    )
    return (
        f"{_PASSWORD_HASH_PREFIX}{_PASSWORD_HASH_ITERATIONS}$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(digest).decode('ascii')}"
    )


def _password_tersimpan_plaintext(password_tersimpan: Any) -> bool:
    tersimpan = str(password_tersimpan or "")
    return bool(tersimpan) and not tersimpan.startswith(_PASSWORD_HASH_PREFIX)


def _password_sama(password_input: Any, password_tersimpan: Any) -> bool:
    """Verifikasi password lokal terhadap hash, atau plaintext legacy.

    Plaintext hanya diterima agar akun lama tetap dapat login satu kali;
    pemanggil login menggantinya dengan hash setelah verifikasi berhasil.
    Password kosong tidak pernah dianggap cocok.
    """
    masukan = str(password_input or "")
    tersimpan = str(password_tersimpan or "")
    if not masukan or not tersimpan:
        return False
    if not tersimpan.startswith(_PASSWORD_HASH_PREFIX):
        return hmac.compare_digest(masukan, tersimpan)
    try:
        _, iterasi, salt_b64, digest_b64 = tersimpan.split("$", 3)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac(
            "sha256", masukan.encode("utf-8"), salt, int(iterasi)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)

def _verifikasi_login_supabase(
    email: str,
    password: str,
    progress_callback=None,
    *,
    preserve_session_on_network_failure: bool = False,
    allow_offline_fallback: bool = True,
    cancel_event=None,
) -> Optional[Tuple[bool, str, str]]:
    CURRENT_SESSION["db_name"] = db_aktif
    authenticated = False
    login_complete = False
    failure_exc = None

    def _check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError(
                "Pemulihan session dibatalkan karena aplikasi sedang ditutup."
            )

    try:
        _check_cancelled()
        _emit_login_progress(progress_callback, "MENGHUBUNGI SERVER...")
        with _performance_phase("Auth.supabase_sign_in"):
            response = supabase.auth.sign_in_with_password({
                "email": str(email).strip(),
                "password": str(password),
            })

        user = getattr(response, "user", None)
        if user is None:
            return False, None, None

        user_id = str(getattr(user, "id", "") or "").strip()
        if not user_id:
            return False, None, None
        authenticated = True
        _check_cancelled()
        _emit_login_progress(progress_callback, "MEMUAT PROFIL...")

        def _is_jwt_issued_at_future(exc: BaseException) -> bool:
            code = str(getattr(exc, "code", "") or "").upper()
            message = str(getattr(exc, "message", "") or "").lower()
            detail = f"{exc} {code} {message}".lower()
            return "pgrst303" in detail or "jwt issued at future" in detail

        def _execute_read_with_one_retry(query_factory, perf_label: str):
            for attempt in range(2):
                try:
                    with _performance_phase(perf_label):
                        return query_factory().execute()
                except Exception as exc:
                    if attempt == 0 and _is_jwt_issued_at_future(exc):
                        _emit_login_progress(
                            progress_callback,
                            "MENYESUAIKAN KONEKSI SERVER...",
                        )
                        if cancel_event is not None:
                            if cancel_event.wait(1.0):
                                raise InterruptedError(
                                    "Pemulihan session dibatalkan karena aplikasi sedang ditutup."
                                )
                        else:
                            time.sleep(1.0)
                        continue
                    raise
            raise RuntimeError("Permintaan baca Supabase gagal setelah retry.")

        _check_cancelled()
        profile_response = _execute_read_with_one_retry(
            lambda: (
                supabase
                .table("user_profiles")
                .select(
                    "id, username, role, nama_lengkap, kode_cabang, "
                    "status_user, auth_email"
                )
                .eq("id", user_id)
                .single()
            ),
            "Auth.supabase_profile_query",
        )

        _check_cancelled()
        _emit_login_progress(progress_callback, "MEMUAT DAFTAR CABANG...")
        cabang_response = _execute_read_with_one_retry(
            lambda: (
                supabase
                .table("data_cabang")
                .select(
                    "kode_cabang, nama_cabang, resi_prefix, aturan_prefix"
                )
                .neq("kode_cabang", "DEV_SYS")
                .order("nama_cabang", desc=False)
            ),
            "Auth.supabase_branch_list_query",
        )
        _check_cancelled()

        profile = profile_response.data
        if not isinstance(profile, dict):
            return False, None, None

        status_user = str(
            profile.get("status_user") or "AKTIF"
        ).strip().upper()
        if status_user != "AKTIF":
            return False, None, None

        kode_cabang = str(profile.get("kode_cabang") or "").strip().upper()
        if not kode_cabang:
            raise RuntimeError(
                "Akun Supabase belum memiliki kode_cabang. Lengkapi penetapan cabang user."
            )

        role_db = str(
            profile.get("role") or "ADMIN"
        ).strip().upper()
        role = ROLE_SUPER_APP if role_db == ROLE_SUPER_DB else ROLE_ADMIN_APP

        username = str(
            profile.get("username") or email
        ).strip()
        nama_lengkap = str(
            profile.get("nama_lengkap") or username
        ).strip()
        auth_email = str(
            profile.get("auth_email") or email
        ).strip()

        server_branch_rows = [
            row for row in (cabang_response.data or [])
            if isinstance(row, dict)
        ]
        cabang = next(
            (
                row for row in server_branch_rows
                if str(row.get("kode_cabang") or "").strip().upper() == kode_cabang
            ),
            None,
        )
        if cabang is None:
            raise RuntimeError(
                f"Cabang utama '{kode_cabang}' tidak ditemukan di data_cabang."
            )

        nama_cabang = str(
            cabang.get("nama_cabang") or kode_cabang
        ).strip()
        resi_prefix = str(
            cabang.get("resi_prefix") or "INV"
        ).strip().upper() or "INV"
        aturan_prefix = _parse_prefix_rules(
            cabang.get("aturan_prefix"),
            resi_prefix,
        )

        CURRENT_SESSION.update({
            "id_user": user_id,
            "username": username,
            "nama_lengkap": nama_lengkap,
            "auth_email": auth_email,
            "role": role,
            "kode_cabang": kode_cabang,
            "nama_cabang": nama_cabang,
            "home_kode_cabang": kode_cabang,
            "home_nama_cabang": nama_cabang,
            "resi_prefix": resi_prefix,
            "aturan_prefix": aturan_prefix,
            "is_developer": False,
            "is_offline_session": False,
            "can_edit_settings": False,
        })
        _emit_login_progress(progress_callback, "MEMERIKSA AKSES CABANG...")
        refresh_akses_cabang_session(supabase_branch_rows=server_branch_rows)
        refresh_settings_permission()
        login_complete = True
        return True, role, nama_lengkap

    except Exception as exc:
        failure_exc = exc
        if cancel_event is not None and cancel_event.is_set():
            raise

        if _is_network_error(exc):
            if not authenticated and allow_offline_fallback:
                cached = _verifikasi_login_offline_cache(email, password)
                if cached:
                    print(
                        "INFO: Offline login aktif — memakai cache akun lokal "
                        f"({str(email).strip()}).",
                        flush=True,
                    )
                    return cached
                print(
                    "INFO: Supabase offline dan akun ini belum pernah login online "
                    "di komputer ini.",
                    flush=True,
                )

            if authenticated and preserve_session_on_network_failure:
                raise
        else:
            print(f"WARNING: Login Supabase gagal: {exc}", flush=True)
        return False, None, None
    finally:
        cancelled = cancel_event is not None and cancel_event.is_set()
        transient_recovery_failure = (
            preserve_session_on_network_failure
            and failure_exc is not None
            and _is_network_error(failure_exc)
        )
        if (
            authenticated
            and not login_complete
            and not cancelled
            and not transient_recovery_failure
        ):
            try:
                supabase.auth.sign_out()
            except Exception:
                pass
            reset_current_session()


def _verifikasi_login_developer(
    username: str,
    password: str,
) -> Optional[Tuple[bool, str, str]]:
    """Login developer selalu memakai database sandbox offline terpisah."""
    if not DEVELOPER_PASSWORD:
        return None
    if not (
        hmac.compare_digest(username, DEVELOPER_USERNAME)
        and _password_sama(password, DEVELOPER_PASSWORD)
    ):
        return None

    reset_current_session()
    from database_manager import init_db

    CURRENT_SESSION["db_name"] = init_db(
        _normalisasi_path_database(DEVELOPER_DATABASE_NAME)
    )
    CURRENT_SESSION.update({
        "auth_email": "",
        "id_user": DEVELOPER_USERNAME,
        "nama_lengkap": "DEVELOPER UTAMA",
        "username": DEVELOPER_USERNAME,
        "role": "SUPER_ADMIN",
        "kode_cabang": "DEV_SYS",
        "nama_cabang": "SUPER MODE (DEV)",
        "home_kode_cabang": "DEV_SYS",
        "home_nama_cabang": "SUPER MODE (DEV)",
        "resi_prefix": "SYS",
        "aturan_prefix": DEV_PREFIX_RULES.copy(),
        "is_developer": True,
        "is_offline_session": False,
        "can_edit_settings": True,
    })
    refresh_akses_cabang_session()
    return True, "SUPER_ADMIN", "DEVELOPER UTAMA"


def _parse_prefix_rules(
    aturan_prefix: Any,
    default_prefix: str,
) -> Dict[str, str]:
    """Mengubah aturan prefix JSON menjadi dictionary yang valid."""
    if isinstance(aturan_prefix, dict):
        parsed = aturan_prefix
    else:
        try:
            parsed = json.loads(str(aturan_prefix or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None

    if isinstance(parsed, dict):
        return {str(key): str(value) for key, value in parsed.items()}
    return {"DEFAULT": str(default_prefix or "INV")}


def _ambil_data_login_user(database_path: str, username: str):
    with sqlite3.connect(database_path, timeout=20.0) as conn:
        return conn.execute(
            """
            SELECT
                u.id_user, u.password, u.role, u.nama_lengkap, u.kode_cabang,
                c.nama_cabang, c.resi_prefix, c.aturan_prefix,
                COALESCE(u.status_user, 'AKTIF')
            FROM manajemen_user AS u
            INNER JOIN data_cabang AS c ON u.kode_cabang = c.kode_cabang
            WHERE UPPER(u.username) = ?
            LIMIT 1
            """,
            (username,),
        ).fetchone()


def _mode_akses_cabang(kode_cabang: Any, *, home_kode_cabang: Any = None, role: Any = None, is_developer: bool = None) -> str:
    """Tentukan mode akses cabang aktif secara konsisten di seluruh aplikasi."""
    kode = str(kode_cabang or "").strip().upper()
    home = str(home_kode_cabang or CURRENT_SESSION.get("home_kode_cabang") or "").strip().upper()
    role_bersih = str(role or CURRENT_SESSION.get("role") or "ADMIN").strip().upper()
    developer = bool(CURRENT_SESSION.get("is_developer") if is_developer is None else is_developer)

    if developer or role_bersih in CENTRAL_BRANCH_ROLES:
        return BRANCH_ACCESS_FULL
    if home in CENTRAL_FULL_ACCESS_HOME_BRANCHES:
        return BRANCH_ACCESS_FULL
    if kode and kode == home:
        return BRANCH_ACCESS_FULL
    return BRANCH_ACCESS_VIEW


def cabang_boleh_baca(kode_cabang: Any) -> bool:
    """Periksa apakah cabang target termasuk scope baca sesi aktif."""
    target = str(kode_cabang or "").strip().upper()
    if not target or target == "DEV_SYS":
        return False
    allowed = {
        str(item.get("kode_cabang") or "").strip().upper()
        for item in (CURRENT_SESSION.get("allowed_branches") or [])
        if str(item.get("kode_cabang") or "").strip()
    }
    return target in allowed


def cabang_boleh_tulis(kode_cabang: Any = None) -> bool:
    """True hanya bila user aktif mempunyai hak tulis pada cabang target."""
    target = str(kode_cabang or CURRENT_SESSION.get("kode_cabang") or "").strip().upper()
    return _mode_akses_cabang(target) == BRANCH_ACCESS_FULL


def mode_akses_cabang(kode_cabang: Any = None) -> str:
    """Mode FULL/VIEW untuk cabang yang sedang dibuka."""
    target = str(kode_cabang or CURRENT_SESSION.get("kode_cabang") or "").strip().upper()
    return _mode_akses_cabang(target)


def _ambil_cabang_diizinkan(
    database_path: str,
    *,
    id_user: str,
    role: str,
    home_kode_cabang: str,
    is_developer: bool = False,
):
    home = str(home_kode_cabang or "").strip().upper()
    role_bersih = str(role or CURRENT_SESSION.get("role") or "ADMIN").strip().upper()

    with sqlite3.connect(database_path, timeout=20.0) as conn:
        rows = conn.execute(
            """
            SELECT kode_cabang, nama_cabang, resi_prefix, aturan_prefix
            FROM data_cabang
            WHERE UPPER(kode_cabang) <> 'DEV_SYS'
            ORDER BY CASE WHEN UPPER(kode_cabang) = ? THEN 0 ELSE 1 END,
                     nama_cabang COLLATE NOCASE, kode_cabang
            """,
            (home,),
        ).fetchall()

    hasil = []
    for kode, nama, prefix, aturan in rows:
        kode_bersih = str(kode or "").strip().upper()
        if not kode_bersih:
            continue
        prefix_bersih = str(prefix or "INV").strip().upper() or "INV"
        hasil.append({
            "kode_cabang": kode_bersih,
            "nama_cabang": str(nama or kode_bersih).strip(),
            "resi_prefix": prefix_bersih,
            "aturan_prefix": _parse_prefix_rules(aturan, prefix_bersih),
            "access_mode": _mode_akses_cabang(
                kode_bersih,
                home_kode_cabang=home,
                role=role_bersih,
                is_developer=is_developer,
            ),
        })
    return hasil

def _ambil_cabang_diizinkan_supabase(
    *,
    home: str,
    role: str,
    branch_rows: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Muat seluruh cabang operasional dari Supabase untuk dropdown."""
    user_id = str(CURRENT_SESSION.get("id_user") or "").strip()
    if not user_id or not str(CURRENT_SESSION.get("auth_email") or "").strip():
        raise RuntimeError("Identitas sesi online belum lengkap untuk memuat daftar cabang.")

    if branch_rows is None:
        with _performance_phase("BranchScope.supabase_data_cabang_query"):
            branch_response = (
                supabase
                .table("data_cabang")
                .select("kode_cabang, nama_cabang, resi_prefix, aturan_prefix")
                .neq("kode_cabang", "DEV_SYS")
                .order("nama_cabang", desc=False)
                .execute()
            )
        branch_rows = branch_response.data or []
    else:
        branch_rows = [row for row in branch_rows if isinstance(row, dict)]

    hasil = []
    for row in branch_rows:
        kode = str(row.get("kode_cabang") or "").strip().upper()
        if not kode or kode == "DEV_SYS":
            continue
        prefix = str(row.get("resi_prefix") or "INV").strip().upper() or "INV"
        hasil.append({
            "kode_cabang": kode,
            "nama_cabang": str(row.get("nama_cabang") or kode).strip(),
            "resi_prefix": prefix,
            "aturan_prefix": _parse_prefix_rules(row.get("aturan_prefix"), prefix),
            "access_mode": _mode_akses_cabang(
                kode,
                home_kode_cabang=home,
                role=role,
                is_developer=False,
            ),
        })
    hasil.sort(
        key=lambda item: (
            0 if item["kode_cabang"] == home else 1,
            item["nama_cabang"].lower(),
            item["kode_cabang"],
        )
    )
    return hasil

def refresh_akses_cabang_session(
    *,
    supabase_branch_rows: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Segarkan daftar cabang dari Supabase; cache lokal hanya untuk offline."""
    database_path = str(CURRENT_SESSION.get("db_name") or db_aktif)
    home = str(
        CURRENT_SESSION.get("home_kode_cabang")
        or CURRENT_SESSION.get("kode_cabang")
        or ""
    ).strip().upper()
    role = str(CURRENT_SESSION.get("role") or "ADMIN").strip().upper()
    is_developer = bool(CURRENT_SESSION.get("is_developer"))

    if not is_developer and not home:
        raise RuntimeError(
            "Akun belum memiliki cabang utama. Periksa kode_cabang user pada Supabase."
        )

    branches = []
    online_source_succeeded = False
    if not is_developer and str(CURRENT_SESSION.get("auth_email") or "").strip():
        try:
            with _performance_phase("BranchScope.supabase_total"):
                branches = _ambil_cabang_diizinkan_supabase(
                    home=home,
                    role=role,
                    branch_rows=supabase_branch_rows,
                )
            online_source_succeeded = True
        except Exception as exc:
            # Cache lokal hanya dipakai untuk kegagalan jaringan. Error skema,
            # izin Supabase, atau identitas sesi harus terlihat dan tidak boleh
            # diam-diam diganti dengan katalog lokal yang mungkin sudah usang.
            if not _is_network_error(exc):
                raise RuntimeError(
                    f"Gagal memuat daftar cabang dari Supabase: {exc}"
                ) from exc
            print(f"INFO: Jaringan Supabase tidak tersedia, mencoba cache lokal: {exc}")

    if online_source_succeeded and not branches:
        raise RuntimeError("Tabel data_cabang Supabase tidak memiliki cabang operasional.")

    if not branches:
        try:
            with _performance_phase("BranchScope.sqlite_fallback"):
                branches = _ambil_cabang_diizinkan(
                    database_path,
                    id_user=str(CURRENT_SESSION.get("id_user") or ""),
                    role=role,
                    home_kode_cabang=home,
                    is_developer=is_developer,
                )
        except sqlite3.Error as exc:
            print(f"WARNING: Gagal memuat cache branch: {exc}")
            branches = []

    if not branches:
        if is_developer:
            raise RuntimeError("Daftar cabang operasional di database sandbox belum tersedia.")
        raise RuntimeError(
            "Daftar cabang tidak dapat dimuat dari Supabase maupun cache lokal. "
            "Pastikan tabel data_cabang memiliki cabang aktif."
        )

    CURRENT_SESSION["allowed_branches"] = branches
    allowed_codes = {item["kode_cabang"] for item in branches}
    current = str(CURRENT_SESSION.get("kode_cabang") or "").strip().upper()

    if is_developer and current == "DEV_SYS":
        target = branches[0]["kode_cabang"]
    else:
        target = current if current in allowed_codes else home
        if not target or target not in allowed_codes:
            raise RuntimeError(
                f"Cabang utama akun {home or '(kosong)'} tidak ditemukan pada tabel data_cabang."
            )

    if target != current:
        if not aktifkan_cabang_session(target, refresh_access=False):
            raise RuntimeError(f"Cabang {target} gagal diaktifkan pada sesi pengguna.")
    else:
        CURRENT_SESSION["active_access_mode"] = _mode_akses_cabang(
            target,
            home_kode_cabang=home,
            role=role,
            is_developer=is_developer,
        )
    return branches

def aktifkan_cabang_session(kode_cabang: Any, *, refresh_access: bool = True) -> bool:
    """Ganti cabang operasional aktif setelah memvalidasi branch scope user."""
    kode = str(kode_cabang or "").strip().upper()
    if not kode or kode == "__ALL__":
        return False
    if refresh_access:
        refresh_akses_cabang_session()
    branches = CURRENT_SESSION.get("allowed_branches") or []
    target = next(
        (item for item in branches if str(item.get("kode_cabang", "")).upper() == kode),
        None,
    )
    if not target:
        return False
    access_mode = str(target.get("access_mode") or _mode_akses_cabang(kode)).strip().upper()
    CURRENT_SESSION.update({
        "kode_cabang": kode,
        "nama_cabang": str(target.get("nama_cabang") or kode),
        "resi_prefix": str(target.get("resi_prefix") or "INV").strip().upper() or "INV",
        "aturan_prefix": dict(target.get("aturan_prefix") or {}),
        "active_access_mode": access_mode,
    })
    return True


def _terapkan_session_user(username: str, row) -> str:
    (
        id_user, _, db_role, db_nama, kode_cabang,
        nama_cabang, resi_prefix, aturan_prefix, _status_user,
    ) = row
    resolved_prefix = str(resi_prefix or "INV").strip().upper() or "INV"
    kode_home = str(kode_cabang or "").strip().upper()
    if not kode_home:
        raise RuntimeError("Akun lokal belum memiliki kode_cabang yang valid.")
    nama_home = str(nama_cabang or kode_home).strip()
    db_role_bersih = str(db_role or "ADMIN").strip().upper()
    role_app = ROLE_SUPER_APP if db_role_bersih in {"SUPER", "SUPER_ADMIN"} else ROLE_ADMIN_APP

    CURRENT_SESSION.update({
        "id_user": str(id_user or "").strip(),
        "username": username,
        "nama_lengkap": str(db_nama or username),
        "role": role_app,
        "kode_cabang": kode_home,
        "nama_cabang": nama_home,
        "home_kode_cabang": kode_home,
        "home_nama_cabang": nama_home,
        "resi_prefix": resolved_prefix,
        "aturan_prefix": _parse_prefix_rules(aturan_prefix, resolved_prefix),
        "is_developer": False,
        "is_offline_session": True,
        "can_edit_settings": role_app == ROLE_SUPER_APP,
    })
    refresh_akses_cabang_session()
    return str(db_nama or username)


def _verifikasi_login_offline_cache(
    identifier: Any,
    password: Any = "",
) -> Optional[Tuple[bool, str, str]]:
    ident = str(identifier or "").strip()
    secret = str(password or "")
    if not ident or not secret:
        return None

    try:
        from session_store import load_offline_login_cache
        cached_profile = load_offline_login_cache(ident, secret)
    except Exception:
        cached_profile = None

    if isinstance(cached_profile, dict) and cached_profile.get("id_user"):
        branches = cached_profile.get("allowed_branches") or []
        normalized_branches = []
        for item in branches:
            if not isinstance(item, dict):
                continue
            kode = str(item.get("kode_cabang") or "").strip().upper()
            if not kode:
                continue
            normalized_branches.append({
                "kode_cabang": kode,
                "nama_cabang": str(item.get("nama_cabang") or kode).strip(),
                "resi_prefix": str(item.get("resi_prefix") or "INV").strip().upper() or "INV",
                "aturan_prefix": _parse_prefix_rules(
                    item.get("aturan_prefix"),
                    str(item.get("resi_prefix") or "INV"),
                ),
                "access_mode": str(item.get("access_mode") or BRANCH_ACCESS_FULL).strip().upper(),
            })

        home = str(cached_profile.get("home_kode_cabang") or cached_profile.get("kode_cabang") or "").strip().upper()
        current = str(cached_profile.get("kode_cabang") or home).strip().upper()
        if not home or not current:
            return None
        if not normalized_branches:
            normalized_branches = [{
                "kode_cabang": current,
                "nama_cabang": str(cached_profile.get("nama_cabang") or current).strip(),
                "resi_prefix": str(cached_profile.get("resi_prefix") or "INV").strip().upper() or "INV",
                "aturan_prefix": _parse_prefix_rules(
                    cached_profile.get("aturan_prefix"),
                    str(cached_profile.get("resi_prefix") or "INV"),
                ),
                "access_mode": BRANCH_ACCESS_FULL,
            }]

        allowed_codes = {item["kode_cabang"] for item in normalized_branches}
        if current not in allowed_codes:
            current = home if home in allowed_codes else normalized_branches[0]["kode_cabang"]

        active = next(item for item in normalized_branches if item["kode_cabang"] == current)
        role = str(cached_profile.get("role") or ROLE_ADMIN_APP).strip().upper()
        CURRENT_SESSION.update({
            "id_user": str(cached_profile.get("id_user") or "").strip(),
            "username": str(cached_profile.get("username") or ident).strip(),
            "nama_lengkap": str(cached_profile.get("nama_lengkap") or ident).strip(),
            "auth_email": "",
            "role": ROLE_SUPER_APP if role in {ROLE_SUPER_APP, ROLE_SUPER_DB} else ROLE_ADMIN_APP,
            "kode_cabang": current,
            "nama_cabang": str(active.get("nama_cabang") or current),
            "home_kode_cabang": home,
            "home_nama_cabang": str(cached_profile.get("home_nama_cabang") or home),
            "allowed_branches": normalized_branches,
            "active_access_mode": str(active.get("access_mode") or BRANCH_ACCESS_FULL),
            "resi_prefix": str(active.get("resi_prefix") or cached_profile.get("resi_prefix") or "INV").strip().upper() or "INV",
            "aturan_prefix": dict(active.get("aturan_prefix") or {}),
            "is_developer": False,
            "is_offline_session": True,
            "can_edit_settings": role in {ROLE_SUPER_APP, ROLE_SUPER_DB},
            "db_name": db_aktif,
        })
        refresh_akses_cabang_session()
        return True, CURRENT_SESSION["role"], CURRENT_SESSION["nama_lengkap"]

    # Backward-compatible fallback: cache profil lama yang tersimpan di SQLite.
    try:
        database_path = str(CURRENT_SESSION.get("db_name") or db_aktif)
        candidates = [ident.upper()]
        if "@" in ident:
            local_part = ident.split("@", 1)[0].strip()
            if local_part and local_part.upper() not in candidates:
                candidates.append(local_part.upper())
        with sqlite3.connect(database_path, timeout=5.0) as conn:
            row = None
            for candidate in candidates:
                row = conn.execute(
                    """
                    SELECT
                        u.id_user, u.role, u.nama_lengkap, u.kode_cabang,
                        c.nama_cabang, c.resi_prefix, c.aturan_prefix,
                        COALESCE(u.status_user, 'AKTIF')
                    FROM manajemen_user AS u
                    INNER JOIN data_cabang AS c ON u.kode_cabang = c.kode_cabang
                    WHERE UPPER(u.username) = ?
                    LIMIT 1
                    """,
                    (candidate,),
                ).fetchone()
                if row is not None:
                    break
        if row is None:
            return None
        (id_user, db_role, nama_lengkap, kode_cabang, nama_cabang,
         resi_prefix, aturan_prefix, status_user) = row
        if str(status_user or "AKTIF").strip().upper() != "AKTIF":
            return None
        if not str(kode_cabang or "").strip():
            return None
        username = str(ident).strip().upper()
        role = ROLE_SUPER_APP if str(db_role or "ADMIN").strip().upper() in {"SUPER", "SUPER_ADMIN"} else ROLE_ADMIN_APP
        CURRENT_SESSION.update({
            "id_user": str(id_user or "").strip(),
            "username": username,
            "nama_lengkap": str(nama_lengkap or username).strip(),
            "auth_email": "",
            "role": role,
            "kode_cabang": str(kode_cabang or "").strip().upper(),
            "nama_cabang": str(nama_cabang or kode_cabang or "").strip(),
            "home_kode_cabang": str(kode_cabang or "").strip().upper(),
            "home_nama_cabang": str(nama_cabang or kode_cabang or "").strip(),
            "resi_prefix": str(resi_prefix or "INV").strip().upper() or "INV",
            "aturan_prefix": _parse_prefix_rules(aturan_prefix, resi_prefix),
            "is_developer": False,
            "is_offline_session": True,
            "can_edit_settings": role == ROLE_SUPER_APP,
        })
        refresh_akses_cabang_session()
        return True, role, CURRENT_SESSION["nama_lengkap"]
    except sqlite3.Error as exc:
        print(f"INFO: Cache login offline tidak tersedia: {exc}")
        return None


def verifikasi_login_sistem(
    username_input: Any,
    password_input: Any,
    progress_callback=None,
    *,
    preserve_session_on_network_failure: bool = False,
    allow_offline_fallback: bool = True,
    cancel_event=None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Memverifikasi login dan memilih database sesuai mode akun.

    - Email/Supabase -> database_cargo.db (online)
    - DEV_SUPER      -> database_cargo_dev.db (offline sandbox)
    """
    login_identifier = str(username_input or "").strip()
    username = login_identifier.upper()
    # Password bersifat case/whitespace-sensitive: jangan trim nilai yang
    # akan diverifikasi ke Supabase, database lokal, atau cache offline.
    password = str(password_input or "")
    if not username or not password.strip():
        return False, None, None

    # Setiap login menentukan target DB lebih dahulu agar pergantian
    # dev_super <-> akun Supabase tidak pernah mewarisi DB sesi sebelumnya.
    if "@" in login_identifier:
        CURRENT_SESSION["db_name"] = db_aktif
        return _verifikasi_login_supabase(
            login_identifier,
            password,
            progress_callback=progress_callback,
            preserve_session_on_network_failure=preserve_session_on_network_failure,
            allow_offline_fallback=allow_offline_fallback,
            cancel_event=cancel_event,
        )

    # DEV_SUPER adalah username lokal yang dicadangkan. Kredensial yang salah
    # tidak boleh jatuh ke jalur login lokal lain sebagai fallback.
    if username == DEVELOPER_USERNAME:
        hasil_developer = _verifikasi_login_developer(username, password)
        return hasil_developer or (False, None, None)

    hasil_developer = _verifikasi_login_developer(username, password)
    if hasil_developer is not None:
        return hasil_developer

    try:
        row = _ambil_data_login_user(
            CURRENT_SESSION.get("db_name") or db_aktif,
            username,
        )
        if row is None or not _password_sama(password, row[1]):
            return False, None, None
        if _password_tersimpan_plaintext(row[1]):
            # Migrasi satu kali: akun legacy yang baru saja membuktikan
            # passwordnya tidak lagi menyimpan plaintext di database.
            try:
                with sqlite3.connect(
                    CURRENT_SESSION.get("db_name") or db_aktif, timeout=20.0
                ) as conn_migrasi:
                    conn_migrasi.execute(
                        "UPDATE manajemen_user SET password = ? "
                        "WHERE id_user = ? AND password = ?",
                        (hash_password_lokal(password), row[0], row[1]),
                    )
            except sqlite3.Error as exc:
                print(f"WARNING: Gagal memigrasi hash password lokal: {exc}")
        status_user = str(row[8] or "AKTIF").strip().upper()
        if status_user != "AKTIF":
            return False, None, None

        nama_lengkap = _terapkan_session_user(username, row)
        return True, CURRENT_SESSION["role"], nama_lengkap
    except sqlite3.Error as exc:
        print(f"WARNING: Gagal mencocokkan login ke database: {exc}")
        return False, None, None


DEFAULT_CLIENT_DATA = {
    "nama_perusahaan": "PT KARGO EKSPEDISI",
    "alamat_perusahaan": "ALAMAT PERUSAHAAN",
    "telp_perusahaan": "0000-0000-0000",
    "logo_text_html": "KARGO EKSPEDISI",
    "rekening_nonpajak": [],
    "rekening_pajak": [],
    "format_resi_manual": False,
    "template_no_resi": "[PREFIX][COUNTER][SUFFIX]",
    "kode_akhiran_pajak": "-P",
    "prefix_invoice": "INV",
    "provinsi_tujuan": ["PROVINSI A", "PROVINSI B", "PROVINSI C"],
}
DATA_CLIENT = copy.deepcopy(DEFAULT_CLIENT_DATA)

_TRUE_VALUES = {"1", "true", "yes", "ya", "aktif", "on"}
_FALSE_VALUES = {"0", "false", "no", "tidak", "nonaktif", "off"}
_TEXT_SETTING_KEYS = (
    "nama_perusahaan",
    "alamat_perusahaan",
    "telp_perusahaan",
    "logo_text_html",
    "template_no_resi",
    "kode_akhiran_pajak",
    "prefix_invoice",
)
_LIST_SETTING_KEYS = ("rekening_pajak", "rekening_nonpajak", "provinsi_tujuan")


def _parse_bool(
    value: Any,
    default: bool = False,
) -> bool:
    """Mengubah nilai SQLite menjadi boolean secara konsisten."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    return default


def _parse_json_list(
    value: Any,
    default: List[Any],
) -> List[Any]:
    """Mengubah nilai JSON menjadi list tanpa menghentikan aplikasi."""
    if isinstance(value, list):
        return copy.deepcopy(value)
    if value is None or str(value).strip() == "":
        return copy.deepcopy(default)
    try:
        parsed = json.loads(str(value))
        if isinstance(parsed, list):
            return parsed
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return copy.deepcopy(default)


def _baca_pengaturan_database(database_path: str) -> Dict[str, Any]:
    with sqlite3.connect(database_path, timeout=20.0) as conn:
        return dict(conn.execute("SELECT kunci, nilai FROM pengaturan_sistem").fetchall())


def muat_pengaturan_sistem() -> Dict[str, Any]:
    """Membaca setting database aktif dengan fallback white-label default."""
    hasil_db = copy.deepcopy(DEFAULT_CLIENT_DATA)
    try:
        db_data = _baca_pengaturan_database(CURRENT_SESSION.get("db_name") or db_aktif)
        for key in _TEXT_SETTING_KEYS:
            if key in db_data:
                hasil_db[key] = str(db_data[key] or "")
        for key in _LIST_SETTING_KEYS:
            hasil_db[key] = _parse_json_list(db_data.get(key), DEFAULT_CLIENT_DATA[key])
        hasil_db["format_resi_manual"] = _parse_bool(
            db_data.get("format_resi_manual"),
            DEFAULT_CLIENT_DATA["format_resi_manual"],
        )
    except sqlite3.Error as exc:
        print(f"INFO: Database belum siap, menggunakan pengaturan default: {exc}")
    return hasil_db


def refresh_data_client() -> Dict[str, Any]:
    """Memuat ulang DATA_CLIENT tanpa mengganti object dictionary."""
    DATA_CLIENT.clear()
    DATA_CLIENT.update(muat_pengaturan_sistem())
    return DATA_CLIENT


def identitas_perusahaan_masih_dummy() -> bool:
    """True bila identitas perusahaan masih menggunakan placeholder bawaan."""
    nama = str(DATA_CLIENT.get("nama_perusahaan", "")).strip().upper()
    alamat = str(DATA_CLIENT.get("alamat_perusahaan", "")).strip().upper()
    telepon = str(DATA_CLIENT.get("telp_perusahaan", "")).strip()
    return (
        nama == "PT KARGO EKSPEDISI"
        or alamat == "ALAMAT PERUSAHAAN"
        or telepon == "0000-0000-0000"
    )