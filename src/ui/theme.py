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


_CHRISTMAS_ACCENTS = ("#e53935", "#d32f2f", "#ff334b", "#e63946")


def is_christmas_theme(settings=None, accent_color: Optional[QColor] = None) -> bool:
    """Return True when the active preset or accent color corresponds to the Christmas theme."""
    try:
        if settings is None:
            from utils.settings import get_settings
            settings = get_settings()
        preset = settings.value("material_preset", "ocean", type=str) if settings else "ocean"
        if preset == "christmas":
            return True
        if accent_color is not None:
            return accent_color.name().lower() in _CHRISTMAS_ACCENTS
        accent = settings.value("accent_color", "", type=str) if settings else ""
        return str(accent).lower() in _CHRISTMAS_ACCENTS
    except Exception:
        return False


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
    is_christmas = is_christmas_theme(settings, accent_color)

    # Warm Christmas palette polish: snow-white body text, evergreen borders, champagne gold focus
    text_color = "#f1f5f9" if is_christmas else accent_color.name()
    focus_border = "#f4c97a" if is_christmas else accent_color.name()
    group_title_color = "#f4c97a" if is_christmas else accent_color.name()
    if is_christmas:
        outline = "#273a32"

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
            color: {text_color};
            border: 1.5px solid {outline};
            border-radius: 8px;
            padding: 5px 10px;
        }}

        QLineEdit:hover {{
            border: 1.5px solid rgba({accent_r}, {accent_g}, {accent_b}, 150);
        }}

        QLineEdit:focus {{
            border: 1.5px solid {focus_border};
            background-color: {surface};
        }}

        {checkbox_css}

        QDialog {{
            background-color: {surface};
            color: {text_color};
        }}

        QListWidget, QTreeWidget {{
            background-color: {surface_variant};
            color: {text_color};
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
            color: {text_color};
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
            color: {text_color};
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
            color: {group_title_color};
        }}

        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 16px;
            padding: 0px 8px;
            color: {group_title_color};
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


