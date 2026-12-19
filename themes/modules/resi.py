# themes/modules/resi.py
from PySide6.QtGui import QColor, QFont

from themes.colors import get_table_row_background, get_theme_colors
from utils.typography import (
    get_font_weights,
    get_master_font,
    get_fixed_font_sizes,
    get_fixed_font_sizes_pt,
)

_FONT_WEIGHTS = get_font_weights()

def _warna_tema(is_dark: bool, gelap: str, terang: str) -> str:
    """Pilih warna tanpa menjauhkan kode warna dari blok style pemakainya."""
    return gelap if is_dark else terang


def _autocomplete_hover_color(is_dark: bool, alpha: int) -> str:
    """Warna hover autocomplete berupa tint aksen lembut sesuai tema aktif."""
    accent = QColor(get_theme_colors(is_dark)["ui"]["selection_background"])
    red, green, blue, _ = accent.getRgb()
    alpha = max(0, min(255, int(alpha)))
    return f"rgba({red}, {green}, {blue}, {alpha})"


def get_resi_static_styles() -> dict:
    """Style netral Tab Resi yang tidak bergantung pada tema."""
    return {
        "scroll_kiri": """
            QScrollArea {
                background-color: transparent;
                border: none;
            }
        """,
    }


def get_resi_rekening_styles(is_dark: bool) -> dict:
    """Style khusus kelompok dan isi kartu rekening pada Tab Resi."""
    border = _warna_tema(is_dark, "#3f434d", "#cbd5e1")
    font = get_master_font()
    body_size = get_fixed_font_sizes()["body"]
    panel_title_size = get_fixed_font_sizes()["body_small"]

    return {
        "group_box": f"""
            QGroupBox {{
                font-family: '{font}';
                font-size: {panel_title_size}px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                color: {_warna_tema(is_dark, "#94a3b8", "#64748b")};

                border: 1px solid {border};
                border-radius: 8px;
                margin-top: 3px;
                padding-top: 20px;
            }}

            QGroupBox::title {{
                font-family: '{font}';
                font-size: {panel_title_size}px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                subcontrol-origin: margin;
                subcontrol-position: top left;
                left: 10px;
                top: 10px;
                padding: 0 4px;
            }}
        """,
        "label_top": f"""
            color: {_warna_tema(is_dark, "#e2e8f0", "#334155")};
            font-size: {body_size}px;
            border: none;
            background: transparent;
            font-family: '{font}';
        """,
        "label_bottom": f"""
            color: {_warna_tema(is_dark, "#a8b3c5", "#64748b")};
            font-size: {body_size}px;
            font-weight: {_FONT_WEIGHTS["regular"]};
            border: none;
            background: transparent;
            font-family: '{font}';
        """,
        "card": f"""
            background-color: {_warna_tema(is_dark, "#1d2024", "#f8fafc")};
            border: 1px solid {border};
            border-radius: 6px;
        """,
    }


def get_resi_detail_barang_theme(is_dark: bool) -> dict:
    """Warna dan style khusus tabel Detail Barang tanpa mengubah scrollbar."""
    ui = get_theme_colors(is_dark)["ui"]

    return {
        "background": get_table_row_background(is_dark, False),
        "alternate_background": get_table_row_background(is_dark, True),
        "text": ui["text_primary"],
        "grid": _warna_tema(is_dark, "#2d3139", "#e2e8f0"),
        "selection_background": ui["selection_background"],
        "selection_text": "#ffffff",
        "alternating_row_colors": True,
        "show_grid": True,
        "mouse_tracking": False,
    }


def get_resi_detail_barang_font(base_font: QFont | None = None) -> QFont:
    """Ukuran font isi tabel Detail Barang tanpa mengubah keluarga/font weight."""
    font = QFont(base_font) if base_font is not None else QFont(get_master_font())
    font.setPointSizeF(get_fixed_font_sizes_pt()["body"])
    return font


def get_resi_detail_barang_header_style() -> str:
    """Style tipografi header tabel Detail Barang."""
    return f"""
        QHeaderView::section {{
            font-weight: {_FONT_WEIGHTS["bold"]};
        }}
    """


def get_resi_history_filter_font(base_font: QFont | None = None) -> QFont:
    """Ukuran font filter histori tanpa mengubah keluarga/font weight."""
    font = QFont(base_font) if base_font is not None else QFont(get_master_font())
    font.setPointSizeF(get_fixed_font_sizes_pt()["body"])
    return font


