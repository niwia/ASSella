"""
Theme Manager.

Handles application theming, palette application, and font loading.
"""

import logging
import os
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

from PyQt6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PyQt6.QtWidgets import QApplication

from utils.paths import Paths

logger = logging.getLogger(__name__)
_fonts_registered: bool = False
_last_applied_stylesheet: str = ""


def normal_palette_colors(
    background_color: QColor, accent_color: QColor
) -> Dict[QPalette.ColorRole, QColor]:
    """Define colors for the normal palette state."""
    return {
        QPalette.ColorRole.Window: background_color,
        QPalette.ColorRole.WindowText: accent_color,
        QPalette.ColorRole.Base: background_color.darker(120),
        QPalette.ColorRole.AlternateBase: background_color,
        QPalette.ColorRole.ToolTipBase: accent_color,
        QPalette.ColorRole.ToolTipText: background_color,
        QPalette.ColorRole.Text: accent_color,
        QPalette.ColorRole.Button: background_color,
        QPalette.ColorRole.ButtonText: accent_color,
        QPalette.ColorRole.BrightText: accent_color.lighter(120),
        QPalette.ColorRole.Link: accent_color.lighter(120),
        QPalette.ColorRole.Highlight: accent_color,
        QPalette.ColorRole.HighlightedText: background_color,
        QPalette.ColorRole.PlaceholderText: accent_color.darker(120),
    }


def disabled_palette_colors(
    disabled_bg: QColor, disabled_text: QColor, background_color: QColor
) -> Dict[QPalette.ColorRole, QColor]:
    """Define colors for the disabled palette state."""
    return {
        QPalette.ColorRole.Button: disabled_bg,
        QPalette.ColorRole.ButtonText: disabled_text,
        QPalette.ColorRole.Text: disabled_text,
        QPalette.ColorRole.WindowText: disabled_text,
        QPalette.ColorRole.Base: background_color.darker(140),
    }


def apply_palette(
    app: QApplication,
    accent: str,
    background: str,
    font_name: str = "",
    font: Optional[QFont] = None,
) -> None:
    """Apply the Fusion style and custom color palette to the application."""
    app.setStyle("Fusion")
    dark_palette = QPalette()

    background_color = QColor(background)
    accent_color = QColor(accent)

    disabled_bg = background_color.darker(200)
    disabled_text = QColor(100, 100, 100)

    # Apply normal colors
    for role, color in normal_palette_colors(background_color, accent_color).items():
        dark_palette.setColor(role, color)

    # Apply disabled colors
    for role, color in disabled_palette_colors(
        disabled_bg, disabled_text, background_color
    ).items():
        dark_palette.setColor(QPalette.ColorGroup.Disabled, role, color)

    app.setPalette(dark_palette)
    _apply_stylesheet(app, background_color, accent_color, disabled_bg, disabled_text, font_name, font)


