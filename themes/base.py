# themes/base.py
"""Stylesheet dasar aplikasi.

Layer ini hanya mendefinisikan baseline visual/QSS.
Responsive geometry diterapkan satu kali oleh ``utils.ui_scaler``.
"""

from typing import Optional

from utils.typography import get_master_font
from themes.colors import TABLE_ROW_COLORS
from utils.ui_metrics import TAB_MIN_WIDTH, TAB_PADDING_H, TAB_PADDING_V


def _get_tab_geometry_qss(selector: str = "QTabBar::tab") -> str:
    """Bangun geometry QTabBar dari satu sumber baseline di ui_metrics."""
    selector = str(selector or "QTabBar::tab").strip()
    return f"""
        {selector} {{
            min-width: {TAB_MIN_WIDTH}px;
            padding: {TAB_PADDING_V}px {TAB_PADDING_H}px;
        }}
    """


def get_base_style(
    *,
    scale: Optional[float] = None,
    is_dark: bool = False,
) -> str:
    """Bangun stylesheet baseline aplikasi.

    ``scale`` dipertahankan untuk kompatibilitas caller lama. Layer theme tidak
    melakukan scaling agar tidak overlap/double-scale dengan ResponsiveUIScaler.
    """
    _ = scale

    # Logical-pixel baseline. ui_scaler yang mengubah ke ukuran final.
    padding_v = 4
    padding_h = 10
    combo_right = 28
    combo_left = 12
    theme_name = "dark" if bool(is_dark) else "light"
    table_alternate_background = TABLE_ROW_COLORS[theme_name]["alternate"]
    # Hover lembut ala toolbar browser, dengan kontras yang tetap nyaman
    # pada tema terang maupun gelap.
    if is_dark:
        toolbar_hover_background = "#343A40"
        toolbar_pressed_background = "#414A54"
    else:
        toolbar_hover_background = "#E9EDF2"
        toolbar_pressed_background = "#DDE3EA"

    return f"""
        QWidget {{
            font-family: "{get_master_font()}";
        }}

        QComboBox {{
            padding: {padding_v}px {padding_h}px;
            padding-right: {combo_right}px;
            padding-left: {combo_left}px;
        }}

        QComboBox QAbstractItemView {{
            padding-left: 5px;
        }}

        /* Selector cabang dibuat sedikit lebih compact dan tetap center. */
        QComboBox#BranchSelector {{
            padding: 2px 10px;
            min-height: 24px;
            margin-right: 8px;
        }}

        /*
         * Normalisasi zebra tabel setelah stylesheet theme.
         * QDarkTheme dapat mendefinisikan item:alternate dengan warna yang
         * lebih kontras. Pakai token tabel aplikasi agar semua modul konsisten.
         * Selector eksplisit ini juga menjaga warna baris alternatif tetap
         * lembut tanpa mengganggu warna seleksi atau delegate khusus.
         */
        QTableWidget::item:alternate:!selected,
        QTableView::item:alternate:!selected {{
            background-color: {table_alternate_background};
        }}

        /*
         * Tombol menu aplikasi di toolbar kanan dibuat transparan.
         * Selector dibatasi ke objectName agar tombol lain tidak terpengaruh.
         */
        /* Ikon toolbar kanan diseimbangkan secara optis dan dipusatkan. */
        QPushButton#AppMenuButton {{
            font-size: 24pt;
            text-align: center;
        }}
        QPushButton#AppTopRightIconButton {{
            font-size: 16pt;
            text-align: center;
        }}

        /* Tombol menu dan refresh transparan saat normal. */
        QPushButton#AppMenuButton,
        QPushButton#AppTopRightIconButton {{
            background-color: transparent;
            border: none;
            border-radius: 8px;
            padding: 0px;
        }}

        /* Hover lembut seperti toolbar browser; warna mengikuti tema. */
        QPushButton#AppMenuButton:hover,
        QPushButton#AppTopRightIconButton:hover {{
            background-color: {toolbar_hover_background};
            border: none;
            border-radius: 8px;
        }}

        /* Tekanan mouse sedikit lebih tegas daripada hover. */
        QPushButton#AppMenuButton:pressed,
        QPushButton#AppTopRightIconButton:pressed {{
            background-color: {toolbar_pressed_background};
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

        /* Tombol teks toolbar lain tetap mengikuti perilaku sebelumnya. */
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

        /* Satu geometry untuk seluruh subtab aplikasi. */
        {_get_tab_geometry_qss()}
    """
