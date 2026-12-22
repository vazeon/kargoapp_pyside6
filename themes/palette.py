# themes/palette.py

"""Palette warna terang dan gelap aplikasi."""

from PySide6.QtGui import QColor, QPalette

from themes.colors import (
    get_table_row_background,
    get_theme_colors,
    get_tooltip_colors,
)


def get_theme_palette(is_dark: bool) -> QPalette:
    """Membuat palette gelap/terang tanpa mengganti stylesheet global."""
    palette = QPalette()
    theme_colors = get_theme_colors(is_dark)
    colors = theme_colors["palette"]
    tooltip_colors = get_tooltip_colors(is_dark)

    role_colors = {
        QPalette.ColorRole.Window: colors["window"],
        QPalette.ColorRole.WindowText: colors["window_text"],
        QPalette.ColorRole.Base: get_table_row_background(is_dark, False),
        QPalette.ColorRole.AlternateBase: get_table_row_background(is_dark, True),
        QPalette.ColorRole.Text: colors["text"],
        QPalette.ColorRole.PlaceholderText: colors["placeholder_text"],
        QPalette.ColorRole.Button: colors["button"],
        QPalette.ColorRole.ButtonText: colors["button_text"],
        QPalette.ColorRole.BrightText: colors["bright_text"],
        QPalette.ColorRole.Link: colors["link"],
        QPalette.ColorRole.Highlight: colors["highlight"],
        QPalette.ColorRole.HighlightedText: colors["highlighted_text"],
        QPalette.ColorRole.Light: colors["light"],
        QPalette.ColorRole.Midlight: tooltip_colors["border"],
        QPalette.ColorRole.Mid: colors["mid"],
        QPalette.ColorRole.Dark: colors["dark"],
        QPalette.ColorRole.Shadow: colors["shadow"],
        QPalette.ColorRole.ToolTipBase: tooltip_colors["background"],
        QPalette.ColorRole.ToolTipText: tooltip_colors["text"],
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