def _apply_stylesheet(
    app: QApplication,
    bg_color: QColor,
    accent_color: QColor,
    disabled_bg: QColor,
    disabled_text: QColor,
    font_name: str = "",
    font: Optional[QFont] = None,
) -> None:
    """Generate and apply the CSS stylesheet."""
    def mix_colors(c1: QColor, c2: QColor, weight: float) -> QColor:
        r = min(255, max(0, int(c1.red() * (1 - weight) + c2.red() * weight)))
        g = min(255, max(0, int(c1.green() * (1 - weight) + c2.green() * weight)))
        b = min(255, max(0, int(c1.blue() * (1 - weight) + c2.blue() * weight)))
        return QColor(r, g, b)

    accent_light = accent_color.lighter(120).name()
    accent_r = accent_color.red()
    accent_g = accent_color.green()
    accent_b = accent_color.blue()

    is_dark = bg_color.lightness() < 128

    # Dynamic Surface (Base Background)
    surface = bg_color.name()

    # Dynamic Surface Variant (Elevated Cards/Panels) - Lighter in dark mode, darker in light mode
    bg_elevated = bg_color.lighter(112) if is_dark else bg_color.darker(108)
    surface_variant_color = mix_colors(bg_elevated, accent_color, 0.06)
    surface_variant = surface_variant_color.name()

    # Tonal Container color (For buttons, inputs background)
    container_bg_color = mix_colors(bg_color, accent_color, 0.08)
    container_bg = container_bg_color.name()

    # Hover surface variant tint (15% accent color blend)
    hover_bg_color = mix_colors(bg_elevated, accent_color, 0.14)
    hover_bg = hover_bg_color.name()

    # Active selection variant tint (25% accent color blend)
    selected_bg_color = mix_colors(bg_elevated, accent_color, 0.25)
    selected_bg = selected_bg_color.name()

    # Subtle outlines
    outline_color = mix_colors(bg_color.lighter(140) if is_dark else bg_color.darker(130), accent_color, 0.2)
    outline = outline_color.name()

    from utils.settings import get_settings
    settings = get_settings()
    font_size_queue = settings.value("font-size-queue", 10, type=int)
    font_size_headers = settings.value("font-size-headers", 11, type=int)

    font_css_rules = []
    if font_name:
        font_css_rules.append(f"font-family: '{font_name}', 'Open Sans', 'Google Sans', sans-serif;")
    if font and font.pointSize() > 0:
        font_css_rules.append(f"font-size: {font.pointSize()}pt;")
    if font and font.bold():
        font_css_rules.append("font-weight: bold;")
    if font and font.italic():
        font_css_rules.append("font-style: italic;")

    font_css = "\n            ".join(font_css_rules)

    preset = settings.value("material_preset", "ocean", type=str) if settings else "ocean"
    from utils.paths import Paths
    unlit_svg = str(Paths.resource("halloween/pumpkin_unlit.svg"))
    lit_svg = str(Paths.resource("halloween/pumpkin_lit.svg"))
    is_halloween = (preset == "halloween" or accent_color.name().lower() in ("#ffb77d", "#ff7518"))

    christmas_unlit_svg = str(Paths.resource("christmas/candy_square_unlit.svg"))
    christmas_lit_svg = str(Paths.resource("christmas/candy_square_lit.svg"))
    christmas_radio_unlit = str(Paths.resource("christmas/candy_circle_unlit.svg"))
    christmas_radio_lit = str(Paths.resource("christmas/candy_circle_lit.svg"))
    is_christmas = (preset == "christmas" or accent_color.name().lower() in ("#e53935", "#d32f2f", "#ff334b"))

    custom_unlit = settings.value("theme_checkbox_unlit", "", type=str) if settings else ""
    custom_lit = settings.value("theme_checkbox_lit", "", type=str) if settings else ""

    unlit_icon_path = ""
    lit_icon_path = ""
    use_themed_checkbox = False

    if custom_unlit and custom_lit and os.path.exists(custom_unlit) and os.path.exists(custom_lit):
        unlit_icon_path = custom_unlit
        lit_icon_path = custom_lit
        use_themed_checkbox = True
    elif is_halloween and os.path.exists(unlit_svg) and os.path.exists(lit_svg):
        unlit_icon_path = unlit_svg
        lit_icon_path = lit_svg
        use_themed_checkbox = True
    elif is_christmas and os.path.exists(christmas_unlit_svg) and os.path.exists(christmas_lit_svg):
        unlit_icon_path = christmas_unlit_svg
        lit_icon_path = christmas_lit_svg
        use_themed_checkbox = True

    radio_rules = ""
    if is_christmas and os.path.exists(christmas_radio_unlit) and os.path.exists(christmas_radio_lit):
        radio_rules = f"""
        QRadioButton::indicator {{
            width: 18px;
            height: 18px;
            background: transparent;
            border: none;
            image: url("{christmas_radio_unlit}");
        }}

        QRadioButton::indicator:checked {{
            background: transparent;
            border: none;
            image: url("{christmas_radio_lit}");
        }}
        """

    if use_themed_checkbox:
        checkbox_css = f"""
        QCheckBox {{
            background-color: transparent;
            color: {accent_color.name()};
            padding: 4px;
            spacing: 8px;
            font-weight: bold;
        }}

        QCheckBox::indicator, QTableWidget::indicator, QTableView::indicator, QTreeView::indicator, QListView::indicator, QListWidget::indicator {{
            width: 18px;
            height: 18px;
            background: transparent;
            border: none;
            image: url("{unlit_icon_path}");
        }}

        QCheckBox::indicator:checked, QTableWidget::indicator:checked, QTableView::indicator:checked, QTreeView::indicator:checked, QListView::indicator:checked, QListWidget::indicator:checked {{
            background: transparent;
            border: none;
            image: url("{lit_icon_path}");
        }}

        QCheckBox::indicator:hover, QTableWidget::indicator:hover, QTableView::indicator:hover, QTreeView::indicator:hover, QListView::indicator:hover, QListWidget::indicator:hover {{
            border: none;
            background: transparent;
        }}
        """ + radio_rules
        list_indicator_css = ""
    else:
        from utils.color_utils import get_best_foreground_color
        fg_hex = get_best_foreground_color(accent_color.name())
        is_light_accent = (fg_hex.lower() in ("#000000", "#121214", "#1e1e24"))

        check_icon_path = str(Paths.icon("check_dark.svg" if is_light_accent else "check_white.svg"))
        dash_icon_path = str(Paths.icon("dash_dark.svg" if is_light_accent else "dash_white.svg"))
        radio_dot_icon_path = str(Paths.icon("radio_dot_dark.svg" if is_light_accent else "radio_dot_white.svg"))

        checkbox_css = f"""
        QCheckBox {{
            background-color: transparent;
            color: {accent_color.name()};
            padding: 4px;
            spacing: 8px;
            font-weight: bold;
        }}

        QCheckBox::indicator {{
            width: 16px;
            height: 16px;
            background: transparent;
            border: 1.5px solid {outline};
            border-radius: 4px;
        }}

        QCheckBox::indicator:unchecked:hover {{
            border: 1.5px solid {accent_light};
            background: transparent;
        }}

        QCheckBox::indicator:checked, QCheckBox::indicator:checked:selected {{
            background-color: {accent_color.name()};
            border: 1.5px solid {accent_color.name()};
            image: url("{check_icon_path}");
        }}

        QCheckBox::indicator:checked:hover {{
            background-color: {accent_light};
            border: 1.5px solid {accent_light};
            image: url("{check_icon_path}");
        }}

        QCheckBox::indicator:indeterminate {{
            background-color: {accent_color.name()};
            border: 1.5px solid {accent_color.name()};
            image: url("{dash_icon_path}");
        }}

        QCheckBox::indicator:indeterminate:hover {{
            background-color: {accent_light};
            border: 1.5px solid {accent_light};
            image: url("{dash_icon_path}");
        }}

        QRadioButton {{
            background-color: transparent;
            color: {accent_color.name()};
            padding: 4px;
            spacing: 8px;
            font-weight: bold;
        }}

        QRadioButton::indicator {{
            width: 16px;
            height: 16px;
            background: transparent;
            border: 1.5px solid {outline};
            border-radius: 9px;
        }}

        QRadioButton::indicator:unchecked:hover {{
            border: 1.5px solid {accent_light};
            background: transparent;
        }}

        QRadioButton::indicator:checked {{
            background-color: {accent_color.name()};
            border: 1.5px solid {accent_color.name()};
            image: url("{radio_dot_icon_path}");
        }}

        QRadioButton::indicator:checked:hover {{
            background-color: {accent_light};
            border: 1.5px solid {accent_light};
            image: url("{radio_dot_icon_path}");
        }}
        """
        list_indicator_css = f"""
        QListWidget::indicator, QTableWidget::indicator, QTableView::indicator, QTreeView::indicator {{
            width: 16px;
            height: 16px;
            background: transparent;
            border: 1.5px solid {outline};
            border-radius: 4px;
        }}

        QListWidget::indicator:unchecked, QTableWidget::indicator:unchecked, QTableView::indicator:unchecked, QTreeView::indicator:unchecked {{
            background-color: transparent;
        }}

        QListWidget::indicator:unchecked:hover, QTableWidget::indicator:unchecked:hover, QTableView::indicator:unchecked:hover, QTreeView::indicator:unchecked:hover {{
            border: 1.5px solid {accent_light};
            background-color: transparent;
        }}

        QListWidget::indicator:checked, QTableWidget::indicator:checked, QTableView::indicator:checked, QTreeView::indicator:checked,
        QListWidget::indicator:checked:selected, QTableWidget::indicator:checked:selected, QTableView::indicator:checked:selected, QTreeView::indicator:checked:selected {{
            background-color: {accent_color.name()};
            border: 1.5px solid {accent_color.name()};
            image: url("{check_icon_path}");
        }}

        QListWidget::indicator:checked:hover, QTableWidget::indicator:checked:hover, QTableView::indicator:checked:hover, QTreeView::indicator:checked:hover {{
            background-color: {accent_light};
            border: 1.5px solid {accent_light};
            image: url("{check_icon_path}");
        }}

        QListWidget::indicator:indeterminate, QTableWidget::indicator:indeterminate, QTableView::indicator:indeterminate, QTreeView::indicator:indeterminate {{
            background-color: {accent_color.name()};
            border: 1.5px solid {accent_color.name()};
            image: url("{dash_icon_path}");
        }}

        QListWidget::indicator:indeterminate:hover, QTableWidget::indicator:indeterminate:hover, QTableView::indicator:indeterminate:hover, QTreeView::indicator:indeterminate:hover {{
            background-color: {accent_light};
            border: 1.5px solid {accent_light};
            image: url("{dash_icon_path}");
        }}
        """

    style_sheet = f"""
        * {{
            {font_css}
        }}

        QGroupBox, QGroupBox::title, .header_label {{
            font-size: {font_size_headers}pt;
        }}

        QLineEdit {{
            background-color: {container_bg};
            color: {accent_color.name()};
            border: 1.5px solid {outline};
            border-radius: 8px;
            padding: 5px 10px;
        }}

        QLineEdit:hover {{
            border: 1.5px solid rgba({accent_r}, {accent_g}, {accent_b}, 150);
        }}

        QLineEdit:focus {{
            border: 1.5px solid {accent_color.name()};
            background-color: {surface};
        }}

        {checkbox_css}

        QDialog {{
            background-color: {surface};
            color: {accent_color.name()};
        }}

        QListWidget, QTreeWidget {{
            background-color: {surface_variant};
            color: {accent_color.name()};
            border-radius: 12px;
            outline: 0;
            border: none;
            padding: 4px;
            font-size: {font_size_queue}pt;
            selection-background-color: transparent;
            selection-color: {accent_light};
        }}

        QTableView, QTableWidget {{
            background-color: {surface_variant};
            color: {accent_color.name()};
            border-radius: 8px;
            outline: 0;
            border: none;
            padding: 0px;
            font-size: {font_size_queue}pt;
            selection-background-color: transparent;
            selection-color: {accent_light};
        }}

        QListWidget::item, QTreeWidget::item {{
            background-color: transparent;
            color: {accent_color.name()};
            border-radius: 6px;
            padding: 8px 12px;
            margin: 2px 0px;
            font-size: {font_size_queue}pt;
            border: none;
        }}

        QTableView::item, QTableWidget::item {{
            background-color: transparent;
            color: {accent_color.name()};
            padding: 6px 10px;
            margin: 0px;
            font-size: {font_size_queue}pt;
            border: none;
        }}

        QTableView::item:disabled, QTableWidget::item:disabled {{
            color: rgba(255, 255, 255, 0.38);
            background-color: transparent;
        }}

        QListWidget::item:hover, QTreeWidget::item:hover {{
            background-color: {hover_bg};
            color: {accent_light};
            border: none;
        }}

        QTableView::item:hover, QTableWidget::item:hover {{
            background-color: {hover_bg};
            color: {accent_light};
            border: none;
        }}

        QListWidget::item:selected, QTreeWidget::item:selected, QTableView::item:selected, QTableWidget::item:selected {{
            background-color: rgba({accent_r}, {accent_g}, {accent_b}, 0.16);
            color: {accent_light};
            border: none;
            font-weight: bold;
        }}

        QListWidget::item:checked, QTreeWidget::item:checked, QTableView::item:checked, QTableWidget::item:checked {{
            background-color: {hover_bg};
            color: {accent_color.name()};
            font-weight: bold;
            border: none;
        }}

        {list_indicator_css}

        QPushButton {{
            background-color: {container_bg};
            color: {accent_color.name()};
            padding: 4px 14px;
            border: 1.5px solid {outline};
            border-radius: 12px;
            font-weight: bold;
        }}

        QPushButton:hover {{
            background-color: {hover_bg};
            color: {accent_light};
            border: 1.5px solid {accent_color.name()};
        }}

        QPushButton:pressed {{
            background-color: {selected_bg};
        }}

        QPushButton:disabled {{
            background-color: {disabled_bg.name()};
            color: {disabled_text.name()};
            border: 1.5px solid {disabled_text.name()};
            border-radius: 12px;
            font-weight: normal;
        }}

        QPushButton:disabled:hover {{
            background-color: {disabled_bg.name()};
            color: {disabled_text.name()};
        }}

        QLabel {{
            color: {accent_color.name()};
        }}

        QGroupBox {{
            background-color: {surface_variant};
            border: 1.5px solid {outline};
            border-radius: 16px;
            margin-top: 16px;
            padding-top: 20px;
            padding-left: 12px;
            padding-right: 12px;
            padding-bottom: 12px;
            font-weight: bold;
            color: {accent_color.name()};
        }}

        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 16px;
            padding: 0px 8px;
        }}

        QToolTip {{
            background-color: #1e2029;
            color: #FFFFFF;
            padding: 6px 10px;
            border: 1px solid rgba(255, 255, 255, 0.2);
            border-radius: 4px;
            font-size: 8.5pt;
        }}

        QScrollBar:vertical {{
            border: none;
            background: transparent;
            width: 8px;
            margin: 0px;
        }}

        QScrollBar::handle:vertical {{
            background: rgba({accent_r}, {accent_g}, {accent_b}, 50);
            min-height: 20px;
            border-radius: 4px;
        }}

        QScrollBar::handle:vertical:hover {{
            background: rgba({accent_r}, {accent_g}, {accent_b}, 100);
        }}

        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
    """
    global _last_applied_stylesheet
    stylesheet_changed = style_sheet != _last_applied_stylesheet
    if stylesheet_changed:
        app.setStyleSheet(style_sheet)
        _last_applied_stylesheet = style_sheet
    active_font = font or app.font()
    for widget in app.topLevelWidgets():
        font_attr = getattr(widget, "font", None)
        current_font = font_attr() if callable(font_attr) else font_attr
        if current_font != active_font:
            widget.setFont(active_font)
        if stylesheet_changed:
            widget.update()


