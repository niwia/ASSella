import logging

from PyQt6.QtCore import Qt, QSize
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import (
    QWidget,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QSizePolicy,
)

logger = logging.getLogger(__name__)

_TYPE_PILL_COLORS = {
    "DLC": ("#E1BEE7", "rgba(156, 39, 176, 0.28)", "rgba(225, 190, 231, 0.45)"),
    "Demo": ("#A5D6A7", "rgba(76, 175, 80, 0.22)", "rgba(165, 214, 167, 0.40)"),
    "Soundtrack": ("#FFE082", "rgba(255, 193, 7, 0.18)", "rgba(255, 224, 130, 0.38)"),
    "Tool": ("#90CAF9", "rgba(30, 136, 229, 0.20)", "rgba(144, 202, 249, 0.40)"),
    "Mod": ("#F48FB1", "rgba(216, 27, 96, 0.22)", "rgba(244, 143, 177, 0.42)"),
}


def _make_type_pill(label: str, *, font_size: str = "9px") -> QLabel:
    color, bg, border = _TYPE_PILL_COLORS.get(
        label, ("#FFFFFF", "rgba(255,255,255,0.10)", "rgba(255,255,255,0.25)")
    )
    lbl = QLabel(label)
    lbl.setStyleSheet(
        f"font-size: {font_size}; font-weight: bold; color: {color}; "
        f"background-color: {bg}; border: 1px solid {border}; "
        f"border-radius: 4px; padding: 1px 6px;"
    )
    lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    return lbl


# (label, meta keys, oslist token for get_os_icon, base tint before canvas contrast)
_OS_PLATFORMS = (
    ("Linux", ("linux",), "linux", "#A5D6A7"),
    ("Windows", ("windows", "win"), "windows", "#90CAF9"),
    ("macOS", ("mac", "macos", "osx"), "macos", "#ECEFF1"),
)


def _platform_labels(meta) -> list:
    """(label, oslist_token, base_tint) for platforms present in meta (never guessed)."""
    platforms = (meta or {}).get("platforms") if isinstance(meta, dict) else None
    if not platforms:
        return []
    if isinstance(platforms, dict):
        names = {str(k).strip().lower() for k, v in platforms.items() if v}
    elif isinstance(platforms, (list, tuple, set)):
        names = {str(p).strip().lower() for p in platforms if p}
    elif isinstance(platforms, str):
        names = {p.strip().lower() for p in platforms.replace(",", " ").split() if p.strip()}
    else:
        return []
    return [
        (label, token, tint)
        for label, keys, token, tint in _OS_PLATFORMS
        if any(k in names for k in keys)
    ]


def _canvas_color(widget) -> QColor:
    """Background the OS logos sit on: nearest ancestor/setting, else palette."""
    node = widget
    while node is not None:
        bg = getattr(node, "background_color", None)
        if bg:
            color = QColor(str(bg))
            if color.isValid():
                return color
        node = node.parentWidget() if hasattr(node, "parentWidget") else None
    try:
        from utils.settings import get_settings

        settings = get_settings()
        value = settings.value("background_color", "#111318") if settings else None
        color = QColor(str(value or "#111318"))
        if color.isValid():
            return color
    except Exception as e:
        logger.debug(f"[SearchWidget] Could not read canvas color from settings: {e}")
    try:
        from PyQt6.QtGui import QPalette

        return widget.palette().color(QPalette.ColorRole.Window)
    except Exception as e:
        logger.debug(f"[SearchWidget] Could not read canvas palette color: {e}")
        return QColor("#111318")


def _make_os_logo(owner, label: str, oslist_token: str, base_tint: str):
    """14x14 tinted OS logo QLabel (HiDPI-sized), or None when no logo exists."""
    try:
        from ui.theme import _readable_on
        from utils.depot_tag_helpers import get_os_icon

        tint = _readable_on(QColor(base_tint), _canvas_color(owner), 3.0)
        icon = get_os_icon(oslist_token, tint_color=tint)
        if icon is None:
            return None
        dpr = max(1.0, float(owner.devicePixelRatioF())) if owner is not None else 1.0
        pixmap = icon.pixmap(int(round(14 * dpr)), int(round(14 * dpr)))
        if pixmap.isNull():
            return None
        pixmap.setDevicePixelRatio(dpr)
        lbl = QLabel()
        lbl.setPixmap(pixmap)
        lbl.setFixedSize(14, 14)
        lbl.setToolTip(label)
        lbl.setAccessibleName(label)
        lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return lbl
    except Exception as e:
        logger.debug(f"[SearchWidgets] OS logo for {label} unavailable: {e}")
        return None


