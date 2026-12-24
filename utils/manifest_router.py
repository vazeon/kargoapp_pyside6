from __future__ import annotations

from PySide6.QtWidgets import QAbstractItemView, QTableWidget, QVBoxLayout, QWidget

from config import CURRENT_SESSION, BRANCH_ACCESS_VIEW, mode_akses_cabang

class ManifestRouter(QWidget):
    """Memuat model Manifest sesuai cabang aktif, bukan home branch akun."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._module = None
        self._active_branch = ""
        self._access_mode = "FULL"
        self.refresh_session_ui()

    @staticmethod
    def _branch_active():
        return str(CURRENT_SESSION.get("kode_cabang") or "").strip().upper()

    def _buat_module(self, branch):
        if branch == "JKT":
            from tabs.tab_manifest_jakarta import TabManifestJakarta
            return TabManifestJakarta()

        # Model Surabaya existing tetap dipakai untuk SBY. Cabang lain yang
        # tersedia pada cakupan aplikasi tetap menggunakan Manifest existing.
        from tabs.tab_manifest import TabManifest
        return TabManifest()

    def _konfigurasi_scroll_module(self, widget):
        for table in widget.findChildren(QTableWidget):
            table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

    def _replace_module(self, branch):
        old = self._module
        if old is not None:
            self._layout.removeWidget(old)
            old.setParent(None)
            old.deleteLater()

        self._module = self._buat_module(branch)
        self._active_branch = branch
        self._layout.addWidget(self._module)
        self._konfigurasi_scroll_module(self._module)
        self._access_mode = str(
            CURRENT_SESSION.get("active_access_mode") or mode_akses_cabang(branch)
        ).strip().upper()
        setter = getattr(self._module, "set_branch_access_mode", None)
        if callable(setter):
            setter(self._access_mode)
        theme = getattr(self._module, "sesuaikan_tema_lokal", None)
        if callable(theme):
            theme()

    @property
    def active_module(self):
        return self._module

    @property
    def active_branch(self):
        return self._active_branch

    def refresh_session_ui(self, *args, **kwargs):
        branch = self._branch_active()
        if not branch:
            return
        mode = str(
            CURRENT_SESSION.get("active_access_mode") or mode_akses_cabang(branch)
        ).strip().upper()

        if self._module is None or branch != self._active_branch:
            self._replace_module(branch)
            return

        if mode != self._access_mode:
            self.set_branch_access_mode(mode)

        refresh = getattr(self._module, "refresh_session_ui", None)
        if callable(refresh):
            refresh(*args, **kwargs)

    def set_branch_access_mode(self, mode):
        self._access_mode = str(mode or BRANCH_ACCESS_VIEW).strip().upper()
        setter = getattr(self._module, "set_branch_access_mode", None)
        if callable(setter):
            setter(self._access_mode)

    def sesuaikan_tema_lokal(self):
        theme = getattr(self._module, "sesuaikan_tema_lokal", None)
        if callable(theme):
            theme()

    def ekspor_manifest_excel(self):
        export = getattr(self._module, "ekspor_manifest_excel", None)
        if callable(export):
            return export()
        return None
