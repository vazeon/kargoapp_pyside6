# themes/modules/setting.py
from themes.colors import THEME_COLORS
from themes.components.table import get_table_styles, TableMetrics
from utils.typography import (
    get_fixed_font_sizes,
    get_font_weights,
    get_master_font,
    ukuran_font_px_ke_pt,
)

_FONT_WEIGHTS = get_font_weights()

def _warna_tema(is_dark: bool, gelap: str, terang: str) -> str:
    """Pilih warna tanpa menjauhkan kode warna dari blok style pemakainya."""
    return gelap if is_dark else terang

def get_setting_styles(
    is_dark: bool,
    body_small_size: int,
    body_size: int,
    subtitle_size: int,
) -> dict:
    ui = THEME_COLORS["dark" if bool(is_dark) else "light"]["ui"]
    display_size = get_fixed_font_sizes()["display"]
    return {
        'table': get_table_styles(
            is_dark,
            metrics=TableMetrics(
                font_family=get_master_font(),
                font_size_pt=ukuran_font_px_ke_pt(body_small_size),
            ),
        ),
        'form_label': f"""
            color: {_warna_tema(is_dark, "#94a3b8", "#475569")};
            font-size: {body_small_size}px;
            font-family: '{get_master_font()}';
            font-weight: {_FONT_WEIGHTS["regular"]};
        """,
        'btn_secondary': f"""
            QPushButton {{
                background-color: transparent;
                color: {_warna_tema(is_dark, "#93c5fd", "#2563eb")};
                font-size: {body_small_size}px;
                font-family: '{get_master_font()}';
                font-weight: {_FONT_WEIGHTS["medium"]};
                border: 1px solid {_warna_tema(is_dark, "#60a5fa", "#2563eb")};
                border-radius: 6px;
                padding: 8px 8px;
            }}
            QPushButton:hover {{
                background-color: {_warna_tema(is_dark, "#1e3a5f", "#eff6ff")};
                border-color: {_warna_tema(is_dark, "#93c5fd", "#1d4ed8")};
            }}
            QPushButton:pressed {{
                background-color: {_warna_tema(is_dark, "#24476e", "#dbeafe")};
            }}
            QPushButton:disabled {{
                color: {ui["text_muted"]};
                border-color: {ui["field_border"]};
                background-color: transparent;
            }}
        """,
        'sidebar_container': f"""
            QWidget {{ background-color: {_warna_tema(is_dark, "#14171c", "#e2e8f0")}; }}
            QLabel {{ background-color: transparent; }}
        """,
        'sidebar_list': f"""
            QListWidget {{
                background-color: transparent;
                border: none;
                outline: none;
                font-family: '{get_master_font()}';
                font-size: {body_size}px;
            }}
            QListWidget::item {{
                padding: 8px 16px;
                border-radius: 6px;
                margin-bottom: 4px;
                color: {_warna_tema(is_dark, "#cbd5e1", "#334155")};
            }}
            QListWidget::item:hover:!selected {{
                background-color: {_warna_tema(is_dark, "#1e222b", "#cbd5e1")};
            }}
            QListWidget::item:selected,
            QListWidget::item:selected:!active {{
                background-color: #3b82f6;
                color: #ffffff;
                font-weight: {_FONT_WEIGHTS["bold"]};
            }}
        """,
        'custom_groupbox': f"""
            QGroupBox {{
                font-weight: {_FONT_WEIGHTS["medium"]};
                font-size: {body_size}px;
                font-family: '{get_master_font()}';
                color: {ui["text_primary"]};
                background-color: transparent;
                border: none;
                margin-top: 10px;
            }}
            QGroupBox::title {{
                padding: 0;
                background-color: transparent;
            }}
        """,
        'lbl_page_title': f"""
            font-size: {subtitle_size}px;
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-family: '{get_master_font()}';
            margin-bottom: 20px;
            color: {ui["text_primary"]};
        """,
        'lbl_info_italic': f"""
            color: {_warna_tema(is_dark, "#94a3b8", "#64748b")};
            font-style: italic;
        """,
        'btn_add_rekening': f"""
            QPushButton {{
                color: #3b82f6;
                font-size: {display_size}px;
                font-weight: {_FONT_WEIGHTS["bold"]};
                background: transparent;
                border: none;
                font-family: "{get_master_font()}";
            }}
        """,
        'btn_row_delete': f"""
            QPushButton {{
                color: #ef4444;
                font-size: {display_size}px;
                font-weight: {_FONT_WEIGHTS["bold"]};
                background: transparent;
                border: none;
                font-family: "{get_master_font()}";
            }}
        """,
        'btn_row_delete_disabled': f"""
            QPushButton {{
                color: #94a3b8;
                font-size: {display_size}px;
                font-weight: {_FONT_WEIGHTS["bold"]};
                background: transparent;
                border: none;
                font-family: "{get_master_font()}";
            }}
        """,
        'lbl_menu': f"""
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-size: {subtitle_size}px;
            color: #94a3b8;
            margin-bottom: 10px;
        """
    }