def _content_type_label(name: str, meta):
    from utils.search_ranking import classify_content_type

    return classify_content_type(meta or {}, name)


def _add_badges(row, widget_owner, name: str, meta, *, font_size: str = "9px") -> int:
    """Add type pill / OS logos to ``row``; return count added."""
    meta = meta if isinstance(meta, dict) else {}
    count = 0

    type_lbl = getattr(widget_owner, "type_lbl", None)
    label = _content_type_label(name, meta)
    if label:
        pill = _make_type_pill(label, font_size=font_size)
        # Reuse the pre-created hidden label slot when present.
        if type_lbl is not None:
            type_lbl.setText(label)
            color, bg, border = _TYPE_PILL_COLORS.get(
                label, ("#FFFFFF", "rgba(255,255,255,0.10)", "rgba(255,255,255,0.25)")
            )
            type_lbl.setStyleSheet(
                f"font-size: {font_size}; font-weight: bold; color: {color}; "
                f"background-color: {bg}; border: 1px solid {border}; "
                f"border-radius: 4px; padding: 1px 6px;"
            )
            type_lbl.show()
            row.addWidget(type_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            row.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
            widget_owner.type_lbl = pill
            widget_owner.content_type_lbl = pill
        count += 1

    widget_owner.platform_chips = {}
    widget_owner.controller_lbl = None
    for plat, token, tint in _platform_labels(meta):
        logo = _make_os_logo(widget_owner, plat, token, tint)
        if logo is None:
            continue
        if plat == "Linux":
            pill = QWidget()
            pill.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            pill.setStyleSheet(
                "background-color: rgba(76,175,80,0.22); "
                "border: 1px solid rgba(165,214,167,0.45); border-radius: 4px;"
            )
            pill_layout = QHBoxLayout(pill)
            pill_layout.setContentsMargins(2, 1, 2, 1)
            pill_layout.setSpacing(0)
            pill_layout.addWidget(logo)
            row.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            row.addWidget(logo, 0, Qt.AlignmentFlag.AlignVCenter)
        widget_owner.platform_chips[plat] = logo
        count += 1
    widget_owner.platform_lbls = widget_owner.platform_chips
    return count


class SearchItemWidget(QWidget):
    """Custom widget for displaying polished search results — styled like the game library cards."""
    def __init__(self, name: str, app_id: str, in_library: bool, is_cached: bool = False, parent=None, compact: bool = False, meta=None):
        super().__init__(parent)
        self.name = name
        self.app_id = app_id
        self.in_library = in_library
        self.is_cached = is_cached
        self.compact = compact
        self.meta = dict(meta) if isinstance(meta, dict) else {}

        layout = QHBoxLayout(self)
        if compact:
            layout.setContentsMargins(0, 1, 10, 1)
            layout.setSpacing(10)
        else:
            layout.setContentsMargins(0, 1, 16, 1)
            layout.setSpacing(16)

        # --- Image (same proportions as library cards) ---
        self.img_lbl = QLabel()
        if compact:
            self.img_lbl.setFixedSize(92, 44)
            self.img_lbl.setStyleSheet(
                "border-top-left-radius: 6px;"
                "border-bottom-left-radius: 6px;"
                "border-top-right-radius: 0px;"
                "border-bottom-right-radius: 0px;"
                "background-color: rgba(255,255,255,0.04);"
                "color: rgba(255,255,255,0.5);"
                "font-size: 13px; font-weight: bold;"
            )
        else:
            self.img_lbl.setFixedSize(200, 94)
            self.img_lbl.setStyleSheet(
                "border-top-left-radius: 10px;"
                "border-bottom-left-radius: 10px;"
                "border-top-right-radius: 0px;"
                "border-bottom-right-radius: 0px;"
                "background-color: rgba(255,255,255,0.04);"
                "color: rgba(255,255,255,0.5);"
                "font-size: 20px; font-weight: bold;"
            )
        self.img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_lbl.setText(name[:2].upper())
        self.img_lbl.setScaledContents(True)
        layout.addWidget(self.img_lbl)

        # --- Info column ---
        info_col = QVBoxLayout()
        if compact:
            info_col.setContentsMargins(0, 2, 0, 2)
            info_col.setSpacing(2)
        else:
            info_col.setContentsMargins(0, 10, 0, 10)
            info_col.setSpacing(5)

        # Top row: game name + minimal ProtonDB badge
        name_row = QHBoxLayout()
        name_row.setSpacing(compact and 4 or 8)
        name_row.setContentsMargins(0, 0, 0, 0)

        self.name_lbl = QLabel(name)
        name_color = "#77DD77" if in_library else "#FFFFFF"
        font_size = "12px" if compact else "14px"
        self.name_lbl.setStyleSheet(f"font-size: {font_size}; font-weight: bold; color: {name_color};")
        self.name_lbl.setWordWrap(False)
        if compact:
            # Let the title shrink/elide instead of pushing badges off-row.
            self.name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        name_row.addWidget(self.name_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.proton_badge = QLabel()
        self.proton_badge.hide()
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        name_row.addWidget(self.proton_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.type_lbl = QLabel()
        self.type_lbl.hide()
        self.content_type_lbl = self.type_lbl
        self.platform_chips = {}
        self.controller_lbl = None
        self.badges_widget = None
        if compact:
            # Top-bar rows are height-fixed: tiny inline pill only, no extra row.
            _add_badges(name_row, self, name, self.meta, font_size="8px")

        name_row.addStretch()
        info_col.addLayout(name_row)

        if not compact:
            # Dedicated badge slot: content-type pill + OS logos.
            badges_widget = QWidget()
            badges_row = QHBoxLayout(badges_widget)
            badges_row.setContentsMargins(0, 0, 0, 0)
            badges_row.setSpacing(6)
            badge_count = _add_badges(badges_row, self, name, self.meta)
            badges_row.addStretch()
            badges_widget.setVisible(badge_count > 0)
            self.badges_widget = badges_widget
            info_col.addWidget(badges_widget)

        info_col.addStretch(1)

        # Bottom: AppID + Denuvo status row
        self.meta_row = QHBoxLayout()
        self.meta_row.setSpacing(compact and 4 or 6)
        self.meta_row.setContentsMargins(0, 0, 0, 0)

        meta_font_size = "10px" if compact else "11px"
        self.appid_lbl = QLabel(f"App ID: {app_id}")
        self.appid_lbl.setStyleSheet(f"font-size: {meta_font_size}; color: rgba(255,255,255,0.50);")
        self.meta_row.addWidget(self.appid_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.denuvo_lbl = QLabel()
        self.denuvo_lbl.hide()
        self.denuvo_lbl.setStyleSheet(f"font-size: {meta_font_size}; font-weight: bold;")
        self.meta_row.addWidget(self.denuvo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if in_library:
            self.in_lib_lbl = QLabel("•  In Library")
            self.in_lib_lbl.setStyleSheet(f"font-size: {meta_font_size}; color: #81C784; font-weight: bold;")
            self.meta_row.addWidget(self.in_lib_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if is_cached:
            self.cached_lbl = QLabel("•  Cached")
            self.cached_lbl.setStyleSheet(f"font-size: {meta_font_size}; color: #4FC3F7; font-weight: bold;")
            self.meta_row.addWidget(self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.meta_row.addStretch()
        info_col.addLayout(self.meta_row)

        layout.addLayout(info_col, 1)

        # Populate ratings/badges immediately (in-memory, instant for cached games)
        self.update_ratings()

    def set_cached(self, cached: bool = True):
        self.is_cached = cached
        if not hasattr(self, "cached_lbl"):
            self.cached_lbl = QLabel("•  Cached")
            self.cached_lbl.setStyleSheet("font-size: 11px; color: #4FC3F7; font-weight: bold;")
            self.meta_row.insertWidget(self.meta_row.count() - 1, self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self.cached_lbl.setVisible(cached)

    def update_ratings(self) -> None:
        """Update Denuvo and ProtonDB badges dynamically."""
        # The list layout uses slightly larger badges than the tile/compact
        # layouts, so the sizes are passed in rather than hard-coded here.
        _apply_ratings_to_widget(self, denuvo_font_size="11px", badge_padding="1px 6px")

    def set_proton_fetching(self) -> None:
        """Display 'FETCHING...' badge while resolving rating in parallel."""
        _set_proton_fetching_on_widget(self, badge_padding="1px 6px")

    def set_image(self, pixmap: QPixmap) -> None:
        _set_image_on_widget(self, pixmap)


def _set_image_on_widget(widget: QWidget, pixmap: QPixmap) -> None:
    """Attach a cover pixmap to a widget's image label, if it still exists."""
    try:
        from PyQt6 import sip
        if sip.isdeleted(widget):
            return
        if pixmap and not pixmap.isNull():
            widget.img_lbl.setPixmap(pixmap)
    except Exception as e:
        logger.debug(f"[SearchWidgets] Could not apply image to {getattr(widget, 'app_id', '?')}: {e}")


def _apply_ratings_to_widget(
    widget: QWidget,
    denuvo_font_size: str = "10px",
    badge_padding: str = "1px 5px",
) -> None:
    """Helper to dynamically populate Denuvo and ProtonDB badges across search widget styles."""
    try:
        from PyQt6 import sip
        if sip.isdeleted(widget):
            return
    except Exception as e:
        logger.debug(f"[SearchWidgets] Could not probe widget liveness: {e}")

    try:
        from core.ratings import get_denuvo_status, get_protondb_tier

        # Denuvo status
        denuvo_status = get_denuvo_status(widget.app_id)
        _denuvo_text_map = {
            "cracked":    ("•  Denuvo Cracked",    "#81C784"),
            "hypervisor": ("•  Denuvo Hypervisor", "#FFA726"),
            "uncracked":  ("•  Denuvo Uncracked",  "#E57373"),
        }
        if denuvo_status and denuvo_status in _denuvo_text_map:
            text, color = _denuvo_text_map[denuvo_status]
            widget.denuvo_lbl.setText(text)
            widget.denuvo_lbl.setStyleSheet(f"font-size: {denuvo_font_size}; font-weight: bold; color: {color};")
            widget.denuvo_lbl.show()
        else:
            widget.denuvo_lbl.hide()

        # ProtonDB badge
        from core.ratings import _load_protondb_cache, is_protondb_fetching
        proton_cache = _load_protondb_cache()
        c_entry = proton_cache.get(str(widget.app_id))
        proton_tier = c_entry.get("tier") if isinstance(c_entry, dict) else None
        _tier_map = {
            "platinum": ("PLATINUM", "#CFD8DC", "rgba(207, 216, 220, 0.18)", "rgba(236, 239, 241, 0.35)"),
            "gold":     ("GOLD",     "#FFE082", "rgba(255, 193, 7, 0.15)",   "rgba(255, 224, 130, 0.30)"),
            "silver":   ("SILVER",   "#CFD8DC", "rgba(144, 164, 174, 0.15)", "rgba(207, 216, 220, 0.30)"),
            "bronze":   ("BRONZE",   "#FFAB91", "rgba(255, 112, 67, 0.15)",  "rgba(255, 171, 145, 0.30)"),
            "borked":   ("BORKED",   "#EF9A9A", "rgba(239, 83, 80, 0.18)",   "rgba(239, 154, 154, 0.35)"),
            "native":   ("NATIVE",   "#A5D6A7", "rgba(76, 175, 80, 0.15)",   "rgba(165, 214, 167, 0.30)"),
        }
        if proton_tier and proton_tier in _tier_map:
            widget._is_fetching_proton = False
            text, color, bg, border = _tier_map[proton_tier]
            widget.proton_badge.setText(text)
            widget.proton_badge.setStyleSheet(
                f"color: {color}; background-color: {bg}; border: 1px solid {border}; "
                f"border-radius: 4px; padding: {badge_padding}; font-size: 9px; font-weight: bold; letter-spacing: 0.5px;"
            )
            widget.proton_badge.show()
        elif getattr(widget, "_is_fetching_proton", False) or is_protondb_fetching(str(widget.app_id)):
            _set_proton_fetching_on_widget(widget, badge_padding=badge_padding)
        else:
            widget._is_fetching_proton = False
            widget.proton_badge.hide()
    except Exception as e:
        logger.debug(f"[SearchWidgets] Rating lookup failed for {getattr(widget, 'app_id', '?')}: {e}")


def _set_proton_fetching_on_widget(widget: QWidget, badge_padding: str = "1px 5px") -> None:
    try:
        from PyQt6 import sip
        if sip.isdeleted(widget):
            return
    except Exception as e:
        logger.debug(f"[SearchWidgets] Could not probe widget liveness: {e}")
    widget._is_fetching_proton = True
    widget.proton_badge.setText("FETCHING...")
    widget.proton_badge.setStyleSheet(
        "color: #B0BEC5; background-color: rgba(255, 255, 255, 0.08); "
        "border: 1px solid rgba(255, 255, 255, 0.20); "
        f"border-radius: 4px; padding: {badge_padding}; font-size: 9px; font-weight: bold; letter-spacing: 0.5px;"
    )
    widget.proton_badge.show()


class SearchTileWidget(QWidget):
    """Tile widget for 3x3 grid view of search results, dynamically expanding with window size."""

    def __init__(self, name: str, app_id: str, in_library: bool, is_cached: bool = False, parent=None, meta=None):
        super().__init__(parent)
        self.name = name
        self.app_id = app_id
        self.in_library = in_library
        self.is_cached = is_cached
        self.meta = dict(meta) if isinstance(meta, dict) else {}

        self.setStyleSheet(
            """
            SearchTileWidget {
                background-color: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 8px;
            }
            SearchTileWidget:hover {
                background-color: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.18);
            }
            """
        )

        card_layout = QVBoxLayout(self)
        card_layout.setContentsMargins(0, 0, 0, 8)
        card_layout.setSpacing(6)

        # 1. Header Image on Top
        self.img_lbl = QLabel()
        self.img_lbl.setFixedHeight(110)
        self.img_lbl.setStyleSheet(
            "border-top-left-radius: 8px;"
            "border-top-right-radius: 8px;"
            "border-bottom-left-radius: 0px;"
            "border-bottom-right-radius: 0px;"
            "background-color: rgba(255, 255, 255, 0.06);"
            "color: rgba(255, 255, 255, 0.5);"
            "font-size: 20px; font-weight: bold;"
        )
        self.img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_lbl.setText(name[:2].upper())
        self.img_lbl.setScaledContents(True)
        card_layout.addWidget(self.img_lbl)

        # 2. Text Content Container
        content_layout = QVBoxLayout()
        content_layout.setContentsMargins(10, 0, 10, 0)
        content_layout.setSpacing(4)

        # Title
        self.name_lbl = QLabel(name)
        name_color = "#77DD77" if in_library else "#FFFFFF"
        self.name_lbl.setStyleSheet(f"font-size: 12px; font-weight: bold; color: {name_color};")
        self.name_lbl.setWordWrap(False)
        content_layout.addWidget(self.name_lbl)

        # Dedicated badge slot: content-type pill + OS logos.
        self.type_lbl = QLabel()
        self.type_lbl.hide()
        self.content_type_lbl = self.type_lbl
        self.platform_chips = {}
        self.controller_lbl = None
        badges_widget = QWidget()
        badges_row = QHBoxLayout(badges_widget)
        badges_row.setContentsMargins(0, 0, 0, 0)
        badges_row.setSpacing(4)
        badge_count = _add_badges(badges_row, self, name, self.meta)
        badges_row.addStretch()
        badges_widget.setVisible(badge_count > 0)
        self.badges_widget = badges_widget
        content_layout.addWidget(badges_widget)

        # App ID & Status Badges
        self.meta_row = QHBoxLayout()
        self.meta_row.setContentsMargins(0, 0, 0, 0)
        self.meta_row.setSpacing(6)

        self.appid_lbl = QLabel(f"App ID: {app_id}")
        self.appid_lbl.setStyleSheet("font-size: 10px; color: rgba(255, 255, 255, 0.50);")
        self.meta_row.addWidget(self.appid_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.proton_badge = QLabel()
        self.proton_badge.hide()
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.meta_row.addWidget(self.proton_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.denuvo_lbl = QLabel()
        self.denuvo_lbl.hide()
        self.denuvo_lbl.setStyleSheet("font-size: 10px; font-weight: bold;")
        self.meta_row.addWidget(self.denuvo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if in_library:
            self.in_lib_lbl = QLabel("• In Lib")
            self.in_lib_lbl.setStyleSheet("font-size: 10px; color: #81C784; font-weight: bold;")
            self.meta_row.addWidget(self.in_lib_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if is_cached:
            self.cached_lbl = QLabel("• Cached")
            self.cached_lbl.setStyleSheet("font-size: 10px; color: #4FC3F7; font-weight: bold;")
            self.meta_row.addWidget(self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.meta_row.addStretch()
        content_layout.addLayout(self.meta_row)

        card_layout.addLayout(content_layout)
        self.update_ratings()

    def set_image(self, pixmap: QPixmap) -> None:
        _set_image_on_widget(self, pixmap)

    def set_cached(self, cached: bool = True):
        self.is_cached = cached
        if not hasattr(self, "cached_lbl"):
            self.cached_lbl = QLabel("• Cached")
            self.cached_lbl.setStyleSheet("font-size: 10px; color: #4FC3F7; font-weight: bold;")
            self.meta_row.insertWidget(self.meta_row.count() - 1, self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self.cached_lbl.setVisible(cached)

    def update_ratings(self) -> None:
        _apply_ratings_to_widget(self)

    def set_proton_fetching(self) -> None:
        _set_proton_fetching_on_widget(self)

    def sizeHint(self) -> QSize:
        return QSize(236, 175)


class SearchCompactWidget(QWidget):
    """Compact text-only row for listing games without images."""

    def __init__(self, name: str, app_id: str, in_library: bool, is_cached: bool = False, parent=None, meta=None):
        super().__init__(parent)
        self.name = name
        self.app_id = app_id
        self.in_library = in_library
        self.is_cached = is_cached
        self.meta = dict(meta) if isinstance(meta, dict) else {}

        self.setStyleSheet(
            """
            SearchCompactWidget {
                background-color: rgba(255, 255, 255, 0.03);
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 6px;
            }
            SearchCompactWidget:hover {
                background-color: rgba(255, 255, 255, 0.07);
                border: 1px solid rgba(255, 255, 255, 0.14);
            }
            """
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(10)

        # Game title
        self.name_lbl = QLabel(name)
        name_color = "#77DD77" if in_library else "#FFFFFF"
        self.name_lbl.setStyleSheet(f"font-size: 12px; font-weight: bold; color: {name_color};")
        self.name_lbl.setWordWrap(False)
        layout.addWidget(self.name_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        # Tiny inline content-type tag + OS logos (no text chips).
        self.type_lbl = QLabel()
        self.type_lbl.hide()
        self.content_type_lbl = self.type_lbl
        self.platform_chips = {}
        self.controller_lbl = None
        _add_badges(layout, self, name, self.meta, font_size="8px")

        # App ID
        self.appid_lbl = QLabel(f"App ID: {app_id}")
        self.appid_lbl.setStyleSheet("font-size: 10px; color: rgba(255, 255, 255, 0.50); font-family: monospace;")
        layout.addWidget(self.appid_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        # ProtonDB badge
        self.proton_badge = QLabel()
        self.proton_badge.hide()
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.proton_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # Denuvo label
        self.denuvo_lbl = QLabel()
        self.denuvo_lbl.hide()
        self.denuvo_lbl.setStyleSheet("font-size: 10px; font-weight: bold;")
        layout.addWidget(self.denuvo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if in_library:
            self.in_lib_lbl = QLabel("• In Library")
            self.in_lib_lbl.setStyleSheet("font-size: 10px; color: #81C784; font-weight: bold;")
            layout.addWidget(self.in_lib_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if is_cached:
            self.cached_lbl = QLabel("• Cached")
            self.cached_lbl.setStyleSheet("font-size: 10px; color: #4FC3F7; font-weight: bold;")
            layout.addWidget(self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.update_ratings()

    def set_image(self, pixmap: QPixmap) -> None:
        """Text mode does not display images."""
        pass

    def set_cached(self, cached: bool = True):
        self.is_cached = cached
        if not hasattr(self, "cached_lbl"):
            self.cached_lbl = QLabel("• Cached")
            self.cached_lbl.setStyleSheet("font-size: 10px; color: #4FC3F7; font-weight: bold;")
            self.layout().addWidget(self.cached_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self.cached_lbl.setVisible(cached)

    def update_ratings(self) -> None:
        _apply_ratings_to_widget(self)

    def set_proton_fetching(self) -> None:
        _set_proton_fetching_on_widget(self)

    def sizeHint(self) -> QSize:
        return QSize(0, 36)
