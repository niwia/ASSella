"""
Content-grouped depot selector (preview, opt-in for normal installs).

    ┌── wide cover-art hero ──────────────────────── [– ▢ ✕]┐
    │ Game name · AppID · Choose what to download           │
    │ [Build ▾] [Edition ▾]                                 │
    │ [Windows][Linux] │ Content            │ Your download │
    └ [Advanced] [Browse files]              [Drive][Download]

All behaviour stays in ``DepotSelectionDialog``. Its depot table is kept
(hidden) as the single source of truth: ticks here go through the table's own
click handler, and every change the existing logic makes (edition picks,
smart select, branch / build changes, enrichment refreshes, missing /
unreleased rows) flows back through a debounced refresh. The existing header
controls (thumbnail, app id, edition, branch, build, browse files, download)
are re-parented into this layout, so they keep working exactly as before.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Dict, List, Optional, Tuple

from PyQt6.QtCore import QCoreApplication, QEvent, QPoint, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.depot_selection.content_groups import (
    CAT_HEADERS,
    CAT_ORDER,
    Depot,
    DepotRow,
    Group,
    fmt_size as _fmt_size,
    group_depots,
    ordered_depots,
    ordered_groups,
)
from ui.dialogs.depot_selection.dialog import DepotSelectionDialog
from ui.dialogs.game_details.cover_scroll import CoverScrollMixin
from utils.depot_platforms import ALL_PLATFORMS, depot_matches_platform, is_steamdeck_depot, platforms_for_depot

logger = logging.getLogger(__name__)

ROLE = Qt.ItemDataRole.UserRole
R_OWNER = Qt.ItemDataRole.UserRole + 1
R_KIND = Qt.ItemDataRole.UserRole + 2
R_OWNED = Qt.ItemDataRole.UserRole + 25
R_HEADER = Qt.ItemDataRole.UserRole + 300

TAG_COLORS = {
    "ready": ("rgba(76,175,80,0.16)", "#81C784"),
    "owned": ("rgba(255,255,255,0.08)", "rgba(255,255,255,0.62)"),
    "unreleased": ("rgba(255,183,77,0.16)", "#FFB74D"),
    "no key": ("rgba(229,115,115,0.16)", "#E57373"),
    "other OS": ("rgba(255,255,255,0.06)", "rgba(255,255,255,0.55)"),
    "shared": ("rgba(255,255,255,0.06)", "rgba(255,255,255,0.55)"),
    "license": ("rgba(255,255,255,0.06)", "rgba(255,255,255,0.55)"),
    "windows": ("rgba(80,140,255,0.16)", "#7FB0FF"),
    "linux": ("rgba(245,158,11,0.16)", "#FBBF24"),
    "macos": ("rgba(255,255,255,0.10)", "#E5E7EB"),
    "android": ("rgba(76,175,80,0.16)", "#81C784"),
}


class _ElideLabel(QLabel):
    """Label that never clips: elides (middle or right) to its width, full text in the tooltip."""

    def __init__(self, text: str = "", mode=Qt.TextElideMode.ElideRight, parent=None):
        super().__init__(parent)
        self._full = text
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(24)
        self.setToolTip(text)

    def setFullText(self, text: str) -> None:  # noqa: N802
        self._full = text
        self.setToolTip(text)
        self._apply()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply()

    def _apply(self):
        self.setText(self.fontMetrics().elidedText(self._full, self._mode, max(10, self.width() - 2)))


class _HighlightDelegate(QStyledItemDelegate):
    """Paints BackgroundRole under the cell (the app stylesheet would hide it)."""

    def paint(self, painter: QPainter, option, index) -> None:
        bg = index.data(Qt.ItemDataRole.BackgroundRole)
        if bg is not None:
            painter.fillRect(option.rect, bg)
        super().paint(painter, option, index)


def _tag(text: str, surface: Optional[str] = None, key: Optional[str] = None) -> QLabel:
    bg, fg = TAG_COLORS.get(key or text, TAG_COLORS["owned"])
    ink, against = QColor(fg), QColor(surface or "")
    if ink.isValid() and against.isValid():
        from ui.theme import _readable_on

        fg = _readable_on(ink, against, 4.5).name()  # keep the pill legible on light themes
    lbl = QLabel(text)
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 6px; padding: 1px 7px; font-size: 8pt;")
    lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return lbl


class ContentDepotSelectionDialog(CoverScrollMixin, DepotSelectionDialog):
    """DepotSelectionDialog presented as content groups + depots."""

    # Collapsing cover-scroll hero (see ui.dialogs.game_details.cover_scroll).
    # Not GameDetailsDialogV2's 150px cover: the depot hero is the existing
    # 132px header_label banner, and the title block already sits below it,
    # so there is no clipped-title swap to drive.
    USE_V2_HERO = True

    def _cover_hero(self):
        return getattr(self, "header_label", None)

    def _sync_cover_title_text(self):
        return None  # title block lives below the hero; nothing to clip/swap

    def _apply_cover_height(self, height: int):
        # Web-width art scaled once, then cropped per frame: scaling the source
        # 1:1 on every animation step is what this mixin must never do.
        hero = self._cover_hero()
        if hero is None:
            return
        h = int(height)
        if hero.height() == h and hero.minimumHeight() == h:
            return
        self._cover_applying = True
        try:
            self._apply_cover_height_inner(hero, h)
        finally:
            self._cover_applying = False

    def _apply_cover_height_inner(self, hero, h: int) -> None:
        src = getattr(self, "_hero_source_pixmap", None)
        if src is None or src.isNull() or hero.width() <= 0:
            hero.setFixedHeight(h)  # empty label (no artwork): still reclaim space
            return
        cache = getattr(self, "_cover_crop_cache", None)
        key = (hero.width(), id(src))
        if cache is None or cache[0] != key or cache[1].height() < h:
            from PyQt6.QtCore import Qt as _Qt

            wide = src.scaled(
                hero.width(), max(int(self.HERO_H), h),
                _Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                _Qt.TransformationMode.SmoothTransformation,
            )
            self._cover_crop_cache = cache = (key, wide)
        sy = max(0, (cache[1].height() - h) // 2)
        hero.setPixmap(cache[1].copy(0, sy, hero.width(), h))
        hero.setScaledContents(False)  # the crop is already the target size
        hero.setFixedHeight(h)

    def _active_scroll_area(self):
        # Both pages are plain scroll areas (QListWidget / QTableWidget); the
        # hidden page's bar must never drive the hero.
        group_list = getattr(self, "_group_list", None)
        if group_list is None:
            return None
        return group_list if self._content_stack.currentIndex() == 0 else self._depot_table

    def __init__(self, *args, **kwargs):
        # Before super(): the classic table reads this while populating and
        # always carries hidden-depot rows for this view (see table mixin).
        self._modern_content_view = True
        # Seeded by the caller (search meta); the table's default-platform
        # resolution reads it before DepotSelectionDialog would store kwargs.
        self._supported_platforms = kwargs.pop("supported_platforms", None)
        super().__init__(*args, **kwargs)
        self._cover_full_height = self.HERO_H
        self._cover_target_height = self.HERO_H
        self._cover_at_top = True
        self._groups: Dict[str, Group] = {}
        self._current_group: Optional[str] = None
        self._group_filter = ""
        self._refreshing = False
        self._scroll_to_highlight = False

        self._cs_build_shell()
        self.setMinimumHeight(self.MIN_H)  # parent sets 480; small games may be shorter
        # Collapse the hero at scroll top only, once the list is on screen.
        self._init_cover_state()
        # _init_cover_state seeds the GameDetails 150px cover; this dialog's
        # hero is the 132px banner, and the extra 18px would eat the summary
        # panel's breathing-room stretch in _fit_height.
        self._cover_full_height = self.HERO_H
        self._cover_target_height = self.HERO_H
        self._cover_ready = True  # the page hook is inert until the stack exists
        self._content_stack.currentChanged.connect(self._on_content_page_changed)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(30)
        self._refresh_timer.timeout.connect(self._refresh_view)
        self.table_widget.itemChanged.connect(lambda *_: self._schedule_refresh())
        model = self.table_widget.model()
        model.modelReset.connect(self._schedule_refresh)
        model.rowsInserted.connect(self._schedule_refresh)
        model.rowsRemoved.connect(self._schedule_refresh)
        self._refresh_view()

    # ------------------------------------------------- hooks into the logic
    # Several existing paths change checks with table signals blocked, so the
    # methods they always end with also schedule a refresh.
    def _schedule_refresh(self) -> None:
        if hasattr(self, "_refresh_timer"):
            self._refresh_timer.start()

    def _update_table_headers(self):
        super()._update_table_headers()
        self._schedule_refresh()

    def _populate_table(self):
        super()._populate_table()
        self._schedule_refresh()

    def _apply_depot_checks(self, wanted, **kwargs) -> None:
        super()._apply_depot_checks(wanted, **kwargs)
        self._schedule_refresh()

    def _toggle_all_checkboxes(self, check=True):
        super()._toggle_all_checkboxes(check)
        self._schedule_refresh()

    # ------------------------------------------------------------- theming
    def _cs_surface(self) -> str:
        """The canvas this dialog is drawn on (custom themes can be light)."""
        for owner in (self.parent(), self):
            if owner is None:
                continue
            bg = getattr(owner, "background_color", None)
            if isinstance(bg, str) and QColor(bg).isValid():
                return bg
        settings = getattr(self, "_settings", None)
        bg = settings.value("background_color", "#111318", type=str) if settings else None
        return bg if isinstance(bg, str) and QColor(bg).isValid() else "#111318"

    def _cs_tokens(self) -> Dict[str, str]:
        from utils.color_utils import (
            get_best_foreground_color,
            get_raised_surface_tokens,
            surface_overlay_rgb,
        )

        surface = self._cs_surface()
        tokens = get_raised_surface_tokens(surface)
        overlay = surface_overlay_rgb(surface)
        tokens.update(
            surface=surface,
            overlay=overlay,
            muted=f"rgba({overlay}, 0.62)",
            faint=f"rgba({overlay}, 0.45)",
            panel=f"rgba({overlay}, 0.05)",
            accent=str(getattr(self, "accent_color", "#a1c9fd") or "#a1c9fd"),
        )
        tokens["on_accent"] = get_best_foreground_color(
            tokens["accent"], dark_color="#111318", light_color="#FFFFFF"
        )
        return tokens

    def _pill_style(self, tokens: Optional[Dict[str, str]] = None) -> str:
        t = tokens or self._cs_tokens()
        return (
            f"QPushButton {{ background: {t['tint']}; border: none;"
            f" border-radius: 14px; color: {t['ink']}; font-size: 8.5pt; font-weight: 600;"
            " padding: 3px 12px; }"
            f"QPushButton:hover {{ background: {t['tint_hover']}; }}"
            f"QPushButton:focus {{ border: 1px solid {t['accent']}; }}"
            f"QPushButton:checked {{ background: {t['accent']}; border: none;"
            f" color: {t['on_accent']}; font-weight: 700; }}"
            f"QPushButton:disabled {{ background: {t['tint_disabled']}; border: none;"
            f" color: {t['ink_disabled']}; }}"
        )

    def _cs_apply_theme(self) -> None:
        """Re-paint the shell from the current canvas + accent (light/dark aware)."""
        if getattr(self, "_shell", None) is None:
            return
        t = self._cs_tokens()
        self._cs_theme_tokens = t
        accent = t["accent"]
        self._shell.setStyleSheet(f"""
            QWidget#csShell {{ background: {t['surface']}; color: {t['ink']}; }}
            QFrame#csPanel {{ background: {t['panel']}; border: none; border-radius: 16px; }}
            QFrame#csRow {{ background: {t['tint']}; border: none; border-radius: 12px; }}
            QLabel#csH1 {{ color: {t['ink']}; font-size: 17pt; font-weight: bold; background: transparent; }}
            QLabel#csSub {{ color: {t['muted']}; font-size: 9pt; background: transparent; }}
            QLabel#csSection {{ color: {t['ink']}; font-size: 11pt; font-weight: bold; background: transparent; }}
            QLabel#csPanelTitle {{ color: {t['muted']}; font-size: 9pt; font-weight: bold; background: transparent; }}
            QLabel#csBig {{ color: {t['ink']}; font-size: 24pt; font-weight: bold; background: transparent; }}
            QLabel#csLabel {{ color: {t['muted']}; font-size: 8pt; font-weight: bold; background: transparent; }}
            QLabel#csRowName {{ color: {t['ink']}; font-size: 9.5pt; font-weight: 600; background: transparent; }}
            QLabel#csRowSub {{ color: {t['muted']}; font-size: 8pt; background: transparent; }}
            QLabel#csRowSize {{ color: {t['muted']}; font-size: 8.5pt; font-weight: 600; background: transparent; }}
            QLineEdit#csFilter {{ background: {t['tint_hover']}; border: none; border-radius: 14px;
                padding: 0 14px; color: {t['ink']}; font-size: 9pt;
                selection-background-color: {accent}; selection-color: {t['on_accent']}; }}
            QLineEdit#csFilter:focus {{ background: {t['tint_hover']}; border: 1px solid {accent}; }}
            QPushButton#csPlatform {{ background: {t['tint']}; border: 1px solid transparent; border-radius: 12px;
                color: {t['ink']}; font-size: 9pt; font-weight: 600; padding: 0 15px; }}
            QPushButton#csPlatform:hover {{ background: {t['tint_hover']}; color: {t['ink']}; }}
            QPushButton#csPlatform:focus {{ border: 1px solid {accent}; }}
            QPushButton#csPlatform:checked {{ background: {accent}; border: 1px solid transparent;
                color: {t['on_accent']}; font-weight: 700; }}
            QPushButton#csPlatform:checked:hover {{ background: {accent}; }}
            QPushButton#csPlatform:checked:focus {{ border: 1px solid {t['on_accent']}; }}
            QPushButton#csPill {{ background: {t['tint']}; border: none; border-radius: 14px;
                color: {t['ink']}; font-size: 8.5pt; font-weight: 600; padding: 0 16px; }}
            QPushButton#csPill:hover {{ background: {t['tint_hover']}; }}
            QPushButton#csPill:focus {{ border: 1px solid {accent}; }}
            QPushButton#csPill:checked {{ background: {accent}; border: none; color: {t['on_accent']}; }}
            QPushButton#csPill:disabled {{ background: {t['tint_disabled']}; border: none;
                color: {t['ink_disabled']}; }}
            QListWidget#csGroupList {{ background: transparent; border: none; outline: none; color: {t['ink']}; }}
            QListWidget#csGroupList::item {{ background: transparent; border: none; padding: 0; margin: 2px 2px; }}
            QListWidget#csGroupList::item:selected {{ background: transparent; }}
            QTableWidget#csDepotTable {{ background: transparent; border: none; outline: none; color: {t['ink']}; }}
            QTableWidget#csDepotTable::item {{ border: none; padding: 0 4px; color: {t['ink']}; }}
            QTableWidget#csDepotTable::item:selected {{ background: transparent; color: {t['ink']}; }}
            QScrollBar:vertical {{ background: transparent; width: 8px; }}
            QScrollBar::handle:vertical {{ background: {t['border_hover']}; border-radius: 4px; min-height: 24px; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        """)

        cover = getattr(self, "header_label", None)
        if cover is not None:
            # Full-bleed hero banner: square corners where it meets the top edge.
            sheet = f"background: {t['tint']}; border-radius: 0px; color: {t['muted']}; font-size: 8.5pt;"
            if cover.styleSheet() != sheet:
                cover.setStyleSheet(sheet)
                if getattr(self, "_hero_source_pixmap", None) is not None:
                    self._cover_crop_cache = None  # collapsed crop no longer paints
                    self._sync_cover_from_scroll(animate=False)

        pill = self._pill_style(t)
        for attr in ("edition_button", "branch_btn", "builds_btn"):
            w = getattr(self, attr, None)
            if isinstance(w, QPushButton):
                w.setStyleSheet(pill)

        # Single-branch games cannot change branch, but "public" is still useful
        # information: keep it readable instead of the dim disabled pill.
        branch_btn = getattr(self, "branch_btn", None)
        if isinstance(branch_btn, QPushButton) and not branch_btn.isEnabled():
            branch_btn.setStyleSheet(
                f"QPushButton, QPushButton:disabled {{ background: {t['tint']}; border: none;"
                f" border-radius: 14px; color: {t['ink']}; font-size: 8.5pt; font-weight: 600; padding: 3px 12px; }}"
            )

        appid = getattr(self, "appid_btn", None)
        if appid is not None:
            appid.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; color: {t['muted']};"
                " font-size: 9pt; padding: 0; text-align: left; }"
                f"QPushButton:hover {{ color: {accent}; text-decoration: underline; }}"
            )

        for attr in ("_detail_title", "_detail_sub"):
            lbl = getattr(self, attr, None)
            if lbl is not None:
                size = "10pt; font-weight: bold;" if attr == "_detail_title" else "8pt;"
                lbl.setStyleSheet(f"color: {t['ink'] if attr == '_detail_title' else t['muted']}; font-size: {size}"
                                  " background: transparent;")

        self._cs_style_cta(t)

        inject_btn = getattr(self, "inject_btn", None)
        if inject_btn is not None and not inject_btn.isHidden():
            inject_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(22, 166, 199, 0.16);
                    border: 1px solid #16a6c7;
                    border-radius: 12px;
                    color: {t['ink']};
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 0 14px;
                }}
                QPushButton:hover {{
                    background-color: rgba(22, 166, 199, 0.28);
                    border-color: #38bdf8;
                }}
                QPushButton:disabled {{
                    background-color: {t['tint_disabled']} !important;
                    border: 1px solid {t['border']} !important;
                    color: {t['ink_disabled']} !important;
                }}
            """)

        # Keep the controls-only overlay panel raised over the hero.
        if getattr(self, "title_bar", None) is not None:
            self._apply_titlebar_overlay()

    def _cs_style_cta(self, tokens: Optional[Dict[str, str]] = None) -> None:
        btn = getattr(self, "download_btn", None)
        if btn is None:
            return
        t = tokens or self._cs_tokens()
        btn.setFixedHeight(40)
        btn.setMinimumWidth(0)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.setStyleSheet(f"""
            QPushButton {{
                background: {t['accent']};
                color: {t['on_accent']};
                border: none;
                border-radius: 12px;
                font-weight: bold;
                font-size: 10pt;
                padding: 0 18px;
            }}
            QPushButton:focus {{ border: 2px solid {t['on_accent']}; }}
            QPushButton:disabled {{
                background: {t['tint_disabled']} !important;
                border: none !important;
                color: {t['ink_disabled']} !important;
            }}
        """)

    def _apply_dynamic_theme(self, color: QColor) -> None:
        super()._apply_dynamic_theme(color)
        self._cs_apply_theme()
        self._schedule_refresh()

    # ------------------------------------------------------------ building
    def _cs_build_shell(self) -> None:
        root = self.layout()
        old_container = root.itemAt(root.count() - 1).widget() if root.count() >= 1 else None

        shell = QWidget()
        shell.setObjectName("csShell")
        self._shell = shell
        lay = QVBoxLayout(shell)
        # Zero side/top margins: the hero banner runs edge-to-edge across the
        # top (the titlebar overlay panel floats over its top-right corner).
        lay.setContentsMargins(0, 0, 0, 12)
        lay.setSpacing(12)

        lay.addWidget(self._cs_build_header())

        # Body keeps the page side margins the hero no longer has.
        body_wrap = QWidget()
        bw = QVBoxLayout(body_wrap)
        bw.setContentsMargins(16, 0, 16, 0)
        bw.setSpacing(0)
        # No global footer row: Advanced/Browse live in the body's left
        # column (see _cs_build_body), so the summary panel beside them
        # extends to the same bottom edge instead of ending above it.
        bw.addWidget(self._cs_build_body(), 1)
        lay.addWidget(body_wrap, 1)

        if old_container is not None:
            old_container.setVisible(False)  # its controls now live in the shell
        root.addWidget(shell, 1)
        self._cs_apply_theme()
        self.setMinimumSize(700, 520)
        self.resize(800, 560)
        self._apply_titlebar_overlay()

    def _cs_game_title(self) -> str:
        if getattr(self, "title_label", None) is not None and self.title_label.text().strip():
            return self.title_label.text().strip()
        name = str(self.game_name or "Game")
        if self.app_id and f"({self.app_id})" in name:
            name = name.replace(f"({self.app_id})", "").strip()
        return name or "Game"

    def _cs_build_header(self) -> QWidget:
        """Hero banner (reused header art) with the title block below it.

        The existing ``header_label`` becomes a wide, fixed-height banner
        cropped to cover (see ``_apply_header_pixmap``); the min/max/close
        overlay panel floats over its top-right. Below the hero: game name,
        "AppID · Choose what to download", and the build/edition pills.
        """
        header = QWidget()
        header.setObjectName("csHeader")
        self._header_widget = header
        v = QVBoxLayout(header)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        thumb = getattr(self, "header_label", None)
        if thumb is not None:
            thumb.setObjectName("csHero")
            thumb.setFixedHeight(self.HERO_H)
            thumb.setMinimumWidth(0)
            # The classic header used setFixedSize(120, 56), which leaves a
            # 120px maximum-width cap that no size policy can expand past.
            thumb.setMaximumWidth(16777215)
            thumb.setScaledContents(False)
            thumb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._hero = thumb
            v.addWidget(thumb)

        title_block = QWidget()
        self._title_block = title_block
        title_col = QVBoxLayout(title_block)
        title_col.setContentsMargins(16, 12, 16, 0)
        title_col.setSpacing(3)
        name = _ElideLabel(self._cs_game_title(), Qt.TextElideMode.ElideRight)
        name.setObjectName("csH1")
        name.setAccessibleName(self._cs_game_title())
        self._game_name_label = name
        title_col.addWidget(name)

        sub = QHBoxLayout()
        sub.setSpacing(4)
        appid_btn = getattr(self, "appid_btn", None)
        if appid_btn is not None:
            appid_btn.setText(f"App {self.app_id}")
            appid_btn.setFixedHeight(20)
            appid_btn.setAutoDefault(False)
            appid_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            appid_btn.setToolTip("Copy AppID")
            sub.addWidget(appid_btn)
        sub_lbl_text = "·  Choose DLCs to download" if getattr(self, "_dlc_only_mode", False) else "·  Choose what to download"
        tail = QLabel(sub_lbl_text)
        tail.setObjectName("csSub")
        self._header_sub_label = tail
        sub.addWidget(tail)
        if getattr(self, "_dlc_only_mode", False):
            is_atom_dlc = bool(getattr(self, "_is_atom_mode", False))
            mode_text = "AT0-M" if is_atom_dlc else "ASSella"
            mode_tip = (
                "AT0-M DLC mode: Steam manages the base game and DLC updates/verification."
                if is_atom_dlc
                else "ASSella DLC mode: base game stays on Steam, selected DLC depots are managed by ASSella."
            )
            t_hdr = self._cs_tokens()
            mode_pill = QLabel(mode_text)
            mode_pill.setToolTip(mode_tip)
            mode_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if is_atom_dlc:
                pill_bg, pill_fg, pill_border = t_hdr["tint"], t_hdr["muted"], t_hdr["border"]
            else:
                ac_hdr = QColor(t_hdr["accent"])
                pill_bg = f"rgba({ac_hdr.red()}, {ac_hdr.green()}, {ac_hdr.blue()}, 0.16)"
                pill_fg = t_hdr["accent"]
                pill_border = f"rgba({ac_hdr.red()}, {ac_hdr.green()}, {ac_hdr.blue()}, 0.45)"
            mode_pill.setStyleSheet(
                f"background: {pill_bg}; color: {pill_fg};"
                f" border: 1px solid {pill_border}; border-radius: 6px;"
                " padding: 1px 7px; font-size: 7.5pt; font-weight: 700;"
            )
            self._dlc_mode_badge = mode_pill
            sub.addWidget(mode_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        sub.addStretch(1)
        title_col.addLayout(sub)

        pills = QHBoxLayout()
        pills.setSpacing(8)

        builds = getattr(self, "builds_btn", None)
        if builds is not None:
            _set = builds.setText
            builds.setText = lambda text, _set=_set: _set(str(text).replace("Build: ", "", 1).strip())
            builds.setText(builds.text())
            builds.setToolTip(builds.toolTip() or "Build ID")
            builds.setFixedHeight(30)
            builds.setAutoDefault(False)
            pills.addWidget(builds, 0, Qt.AlignmentFlag.AlignVCenter)

        edition = getattr(self, "edition_button", None)
        if edition is not None:
            edition.setFixedHeight(30)
            edition.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            edition.setAutoDefault(False)
            self._fit_edition_button(edition)
            pills.addWidget(edition, 0, Qt.AlignmentFlag.AlignVCenter)

        pills.addStretch(1)
        title_col.addLayout(pills)
        v.addWidget(title_block)
        return header

    # Back-compat alias (the header used to be a top-bar layout).
    _cs_build_top_bar = _cs_build_header

    def _apply_header_pixmap(self, pixmap: QPixmap) -> None:
        """Cover-crop the fetched art into the hero banner; keep the accent tail."""
        if pixmap is None or pixmap.isNull():
            self._show_no_image()
            return
        self._hero_source_pixmap = QPixmap(pixmap)
        self._hero_applied_size = None
        self._cs_refresh_hero_pixmap()
        from utils.color_utils import extract_dominant_color

        app_id = getattr(self, "app_id", None) or getattr(self, "_current_app_id", None)
        dom_col = extract_dominant_color(pixmap, app_id=str(app_id) if app_id else None)
        if dom_col and dom_col.isValid():
            self._apply_dynamic_theme(dom_col)

    def _cs_refresh_hero_pixmap(self) -> None:
        """Scale the source art to cover the hero's current size (no-op if unchanged)."""
        src = getattr(self, "_hero_source_pixmap", None)
        hero = getattr(self, "header_label", None)
        if src is None or hero is None or src.isNull():
            return
        w = hero.width() or self.width() or 800
        h = hero.height() or self.HERO_H
        # Collapsed: the cover mixin's crop is the banner, never a stretched
        # 40px scale; it re-applies from this scale once the hero restores.
        if getattr(self, "_cover_ready", False) and h < self.HERO_H:
            self._hero_applied_size = None
            return
        if getattr(self, "_hero_applied_size", None) == (w, h):
            return
        scaled = src.scaled(
            w, h,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        hero.setScaledContents(False)
        hero.setPixmap(scaled)
        self._hero_applied_size = (w, h)
        self._cover_crop_cache = None

    def _show_no_image(self):
        super()._show_no_image()
        self._hero_source_pixmap = None
        self._hero_applied_size = None
        self._cover_crop_cache = None
        cover = getattr(self, "header_label", None)
        if cover is not None:
            cover.setPixmap(QPixmap())
            sheet = cover.styleSheet()
            if "border-radius: 6px" in sheet:
                cover.setStyleSheet(sheet.replace("border-radius: 6px", "border-radius: 0px"))

    def _fit_edition_button(self, btn: QPushButton) -> None:
        """Size the edition button to its text, up to EDITION_MAX_W; past that the
        name is cut at the end ("Digimon Battle: Deluxe Editi... ▾"), never the start."""
        _set = btn.setText

        def set_text(text, _set=_set, btn=btn):
            full = str(text)
            name, arrow = (full[:-2], " ▾") if full.endswith(" ▾") else (full, "")
            btn.ensurePolished()
            fm = btn.fontMetrics()
            pad = 24  # pill padding + border
            room = self.EDITION_MAX_W - pad - fm.horizontalAdvance(arrow)
            shown = fm.elidedText(name, Qt.TextElideMode.ElideRight, room) + arrow
            _set(shown)
            btn.setFixedWidth(max(90, min(self.EDITION_MAX_W, fm.horizontalAdvance(shown) + pad)))
            btn.setToolTip(name if shown != full else "Select game edition / package")

        btn.setText = set_text
        btn.setText(btn.text())

    EDITION_MAX_W = 220
    HERO_H = 132  # wide cover-art banner height (120-150px band)

    _PLATFORM_ORDER = ("windows", "linux", "macos", "android")
    _PLATFORM_LABELS = {"windows": "Windows", "linux": "Linux", "macos": "macOS", "android": "Android"}

    @staticmethod
    def _cs_norm_platform(platform) -> str:
        p = str(platform or "").lower()
        return "macos" if p == "macosx" else p

    def _cs_platform_hidden(self, platform: str) -> bool:
        if platform not in ("macos", "android"):
            return False
        attr = "_hide_macos" if platform == "macos" else "_hide_android"
        key = "hide_macos_depots" if platform == "macos" else "hide_android_depots"
        hide = getattr(self, attr, None)
        if hide is None:
            try:
                settings = getattr(self, "_settings", None)
                hide = settings.value(key, True, type=bool) if settings else True
            except Exception:
                hide = True
        return bool(hide) and not bool(getattr(self, "_show_hidden_depots", False))

    def _cs_platforms(self) -> List[str]:
        # Windows/Linux keep the classic availability logic (hide_* settings,
        # store oslist, depot scan) via get_available_platforms/_available_platforms.
        platforms = list(getattr(self, "_available_platforms", None) or [])
        if not platforms:
            try:
                from utils.edition_helpers import get_available_platforms

                platforms = get_available_platforms(self.depots, self.app_id, allow_network=False)
            except Exception:
                platforms = []
        found = {self._cs_norm_platform(p) for p in platforms if p}
        # macOS/Android are never reported by the helper above. Offer them only
        # when a specific depot is actually in the table and not hidden.
        try:
            from ui.dialogs.depot_selection.rules import is_bonus_or_media_depot

            # Only visible (normal-kind) rows count: hidden_depot rows behind
            # the classic expander must not conjure a platform pill - unless
            # the show-hidden setting puts those rows on screen anyway.
            show_hidden = bool(getattr(self, "_show_hidden_depots", False))
            table_ids = set()
            table = getattr(self, "table_widget", None)
            if table is not None:
                for r in range(table.rowCount()):
                    it = table.item(r, 0)
                    kind = str(it.data(R_KIND) or "") if it is not None else ""
                    if kind == "normal" or (show_hidden and kind == "hidden_depot"):
                        table_ids.add(str(it.data(ROLE) or ""))
            for did, data in (self.depots or {}).items():
                if not isinstance(data, dict) or (table_ids and str(did) not in table_ids):
                    continue
                if is_bonus_or_media_depot(data):
                    continue
                plats = platforms_for_depot(data)
                if (
                    "macos" in plats and "windows" not in plats and "linux" not in plats
                    and not self._cs_platform_hidden("macos")
                ):
                    found.add("macos")
                if (
                    "android" in plats and "windows" not in plats and "linux" not in plats
                    and not self._cs_platform_hidden("android")
                ):
                    found.add("android")
        except Exception as err:
            logger.warning("[DepotSelection] macOS/Android platform scan failed for app %s: %s", self.app_id, err)
        ordered = [p for p in self._PLATFORM_ORDER if p in found]
        return ordered or ["windows"]

    @staticmethod
    def _cs_depot_matches_platform(data: dict, platform: str, depot_id: str = "") -> bool:
        """Shared only when nothing names a platform; named rows must name `platform`.

        Delegates to utils.depot_platforms: the oslist (multi values and the
        macosx alias included) is authoritative, description/name tags are
        the fallback, and a depot naming nothing is shared. A depot with an
        empty oslist but a "[Windows]" description tag is a Windows depot,
        not a shared one. (`depot_id` kept for call compatibility.)
        """
        return depot_matches_platform(data, platform)

    def _cs_kind_counts_for_preset(self, kind: str) -> bool:
        """Preset-visible rows: normal rows, plus hidden rows when the
        show-hidden setting puts them on screen."""
        return kind == "normal" or (
            kind == "hidden_depot" and bool(getattr(self, "_show_hidden_depots", False))
        )

    def _cs_platform_wanted(self, platform: str):
        """Visible matching depot ids for macOS/Android, shared rows retained.

        Only selectable, unlocked, visible rows count: owned rows are
        excluded (no consent prompt, locks untouched by _apply_depot_checks),
        hidden rows (unless show-hidden puts them on screen) and bonus/media
        depots are left out, and add-on groups the user has not selected
        stay unselected.
        """
        from ui.dialogs.depot_selection.rules import is_bonus_or_media_depot

        table = getattr(self, "table_widget", None)
        wanted = set()
        for g in (getattr(self, "_groups", None) or {}).values():
            if g.key != str(self.app_id) and g.checked_count == 0:
                continue  # an unselected add-on is not switched on by accident
            for d in g.depots:
                if not d.selectable or d.tag in ("owned", "other OS"):
                    continue
                if table is not None and 0 <= d.row < table.rowCount():
                    kind_item = table.item(d.row, 0)
                    if kind_item is None or not self._cs_kind_counts_for_preset(str(kind_item.data(R_KIND) or "")):
                        continue  # hidden / missing / locked rows never match
                data = (self.depots or {}).get(d.depot_id)
                if data is None:
                    try:
                        data = (self.depots or {}).get(int(d.depot_id))
                    except (TypeError, ValueError):
                        data = None
                if not isinstance(data, dict) or is_bonus_or_media_depot(data):
                    continue
                if self._cs_depot_matches_platform(data, platform, d.depot_id):
                    wanted.add(str(d.depot_id))
        return wanted

    def _cs_sync_platform_active(self) -> None:
        """Highlight the platform whose preset the current selection matches.

        Recomputed on every refresh, so the highlight follows edition/branch
        picks and manual ticks instead of sticking to the first click.
        """
        buttons = getattr(self, "_platform_buttons", {}) or {}
        if not buttons or not getattr(self, "_groups", None):
            return
        table = getattr(self, "table_widget", None)
        universe, selected = set(), set()
        for g in self._groups.values():
            for d in g.depots:
                if not d.selectable or d.tag == "owned":
                    continue
                if table is not None and 0 <= d.row < table.rowCount():
                    kind_item = table.item(d.row, 0)
                    if kind_item is None or not self._cs_kind_counts_for_preset(str(kind_item.data(R_KIND) or "")):
                        continue
                universe.add(str(d.depot_id))
                if d.checked:
                    selected.add(str(d.depot_id))
        matches = []
        for plat in buttons:
            if plat in ("windows", "linux"):
                try:
                    from ui.dialogs.depot_selection import selection_policy

                    _op = getattr(self, "_operation", None)
                    _use_steam = not (
                        str(getattr(_op, "value", _op) or "").strip().lower() == "configure"
                        or str(getattr(_op, "name", "") or "").strip().lower() == "configure"
                    )
                    wanted = {
                        str(x) for x in selection_policy.recommended_depots(
                            self.app_id, self.depots, platform=plat, use_steam=_use_steam)
                    }
                except Exception as err:
                    logger.warning("[DepotSelection] platform preset recompute failed for %s: %s", plat, err)
                    continue
            else:
                wanted = self._cs_platform_wanted(plat)
            wanted &= universe
            if wanted and wanted == selected:
                matches.append(plat)
        self._cs_set_current_platform(matches[0] if matches else "")

    def _select_platform(self, platform: str) -> None:
        plat = self._cs_norm_platform(platform)
        if plat not in ("macos", "android"):
            # Existing Windows/Linux preset logic; a ticked OS-filtered
            # hidden depot keeps its tick instead of vanishing silently.
            super()._select_platform(plat, preserve_hidden_checked=True)
            self._cs_set_current_platform(plat)
            return
        # Rules map macOS/Android presets onto Windows, so never call them here.
        self._cs_set_current_platform(plat)
        self._user_interacted = True
        self._has_saved_selection = True
        self._apply_depot_checks(self._cs_platform_wanted(plat), preserve_hidden_checked=True)

    def _cs_set_current_platform(self, platform: str) -> None:
        plat = self._cs_norm_platform(platform)
        buttons = getattr(self, "_platform_buttons", {}) or {}
        self._current_platform = plat if plat in buttons else None
        for key, btn in buttons.items():
            btn.setChecked(key == self._current_platform)

    def _cs_clear_platform_active(self) -> None:
        self._current_platform = None
        for btn in (getattr(self, "_platform_buttons", {}) or {}).values():
            btn.setChecked(False)

    # ------------------------------------------- OS filtering + row metadata
    def _cs_filtered_from_content(self, d: Depot) -> bool:
        """Whether a depot stays off the content page (Advanced still lists it).

        Respecting the hide settings is the classic table's job - a macOS or
        Android-only depot lands there as a hidden_depot row - and the
        show-hidden setting puts those rows back on screen. The platform
        check additionally catches a mac/Android-only depot that reached the
        table as a normal row. When a platform preset is active, only depots
        for that platform (named or shared) stay visible, for Windows/Linux
        exactly as for macOS/Android. Shared (incl. Windows+Linux) depots
        are never filtered: they stay visible and selectable for either
        platform. Filtering is view-only: ticks are never touched here.
        """
        if bool(getattr(self, "_show_hidden_depots", False)):
            return False
        plats = tuple(d.platforms or ())
        active = self._cs_norm_platform(getattr(self, "_current_platform", ""))
        if active in self._PLATFORM_ORDER and plats != ALL_PLATFORMS and active not in plats:
            return True
        if d.kind == "hidden_depot":
            return True
        if plats and plats != ALL_PLATFORMS and "windows" not in plats and "linux" not in plats:
            if "macos" in plats and self._cs_platform_hidden("macos"):
                return True
            if "android" in plats and self._cs_platform_hidden("android"):
                return True
        return False

    def _cs_content_depots(self, depots) -> List[Depot]:
        return [d for d in depots if not self._cs_filtered_from_content(d)]

    def _cs_visible_group(self, g: Group) -> Group:
        return Group(g.key, g.name, g.category, self._cs_content_depots(g.depots), g.full_name)

    @staticmethod
    def _cs_clean_row_name(name: str) -> str:
        clean = re.sub(r"^(?:\s*\[[^\]]*\]\s*)+", "", str(name or "")).strip()
        return clean or str(name or "").strip()

    def _cs_platforms_text(self, plats) -> str:
        plats = tuple(plats or ())
        if plats == ALL_PLATFORMS:
            return "Shared (any platform)"
        if not plats:
            return "Unknown OS"
        return ", ".join(self._PLATFORM_LABELS.get(p, p.capitalize()) for p in plats)

    def _cs_os_badges(self, d: Depot) -> List[str]:
        """OS pill labels for a row; Other OS only when the platform is unknown."""
        if d.tag in ("license", "shared"):
            return []
        plats = tuple(d.platforms or ())
        if plats == ALL_PLATFORMS:
            return ["Shared"]
        if not plats:
            return ["Other OS"]
        return [self._PLATFORM_LABELS.get(p, p.capitalize()) for p in plats]

    def _cs_status_text(self, d: Depot) -> str:
        if d.tag == "owned":
            return "Steam Owned"
        if d.tag == "unreleased":
            return "Unreleased"
        if d.tag == "no key":
            return "No key / missing manifest"
        if d.tag == "license":
            return "DLC data (no depot content)"
        if d.kind == "hidden_depot":
            return f"Hidden depot ({self._cs_platforms_text(d.platforms)})"
        if d.tag == "shared":
            return "Shared redistributable"
        if not d.selectable:
            return "Not selectable"
        return "Selected" if d.checked else "Not selected"

    def _cs_depot_tooltip(self, d: Depot) -> str:
        lines = [
            f"Depot {d.depot_id}: {self._cs_clean_row_name(d.name) or d.name}",
            f"Status: {self._cs_status_text(d)}",
            f"Platform: {self._cs_platforms_text(d.platforms)}",
        ]
        if d.arch:
            lines.append(f"Architecture: {d.arch}")
        if d.language:
            lines.append(f"Language: {d.language}")
        if d.steamdeck:
            lines.append("Steam Deck: Yes")
        if d.size_text:
            lines.append(f"Size: {d.size_text}")
        if d.tooltip:
            lines.append(d.tooltip)
        return "\n".join(lines)

    def _cs_group_tooltip(self, g: Group) -> str:
        lines = [g.full_name or g.name]
        if not str(g.key).startswith("name:"):
            lines.append(f"App {g.key}")
        lines.append(f"Category: {CAT_HEADERS.get(g.category, 'Content')}")
        if g.selectable:
            lines.append(f"Status: {g.checked_count} of {len(g.selectable)} depots selected")
        else:
            lines.append(f"Status: {g.status}")
        for d in g.depots:
            bits = [f"Depot {d.depot_id}", self._cs_platforms_text(d.platforms), self._cs_status_text(d)]
            if d.arch:
                bits.append(d.arch)
            if d.language:
                bits.append(d.language)
            if d.steamdeck:
                bits.append("Steam Deck")
            if d.size_text:
                bits.append(d.size_text)
            lines.append(" — ".join(bits))
        return "\n".join(lines)

    def _cs_operation_label(self) -> str:
        if getattr(self, "_is_atom_mode", False):
            return "Register to AT0-M"
        return str(getattr(self, "_operation_label", "") or "Download").strip() or "Download"

    def _cs_summary_heading_text(self) -> str:
        if getattr(self, "_is_atom_mode", False):
            return "Your AT0-M registration"
        op = self._cs_operation_label()
        low = op.lower()
        if low == "download":
            return "Your download"
        if low == "apply changes":
            return "Your DLC selection" if getattr(self, "_dlc_only_mode", False) else "Your changes"
        return "Your " + op[0].lower() + op[1:]

    def _cs_build_platform_bar(self) -> QHBoxLayout:
        """Separate rounded platform presets above the list (no joined track).

        Each button is sized to its label (Windows included) so its text
        never clips; the checked preset takes the accent, focus draws a
        contrasting border (see the ``csPlatform`` stylesheet).
        """
        row = QHBoxLayout()
        row.setSpacing(8)
        row.setContentsMargins(0, 0, 0, 0)

        self._platform_buttons: Dict[str, QPushButton] = {}
        for platform in self._cs_platforms():
            label = self._PLATFORM_LABELS.get(platform, platform.capitalize())
            btn = QPushButton(label)
            btn.setObjectName("csPlatform")
            btn.setCheckable(True)
            btn.setFixedHeight(36)
            btn.ensurePolished()
            # 15px padding + 1px border per side, plus slack: the button can
            # never squeeze below its text.
            btn.setMinimumWidth(btn.fontMetrics().horizontalAdvance(label) + 36)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAutoDefault(False)
            btn.setToolTip(f"Select the depots Steam installs for {label} (keeps shared depots)")
            btn.setAccessibleName(f"{label} platform preset")
            btn.clicked.connect(lambda _c=False, p=platform: self._select_platform(p))
            self._platform_buttons[platform] = btn
            row.addWidget(btn, 0)
        default = self._cs_norm_platform(getattr(self, "_default_platform", ""))
        self._cs_set_current_platform(default if default in self._platform_buttons else next(iter(self._platform_buttons), "windows"))
        row.addStretch(1)  # left-aligned under the header, like the summary column edge
        return row

    def _cs_build_body(self) -> QWidget:
        body = QWidget()
        h = QHBoxLayout(body)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(14)

        stack = QStackedWidget()
        self._content_stack = stack

        # ------------------------------------------------ content groups
        content_page = QWidget()
        self._content_page = content_page
        cl = QVBoxLayout(content_page)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)

        # The filter lives full-width under the Add-ons heading (see
        # _add_section_heading, which reuses one heading widget so typing
        # never reparents it). Parked on this page until first built.
        self._filter_edit = QLineEdit()
        self._filter_edit.setObjectName("csFilter")
        self._filter_edit.setPlaceholderText("Filter add-ons…")
        self._filter_edit.setClearButtonEnabled(True)
        self._filter_edit.setFixedHeight(34)
        self._filter_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._filter_edit.setAccessibleName("Filter add-ons")
        self._filter_edit.textChanged.connect(self._on_filter)
        self._filter_edit.setVisible(False)
        self._addons_heading_widget = None
        self._addons_heading_item = None
        self._addons_heading_label = None
        self._filter_focus_state = None

        self._group_list = QListWidget()
        self._group_list.setObjectName("csGroupList")
        self._group_list.setAccessibleName("Content groups")
        self._group_list.setAccessibleDescription(
            "Base game and add-ons. Each row is a checkbox; click a group name to preview its depots."
        )
        self._group_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._group_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._group_list.itemClicked.connect(self._on_group_clicked)
        cl.addWidget(self._group_list, 1)
        stack.addWidget(content_page)

        # -------------------------------------------------- raw depot list
        raw_page = QWidget()
        rl = QVBoxLayout(raw_page)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._detail_title = _ElideLabel("Raw depot list", Qt.TextElideMode.ElideRight)
        self._detail_title.setObjectName("csSection")
        self._detail_sub = QLabel("")
        self._detail_sub.setObjectName("csSub")
        head.addWidget(self._detail_title, 1)
        head.addWidget(self._detail_sub, 0)
        rl.addLayout(head)

        t = QTableWidget(0, 3)
        t.setObjectName("csDepotTable")
        t.setAccessibleName("Raw depot list")
        t.setAccessibleDescription(
            "Every depot with its id, content, size and status. Checked rows are included in the download."
        )
        t.horizontalHeader().setVisible(False)
        t.verticalHeader().setVisible(False)
        t.setShowGrid(False)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        t.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        t.setWordWrap(False)
        t.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        hh = t.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        t.setColumnWidth(0, 92)
        t.setColumnWidth(2, 88)
        t.setItemDelegate(_HighlightDelegate(t))
        t.verticalHeader().setDefaultSectionSize(34)
        t.cellClicked.connect(self._on_depot_clicked)
        self._depot_table = t
        rl.addWidget(t, 1)
        stack.addWidget(raw_page)

        # Platform buttons below the header, above Base game, top-aligned
        # with the summary panel (both start at the top of this row). The
        # Advanced/Browse footer closes this column; its 16px bottom margin
        # matches the panel's, so the footer buttons and the panel's CTA
        # share a bottom edge while the panel itself runs to the row bottom.
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 16)
        left.setSpacing(8)
        left.addLayout(self._cs_build_platform_bar())
        left.addWidget(stack, 1)
        left.addLayout(self._cs_build_bottom_bar())
        h.addLayout(left, 3)

        h.addWidget(self._cs_build_summary_panel(), 0)
        self._body = body
        return body

    def _cs_build_summary_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("csPanel")
        panel.setMinimumWidth(272)
        panel.setMaximumWidth(340)
        panel.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._aside = panel

        v = QVBoxLayout(panel)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(5)

        # The whole block sits low and tight against the CTA: the stretch
        # goes above "Your download", not between the controls and the CTA.
        v.addStretch(1)

        heading = QLabel(self._cs_summary_heading_text())
        self._summary_heading = heading
        heading.setObjectName("csPanelTitle")
        v.addWidget(heading)

        self._summary = QLabel("0 B")
        self._summary.setObjectName("csBig")
        self._summary.setAccessibleName("Selected download size")
        v.addWidget(self._summary)
        self._summary_sub = QLabel("Nothing selected")
        self._summary_sub.setObjectName("csSub")
        self._summary_sub.setWordWrap(True)
        v.addWidget(self._summary_sub)
        self._summary_platform = QLabel("Platform: —")
        self._summary_platform.setObjectName("csSub")
        self._summary_platform.setWordWrap(True)
        self._summary_platform.setAccessibleName("Selected platform")
        v.addWidget(self._summary_platform)
        self._summary_sizes = QLabel("")
        self._summary_sizes.setObjectName("csSub")
        self._summary_sizes.setWordWrap(True)
        self._summary_sizes.setAccessibleName("Download estimate and additional disk space")
        v.addWidget(self._summary_sizes)

        branch_lbl = QLabel("Branch")
        branch_lbl.setObjectName("csLabel")
        v.addWidget(branch_lbl)
        combo = getattr(self, "branch_combo", None)
        branch_btn = getattr(self, "branch_btn", None)
        if combo is not None:
            combo.setFixedHeight(36)
            combo.setMinimumWidth(0)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            v.addWidget(combo)
        elif branch_btn is not None:
            _set = branch_btn.setText
            branch_btn.setText = lambda text, _s=_set: _s(str(text).split(":", 1)[-1].strip() or "public")
            branch_btn.setText(branch_btn.text())
            branch_btn.setFixedHeight(36)
            branch_btn.setMinimumWidth(0)
            branch_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            v.addWidget(branch_btn)

        install_lbl = QLabel("Install to")
        install_lbl.setObjectName("csLabel")
        if getattr(self, "show_storage", True):
            v.addWidget(install_lbl)
            if bool(getattr(self, "lock_storage", False)):
                locked_row = QHBoxLayout()
                locked_row.setContentsMargins(0, 0, 0, 0)
                self._cs_add_locked_storage(locked_row)
                v.addLayout(locked_row)
            else:
                from ui.widgets.modern_dropdown import ModernComboBox

                self._drive_combo = ModernComboBox(
                    elide_mode=Qt.TextElideMode.ElideMiddle
                )
                self._drive_combo.setFixedHeight(36)
                self._drive_combo.setMinimumWidth(0)
                self._drive_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                self._prev_drive_idx = 0
                self._fill_drive_combo()
                self._drive_combo.currentIndexChanged.connect(self._on_drive_changed)
                v.addWidget(self._drive_combo)

        self._cs_add_secondary_actions(v)

        dl = getattr(self, "download_btn", None)
        if dl is not None:
            v.addSpacing(4)
            dl.setAutoDefault(True)
            # Height stays with _cs_style_cta (40 by design); width policy
            # here guarantees the CTA spans the panel inner width.
            dl.setMinimumWidth(0)
            dl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            v.addWidget(dl)
        return panel

    def _cs_add_secondary_actions(self, layout: QVBoxLayout) -> None:
        """DLC-only actions (inject / AT0-M) stay one click away in the panel.

        Update checking and Verify & Repair live in Game Details (matching
        full ASSella-managed games), keeping this depot picker uncluttered.
        """
        if not getattr(self, "_dlc_only_mode", False):
            return
        hide_atom = bool(getattr(self, "_is_atom_mode", False)) or bool(getattr(self, "lock_dlc_only", False))
        for attr in ("inject_btn", "move_to_atom_btn"):
            if attr == "move_to_atom_btn" and hide_atom:
                continue
            btn = getattr(self, attr, None)
            if btn is None or btn.isHidden():
                continue
            btn.setFixedHeight(36)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.setAutoDefault(False)
            layout.addWidget(btn)

    def _cs_build_bottom_bar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.setContentsMargins(0, 0, 0, 0)

        # Always visible (outside the stack) so the raw list is never a dead end.
        self._advanced_btn = QPushButton("Advanced: raw depot list")
        self._advanced_btn.setObjectName("csPill")
        self._advanced_btn.setCheckable(True)
        self._advanced_btn.setFixedHeight(34)
        self._advanced_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._advanced_btn.setAutoDefault(False)
        self._advanced_btn.setAccessibleName("Show raw depot list")
        self._advanced_btn.setToolTip("Show every depot, including platform variants and locked rows")
        self._advanced_btn.toggled.connect(self._on_advanced_toggled)
        bar.addWidget(self._advanced_btn, 0)

        # File customisation stays put. For updates over an installed game the
        # install location is locked and the classic selector hides this too.
        if not bool(getattr(self, "lock_storage", False)):
            browse = next(
                (b for b in self.findChildren(QPushButton) if b.text().startswith("Browse Files")),
                None,
            )
            if browse is not None:
                browse.setText("Browse files")
                browse.setObjectName("csPill")
                browse.setStyleSheet("")
                browse.setFixedHeight(34)
                browse.setAutoDefault(False)
                browse.setAccessibleName("Browse files to customize this download")
                bar.addWidget(browse, 0)

        bar.addStretch(1)
        return bar

    # --------------------------------------------------------------- drives
    def _cs_add_locked_storage(self, bar: QHBoxLayout) -> None:
        """Show the installed game's location, greyed out and non-interactive.

        The classic selector already renders this state through
        :mod:`ui.dialogs.storage_lock`; the content view needs the same widget
        instead of a disabled drive picker, which still looked selectable.
        """
        from core.steam_helpers import is_path_in_steam_library
        from ui.dialogs.depot_selection import storage_targets
        from ui.dialogs.storage_lock import (
            create_locked_storage_button,
            resolve_locked_target,
        )

        target = resolve_locked_target(
            self.parent(),
            getattr(self, "app_id", ""),
            getattr(self, "preferred_library_path", ""),
            None,
            True,
        )
        if not target:
            unavailable = QPushButton("Install location unavailable")
            unavailable.setFixedHeight(36)
            unavailable.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            unavailable.setEnabled(False)
            unavailable.setToolTip("Could not determine the existing install location.")
            self._locked_storage_unavailable = unavailable
            bar.addWidget(unavailable, 1)
            return

        described = storage_targets.describe(target)
        btn = create_locked_storage_button(
            target,
            described.label,
            described.free,
            height=36,
            radius=12,
            accent_color=getattr(self, "accent_color", None),
        )
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._locked_storage_btn = btn
        self.selected_storage_path = target
        self.selected_is_standalone = not is_path_in_steam_library(target)
        bar.addWidget(btn, 1)

    def _sync_drive_tooltip(self, idx=None) -> None:
        """Closed-combo tooltip = full current item text (closed text elides)."""
        combo = getattr(self, "_drive_combo", None)
        if combo is None:
            return
        i = combo.currentIndex() if idx is None else idx
        tip = None
        if i is not None and i >= 0:
            tip = combo.itemData(i, Qt.ItemDataRole.ToolTipRole)
        combo.setToolTip(str(tip or combo.currentText() or ""))

    def _fill_drive_combo(self) -> None:
        from ui.dialogs.depot_selection import storage_targets
        from core.steam_helpers import is_path_in_steam_library
        combo = self._drive_combo
        combo.blockSignals(True)
        combo.clear()
        paths = list(getattr(self, "_storage_paths", None) or [])
        current = getattr(self, "selected_storage_path", None)
        locked = bool(getattr(self, "lock_storage", False)) or getattr(self, "_locked_storage_btn", None) is not None
        if current and current not in paths:
            paths.insert(0, current)
        for p in paths:
            try:
                t = storage_targets.describe(p)
                label = t.label or str(p)
                sub = f"{t.free} free · {p}" if getattr(t, "free", "") else str(p)
            except Exception:
                label, sub = str(p), str(p)
            combo.add_item(label, p, subtitle=sub)
            combo.setItemData(combo.count() - 1, sub, Qt.ItemDataRole.ToolTipRole)
        if not paths:
            combo.add_item("Default location", None)
        if not locked:
            combo.add_item(
                "Custom folder...",
                "__custom__",
                subtitle="Select a custom directory or external drive",
            )
        idx = combo.findData(current) if current else 0
        idx = max(idx, 0)
        combo.setCurrentIndex(idx)
        self._prev_drive_idx = idx
        if current:
            self.selected_is_standalone = not is_path_in_steam_library(current)
        combo.setEnabled(not locked)
        if locked:
            combo.setToolTip("Installed games keep their current location.")
        else:
            self._sync_drive_tooltip()
        combo.blockSignals(False)

    def _on_drive_changed(self, idx: int) -> None:
        from core.steam_helpers import is_path_in_steam_library
        from ui.dialogs.depot_selection import storage_targets
        combo = self._drive_combo
        path = combo.itemData(idx)
        self._sync_drive_tooltip(idx)
        if path == "__custom__":
            from ui.dialogs.themed_file_dialog import ThemedFileDialog
            from ui.dialogs.themed_message_box import ThemedMessageBox
            from utils.paths import is_valid_download_directory

            chosen_dir = ThemedFileDialog.getExistingDirectory(
                self, "Select Installation Directory / Steam Library"
            )
            if not chosen_dir:
                combo.blockSignals(True)
                combo.setCurrentIndex(getattr(self, "_prev_drive_idx", 0))
                combo.blockSignals(False)
                self._sync_drive_tooltip()
                return

            real_p = os.path.realpath(os.path.expanduser(chosen_dir))
            if not is_valid_download_directory(real_p):
                ThemedMessageBox.warning(
                    self,
                    "Invalid Location",
                    "System temporary directories (/tmp, AppImage mounts, etc.) cannot be used as a download location.",
                )
                combo.blockSignals(True)
                combo.setCurrentIndex(getattr(self, "_prev_drive_idx", 0))
                combo.blockSignals(False)
                self._sync_drive_tooltip()
                return

            self.selected_storage_path = real_p
            is_in_steam = is_path_in_steam_library(real_p)
            self.selected_is_standalone = not is_in_steam
            if is_in_steam:
                t = storage_targets.describe(real_p)
                c_label = t.label or str(real_p)
                c_sub = f"{t.free} free · {real_p}" if getattr(t, "free", "") else str(real_p)
            else:
                c_label = f"{os.path.basename(real_p) or 'Folder'} (Standalone)"
                c_sub = real_p

            combo.blockSignals(True)
            existing_idx = combo.findData(real_p)
            if existing_idx >= 0:
                combo.setCurrentIndex(existing_idx)
                self._prev_drive_idx = existing_idx
            else:
                custom_sentinel_idx = combo.findData("__custom__")
                insert_at = custom_sentinel_idx if custom_sentinel_idx >= 0 else combo.count()
                combo.insertItem(insert_at, c_label, real_p)
                combo.setItemSubtitle(insert_at, c_sub)
                combo.setItemData(insert_at, c_sub, Qt.ItemDataRole.ToolTipRole)
                combo.setCurrentIndex(insert_at)
                self._prev_drive_idx = insert_at
            combo.blockSignals(False)
            self._sync_drive_tooltip()
            return

        if not path:
            return
        self.selected_storage_path = path
        self.selected_is_standalone = not is_path_in_steam_library(path)
        self._prev_drive_idx = idx
        grp = getattr(self, "_storage_btn_group", None)
        if grp is not None:
            for b in grp.buttons():
                if b.property("storage_path") == path or b.toolTip() == path:
                    b.setChecked(True)

    # ---------------------------------------------------------------- model
    def _collect_groups(self) -> Dict[str, Group]:
        """Snapshot the classic table into plain rows; grouping itself is Qt-free."""
        from utils.depot_tag_helpers import extract_arch_code, extract_language_code

        t = self.table_widget
        size_col = t.columnCount() - 1
        depots = getattr(self, "depots", None) or {}
        missing_info = getattr(self, "missing_depots_info", None) or {}
        rows = []
        for row in range(t.rowCount()):
            it = t.item(row, 0)
            if it is None:
                continue
            cfg_item = t.item(row, 1)
            size_item = t.item(row, size_col)
            flags = it.flags()
            enabled = flags != Qt.ItemFlag.NoItemFlags and bool(flags & Qt.ItemFlag.ItemIsEnabled)
            depot_id = str(it.data(ROLE) or it.text() or "").strip()
            cfg_text = cfg_item.text() if cfg_item else ""
            data = depots.get(depot_id)
            if not isinstance(data, dict) and depot_id.isdigit():
                data = depots.get(int(depot_id))
            if not isinstance(data, dict):
                data = missing_info.get(depot_id)
            if not isinstance(data, dict):
                data = {"desc": cfg_text}
            rows.append(DepotRow(
                row=row,
                depot_id=depot_id,
                kind=str(it.data(R_KIND) or "normal"),
                owner=str(it.data(R_OWNER) or "").strip(),
                cfg=cfg_text,
                size_text=size_item.text() if size_item else "",
                owned=bool(it.data(R_OWNED)),
                enabled=enabled,
                checked=it.checkState() == Qt.CheckState.Checked,
                tooltip=(cfg_item.toolTip() if cfg_item else "") or it.toolTip(),
                platforms=platforms_for_depot(data),
                arch=extract_arch_code(data, cfg_text) or "",
                language=extract_language_code(data, cfg_text) or str(data.get("language") or "").strip(),
                steamdeck=is_steamdeck_depot(data) or bool(re.search(r"steam\s*deck|steamdeck|\[deck\]", cfg_text, re.I)),
            ))
        return group_depots(
            rows,
            str(self.app_id),
            catalog=getattr(self, "dlc_catalog", None),
            game_name=self.game_name,
            missing_info=getattr(self, "missing_depots_info", None),
        )

    # -------------------------------------------------------------- refresh
    def _refresh_view(self) -> None:
        if self._refreshing or not hasattr(self, "_group_list"):
            return
        if not hasattr(self, "_collapsed_cats"):
            self._collapsed_cats = set()  # add-ons are visible by default in this view
        self._refreshing = True
        try:
            self._groups = self._collect_groups()
            if self._current_group not in self._groups:
                self._current_group = None
            # Sync first: the active preset decides which rows the content
            # page shows, so it must be settled before the list is rebuilt.
            self._cs_sync_platform_active()
            self._filter_edit.setVisible(self._cs_filter_useful())
            self._fill_group_list()
            self._fill_depot_table()
            self._update_summary()
        finally:
            self._refreshing = False
        QTimer.singleShot(0, self._fit_height)

    def _has_addons(self) -> bool:
        base = str(self.app_id)
        return any(g.depots for key, g in self._groups.items() if key != base)

    def _cs_filter_useful(self) -> bool:
        """Filtering only helps with at least five actual add-on groups."""
        base = str(self.app_id)
        return sum(
            1 for key, g in self._groups.items()
            if key != base and self._cs_content_depots(g.depots)
        ) >= 5

    MAX_H = 640
    MIN_H = 520

    def _on_content_page_changed(self, _index: int) -> None:
        """Follow the visible page's scrollbar with the collapsing hero."""
        if not getattr(self, "_cover_ready", False):
            return
        self._bind_cover_scroll()
        self._sync_cover_from_scroll(animate=False)
        self._reposition_titlebar_overlay()
        QTimer.singleShot(0, self._fit_height)

    def closeEvent(self, event):
        self._unbind_cover_scroll()
        super().closeEvent(event)

    def _fit_height(self) -> None:
        """Size the window to its content, bounded to a compact 800x560-ish dialog.

        Stops adapting once the user resizes the window themselves.
        """
        if getattr(self, "_user_resized", False) or self.isMaximized() or not hasattr(self, "_body"):
            return
        # A collapsed hero reports a smaller chrome than the layout the window
        # was last sized for: re-fitting would shave 92px off the dialog itself
        # and only the hero should move on scroll. Never fit while collapsed.
        if getattr(self, "_cover_applying", False) or self.header_label.height() < self.HERO_H:
            return
        lst = self._group_list
        rows = sum(max(lst.sizeHintForRow(i), 1) for i in range(lst.count()))
        left = 8 + rows + 2 * lst.frameWidth() + 2 * lst.spacing() * lst.count() + 10
        chrome = self.height() - self._body.height()
        # The summary block sits low via the stretch above it; sizing the
        # window to the panel's minimum height would collapse that stretch
        # to ~0 when the panel drives the fit. Keep real breathing room.
        aside_needed = self._aside.sizeHint().height() + 56
        target = max(self.MIN_H, min(self.MAX_H, chrome + max(left, aside_needed) + 2))
        if abs(target - self.height()) > 2:
            self._fitting = True
            self.resize(self.width(), target)
            self._fitting = False

    def resizeEvent(self, event):
        super().resizeEvent(event)  # also repositions the titlebar overlay
        # The summary panel keeps its readable width while the depot content flexes.
        if hasattr(self, "_aside"):
            self._aside.setFixedWidth(max(272, min(340, int(self.width() * 0.34))))
        if getattr(self, "_hero_source_pixmap", None) is not None:
            # Width-dependent: both the rested banner and the collapsed crop
            # key on it, and a stale wide-scale/geometry would mis-crop.
            self._hero_applied_size = None
            self._cover_crop_cache = None
            QTimer.singleShot(0, self._cs_refresh_hero_pixmap)
            if getattr(self, "_cover_ready", False) and not getattr(self, "_cover_applying", False):
                QTimer.singleShot(0, lambda: self._sync_cover_from_scroll(animate=False))
        if (getattr(self, "_shown_once", False) and not getattr(self, "_fitting", False)
                and event.oldSize().height() > 0 and event.size().height() != event.oldSize().height()):
            self._user_resized = True

    # Hero + title block are the frameless drag surface (the title strip is
    # gone); child buttons/labels that accept the press keep their clicks.
    def _cs_drag_hit(self, pos) -> bool:
        for w in (getattr(self, "header_label", None), getattr(self, "_title_block", None)):
            if w is None or w.isHidden():
                continue
            top_left = w.mapTo(self, QPoint(0, 0))
            if top_left.x() <= pos.x() < top_left.x() + w.width() and top_left.y() <= pos.y() < top_left.y() + w.height():
                return True
        return False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._cs_drag_hit(event.position().toPoint()):
            self._drag_start_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            handle = self.windowHandle()
            if handle is not None:
                try:
                    handle.startSystemMove()
                except RuntimeError as err:
                    # Offscreen/no system move: mouseMoveEvent's manual move covers it.
                    logger.debug(f"[DepotSelection] startSystemMove unavailable, manual drag fallback: {err}")
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and hasattr(self, "_drag_start_pos"):
            if not self.isMaximized():
                self.move(event.globalPosition().toPoint() - self._drag_start_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._cs_drag_hit(event.position().toPoint()):
            if self.isMaximized():
                self.showNormal()
            else:
                self.showMaximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        # Bind the collapsing hero to the visible page once the widgets have
        # their real width/geometry (available=False while still hidden).
        self._bind_cover_scroll()
        self._sync_cover_from_scroll(animate=False)
        if not getattr(self, "_shown_once", False):
            self._shown_once = True
            QTimer.singleShot(0, self._fit_height)

    def _ordered_groups(self) -> List[Group]:
        return ordered_groups(self._groups, str(self.app_id), self._group_filter)

    def _add_separator(self) -> None:
        # Plain spacing between sections - no decorative rule line.
        sep = QListWidgetItem()
        sep.setFlags(Qt.ItemFlag.NoItemFlags)
        sep.setData(R_HEADER, True)
        sep.setSizeHint(QSize(0, 8))
        self._group_list.addItem(sep)

    ROW_CHECKBOX_SIZE = 22

    def _make_row_checkbox(self) -> QCheckBox:
        """Build a row checkbox that renders fully inside its own box.

        The application stylesheet gives every ``QCheckBox`` 4px padding around
        a 16px indicator plus a 1.5px border. A fixed 18x18 box therefore cut
        the indicator off - only its left edge fitted - which is what the
        "clipped checkbox" rows showed. Dropping the padding and giving the
        widget the indicator's real footprint keeps the rows compact without
        clipping.
        """
        cb = QCheckBox()
        accent = (getattr(self, "_cs_theme_tokens", {}) or {}).get(
            "accent", getattr(self, "accent_color", "#a1c9fd") or "#a1c9fd"
        )
        cb.setStyleSheet(
            "QCheckBox { padding: 0px; margin: 0px; spacing: 0px; background: transparent; }"
            f"QCheckBox:focus {{ border: 1px solid {accent}; border-radius: 5px; }}"
        )
        cb.setFixedSize(self.ROW_CHECKBOX_SIZE, self.ROW_CHECKBOX_SIZE)
        return cb

    def _row_style(self, checked: bool, *, muted: bool = False) -> str:
        # Borderless rows: tonal separation only, checked rows get an accent wash.
        t = self._cs_theme_tokens
        ac = QColor(t["accent"])
        if checked:
            bg = f"rgba({ac.red()}, {ac.green()}, {ac.blue()}, 0.14)"
            hover = f"rgba({ac.red()}, {ac.green()}, {ac.blue()}, 0.20)"
        elif muted:
            bg = f"rgba({t['overlay']}, 0.025)"
            hover = f"rgba({t['overlay']}, 0.05)"
        else:
            bg, hover = t["tint"], t["tint_hover"]
        return (
            f"QFrame#csRow {{ background: {bg}; border: none; border-radius: 12px; }}"
            f"QFrame#csRow:hover {{ background: {hover}; }}"
            "QLabel { background: transparent; }"
        )

    def _add_section_heading(self, text: str, select_all: bool = False) -> QListWidgetItem:
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setData(R_HEADER, True)

        if select_all and getattr(self, "_addons_heading_widget", None) is not None:
            # Reuse the one heading widget: the filter inside it is never
            # reparented per keystroke, so focus and caret survive typing.
            w = self._addons_heading_widget
            lbl = self._addons_heading_label
            lbl.setText(text)
            lbl.setAccessibleName(text)
            self._select_all_btn = self._addons_select_all_btn
            self._select_all_btn.setText("Clear" if self._all_addons_checked() else "Select all")
            item.setSizeHint(QSize(0, 80 if not self._filter_edit.isHidden() else 40))
            self._group_list.addItem(item)
            self._group_list.setItemWidget(item, w)
            self._addons_heading_item = item
            state = getattr(self, "_filter_focus_state", None)
            if state is not None and state[0] and not self._filter_edit.isHidden():
                self._filter_edit.setFocus()
                self._filter_edit.setCursorPosition(state[1])
                if state[3] > 0:
                    self._filter_edit.setSelection(state[2], state[3])
            return item

        if select_all:
            # Build the one reused heading widget: label + Select all on the
            # first row, the full-width filter field below it.
            item.setSizeHint(QSize(0, 80 if not self._filter_edit.isHidden() else 40))
            self._group_list.addItem(item)
            box = QWidget()
            box.setStyleSheet("background: transparent;")
            vlay = QVBoxLayout(box)
            vlay.setContentsMargins(4, 2, 4, 6)
            vlay.setSpacing(6)
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(8)
            lbl = QLabel(text)
            lbl.setObjectName("csSection")
            lbl.setAccessibleName(text)
            top.addWidget(lbl, 1, Qt.AlignmentFlag.AlignVCenter)
            btn = QPushButton("Clear" if self._all_addons_checked() else "Select all")
            btn.setObjectName("csPill")
            btn.setFixedHeight(30)
            btn.setAutoDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAccessibleName("Toggle every add-on")
            btn.clicked.connect(self._toggle_all_addons)
            self._select_all_btn = btn
            top.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
            vlay.addLayout(top)
            vlay.addWidget(self._filter_edit)
            self._addons_heading_widget = box
            self._addons_heading_item = item
            self._addons_heading_label = lbl
            self._addons_select_all_btn = btn
            self._group_list.setItemWidget(item, box)
            return item

        item.setSizeHint(QSize(0, 36))
        self._group_list.addItem(item)
        w = QWidget()
        w.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(4, 2, 4, 0)
        lay.setSpacing(8)
        lbl = QLabel(text)
        lbl.setObjectName("csSection")
        lbl.setAccessibleName(text)
        lay.addWidget(lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        self._group_list.setItemWidget(item, w)
        return item

    def _add_depot_row(self, d: Depot) -> QListWidgetItem:
        """One base-game depot: checkbox, name, depot id, size."""
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setData(R_HEADER, True)  # a row click never moves the group highlight
        item.setSizeHint(QSize(0, 56))
        self._group_list.addItem(item)

        w = QFrame()
        w.setObjectName("csRow")
        owned_muted = d.tag == "owned" and not d.checked
        w.setStyleSheet(self._row_style(d.checked, muted=owned_muted))
        lay = QHBoxLayout(w)
        lay.setContentsMargins(4, 4, 12, 4)
        lay.setSpacing(10)

        t = self._cs_theme_tokens
        tip = self._cs_depot_tooltip(d)
        display_name = self._cs_clean_row_name(d.name)
        cb = self._make_row_checkbox()
        cb.setChecked(d.checked)
        cb.setEnabled(d.selectable)
        cb.setAccessibleName(display_name)
        cb.setToolTip(tip)
        if d.selectable:
            cb.clicked.connect(lambda _c=False, row=d.row: self._click_depot_row(row))
        self._row_checkboxes[("depot", d.depot_id)] = cb
        lay.addWidget(cb, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(0)
        name = _ElideLabel(display_name, Qt.TextElideMode.ElideRight)
        name.setObjectName("csRowName")
        name.setToolTip(tip)
        if owned_muted:
            name.setStyleSheet(f"color: {t['faint']}; font-weight: 500;")
        col.addWidget(name)
        meta = [f"Depot {d.depot_id}"]
        if d.arch:
            meta.append(d.arch)
        if d.language:
            meta.append(d.language)
        if d.steamdeck:
            meta.append("Steam Deck")
        sub = _ElideLabel(" · ".join(meta), Qt.TextElideMode.ElideRight)
        sub.setObjectName("csRowSub")
        sub.setToolTip(tip)
        if owned_muted:
            sub.setStyleSheet(f"color: {t['faint']};")
        col.addWidget(sub)
        lay.addLayout(col, 1)

        surface = t["surface"]
        if d.tag in ("owned", "unreleased", "no key", "license", "shared"):
            pill = _tag(d.tag, surface)
            pill.setToolTip(tip)
            lay.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        for badge in self._cs_os_badges(d):
            key = "owned" if owned_muted else {"Windows": "windows", "Linux": "linux", "macOS": "macos",
                   "Android": "android", "Shared": "shared", "Other OS": "other OS"}.get(badge, badge.lower())
            pill = _tag(badge, surface, key=key)
            pill.setToolTip(tip)
            lay.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        if d.size_text:
            sz = QLabel(d.size_text)
            sz.setObjectName("csRowSize")
            sz.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if owned_muted:
                sz.setStyleSheet(f"color: {t['faint']};")
            lay.addWidget(sz, 0, Qt.AlignmentFlag.AlignVCenter)

        self._group_list.setItemWidget(item, w)
        return item

    def _click_depot_row(self, row: int) -> None:
        # The table's own handler: owned / missing / unreleased guards, edition
        # button turning "Custom", header totals, saved-selection flags.
        self._cs_clear_platform_active()
        self._click_source_row(row)
        self._schedule_refresh()

    def _add_category_header(self, cat: str, cat_groups: List[Group], collapsed: bool) -> None:
        hdr_item = QListWidgetItem()
        hdr_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        hdr_item.setData(R_HEADER, True)
        hdr_item.setData(ROLE, f"__cat__:{cat}")
        hdr_item.setSizeHint(QSize(0, 32))
        self._group_list.addItem(hdr_item)

        w = QWidget()
        w.setStyleSheet("background: transparent;")
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(8, 0, 8, 0)
        lay.setSpacing(8)

        sel_depots = [d for g in cat_groups for d in g.selectable]
        cb = self._make_row_checkbox()
        if sel_depots:
            checked_n = sum(1 for d in sel_depots if d.checked)
            cb.setTristate(True)
            cb.setCheckState(
                Qt.CheckState.Checked
                if checked_n == len(sel_depots)
                else (Qt.CheckState.PartiallyChecked if checked_n else Qt.CheckState.Unchecked)
            )
            cb.clicked.connect(lambda _c, c=cat, gs=list(cat_groups): self._toggle_category(c, gs))
        else:
            cb.setEnabled(False)
        lay.addWidget(cb, 0, Qt.AlignmentFlag.AlignVCenter)

        arrow = "▸" if collapsed else "▾"
        lbl = QLabel(f"{arrow}  {CAT_HEADERS[cat]} ({len(cat_groups)})")
        lbl.setStyleSheet(
            f"color: {self._cs_theme_tokens['muted']}; font-size: 8.5pt;"
            " font-weight: 600; background: transparent;"
        )
        lay.addWidget(lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._group_list.setItemWidget(hdr_item, w)

    def _fill_group_list(self) -> None:
        """Base game rows, then add-ons grouped by category (collapsible sections)."""
        lst = self._group_list
        scroll = lst.verticalScrollBar().value()
        # Detach the reused Add-ons heading (filter inside it) so clear()
        # cannot delete it; the filter's focus/caret are restored on reuse.
        _filter = getattr(self, "_filter_edit", None)
        if _filter is not None:
            _sel_start = _filter.selectionStart()
            _sel_len = len(_filter.selectedText()) if _sel_start >= 0 else 0
            self._filter_focus_state = (_filter.hasFocus(), _filter.cursorPosition(), _sel_start, _sel_len)
        _heading_item = getattr(self, "_addons_heading_item", None)
        if _heading_item is not None and lst.row(_heading_item) >= 0:
            lst.removeItemWidget(_heading_item)
            # Qt queues deletion on removal, but this heading is reused.
            QCoreApplication.removePostedEvents(self._addons_heading_widget, QEvent.Type.DeferredDelete.value)
            self._addons_heading_item = None
        lst.blockSignals(True)
        lst.clear()
        self._row_checkboxes: Dict[tuple, QCheckBox] = {}
        self._select_all_btn = None

        base_key = str(self.app_id)
        base = self._groups.get(base_key)
        if base is not None:
            # OS-filtered depots stay off the content page (see
            # _cs_filtered_from_content); Advanced lists every depot.
            visible_base = self._cs_content_depots(base.depots)
            if visible_base:
                self._add_section_heading("Base game")
                for depot in visible_base:
                    self._add_depot_row(depot)

        by_cat: Dict[str, List[Group]] = {}
        addons = [
            vg for g in self._ordered_groups() if g.key != base_key
            for vg in [self._cs_visible_group(g)] if vg.depots
        ]
        for g in addons:
            by_cat.setdefault(g.category, []).append(g)

        if addons or self._group_filter:
            self._add_section_heading(f"Add-ons ({len(addons)})", select_all=True)
            collapsed_set = getattr(self, "_collapsed_cats", set())
            filtering = bool(self._group_filter)
            # One add-on category needs no subheading under "Add-ons" (the
            # common case: a single DLC section). Keep headers only to tell
            # several categories apart.
            show_cat_headers = len(by_cat) > 1
            for cat in CAT_ORDER:
                cat_groups = by_cat.get(cat)
                if not cat_groups:
                    continue
                if show_cat_headers:
                    self._add_separator()
                    is_collapsed = (cat in collapsed_set) and not filtering
                    self._add_category_header(cat, cat_groups, is_collapsed)
                    if is_collapsed:
                        continue
                for g in cat_groups:
                    item = QListWidgetItem()
                    item.setData(ROLE, g.key)
                    item.setSizeHint(QSize(0, 58))
                    lst.addItem(item)
                    lst.setItemWidget(item, self._make_group_row(g))
                    if g.key == self._current_group:
                        lst.setCurrentItem(item)

        if lst.count() == 0:
            self._add_section_heading("No depots available")

        if self._current_group is not None:
            for i in range(lst.count()):
                item = lst.item(i)
                if item is not None and str(item.data(ROLE) or "") == self._current_group:
                    lst.setCurrentItem(item)
                    break
        lst.blockSignals(False)
        lst.verticalScrollBar().setValue(scroll)

    def _all_addons_checked(self) -> bool:
        sel = [
            d for key, g in self._groups.items() if key != str(self.app_id)
            for d in self._cs_content_depots(g.selectable)
        ]
        return bool(sel) and all(d.checked for d in sel)

    def _toggle_all_addons(self) -> None:
        """Select or clear every add-on group, with the same consent as one row."""
        groups = [g for key, g in self._groups.items() if key != str(self.app_id)]
        sel = [d for g in groups for d in self._cs_content_depots(g.selectable)]
        if not sel:
            return
        target = sum(1 for d in sel if d.checked) < len(sel)
        if target and any(d.tag == "owned" and not d.checked for d in sel):
            from ui.dialogs.themed_message_box import confirm_steam_owned_override
            if not confirm_steam_owned_override(self):
                self._fill_group_list()
                return
        self._cs_clear_platform_active()
        self._suppress_owned_confirm = True
        try:
            for d in sel:
                if d.checked != target:
                    self._click_source_row(d.row)
        finally:
            self._suppress_owned_confirm = False
        self._schedule_refresh()

    def _on_advanced_toggled(self, checked: bool) -> None:
        self._content_stack.setCurrentIndex(1 if checked else 0)
        self._advanced_btn.setText("Back to content" if checked else "Advanced: raw depot list")
        self._advanced_btn.setAccessibleName("Show content groups" if checked else "Show raw depot list")
        if checked:
            self._scroll_to_highlight = False

    def _make_group_row(self, g: Group) -> QWidget:
        w = QFrame()
        w.setObjectName("csRow")
        is_owned_muted = bool(g.depots) and all(d.tag == "owned" for d in g.depots) and g.checked_count == 0
        w.setStyleSheet(self._row_style(g.checked_count > 0, muted=is_owned_muted))
        lay = QHBoxLayout(w)
        lay.setContentsMargins(4, 4, 12, 4)
        lay.setSpacing(10)
        cb = self._make_row_checkbox()
        sel = g.selectable
        if sel:
            n = g.checked_count
            cb.setTristate(True)
            cb.setCheckState(
                Qt.CheckState.Checked if n == len(sel) else (Qt.CheckState.PartiallyChecked if n else Qt.CheckState.Unchecked)
            )
            cb.clicked.connect(lambda _c, key=g.key: self._toggle_group(key))
            cb.setAccessibleName(g.name)
            self._row_checkboxes[("group", g.key)] = cb
        else:
            cb.setChecked(g.status == "owned")
            cb.setEnabled(False)
        lay.addWidget(cb, 0, Qt.AlignmentFlag.AlignVCenter)

        t = self._cs_theme_tokens
        col = QVBoxLayout()
        col.setSpacing(0)
        name = _ElideLabel(g.name, Qt.TextElideMode.ElideRight)
        group_tip = self._cs_group_tooltip(g)
        name.setToolTip(group_tip)
        name.setObjectName("csRowName")
        if is_owned_muted:
            name.setStyleSheet(f"color: {t['faint']}; font-weight: 500;")
        col.addWidget(name)
        count = len(g.depots)
        specific: List[str] = []
        unknown_os = False
        for d in g.depots:
            if d.tag == "license":
                continue
            plats = tuple(d.platforms or ())
            if not plats:
                unknown_os = True
            elif plats != ALL_PLATFORMS:
                for p in plats:
                    if p not in specific:
                        specific.append(p)
        sub_parts = [
            CAT_HEADERS.get(g.category, 'Content'),
            f"{count} depot{'s' if count != 1 else ''}",
        ]
        if specific:
            sub_parts.append(" + ".join(self._PLATFORM_LABELS.get(p, p.capitalize()) for p in specific))
        elif unknown_os:
            sub_parts.append("Unknown OS")
        elif g.depots:
            sub_parts.append("Shared")
        for field_name in ("arch", "language"):
            values = {getattr(d, field_name) for d in g.depots if getattr(d, field_name)}
            if len(values) == 1:
                sub_parts.append(next(iter(values)))
        if any(d.steamdeck for d in g.depots):
            sub_parts.append("Steam Deck")
        sub = _ElideLabel(" · ".join(sub_parts), Qt.TextElideMode.ElideRight)
        sub.setObjectName("csRowSub")
        sub.setToolTip(group_tip)
        if is_owned_muted:
            sub.setStyleSheet(f"color: {t['faint']};")
        col.addWidget(sub)
        lay.addLayout(col, 1)

        surface = t["surface"]
        for p in specific:
            pill_key = "owned" if is_owned_muted else p
            pill = _tag(self._PLATFORM_LABELS.get(p, p.capitalize()), surface, key=pill_key)
            pill.setToolTip(group_tip)
            lay.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        if unknown_os and not specific:
            pill = _tag("Other OS", surface, key="owned" if is_owned_muted else "other OS")
            pill.setToolTip(group_tip)
            lay.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        if sel:
            if all(d.tag == "owned" for d in g.depots):
                lay.addWidget(_tag("owned", surface), 0, Qt.AlignmentFlag.AlignVCenter)
            elif all(d.tag == "license" for d in g.depots):
                lay.addWidget(_tag("DlcData", surface, key="license"), 0, Qt.AlignmentFlag.AlignVCenter)
            total = g.picked_size or g.total_size
            if total >= 1_000_000:  # sub-MB entries are license stubs, not downloads
                sz = QLabel(_fmt_size(total))
                sz.setObjectName("csRowSize")
                sz.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if is_owned_muted:
                    sz.setStyleSheet(f"color: {t['faint']};")
                lay.addWidget(sz, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            lay.addWidget(_tag(g.status, surface), 0, Qt.AlignmentFlag.AlignVCenter)
        return w

    def _ordered_depots(self) -> List[tuple]:
        """Every depot, grouped in content-list order: [(group_key, depot), ...]."""
        return ordered_depots(self._groups, str(self.app_id), self._group_filter)

    def _fill_depot_table(self) -> None:
        tbl = self._depot_table
        scroll = tbl.verticalScrollBar().value()
        rows = self._ordered_depots()
        hl_key = self._current_group
        ac = QColor(getattr(self, "accent_color", "#a1c9fd"))
        hl_bg = QColor(ac.red(), ac.green(), ac.blue(), 46)

        sel = [d for _k, d in rows if d.selectable]
        picked = [d for d in sel if d.checked and d.tag != "license"]
        group = self._groups.get(hl_key) if hl_key else None
        self._detail_title.setFullText(group.name if group is not None else "All depots")
        self._detail_sub.setText(
            f"{len(picked)} of {len(sel)} depot{'s' if len(sel) != 1 else ''} · {_fmt_size(sum(d.size for d in picked))}"
        )
        t = self._cs_theme_tokens

        tbl.setRowCount(0)
        tbl.setRowCount(len(rows))
        first_hl = -1
        for r, (key, d) in enumerate(rows):
            lit = hl_key is not None and key == hl_key
            if lit and first_hl < 0:
                first_hl = r
            src_item = self.table_widget.item(d.row, 1) if 0 <= d.row < self.table_widget.rowCount() else None
            icon = src_item.icon() if src_item is not None else QIcon()
            id_item = QTableWidgetItem(d.depot_id)
            id_item.setFlags(Qt.ItemFlag.ItemIsEnabled | (Qt.ItemFlag.ItemIsUserCheckable if d.selectable else Qt.ItemFlag.NoItemFlags))
            id_item.setCheckState(Qt.CheckState.Checked if d.checked else Qt.CheckState.Unchecked)
            id_item.setData(ROLE, d.row)
            owned_muted = d.tag == "owned" and not d.checked
            id_item.setForeground(QColor(t["faint"] if owned_muted else t["muted"]))
            name_item = QTableWidgetItem(d.name)
            name_item.setForeground(QColor(t["faint"] if owned_muted else t["ink"]))
            if not icon.isNull():
                name_item.setIcon(icon)
            name_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            size_item = QTableWidgetItem(d.size_text)
            size_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            size_item.setForeground(QColor(t["faint"] if owned_muted else t["muted"]))
            tip = self._cs_depot_tooltip(d)
            for itm in (id_item, name_item, size_item):
                itm.setToolTip(tip)
                if lit:
                    itm.setBackground(hl_bg)
            tbl.setItem(r, 0, id_item)
            tbl.setItem(r, 1, name_item)
            tbl.setItem(r, 2, size_item)
            badges = self._cs_os_badges(d)
            if d.tag or badges or not d.selectable:
                # Name + tag pill in one cell (and greyed text for locked rows; the
                # app stylesheet colours table items, so this uses labels).
                holder = QWidget()
                holder.setStyleSheet("background: transparent;")
                hl = QHBoxLayout(holder)
                hl.setContentsMargins(4, 0, 6, 0)
                hl.setSpacing(6)
                if not icon.isNull():
                    ic = QLabel()
                    ic.setPixmap(icon.pixmap(QSize(46, 14)))
                    ic.setFixedWidth(ic.pixmap().width() // max(1, int(ic.devicePixelRatioF())) + 2)
                    hl.addWidget(ic, 0, Qt.AlignmentFlag.AlignVCenter)
                lbl = _ElideLabel(self._cs_clean_row_name(d.name), Qt.TextElideMode.ElideMiddle)
                lbl.setToolTip(tip)
                row_ink = t["faint"] if owned_muted else (t["ink"] if d.selectable else t["muted"])
                lbl.setStyleSheet(f"color: {row_ink}; background: transparent;")
                hl.addWidget(lbl, 1, Qt.AlignmentFlag.AlignVCenter)
                if d.tag in ("owned", "unreleased", "no key", "license", "shared"):
                    pill = _tag(d.tag, t["surface"])
                    pill.setToolTip(tip)
                    hl.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
                for badge in badges:
                    key = "owned" if owned_muted else {"Windows": "windows", "Linux": "linux", "macOS": "macos",
                           "Android": "android", "Shared": "shared", "Other OS": "other OS"}.get(badge, badge.lower())
                    pill = _tag(badge, t["surface"], key=key)
                    pill.setToolTip(tip)
                    hl.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
                name_item.setText("")
                name_item.setIcon(QIcon())
                tbl.setCellWidget(r, 1, holder)
        tbl.verticalScrollBar().setValue(scroll)
        if self._scroll_to_highlight and first_hl >= 0:
            self._scroll_to_highlight = False
            QTimer.singleShot(0, lambda r=first_hl: self._depot_table.scrollToItem(
                self._depot_table.item(r, 0), QAbstractItemView.ScrollHint.PositionAtTop))

    @staticmethod
    def _cs_as_int(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _cs_size_estimates(self, picked_ids) -> Tuple[Optional[int], Optional[int]]:
        """(download estimate, additional disk) for picked depots, or None each.

        Only sizes the depot record actually carries are used: the manifest
        branch entry's ``download`` / ``size``, else ``maxsize`` / ``size``.
        A depot without a recorded value makes that figure unknown (None) -
        never a partial sum dressed up as a total.
        """
        picked_ids = [str(d) for d in picked_ids]
        if not picked_ids:
            return None, None
        branch = str(getattr(self, "branch", "") or "public")
        depots = getattr(self, "depots", None) or {}
        download_total = 0
        disk_total = 0
        download_known = True
        disk_known = True
        for did in picked_ids:
            data = depots.get(did)
            if not isinstance(data, dict) and did.isdigit():
                data = depots.get(int(did))
            if not isinstance(data, dict):
                data = {}
            manifests = data.get("manifests") if isinstance(data.get("manifests"), dict) else {}
            entry = manifests.get(branch) or manifests.get("public") or {}
            if not isinstance(entry, dict):
                entry = {}
            download = self._cs_as_int(entry.get("download")) or self._cs_as_int(data.get("download"))
            disk = (
                self._cs_as_int(entry.get("size"))
                or self._cs_as_int(data.get("maxsize"))
                or self._cs_as_int(data.get("size"))
            )
            if download:
                download_total += download
            else:
                download_known = False
            if disk:
                disk_total += disk
            else:
                disk_known = False
        return (
            download_total if download_known else None,
            disk_total if disk_known else None,
        )

    def _cs_summary_platform_text(self, picked) -> str:
        specific: List[str] = []
        unknown = False
        for d in picked:
            plats = tuple(d.platforms or ())
            if not plats:
                unknown = True
            elif plats != ALL_PLATFORMS:
                for p in plats:
                    if p not in specific:
                        specific.append(p)
        if specific:
            text = " + ".join(self._PLATFORM_LABELS.get(p, p.capitalize()) for p in specific)
            if unknown:
                text += " + unknown OS"
            return text
        if unknown:
            return "Unknown OS"
        if picked:
            return "Shared"
        current = self._cs_norm_platform(getattr(self, "_current_platform", ""))
        return self._PLATFORM_LABELS.get(current, current.capitalize()) if current else "—"

    def _update_summary(self) -> None:
        summary = getattr(self, "_summary", None)
        if summary is None:
            return
        heading = getattr(self, "_summary_heading", None)
        if heading is not None:
            heading.setText(self._cs_summary_heading_text())
        picked = [
            d for g in self._groups.values() for d in g.depots
            if d.checked and d.selectable and d.tag != "license"
        ]
        total_bytes = sum(d.size for d in picked)
        if picked and total_bytes == 0:
            summary.setText("Unknown size")
            summary.setToolTip("Steam metadata does not report a download size for the selected depot(s).")
        else:
            summary.setText(_fmt_size(total_bytes))
            summary.setToolTip("")
        sub = getattr(self, "_summary_sub", None)
        if sub is not None:
            n = len(picked)
            text = f"{n} depot{'s' if n != 1 else ''} selected" if n else "Nothing selected"
            hidden_n = sum(1 for d in picked if self._cs_filtered_from_content(d))
            if hidden_n:
                text += f" · {hidden_n} hidden by OS filter"
            sub.setText(text)
        platform_lbl = getattr(self, "_summary_platform", None)
        if platform_lbl is not None:
            platform_lbl.setText(f"Platform: {self._cs_summary_platform_text(picked)}")
        sizes_lbl = getattr(self, "_summary_sizes", None)
        if sizes_lbl is not None:
            download, disk = self._cs_size_estimates([d.depot_id for d in picked])
            download_text = _fmt_size(download) if download is not None else "unknown"
            disk_text = _fmt_size(disk) if disk is not None else "unknown"
            sizes_lbl.setText(f"Download est.: {download_text} · Additional disk: {disk_text}")

    # -------------------------------------------------------- interactions
    def _on_filter(self, text: str) -> None:
        self._group_filter = text.strip()
        # Rebuilding every group row per keystroke is fine for a dozen DLCs and
        # visibly janky for a 200-row one, so reuse the shared 30ms coalescer.
        self._schedule_refresh()

    def _toggle_category(self, cat: str, cat_groups: List[Group]) -> None:
        sel = [d for g in cat_groups for d in self._cs_content_depots(g.selectable)]
        if not sel:
            return
        target = sum(1 for d in sel if d.checked) < len(sel)
        if target and any(d.tag == "owned" and not d.checked for d in sel):
            from ui.dialogs.themed_message_box import confirm_steam_owned_override
            if not confirm_steam_owned_override(self):
                self._fill_group_list()
                return
        self._cs_clear_platform_active()
        self._suppress_owned_confirm = True
        try:
            for d in sel:
                if d.checked != target:
                    self._click_source_row(d.row)
        finally:
            self._suppress_owned_confirm = False
        self._schedule_refresh()

    def _on_group_clicked(self, item: Optional[QListWidgetItem]) -> None:
        """Highlight the depots a content group controls; clicking a category header expands/collapses it."""
        if item is None:
            return
        role_val = str(item.data(ROLE) or "")
        if role_val.startswith("__cat__:"):
            cat = role_val.split(":", 1)[1]
            collapsed = getattr(self, "_collapsed_cats", None)
            if collapsed is None:
                collapsed = set()
                self._collapsed_cats = collapsed
            if cat in collapsed:
                collapsed.remove(cat)
            else:
                collapsed.add(cat)
            self._fill_group_list()
            QTimer.singleShot(0, self._fit_height)
            return
        if item.data(R_HEADER):
            return
        key = role_val
        self._current_group = None if key == self._current_group else key
        self._scroll_to_highlight = self._current_group is not None
        self._fill_depot_table()

    def _click_source_row(self, row: int) -> None:
        # The table's own handler: owned / missing / unreleased guards, edition
        # button turning "Custom", header totals, saved-selection flags.
        self.on_depot_cell_clicked(row, 0)

    def _on_depot_clicked(self, r: int, _c: int) -> None:
        item = self._depot_table.item(r, 0)
        if item is None or not (item.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return
        self._cs_clear_platform_active()
        self._click_source_row(int(item.data(ROLE)))
        self._schedule_refresh()

    def _toggle_group(self, key: str) -> None:
        g = self._groups.get(key)
        if g is None:
            return
        sel = self._cs_content_depots(g.selectable)
        if not sel:
            return
        target = sum(1 for d in sel if d.checked) < len(sel)
        if target and any(d.tag == "owned" and not d.checked for d in sel):
            from ui.dialogs.themed_message_box import confirm_steam_owned_override
            if not confirm_steam_owned_override(self):
                self._fill_group_list()
                return
        self._cs_clear_platform_active()
        self._suppress_owned_confirm = True
        try:
            for d in sel:
                if d.checked != target:
                    self._click_source_row(d.row)
        finally:
            self._suppress_owned_confirm = False
        if self._current_group != key:
            self._current_group = key
            self._scroll_to_highlight = True
        self._schedule_refresh()


__all__ = ["ContentDepotSelectionDialog"]
