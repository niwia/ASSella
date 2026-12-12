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

from PyQt6.QtWidgets import QWidget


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
