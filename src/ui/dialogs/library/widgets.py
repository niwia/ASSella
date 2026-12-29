import logging
import math
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QTimer, QSize, Qt
from PyQt6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.library.tab_bar import TAB_ACCELA, TAB_ATOM, TAB_STEAM
from utils.steam_acf import (
    ACF_INSTALL_DIR_KEY,
    TRACKED_INSTALL_KEY,
    untracked_install_badge_tooltip,
)

logger = logging.getLogger(__name__)

# Card-grid geometry shared by the widgets and the dialog's responsive
# QListWidget sizing: a card is a full-width art banner over a compact
# title/meta body, and the grid fits as many >= CARD_MIN_WIDTH columns
# as the viewport allows (2 at 800px dialog width, 3+ wider).
CARD_MIN_WIDTH = 272
CARD_GAP = 16
CARD_ART_HEIGHT = 96
CARD_HEIGHT = 162

_FALLBACK_PALETTE = (
    "#ffd97a", "#ff9ecb", "#9fc3ff", "#a7e8b0",
    "#ffb59e", "#d5b8ff", "#ffe29a", "#9be7d8",
)


def _fallback_initials(name) -> str:
    """Short colourful-art fallback text: digits for numeric titles ("100"),
    otherwise the first letters of the first two words ("AK")."""
    words = str(name or "").strip().split()
    if not words:
        return "?"
    if words[0] and words[0][0].isdigit():
        return words[0][:3].upper()
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return words[0][:2].upper()


def _fallback_color(seed) -> str:
    """Deterministic pastel for the initials banner (dark text sits on it)."""
    text = str(seed or "")
    return _FALLBACK_PALETTE[sum(text.encode("utf-8", "ignore")) % len(_FALLBACK_PALETTE)]


def game_is_steam_row(game_data, active_tab: str = "") -> bool:
    """Whether a library row is a Steam-catalogue row.

    An explicit row tag is authoritative: ``_library_source`` first, then
    the ``is_steam_tab`` flag. The dialog's active tab is only a fallback
    for legacy untagged rows, so managed ASSella/AT0-M rows in an
    all-source search that started from the Steam tab stay managed.
    """
    if not isinstance(game_data, dict):
        return False
    source = game_data.get("_library_source")
    if source in (TAB_ACCELA, TAB_ATOM, TAB_STEAM):
        return source == TAB_STEAM
    if "is_steam_tab" in game_data:
        return bool(game_data.get("is_steam_tab"))
    return active_tab == TAB_STEAM


def format_game_display_name(
    game_data: dict,
    branch_cache: Optional[dict] = None,
    dlc_cache: Optional[dict] = None,
) -> str:
    """Return the display name for a game, with branch suffix for non-public branches."""
    name = game_data.get("game_name", "Unknown")
    appid = str(game_data.get("appid", ""))
    parts = [name]
    if appid and appid not in ("0", "N/A", "unknown"):
        if dlc_cache is not None:
            is_dlc = bool(dlc_cache.get(appid))
        else:
            from utils.dlc_helpers import is_dlc_only_mode
            is_dlc = is_dlc_only_mode(appid)
        if is_dlc:
            parts.append("[DLC MODE]")
        is_vm = bool(
            game_data.get("is_atom")
            or game_data.get("is_vapor")
            or game_data.get("is_plugin_game")
            or game_data.get("update_status") in ("vapor", "at0m", "at0-m")
            or game_data.get("source") in ("Vapor", "at0-m", "AT0-M", "plugin_native")
        )
        if not is_vm:
            if branch_cache is not None:
                branch = branch_cache.get(appid, "public")
            else:
                from utils.settings import get_settings
                branch = get_settings().value(f"installed_branch/{appid}", "public", type=str)
            if branch and branch != "public":
                parts.append(f"({branch})")
    return " ".join(parts)


DLC_MODE_SUFFIX = " [DLC MODE]"


def _library_check_icon_path(accent_hex: str) -> str:
    from utils.color_utils import get_best_foreground_color
    from utils.paths import Paths
    fg = get_best_foreground_color(accent_hex)
    is_light = fg.lower() in ("#000000", "#121214", "#1e1e24")
    return str(Paths.icon("check_dark.svg" if is_light else "check_white.svg"))


def search_icon_pixmap(color: str, size: int = 16) -> QPixmap:
    """The shell's magnifier SVG painted in `color` on a transparent square."""
    from PyQt6.QtSvg import QSvgRenderer

    from ui.assets import SEARCH_SVG

    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(SEARCH_SVG.encode("utf-8")).render(painter)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), QColor(color))
    painter.end()
    return pixmap


_LIGHT_SURFACE_TEXT_COLORS = {
    "#FF8A80": "#C62828",
    "#FFB74D": "#E65100",
    "#FFB84D": "#E65100",
    "#FFA726": "#E65100",
    "#81C784": "#2E7D32",
    "#90A4AE": "#546E7A",
    "#B0BEC5": "#607D8B",
    "#CE93D8": "#8E24AA",
    "#64B5F6": "#1565C0",
    "#E57373": "#C62828",
    "#CFD8DC": "#607D8B",
    "#FFE082": "#B58900",
    "#FFAB91": "#D84315",
    "#EF9A9A": "#C62828",
    "#A5D6A7": "#2E7D32",
}


def _legible_accent_text(color, background_color) -> str:
    """Dark-theme status/badge hues washed out on light surfaces; swap in
    their dark variants there (dark surfaces keep the original colour)."""
    from utils.color_utils import is_light_color
    if is_light_color(str(background_color or "")):
        return _LIGHT_SURFACE_TEXT_COLORS.get(str(color).upper(), color)
    return color