def _resolve_font_path(font_resource: Union[str, Path]) -> Path:
    """Resolve the provided font resource to a concrete Path object."""
    try:
        if isinstance(font_resource, str):
            candidate = Path(font_resource)
            if candidate.is_absolute() and candidate.exists():
                return candidate
            return Paths.resource(font_resource)

        if isinstance(font_resource, Path):
            return font_resource

        return Paths.resource(str(font_resource))
    except TypeError:
        # Fallback for unexpected types
        return Paths.resource(str(font_resource))


def _load_and_set_font(
    app: QApplication, font_path: Path, current_font: Optional[QFont]
) -> Tuple[bool, str]:
    """Load a font file from disk and set it to the application."""
    logger.debug(f"Attempting to load font from: {font_path}")

    if not font_path.exists():
        logger.warning(f"Font file not found at: {font_path}")
        return False, str(font_path)

    font_id = QFontDatabase.addApplicationFont(str(font_path))
    if font_id == -1:
        logger.warning(f"QFontDatabase failed to load font: {font_path}")
        return False, str(font_path)

    families = QFontDatabase.applicationFontFamilies(font_id)
    if not families:
        logger.warning(f"No font families returned for: {font_path}")
        return False, str(font_path)

    font_name = families[0]

    if current_font:
        # Update existing font object with new family
        current_font.setFamily(font_name)
        new_font = current_font
    else:
        # Create new default font
        new_font = QFont(font_name, 10)

    app.setFont(new_font)
    return True, font_name


