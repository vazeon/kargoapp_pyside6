"""Helper global untuk konsistensi teks dan tampilan tooltip aplikasi Kargo."""

from __future__ import annotations

import html
import re
import weakref

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QToolTip


TOOLTIP_FONT_SIZE_PT = 9.0
TOOLTIP_BORDER_RADIUS_PX = 4
TOOLTIP_PADDING = "2px 4px"

# Lembutkan warna teks dan border dengan mencampurnya ke warna permukaan
# palette aktif, tanpa memakai warna HEX statis.
TOOLTIP_TEXT_BLEND_RATIO = 0.42
TOOLTIP_BORDER_BLEND_RATIO = 0.50

# Sumber warna tetap palette aktif aplikasi Kargo:
# background = QPalette.Window, teks = QPalette.WindowText,
# border = QPalette.Mid.
_STYLE_START = "/* KARGO_TOOLTIP_STYLE_START */"
_STYLE_END = "/* KARGO_TOOLTIP_STYLE_END */"
_REGISTRY_ATTR = "_kargo_tooltip_registry"


def format_tooltip_text(text: object) -> str:
    """Rapikan tooltip menjadi satu baris dan hilangkan spasi berlebih."""
    return " ".join(str(text or "").split())


def _blend_color(foreground: QColor, background: QColor, ratio: float) -> QColor:
    """Campurkan warna foreground ke background agar kontras lebih lembut."""
    ratio = max(0.0, min(1.0, float(ratio)))
    foreground = QColor(foreground)
    background = QColor(background)
    inverse = 1.0 - ratio
    return QColor(
        round(foreground.red() * inverse + background.red() * ratio),
        round(foreground.green() * inverse + background.green() * ratio),
        round(foreground.blue() * inverse + background.blue() * ratio),
        round(foreground.alpha() * inverse + background.alpha() * ratio),
    )


def _render_tooltip_text(text: str, text_color) -> str:
    """Terapkan warna palette secara eksplisit agar stylesheet lokal widget
    tidak membuat warna teks tooltip berbeda antar-widget.
    """
    # Qt dapat melakukan word-wrap otomatis walaupun string sudah satu baris.
    # NBSP mencegah pemotongan pada spasi antar-kata untuk tooltip pendek.
    safe_text = html.escape(text, quote=False).replace(" ", "\u00A0")
    return (
        '<qt><span '
        f'style="color: {text_color.name()}; font-size: {TOOLTIP_FONT_SIZE_PT:g}pt;"'
        f'>{safe_text}</span></qt>'
    )