class TitlebarSnowState:
    """1D snow-heightfield + falling clump state (retains organic bumps without flattening)."""

    def __init__(self, bin_count: int = 56):
        import math
        self.bin_count = bin_count
        # Uneven natural base crust (1.2..3.6px) + persistent organic bump profile
        self._bump_profile = [
            0.55 * math.sin(i * 0.73) + 0.35 * math.sin(i * 1.61) + 0.20 * math.cos(i * 2.9)
            for i in range(bin_count)
        ]
        self.bins = [2.0 + max(0.0, self._bump_profile[i] * 1.2) for i in range(bin_count)]
        # Falling clumps: [x_norm, y_px, vx_px, vy_px, radius, alpha]
        self.clumps: list[list[float]] = []

    def accumulate_at(self, x_norm: float, amount: float = 0.30) -> None:
        idx = max(0, min(self.bin_count - 1, int(x_norm * self.bin_count)))
        self.bins[idx] = min(9.5, self.bins[idx] + amount)
        # Mild local neighbor blend ONLY on impact (keeps natural mounds intact)
        if idx > 0:
            self.bins[idx - 1] = min(9.5, self.bins[idx - 1] + amount * 0.35)
        if idx < self.bin_count - 1:
            self.bins[idx + 1] = min(9.5, self.bins[idx + 1] + amount * 0.35)

        if self.bins[idx] >= 8.2 and len(self.clumps) < 18:
            self._shed_from_bin(idx, drop_amount=2.2, vx=0.0)

    def shake(self, dx: float, dy: float) -> None:
        import random
        speed = abs(dx) + abs(dy)
        if speed < 6.0:
            return
        for _ in range(min(4, int(speed // 12) + 1)):
            if len(self.clumps) >= 24:
                break
            idx = random.randrange(self.bin_count)
            if self.bins[idx] > 2.8:
                self._shed_from_bin(
                    idx,
                    drop_amount=min(2.0, self.bins[idx] - 1.5),
                    vx=max(-45.0, min(45.0, -dx * 1.5)),
                )

    def _shed_from_bin(self, idx: int, drop_amount: float, vx: float) -> None:
        import random
        self.bins[idx] = max(1.4, self.bins[idx] - drop_amount)
        x_norm = (idx + 0.5) / self.bin_count
        self.clumps.append([
            x_norm,
            self.bins[idx] + 1.0,
            vx + random.uniform(-8.0, 8.0),
            random.uniform(12.0, 24.0),
            random.uniform(1.2, 2.3),
            210.0,
        ])

    def step(self, dt: float, width: float, height: float) -> None:
        if self.clumps and width > 0:
            alive = []
            for c in self.clumps:
                c[0] += (c[2] * dt) / width
                c[1] += c[3] * dt
                c[3] += 40.0 * dt
                c[5] -= 185.0 * dt
                if c[1] < height + 2.0 and c[5] > 8.0 and 0.0 <= c[0] <= 1.0:
                    alive.append(c)
            self.clumps = alive


def draw_christmas_titlebar(
    painter,
    w: int,
    h: int,
    occupied_ranges: Optional[list] = None,
    state: Optional[TitlebarSnowState] = None,
) -> None:
    """Render soft, uneven, slightly flaky/watery snow along the top edge."""
    import math
    from PyQt6.QtGui import (
        QPainterPath, QColor, QPainter, QLinearGradient, QRadialGradient, QBrush
    )
    from PyQt6.QtCore import Qt, QPointF

    if w <= 0 or h <= 0:
        return

    merged: list[tuple[float, float]] = []
    if occupied_ranges:
        cleaned = sorted(
            (max(0.0, float(a)), min(float(w), float(b)))
            for a, b in occupied_ranges
            if b > a
        )
        for a, b in cleaned:
            if merged and a <= merged[-1][1] + 6.0:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))

    def _gap_factor(x_pos: float) -> float:
        if not merged:
            return 1.0
        ramp = 26.0
        factor = 1.0
        for a, b in merged:
            if a <= x_pos <= b:
                return 0.0
            dist = (a - x_pos) if x_pos < a else (x_pos - b)
            if dist < ramp:
                t = dist / ramp
                s = t * t * (3.0 - 2.0 * t)
                if s < factor:
                    factor = s
        return factor

    def _sample_depth(x_pos: float) -> float:
        ripple = (
            1.15 * math.sin(x_pos * 0.065)
            + 0.70 * math.sin(x_pos * 0.145 + 1.1)
            + 0.40 * math.cos(x_pos * 0.29)
        )
        if state is None:
            return max(1.2, 3.6 + ripple)
        pos = (x_pos / max(1.0, float(w))) * (state.bin_count - 1)
        i0 = max(0, min(state.bin_count - 1, int(pos)))
        i1 = min(state.bin_count - 1, i0 + 1)
        frac = pos - i0
        base = state.bins[i0] * (1.0 - frac) + state.bins[i1] * frac
        return max(1.2, base + ripple)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)

    max_y = max(6.0, min(12.0, float(h) * 0.36))
    steps = 64
    contour: list[tuple[float, float, float]] = []

    for i in range(steps + 1):
        cx = (i / steps) * float(w)
        g = _gap_factor(cx)
        d = _sample_depth(cx)
        # Subtle frost over icons, soft uneven drift in open gaps
        y = min(max_y, 0.9 + (d * 0.14) + d * 0.86 * g)
        contour.append((cx, y, g))

    def _path_from_pts(pts: list[tuple[float, float]]) -> QPainterPath:
        p = QPainterPath()
        p.moveTo(0.0, 0.0)
        p.lineTo(pts[0][0], pts[0][1])
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            p.quadTo(x0, y0, (x0 + x1) * 0.5, (y0 + y1) * 0.5)
        p.lineTo(pts[-1][0], pts[-1][1])
        p.lineTo(float(w), 0.0)
        p.closeSubpath()
        return p

    # 1. Translucent watery/frosty halo layer slightly below the snow
    melt_pts = [(cx, min(float(h - 3), y + 1.8 * g)) for cx, y, g in contour]
    melt_grad = QLinearGradient(0.0, 0.0, 0.0, max_y + 2.5)
    melt_grad.setColorAt(0.0, QColor(200, 232, 255, 75))
    melt_grad.setColorAt(0.65, QColor(180, 220, 250, 50))
    melt_grad.setColorAt(1.0, QColor(180, 220, 250, 0))
    painter.setBrush(melt_grad)
    painter.drawPath(_path_from_pts(melt_pts))

    # 2. Main snow body: crisp white at top, slightly translucent frosty-watery at edge
    main_pts = [(cx, y) for cx, y, _ in contour]
    snow_grad = QLinearGradient(0.0, 0.0, 0.0, max_y)
    snow_grad.setColorAt(0.0, QColor(255, 255, 255, 238))
    snow_grad.setColorAt(0.55, QColor(242, 250, 255, 205))
    snow_grad.setColorAt(1.0, QColor(215, 236, 255, 130))
    painter.setBrush(snow_grad)
    painter.drawPath(_path_from_pts(main_pts))

    # 3. Flaky / powdery edge breakup: soft radial puffs & subtle watery glints along contour
    for idx, (cx, y, g) in enumerate(contour):
        if g < 0.25:
            continue
        puff_r = 2.0 + ((idx * 17) % 10) * 0.24
        offset_y = ((idx * 13) % 5) * 0.35 - 0.5
        py = y + offset_y
        alpha = int((85 + ((idx * 29) % 75)) * g)
        puff = QRadialGradient(cx, py, puff_r)
        puff.setColorAt(0.0, QColor(248, 252, 255, alpha))
        puff.setColorAt(0.55, QColor(225, 242, 255, int(alpha * 0.5)))
        puff.setColorAt(1.0, QColor(225, 242, 255, 0))
        painter.setBrush(QBrush(puff))
        painter.drawEllipse(QPointF(cx, py), puff_r, puff_r * 0.85)

        if g > 0.7 and y > 6.2 and (idx % 7 == 0):
            drop_y = min(float(h - 2), y + 2.4)
            painter.setBrush(QColor(215, 238, 255, int(95 * g)))
            painter.drawEllipse(QPointF(cx, drop_y), 1.3, 1.8)

    # 4. Falling sloughed snow clumps
    if state and state.clumps:
        for x_norm, cy, _vx, _vy, rad, alpha in state.clumps:
            cx = x_norm * float(w)
            painter.setBrush(QColor(240, 248, 255, int(max(0, min(255, alpha)))))
            painter.drawEllipse(QPointF(cx, cy), rad, rad)

    painter.restore()


