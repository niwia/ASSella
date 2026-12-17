"""
Modern Game Details Dialog (V2) with modular tab architecture.
Provides an integrated interface for Game Info, SteamDB Builds / Rollback,
DRM & Tools, Steam Workshop Mods, and SLSsteam Ownership Tickets.
"""

import logging
from typing import List

from PyQt6 import sip
from PyQt6.QtCore import Qt, pyqtSignal, pyqtSlot, QTimer, QSize
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import (
    QSizePolicy,
    QDialog,
    QHBoxLayout,
    QVBoxLayout,
    QPushButton,
    QFrame,
    QStackedWidget,
    QWidget,
)

from utils.settings import get_settings
from core.steamdb_scraper import SteamDBBuildsCache, SteamDBScraper

# Re-export reusable widgets for backward compatibility
from ui.dialogs.game_details.widgets import (
    SwitchToggle,
    CenteredComboBox,
    HeroBanner,
    MaterialTile,
)

from ui.dialogs.game_details.window_style import (
    DialogTitleBar,
    adapt_child_stylesheets,
    apply_titlebar_overlay,
    build_stylesheet,
    ink_on,
    position_titlebar_overlay,
)

from ui.dialogs.game_details.hero_header import (
    load_hero_image,
    init_hero_v2,
    init_hero_legacy,
    apply_name_title_display,
    update_title,
    thin_line,
    section_title,
    format_time_diff,
    get_manifest_age,
    get_lua_age,
    get_last_checked,
)

from ui.dialogs.game_details.info_tab import (
    init_info_tab,
    load_branches_immediate,
    load_branches_async,
    silent_refresh_branches,
    on_branches_loaded,
    on_branch_combo_changed,
    update_validate_button,
    on_validate_btn_clicked,
    get_available_depots,
    on_manual_rollback_clicked,
    on_steamdb_history_clicked,
    trigger_rollback_job,
    on_manifest_fetch_completed,
    do_package_and_submit_manual_job,
    build_uninstall_panel,
    do_standard_uninstall,
    toggle_uninstall_panel,
    uninstall_scroll_to_bottom,
    do_dlc_uninstall,
    on_dlc_only_toggled,
    update_eos_btn_state,
    on_netsock_btn_clicked,
    on_eos_btn_clicked,
    init_slsonline_logic,
    on_status_btn_clicked,
    update_status_ui,
    on_status_changed,
    on_pin_build_toggled,
    reconstruct_manifests_from_depotcache,
    get_installed_buildid,
)

from ui.dialogs.game_details.builds_tab import (
    init_builds_tab,
    fetch_steamdb_builds_async,
    on_builds_loaded,
    on_builds_error,
    populate_builds_cards,
    on_build_card_clicked,
    on_build_depots_loaded,
    on_build_depots_error,
    on_builds_download_clicked,
)

from ui.dialogs.game_details.tools_tab import (
    init_tools_tab,
    refresh_drm_emulation_state,
    update_depot_label,
    refresh_dlcdata_btn_text,
    handle_move_dlc_to_dlcdata,
)

from ui.dialogs.game_details.shsah_reborn import (
    init_achievements_tab,
    ensure_achievements_loaded,
)

from ui.dialogs.game_details.workshop_tab import (
    init_workshop_tab,
    scan_workshop_mods_async,
    on_workshop_mods_scanned,
    delete_workshop_item_dialog,
    update_workshop_items,
)

from ui.dialogs.game_details.tickets_tab import (
    init_tickets_tab,
    handle_ticket_file_import,
    handle_ticket_text_import,
    verify_ticket_status_dialog,
    paste_and_import_ticket,
    export_installed_ticket,
    delete_installed_ticket,
)
from ui.dialogs.game_details.luafix_tab import init_luafix_tab
from ui.dialogs.game_details.cover_scroll import CoverScrollMixin
from ui.dialogs.game_details.tabs import details_tabs

logger = logging.getLogger(__name__)