def _get_registry(app):
    registry = getattr(app, _REGISTRY_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        setattr(app, _REGISTRY_ATTR, registry)
    return registry


def _register_tooltip(app, target, text: str, column: int | None) -> None:
    """Simpan referensi lemah agar warna markup dapat diperbarui saat tema ganti."""
    registry = _get_registry(app)
    key = (id(target), column)
    if not text:
        registry.pop(key, None)
        return
    try:
        target_ref = weakref.ref(target)
    except TypeError:
        # Objek item Qt yang tidak mendukung weakref tetap menerima warna
        # palette saat ini; jangan menahan objek item dengan strong reference.
        registry.pop(key, None)
        return
    registry[key] = (target_ref, text, column)


def _refresh_registered_tooltips(app, text_color) -> None:
    """Perbarui warna inline tooltip yang sudah terpasang setelah tema berubah."""
    registry = _get_registry(app)
    for key, entry in list(registry.items()):
        target_ref, text, column = entry
        target = target_ref()
        if target is None:
            registry.pop(key, None)
            continue
        setter = getattr(target, "setToolTip", None)
        if not callable(setter):
            registry.pop(key, None)
            continue
        rendered_text = _render_tooltip_text(text, text_color)
        try:
            if column is None:
                setter(rendered_text)
            else:
                setter(int(column), rendered_text)
        except RuntimeError:
            # Wrapper Qt sudah tidak memiliki objek C++ yang hidup.
            registry.pop(key, None)


def set_tooltip(target, text: object, *, column: int | None = None) -> bool:
    """Pasang tooltip pada QWidget atau QTreeWidgetItem.

    ``column`` digunakan untuk item seperti QTreeWidgetItem yang menyimpan
    tooltip per kolom. Teks selalu dinormalisasi menjadi satu baris.
    """
    if target is None:
        return False

    setter = getattr(target, "setToolTip", None)
    if not callable(setter):
        return False

    app = QApplication.instance()
    if app is not None and not getattr(app, "_kargo_tooltip_style_initialized", False):
        apply_tooltip_style()

    tooltip_text = format_tooltip_text(text)
    if app is not None:
        text_color = app.palette().color(QPalette.ColorRole.WindowText)
        rendered_text = _render_tooltip_text(tooltip_text, text_color) if tooltip_text else ""
        _register_tooltip(app, target, tooltip_text, column)
    else:
        rendered_text = tooltip_text

    if column is None:
        setter(rendered_text)
    else:
        setter(int(column), rendered_text)
    return True


def clear_tooltip(target, *, column: int | None = None) -> bool:
    """Hapus tooltip pada QWidget atau kolom QTreeWidgetItem."""
    return set_tooltip(target, "", column=column)


def _apply_tooltip_stylesheet(
    app,
    *,
    background_color,
    text_color,
    border_color,
) -> None:
    """Pasang aturan QToolTip dengan warna yang bersumber dari palette."""
    current_stylesheet = app.styleSheet() or ""
    base_stylesheet = re.sub(
        re.escape(_STYLE_START) + r".*?" + re.escape(_STYLE_END),
        "",
        current_stylesheet,
        flags=re.DOTALL,
    ).strip()

    tooltip_rule = (
        f"{_STYLE_START}\n"
        "QToolTip {\n"
        f"    color: {text_color.name()};\n"
        f"    background-color: {background_color.name()};\n"
        f"    border: 1px solid {border_color.name()};\n"
        f"    border-radius: {TOOLTIP_BORDER_RADIUS_PX}px;\n"
        f"    padding: {TOOLTIP_PADDING};\n"
        f"    font-size: {TOOLTIP_FONT_SIZE_PT:g}pt;\n"
        "}\n"
        f"{_STYLE_END}"
    )

    updated_stylesheet = (
        f"{base_stylesheet}\n\n{tooltip_rule}" if base_stylesheet else tooltip_rule
    )
    if updated_stylesheet != current_stylesheet:
        app.setStyleSheet(updated_stylesheet)


def apply_tooltip_style(is_dark: bool | None = None) -> bool:
    """Terapkan standar tooltip global untuk tema terang maupun gelap.

    Warna background mengikuti QPalette.Window. Warna teks dan border
    diturunkan dari QPalette.WindowText dan QPalette.Mid, lalu dilembutkan
    dengan mencampurkannya ke warna background. Font, radius, dan padding
    diatur terpusat. Warna teks disisipkan eksplisit ke markup tooltip agar
    tetap seragam antar-widget.
    """
    app = QApplication.instance()
    if app is None:
        return False

    # Parameter tetap dipertahankan untuk kompatibilitas pemanggil lama.
    del is_dark
    palette = QPalette(app.palette())
    background_color = palette.color(QPalette.ColorRole.Window)
    # Tetap bersumber dari palette aplikasi, tetapi teks tidak memakai
    # WindowText mentah agar tampil lebih soft di Light maupun Dark Mode.
    text_color = _blend_color(
        palette.color(QPalette.ColorRole.WindowText),
        background_color,
        TOOLTIP_TEXT_BLEND_RATIO,
    )
    border_color = _blend_color(
        palette.color(QPalette.ColorRole.Mid),
        background_color,
        TOOLTIP_BORDER_BLEND_RATIO,
    )

    font = QFont(app.font())
    font.setPointSizeF(TOOLTIP_FONT_SIZE_PT)
    QToolTip.setFont(font)

    palette.setColor(QPalette.ColorRole.ToolTipBase, background_color)
    palette.setColor(QPalette.ColorRole.ToolTipText, text_color)
    QToolTip.setPalette(palette)

    _apply_tooltip_stylesheet(
        app,
        background_color=background_color,
        text_color=text_color,
        border_color=border_color,
    )
    _refresh_registered_tooltips(app, text_color)

    theme_key = "dark" if background_color.lightness() < 128 else "light"
    setattr(app, "_kargo_tooltip_theme", theme_key)
    setattr(app, "_kargo_tooltip_style_initialized", True)
    return True