def get_resi_history_list_font(base_font: QFont | None = None) -> QFont:
    """Ukuran font daftar histori tanpa mengubah keluarga/font weight."""
    font = QFont(base_font) if base_font is not None else QFont(get_master_font())
    font.setPointSizeF(get_fixed_font_sizes_pt()["body_small"])
    return font


def get_resi_history_date_appearance(is_dark: bool) -> tuple[QFont, QColor]:
    """Font dan warna tanggal item histori khusus Tab Resi."""
    font = QFont(get_master_font())
    font.setPointSizeF(get_fixed_font_sizes_pt()["caption"])
    font.setItalic(True)
    color = QColor("#94a3b8" if is_dark else "#64748b")
    return font, color


def get_btn_simpan_cetak_style() -> str:
    """Style tombol utama Simpan dan Cetak khusus untuk TabResi."""
    return f"""
        QPushButton {{
            background-color: #22c55e;
            color: white;
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-size: {get_fixed_font_sizes()["body"]}px;
            padding: 10px 40px;
            border-radius: 6px;
            border: none;
            font-family: '{get_master_font()}';
        }}
        QPushButton:hover {{
            background-color: #16a34a;
        }}
        QPushButton:pressed {{
            background-color: #15803d;
        }}
        QPushButton:focus {{
            border: 2px solid #ef4444;
        }}
    """


