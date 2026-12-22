# themes/palette.py
"""Adapter konfigurasi warna tema menjadi QPalette PySide6."""
from PySide6.QtGui import QColor, QPalette

from themes.colors import TABLE_ROW_COLORS, THEME_COLORS

def get_theme_palette(is_dark: bool) -> QPalette:
    """Membuat palette gelap/terang tanpa mengganti stylesheet global."""
    palette = QPalette()
    theme_name = "dark" if bool(is_dark) else "light"
    theme_colors = THEME_COLORS[theme_name]
    colors = theme_colors["palette"]
    ui_colors = theme_colors["ui"]
    table_rows = TABLE_ROW_COLORS[theme_name]

    role_colors = {
        QPalette.ColorRole.Window: colors["window"],
        QPalette.ColorRole.WindowText: colors["window_text"],
        QPalette.ColorRole.Base: table_rows["base"],
        QPalette.ColorRole.AlternateBase: table_rows["alternate"],
        QPalette.ColorRole.Text: colors["text"],
        QPalette.ColorRole.PlaceholderText: colors["placeholder_text"],
        QPalette.ColorRole.Button: colors["button"],
        QPalette.ColorRole.ButtonText: colors["button_text"],
        QPalette.ColorRole.BrightText: colors["bright_text"],
        QPalette.ColorRole.Link: colors["link"],
        QPalette.ColorRole.Highlight: colors["highlight"],
        QPalette.ColorRole.HighlightedText: colors["highlighted_text"],
        QPalette.ColorRole.Light: colors["light"],
        QPalette.ColorRole.Midlight: colors["midlight"],
        QPalette.ColorRole.Mid: colors["mid"],
        QPalette.ColorRole.Dark: colors["dark"],
        QPalette.ColorRole.Shadow: colors["shadow"],
        QPalette.ColorRole.ToolTipBase: colors["window"],
        QPalette.ColorRole.ToolTipText: ui_colors["text_muted"],
    }

    for role, color in role_colors.items():
        palette.setColor(role, QColor(color))

    disabled_color = QColor(colors["disabled_text"])
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.Text,
        disabled_color,
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.ButtonText,
        disabled_color,
    )

    return palette
