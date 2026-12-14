"""
The Game Details window's own stylesheet.

The window used to hardcode white ink and white overlay tints, which disappear
the moment a theme picks a light background. Everything here is derived from the
surface the window is painted on: `color_utils` picks the ink by WCAG contrast
and flips the overlay tints' polarity, so the window stays legible on any
background a built-in theme, a user theme or the custom colour picker hands it.

Two values deliberately follow the window rather than a fixed colour: the
combo box popup is painted with the window's background and its items with the
window's ink, so a dropdown can never be dark text on a dark popup.

One pre-existing declaration - `QLineEdit:disabled`'s
`border-color: rgba(255, 255, 255, 8)` - is malformed and is kept exactly as it
was, so nothing renders differently from before.
"""

from utils.color_utils import (
    get_best_foreground_color,
    get_raised_surface_tokens,
    is_light_color,
    surface_overlay_rgb,
)
import re

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QHBoxLayout, QWidget

from ui.dialog_titlebar import DialogTitleBar as _BaseDialogTitleBar


_WHITE_RGBA = re.compile(
    r"rgba\(\s*255\s*,\s*255\s*,\s*255\s*,\s*([0-9]*\.?[0-9]+)\s*\)",
    re.IGNORECASE,
)
_WHITE_INK = re.compile(r"#(?:FFFFFF|E0E0E0|DDDDDD)\b", re.IGNORECASE)


def adapt_stylesheet_for_surface(
    stylesheet: str, background: str, ink_override: str | None = None
) -> str:
    """Flip hard-coded light ink and overlays when a child sits on a light surface.

    The Game Details tabs have accumulated local stylesheets over time.  Their
    dark-theme literals are intentional and remain byte-identical there; on a
    light/custom background this translates white text to readable dark ink and
    white translucent overlays to their black equivalents without changing alpha.

    ``ink_override`` is the ink that actually sits under this widget's text
    when that is not the window surface -- e.g. white label text on a checked
    (accent-filled) MaterialTile, where the readable ink is whichever of
    black/white contrasts with the accent fill, not with the light window.
    """
    if not is_light_color(background) or not stylesheet:
        return stylesheet

    ink = ink_override or get_best_foreground_color(background)
    adapted = _WHITE_RGBA.sub(lambda match: f"rgba(0, 0, 0, {match.group(1)})", stylesheet)
    return _WHITE_INK.sub(ink, adapted)


_FILLED_BG = re.compile(
    r"background(?:-color)?\s*:\s*(#[0-9a-fA-F]{3,8})\b", re.IGNORECASE
)


def _filled_background(widget, root) -> str | None:
    """First solid hex fill on ``widget`` or its ancestors (below ``root``).

    A checked MaterialTile paints its labels on the accent fill; inactive
    tiles use translucent tints (rgba), which deliberately do not match --
    their text really does sit on the window surface and must flip.
    """
    current = widget
    while current is not None and current is not root:
        match = _FILLED_BG.search(current.styleSheet() or "")
        if match:
            return match.group(1)
        current = current.parentWidget()
    return None


def adapt_child_stylesheets(root) -> None:
    """Adapt existing child-widget stylesheets to the Game Details surface."""
    background = getattr(root, "background_color", "#111318")
    for widget in root.findChildren(QWidget):
        stylesheet = widget.styleSheet()
        if not stylesheet:
            continue
        filled = _filled_background(widget, root)
        ink_override = get_best_foreground_color(filled) if filled else None
        adapted = adapt_stylesheet_for_surface(stylesheet, background, ink_override)
        if adapted != stylesheet:
            widget.setStyleSheet(adapted)


def ink_on(background: str, alpha: float) -> str:
    """The window's own ink at `alpha`, following `background`'s polarity.

    White on the app's dark backgrounds, black on a light one, so an ad-hoc
    label or divider on a small widget still reads on either.
    """
    return f"rgba({surface_overlay_rgb(background)}, {alpha})"


OVERLAY_BAR_NAME = "gameDetailsOverlayBar"
_OVERLAY_MARGIN = 6
_OVERLAY_TOP = 6


def _overlay_is_deleted(widget) -> bool:
    try:
        from PyQt6 import sip

        return sip.isdeleted(widget)
    except Exception:
        return False


def position_titlebar_overlay(dialog) -> None:
    """Place the Game Details maximize/close bar over the hero's top-right.

    The bar is a child of the dialog itself (never of the hero), so it stays
    visible and clickable while the cover collapses and whatever paints the
    hero cannot bury it. Cheap: geometry compare + raise only.
    """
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
    bar.raise_()
    # The rating-badge overlay rides the same hooks (resize, theme rebuild,
    # tab switch), so it repositions wherever the window controls go.
    position_badge_overlay(dialog)


BADGE_OVERLAY_NAME = "gameDetailsBadgeOverlay"
_BADGE_OVERLAY_GAP = 8
_BADGE_OVERLAY_SPACING = 8


def _badge_widgets(dialog) -> list:
    badges = []
    for attr in ("_denuvo_badge_lbl", "_proton_badge_lbl"):
        widget = getattr(dialog, attr, None)
        if widget is not None and not _overlay_is_deleted(widget):
            badges.append(widget)
    return badges