def register_application_fonts() -> None:
    """Auto-register bundled & local fonts into QFontDatabase (once per process)."""
    global _fonts_registered
    if _fonts_registered:
        return

    from utils.helpers import get_base_path
    base_fonts = get_base_path() / "fonts"
    candidate_paths = [
        Paths.resource("fonts"),
        base_fonts / "Opensans" / "static",
        base_fonts / "Opensans",
        base_fonts / "Google_Sans" / "static",
        base_fonts / "Google_Sans",
        Paths.resource("sonic"),
    ]

    for p in candidate_paths:
        if p.exists() and p.is_dir():
            for ext in ("*.ttf", "*.otf"):
                for font_file in p.glob(ext):
                    # Never register old Accela typewriter font
                    if "trixie" not in font_file.name.lower():
                        QFontDatabase.addApplicationFont(str(font_file))
        elif p.exists() and p.is_file():
            if "trixie" not in p.name.lower():
                QFontDatabase.addApplicationFont(str(p))

    _fonts_registered = True


def apply_font(
    app: QApplication,
    font: Optional[QFont],
    font_file: Optional[Union[str, Path]],
) -> Tuple[bool, Union[str, Path]]:
    """
    Applies the font to the application.

    Prioritizes Open Sans (or Google Sans) from local ASSella fonts directory
    if user hasn't specified a custom font override.
    """
    register_application_fonts()

    # Case 1: Specific font file provided
    if font_file:
        path = _resolve_font_path(font_file)
        return _load_and_set_font(app, path, font)

    # Filter out legacy Trixie typewriter font if passed from old configs
    if font and font.family() and font.family().lower() in ("trixiecyrg-plain", "trixiecyrg-plain regular", "trixie"):
        target_size = font.pointSize() if font.pointSize() > 0 else 10
        font = QFont("Open Sans", target_size)

    # Case 2: Custom user-selected font family provided
    if font and font.family():
        font_family = font.family()
        logger.debug(f"Using requested user font: {font_family}")
        if app.font() != font:
            app.setFont(font)
        return True, font_family

    target_size = font.pointSize() if (font and font.pointSize() > 0) else 10
    is_bold = font.bold() if font else False
    is_italic = font.italic() if font else False

    # Case 3: ASSella Preferred Default Font — Open Sans
    families = QFontDatabase.families()
    if "Open Sans" in families:
        logger.info(f"Using ASSella preferred default font: Open Sans ({target_size}pt)")
        new_font = QFont("Open Sans", target_size)
        new_font.setBold(is_bold)
        new_font.setItalic(is_italic)
        app.setFont(new_font)
        return True, "Open Sans"

    if "Google Sans" in families:
        logger.info(f"Using ASSella preferred default font: Google Sans ({target_size}pt)")
        new_font = QFont("Google Sans", target_size)
        new_font.setBold(is_bold)
        new_font.setItalic(is_italic)
        app.setFont(new_font)
        return True, "Google Sans"

    if "Roboto" in families:
        logger.debug("Roboto font found in system database, using as fallback")
        new_font = QFont("Roboto", target_size)
        new_font.setBold(is_bold)
        new_font.setItalic(is_italic)
        app.setFont(new_font)
        return True, "Roboto"

    # Case 4: Fallback to bundled Open Sans font file or system font
    fallback_res = Paths.resource("fonts/OpenSans-Regular.ttf")
    if fallback_res.exists():
        return _load_and_set_font(app, fallback_res, font)

    logger.debug("Falling back to system default application font")
    system_font = font if font else QFont()
    app.setFont(system_font)
    return True, system_font.family() or "sans-serif"


