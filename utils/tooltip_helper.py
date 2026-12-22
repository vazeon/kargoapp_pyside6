# utils/tooltip_helper.py
"""Helper global untuk konsistensi teks dan tampilan tooltip aplikasi Kargo."""

from __future__ import annotations

import html
import re
import weakref

from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import QApplication, QToolTip


TOOLTIP_FONT_SIZE_PT = 9.0
TOOLTIP_BORDER_RADIUS_PX = 4
TOOLTIP_PADDING = "2px 4px"

_STYLE_START = "/* KARGO_TOOLTIP_STYLE_START */"
_STYLE_END = "/* KARGO_TOOLTIP_STYLE_END */"
_REGISTRY_ATTR = "_kargo_tooltip_registry"


def format_tooltip_text(text: object) -> str:
    """Rapikan tooltip menjadi satu baris dan hilangkan spasi berlebih."""
    return " ".join(str(text or "").split())


def _render_tooltip_text(text: str, text_color) -> str:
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
            registry.pop(key, None)


def set_tooltip(target, text: object, *, column: int | None = None) -> bool:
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
        text_color = app.palette().color(QPalette.ColorRole.ToolTipText)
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


def apply_tooltip_style() -> bool:
    app = QApplication.instance()
    if app is None:
        return False
    palette = QPalette(app.palette())
    background_color = palette.color(QPalette.ColorRole.ToolTipBase)
    text_color = palette.color(QPalette.ColorRole.ToolTipText)
    border_color = palette.color(QPalette.ColorRole.Midlight)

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
    setattr(app, "_kargo_tooltip_style_initialized", True)
    return True