def _adopt_into_layout(layout, widget) -> None:
    parent = widget.parentWidget()
    if parent is not None and parent.layout() is not None:
        old = parent.layout()
        if old.indexOf(widget) >= 0:
            old.removeWidget(widget)
    if layout.indexOf(widget) < 0:
        layout.addWidget(widget)


def position_badge_overlay(dialog) -> None:
    """Place the rating badges immediately left of the overlay window controls.

    Hidden until at least one badge shows itself. The overlay is a child of
    the dialog (never of the hero), so the badges stay fully visible and
    clickable while the cover collapses on scroll.
    """
    overlay = getattr(dialog, "_badge_overlay", None)
    if overlay is None or _overlay_is_deleted(overlay) or dialog.width() <= 0:
        return
    shown = [b for b in _badge_widgets(dialog) if not b.isHidden()]
    if not shown:
        if overlay.isVisible():
            overlay.hide()
        return
    bar = getattr(dialog, "title_bar", None)
    if bar is not None and not _overlay_is_deleted(bar) and bar.width() > 0:
        bar_x, bar_y, bar_h = bar.x(), bar.y(), bar.height() or 32
    else:
        bar_w = 70
        if bar is not None and not _overlay_is_deleted(bar):
            bar_layout = bar.layout()
            if bar_layout is not None and bar_layout.sizeHint().width() > 0:
                bar_w = bar_layout.sizeHint().width()
        bar_x, bar_y, bar_h = max(0, dialog.width() - bar_w - _OVERLAY_MARGIN), _OVERLAY_TOP, 32
    width = 0
    overlay_h = 0
    for badge in shown:
        badge.ensurePolished()
        width += badge.sizeHint().width()
        overlay_h = max(overlay_h, badge.height() or badge.sizeHint().height())
    width += _BADGE_OVERLAY_SPACING * (len(shown) - 1)
    if width <= 0:
        return
    if overlay_h <= 0:
        overlay_h = bar_h
    y = bar_y + max(0, (bar_h - overlay_h) // 2)
    rect = QRect(max(0, bar_x - _BADGE_OVERLAY_GAP - width), y, width, overlay_h)
    if overlay.geometry() != rect:
        overlay.setGeometry(rect)
    if not overlay.isVisible():
        overlay.show()
    overlay.raise_()


def mount_badge_overlay(dialog):
    """Mount the rating badges on a transparent dialog-level overlay row.

    Idempotent: adopts the Denuvo/ProtonDB badges (in that order) into the
    overlay layout on first call and keeps them there across hero/theme
    rebuilds. Returns the overlay widget.
    """
    overlay = getattr(dialog, "_badge_overlay", None)
    if overlay is not None and _overlay_is_deleted(overlay):
        overlay = None
    if overlay is None:
        overlay = QWidget(dialog)
        overlay.setObjectName(BADGE_OVERLAY_NAME)
        overlay.setStyleSheet("background: transparent; border: none;")
        layout = QHBoxLayout(overlay)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_BADGE_OVERLAY_SPACING)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        dialog._badge_overlay = overlay
        dialog._badge_overlay_layout = layout
    layout = overlay.layout()
    for badge in _badge_widgets(dialog):
        _adopt_into_layout(layout, badge)
    overlay.hide()
    position_badge_overlay(dialog)
    return overlay


def apply_titlebar_overlay(dialog) -> None:
    """Style + mount the existing DialogTitleBar as a hero overlay panel.

    Replaces the separate title strip: the (hidden) label keeps its text for
    accessibility while the native window title carries the name, and the
    maximize/close buttons sit on a small contrasting panel over the art.
    Theme rebuilds re-apply the panel through the scoped ``DialogTitleBar``
    subclass below (which overrides the two rebuild hooks), not through
    instance monkeypatching. Idempotent and cheap to re-call after
    logo/theme rebuilds; not called per scroll frame.
    """
    bar = getattr(dialog, "title_bar", None)
    if bar is None or _overlay_is_deleted(bar) or _overlay_is_deleted(dialog):
        return
    if bar.parentWidget() is not dialog:
        bar.setParent(dialog)
    bar.setObjectName(OVERLAY_BAR_NAME)
    label = getattr(bar, "title_label", None)
    if label is not None and not _overlay_is_deleted(label):
        label.hide()  # text retained (native windowTitle is the accessible name)
    if dialog.windowTitle():
        bar.setAccessibleName(dialog.windowTitle())

    layout = bar.layout()
    if layout is not None:
        width = layout.sizeHint().width()
        if width > 0:
            bar.setFixedWidth(width)
    bar.setFixedHeight(32)

    # Panel ink opposite the glyph ink, so the existing themed buttons stay
    # legible over any hero art/theme polarity.
    ink = getattr(bar, "_ink", None) or QColor("#f7f8fa")
    if not isinstance(ink, QColor) or not ink.isValid():
        ink = QColor("#f7f8fa")
    lum = (ink.red() * 299 + ink.green() * 587 + ink.blue() * 114) / 1000
    scrim = "rgba(0, 0, 0, 0.45)" if lum > 128 else "rgba(255, 255, 255, 0.55)"
    # Compare against the bar's *actual* stylesheet, never a cached scrim:
    # a theme rebuild rewrites the sheet (and adaptation can flip it), and a
    # stale cache would skip restoring the panel. No decorative border.
    desired = f"#{OVERLAY_BAR_NAME} {{ background-color: {scrim}; border-radius: 8px; }}"
    if bar.styleSheet() != desired:
        bar._gd_overlay_scrim = scrim
        bar.setStyleSheet(desired)
    position_titlebar_overlay(dialog)


