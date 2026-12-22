# themes/modules/invoice.py
from __future__ import annotations

from typing import Dict

from themes.colors import THEME_COLORS
from themes.components.table import get_table_styles, TableMetrics
from utils.typography import get_font_weights, get_master_font, ukuran_font_px_ke_pt


_FONT_WEIGHTS = get_font_weights()

def _warna_tema(is_dark: bool, gelap: str, terang: str) -> str:
    """Pilih warna khusus modul yang memang berbeda antara tema gelap/terang."""
    return gelap if is_dark else terang


def get_invoice_dialog_styles(title_size: int, is_dark: bool = False) -> Dict[str, str]:
    """Menghasilkan QSS khusus dialog pengaturan kolom Invoice."""
    return {
        "table": get_table_styles(is_dark),
        "title": f"""
            font-size:{title_size}px;
            font-weight:{_FONT_WEIGHTS["medium"]};
            font-family:'{get_master_font()}';
        """,
    }


def get_invoice_styles(
    is_dark: bool,
    section_title_size: int,
    body_small_size: int,
    body_size: int,
    display_size: int,
) -> Dict[str, str]:
    """Menghasilkan seluruh style UI Invoice berdasarkan tema dan zoom."""
    ui = THEME_COLORS["dark" if bool(is_dark) else "light"]["ui"]

    # InvoiceSheet memakai seleksi sel biasa (copy/paste), bukan mode formulir.
    # Semua aturan tabel bersumber dari komponen bersama.
    table_qss = get_table_styles(
        is_dark,
        metrics=TableMetrics(
            font_family=get_master_font(),
            font_size_pt=ukuran_font_px_ke_pt(body_small_size),
        ),
    )
    history_qss = editor_qss = table_qss

    button_qss = f"""
        QPushButton {{
            font-size:{body_small_size}px;
            font-family:'{get_master_font()}';
            font-weight:{_FONT_WEIGHTS["medium"]};
            padding:7px 12px;
            border-radius:5px;
            background:#e2e8f0;
            color:#0f172a;
            border:1px solid #cbd5e1;
        }}
        QPushButton:hover {{
            background:#cbd5e1;
        }}
        QPushButton:pressed {{
            background:#94a3b8;
        }}
        QPushButton:disabled {{
            background:#e5e7eb;
            color:#94a3b8;
        }}
    """

    return {
        "lbl_title_histori": f"""
            font-size:{section_title_size}px;
            font-weight:{_FONT_WEIGHTS["medium"]};
            font-family:'{get_master_font()}';
            color:{ui["text_primary"]};
        """,
        "lbl_title_editor": f"""
            font-size:{section_title_size}px;
            font-weight:{_FONT_WEIGHTS["medium"]};
            font-family:'{get_master_font()}';
            color:{ui["accent"]};
        """,
        "lbl_subtotal": f"""
            font-size:{body_small_size}px;
            font-weight:{_FONT_WEIGHTS["bold"]};
            font-family:'{get_master_font()}';
            color:{_warna_tema(is_dark, "#e2e8f0", "#334155")};
        """,
        "lbl_total_tagihan": f"""
            font-size:{display_size}px;
            font-weight:{_FONT_WEIGHTS["bold"]};
            font-family:'{get_master_font()}';
            color:#dc2626;
            margin-top:4px;
        """,
        "input": f"""
            font-size:{body_size}px;
            font-family:'{get_master_font()}';
            padding:6px;
        """,
        "tabel_histori": history_qss,
        "tabel_editor": editor_qss,
        "button_default": button_qss,
        "button_simpan": (
            button_qss
            + f"""
                QPushButton {{
                    background:#16a34a;
                    color:white;
                    border:none;
                }}
            """
            + f"""
                QPushButton:hover {{
                    background:#15803d;
                }}
            """
            + f"""
                QPushButton:pressed {{
                    background:#166534;
                }}
            """
        ),
        "button_preview": (
            button_qss
            + f"""
                QPushButton {{
                    background:#2563eb;
                    color:white;
                    border:none;
                }}
            """
            + f"""
                QPushButton:hover {{
                    background:#1d4ed8;
                }}
            """
            + f"""
                QPushButton:pressed {{
                    background:#1e40af;
                }}
            """
        ),
        "button_cetak": (
            button_qss
            + f"""
                QPushButton {{
                    background:#f59e0b;
                    color:white;
                    border:none;
                }}
            """
            + f"""
                QPushButton:hover {{
                    background:#d97706;
                }}
            """
            + f"""
                QPushButton:pressed {{
                    background:#b45309;
                }}
            """
        ),
        "button_share": (
            button_qss
            + f"""
                QPushButton {{
                    background:#0ea5e9;
                    color:white;
                    border:none;
                }}
            """
            + f"""
                QPushButton:hover {{
                    background:#0284c7;
                }}
            """
            + f"""
                QPushButton:pressed {{
                    background:#0369a1;
                }}
            """
        ),
        "menu_cetak": f"""
            QMenu {{
                background-color: {ui["field_background"]};
                color: {ui["text_primary"]};
                border: 1px solid {ui["field_border"]};
            }}
            QMenu::item:selected {{
                background-color: #2563eb;
                color: white;
            }}
        """,
    }