# utils/ui_scaler.py

from __future__ import annotations

import re
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QObject, QPointF, QSize, QTimer
from shiboken6 import getCppPointer as _shiboken_get_cpp_pointer
from shiboken6 import isValid as _shiboken_is_valid

from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHeaderView,
    QLayout,
    QMessageBox,
    QSplitter,
    QTabBar,
    QToolBar,
    QWidget,
)

from utils.ui_metrics import (
    dapatkan_ukuran_layar_aktif,
    hitung_ui_scale,
    skalakan_px,
    tetapkan_ui_scale_aktif,
)

QT_GEOMETRY_MAX = 16_777_215

_BASE_MIN_W = "_ui_base_min_width"
_BASE_MIN_H = "_ui_base_min_height"
_BASE_MAX_W = "_ui_base_max_width"
_BASE_MAX_H = "_ui_base_max_height"
_BASE_ICON_W = "_ui_base_icon_width"
_BASE_ICON_H = "_ui_base_icon_height"
_BASE_SPLITTER_HANDLE = "_ui_base_splitter_handle"
_BASE_QSS = "_ui_base_stylesheet"
_LAST_SCALED_QSS = "_ui_last_scaled_stylesheet"
_EXPLICIT_GEOMETRY = "_ui_scaler_explicit_geometry"
_SCREEN_CONNECTED = "_ui_scaler_screen_connected"
_MIN_RENDER_W = "_ui_scaler_min_width"
_MIN_RENDER_H = "_ui_scaler_min_height"
_LAYOUT_CONTENT_SIGNATURE = "_ui_scaler_layout_content_signature"

_GEOMETRY_QSS_PROPERTIES = {
    "padding",
    "padding-left",
    "padding-right",
    "padding-top",
    "padding-bottom",
    "margin",
    "margin-left",
    "margin-right",
    "margin-top",
    "margin-bottom",
    "min-width",
    "max-width",
    "min-height",
    "max-height",
    "width",
    "height",
    "border-radius",
    "border-top-left-radius",
    "border-top-right-radius",
    "border-bottom-left-radius",
    "border-bottom-right-radius",
    "qproperty-iconsize",
    "outline-offset",
}

_DECLARATION_RE = re.compile(
    r"(?P<property>[A-Za-z][A-Za-z0-9_-]*)\s*:\s*(?P<value>[^;{}]+)(?P<semi>;)",
    flags=re.MULTILINE,
)
_PX_VALUE_RE = re.compile(r"(?P<number>-?\d+(?:\.\d+)?)px\b", flags=re.IGNORECASE)


def _scaled_px_token(match: re.Match[str], scale: float) -> str:
    raw = float(match.group("number"))
    if raw == 0:
        return "0px"
    scaled = round(raw * scale)
    if raw > 0:
        scaled = max(1, scaled)
    else:
        scaled = min(-1, scaled)
    return f"{scaled}px"


def skalakan_qss_geometri(qss: str, scale: float) -> str:
    """Skalakan hanya properti geometry QSS; font-size dan border tetap utuh."""
    if not isinstance(qss, str) or not qss.strip():
        return qss

    def replace_declaration(match: re.Match[str]) -> str:
        prop = match.group("property")
        value = match.group("value")
        if prop.lower() not in _GEOMETRY_QSS_PROPERTIES:
            return match.group(0)
        scaled_value = _PX_VALUE_RE.sub(
            lambda token: _scaled_px_token(token, scale),
            value,
        )
        return f"{prop}: {scaled_value}{match.group('semi')}"

    return _DECLARATION_RE.sub(replace_declaration, qss)


def _property_int(obj: QObject, name: str, current: int) -> int:
    try:
        existing = obj.property(name)
    except RuntimeError:
        return int(current)
    if existing is None:
        try:
            obj.setProperty(name, int(current))
        except RuntimeError:
            return int(current)
        return int(current)
    return int(existing)


def _property_text(obj: QObject, name: str) -> Optional[str]:
    try:
        value = obj.property(name)
    except RuntimeError:
        return None
    return None if value is None else str(value)


