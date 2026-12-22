# utils/ui_metrics.py
"""Perhitungan responsive UI berdasarkan ruang layar yang tersedia.

Modul ini hanya menyediakan konstanta dan perhitungan metrik. Penerapan ke
QWidget, layout, dan stylesheet dilakukan oleh ``utils.ui_scaler`` atau helper
komponen yang memang membutuhkan ukuran hasil scaling.

Prinsip:
- baseline desain: 1600x900 logical pixel;
- layar kecil dibuat lebih compact secara bertahap;
- layar besar hanya diperbesar sedikit agar UI tidak berlebihan;
- object QScreen hanya dibaca saat diperlukan, tidak disimpan sebagai state.
"""

from __future__ import annotations

from typing import Optional, Tuple

from PySide6.QtGui import QGuiApplication


# ---------------------------------------------------------------------------
# Konfigurasi baseline responsive UI
# ---------------------------------------------------------------------------
BASELINE_WIDTH = 1600
BASELINE_HEIGHT = 900
MIN_UI_SCALE = 0.84
MAX_UI_SCALE = 1.06

# Geometri baseline tab utama dan subtab (logical pixel).
TAB_MIN_WIDTH = 88
TAB_PADDING_V = 10
TAB_PADDING_H = 16
NESTED_TAB_PADDING_V = 5
NESTED_TAB_PADDING_H = 12

# Geometri kontrol pada corner-widget kanan MainTabs.
TOP_RIGHT_CONTROL_HEIGHT = 28
MAIN_TAB_BAR_MIN_HEIGHT = 36

_APP_SCALE_PROPERTY = "_responsive_ui_scale"


__all__ = [
    "BASELINE_WIDTH",
    "BASELINE_HEIGHT",
    "MIN_UI_SCALE",
    "MAX_UI_SCALE",
    "TAB_MIN_WIDTH",
    "TAB_PADDING_V",
    "TAB_PADDING_H",
    "NESTED_TAB_PADDING_V",
    "NESTED_TAB_PADDING_H",
    "TOP_RIGHT_CONTROL_HEIGHT",
    "MAIN_TAB_BAR_MIN_HEIGHT",
    "hitung_ui_scale",
    "tetapkan_ui_scale_aktif",
    "dapatkan_ukuran_layar_aktif",
    "dapatkan_ui_scale",
    "skalakan_px",
]


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(float(minimum), min(float(value), float(maximum)))


def hitung_ui_scale(width: int | float, height: int | float) -> float:
    """Hitung faktor density dari ukuran logical-pixel area kerja."""
    width = max(1.0, float(width))
    height = max(1.0, float(height))

    scale_w = width / BASELINE_WIDTH
    scale_h = height / BASELINE_HEIGHT
    return _clamp(min(scale_w, scale_h), MIN_UI_SCALE, MAX_UI_SCALE)


def tetapkan_ui_scale_aktif(scale: float) -> float:
    """Simpan scale aktif sebagai float pada QApplication.

    Hanya angka yang disimpan, bukan object QScreen. Dengan begitu helper yang
    dipanggil ketika widget dinamis dibuat dapat memakai scale MainWindow.
    """
    scale = _clamp(scale, MIN_UI_SCALE, MAX_UI_SCALE)
    app = QGuiApplication.instance()
    if app is not None:
        try:
            app.setProperty(_APP_SCALE_PROPERTY, float(scale))
        except RuntimeError:
            pass
    return scale


def _scale_tersimpan_aplikasi() -> Optional[float]:
    app = QGuiApplication.instance()
    if app is None:
        return None
    try:
        raw = app.property(_APP_SCALE_PROPERTY)
    except RuntimeError:
        return None
    if raw is None:
        return None
    return _clamp(float(raw), MIN_UI_SCALE, MAX_UI_SCALE)


def _baca_geometry_screen(screen) -> Optional[Tuple[int, int]]:
    """Baca availableGeometry tanpa menyimpan wrapper QScreen."""
    if screen is None:
        return None
    try:
        geometry = screen.availableGeometry()
        return max(1, int(geometry.width())), max(1, int(geometry.height()))
    except RuntimeError:
        return None


def dapatkan_ukuran_layar_aktif() -> Tuple[int, int]:
    """Ambil ukuran area kerja layar aktif, dengan fallback baseline."""
    app = QGuiApplication.instance()
    if app is None:
        return BASELINE_WIDTH, BASELINE_HEIGHT

    try:
        window = app.focusWindow()
    except RuntimeError:
        window = None

    if window is not None:
        try:
            ukuran = _baca_geometry_screen(window.screen())
        except RuntimeError:
            ukuran = None
        if ukuran is not None:
            return ukuran

    try:
        ukuran = _baca_geometry_screen(app.primaryScreen())
    except RuntimeError:
        ukuran = None

    return ukuran or (BASELINE_WIDTH, BASELINE_HEIGHT)


def dapatkan_ui_scale() -> float:
    """Ambil scale aktif tanpa mempertahankan object QScreen."""
    scale = _scale_tersimpan_aplikasi()
    if scale is not None:
        return scale
    width, height = dapatkan_ukuran_layar_aktif()
    return hitung_ui_scale(width, height)


def skalakan_px(
    value: int | float,
    *,
    scale: Optional[float] = None,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    """Skalakan logical pixel desain dari baseline 1600x900."""
    if scale is None:
        scale = dapatkan_ui_scale()
    else:
        scale = _clamp(scale, MIN_UI_SCALE, MAX_UI_SCALE)

    angka = float(value)

    if angka == 0:
        result = 0
    else:
        result = round(angka * scale)
        if angka > 0:
            result = max(1, result)
        else:
            result = min(-1, result)

    if minimum is not None:
        result = max(int(minimum), result)
    if maximum is not None:
        result = min(int(maximum), result)
    return int(result)
