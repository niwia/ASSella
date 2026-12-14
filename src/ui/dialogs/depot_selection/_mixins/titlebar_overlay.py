"""Headless titlebar overlay for :class:`DepotSelectionDialog`.

Mirrors ``ui/dialogs/game_details/window_style.py``: the ``DialogTitleBar``
keeps only its min/max/close controls, as a small scrim panel floated over
the top-right of the hero/dialog. Its title label is hidden (the native
window title carries the game name), so no "Select Depots to ..." strip is
ever visible. Theme rebuilds re-apply the panel through the scoped
``DialogTitleBar`` subclass below.
"""

from PyQt6.QtCore import QRect
from PyQt6.QtGui import QColor

from ui.dialog_titlebar import DialogTitleBar as _BaseDialogTitleBar

OVERLAY_BAR_NAME = "depotTitleOverlayBar"
_OVERLAY_MARGIN = 6
_OVERLAY_TOP = 6


def _overlay_is_deleted(widget) -> bool:
    try:
        from PyQt6 import sip

        return sip.isdeleted(widget)
    except Exception:
        return False


def position_titlebar_overlay(dialog) -> None:
    """Place the min/max/close bar over the hero's top-right (cheap, raise only)."""
    bar = getattr(dialog, "title_bar", None)
    if bar is None or _overlay_is_deleted(bar) or dialog.width() <= 0:
        return
    if bar.parentWidget() is not dialog:
        bar.setParent(dialog)
    width = bar.width()
    if width <= 0:
        layout = bar.layout()
        width = layout.sizeHint().width() if layout is not None else 0
    if width <= 0:
        width = 70
    height = bar.height() or 32
    rect = QRect(max(0, dialog.width() - width - _OVERLAY_MARGIN), _OVERLAY_TOP, width, height)
    if bar.geometry() != rect:
        bar.setGeometry(rect)
    # Sits over the hero, so a collapsing hero can slide the controls under
    # the title block below it: raise only, never detach from the dialog.
    bar.raise_()


def apply_titlebar_overlay(dialog) -> None:
    """Style + mount the existing DialogTitleBar as a controls-only overlay panel."""
    bar = getattr(dialog, "title_bar", None)
    if bar is None or _overlay_is_deleted(bar) or _overlay_is_deleted(dialog):
        return
    if bar.parentWidget() is not dialog:
        bar.setParent(dialog)
    bar.setObjectName(OVERLAY_BAR_NAME)
    label = getattr(bar, "title_label", None)
    if label is not None and not _overlay_is_deleted(label):
        label.hide()  # controls only; the native window title carries the name
    if dialog.windowTitle():
        bar.setAccessibleName(dialog.windowTitle())
    layout = bar.layout()
    if layout is not None:
        width = layout.sizeHint().width()
        if width > 0:
            bar.setFixedWidth(width)
    bar.setFixedHeight(32)
    # Panel ink opposite the glyph ink, so the buttons stay legible over any
    # hero art / theme polarity (same scrim rule as Game Details).
    ink = getattr(bar, "_ink", None)
    if ink is None or not hasattr(ink, "red") or not ink.isValid():
        ink = QColor("#f7f8fa")
    lum = (ink.red() * 299 + ink.green() * 587 + ink.blue() * 114) / 1000
    scrim = "rgba(0, 0, 0, 0.45)" if lum > 128 else "rgba(255, 255, 255, 0.55)"
    desired = f"#{OVERLAY_BAR_NAME} {{ background-color: {scrim}; border-radius: 8px; }}"
    if bar.styleSheet() != desired:
        bar.setStyleSheet(desired)
    position_titlebar_overlay(dialog)


class DialogTitleBar(_BaseDialogTitleBar):
    """Depot dialog title bar: re-applies the overlay after theme rebuilds
    (the base hooks rewrite its stylesheet). Named like the base class so the
    global theme pass (which matches __class__.__name__) still reaches it."""

    def update_style(self) -> None:
        super().update_style()
        apply_titlebar_overlay(self.parent_dialog)

    def update_accent_color(self, color) -> None:
        super().update_accent_color(color)
        apply_titlebar_overlay(self.parent_dialog)


class TitlebarOverlayMixin:
    """Overlay mount/reposition hooks bound to the composed dialog class."""

    def _apply_titlebar_overlay(self) -> None:
        apply_titlebar_overlay(self)

    def _reposition_titlebar_overlay(self) -> None:
        position_titlebar_overlay(self)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition_titlebar_overlay()