def _surface_ink_tokens(background_color) -> dict:
    """Raised-surface ink tokens for tile/compact rows (dark-identical)."""
    from utils.color_utils import get_raised_surface_tokens

    return get_raised_surface_tokens(background_color or "#111318")


def split_dlc_mode(display_name: str) -> tuple:
    """Split the DLC-mode marker off a display name.

    The library shows the marker as its own accented chip, so it must not be
    part of the name the eliding label measures and truncates.
    """
    if display_name.endswith(DLC_MODE_SUFFIX):
        return display_name[: -len(DLC_MODE_SUFFIX)], True
    return display_name, False


def format_size(size_bytes: int) -> str:
    """Format byte size into human readable string.

    Single canonical implementation lives in ``utils.text_format``
    (KiB units, pinned by tests).
    """
    from utils.text_format import format_size as _canonical

    return _canonical(size_bytes)


class ElidedLabel(QLabel):
    def __init__(self, text="", parent=None, max_lines=2):
        super().__init__(text, parent)
        self._full_text = text
        self._max_lines = max(1, int(max_lines))
        self.setWordWrap(self._max_lines > 1)
        self.setToolTip(text)
        
    def setText(self, text):
        self._full_text = text
        self.setToolTip(text)
        self.update_elision()
        
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_elision()
        
    def sizeHint(self) -> QSize:
        sh = super().sizeHint()
        fm = QFontMetrics(self.font())
        line_height = fm.lineSpacing()
        # Report height of exactly 2 lines (or 1 if short / single-line cards)
        w = self.width() or 400
        if self._max_lines == 1 or fm.horizontalAdvance(self._full_text) <= w:
            sh.setHeight(line_height)
        else:
            sh.setHeight(line_height * 2)
        return sh

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def update_elision(self):
        text = self._full_text
        fm = QFontMetrics(self.font())
        if not text:
            super().setText("")
            self.setFixedHeight(fm.lineSpacing())
            return
            
        width = self.width()
        if width <= 10:
            super().setText(text)
            self.setFixedHeight(fm.lineSpacing())
            return

        if self._max_lines == 1:
            super().setText(
                text if fm.horizontalAdvance(text) <= width
                else fm.elidedText(text, Qt.TextElideMode.ElideRight, width)
            )
            self.setFixedHeight(fm.lineSpacing())
            return

        if fm.horizontalAdvance(text) <= width:
            super().setText(text)
            self.setFixedHeight(fm.lineSpacing())
            return
            
        # Simple line-breaking for up to 2 lines
        words = text.split(" ")
        lines = []
        current_line = []
        for word in words:
            test_line = " ".join(current_line + [word]) if current_line else word
            if fm.horizontalAdvance(test_line) <= width:
                current_line.append(word)
            else:
                if len(lines) == 0:
                    lines.append(" ".join(current_line))
                    current_line = [word]
                else:
                    # Second line, we need to elide the rest
                    remaining = " ".join(current_line + [word] + words[words.index(word)+1:])
                    elided = fm.elidedText(remaining, Qt.TextElideMode.ElideRight, width)
                    lines.append(elided)
                    current_line = []
                    break
        if current_line:
            if len(lines) < 2:
                lines.append(" ".join(current_line))
        elided_text = "\n".join(lines[:2])
        super().setText(elided_text)
        self.setFixedHeight(fm.lineSpacing() * len(lines[:2]))


