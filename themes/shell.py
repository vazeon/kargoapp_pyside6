# themes/shell.py
"""Stylesheet shell utama dengan scope yang sesuai sasaran widget.

Style QTabBar utama diterapkan langsung ke MainTabBar. Style tombol/label shell
kanan atas diterapkan ke ContainerTopRight. Dengan pemisahan ini, aturan untuk
widget di luar subtree target tidak ikut ditulis ulang di stylesheet yang salah.
"""

import re
from functools import lru_cache

from themes.colors import THEME_COLORS
from utils.typography import get_font_weights, get_master_font, get_fixed_font_sizes
from utils.ui_metrics import (
    MAIN_TAB_BAR_MIN_HEIGHT,
    TAB_MIN_WIDTH,
    TAB_PADDING_H,
    TAB_PADDING_V,
)

_FONT_WEIGHTS = get_font_weights()


@lru_cache(maxsize=4)
def _ambil_qdark_tabbar_rules(qss: str) -> str:
    """Ambil aturan QTabBar dari stylesheet QDarkTheme saja."""
    if not qss:
        return ""

    hasil = []
    for selector_blob, deklarasi in re.findall(
        r"([^{}]+)\{([^{}]*)}",
        qss,
        flags=re.DOTALL,
    ):
        selectors = [
            selector.strip()
            for selector in selector_blob.split(",")
            if selector.strip()
        ]
        selectors_tabbar = [
            selector for selector in selectors if "QTabBar" in selector
        ]
        if not selectors_tabbar:
            continue

        hasil.append(
            ", ".join(selectors_tabbar)
            + " {\n"
            + deklarasi.strip()
            + "\n}"
        )

    return "\n".join(hasil)


def get_main_tab_bar_style(*, qdark_stylesheet: str = "") -> str:
    """Style QTabBar utama; geometri bersumber dari utils.ui_metrics."""
    qdark_tabs = _ambil_qdark_tabbar_rules(qdark_stylesheet)

    return f"""
        {qdark_tabs}

        /* Geometri tab utama mengikuti sumber metrik global. */
        QTabBar#MainTabBar::tab {{
            min-width: {TAB_MIN_WIDTH}px;
            padding: {TAB_PADDING_V}px {TAB_PADDING_H}px;
            margin-top: 4px;
        }}

        QTabBar#MainTabBar {{
            min-height: {MAIN_TAB_BAR_MIN_HEIGHT}px;
        }}
    """


def get_main_shell_styles(is_dark: bool) -> str:
    """Style komponen di dalam ContainerTopRight saja."""
    colors = THEME_COLORS["dark" if bool(is_dark) else "light"]
    palette = colors["palette"]
    ui = colors["ui"]

    if is_dark:
        btn_background = ui["panel_background"]
        btn_text = ui["on_primary"]
        btn_border = "#24334d"
        btn_hover_background = "#2c3e50"
        btn_pressed_background = palette["shadow"]
        hover_border_rule = f"border: 1px solid {ui['primary']};"
        pressed_border_rule = f"border: 1px solid {ui['primary_hover']};"
    else:
        btn_background = "#edf2f7"
        btn_text = "#2d3748"
        btn_border = ui["field_border"]
        btn_hover_background = palette["button"]
        btn_pressed_background = ui["field_border"]
        hover_border_rule = ""
        pressed_border_rule = ""

    # Hover khusus ikon menu/refresh dipertahankan seperti style sebelumnya.
    if is_dark:
        btn_hover_toolbar_background = "#343A40"
        btn_pressed_toolbar_background = "#414A54"
    else:
        btn_hover_toolbar_background = "#E9EDF2"
        btn_pressed_toolbar_background = "#DDE3EA"

    return f"""
        QWidget#ContainerTopRight {{
            background-color: transparent;
        }}
        QPushButton[class="TopRightButton"] {{
            font-family: "{get_master_font()}";
            background-color: {btn_background};
            color: {btn_text};
            border: 1px solid {btn_border};
            font-weight: {_FONT_WEIGHTS["medium"]};
            border-radius: 10px;
            padding: 4px;
        }}
        QPushButton[class="TopRightButton"]:hover {{
            background-color: {btn_hover_background};
            {hover_border_rule}
        }}
        QPushButton[class="TopRightButton"]:pressed {{
            background-color: {btn_pressed_background};
            {pressed_border_rule}
        }}
        QLabel#LabelCabang {{
            font-family: "{get_master_font()}";
            font-size: {get_fixed_font_sizes()["body_small"]}px;
            color: #f59e0b;
            padding: 5px;
            margin-right: 10px;
        }}

        /* Selector cabang: ukuran compact khusus toolbar utama. */
        QComboBox#BranchSelector {{
            padding: 2px 10px;
            min-height: 24px;
            margin-right: 8px;
        }}

        /* Tombol menu dan refresh: ikon dipusatkan dan transparan saat normal. */
        QPushButton#AppMenuButton {{
            font-size: 24pt;
            text-align: center;
        }}
        QPushButton#AppTopRightIconButton {{
            font-size: 16pt;
            text-align: center;
        }}
        QPushButton#AppMenuButton,
        QPushButton#AppTopRightIconButton {{
            background-color: transparent;
            border: none;
            border-radius: 8px;
            padding: 0px;
        }}

        /* Hover dan pressed lembut, mengikuti tema aktif. */
        QPushButton#AppMenuButton:hover,
        QPushButton#AppTopRightIconButton:hover {{
            background-color: {btn_hover_toolbar_background};
            border: none;
            border-radius: 8px;
        }}
        QPushButton#AppMenuButton:pressed,
        QPushButton#AppTopRightIconButton:pressed {{
            background-color: {btn_pressed_toolbar_background};
            border: none;
            border-radius: 8px;
        }}

        /* Hilangkan frame fokus Qt tanpa menghapus indikator hover. */
        QPushButton#AppMenuButton:focus,
        QPushButton#AppTopRightIconButton:focus {{
            border: none;
            outline: none;
        }}
        QPushButton#AppMenuButton:disabled,
        QPushButton#AppTopRightIconButton:disabled {{
            background-color: transparent;
            border: none;
        }}

        /* Tombol teks toolbar khusus shell tetap tanpa dekorasi. */
        QPushButton#AppTopRightTextButton,
        QPushButton#AppTopRightTextButton:hover,
        QPushButton#AppTopRightTextButton:pressed,
        QPushButton#AppTopRightTextButton:focus,
        QPushButton#AppTopRightTextButton:checked,
        QPushButton#AppTopRightTextButton:disabled {{
            background-color: transparent;
            border: none;
            border-radius: 0px;
            padding: 0px;
        }}
    """