def update_appearance(
    app: QApplication,
    accent: str = "#c36200",
    background: str = "#1f1f1f",
    font: Optional[QFont] = None,
    font_file: Optional[Union[str, Path]] = None,
) -> Tuple[bool, Union[str, Path]]:
    """
    Apply a dynamic palette and custom font to the application.

    Args:
        app: The QApplication instance.
        accent: Hex string for accent color.
        background: Hex string for background color.
        font: Optional QFont object for settings.
        font_file: Relative resource path to load custom font.
    """
    font_ok, font_info = apply_font(app, font, font_file)
    apply_palette(app, accent, background, font_name=str(font_info) if font_ok else "", font=font)
    try:
        for w in app.allWidgets():
            if w.__class__.__name__ in ("DialogTitleBar", "BottomTitleBar") and hasattr(w, "update_style"):
                w.update_style()
    except Exception:
        pass
    return font_ok, font_info


def draw_christmas_titlebar(
    painter,
    w: int,
    h: int,
    occupied_ranges: Optional[list] = None,
) -> None:
    """Render soft, rounded snow along the top edge that drips only in empty gaps."""
    import math
    from PyQt6.QtGui import QPainterPath, QColor, QPen, QPainter, QLinearGradient
    from PyQt6.QtCore import Qt

    if w <= 0 or h <= 0:
        return

    # Merge & clamp occupied X-ranges so snow stays thin over icons/text
    merged: list[tuple[float, float]] = []
    if occupied_ranges:
        cleaned = sorted(
            (max(0.0, float(a)), min(float(w), float(b)))
            for a, b in occupied_ranges
            if b > a
        )
        for a, b in cleaned:
            if merged and a <= merged[-1][1] + 4.0:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))

    def _gap_factor(x_pos: float) -> float:
        """0.0 inside occupied zones, smoothly ramping to 1.0 in open gaps."""
        if not merged:
            return 1.0
        ramp = 18.0
        factor = 1.0
        for a, b in merged:
            if a <= x_pos <= b:
                return 0.0
            dist = (a - x_pos) if x_pos < a else (x_pos - b)
            if dist < ramp:
                t = dist / ramp
                # Smoothstep
                s = t * t * (3.0 - 2.0 * t)
                if s < factor:
                    factor = s
        return factor

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    snow = QPainterPath()
    snow.moveTo(0.0, 0.0)
    snow.lineTo(0.0, 2.2)

    # Soft, varied pillowy snowdrifts (span_width, drift_depth)
    drift_patterns = (
        (22.0, 5.5), (18.0, 10.0), (26.0, 4.5), (16.0, 12.5),
        (28.0, 6.0), (20.0, 9.5), (30.0, 5.0), (17.0, 11.5),
        (24.0, 6.5), (21.0, 13.0), (27.0, 4.8), (19.0, 8.8),
    )

    max_drip_y = max(4.0, float(h - 6))
    x = 0.0
    idx = 0
    num_patterns = len(drift_patterns)
    drip_tips: list[tuple[float, float, float]] = []

    while x < w:
        span_w, drip_len = drift_patterns[idx % num_patterns]
        idx += 1
        nx = min(float(w), x + span_w)
        actual_span = nx - x
        mid_x = x + actual_span * 0.50

        g_start = _gap_factor(x)
        g_mid = _gap_factor(mid_x)
        g_end = _gap_factor(nx)

        # Thin, gentle crust (1.6-2.8px) over icons/text; deep soft drifts in open gaps
        base_start = 1.8 + 0.5 * math.sin(x * 0.09) + g_start * 1.4
        base_end = 1.8 + 0.5 * math.sin(nx * 0.09) + g_end * 1.4
        crust_ripple = 2.4 + 0.6 * ((idx % 2) * 0.5)
        tip_y = min(max_drip_y, crust_ripple + g_mid * drip_len)

        # Wide, pillowy cubic curves (soft rounded lobes instead of sharp teeth)
        snow.cubicTo(
            x + actual_span * 0.22, base_start + (tip_y - base_start) * 0.45,
            mid_x - actual_span * 0.22, tip_y,
            mid_x, tip_y,
        )
        snow.cubicTo(
            mid_x + actual_span * 0.22, tip_y,
            nx - actual_span * 0.22, base_end + (tip_y - base_end) * 0.45,
            nx, base_end,
        )

        if g_mid > 0.72 and drip_len >= 10.0 and (idx % 3 == 0):
            drip_tips.append((mid_x, tip_y, g_mid))
        x = nx

    snow.lineTo(float(w), 0.0)
    snow.closeSubpath()

    # Soft cool frost shadow rim beneath the snow
    painter.setPen(QPen(QColor(170, 208, 242, 115), 2.0))
    painter.drawPath(snow)

    # Soft snow gradient: crisp white at top -> subtle cool ice-white at drift tips
    grad = QLinearGradient(0.0, 0.0, 0.0, max_drip_y)
    grad.setColorAt(0.0, QColor(255, 255, 255, 248))
    grad.setColorAt(0.55, QColor(248, 252, 255, 242))
    grad.setColorAt(1.0, QColor(226, 240, 255, 232))

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(grad)
    painter.drawPath(snow)

    # Subtle glisten line along the top window seam
    painter.setPen(QPen(QColor(255, 255, 255, 225), 1.0))
    painter.drawLine(0, 0, w, 0)

    # Tiny soft snow specks below deep open-gap drifts
    if drip_tips:
        painter.setPen(Qt.PenStyle.NoPen)
        for tx, ty, gm in drip_tips:
            dot_y = min(float(h - 2), ty + 2.8)
            if dot_y > ty + 1.2:
                painter.setBrush(QColor(240, 248, 255, int(170 * gm)))
                painter.drawEllipse(int(round(tx - 1.2)), int(round(dot_y - 1.2)), 3, 3)

    painter.restore()