def get_resi_styles(
        is_dark: bool,
) -> dict:
    """Menghasilkan seluruh style UI untuk TabResi."""
    sizes = get_fixed_font_sizes()
    page_title_size = sizes["subtitle"]
    subtitle_size = sizes["subtitle"]
    body_size = sizes["body"]
    body_small_size = sizes["body_small"]
    caption_size = sizes["caption"]

    ui = get_theme_colors(is_dark)["ui"]
    placeholder = ui["placeholder_text"]

    input_style = f"""
        QLineEdit, QTextEdit, QDateEdit {{
            font-size: {body_size}px;
            background-color: {ui["field_background"]};
            color: {ui["text_primary"]};
            border: 1px solid {ui["field_border"]};
            border-radius: 4px;
            padding: 6px;
            font-family: '{get_master_font()}';
        }}
        QLineEdit, QTextEdit {{
            placeholder-text-color: {placeholder};
        }}
        QLineEdit:focus, QTextEdit:focus, QDateEdit:focus {{
            border: 1px solid {ui["selection_background"]};
            background-color: {ui["field_focus_background"]};
        }}
    """

    qss_group_umum = f"""
        QGroupBox {{
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-size: {body_small_size}px;
            color: {ui["text_primary"]};
            background-color: {_warna_tema(is_dark, "#25282e", "#ffffff")};
            border: 1px solid {_warna_tema(is_dark, "#3f434d", "#cbd5e1")};
            border-radius: 8px;
            margin-top: 2px;
            padding: 0px;
            font-family: '{get_master_font()}';
        }}
        QGroupBox::title {{
            color: {ui["text_primary"]};
        }}
        QLabel {{
            color: {_warna_tema(is_dark, "#cbd5e1", "#1e293b")};
            font-size: {body_size}px;
            font-weight: {_FONT_WEIGHTS["medium"]};
            background-color: transparent;
            font-family: '{get_master_font()}';
        }}
        {input_style}
    """

    qss_group_tabel = f"""
        QGroupBox {{
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-size: {body_small_size}px;
            color: {ui["text_primary"]};
            background-color: {_warna_tema(is_dark, "#25282e", "#ffffff")};
            border: 1px solid {_warna_tema(is_dark, "#3f434d", "#cbd5e1")};
            border-radius: 8px;
            margin-top: 2px;
            padding: 0px;
            font-family: '{get_master_font()}';
        }}
        QGroupBox::title {{
            color: {ui["text_primary"]};
        }}
        QLabel {{
            color: {_warna_tema(is_dark, "#cbd5e1", "#1e293b")};
            font-size: {body_size}px;
            font-family: '{get_master_font()}';
        }}
    """

    rekening_styles = get_resi_rekening_styles(is_dark)
    static_styles = get_resi_static_styles()

    return {
        "lbl_main_title": f"""
            color: {ui["text_primary"]};
            font-size: {page_title_size}px;
            font-weight: {_FONT_WEIGHTS["medium"]};
            margin-bottom: 1px;
            font-family: '{get_master_font()}';
        """,
        "lbl_tgl_tag": f"""
            color: {_warna_tema(is_dark, "#9ca3af", "#64748b")};
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-family: '{get_master_font()}';
            font-size: {body_size}px;
        """,
        "lbl_resi_tag": f"""
            color: {_warna_tema(is_dark, "#9ca3af", "#64748b")};
            font-size: {body_small_size}px;
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-family: '{get_master_font()}';
        """,
        "lbl_histori_title": f"""
            color: {ui["text_primary"]};
            font-size: {body_size}px;
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-family: '{get_master_font()}';
        """,
        "txt_resi_display": f"""
            background-color: {_warna_tema(is_dark, "#1d2024", "#F2FCFF")};
            border: 1px solid {_warna_tema(is_dark, "#3b82f6", "#3b82f6")};
            border-radius: 6px;
            padding: 6px 12px;
            color: {_warna_tema(is_dark, "#fbbf24", "#3b82f6")};
            font-weight: {_FONT_WEIGHTS["medium"]};
            font-size: {subtitle_size}px;
            letter-spacing: 1px;
            font-family: '{get_master_font()}';
        """,
        "date_input": f"""
            QLabel {{
                font-size: {body_small_size}px;
                font-weight: {_FONT_WEIGHTS["regular"]};
                font-family: '{get_master_font()}';
                padding: 2px 10px;
                border: none;
                background-color: transparent;
                color: {ui["text_primary"]};
            }}
        """,
        "list_histori": f"""
            QTreeWidget {{
                background-color: {ui["field_background"]};
                color: {_warna_tema(is_dark, "#cbd5e1", "#1e293b")};
                border: 1px solid {ui["field_border"]};
                border-radius: 6px;
                padding: 4px;
                font-size: {body_small_size}px;
                font-family: '{get_master_font()}';
            }}
            QTreeView::item {{
                padding: 4px;
            }}
        """,
        "txt_search": f"""
            QLineEdit {{
                font-size: {body_size}px;
                background-color: {ui["field_background"]};
                color: {ui["text_primary"]};
                placeholder-text-color: {placeholder};
                border: 1px solid {ui["field_border"]};
                border-radius: 4px;
                padding: 6px;
                font-family: '{get_master_font()}';
            }}
        """,
        "btn_reset_tgl": f"""
            QPushButton {{
                background-color: #ef4444;
                color: white;
                font-weight: {_FONT_WEIGHTS["medium"]};
                border-radius: 4px;
                padding: 4px;
                font-size: {caption_size}px;
                font-family: '{get_master_font()}';
            }}
            QPushButton:hover {{
                background-color: #dc2626;
                /* Merah yang sedikit lebih gelap */
            }}
            QPushButton:pressed {{
                background-color: #b91c1c;
                /* Merah tua saat ditekan */
            }}
        """,
        "group_pengirim": qss_group_umum,
        "group_penerima": qss_group_umum,
        "group_finance": qss_group_umum,
        "group_tabel_container": qss_group_tabel,
        "btn_tambah_baris": f"""
            QPushButton {{
                font-size: {body_small_size}px;
                background-color: {_warna_tema(is_dark, "#31353d", "#ffffff")};
                color: {ui["selection_background"]};
                border: 1px solid {ui["selection_background"]};
                padding: 6px 12px;
                border-radius: 4px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                font-family: '{get_master_font()}';
            }}
            QPushButton:hover {{
                background-color: {_warna_tema(is_dark, "#1e293b", "#eff6ff")};
            }}
            QPushButton:pressed {{
                background-color: {_warna_tema(is_dark, "#172554", "#dbeafe")};
            }}
        """,
        "btn_hapus_baris": f"""
            QPushButton {{
                font-size: {body_small_size}px;
                background-color: {_warna_tema(is_dark, "#31353d", "#ffffff")};
                color: {_warna_tema(is_dark, "#ef4444", "#dc2626")};
                border: 1px solid {_warna_tema(is_dark, "#4c525e", "#fca5a5")};
                padding: 6px 12px;
                border-radius: 4px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                font-family: '{get_master_font()}';
            }}
            QPushButton:hover {{
                background-color: {_warna_tema(is_dark, "#3f2324", "#fef2f2")};
                border-color: {_warna_tema(is_dark, "#ef4444", "#dc2626")};
            }}
            QPushButton:pressed {{
                background-color: {_warna_tema(is_dark, "#450a0a", "#fee2e2")};
                border-color: {_warna_tema(is_dark, "#ef4444", "#dc2626")};
            }}
        """,
        "txt_total_ongkir": f"""
            QLineEdit {{
                font-size: {subtitle_size}px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                color: {ui["selection_background"]};
                placeholder-text-color: {placeholder};
                background-color: {ui["field_background"]};
                border: 1px solid {ui["field_border"]};
                padding: 6px;
                font-family: '{get_master_font()}';
            }}
        """,
        "input_utama": input_style,
        "scroll_kiri": static_styles["scroll_kiri"],
        # Satu style untuk popup autocomplete pengirim, penerima, dan kota.
        # Ukuran font/baris mengikuti font QLineEdit pemilik QCompleter agar
        # konsisten dengan dropdown penerima bawaan dan tidak terlalu tinggi.
        "autocomplete_popup": f"""
            QListView {{
                /* Satu tingkat lebih kecil dari font input (body -> body_small). */
                font-family: '{get_master_font()}';
                font-size: {body_small_size}px;
                background-color: {ui["field_background"]};
                color: {ui["text_primary"]};
                border: 1px solid {ui["field_border"]};
                border-radius: 5px;
                padding: 0px;
                outline: 0;
            }}
            QListView::item {{
                color: {ui["text_primary"]};
            }}
            /* Hover dibuat berupa tint aksen transparan, bukan blok warna solid. */
            QListView::item:hover {{
                background-color: {_autocomplete_hover_color(is_dark, 24)};
                color: {ui["text_primary"]};
            }}
            QListView::item:selected,
            QListView::item:selected:hover {{
                background-color: {_autocomplete_hover_color(is_dark, 36)};
                color: {ui["text_primary"]};
            }}
        """,

        "btn_generate_simpan": get_btn_simpan_cetak_style(),
        "lbl_reset_form": f"""
            QPushButton {{
                color: #ef4444;
                background-color: transparent;
                border: 2px solid transparent;
                border-radius: 6px;
                padding: 5px 9px;
                font-weight: {_FONT_WEIGHTS["medium"]};
                text-align: left;
                font-family: '{get_master_font()}';
            }}
            QPushButton:hover {{
                color: #b91c1c;
            }}
            QPushButton:focus {{
                border: 1px solid #3b82f6;
            }}
        """,
        "box_np": rekening_styles["group_box"],
        "box_p": rekening_styles["group_box"],
    }