class GameDetailsDialogV2(CoverScrollMixin, QDialog):
    branches_loaded = pyqtSignal(dict)
    builds_loaded = pyqtSignal(list)
    builds_error = pyqtSignal(str)
    build_depots_loaded = pyqtSignal(str, dict)
    build_depots_error = pyqtSignal(str)
    workshop_check_finished = pyqtSignal(bool)
    luafix_check_finished = pyqtSignal(bool, object)
    manifest_fetch_completed = pyqtSignal(str, str, str, str, str, str, object)

    # Rollback toggle: set False to use the old 65px hero layout
    USE_V2_HERO = True

    def __init__(self, parent, game_data, *, extra_tabs=()):
        super().__init__(parent)
        self.parent_window = parent
        if parent is None or not hasattr(parent, "_fetch_game_manifest"):
            from ui.dialogs.gamelibrary import GameLibraryDialog
            self._library_delegate = GameLibraryDialog(parent)
            self.parent_window = self._library_delegate
            self._library_delegate._details_dialog = self
        else:
            self._library_delegate = None
        self.game_data = game_data
        # Per-instance extra tabs only; never shared between dialogs.
        self._extra_tabs = tuple(extra_tabs)
        self.appid = str(game_data.get("appid") or game_data.get("app_id") or "0")
        self.settings = get_settings()
        # Resolve capabilities from the record, never from the library tab:
        # this dialog also opens from the updates panel and terminal.
        from utils.game_modes import resolve_game_tier

        self._game_tier = resolve_game_tier(game_data)
        self._active_fetchers = {}
        self.branches_loaded.connect(self._on_branches_loaded)

        # SteamDB Builds Cache and Scraper
        self.builds_cache = SteamDBBuildsCache()
        self.steamdb_scraper = SteamDBScraper()
        self._cached_build_depots = {}
        # Lazy-page state: hidden tabs stay empty holders until first selected
        # (see _setup_ui/_ensure_page_built). _cached_builds stays None until
        # the Builds tab first reads the cache in _ensure_builds_loaded.
        self._lazy_pages = {}
        self._building_page_index = None
        self._cached_builds = None
        self._cache_age = -1
        self._builds_fetch_requested = False
        self._init_cover_state()
        self.builds_loaded.connect(self._on_builds_loaded)
        self.builds_error.connect(self._on_builds_error)
        self.build_depots_loaded.connect(self._on_build_depots_loaded)
        self.build_depots_error.connect(self._on_build_depots_error)
        self.workshop_check_finished.connect(self._on_workshop_check_finished)
        self.luafix_check_finished.connect(self._on_luafix_check_finished)
        self.manifest_fetch_completed.connect(self._on_manifest_fetch_completed)

        self._user_theme_accent = getattr(parent, "accent_color", "#a1c9fd")
        self.background_color = getattr(parent, "background_color", "#111318")

        if self.settings.value("enable_adaptive_game_theming", False, type=bool):
            from utils.color_utils import get_cached_thumbnail_color
            cached_col = get_cached_thumbnail_color(str(self.appid))
            if cached_col and cached_col.isValid():
                self.accent_color = cached_col.name()
            else:
                self.accent_color = self._user_theme_accent
        else:
            self.accent_color = self._user_theme_accent

        self.setWindowTitle(f"{game_data.get('game_name', 'Game')} — Details")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setMinimumSize(560, 360)
        self.resize(800, 560)
        self.setModal(True)

        # Workshop tab showability (local settings conditions; refined in _setup_ui)
        self._has_workshop = False

        self._apply_stylesheet()
        self._setup_ui()

        from core.ratings import subscribe_ratings
        subscribe_ratings(self._on_rating_updated)

        # Deferred to first selection of their tab: workshop availability/scan,
        # the lua.tools fixes fetch, the SteamDB builds cache read, the solver
        # probe, and every hidden page build (see _switch_tab/_ensure_*_loaded).
        # Tab-button visibility uses local settings/auth state only.

        if self.parent():
            from ui.dialogs.dialog_raiser import DialogRaiser
            DialogRaiser(self.parent(), self)

        # Hook up main progress bar
        main_win = parent.main_window if hasattr(parent, "main_window") else None
        if main_win and hasattr(main_win, "progress_bar"):
            main_win.progress_bar.valueChanged.connect(self._on_main_progress_changed)

    def _is_atom_game(self) -> bool:
        if (
            self.game_data.get("is_atom")
            or self.game_data.get("is_vapor")
            or self.game_data.get("is_plugin_game")
            or self.game_data.get("update_status") in ("vapor", "at0m", "at0-m")
            or self.game_data.get("source") in ("Vapor", "at0-m", "AT0-M", "plugin_native")
        ):
            return True
        try:
            from utils.plugin_games import is_plugin_game
            if is_plugin_game(self.appid):
                return True
        except Exception as e:
            logger.debug(f"[GameDetails] is_plugin_game check: {e}")
        return False

    # ── Per-tab height: Info is short, the other tabs get the full window ──
    FULL_HEIGHT = 560

    def showEvent(self, event):
        super().showEvent(event)
        apply_titlebar_overlay(self)

        def _load_logo() -> None:
            # A quick close can outlive this timer; the widget is then gone.
            if not sip.isdeleted(self):
                from ui.dialogs.game_details.hero_header import load_title_logo
                load_title_logo(self)

        def _fit() -> None:
            if not sip.isdeleted(self):
                self._fit_height_for_tab(self.stacked.currentIndex(), animate=False)

        if not getattr(self, "_logo_scheduled", False):
            # After the page has drawn, so a network lookup never delays opening it.
            self._logo_scheduled = True
            QTimer.singleShot(400, _load_logo)

        if not getattr(self, "_fitted_once", False):
            self._fitted_once = True
            self._full_height = max(self.height(), self.FULL_HEIGHT)
            # showEvent runs before the window is mapped: fitting here means
            # the window first appears at the fitted size, not the full one.
            if self.layout() is not None:
                self.layout().activate()
            self._fit_height_for_tab(self.stacked.currentIndex(), animate=False)
            # Fit now, and again once late content (branches, EOS, badges) has
            # settled; the window manager may also resize the window on map.
            for delay in (300, 1200):
                QTimer.singleShot(delay, _fit)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A manual resize (dragging the frame) turns the automatic sizing off.
        if getattr(self, "_fitted_once", False) and not getattr(self, "_auto_resizing", False) \
                and event.oldSize().height() > 0 and event.size().height() != event.oldSize().height():
            self._user_sized = True
        if getattr(self, "_cover_title_fallback", False):
            apply_name_title_display(self)  # re-elide to the new label width
        position_titlebar_overlay(self)

    def _tab_target_height(self, index: int) -> int:
        inner = None
        if index == 0:
            inner = getattr(self, "_info_inner", None)
        elif hasattr(self, "_tickets_tab_index") and index == self._tickets_tab_index:
            inner = getattr(self, "_tickets_inner", None)

        if inner is None:
            return self._full_height
        content_h = inner.layout().sizeHint().height() if inner.layout() else inner.sizeHint().height()
        chrome = self.height() - self.stacked.height()
        # A collapsed cover must not shrink the dialog: measure chrome as if
        # the cover were at full height, so collapsing never feeds _fit.
        hero = getattr(self, "hero", None)
        if hero is not None:
            chrome += max(0, int(getattr(self, "_cover_full_height", hero.height())) - hero.height())
        return max(self.minimumHeight(), min(self._full_height, chrome + content_h + 14))

    def _fit_height_for_tab(self, index: int, animate: bool = True) -> None:
        if self.isMaximized() or not hasattr(self, "stacked"):
            return
        # Hidden pages must not hold the window open at their size.
        for i in range(self.stacked.count()):
            page = self.stacked.widget(i)
            pol = QSizePolicy.Policy.Preferred if i == index else QSizePolicy.Policy.Ignored
            page.setSizePolicy(pol, pol)
        self.stacked.updateGeometry()
        target = self._tab_target_height(index)
        start = self.height()
        if abs(target - start) < 3:
            return
        anim = getattr(self, "_height_anim", None)
        if anim is not None:
            anim.stop()
        if not animate:
            self._auto_resizing = True
            self.resize(self.width(), target)
            self._auto_resizing = False
            return
        from PyQt6.QtCore import QEasingCurve, QVariantAnimation

        anim = QVariantAnimation(self)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setDuration(160)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _step(v):
            self._auto_resizing = True
            self.resize(self.width(), int(v))
            self._auto_resizing = False

        anim.valueChanged.connect(_step)
        self._height_anim = anim
        anim.start()

    def _on_main_progress_changed(self, value):
        try:
            main_win = self.parent_window.main_window if hasattr(self.parent_window, "main_window") else None
            if main_win and hasattr(main_win, "task_manager") and main_win.task_manager:
                active_job = main_win.task_manager.game_data
                if active_job and str(active_job.get("appid")) == str(self.appid):
                    self.validate_btn.set_progress(value / 100.0)
        except Exception:
            pass

    def _apply_stylesheet(self):
        self.setStyleSheet(
            build_stylesheet(self.background_color, self.accent_color)
        )

    def _apply_dynamic_accent(self, color: QColor) -> None:
        if not self.settings.value("enable_adaptive_game_theming", False, type=bool):
            return
        if not color or not isinstance(color, QColor) or not color.isValid():
            return
        new_hex = color.name()
        if new_hex.lower() == (self.accent_color or "").lower():
            return
        self.accent_color = new_hex
        self._apply_stylesheet()
        if hasattr(self, "stacked"):
            self._switch_tab(self.stacked.currentIndex())
        if hasattr(self, "_tab_close_btn") and self._tab_close_btn:
            self._tab_close_btn.setStyleSheet(f"""
                QPushButton {{
                    border: none; border-radius: 0;
                    padding: 0 8px; font-size: 9pt;
                    color: {ink_on(self.background_color, 0.6)};
                }}
                QPushButton:hover {{ color: {self.accent_color}; }}
            """)
        if hasattr(self, "folder_tile") and self.folder_tile:
            self.folder_tile.update_state(False, self.accent_color, inactive_sub="Open directory")
        if hasattr(self, "dlc_tile") and self.dlc_tile:
            self.dlc_tile.update_state(self.dlc_tile.isChecked(), self.accent_color)
        if hasattr(self, "pin_tile") and self.pin_tile:
            self.pin_tile.update_state(self.pin_tile.isChecked(), self.accent_color)

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        title_text = f"{self.game_data.get('game_name', 'Game')} — Details"
        # No separate title strip: the existing bar is overlaid on the hero
        # art (see window_style.apply_titlebar_overlay) and the native
        # window title above keeps the accessible name.
        self.title_bar = DialogTitleBar(self, title=title_text, can_minimize=False, can_maximize=True, use_power_close=True)

        # Hero Banner — v2 or legacy
        if self.USE_V2_HERO:
            self._init_hero_v2(root)
        else:
            self._init_hero_legacy(root)
        apply_titlebar_overlay(self)

        # Tab Bar — flat tabs on the window surface (see _switch_tab for the
        # active underline restyle).
        tab_bar_frame = QFrame()
        tab_bar_frame.setStyleSheet(f"""
            QFrame {{
                background: transparent;
                border-bottom: 1px solid {ink_on(self.background_color, 0.10)};
            }}
        """)
        tab_bar_layout = QHBoxLayout(tab_bar_frame)
        tab_bar_layout.setContentsMargins(16, 0, 16, 0)
        tab_bar_layout.setSpacing(4)

        is_atom = self._is_atom_game()
        self._is_atom = is_atom

        if is_atom:
            has_depots = True
        else:
            from utils.yaml_config_manager import has_game_decryption_keys
            has_depots = has_game_decryption_keys(self.appid, self.game_data)
        self._has_depots = has_depots

        self._tab_buttons = []
        has_cheevos = self.settings.value("enable_slsah_cheevos", False, type=bool)

        self._tab_specs = details_tabs(
            self,
            has_depots=has_depots,
            has_cheevos=has_cheevos,
            has_luafix=self._is_luatools_available(),
            extra_tabs=getattr(self, "_extra_tabs", ()),
        )

        self._pages_info = [(spec.label, idx) for idx, spec in enumerate(self._tab_specs)]
        page_dict = {spec.key: idx for idx, spec in enumerate(self._tab_specs)}

        self.depots_page_index = page_dict.get("depots")
        self.builds_page_index = page_dict.get("builds")
        self.achievements_page_index = page_dict.get("achievements")
        self.ws_page_index = page_dict.get("workshop")
        self._tickets_tab_index = page_dict.get("tickets")
        self.luafix_page_index = page_dict.get("luafix")

        for idx, spec in enumerate(self._tab_specs):
            btn = QPushButton(spec.label)
            btn.setObjectName("gameTabButton")
            btn.setFlat(True)
            btn.setCheckable(True)
            btn.setFixedHeight(36)
            btn.setStyleSheet("border: none; border-radius: 0px; padding: 0px 14px; font-size: 10pt;")
            btn.clicked.connect(lambda _c, i=idx: self._switch_tab(i))
            tab_bar_layout.addWidget(btn)
            self._tab_buttons.append(btn)
            if spec.key == "workshop":
                self.ws_tab_btn = btn
                from utils.dlc_helpers import is_dlc_only_mode
                # Local conditions only; availability/scan work is deferred to
                # first selection. _has_workshop now means "tab showable here"
                # (the Info DLC-only toggle re-shows the button from it).
                self._has_workshop = bool(
                    self.settings.value("enable_workshop_downloader", False, type=bool)
                    and not is_atom
                    and not is_dlc_only_mode(self.appid)
                )
                if not self._has_workshop:
                    btn.setVisible(False)
            elif spec.key == "luafix":
                # Shown whenever lua.tools is available (the condition that put
                # it in the tab specs); the fixes fetch waits for first selection.
                self.luafix_tab_btn = btn

        tab_bar_layout.addStretch()

        from utils.paths import Paths
        close_btn = QPushButton("Close")
        close_btn.setIcon(QIcon(str(Paths.icon("close.svg"))))
        close_btn.setIconSize(QSize(13, 13))
        self._tab_close_btn = close_btn
        close_btn.setFlat(True)
        close_btn.setFixedHeight(36)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                border: none; border-radius: 0;
                padding: 0 8px; font-size: 9pt;
                color: {ink_on(self.background_color, 0.6)};
            }}
            QPushButton:hover {{ color: {self.accent_color}; }}
        """)
        close_btn.clicked.connect(self.accept)
        close_btn.setVisible(False)  # the title bar already closes the window
        tab_bar_layout.addWidget(close_btn)

        root.addWidget(tab_bar_frame)

        # Stacked content: Info is eager; every hidden page gets an empty
        # holder at its stable index and is built on first selection
        # (mirrors Settings' lazy holders). Builders still append their page
        # to the stack; _ensure_page_built relocates it into the holder.
        self.stacked = QStackedWidget()
        self.stacked.setStyleSheet("background: transparent;")
        self._tab_specs[0].build()
        # Tier gating for the Info tiles used to ride along with the eager
        # Tools build: its refresh disables the sls/netsock/eos tiles for
        # catalog/DLC-only games (record-flag aware, unlike the
        # settings-only checks in Info). Tools is lazy now, so apply that
        # refresh immediately after Info; it is fully guarded for absent
        # Tools widgets, and the Tools builder re-applies it on first open.
        self._refresh_drm_emulation_state()
        for idx, spec in enumerate(self._tab_specs[1:], start=1):
            holder = QWidget()
            holder.setStyleSheet("background: transparent;")
            _holder_layout = QVBoxLayout(holder)
            _holder_layout.setContentsMargins(0, 0, 0, 0)
            _holder_layout.setSpacing(0)
            self.stacked.addWidget(holder)
            self._lazy_pages[idx] = {
                "key": spec.key,
                "holder": holder,
                "build": spec.build,
                "built": False,
            }
        root.addWidget(self.stacked, 1)

        self._switch_tab(0)
        self._init_slsonline_logic()
        adapt_child_stylesheets(self)
        # Re-apply after adaptation (it can flip the overlay panel's scrim).
        apply_titlebar_overlay(self)

    def _sync_tab_buttons(self, index):
        for i, btn in enumerate(self._tab_buttons):
            active = (i == index)
            if active:
                btn.setChecked(True)
                btn.setStyleSheet(f"""
                    QPushButton {{
                        border: none; border-radius: 0;
                        border-bottom: 2px solid {self.accent_color};
                        padding: 0px 10px; font-size: 9pt;
                        color: {self.accent_color};
                        font-weight: bold;
                    }}
                """)
            else:
                btn.setChecked(False)
                btn.setStyleSheet(f"""
                    QPushButton {{
                        border: none; border-radius: 0;
                        padding: 0px 10px; font-size: 9pt;
                        color: {ink_on(self.background_color, 0.65)};
                    }}
                    QPushButton:hover {{ color: {self.accent_color}; }}
                """)

    def _switch_tab(self, index):
        if not self._ensure_page_built(index):
            # Failed/empty build: stay on the current page, restore its
            # button state (a real click already toggled this one), and
            # skip activation; the page stays registered for a retry.
            self._sync_tab_buttons(self.stacked.currentIndex())
            return
        self.stacked.setCurrentIndex(index)
        # Bind this page's scroll to the collapsing cover (restoring the
        # height its scroll position implies) before fitting, so the fit
        # measures chrome at the cover's current height.
        self._bind_cover_scroll()
        self._sync_cover_from_scroll(animate=False)
        if getattr(self, "_fitted_once", False):
            self._fit_height_for_tab(index)
        self._sync_tab_buttons(index)
        adapt_child_stylesheets(self)
        apply_titlebar_overlay(self)

        _specs = getattr(self, "_tab_specs", ())
        if 0 <= index < len(_specs):
            _on_select = _specs[index].on_select
            if _on_select is not None:
                try:
                    _on_select()
                except Exception:
                    logger.exception("[GameDetails] Activating %s tab failed", _specs[index].key)

    def _page_is_built(self, index) -> bool:
        """True for the eager Info page and for lazy pages already built."""
        if index is None:
            return True
        entry = getattr(self, "_lazy_pages", {}).get(index)
        return entry is None or entry["built"]

    def _ensure_page_built(self, index) -> bool:
        """Build a lazy page on first selection, keeping its stacked index stable.

        A builder may either return the widget to place in the holder (new
        tabs) or, legacy-style, append its page to ``self.stacked`` and
        return ``None``; appended pages are relocated into the holder
        registered for ``index`` so indices never shift. A failed or empty
        build discards any partial page, leaves the holder empty, and stays
        registered so a later selection can retry.
        """
        entry = getattr(self, "_lazy_pages", {}).get(index)
        if entry is None or entry["built"]:
            return True
        if getattr(self, "_building_page_index", None) is not None:
            return False
        holder = entry["holder"]
        if sip.isdeleted(holder):
            return False
        before = self.stacked.count()
        result = None
        failed = False
        self._building_page_index = index
        try:
            result = entry["build"]()
        except Exception:
            failed = True
            logger.exception("[GameDetails] Building %s tab failed", entry["key"])
        finally:
            self._building_page_index = None

        # Widgets the builder appended to the stack (legacy path); detach
        # them all first so the holder placement below is all-or-nothing.
        appended = []
        while self.stacked.count() > before:
            page = self.stacked.widget(before)
            if page is None:
                break
            self.stacked.removeWidget(page)
            appended.append(page)

        def _discard(widget):
            try:
                if widget is not None and not sip.isdeleted(widget):
                    widget.deleteLater()
            except Exception:
                logger.debug("[GameDetails] Failed to discard partial %s page", entry["key"])

        # Normalize to one owned page list: a fresh returned widget wins,
        # otherwise the legacy appended pages. A widget already parented
        # elsewhere is borrowed — reject it rather than steal another tab.
        pages = appended
        if not failed and result is not None:
            if not isinstance(result, QWidget) or sip.isdeleted(result):
                failed = True
                logger.error("[GameDetails] Building %s tab returned an invalid page widget", entry["key"])
            elif not any(page is result for page in appended):
                parent = result.parent()
                if parent is not None and parent is not holder:
                    failed = True
                    logger.error("[GameDetails] Building %s tab returned a borrowed page widget", entry["key"])
                else:
                    pages = [result]

        if failed:
            for page in appended:
                _discard(page)
            return False

        for page in appended:
            if not any(owned is page for owned in pages):
                _discard(page)

        if not pages:
            logger.warning("[GameDetails] Building %s tab produced no page; will retry on next selection", entry["key"])
            return False
        if sip.isdeleted(holder):
            for page in pages:
                _discard(page)
            return False

        layout = holder.layout()
        if layout is None:
            layout = QVBoxLayout(holder)
            layout.setContentsMargins(0, 0, 0)
            layout.setSpacing(0)
        try:
            for page in pages:
                if layout.indexOf(page) < 0:
                    layout.addWidget(page)
                page.show()  # QStackedWidget removal hid it; undo that
        except Exception:
            logger.exception("[GameDetails] Placing %s tab page failed", entry["key"])
            for page in pages:
                _discard(page)
            return False
        entry["built"] = True
        return True

    def _ensure_builds_page(self) -> bool:
        """Build the Builds page if a callback reaches it before first selection."""
        idx = getattr(self, "builds_page_index", None)
        if idx is not None and not self._page_is_built(idx):
            self._ensure_page_built(idx)
        return self._page_is_built(idx)

    def _ensure_builds_loaded(self):
        if sip.isdeleted(self):
            return
        if not self._ensure_builds_page():
            return
        if getattr(self, "_builds_fetch_requested", False):
            return
        self._builds_fetch_requested = True

        # Deferred cache read + card populate (previously done eagerly in
        # __init__); cached cards are ready before the solver check below.
        aid = int(self.appid) if self.appid.isdigit() else 0
        self._cached_builds, self._cache_age = self.builds_cache.get_builds_with_age(aid)
        if self._cached_builds:
            self._populate_builds_cards(self._cached_builds)
            self.builds_center_stack.setCurrentIndex(1)
            if hasattr(self, "builds_bottom_bar") and self.builds_bottom_bar:
                self.builds_bottom_bar.setVisible(True)

        try:
            from core.steamdb_scraper import ByparrManager, has_curl_cffi
            has_solver = (ByparrManager.find_byparr_dir() is not None) or ByparrManager.is_custom_service() or has_curl_cffi()
        except Exception:
            has_solver = False

        if not has_solver:
            self.builds_center_stack.setCurrentIndex(2)
            if hasattr(self, "builds_bottom_bar") and self.builds_bottom_bar:
                self.builds_bottom_bar.setVisible(False)
            return

        if hasattr(self, "builds_bottom_bar") and self.builds_bottom_bar:
            self.builds_bottom_bar.setVisible(True)

        # SteamDB is only asked automatically when there is nothing cached or the
        # game has a newer build than the cache knows about. Everything else is
        # served from cache; the Refresh button always fetches.
        if not getattr(self, "_cached_builds", None):
            self.builds_center_stack.setCurrentIndex(0)
            self._fetch_steamdb_builds_async()
        elif self._builds_update_detected():
            logger.info(f"[BuildsTab] Update detected for {self.appid}; refreshing build history.")
            self._fetch_steamdb_builds_async()

    def _builds_update_detected(self) -> bool:
        """True when Game Details saw an update the cached build list does not include."""
        gd = self.game_data or {}
        cached_ids = {str(b.get("buildid") or "") for b in (getattr(self, "_cached_builds", None) or [])}
        latest = str(gd.get("latest_buildid") or "").strip()
        if not latest:
            try:
                from managers.db_manager import DatabaseManager
                info = DatabaseManager().get_app_info(str(self.appid), bypass_expiration=True) or {}
                latest = str(info.get("buildid") or "").strip()
            except Exception:
                latest = ""
        if latest and latest not in cached_ids:
            return True
        return gd.get("update_status") == "update_available" and not (latest and latest in cached_ids)

    def _ensure_workshop_loaded(self):
        if self._is_atom_game():
            return
        if getattr(self, "_workshop_scanned", False):
            return
        if not hasattr(self, "ws_layout"):
            # Workshop disabled for this game: the holder contains the dummy
            # page, so there is nothing to scan.
            return
        self._workshop_scanned = True
        self._scan_workshop_mods_async()

    def _ensure_luafix_loaded(self):
        """Start the lua.tools fixes fetch on first LuaFix selection only."""
        if sip.isdeleted(self):
            return
        if getattr(self, "_luafix_fetch_requested", False):
            return
        self._luafix_fetch_requested = True
        if getattr(self, "_cached_luafix_res", None):
            # Already fetched (e.g. by the Refresh button); the builder
            # renders the cached result when it runs.
            return
        self._check_luafix_async()

    @pyqtSlot(bool)
    def _on_workshop_check_finished(self, has_ws: bool):
        from utils.dlc_helpers import is_dlc_only_mode
        if is_dlc_only_mode(self.appid) or self._is_atom_game():
            return
        if has_ws:
            self._has_workshop = True
            if hasattr(self, "ws_tab_btn") and self.ws_tab_btn:
                self.ws_tab_btn.setVisible(True)

    # ──────────────────────────────────────────
    #  Hero Header & Helpers Delegations
    # ──────────────────────────────────────────
    def _init_hero_v2(self, root):
        init_hero_v2(self, root)

    def _init_hero_legacy(self, root):
        init_hero_legacy(self, root)

    def _load_hero_image(self):
        load_hero_image(self)

    def update_title(self) -> None:
        update_title(self)

    def _thin_line(self):
        return thin_line()

    def _section_title(self, text: str):
        return section_title(text, self.accent_color)

    def _card_btn(self, text, tooltip=None):
        b = QPushButton(text)
        b.setFixedHeight(25)
        if tooltip:
            b.setToolTip(tooltip)
        return b

    def _format_time_diff(self, ts):
        return format_time_diff(ts)

    def _get_manifest_age(self):
        return get_manifest_age(self)

    def _get_lua_age(self):
        return get_lua_age(self)

    def _get_last_checked(self):
        return get_last_checked(self)

    def _cleanup_fetcher(self, key):
        self._active_fetchers.pop(key, None)

    # ──────────────────────────────────────────
    #  Info Tab Delegations
    # ──────────────────────────────────────────
    def _init_info_tab(self):
        init_info_tab(self)

    def _load_branches_immediate(self):
        load_branches_immediate(self)

    def _load_branches_async(self, force_refresh: bool = False):
        load_branches_async(self, force_refresh)

    def _silent_refresh_branches(self):
        silent_refresh_branches(self)

    def _on_branches_loaded(self, branches_dict: dict):
        on_branches_loaded(self, branches_dict)

    def _on_branch_combo_changed(self):
        on_branch_combo_changed(self)

    def _update_validate_button(self):
        update_validate_button(self)

    def _on_validate_btn_clicked(self):
        on_validate_btn_clicked(self)

    def _get_available_depots(self) -> dict:
        return get_available_depots(self)

    def _on_manual_rollback_clicked(self):
        on_manual_rollback_clicked(self)

    def _on_steamdb_history_clicked(self):
        on_steamdb_history_clicked(self)

    def _trigger_rollback_job(self, depot_id, build_id: str, manifest_id: str = None, pin_build: bool = True):
        trigger_rollback_job(self, depot_id, build_id, manifest_id, pin_build)

    @pyqtSlot(str, str, str, str, str, str, object)
    def _on_manifest_fetch_completed(
        self, error_msg, src_manifest_path_str, manifest_filename, depot_id, build_id, manifest_id, progress_dialog
    ):
        on_manifest_fetch_completed(
            self, error_msg, src_manifest_path_str, manifest_filename, depot_id, build_id, manifest_id, progress_dialog
        )

    def _do_package_and_submit_manual_job(
        self, src_manifest_path, manifest_filename, depot_id, build_id, manifest_id, pin_build: bool = True
    ):
        do_package_and_submit_manual_job(
            self, src_manifest_path, manifest_filename, depot_id, build_id, manifest_id, pin_build
        )

    def _build_uninstall_panel(self):
        build_uninstall_panel(self)

    def _do_standard_uninstall(self):
        do_standard_uninstall(self)

    def _toggle_uninstall_panel(self):
        toggle_uninstall_panel(self)

    def _uninstall_scroll_to_bottom(self):
        uninstall_scroll_to_bottom(self)

    def _do_dlc_uninstall(self):
        do_dlc_uninstall(self)

    def _on_dlc_only_toggled(self, state: bool):
        on_dlc_only_toggled(self, state)

    def _update_eos_btn_state(self):
        update_eos_btn_state(self)

    def _on_netsock_btn_clicked(self):
        on_netsock_btn_clicked(self)

    def _on_eos_btn_clicked(self):
        on_eos_btn_clicked(self)

    def _init_slsonline_logic(self):
        init_slsonline_logic(self)

    def _on_status_btn_clicked(self):
        on_status_btn_clicked(self)

    def _update_status_ui(self, status):
        update_status_ui(self, status)

    def _on_status_changed(self, changed_appid, new_status):
        on_status_changed(self, changed_appid, new_status)

    def _on_pin_build_toggled(self, pinned: bool):
        on_pin_build_toggled(self, pinned)

    def _reconstruct_manifests_from_depotcache(self):
        reconstruct_manifests_from_depotcache(self)

    def _get_installed_buildid(self) -> str:
        return get_installed_buildid(self)

    # ──────────────────────────────────────────
    #  Builds Tab Delegations
    # ──────────────────────────────────────────
    def _init_builds_tab(self):
        init_builds_tab(self)

    def _fetch_steamdb_builds_async(self, manual: bool = False):
        fetch_steamdb_builds_async(self, manual=manual)

    def _populate_builds_cards(self, data: list):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            populate_builds_cards(self, data)

    def _on_builds_loaded(self, builds: list):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_builds_loaded(self, builds)

    def _on_builds_error(self, err_msg: str):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_builds_error(self, err_msg)

    def _on_build_depots_loaded(self, build_id: str, depots: dict):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_build_depots_loaded(self, build_id, depots)

    def _on_build_depots_error(self, err_msg: str):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_build_depots_error(self, err_msg)

    def _on_build_card_clicked(self, idx: int):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_build_card_clicked(self, idx)

    def _on_builds_download_clicked(self):
        if sip.isdeleted(self):
            return
        if self._ensure_builds_page():
            on_builds_download_clicked(self)

    # ──────────────────────────────────────────
    #  Tools Tab Delegations
    # ──────────────────────────────────────────
    def _init_tools_tab(self):
        init_tools_tab(self)

    def _on_goldberg_check_complete(self, is_applied):
        self._refresh_drm_emulation_state(is_applied)

    def _refresh_drm_emulation_state(self, is_applied=None):
        refresh_drm_emulation_state(self, is_applied)

    def _update_depot_label(self):
        update_depot_label(self)

    def _configure_depots_wrapper(self):
        if hasattr(self.parent_window, "_configure_depots"):
            self.parent_window._configure_depots(self.game_data)
        self._update_depot_label()

    def _reset_depots_wrapper(self):
        if hasattr(self.parent_window, "_reset_depot_selection"):
            self.parent_window._reset_depot_selection(self.game_data)
        self._update_depot_label()

    def _refresh_dlcdata_btn_text(self):
        refresh_dlcdata_btn_text(self)

    def _handle_move_dlc_to_dlcdata(self):
        handle_move_dlc_to_dlcdata(self)

    # ──────────────────────────────────────────
    #  Achievements Tab Delegations (SHSAH Reborn)
    # ──────────────────────────────────────────
    def _init_achievements_tab(self):
        init_achievements_tab(self)

    def _ensure_achievements_loaded(self):
        if not self.settings.value("enable_slsah_cheevos", False, type=bool):
            return
        idx = getattr(self, "achievements_page_index", None)
        if idx is not None and not self._page_is_built(idx):
            self._ensure_page_built(idx)
        if not hasattr(self, "achievements_center_stack"):
            return
        ensure_achievements_loaded(self)

    # ──────────────────────────────────────────
    #  Workshop Tab Delegations
    # ──────────────────────────────────────────
    def _init_workshop_tab(self):
        is_vapor = self._is_atom_game()
        ws_enabled = self.settings.value("enable_workshop_downloader", False, type=bool)
        if not ws_enabled or is_vapor:
            dummy = QWidget()
            self.stacked.addWidget(dummy)
            return
        init_workshop_tab(self)

    def _scan_workshop_mods_async(self):
        scan_workshop_mods_async(self)

    @pyqtSlot(list)
    def _on_workshop_mods_scanned(self, ws_mods: list):
        if sip.isdeleted(self):
            return
        idx = getattr(self, "ws_page_index", None)
        if idx is not None and not self._page_is_built(idx):
            self._ensure_page_built(idx)
        on_workshop_mods_scanned(self, ws_mods)

    def _delete_workshop_item_dialog(self, wid: str, mod_path: str, title: str):
        delete_workshop_item_dialog(self, wid, mod_path, title)

    def _update_workshop_items(self, wids: List[str]):
        update_workshop_items(self, wids)

    # ──────────────────────────────────────────
    #  Tickets Tab Delegations
    # ──────────────────────────────────────────
    def _init_tickets_tab(self):
        init_tickets_tab(self)

    def _handle_ticket_file_import(self, file_path: str):
        handle_ticket_file_import(self, file_path)

    def _handle_ticket_text_import(self, raw_text: str):
        handle_ticket_text_import(self, raw_text)

    def _verify_ticket_status_dialog(self):
        verify_ticket_status_dialog(self)

    def _paste_and_import_ticket(self):
        paste_and_import_ticket(self)

    def _export_installed_ticket(self):
        export_installed_ticket(self)

    def _delete_installed_ticket(self):
        delete_installed_ticket(self)

    # ──────────────────────────────────────────
    #  Depots Tab Delegations (AT0-M mode)
    # ──────────────────────────────────────────
    def _init_depots_tab(self):
        from ui.dialogs.game_details.depots_tab import build_depots_panel
        return build_depots_panel(self)

    # ──────────────────────────────────────────
    #  LuaFix Tab Delegations (lua.tools integration)
    # ──────────────────────────────────────────
    def _is_luatools_available(self) -> bool:
        """Whether this window may show the LuaFix tab.

        Answers from a per-window cache: the check reads the session file, and
        building the details window asks three times.
        """
        if not self.settings.value("luatools_show_fixes", False, type=bool):
            return False
        cached = getattr(self, "_luatools_available", None)
        if cached is not None:
            return cached
        try:
            from core.lua_tools_api import LuaToolsAPI
            available = LuaToolsAPI.is_authenticated(allow_cached=True)
        except (OSError, ValueError, ImportError) as e:
            logger.warning(f"[LuaFix] Could not read the lua.tools session: {e}")
            available = False
        self._luatools_available = available
        return available

    def _init_luafix_tab(self):
        init_luafix_tab(self)

    def _check_luafix_async(self):
        """Asynchronously check if this game has eligible fixes on lua.tools."""
        if not self._is_luatools_available():
            return

        def _worker():
            try:
                from core.lua_tools_api import LuaToolsAPI
                res = LuaToolsAPI.get_game_fixes(self.appid)
                ignore_online = self.settings.value("luatools_ignore_online_fixes", False, type=bool)
                fixes = LuaToolsAPI.filter_fixes(res.get("fixes", []), ignore_online=ignore_online)
                has_fixes = bool(res.get("success") and len(fixes) > 0)
                self.luafix_check_finished.emit(has_fixes, res)
            except Exception as e:
                logger.debug(f"[LuaFix] Async check failed for {self.appid}: {e}")
                self.luafix_check_finished.emit(False, None)

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    @pyqtSlot(bool, object)
    def _on_luafix_check_finished(self, has_fixes: bool, res_data: object):
        if sip.isdeleted(self):
            return
        if not self._is_luatools_available():
            if hasattr(self, "luafix_tab_btn") and self.luafix_tab_btn:
                self.luafix_tab_btn.setVisible(False)
            return
        if hasattr(self, "luafix_tab_btn") and self.luafix_tab_btn:
            self.luafix_tab_btn.setVisible(True)
        # Cache and render whatever arrived (including an empty/failed
        # result) so a first-selection fetch never leaves a blank page; if
        # the page builds later, init_luafix_tab renders this cache.
        if res_data:
            self._cached_luafix_res = res_data
            if hasattr(self, "_luafix_bridge"):
                self._luafix_bridge.loaded.emit(res_data)

    def _on_rating_updated(self, appid: str = "*") -> None:
        """Update header badges when this game's rating finishes fetching."""
        try:
            from PyQt6 import sip
            if sip.isdeleted(self):
                return
        except Exception as e:
            logger.debug(f"[GameDetails] sip check failed: {e}")
        if appid in ("*", str(self.appid)):
            self.update_title()

    def _cleanup_delegate(self):
        self._unbind_cover_scroll()
        from core.ratings import unsubscribe_ratings
        unsubscribe_ratings(self._on_rating_updated)
        if getattr(self, "_library_delegate", None):
            try:
                self._library_delegate.close()
                self._library_delegate.deleteLater()
            except Exception as e:
                logger.debug(f"Error during library delegate cleanup: {e}")
            self._library_delegate = None

    def closeEvent(self, event):
        self._cleanup_delegate()
        super().closeEvent(event)

    def done(self, r):
        self._cleanup_delegate()
        super().done(r)