class BlurredHeaderWidget(QWidget):
    """Custom widget containing a blurred background image and overlay."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.bg_label = QLabel(self)
        self.bg_label.setScaledContents(True)
        self.overlay = QWidget(self)
        self.overlay.setStyleSheet("background-color: rgba(0, 0, 0, 165);")
        
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.bg_label.setGeometry(0, 0, self.width(), self.height())
        self.overlay.setGeometry(0, 0, self.width(), self.height())


class GameItemWidget(QWidget):
    """
    Custom card widget for displaying a game in the library grid.
    Layout: [ Full-width art banner (checkbox overlay) ]
            [ Title + status pill ]
            [ Size \\u00b7 Manifest \\u00b7 Proton ]
            [ Metadata row carries any extra badges ]
    """

    def __init__(
        self,
        game_data: dict,
        size_str: str,
        accent_color: str,
        background_color: str,
        select_mode: bool = False,
        is_selected: bool = False,
        applist_2_0_enabled: bool = True,
        parent_dialog = None,
    ):
        super().__init__()
        self.game_data = game_data
        self.accent_color = accent_color
        self.background_color = background_color
        self._select_mode = select_mode
        self._is_selected = is_selected
        self.checkbox = None
        self.applist_2_0_enabled = applist_2_0_enabled
        self.parent_dialog = parent_dialog
        self.appid = str(game_data.get("appid", "") or "")
        self._init_ui(size_str)
        if game_data.get("atom_pending"):
            self._apply_pending()
        elif game_data.get("assella_pending"):
            self._apply_assella_pending()

    def _apply_assella_pending(self) -> None:
        """ASSella game that is registered in AdditionalApps but not downloaded."""
        lbl = getattr(self, "status_label", None)
        if lbl is not None:
            lbl.setText("Not downloaded")
            lbl.setVisible(True)
            lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            color = self.accent_color or "#a1c9fd"
            lbl.setStyleSheet(
                f"color: {color}; background-color: rgba(255,255,255,0.06); border: 1px solid {color};"
                " border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: bold;"
            )
            lbl.setToolTip("In SLSsteam AdditionalApps; no game files on disk yet.")
        ml = getattr(self, "manifest_label", None)
        if ml is not None:
            ml.setText("Not downloaded yet")
            ml.setStyleSheet(f"color: {_surface_ink_tokens(self.background_color)['ink_muted']}; font-size: 12px; font-style: italic;")
        for attr in ("pinned_build_label", "workshop_badge"):
            w = getattr(self, attr, None)
            if w is not None:
                w.setVisible(False)

    def _apply_pending(self) -> None:
        """AT0-M game that is registered but not downloaded: say so instead of a status."""
        from utils.atom_pending import pending_label

        text, color = pending_label(self.game_data)
        color = _legible_accent_text(color, self.background_color)
        lbl = getattr(self, "status_label", None)
        if lbl is not None:
            lbl.setText(text)
            lbl.setVisible(True)
            lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            lbl.setStyleSheet(
                f"color: {color}; background-color: rgba(255,255,255,0.06); border: 1px solid {color};"
                " border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: bold;"
            )
            issues = self.game_data.get("pending_issues") or []
            lbl.setToolTip("\n".join(issues) if issues else "Registered with SLSsteam; no game files yet.")
        ml = getattr(self, "manifest_label", None)
        if ml is not None:
            ml.setText("Not downloaded yet")
            ml.setStyleSheet(f"color: {_surface_ink_tokens(self.background_color)['ink_muted']}; font-size: 12px; font-style: italic;")
        for attr in ("pinned_build_label", "workshop_badge"):
            w = getattr(self, attr, None)
            if w is not None:
                w.setVisible(False)

    def _init_ui(self, size_str: str) -> None:
        """Card layout: full-width rounded art on top, title + compact
        status pill and a one-line metadata row below (size, manifest,
        Proton tier), then any extra badges. All badge labels stay
        parented to this widget."""
        self._size_str = size_str
        self._art_source = None
        self._art_applied_size = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        name = self.game_data.get("game_name", "Unknown")
        display_name = format_game_display_name(
            self.game_data,
            branch_cache=getattr(self.parent_dialog, "_branch_cache", None),
            dlc_cache=getattr(self.parent_dialog, "_dlc_only_cache", None),
        )
        name_only, dlc_mode = split_dlc_mode(display_name)
        self._dlc_mode_flag = dlc_mode
        self._is_steam_tab = game_is_steam_row(
            self.game_data,
            getattr(self.parent_dialog, "_active_tab", "") if self.parent_dialog else "",
        )

        # --- Full-width art banner (posters crop to fill, initials until then) ---
        self.image_label = QLabel(self)
        self.image_label.setFixedHeight(CARD_ART_HEIGHT)
        self.image_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setText(_fallback_initials(name))
        self.image_label.setToolTip(name)
        _seed = str(self.game_data.get("appid") or name)
        if _seed in ("", "0", "N/A", "unknown"):
            _seed = name
        self.image_label.setStyleSheet(
            f"QLabel {{ background-color: {_fallback_color(_seed)}; color: #1b1410;"
            " border-top-left-radius: 15px; border-top-right-radius: 15px;"
            " font-size: 34px; font-weight: 800; }"
        )
        layout.addWidget(self.image_label)

        # Select-mode checkbox overlays the art (transparent to mouse).
        self.checkbox = QCheckBox(self.image_label)
        self.checkbox.setChecked(self._is_selected)
        self.checkbox.move(10, 10)
        self.checkbox.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        chk_icon = _library_check_icon_path(self.accent_color)
        self.checkbox.setStyleSheet(
            f"""
            QCheckBox::indicator {{
                width: 20px;
                height: 20px;
                border: 2px solid rgba(255, 255, 255, 180);
                border-radius: 10px;
                background-color: rgba(0, 0, 0, 150);
            }}
            QCheckBox::indicator:checked {{
                background-color: {self.accent_color};
                border-color: {self.accent_color};
                image: url("{chk_icon}");
            }}
            """
        )
        self.checkbox.setVisible(self._select_mode)

        _toks = _surface_ink_tokens(self.background_color)

        body_layout = QVBoxLayout()
        body_layout.setContentsMargins(14, 8, 14, 8)
        body_layout.setSpacing(3)
        self._body_layout = body_layout

        # --- Title + compact status pill ---
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.name_label = ElidedLabel(name_only, self, max_lines=1)
        _nfont = self.name_label.font()
        _nfont.setPointSize(11)
        _nfont.setBold(True)
        self.name_label.setFont(_nfont)
        self.name_label.setStyleSheet(f"color: {_toks['ink']}; background: transparent;")
        self.name_label.setProperty("cardRole", "title")
        title_row.addWidget(self.name_label, 1)
        self.status_label = QLabel(self)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.status_label.setWordWrap(False)
        title_row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        body_layout.addLayout(title_row)

        # --- One-line metadata: size · manifest · Proton tier ---
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        self._meta_row = meta_row
        self.size_label = QLabel(str(size_str), self)
        self.size_label.setToolTip(f"Size: {size_str}")
        self.size_label.setStyleSheet(f"color: {_toks['ink_muted']}; font-size: 11px; background: transparent;")
        self.size_label.setProperty("cardRole", "size")
        meta_row.addWidget(self.size_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._meta_dot = QLabel("\u00b7", self)
        self._meta_dot.setStyleSheet(f"color: {_toks['ink_muted']}; font-size: 11px; background: transparent;")
        meta_row.addWidget(self._meta_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.manifest_label = ElidedLabel("", self, max_lines=1)
        self.manifest_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.manifest_label.setStyleSheet(f"color: {_toks['ink_muted']}; font-size: 11px; font-style: italic; background: transparent;")
        self.manifest_label.setProperty("cardRole", "manifest")
        meta_row.addWidget(self.manifest_label, 1)
        self.proton_badge = QLabel(self)
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.proton_badge.hide()
        meta_row.addWidget(self.proton_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        body_layout.addLayout(meta_row)

        # --- Extra badges (hidden ones collapse; parented to this widget) ---
        self.dlc_mode_badge = None
        self.denuvo_badge = QLabel(self)
        self.denuvo_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.denuvo_badge.hide()
        self.workshop_badge = QLabel(self)
        self.workshop_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.workshop_badge.hide()
        self.duplicate_badge = QLabel(self)
        self.duplicate_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.duplicate_badge.setText("Duplicate install")
        self.duplicate_badge.setStyleSheet(
            f"color: {_legible_accent_text('#FFB74D', self.background_color)}; background-color: rgba(255, 183, 77, 0.15);"
            " border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: bold;"
        )
        if not self._is_steam_tab and self.game_data.get(TRACKED_INSTALL_KEY) is False:
            self.duplicate_badge.setToolTip(
                untracked_install_badge_tooltip(
                    str(self.game_data.get("install_path") or ""),
                    self.game_data.get(ACF_INSTALL_DIR_KEY),
                )
            )
            self.duplicate_badge.show()
        else:
            self.duplicate_badge.hide()
        self.pinned_build_label = QLabel(self)
        self.pinned_build_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pinned_build_label.setVisible(False)
        self.pinned_label = self.pinned_build_label

        # Extra badges ride the metadata row (right-hand cluster); hidden
        # ones take no space, so the card stays compact either way.
        self._extras_row = meta_row
        meta_row.addWidget(self.denuvo_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_row.addWidget(self.workshop_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_row.addWidget(self.duplicate_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_row.addWidget(self.pinned_build_label, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(body_layout)

        if not self._is_steam_tab:
            self.update_manifest_label()
        else:
            self.manifest_label.setVisible(False)
            self._meta_dot.setVisible(False)
        self.update_pinned_label()
        if self.game_data.get("atom_pending") or self.game_data.get("assella_pending"):
            # __init__ applies the pending styling; run the same status path
            # now so a directly-built card is already correct.
            self.update_status(self.game_data.get("update_status", "cannot_determine"))
        elif not self._is_steam_tab or self._dlc_mode_applied():
            self.update_status(self.game_data.get("update_status", "cannot_determine"))
        else:
            self.status_label.setVisible(False)

    def update_manifest_label(self) -> None:
        """Update the manifest status label in-place."""
        if not hasattr(self, "manifest_label") or not self.manifest_label:
            return
        if self.game_data.get("atom_pending") or self.game_data.get("assella_pending"):
            return

        appid = self.game_data.get("appid", "0")

        if not appid or appid in ("0", "N/A", "unknown"):
            self.manifest_label.setText("Manifest: N/A")
            return

        last_updated = None
        if self.parent_dialog and hasattr(self.parent_dialog, "_manifest_mtimes"):
            last_updated = self.parent_dialog._manifest_mtimes.get(str(appid))

        if last_updated is None:
            try:
                from core import morrenus_api
                if morrenus_api:
                    fpath = morrenus_api.get_manifest_zip_path(appid, morrenus_api.get_selected_branch(appid))
                    if fpath.exists():
                        try:
                            last_updated = fpath.stat().st_mtime
                        except Exception:
                            pass
            except ImportError:
                pass

        if not last_updated:
            self.manifest_label.setText("Manifest: Not Found")
        else:
            import time
            age_seconds = time.time() - last_updated
            if age_seconds < 0:
                age_seconds = 0

            if age_seconds < 60:
                age_str = f"{int(age_seconds)}s"
            elif age_seconds < 3600:
                age_str = f"{int(age_seconds // 60)}m"
            elif age_seconds < 86400:
                age_str = f"{int(age_seconds // 3600)}h"
            else:
                days = int(age_seconds // 86400)
                if days < 30:
                    age_str = f"{days}d"
                elif days < 365:
                    age_str = f"{days // 30}mo"
                else:
                    age_str = f"{days // 365}y"

            self.manifest_label.setText(f"Manifest: Cached ({age_str} ago)")
            self.manifest_label.setStyleSheet(f"color: {_surface_ink_tokens(self.background_color)['ink_faint']}; font-size: 12px; font-style: italic;")

        self.update_pinned_label()

    def update_pinned_label(self) -> None:
        """Update pinned build label under the update status badge (cached lookup)."""
        lbl = getattr(self, "pinned_build_label", None) or getattr(self, "pinned_label", None)
        if not lbl:
            return

        appid = str(self.game_data.get("appid", "0"))
        pinned_cache = getattr(self.parent_dialog, "_pinned_cache", None) if self.parent_dialog else None
        
        if pinned_cache is not None:
            is_pinned = appid in pinned_cache
            bid = pinned_cache.get(appid, "")
        else:
            from utils.build_identity import read_installed_build
            from utils.settings import get_settings
            s = get_settings()
            is_pinned = s.value(f"pin_build/{appid}", False, type=bool)
            bid = read_installed_build(appid, settings=s)

        if is_pinned:
            if not bid:
                bid = str(self.game_data.get("buildid") or "")
            bid_str = f"Build: {bid}" if bid else "Pinned"
            lbl.setText(bid_str)
            lbl.setStyleSheet(
                f"color: {_legible_accent_text('#FFB84D', self.background_color)}; "
                "font-size: 11px; "
                "font-weight: bold; "
                "background: transparent; "
                "padding-right: 4px;"
            )
            lbl.setVisible(True)
        else:
            lbl.setVisible(False)

    def update_status(self, update_status: str) -> None:
        """Update update and manifest status labels in-place."""
        if self.game_data.get("atom_pending"):
            if hasattr(self, "workshop_badge"):
                self.workshop_badge.hide()
            self._apply_pending()
            return
        if self.game_data.get("assella_pending"):
            if hasattr(self, "workshop_badge"):
                self.workshop_badge.hide()
            self._apply_assella_pending()
            return
        from utils.game_modes import is_standalone_game
        is_standalone = is_standalone_game(self.game_data)
        if is_standalone:
            if update_status != "update_available":
                update_status = "standalone"
            is_accela = False
            is_at0m_game = False
        else:
            is_accela = bool(self.game_data.get("accela_marker_path") or self.game_data.get("source") == "ACCELA")
            is_at0m_game = not is_accela and bool(
                self.game_data.get("is_atom")
                or self.game_data.get("is_vapor")
                or self.game_data.get("is_plugin_game")
                or self.game_data.get("source") in ("at0-m", "AT0-M", "Vapor", "plugin_native")
                or self.game_data.get("update_status") in ("vapor", "at0m", "at0-m")
            )
            if not is_at0m_game and not is_accela:
                try:
                    from utils.plugin_games import is_plugin_game
                    is_at0m_game = is_plugin_game(self.game_data.get("appid", ""))
                except Exception as e:
                    logger.debug(f"[GameItemWidget] is_plugin_game check: {e}")

            if is_at0m_game and update_status not in ("update_available", "key_pending"):
                update_status = "at0m"

        self.game_data["update_status"] = update_status

        from utils.workshop_helpers import is_workshop_key_missing
        ws_key_missing = is_at0m_game and is_workshop_key_missing(
            str(self.game_data.get("appid", "")),
            game_data=self.game_data,
            prewarmed_keys=getattr(self.parent_dialog, "_prewarmed_ws_keys", None),
        )
        amber_badge_style = (
            f"color: {_legible_accent_text('#FFB74D', self.background_color)}; "
            "background-color: rgba(255, 183, 77, 0.15); "
            "border-radius: 8px; "
            "padding: 3px 10px; "
            "font-size: 11px; "
            "font-weight: bold;"
        )
        ws_missing_tooltip = "Steam Workshop is supported, but the root AppKey is missing. Workshop downloads via Steam require this key."

        is_at0m = update_status in ("vapor", "at0m", "at0-m")
        if self._dlc_mode_applied() and update_status not in ("update_available", "key_pending"):
            if hasattr(self, "status_label") and self.status_label:
                self.status_label.setText("[DLC Only]")
                self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                self.status_label.setStyleSheet(
                    f"color: {self.accent_color}; "
                    f"background-color: rgba(161, 201, 253, 0.15); "
                    f"border-radius: 8px; "
                    f"padding: 3px 10px; "
                    f"font-size: 11px; "
                    f"font-weight: bold;"
                )
            if hasattr(self, "workshop_badge"):
                self.workshop_badge.hide()
        elif is_at0m:
            if hasattr(self, "status_label") and self.status_label:
                if ws_key_missing:
                    self.status_label.setText("No workshop key")
                    self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                    self.status_label.setStyleSheet(amber_badge_style)
                    self.status_label.setToolTip(ws_missing_tooltip)
                else:
                    self.status_label.setText("[AT0-M]")
                    self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                    self.status_label.setStyleSheet(
                        f"color: {_legible_accent_text('#CE93D8', self.background_color)}; "
                        "background: transparent; "
                        "font-size: 11px; "
                        "font-weight: bold; "
                        "padding: 2px 2px;"
                    )
            if hasattr(self, "workshop_badge"):
                self.workshop_badge.hide()
        else:
            status_map = {
                "update_available": ("New version available", "#FF8A80", "rgba(229, 115, 115, 0.15)"),
                "key_pending": ("Keys Pending", "#FFB74D", "rgba(255, 183, 77, 0.15)"),
                "up_to_date": ("✓ Up to date", "#81C784", "rgba(129, 199, 132, 0.15)"),
                "checking": ("Checking for updates...", "#FFA726", "rgba(255, 167, 38, 0.12)"),
                "standalone": ("Standalone install", "#90A4AE", "rgba(144, 164, 174, 0.15)"),
            }

            text, color, bg_color = status_map.get(
                update_status, ("Unable to check updates", "#B0BEC5", "rgba(176, 190, 197, 0.12)")
            )
            color = _legible_accent_text(color, self.background_color)
            if is_at0m_game and update_status == "update_available":
                text = "AT0-M: Keys Ready"
                if hasattr(self, "workshop_badge"):
                    self.workshop_badge.hide()
            elif is_at0m_game and update_status == "key_pending":
                text = "AT0-M: Missing Key"
                if hasattr(self, "workshop_badge"):
                    if ws_key_missing:
                        self.workshop_badge.setText("No workshop key")
                        self.workshop_badge.setStyleSheet(amber_badge_style)
                        self.workshop_badge.setToolTip(ws_missing_tooltip)
                        self.workshop_badge.show()
                    else:
                        self.workshop_badge.hide()
            else:
                if hasattr(self, "workshop_badge"):
                    self.workshop_badge.hide()

            if hasattr(self, "status_label") and self.status_label:
                self.status_label.setText(text)
                self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                self.status_label.setStyleSheet(
                    f"color: {color}; "
                    f"background-color: {bg_color}; "
                    f"border-radius: 8px; "
                    f"padding: 3px 10px; "
                    f"font-size: 11px; "
                    f"font-weight: bold;"
                )

        self.update_manifest_label()
        self.update_denuvo_badge()
        self.update_proton_badge()

    def update_denuvo_badge(self) -> None:
        """Update the Denuvo status badge in-place."""
        if not hasattr(self, "denuvo_badge") or not self.denuvo_badge:
            return

        if getattr(self, "_is_steam_tab", False):
            self.denuvo_badge.hide()
            return

        appid = self.game_data.get("appid", "0")
        if not appid or appid in ("0", "N/A", "unknown"):
            self.denuvo_badge.hide()
            return

        try:
            from core.ratings import get_denuvo_status
            status = get_denuvo_status(appid)
        except ImportError:
            status = None
 
        if not status:
            self.denuvo_badge.hide()
            return
 
        if status == "cracked":
            text = "Denuvo Cracked"
            color = "#81C784"
            bg_color = "rgba(129, 199, 132, 0.12)"
            border_color = "rgba(129, 199, 132, 0.25)"
        elif status == "hypervisor":
            text = "Denuvo Hypervisor"
            color = "#FFA726"
            bg_color = "rgba(255, 167, 38, 0.12)"
            border_color = "rgba(255, 167, 38, 0.25)"
        else:  # uncracked
            text = "Denuvo Uncracked"
            color = "#E57373"
            bg_color = "rgba(229, 115, 115, 0.12)"
            border_color = "rgba(229, 115, 115, 0.25)"
 
        color = _legible_accent_text(color, self.background_color)
        self.denuvo_badge.setText(text)
        self.denuvo_badge.setStyleSheet(
            f"color: {color}; "
            f"background-color: {bg_color}; "
            f"border: 1px solid {border_color}; "
            f"border-radius: 4px; "
            f"padding: 1px 6px; "
            f"font-size: 9px; "
            f"font-weight: bold;"
        )
        self.denuvo_badge.show()

    def update_proton_badge(self) -> None:
        """Update the ProtonDB rating badge in-place."""
        if not hasattr(self, "proton_badge") or not self.proton_badge:
            return

        if getattr(self, "_is_steam_tab", False):
            self.proton_badge.hide()
            return

        appid = self.game_data.get("appid", "0")
        if not appid or appid in ("0", "N/A", "unknown"):
            self.proton_badge.hide()
            return

        try:
            from core.ratings import get_protondb_tier
            tier = get_protondb_tier(appid)
        except ImportError:
            tier = None

        if not tier or tier == "unknown":
            self.proton_badge.hide()
            return

        _tier_text_map = {
            "platinum": "Platinum",
            "gold":     "Gold",
            "silver":   "Silver",
            "bronze":   "Bronze",
            "borked":   "Borked",
            "native":   "Native",
        }

        text = _tier_text_map.get(tier)
        if text:
            self.proton_badge.setText(text)
            self.proton_badge.setProperty("badgeRole", "proton")
            self.proton_badge.setProperty("protonTier", tier)
            _tier_color = {
                "platinum": "#CFD8DC", "gold": "#FFE082", "silver": "#B0BEC5",
                "bronze": "#FFAB91", "borked": "#EF9A9A", "native": "#A5D6A7",
            }[tier]
            _legible = _legible_accent_text(_tier_color, self.background_color)
            self.proton_badge.setStyleSheet(
                f"color: {_legible}; background: transparent; border: none;"
                " padding: 0px; font-size: 10px; font-weight: bold;"
                if _legible != _tier_color else ""
            )
            self.proton_badge.style().unpolish(self.proton_badge)
            self.proton_badge.style().polish(self.proton_badge)
            self.proton_badge.show()
        else:
            self.proton_badge.hide()

    def _dlc_mode_applied(self) -> bool:
        """True when this game is tracked through DLC-only mode."""
        flag = self.game_data.get("is_dlc_only")
        if flag is not None:
            return bool(flag)
        appid = str(self.game_data.get("appid", "") or "")
        if not appid:
            return False
        dlc_cache = getattr(self.parent_dialog, "_dlc_only_cache", None)
        if dlc_cache is not None:
            return bool(dlc_cache.get(appid))
        try:
            from utils.dlc_helpers import is_dlc_only_mode
            return bool(is_dlc_only_mode(appid))
        except Exception as exc:
            logger.debug("DLC mode lookup failed for %s: %s", appid, exc)
            return False

    def _apply_art(self) -> None:
        """Crop the stored artwork to fill the banner and round its corners."""
        source = getattr(self, "_art_source", None)
        label = getattr(self, "image_label", None)
        if source is None or label is None or source.isNull():
            return
        target_size = label.size()
        if target_size.width() < 50 or target_size.height() < 20:
            target_size = QSize(320, CARD_ART_HEIGHT)
        if target_size == self._art_applied_size and not label.pixmap() is None and not label.pixmap().isNull():
            return
        scaled = source.scaled(
            target_size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        rounded = QPixmap(target_size)
        rounded.fill(Qt.GlobalColor.transparent)
        painter = QPainter(rounded)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        from PyQt6.QtGui import QPainterPath

        path = QPainterPath()
        path.addRoundedRect(0, 0, target_size.width(), target_size.height(), 12, 12)
        painter.setClipPath(path)
        dx = (target_size.width() - scaled.width()) // 2
        dy = (target_size.height() - scaled.height()) // 2
        painter.drawPixmap(dx, dy, scaled)
        painter.end()
        self._art_applied_size = target_size
        label.setPixmap(rounded)

    def set_image(self, pixmap: QPixmap) -> None:
        """Fill the full-width top banner with header artwork (grayscale for
        unmanaged Steam catalogue rows, as before)."""
        if not pixmap or pixmap.isNull():
            return
        source = pixmap
        if getattr(self, "_is_steam_tab", False) and not self._dlc_mode_applied():
            source = QPixmap.fromImage(
                pixmap.toImage().convertToFormat(QImage.Format.Format_Grayscale8)
            )
        self._art_source = source
        self._art_applied_size = None
        self.image_label.setText("")
        self.image_label.setStyleSheet("background-color: transparent; border: none;")
        self._apply_art()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if getattr(self, "_art_source", None) is not None:
            # The banner's own size settles with the layout after this event.
            QTimer.singleShot(0, self._apply_art)

    def set_selected(self, selected: bool) -> None:
        """Update the checkbox checked state visually."""
        self._is_selected = selected
        if self.checkbox is not None:
            self.checkbox.setChecked(selected)

    def sizeHint(self) -> QSize:
        """Card size hint: minimum grid column width x compact card height."""
        return QSize(CARD_MIN_WIDTH, CARD_HEIGHT)


class GameTileWidget(GameItemWidget):
    """
    Vertical card widget for displaying a game item in a grid (Tiles mode).
    Layout:
    [ Full-width header image banner / colourful initials ]
    [ Game Name (bold) + compact status pill ]
    [ Subtitle / Publisher or Size ]
    [ App ID: {appid} ]
    [ Badges (DLC / Workshop / Proton / Denuvo) ]
    """

    def __init__(
        self,
        game_data: dict,
        size_str: str,
        accent_color: str,
        background_color: str,
        select_mode: bool = False,
        is_selected: bool = False,
        applist_2_0_enabled: bool = True,
        parent_dialog = None,
    ):
        super().__init__(
            game_data,
            size_str,
            accent_color,
            background_color,
            select_mode=select_mode,
            is_selected=is_selected,
            applist_2_0_enabled=applist_2_0_enabled,
            parent_dialog=parent_dialog,
        )

    def _init_ui(self, size_str: str) -> None:
        self._art_source = None
        self._art_applied_size = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 1. Full-width art banner with colourful initials fallback
        self.image_label = QLabel(self)
        self.image_label.setFixedHeight(CARD_ART_HEIGHT)
        self.image_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        name = self.game_data.get("game_name", "Unknown")
        display_name = format_game_display_name(self.game_data)
        self.image_label.setText(_fallback_initials(name))
        self.image_label.setToolTip(name)
        _seed = str(self.game_data.get("appid") or name)
        if _seed in ("", "0", "N/A", "unknown"):
            _seed = name
        self.image_label.setStyleSheet(
            f"QLabel {{ background-color: {_fallback_color(_seed)}; color: #1b1410;"
            " border-top-left-radius: 15px; border-top-right-radius: 15px;"
            " font-size: 34px; font-weight: 800; }"
        )
        layout.addWidget(self.image_label)

        # Multi-select Checkbox overlay
        self.checkbox = QCheckBox(self.image_label)
        self.checkbox.setChecked(self._is_selected)
        self.checkbox.move(10, 10)
        self.checkbox.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        chk_icon = _library_check_icon_path(self.accent_color)
        self.checkbox.setStyleSheet(
            f"""
            QCheckBox::indicator {{
                width: 20px;
                height: 20px;
                border: 2px solid rgba(255, 255, 255, 180);
                border-radius: 10px;
                background-color: rgba(0, 0, 0, 160);
            }}
            QCheckBox::indicator:checked {{
                background-color: {self.accent_color};
                border: 2px solid #000000;
                image: url("{chk_icon}");
            }}
            """
        )
        self.checkbox.setVisible(self._select_mode)

        self._is_steam_tab = game_is_steam_row(
            self.game_data,
            getattr(self.parent_dialog, "_active_tab", "") if self.parent_dialog else "",
        )
        _toks = _surface_ink_tokens(self.background_color)

        # 2. Text info container
        info_layout = QVBoxLayout()
        info_layout.setContentsMargins(14, 8, 14, 8)
        info_layout.setSpacing(3)

        # Title + compact status pill
        name_only, dlc_mode = split_dlc_mode(display_name)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.name_label = ElidedLabel(name_only, self, max_lines=1)
        _nfont = self.name_label.font()
        _nfont.setPointSize(11)
        _nfont.setBold(True)
        self.name_label.setFont(_nfont)
        self.name_label.setStyleSheet(f"color: {_toks['ink']}; background: transparent;")
        title_row.addWidget(self.name_label, 1)
        self.status_label = QLabel(self)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.status_label.setWordWrap(False)
        title_row.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        info_layout.addLayout(title_row)

        # Subtitle (Publisher / Developer if present, or size)
        pub = self.game_data.get("publisher") or self.game_data.get("developer")
        if not pub:
            pub = f"Size: {size_str}" if size_str and size_str != "0 B" else (f"Build: {self.game_data.get('buildid')}" if self.game_data.get('buildid') else "Steam App")
        self.sub_label = ElidedLabel(str(pub), self, max_lines=1)
        self.sub_label.setStyleSheet(f"color: {_toks['ink_muted']}; font-size: 8.5pt; background: transparent;")
        info_layout.addWidget(self.sub_label)

        # App ID
        appid = str(self.game_data.get("appid", ""))
        _appid_text = f"App ID: {appid}" if appid and appid not in ("0", "N/A", "unknown") else ""
        self.appid_label = QLabel(_appid_text, self)
        self.appid_label.setStyleSheet(f"color: {_toks['ink_disabled']}; font-size: 8.5pt; font-family: monospace; background: transparent;")
        self.appid_label.setVisible(bool(_appid_text))
        info_layout.addWidget(self.appid_label)

        # Badges row
        badges_row = QHBoxLayout()
        badges_row.setContentsMargins(0, 2, 0, 0)
        badges_row.setSpacing(4)

        self.dlc_mode_badge = None
        if dlc_mode:
            self.dlc_mode_badge = QLabel("DLC", self)
            self.dlc_mode_badge.setToolTip("DLC-only mode")
            self.dlc_mode_badge.setStyleSheet(
                f"color: {self.accent_color}; border: 1px solid {self.accent_color}; "
                "border-radius: 3px; padding: 0px 4px; font-size: 8pt; font-weight: bold;"
            )
            badges_row.addWidget(self.dlc_mode_badge)

        self.workshop_badge = QLabel(self)
        self.workshop_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.workshop_badge.hide()
        badges_row.addWidget(self.workshop_badge)

        self.pinned_build_label = QLabel(self)
        self.pinned_build_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pinned_build_label.setVisible(False)
        self.pinned_label = self.pinned_build_label
        badges_row.addWidget(self.pinned_build_label)

        self.denuvo_badge = QLabel(self)
        self.denuvo_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.denuvo_badge.hide()
        badges_row.addWidget(self.denuvo_badge)

        self.proton_badge = QLabel(self)
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.proton_badge.hide()
        badges_row.addWidget(self.proton_badge)

        self.manifest_label = QLabel(self)
        if not self._is_steam_tab:
            badges_row.addWidget(self.manifest_label)
            self.update_manifest_label()
        else:
            self.manifest_label.setVisible(False)

        badges_row.addStretch()
        info_layout.addLayout(badges_row)

        layout.addLayout(info_layout)
        self.update_pinned_label()
        if not self._is_steam_tab or self._dlc_mode_applied():
            self.update_status(self.game_data.get("update_status", "cannot_determine"))

    def set_image(self, pixmap: QPixmap) -> None:
        """Fill the full-width top banner (shared card behaviour)."""
        GameItemWidget.set_image(self, pixmap)

    def sizeHint(self) -> QSize:
        return QSize(CARD_MIN_WIDTH, CARD_HEIGHT + 24)

class GameCompactWidget(GameItemWidget):
    """
    Compact single-line text row widget (Text-only mode).
    [ Checkbox ] [ Name (bold) ] [ Badges ] [ App ID ] [ Size ]
    """

    def __init__(
        self,
        game_data: dict,
        size_str: str,
        accent_color: str,
        background_color: str,
        select_mode: bool = False,
        is_selected: bool = False,
        applist_2_0_enabled: bool = True,
        parent_dialog = None,
    ):
        super().__init__(
            game_data,
            size_str,
            accent_color,
            background_color,
            select_mode=select_mode,
            is_selected=is_selected,
            applist_2_0_enabled=applist_2_0_enabled,
            parent_dialog=parent_dialog,
        )

    def _init_ui(self, size_str: str) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 14, 4)
        layout.setSpacing(10)

        # Checkbox
        self.checkbox = QCheckBox()
        self.checkbox.setChecked(self._is_selected)
        self.checkbox.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        chk_icon = _library_check_icon_path(self.accent_color)
        self.checkbox.setStyleSheet(
            f"""
            QCheckBox::indicator {{
                width: 16px;
                height: 16px;
                border: 2px solid rgba(255, 255, 255, 180);
                border-radius: 8px;
                background-color: rgba(0, 0, 0, 160);
            }}
            QCheckBox::indicator:checked {{
                background-color: {self.accent_color};
                border: 2px solid #000000;
                image: url("{chk_icon}");
            }}
            """
        )
        self.checkbox.setVisible(self._select_mode)
        layout.addWidget(self.checkbox)

        # Title
        display_name = format_game_display_name(self.game_data)
        name_only, dlc_mode = split_dlc_mode(display_name)
        self.name_label = QLabel(name_only)
        self.name_label.setToolTip(name_only)
        _toks = _surface_ink_tokens(self.background_color)
        self.name_label.setStyleSheet(f"color: {_toks['ink']}; font-size: 11px; font-weight: bold;")
        layout.addWidget(self.name_label, 1)

        # Check if Steam tab
        self._is_steam_tab = game_is_steam_row(
            self.game_data,
            getattr(self.parent_dialog, "_active_tab", "") if self.parent_dialog else "",
        )

        # DLC Badge
        self.dlc_mode_badge = None
        if dlc_mode:
            self.dlc_mode_badge = QLabel("DLC")
            self.dlc_mode_badge.setStyleSheet(
                f"color: {self.accent_color}; border: 1px solid {self.accent_color}; "
                "border-radius: 3px; padding: 0px 4px; font-size: 8pt; font-weight: bold;"
            )
            layout.addWidget(self.dlc_mode_badge)

        self.status_label = QLabel()
        self.status_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.status_label)

        self.workshop_badge = QLabel()
        self.workshop_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.workshop_badge.hide()
        layout.addWidget(self.workshop_badge)

        self.pinned_build_label = QLabel()
        self.pinned_build_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pinned_build_label.setVisible(False)
        self.pinned_label = self.pinned_build_label
        layout.addWidget(self.pinned_build_label)

        self.denuvo_badge = QLabel()
        self.denuvo_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.denuvo_badge.hide()
        layout.addWidget(self.denuvo_badge)

        self.proton_badge = QLabel()
        self.proton_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.proton_badge.hide()
        layout.addWidget(self.proton_badge)

        self.manifest_label = QLabel()
        if not self._is_steam_tab:
            layout.addWidget(self.manifest_label)
            self.update_manifest_label()
        else:
            self.manifest_label.setVisible(False)

        # App ID
        appid = str(self.game_data.get("appid", ""))
        self.appid_label = QLabel(f"AppID: {appid}" if appid and appid not in ("0", "N/A", "unknown") else "")
        self.appid_label.setStyleSheet(f"color: {_toks['ink_disabled']}; font-size: 9px; font-family: monospace;")
        layout.addWidget(self.appid_label)

        # Size
        self.size_label = QLabel(size_str)
        self.size_label.setStyleSheet(f"color: {_toks['ink_muted']}; font-size: 10px;")
        layout.addWidget(self.size_label)

        self.update_pinned_label()
        if not self._is_steam_tab:
            self.update_status(self.game_data.get("update_status", "cannot_determine"))

    def set_image(self, pixmap: QPixmap) -> None:
        """Compact text view does not display images."""
        pass

    def sizeHint(self) -> QSize:
        return QSize(400, 34)