def _optional_positive_int_property(obj: QObject, name: str) -> Optional[int]:
    """Baca floor geometry opsional tanpa membuat baseline/property baru."""
    try:
        value = obj.property(name)
    except RuntimeError:
        return None
    if value is None:
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def _set_property(obj: QObject, name: str, value) -> None:
    try:
        obj.setProperty(name, value)
    except RuntimeError:
        pass


def _ancestor_item_view(widget: QWidget) -> bool:
    """True untuk child internal tabel/list, bukan item-view root itu sendiri."""
    # QTableWidgetItem bukan QWidget dan tidak memiliki parentWidget().
    # Guard ini juga melindungi helper dari objek Qt lain yang terselip.
    if not isinstance(widget, QWidget):
        return False

    try:
        parent = widget.parentWidget()
    except (AttributeError, RuntimeError, TypeError):
        return False

    while isinstance(parent, QWidget):
        if isinstance(parent, QAbstractItemView):
            return True
        try:
            parent = parent.parentWidget()
        except (AttributeError, RuntimeError, TypeError):
            return False
    return False


def _dalam_message_box(widget: QWidget) -> bool:
    """True bila widget adalah QMessageBox atau child internalnya."""
    # Jangan memanggil parentWidget() pada QTableWidgetItem/QObject non-widget.
    if not isinstance(widget, QWidget):
        return False

    current = widget
    while isinstance(current, QWidget):
        if isinstance(current, QMessageBox):
            return True
        try:
            current = current.parentWidget()
        except (AttributeError, RuntimeError, TypeError):
            return False
    return False


def _collect_root_widgets(root: QWidget) -> list[QWidget]:
    """Ambil hanya QWidget dari tree root dan hilangkan duplikat."""
    if not isinstance(root, QWidget):
        return []

    widgets = [root]
    try:
        children = root.findChildren(QWidget)
    except (AttributeError, RuntimeError, TypeError):
        children = ()

    seen = {id(root)}
    for child in children:
        # Semua operasi scaler di bawah hanya valid untuk QWidget.
        if not isinstance(child, QWidget):
            continue
        child_id = id(child)
        if child_id in seen:
            continue
        seen.add(child_id)
        widgets.append(child)
    return widgets


def _layout_dalam_message_box(layout: QLayout) -> bool:
    """True bila layout dimiliki oleh QMessageBox atau salah satu child-nya."""
    try:
        parent = layout.parent()
    except RuntimeError:
        return False

    while parent is not None:
        if isinstance(parent, QMessageBox):
            return True
        if isinstance(parent, QWidget) and _dalam_message_box(parent):
            return True
        try:
            parent = parent.parent()
        except RuntimeError:
            return False
    return False


def _qt_cpp_identity(obj: object) -> int:
    """Identitas C++ stabil meski wrapper Python dibuat ulang oleh Shiboken."""
    pointers = _shiboken_get_cpp_pointer(obj)
    return int(pointers[0]) if pointers else 0


def _layout_content_signature(layout: QLayout) -> str:
    """Identitas item layout untuk mendeteksi perubahan struktur tanpa sweep ulang."""
    count = layout.count()
    parts = [str(count)]
    for index in range(count):
        item = layout.itemAt(index)
        if item is None:
            parts.append(f"empty:{index}")
            continue

        widget = item.widget()
        if widget is not None:
            parts.append(f"widget:{_qt_cpp_identity(widget)}")
            continue

        child_layout = item.layout()
        if child_layout is not None:
            parts.append(f"layout:{_qt_cpp_identity(child_layout)}")
            continue

        spacer = item.spacerItem()
        if spacer is not None:
            parts.append(f"spacer:{_qt_cpp_identity(spacer)}")
            continue

        parts.append(f"item:{index}")

    return "|".join(parts)


def _qt_object_alive(obj: QObject) -> bool:
    """Periksa validitas wrapper Qt melalui Shiboken."""
    return isinstance(obj, QObject) and bool(_shiboken_is_valid(obj))


