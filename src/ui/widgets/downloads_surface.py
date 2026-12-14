"""Inline, scrollable Downloads surface for the main window.

This is the small live surface toggled from the shell's Downloads tab: a
scroll area holding one
:class:`~ui.widgets.downloads_preview.DownloadsPreview`, with no header of
its own.  It owns no job lifecycle and opens no modal -- it forwards the
preview's Pause/Cancel presses as its own no-arg signals, its idle
Download settings action, and Escape as ``back_requested``.

The preview is created when the surface is created (the main window only
creates the surface lazily, on first open) and recreated only when the
theme changes, with the last rendered state, active identity and queue
rows re-applied so a retheme never loses the current download.
"""

import inspect
import logging

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)


def numeric_appid(value):
    """Return ``value`` as a numeric AppID string, or ``None``.

    Only positive numeric game AppIDs are passed to the preview: booleans,
    placeholders such as ``"0"``/``"Workshop"``/``"N/A"``, floats and
    non-numeric strings are all rejected.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) > 0:
            return text
    return None


class DownloadsSurface(QWidget):
    """Scrollable :class:`DownloadsPreview`, inline in a window."""

    pause_requested = pyqtSignal()
    cancel_requested = pyqtSignal()
    back_requested = pyqtSignal()
    settings_requested = pyqtSignal()

    def __init__(self, parent=None, *, background: str = "#111318", accent: str = "#a1c9fd") -> None:
        super().__init__(parent)
        self._background = str(background or "#111318")
        self._accent = str(accent or "#a1c9fd")
        self._last_state = None
        self._last_stealth = False
        self._active = ("", "", "", None)
        self._queue_rows: list[tuple[str, str, str | None]] = []
        self._preview_accepts_appid = False
        self._preview_accepts_stealth = False
        self._preview = None

        self.setObjectName("downloadsSurface")
        self.setAccessibleName("Downloads")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumWidth(0)
        # Focusable so Escape reaches keyPressEvent even with no child
        # control focused; the main window focuses it on open.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(self._surface_style())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setObjectName("downloadsScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self.scroll_area, 1)

        preview = self._make_preview()
        self._preview = preview
        self.scroll_area.setWidget(preview)

    # -- the hosted preview --------------------------------------------------

    @property
    def preview(self):
        return self._preview

    @property
    def downloads_preview(self):
        return self._preview

    def _surface_style(self) -> str:
        return (
            "DownloadsSurface { background-color: "
            f"{self._background}; border: none; }}"
            "QScrollArea#downloadsScrollArea { background: transparent; border: none; }"
        )

    def _make_preview(self):
        from ui.widgets.downloads_preview import DownloadsPreview

        preview = DownloadsPreview(
            self, background=self._background, accent=self._accent
        )
        preview.pause_requested.connect(self.pause_requested.emit)
        preview.cancel_requested.connect(self.cancel_requested.emit)
        # The idle CTA belongs to the preview; enable it and forward its
        # Download settings action as this surface's own signal (also
        # after a theme rebuild).
        enable_idle_actions = getattr(preview, "set_idle_actions_enabled", None)
        if callable(enable_idle_actions):
            enable_idle_actions(True)
        settings_signal = getattr(preview, "settings_requested", None)
        if settings_signal is not None:
            settings_signal.connect(self.settings_requested.emit)
        try:
            params = inspect.signature(preview.set_active).parameters
            self._preview_accepts_appid = "appid" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._preview_accepts_appid = False
        try:
            params = inspect.signature(preview.render).parameters
            self._preview_accepts_stealth = "stealth" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._preview_accepts_stealth = False
        return preview

    # -- feeding the preview (mirrors its micro-interface) -------------------

    def render(self, state, *, stealth=None) -> None:
        """Forward one real ``DownloadStatusState`` snapshot to the preview.

        ``stealth`` marks a live proxied job (host-decided); omitted calls
        reuse the last value so theme rebuilds/replays keep the prefix.
        """
        self._last_state = state
        if stealth is not None:
            self._last_stealth = bool(stealth)
        if self._preview is not None:
            if self._preview_accepts_stealth:
                self._preview.render(state, stealth=self._last_stealth)
            else:
                self._preview.render(state)

    def set_active(self, name: str = "", subtitle: str = "", detail: str = "",
                   appid=None) -> None:
        """Present the active download; ``appid`` is numeric-only or ``None``."""
        appid_text = numeric_appid(appid)
        self._active = (str(name or ""), str(subtitle or ""), str(detail or ""), appid_text)
        if self._preview is None:
            return
        if self._preview_accepts_appid:
            self._preview.set_active(
                self._active[0], self._active[1], self._active[2], appid=appid_text
            )
        else:
            self._preview.set_active(self._active[0], self._active[1], self._active[2])

    def set_queue(self, rows) -> None:
        """Replace the queue rows with ``(name, action, appid_or_None)`` triples."""
        normalized: list[tuple[str, str, str | None]] = []
        for row in rows or []:
            if row is None:
                continue
            if isinstance(row, str):
                normalized.append((row, "", None))
                continue
            try:
                name = row[0]
                action = row[1] if len(row) > 1 else ""
                appid = row[2] if len(row) > 2 else None
            except (TypeError, IndexError, KeyError):
                logger.debug("Skipping invalid downloads surface queue row")
                continue
            normalized.append(
                (str(name or ""), str(action or ""), numeric_appid(appid))
            )
        self._queue_rows = list(normalized)
        if self._preview is not None:
            self._preview.set_queue(list(normalized))

    # -- theme ----------------------------------------------------------------

    def apply_theme(self, background: str, accent: str) -> bool:
        """Recreate the preview in new colours, preserving its current state.

        Returns ``True`` when the preview was rebuilt.  The surface's own
        Pause/Cancel/Escape/Settings signals keep their single connections;
        only the (short-lived) preview forwards are rewired, exactly once.
        """
        background = str(background or "#111318")
        accent = str(accent or "#a1c9fd")
        if background == self._background and accent == self._accent:
            return False
        self._background = background
        self._accent = accent
        self.setStyleSheet(self._surface_style())

        new_preview = self._make_preview()
        self._preview = new_preview
        self.scroll_area.setWidget(new_preview)
        if self._last_state is not None:
            self.render(self._last_state)
        if self._active[0]:
            self.set_active(*self._active[:3], appid=self._active[3])
        if self._queue_rows:
            self.set_queue(list(self._queue_rows))
        return True

    def keyPressEvent(self, event):  # noqa: N802 - Qt naming
        if event.key() == Qt.Key.Key_Escape:
            self.back_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


__all__ = ["DownloadsSurface", "numeric_appid"]