def get_btn_clear_container_style(is_dark: bool = False) -> str:
    """Style QToolButton reset/clear container khusus untuk Tab Resi."""
    ui = get_theme_colors(is_dark)["ui"]
    sizes = get_fixed_font_sizes()
    caption_size = sizes["caption"]
    title_size = sizes["title"]
    return f"""
        QToolButton {{
            color: {_warna_tema(is_dark, "#d1d5db", "#808d8b")};
            background-color: transparent;
            border: none;
            border-radius: 4px;
            font-size: {title_size}px;
            font-weight: {_FONT_WEIGHTS["regular"]};
            padding: 0px;
            font-family: '{get_master_font()}';
        }}
        QToolButton:hover {{
            color: {_warna_tema(is_dark, "#f87171", "#ef4444")};
            background-color: transparent;
        }}
        QToolButton:pressed {{
            color: {_warna_tema(is_dark, "#ef4444", "#b91c1c")};
            background-color: transparent;
            /* Opsional: Efek sedikit geser ke bawah saat diklik agar terasa 'membal' */
            padding-top: 2px;
        }}
        QToolTip {{
            background-color: {ui["field_background"]};
            color: {_warna_tema(is_dark, "#ffffff", "#000000")};
            border: 1px solid {_warna_tema(is_dark, "#4c525e", "#d1d5db")};
            padding: 2px 5px;
            border-radius: 3px;
            font-size: {caption_size}px;
            font-weight: {_FONT_WEIGHTS["regular"]};
            font-family: '{get_master_font()}';
        }}
    """