class ResponsiveUIScaler(QObject):
    """Manager responsive untuk satu top-level/root QWidget."""

    def __init__(
            self,
            root: QWidget,
            *,
            on_scale_changed: Optional[Callable[[float], None]] = None,
    ) -> None:
        super().__init__(root)
        self._initialized = False
        self._root = root
        self._on_scale_changed = on_scale_changed
        self._scale: Optional[float] = None
        self._apply_pending = False
        self._applying = False
        self._spacer_bases = {}
        # Gabungkan perubahan widget dinamis menjadi satu pass. Event Show child
        # tidak lagi menjadwalkan sweep seluruh tree (lihat eventFilter).
        self._apply_timer = QTimer(self)
        self._apply_timer.setSingleShot(True)
        self._apply_timer.setInterval(30)
        self._apply_timer.timeout.connect(self.apply_now)
        self._install_filters()
        self._initialized = True

    @property
    def scale(self) -> float:
        return float(self._scale if self._scale is not None else 1.0)

    def _root_available_size(self) -> tuple[int, int]:
        # apply_now() sudah memastikan root masih valid sebelum helper ini dipanggil.
        root = self._root
        try:
            handle = root.windowHandle()
        except RuntimeError:
            handle = None

        if handle is not None:
            try:
                screen = handle.screen()
                if screen is not None:
                    geometry = screen.availableGeometry()
                    return max(1, int(geometry.width())), max(1, int(geometry.height()))
            except RuntimeError:
                pass

        return dapatkan_ukuran_layar_aktif()

    def _ensure_screen_connection(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            handle = root.windowHandle()
        except RuntimeError:
            return
        if handle is None:
            return
        try:
            if bool(handle.property(_SCREEN_CONNECTED)):
                return
            handle.screenChanged.connect(self._on_screen_changed)
            handle.setProperty(_SCREEN_CONNECTED, True)
        except RuntimeError:
            return

    def _on_screen_changed(self, *_args) -> None:
        self.schedule_apply()

    def _widget_has_unprocessed_layout_structure(self, widget: QObject) -> bool:
        if not isinstance(widget, QWidget):
            return False

        layouts = []
        seen = set()
        try:
            own_layout = widget.layout()
            if own_layout is not None:
                layouts.append(own_layout)
            layouts.extend(widget.findChildren(QLayout))
        except RuntimeError:
            return False

        for layout in layouts:
            ident = id(layout)
            if ident in seen:
                continue
            seen.add(ident)
            if _layout_dalam_message_box(layout):
                continue
            try:
                current = _layout_content_signature(layout)
            except RuntimeError:
                continue
            previous = _property_text(layout, _LAYOUT_CONTENT_SIGNATURE)
            if current != previous:
                return True
        return False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not getattr(self, "_initialized", False):
            return False
        if getattr(self, "_applying", True):
            return False

        event_type = event.type()

        # Show pada child sering terjadi ketika layout mengaktifkan scrollbar,
        # editor, atau widget internal saat window di-resize. Menjadwalkan
        # apply_now dari setiap Show membuat seluruh tree QWidget/layout disapu
        # berulang kali selama drag resize. Show hanya diperlukan untuk
        # menghubungkan screen native milik top-level window.
        if event_type == QEvent.Type.Show:
            if watched is self._root:
                self._ensure_screen_connection()
            return False

        if event_type == QEvent.Type.LayoutRequest:
            # LayoutRequest juga muncul saat spacer ditambahkan tanpa QWidget
            # baru. Jadwalkan sweep hanya bila struktur item layout memang berubah.
            if self._widget_has_unprocessed_layout_structure(watched):
                self.schedule_apply()
            return False

        if event_type in {
            QEvent.Type.ChildAdded,
            QEvent.Type.ParentChange,
        } or (
            event_type == QEvent.Type.StyleChange
            and bool(watched.property(_EXPLICIT_GEOMETRY))
        ):
            self.schedule_apply()
        return False

    def schedule_apply(self) -> None:
        if self._apply_pending:
            return
        root = self._root
        if root is None or not _qt_object_alive(root):
            self._root = None
            self._apply_pending = False
            return
        self._apply_pending = True
        self._apply_timer.start()

    def _install_filters(self) -> None:
        root = self._root
        if not isinstance(root, QWidget):
            return

        for widget in _collect_root_widgets(root):
            if _dalam_message_box(widget):
                continue
            try:
                if not bool(widget.property("_ui_scaler_filter_installed")):
                    widget.installEventFilter(self)
                    widget.setProperty("_ui_scaler_filter_installed", True)
            except (AttributeError, RuntimeError, TypeError):
                # Satu wrapper Qt yang tidak valid tidak boleh membatalkan
                # pemasangan filter untuk widget lain.
                continue
        self._ensure_screen_connection()

    def _scale_widget_constraints(self, widget: QWidget, scale: float) -> None:
        # QSS/theme dapat mengubah constraint walaupun scale belum berubah.
        # Periksa geometry aktual sebelum fast-exit untuk icon/effect.
        last_scale = _property_text(widget, "_ui_scaler_last_scale")

        if _dalam_message_box(widget):
            return

        if _ancestor_item_view(widget) and not bool(widget.property(_EXPLICIT_GEOMETRY)):
            return
        if isinstance(widget, QHeaderView):
            return

        try:
            min_w = _property_int(widget, _BASE_MIN_W, widget.minimumWidth())
            min_h = _property_int(widget, _BASE_MIN_H, widget.minimumHeight())
            max_w = _property_int(widget, _BASE_MAX_W, widget.maximumWidth())
            max_h = _property_int(widget, _BASE_MAX_H, widget.maximumHeight())

            target_min_w = skalakan_px(min_w, scale=scale) if min_w > 0 else 0
            target_min_h = skalakan_px(min_h, scale=scale) if min_h > 0 else 0

            render_floor_w = _optional_positive_int_property(widget, _MIN_RENDER_W)
            render_floor_h = _optional_positive_int_property(widget, _MIN_RENDER_H)
            if render_floor_w is not None:
                target_min_w = max(target_min_w, render_floor_w)
            if render_floor_h is not None:
                target_min_h = max(target_min_h, render_floor_h)

            target_max_w = (
                QT_GEOMETRY_MAX
                if max_w >= QT_GEOMETRY_MAX
                else skalakan_px(max_w, scale=scale, minimum=max(1, target_min_w))
            )
            target_max_h = (
                QT_GEOMETRY_MAX
                if max_h >= QT_GEOMETRY_MAX
                else skalakan_px(max_h, scale=scale, minimum=max(1, target_min_h))
            )

            if min_w == max_w and max_w < QT_GEOMETRY_MAX:
                if (widget.minimumWidth() != target_min_w
                        or widget.maximumWidth() != target_min_w):
                    widget.setFixedWidth(target_min_w)
            else:
                if widget.minimumWidth() != target_min_w:
                    widget.setMinimumWidth(target_min_w)
                if widget.maximumWidth() != target_max_w:
                    widget.setMaximumWidth(target_max_w)

            if min_h == max_h and max_h < QT_GEOMETRY_MAX:
                if (widget.minimumHeight() != target_min_h
                        or widget.maximumHeight() != target_min_h):
                    widget.setFixedHeight(target_min_h)
            else:
                if widget.minimumHeight() != target_min_h:
                    widget.setMinimumHeight(target_min_h)
                if widget.maximumHeight() != target_max_h:
                    widget.setMaximumHeight(target_max_h)
        except RuntimeError:
            return

        if last_scale == str(scale):
            return
        _set_property(widget, "_ui_scaler_last_scale", str(scale))

        if isinstance(widget, QSplitter):
            try:
                base = _property_int(widget, _BASE_SPLITTER_HANDLE, widget.handleWidth())
                widget.setHandleWidth(max(1, skalakan_px(base, scale=scale)))
            except RuntimeError:
                pass

        if isinstance(widget, (QAbstractButton, QTabBar, QToolBar)):
            try:
                icon_size = widget.iconSize()
                base_w = _property_int(widget, _BASE_ICON_W, icon_size.width())
                base_h = _property_int(widget, _BASE_ICON_H, icon_size.height())
                if base_w > 0 and base_h > 0:
                    widget.setIconSize(QSize(
                        skalakan_px(base_w, scale=scale, minimum=1),
                        skalakan_px(base_h, scale=scale, minimum=1),
                    ))
            except (AttributeError, RuntimeError):
                pass

        try:
            effect = widget.graphicsEffect()
        except RuntimeError:
            effect = None
        if isinstance(effect, QGraphicsDropShadowEffect):
            try:
                base_blur = getattr(effect, "_ui_base_blur_radius", effect.blurRadius())
                base_offset = getattr(effect, "_ui_base_offset", effect.offset())
                if not hasattr(effect, "_ui_base_blur_radius"):
                    effect._ui_base_blur_radius = float(base_blur)
                    effect._ui_base_offset = QPointF(base_offset)
                effect.setBlurRadius(max(1.0, float(base_blur) * scale))
                effect.setOffset(
                    float(base_offset.x()) * scale,
                    float(base_offset.y()) * scale,
                )
            except (AttributeError, RuntimeError, TypeError):
                pass

    def _scale_widget_stylesheet(self, widget: QWidget, scale: float) -> None:
        if _dalam_message_box(widget):
            return

        if isinstance(widget, QAbstractItemView) or _ancestor_item_view(widget):
            return

        try:
            current = widget.styleSheet()
        except RuntimeError:
            return

        last_scale = _property_text(widget, "_ui_scaler_qss_last_scale")
        last_scaled = _property_text(widget, _LAST_SCALED_QSS)

        # Fast-exit hanya aman bila scale DAN stylesheet masih sama.
        # Saat toggle theme pada scale yang sama, QSS baru harus ditangkap
        # sebagai baseline baru lalu di-scale satu kali.
        if last_scale == str(scale) and current == last_scaled:
            return

        if not current:
            _set_property(widget, "_ui_scaler_qss_last_scale", str(scale))
            _set_property(widget, _LAST_SCALED_QSS, "")
            return

        base = _property_text(widget, _BASE_QSS)

        if base is None or current != last_scaled:
            base = current
            _set_property(widget, _BASE_QSS, base)

        scaled = skalakan_qss_geometri(base, scale)
        if current != scaled:
            try:
                widget.setStyleSheet(scaled)
            except RuntimeError:
                return
        _set_property(widget, _LAST_SCALED_QSS, scaled)
        _set_property(widget, "_ui_scaler_qss_last_scale", str(scale))

    def _iter_layouts(self):
        root = self._root
        if root is None:
            return []
        layouts = []
        seen = set()
        try:
            root_layout = root.layout()
        except RuntimeError:
            root_layout = None
        if root_layout is not None:
            layouts.append(root_layout)
        try:
            layouts.extend(root.findChildren(QLayout))
        except RuntimeError:
            pass

        result = []
        for layout in layouts:
            ident = id(layout)
            if ident in seen:
                continue
            seen.add(ident)
            result.append(layout)
        return result

    def _scale_layout(self, layout: QLayout, scale: float) -> None:
        if _layout_dalam_message_box(layout):
            return

        try:
            content_signature = _layout_content_signature(layout)
        except RuntimeError:
            return

        last_scale = _property_text(layout, "_ui_scaler_last_scale")
        last_signature = _property_text(layout, _LAYOUT_CONTENT_SIGNATURE)
        # Layout yang sama pada scale yang sama boleh dilewati hanya jika
        # komposisi item-nya juga sama. Item baru (termasuk spacer) tetap diproses.
        if last_scale == str(scale) and last_signature == content_signature:
            return

        try:
            margins = layout.contentsMargins()
            base_left = _property_int(layout, "_ui_base_margin_left", margins.left())
            base_top = _property_int(layout, "_ui_base_margin_top", margins.top())
            base_right = _property_int(layout, "_ui_base_margin_right", margins.right())
            base_bottom = _property_int(layout, "_ui_base_margin_bottom", margins.bottom())
            layout.setContentsMargins(
                skalakan_px(base_left, scale=scale),
                skalakan_px(base_top, scale=scale),
                skalakan_px(base_right, scale=scale),
                skalakan_px(base_bottom, scale=scale),
            )

            spacing = layout.spacing()
            base_spacing = _property_int(layout, "_ui_base_spacing", spacing)
            if base_spacing >= 0:
                layout.setSpacing(skalakan_px(base_spacing, scale=scale))

            if isinstance(layout, QGridLayout):
                h_spacing = layout.horizontalSpacing()
                v_spacing = layout.verticalSpacing()
                base_h = _property_int(layout, "_ui_base_h_spacing", h_spacing)
                base_v = _property_int(layout, "_ui_base_v_spacing", v_spacing)
                if base_h >= 0:
                    layout.setHorizontalSpacing(skalakan_px(base_h, scale=scale))
                if base_v >= 0:
                    layout.setVerticalSpacing(skalakan_px(base_v, scale=scale))
        except RuntimeError:
            return

        self._scale_spacers(layout, scale)
        _set_property(layout, "_ui_scaler_last_scale", str(scale))
        _set_property(layout, _LAYOUT_CONTENT_SIGNATURE, content_signature)
        try:
            layout.invalidate()
        except RuntimeError:
            pass

    def _scale_spacers(self, layout: QLayout, scale: float) -> None:
        try:
            count = layout.count()
        except RuntimeError:
            return

        for index in range(count):
            try:
                item = layout.itemAt(index)
            except RuntimeError:
                continue
            if item is None:
                continue
            spacer = item.spacerItem()
            if spacer is None:
                continue

            ident = id(spacer)
            cached = self._spacer_bases.get(ident)
            if cached is None or cached[0] is not spacer:
                try:
                    hint = spacer.sizeHint()
                    policy = spacer.sizePolicy()
                    cached = (
                        spacer,
                        int(hint.width()),
                        int(hint.height()),
                        policy.horizontalPolicy(),
                        policy.verticalPolicy(),
                    )
                    self._spacer_bases[ident] = cached
                except RuntimeError:
                    continue

            _, base_w, base_h, h_policy, v_policy = cached
            try:
                spacer.changeSize(
                    skalakan_px(base_w, scale=scale),
                    skalakan_px(base_h, scale=scale),
                    h_policy,
                    v_policy,
                )
            except RuntimeError:
                continue

    def apply_now(self) -> None:
        self._apply_pending = False
        if self._apply_timer.isActive():
            self._apply_timer.stop()
        if self._applying:
            return

        root = self._root
        if root is None or not _qt_object_alive(root):
            self._root = None
            return

        width, height = self._root_available_size()
        scale = hitung_ui_scale(width, height)
        scale_changed = self._scale is None or abs(scale - self._scale) > 0.0001

        self._applying = True
        try:
            self._scale = tetapkan_ui_scale_aktif(scale)
            self._install_filters()

            if scale_changed and callable(self._on_scale_changed):
                self._on_scale_changed(self._scale)

            # Kumpulkan hanya QWidget. Jangan biarkan object item/model non-widget
            # masuk ke helper yang menggunakan parentWidget(), styleSheet(), dll.
            widgets = _collect_root_widgets(root)

            for widget in widgets:
                if not isinstance(widget, QWidget) or not _qt_object_alive(widget):
                    continue
                try:
                    self._scale_widget_stylesheet(widget, self._scale)
                    # Polish dapat menimpa min/max dari QSS tema. Constraint dari
                    # baseline eksplisit diterapkan sesudahnya, termasuk pada
                    # widget tersembunyi yang belum pernah di-polish.
                    try:
                        explicit_geometry = bool(widget.property(_EXPLICIT_GEOMETRY))
                    except RuntimeError:
                        continue
                    if explicit_geometry:
                        widget.ensurePolished()
                    self._scale_widget_constraints(widget, self._scale)
                except RuntimeError:
                    # Top-level window dapat dihancurkan oleh deleteLater()
                    # ketika timeout QTimer tertunda masih berada di event queue.
                    continue

            for layout in self._iter_layouts():
                self._scale_layout(layout, self._scale)

            try:
                root.updateGeometry()
                root.update()
            except RuntimeError:
                pass
        finally:
            self._applying = False


    def shutdown(self) -> None:
        """Lepaskan referensi root agar callback queued tidak menyentuh QWidget mati."""
        self._apply_pending = False
        self._apply_timer.stop()
        self._root = None
        self._on_scale_changed = None
        self._spacer_bases.clear()


__all__ = [
    "ResponsiveUIScaler",
    "skalakan_qss_geometri",
]