class DialogTitleBar(_BaseDialogTitleBar):
    """Game Details title bar: the shared bar, plus overlay re-application
    after every theme/accent rebuild (the base hooks rewrite its sheet)."""

    def update_style(self) -> None:
        super().update_style()
        apply_titlebar_overlay(self.parent_dialog)

    def update_accent_color(self, color) -> None:
        super().update_accent_color(color)
        apply_titlebar_overlay(self.parent_dialog)


def build_stylesheet(background: str, accent: str) -> str:
    """The stylesheet for a Game Details window painted on `background`."""
    from utils.paths import Paths
    fg_hex = get_best_foreground_color(accent)
    is_light = fg_hex.lower() in ("#000000", "#121214", "#1e1e24")
    chk_icon = str(Paths.icon("check_dark.svg" if is_light else "check_white.svg"))
    tokens = get_raised_surface_tokens(background)
    ink = tokens["ink"]
    overlay = surface_overlay_rgb(background)
    return f"""
        QDialog {{
            background-color: {background};
            color: {ink};
            border: 1px solid rgba({overlay}, 0.15);
        }}
        QFrame {{
            border: none;
            background: transparent;
        }}
        QLabel {{
            color: {ink};
            border: none;
            background: transparent;
            font-size: 9.5pt;
        }}
        QPushButton {{
            background-color: rgba({overlay}, 0.08);
            color: {ink};
            border: 1px solid rgba({overlay}, 0.12);
            border-radius: 8px;
            padding: 6px 12px;
            font-size: 9.5pt;
        }}
        QPushButton:hover {{
            background-color: rgba({overlay}, 0.16);
            color: {accent};
            border-color: rgba({overlay}, 0.22);
        }}
        QPushButton:pressed {{
            background-color: rgba({overlay}, 0.22);
            color: {accent};
        }}
        QPushButton:focus {{
            border: 1px solid {accent};
        }}
        QPushButton:disabled {{
            background-color: rgba({overlay}, 0.02);
            color: rgba({overlay}, 0.098);
            border: 1px solid rgba({overlay}, 0.06);
        }}
        QLineEdit {{
            background-color: rgba(0, 0, 0, 0.196);
            color: {ink};
            border: 1px solid rgba({overlay}, 0.059);
            border-radius: 8px;
            padding: 4px 8px;
            font-size: 9.5pt;
        }}
        QLineEdit:focus {{ border-color: {accent}; }}
        QLineEdit:disabled {{
            color: rgba({overlay}, 0.118);
            border-color: rgba(255, 255, 255, 8);
        }}
        QCheckBox {{
            color: {ink};
            font-size: 9.5pt;
            spacing: 6px;
        }}
        QCheckBox::indicator {{
            width: 16px; height: 16px;
            border: 1.5px solid rgba({overlay}, 0.2);
            border-radius: 4px;
            background: transparent;
        }}
        QCheckBox::indicator:unchecked:hover {{
            border-color: {accent};
            background: transparent;
        }}
        QCheckBox::indicator:checked {{
            background-color: {accent};
            border: 1.5px solid {accent};
            image: url("{chk_icon}");
        }}
        QCheckBox::indicator:checked:hover {{
            background-color: {accent};
            border: 1.5px solid {accent};
            image: url("{chk_icon}");
        }}
        QPushButton#gameTabButton {{
            background: transparent;
            border: none;
            border-radius: 0px;
        }}
        QFrame#gameDetailsAside {{
            background-color: rgba({overlay}, 0.06);
            border: 1px solid rgba({overlay}, 0.12);
            border-radius: 16px;
        }}
        QLabel#infoSectionTitle {{
            color: {ink};
            font-size: 13pt;
            font-weight: 700;
            background: transparent;
            border: none;
        }}
        QLabel#asideMetaKey {{
            color: rgba({overlay}, 0.6);
            font-size: 9.5pt;
            background: transparent;
            border: none;
        }}
        QScrollArea {{ border: none; background: transparent; }}
        QScrollBar:vertical {{
            border: none;
            background: rgba(0, 0, 0, 0.059);
            width: 4px;
            margin: 0px;
            border-radius: 2px;
        }}
        QScrollBar::handle:vertical {{
            background: rgba({overlay}, 0.137);
            min-height: 20px;
            border-radius: 2px;
        }}
        QScrollBar::handle:vertical:hover {{
            background: rgba({overlay}, 0.255);
        }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
    """