def paint_christmas_pill_toggle(
    painter,
    w: int,
    h: int,
    checked: bool,
    circle_pos: float,
    knob_diameter: float,
) -> None:
    """Paint a festive pill toggle (frosted midnight OFF, holly-red + subtle candy sheen ON)."""
    from PyQt6.QtCore import QRectF, Qt
    from PyQt6.QtGui import QColor, QLinearGradient, QPainterPath, QPen

    radius = h / 2.0
    track_rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
    track_path = QPainterPath()
    track_path.addRoundedRect(track_rect, radius, radius)

    painter.save()
    painter.setClipPath(track_path)
    if checked:
        grad = QLinearGradient(0, 0, w, h)
        grad.setColorAt(0.0, QColor("#e63946"))
        grad.setColorAt(1.0, QColor("#b81d2c"))
        painter.fillRect(track_rect, grad)

        painter.save()
        painter.translate(w / 2.0, h / 2.0)
        painter.rotate(-35.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 38))
        for sx in range(-w, w, 10):
            painter.drawRect(sx, -h, 4, h * 2)
        painter.restore()
    else:
        painter.fillRect(track_rect, QColor("#18202c"))
    painter.restore()

    rim_col = QColor(255, 214, 138, 125) if checked else QColor(207, 230, 255, 65)
    painter.setPen(QPen(rim_col, 1.1))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(track_rect, radius, radius)

    knob_y = (h - knob_diameter) / 2.0
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 55))
    painter.drawEllipse(QRectF(circle_pos, knob_y + 1.0, knob_diameter, knob_diameter))

    painter.setBrush(QColor("#ffffff"))
    painter.drawEllipse(QRectF(circle_pos, knob_y, knob_diameter, knob_diameter))
