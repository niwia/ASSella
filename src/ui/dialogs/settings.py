import logging
import os
import sys
from typing import Any, Optional, Tuple

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot, QSize
from PyQt6.QtGui import QColor, QFont, QMovie, QPainter
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
    QPushButton,
    QGraphicsDropShadowEffect,
    QScrollArea,
)
from ui.dialogs.themed_message_box import ThemedMessageBox

from ui.dialogs.dialog_helpers import create_standard_buttons
import ui.dialogs.settings_tabs as tabs
from utils.settings import get_settings

logger = logging.getLogger(__name__)


class _EmbeddedPageStack(QStackedWidget):
    """Page stack that cannot force the hosting shell open when embedded.

    A plain QStackedWidget reports the largest minimum size of *all* its
    pages (hidden ones included), so one oversized lazy page used to grow
    the 800x410 main window and keep it grown after navigating Home.
    Embedded stacks report no minimum of their own; each page lives in the
    space the shell actually grants, behind its own scroll area.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ignore_page_minimum = False

    def minimumSizeHint(self):  # noqa: N802 - Qt naming
        if self._ignore_page_minimum:
            return QSize(0, 0)
        return super().minimumSizeHint()


class SettingsDialog(QDialog):
    """Dialog for configuring application settings."""

    assfixer_done_signal = pyqtSignal(tuple)
    assfixer_repair_done_signal = pyqtSignal(tuple)
    sls_version_check_signal = pyqtSignal(dict)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        initial_tab: Optional[str] = None,
        embedded: bool = False,
    ):
        super().__init__(parent)
        # Embedded pages live inside the main window (Qt.Widget, no window
        # chrome / sizing / raiser); standalone dialogs are unchanged.
        self._embedded = bool(embedded)
        self._embedded_paused = False
        self.assfixer_done_signal.connect(self._handle_assfixer_check_done)
        self.assfixer_repair_done_signal.connect(self._handle_assfixer_repair_done)
        self.sls_version_check_signal.connect(self._handle_sls_version_check_done)
        if hasattr(parent, "refresh_system_status_signal"):
            parent.refresh_system_status_signal.connect(self._refresh_visible_health)
        self._initial_tab = initial_tab
        self._initial_subtab = ""
        # Last non-Health page shown (embedded Health is a top-level shell
        # page; returning to Settings lands back here).
        self._last_non_health_tab = None
        self._health_tab_index = None
        if str(self._initial_tab or "").lower() in ("stealth", "downloads:stealth"):
            self._initial_tab = "downloads"
            self._initial_subtab = "stealth"
        # Backwards-compatible alias for callers that still say Integrations.
        if str(self._initial_tab or "").lower() in ("integrations", "morrenus"):
            self._initial_tab = "providers"
        self.setWindowTitle("Settings")
        if self._embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.setMinimumWidth(0)
            self.setMinimumHeight(0)
        else:
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
            self.setMinimumWidth(660)
            self.setMinimumHeight(505)
            self.resize(672, 525)
        self.settings = get_settings()
        self.main_window = parent
        self.accent_color = self.settings.value("accent_color", "#C06C84")
        self.main_layout = None
        self.tab_widget = None

        # Widget references populated by tabs
        self.library_mode_checkbox = None
        self.auto_skip_single_choice_checkbox = None
        self.probe_cdn_checkbox = None
        self.manifest_provider_combo = None
        self.custom_plugins_checkbox = None
        self.use_lancache_checkbox = None
        self.autofetch_manifests_checkbox = None
        self.smart_update_mode_checkbox = None
        self.refined_update_check_checkbox = None
        self.update_provider_combo = None
        self.isp_bypass_hubcap_checkbox = None
        self.experimental_acf_independent_checkbox = None
        self.fakeappid_db_integration_checkbox = None
        self.remote_web_ui_checkbox = None
        self.max_downloads_spinbox = None
        self.filter_soundtracks_checkbox = None
        self.filter_search_blacklist_checkbox = None
        self.hide_macos_depots_checkbox = None
        self.hide_android_depots_checkbox = None
        self.show_hidden_depots_selector_checkbox = None
        self.new_depot_selector_checkbox = None
        self.ignore_steam_demos_checkbox = None
        self.achievements_checkbox = None
        self.rescan_library_checkbox = None
        self.auto_apply_goldberg_checkbox = None
        self.sls_mode_checkbox = None
        self.sls_config_management_checkbox = None
        self.prompt_steam_restart_checkbox = None
        self.block_steam_updates_checkbox = None
        self.download_slssteam_button = None
        self.slssteam_status_label = None
        self.slssteam_hash_warning_label = None
        self.ignore_online_fixes_checkbox = None
        self.accent_color_button = None
        self.accent_reset_button = None
        self.all_games_online_checkbox = None
        self.enable_eosproxy_default_checkbox = None
        self.title_bar_search_checkbox = None
        self.bg_color_button = None
        self.bg_reset_button = None
        self.titlebar_position_checkbox = None
        self.sonic_mode_checkbox = None
        self.workshop_steam_checkbox = None
        self.enable_workshop_downloader_checkbox = None
        self.workshop_max_dl_spinbox = None
        self.workshop_max_dl_slider = None
        self.workshop_max_dl_val_lbl = None
        self.workshop_max_dl_label = None
        self.workshop_max_dl_hint_lbl = None
        self.workshop_cell_id_label = None
        self.max_downloads_slider = None
        self.max_downloads_val_lbl = None
        self.max_downloads_label = None
        self.max_downloads_hint_lbl = None
        self.download_speed_limit_slider = None
        self.download_speed_limit_val_lbl = None
        self.download_speed_limit_label = None
        self.download_speed_limit_hint_lbl = None
        self.download_speed_limit_max_label = None
        self.download_speed_limit_max_spinbox = None
        self.download_speed_limit_auto_checkbox = None
        self.download_speed_limit_auto_reset_btn = None
        self.download_speed_limit_range_hint_lbl = None
        # Live display-range (MB/s) for the fixed 0..1000 speed slider ticks;
        # set by the Downloads builder, None until that page is built.
        self._download_speed_limit_range_mbps = None
        # Authoritative pending speed limit (fractional MB/s): the exact
        # stored value at page build, replaced only when the user
        # genuinely moves the slider.  Slider ticks are display-only, so
        # an untouched save (or a range/mode change) must never quantize
        # this value through the tick grid.  None until Downloads is built.
        self._download_speed_limit_pending_mbps = None
        # Pending "clear observed estimate" from the Reset estimate button;
        # persisted only by _save_download_settings (cancel keeps it).
        self._download_speed_observed_reset_pending = False
        self.download_region_hint_lbl = None
        self.download_engine_combo = None
        self.download_engine_status_note = None
        self.download_region_combo = None
        self.download_cell_id_input = None
        self.workshop_cell_id_input = None
        self.enable_vapor_checkbox = None
        self.vapor_disable_updates_checkbox = None
        self.vapor_download_action_combo = None
        self.vapor_start_immediate_checkbox = None
        self.vapor_start_mode_combo = None
        self.enable_stealth_proxy_checkbox = None
        self.stealth_proxy_mode_combo = None
        self.stealth_proxy_wg_edit = None
        self.stealth_proxy_custom_edit = None
        from utils.helpers import create_font_from_settings
        self.current_font = create_font_from_settings(self.settings)
        self.morrenus_stats_widget = None
        self.morrenus_tab_initialized = False

        # Origins easter egg setup
        self._origins_movie = None
        self._fade_timer = None
        self._flash_opacity = 0.18
        self._capture_original_settings()
        if self._original_remember_origins:
            gif_path = os.path.expanduser("~/.local/share/ACCELA/jumpscare/lain.gif")
            if os.path.exists(gif_path):
                self._origins_movie = QMovie(gif_path)
                self._origins_movie.frameChanged.connect(self.update)
                self._origins_movie.start()

        logger.debug("Opening SettingsDialog.")
        self._setup_ui()

        if self.parent() and not self._embedded:
            from ui.dialogs.dialog_raiser import DialogRaiser
            DialogRaiser(self.parent(), self)

        # Select first tab by default, or the requested initial tab
        if self.tab_widget and self.tab_widget.count() > 0:
            start_idx = 0
            if self._initial_tab:
                for i in range(self.tab_widget.count()):
                    if self.tab_widget.tabText(i).lower() == self._initial_tab.lower():
                        start_idx = i
                        break
            if (
                self._embedded
                and self.tab_widget.tabText(start_idx).lower() == "health"
            ):
                self.show_health_page()
            else:
                self.tab_widget.setCurrentIndex(start_idx)

    def _capture_original_settings(self) -> None:
        """Snapshot stored settings (restore-on-cancel / change detection)."""
        self._original_remember_origins = self.settings.value("remember_origins", False, type=bool)
        self._original_simplify_denuvo_status = self.settings.value("simplify_denuvo_status", False, type=bool)
        # Save original API keys for restore on cancel
        self._original_morrenus_key = self.settings.value("morrenus_api_key", "", type=str)
        self._original_title_bar_search = self.settings.value("title_bar_search_enabled", False, type=bool)
        self.settings.sync()
        self._original_ignore_online_fixes = self.settings.value("luatools_ignore_online_fixes", False, type=bool)
        self._original_steam_username = self.settings.value("steam_username", "", type=str)
        from utils.helpers import decrypt_string
        # Recover session password or saved encrypted password
        self._original_steam_password = decrypt_string(
            self.settings.value("steam_password_session_only", "", type=str)
        ) or decrypt_string(
            self.settings.value("steam_password", "", type=str)
        )

        self._user_accent_color = self.settings.value(
            "user_accent_color",
            self.settings.value("accent_color", "#C06C84"),
            type=str,
        )
        self._user_background_color = self.settings.value(
            "user_background_color",
            self.settings.value("background_color", "#000000"),
            type=str,
        )
        self._original_titlebar_position = self.settings.value("titlebar_position", "top", type=str)
        self._original_accent_color = self.settings.value("accent_color", "#C06C84", type=str)
        self._original_background_color = self.settings.value("background_color", "#000000", type=str)
        orig_f = self.settings.value("font", "Open Sans", type=str)
        if orig_f.lower() in ("trixiecyrg-plain", "trixiecyrg-plain regular", "trixie"):
            orig_f = "Open Sans"
        self._original_font = orig_f
        self._original_font_size = self.settings.value("font-size", 10, type=int)
        self._original_font_size_queue = self.settings.value("font-size-queue", 10, type=int)
        self._original_font_size_headers = self.settings.value("font-size-headers", 11, type=int)
        self._original_font_style = self.settings.value("font-style", "Normal", type=str)
        self._original_material_preset = self.settings.value("material_preset", "ocean", type=str)
        self._original_update_interval = self.settings.value("update_check_interval_minutes", 45, type=int)
        self._original_experimental_acf = self.settings.value("experimental_acf_independent", False, type=bool)
        # These two are written the moment the user flips them, so a Cancel has
        # to put the stored values back.
        self._original_enable_workshop_downloader = self.settings.value(
            "enable_workshop_downloader", False, type=bool
        )
        self._original_all_games_online = self.settings.value("all_games_online", None)
        self._original_all_games_online_beta = self.settings.value("all_games_online_beta", None)

    def _select_tab_label(self, label) -> bool:
        """Select a page by label without any Health/sidebar mode switch."""
        if self.tab_widget is None:
            return False
        for i in range(self.tab_widget.count()):
            if self.tab_widget.tabText(i).lower() == str(label).lower():
                self.tab_widget.setCurrentIndex(i)
                return True
        return False

    def show_health_page(self) -> None:
        """Show Health full-width (embedded: sidebar hidden, same dialog)."""
        if self.tab_widget is None:
            return
        current_idx = self.tab_widget.currentIndex()
        current = self.tab_widget.tabText(current_idx) if current_idx >= 0 else ""
        if current and current.lower() != "health":
            self._last_non_health_tab = current
        if self._embedded:
            self._nav_list.hide()
        idx = self._health_tab_index
        if idx is None or idx < 0 or idx >= self.tab_widget.count():
            if not self._select_tab_label("Health"):
                return
        else:
            self.tab_widget.setCurrentIndex(idx)
        self._refresh_visible_health()

    def _refresh_visible_health(self) -> None:
        # Re-showing Health must re-apply live status: the page is built
        # once and reused (embedded), so tiles would otherwise keep the
        # state from their first build. Automatic applies are cached-only
        # (no network, no worker), so repeated triggers stay cheap.
        if self.tab_widget.currentIndex() == self._health_tab_index and getattr(self, "health_sls_ver_btn", None) is not None:
            tabs.refresh_health_tab_status(self, automatic=True)

    def show_settings_page(self, initial_tab: Optional[str] = None) -> None:
        """Return from Health to the previous (or requested) Settings page."""
        if self.tab_widget is None:
            return
        if self._embedded:
            self._nav_list.show()
            if initial_tab:
                self.select_tab(initial_tab)
                return
            current_idx = self.tab_widget.currentIndex()
            current = self.tab_widget.tabText(current_idx) if current_idx >= 0 else ""
            if current.lower() == "health":
                target = self._last_non_health_tab or "ASSella"
                if not self._select_tab_label(target):
                    self._select_tab_label("ASSella")
        elif initial_tab:
            self.select_tab(initial_tab)

    def select_tab(self, initial_tab: Optional[str] = None) -> None:
        """Switch to a named page (deep link), reusing the startup aliases."""
        if initial_tab is None or self.tab_widget is None:
            return
        tab = str(initial_tab)
        subtab = ""
        if tab.lower() in ("stealth", "downloads:stealth"):
            tab, subtab = "downloads", "stealth"
        elif tab.lower() in ("integrations", "morrenus"):
            tab = "providers"
        self._initial_tab = tab
        self._initial_subtab = subtab
        if tab.lower() == "health":
            self.show_health_page()
            return
        if self._embedded:
            self._nav_list.show()
        self._select_tab_label(tab)
        # Already-built Downloads page: honour the stealth subtab now
        # (the build-time check only runs when the page is first built).
        if subtab == "stealth":
            dl_subtabs = getattr(self, "dl_subtabs", None)
            stealth_idx = getattr(self, "stealth_subtab_index", None)
            if dl_subtabs is not None and stealth_idx is not None:
                dl_subtabs.setCurrentIndex(stealth_idx)

    def _setup_ui(self) -> None:
        """Initialize the UI layout."""
        bg_col = self.settings.value("background_color", "#141416")
        # Balanced surfaces: ink/overlay polarity follows the background, so
        # the alphas below render byte-identically on dark themes and flip to
        # dark ink/tints on light ones instead of hard-coded white.
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _ov = surface_overlay_rgb(str(bg_col))
        _ink = get_best_foreground_color(str(bg_col), dark_color="#121214", light_color="#FFFFFF")
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {bg_col};
                color: {_ink};
                border: 1px solid rgba({_ov}, 0.15);
            }}
            QLabel {{
                color: {_ink};
            }}
            QLineEdit {{
                background-color: rgba({_ov}, 0.07) !important;
                border: 1px solid rgba({_ov}, 0.2) !important;
                border-radius: 8px !important;
                color: {_ink} !important;
                padding: 4px 10px !important;
                font-size: 9pt !important;
            }}
            QLineEdit:focus {{
                border: 2px solid {self.accent_color} !important;
            }}
            QTextEdit {{
                background-color: rgba({_ov}, 0.07) !important;
                border: 1px solid rgba({_ov}, 0.2) !important;
                border-radius: 8px !important;
                color: {_ink} !important;
                padding: 6px !important;
                font-size: 9pt !important;
            }}
            QTextEdit:focus {{
                border: 2px solid {self.accent_color} !important;
            }}
            QPushButton {{
                background-color: rgba({_ov}, 0.09) !important;
                border: 1px solid rgba({_ov}, 0.2) !important;
                border-radius: 8px !important;
                color: {_ink} !important;
                padding: 6px 14px !important;
                font-size: 9pt !important;
                font-weight: 500 !important;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.18) !important;
                border-color: {self.accent_color} !important;
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.24) !important;
                border-color: {self.accent_color} !important;
            }}
            QPushButton:focus {{
                border: 2px solid {self.accent_color} !important;
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.08) !important;
                border: 1px solid rgba({_ov}, 0.12) !important;
                color: rgba({_ov}, 0.38) !important;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 8px;
                margin: 0px;
            }}
            QScrollBar::handle:vertical {{
                background: rgba({_ov}, 0.15);
                border-radius: 4px;
                min-height: 28px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: rgba({_ov}, 0.30);
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
                background: none;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: none;
            }}
        """)

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        from ui.dialog_titlebar import DialogTitleBar
        self.title_bar = DialogTitleBar(self, title="Settings", can_minimize=False, can_maximize=False, use_power_close=True)
        if self._embedded:
            # The main window shell owns the chrome when embedded.
            self.title_bar.hide()
        else:
            self.main_layout.addWidget(self.title_bar)

        self._create_nav_layout()
        self._setup_tabs()

    def _create_nav_layout(self) -> None:
        """Build the left-sidebar + stacked-page layout."""
        ac = self.accent_color

        # ── Content area: sidebar | pages ─────────────────────────────────
        content_row = QHBoxLayout()
        content_row.setContentsMargins(0, 0, 0, 0)
        content_row.setSpacing(0)

        # Left nav sidebar
        self._nav_list = QListWidget()
        self._nav_list.setFixedWidth(130)
        # Keyboard accessible and scrollable: at compact heights some
        # rows sit below the fold and must be reachable by arrows/scroll.
        self._nav_list.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._nav_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._nav_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._nav_font = QFont()
        self._nav_font.setPointSize(12)
        self._nav_font.setWeight(QFont.Weight.DemiBold)
        self._nav_list.setFont(self._nav_font)

        # Sidebar ink follows the dialog surface (same polarity helper as
        # _setup_ui); the selected row keeps the accent fill with whichever
        # ink reads on it, so light accents keep dark text as before.
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _nav_bg = str(self.settings.value("background_color", "#141416"))
        _ov = surface_overlay_rgb(_nav_bg)
        _ink = get_best_foreground_color(_nav_bg, dark_color="#121214", light_color="#FFFFFF")
        _on_accent = get_best_foreground_color(str(ac), dark_color="#121214", light_color="#FFFFFF")
        self._nav_list.setStyleSheet(f"""
            QListWidget {{
                background-color: rgba({_ov}, 0.05);
                border: none;
                border-right: 1px solid rgba({_ov}, 0.08);
                padding: 4px 0px;
                outline: none;
            }}
            QListWidget::item {{
                color: {_ink};
                padding-left: 12px;
                padding-right: 8px;
                border: none;
                font-size: 12pt;
                font-weight: 600;
                letter-spacing: 0.2px;
                border-radius: 8px;
                margin: 2px 6px;
            }}
            QListWidget::item:hover {{
                background-color: rgba({_ov}, 0.08);
                color: {_ink};
            }}
            QListWidget::item:selected {{
                background-color: {ac};
                color: {_on_accent};
                border: none;
                font-weight: 700;
            }}
            QListWidget::item:selected:hover {{
                background-color: {ac};
                color: {_on_accent};
            }}
        """)

        # Right stacked widget. Embedded, hidden pages must never dictate
        # the shell's size (see _EmbeddedPageStack), so the stack reports
        # no minimum of its own and pages scroll inside the granted space.
        self._page_stack = _EmbeddedPageStack()
        if self._embedded:
            self._page_stack._ignore_page_minimum = True
            self._page_stack.setMinimumSize(0, 0)
        self._page_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._page_stack.setStyleSheet("background: transparent;")

        content_row.addWidget(self._nav_list)
        content_row.addWidget(self._page_stack)

        class _TabShim:
            def __init__(self, nav_list, stack, dialog):
                self._nav = nav_list
                self._stack = stack
                self._dialog = dialog
                self._tabs: dict[str, int] = {}
                self.currentChanged = nav_list.currentRowChanged

            def addLazyTab(self, label, build):
                """Register a page that is built the first time it is shown."""
                holder = QWidget()
                holder.setStyleSheet("background: transparent;")
                holder.setMinimumSize(0, 0)
                if self._dialog._embedded:
                    # The holder must not lend its page's minimum size to
                    # the stack (hidden pages included).
                    holder.setSizePolicy(
                        QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored
                    )
                lay = QVBoxLayout(holder)
                lay.setContentsMargins(0, 0, 0, 0)
                holder._lazy_build = build
                return self.addTab(holder, label)

            def ensure_built(self, index):
                holder = self._stack.widget(index)
                build = getattr(holder, "_lazy_build", None)
                if build is None:
                    return
                built = False
                self._capture = holder
                try:
                    build()
                    built = True
                except Exception:
                    import logging as _lg
                    _lg.getLogger(__name__).exception("[Settings] Building page %s failed", self.tabText(index))
                finally:
                    self._capture = None
                if built:
                    # Keep the builder on failure so reopening the page can
                    # retry instead of leaving a permanently blank holder.
                    holder._lazy_build = None
                    self._dialog._after_page_built(self.tabText(index))

            def addTab(self, widget, label):
                capture = getattr(self, "_capture", None)
                if capture is not None:
                    # A lazy page's creator adding its real widget: put it in the holder.
                    capture.layout().addWidget(
                        self._dialog._embedded_page_widget(widget)
                    )
                    return self._stack.indexOf(capture)
                idx = self._stack.addWidget(widget)
                item = QListWidgetItem(label)
                item.setFont(self._nav.font())
                item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                self._nav.addItem(item)
                self._tabs[label] = idx
                self._dialog._update_nav_item_sizes()
                return idx

            def count(self):
                return self._stack.count()

            def tabText(self, index):
                item = self._nav.item(index)
                return item.text() if item else ""

            def widget(self, index):
                return self._stack.widget(index)

            def setCurrentIndex(self, index):
                self.ensure_built(index)
                self._nav.setCurrentRow(index)
                self._stack.setCurrentIndex(index)

            def currentIndex(self):
                return self._stack.currentIndex()

            def removeTab(self, index):
                """Drop a page and its navigation entry (QTabWidget parity).

                The settings pages live in a QListWidget + QStackedWidget pair
                rather than a real QTabWidget, so pages that appear at runtime
                (the LuaTools page) need this shim to take a tab away again.
                """
                if index < 0 or index >= self._stack.count():
                    return
                self._nav.takeItem(index)
                widget = self._stack.widget(index)
                if widget is not None:
                    self._stack.removeWidget(widget)
                    widget.deleteLater()
                self._tabs = {
                    label: (i - 1 if i > index else i)
                    for label, i in self._tabs.items()
                    if i != index
                }
                self._dialog._update_nav_item_sizes()

            def setTabVisible(self, index: int, visible: bool) -> None:
                """Show or hide a tab by index in the navigation list."""
                item = self._nav.item(index)
                if item:
                    item.setHidden(not visible)
                    if not visible and self._nav.currentRow() == index:
                        for i in range(self._nav.count()):
                            cand = self._nav.item(i)
                            if cand and not cand.isHidden():
                                self.setCurrentIndex(i)
                                break
                    self._dialog._update_nav_item_sizes()

            def isTabVisible(self, index: int) -> bool:
                """Return whether the tab at index is visible."""
                item = self._nav.item(index)
                return not item.isHidden() if item else False

        self.tab_widget = _TabShim(self._nav_list, self._page_stack, self)

        # Wire navigation clicks (build a lazy page before it is shown)
        self._nav_list.currentRowChanged.connect(self.tab_widget.ensure_built)
        self._nav_list.currentRowChanged.connect(self._page_stack.setCurrentIndex)

        content_widget = QWidget()
        content_widget.setLayout(content_row)
        content_widget.setStyleSheet("background: transparent;")
        content_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.main_layout.addWidget(content_widget, 1)

    @staticmethod
    def _page_has_own_scroll(widget) -> bool:
        """True when a page already scrolls its own overflow.

        Such pages report a minimum size well below their preferred size:
        their top-level QScrollArea absorbs the excess. Pages whose
        minimum equals their preferred size (Advanced/Providers/Theme)
        have no owning scroll area and would otherwise dictate the
        embedded shell's size.
        """
        if isinstance(widget, QScrollArea):
            return True
        if not widget.findChildren(QScrollArea):
            return False
        min_hint = widget.minimumSizeHint()
        size_hint = widget.sizeHint()
        return (
            min_hint.height() < size_hint.height() - 24
            or min_hint.width() < size_hint.width() - 24
        )

    def _embedded_page_widget(self, widget):
        """Scroll constraint at the embedded boundary for unscrollled pages.

        Embedded only: pages that already own a scroll area pass through
        untouched (no double scrolling); the rest get one boundary scroll
        area at the holder, keeping the page's own 12px/10px margins and
        making every control keyboard-reachable at compact heights.
        Standalone dialogs keep their natural sizing.
        """
        if not self._embedded or self._page_has_own_scroll(widget):
            return widget
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        scroll.setStyleSheet(
            "QScrollArea { border: none; background: transparent; }"
            " QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        if scroll.viewport():
            scroll.viewport().setStyleSheet("background: transparent;")
        scroll.setWidget(widget)
        return scroll

    def _create_card_frame(self, title_text: str = "") -> Tuple[QFrame, QVBoxLayout]:
        """Helper to create a compact Material 3 card container."""
        # Raised card tint follows the surface polarity (white tint on dark,
        # dark tint on light); alphas/radius are the Balanced card values.
        from utils.color_utils import surface_overlay_rgb

        _ov = surface_overlay_rgb(str(self.settings.value("background_color", "#141416")))
        card = QFrame()
        card.setObjectName("SectionCard")
        card.setStyleSheet(f"""
            QFrame#SectionCard {{
                background-color: rgba({_ov}, 0.04);
                border: 1px solid rgba({_ov}, 0.09);
                border-radius: 12px;
            }}
            QFrame#SectionCard > QLabel {{
                border: none !important;
                background: transparent !important;
                padding: 0px !important;
            }}
        """)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 8, 12, 8)
        card_layout.setSpacing(8)

        if title_text:
            title_lbl = QLabel(title_text)
            title_lbl.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {self.accent_color}; margin-bottom: 2px; border: none; background: transparent;")
            card_layout.addWidget(title_lbl)

        return card, card_layout

    def _build_companions_tab(self):
        # Imported when the page is first opened, like every page's contents.
        from ui.dialogs.settings_tabs.companions_tab import create_companions_tab

        # Like every page creator: hand the page to addTab, which puts it in
        # the lazy holder.
        self.tab_widget.addTab(create_companions_tab(self), "Companions")

    def _build_sls_tab(self):
        # SLS imports the assfixer/version stack; keep it out of cold import.
        from ui.dialogs.settings_sls import create_sls_tab

        create_sls_tab(self)

    def _setup_tabs(self) -> None:
        """Register all settings pages. Each is built the first time it is opened,
        so opening Settings only pays for the page it lands on."""
        add = self.tab_widget.addLazyTab
        add("ASSella", lambda: tabs.create_assela_tab(self))
        add("Downloads", lambda: tabs.create_downloads_tab(self))
        add("Advanced", lambda: tabs.create_advanced_tab(self))
        add("Providers", lambda: tabs.create_morrenus_tab(self))
        add("SLS", self._build_sls_tab)
        add("at0-m", lambda: tabs.create_at0m_tab(self))
        add("Companions", self._build_companions_tab)
        health_idx = add("Health", lambda: tabs.create_health_tab(self))
        self._health_tab_index = health_idx
        if self._embedded:
            # Embedded Health stays registered (deep links and the shell's
            # top-level Health tab build/select it) but leaves the sidebar:
            # the shell tab owns it and shows it full-width. Standalone
            # Settings keeps its sidebar entry.
            self.tab_widget.setTabVisible(health_idx, False)
        add("Tools", lambda: tabs.create_tools_tab(self))
        add("Services", lambda: tabs.create_services_tab(self))
        add("Theme", lambda: tabs.create_style_tab(self))

        # Modular Settings tab unlocked via Konami cheat code
        if self.settings.value("konami_settings_unlocked", False, type=bool):
            add("Testing", lambda: tabs.create_mrc_settings_tab(self))

        # Tab changed listener
        self.tab_widget.currentChanged.connect(self._on_tab_changed)

    def _after_page_built(self, label: str) -> None:
        """Wiring that needs widgets from a page, run once that page exists."""
        try:
            self._update_achievements_button_state()
        except Exception as _silent_err:
            logger.debug("[settings] _after_page_built: ignored %s", _silent_err, exc_info=False)
        # If the Downloads page was already built, re-sync its engine-specific
        # controls (e.g. Advanced was just built and now owns the engine
        # selector). Skipped entirely while Downloads is still unbuilt so
        # its page stays lazy.
        if (
            getattr(self, "max_downloads_slider", None) is not None
            or getattr(self, "download_speed_limit_slider", None) is not None
        ):
            try:
                from ui.dialogs.settings_tabs.downloads_tab import (
                    refresh_download_policy_controls,
                )

                refresh_download_policy_controls(self)
            except Exception as _silent_err:
                logger.debug("[settings] _after_page_built: ignored %s", _silent_err, exc_info=False)
        # Same re-sync for the Advanced tab's workshop fixed-count slider
        # (DDM-only; Omega workshop downloads use the global speed limit).
        # Skipped while Advanced is unbuilt so its page stays lazy.
        if getattr(self, "workshop_max_dl_slider", None) is not None:
            try:
                from ui.dialogs.settings_tabs.advanced_tab import (
                    refresh_workshop_policy_controls,
                )

                refresh_workshop_policy_controls(self)
            except Exception as _silent_err:
                logger.debug("[settings] _after_page_built: ignored %s", _silent_err, exc_info=False)
        if self.experimental_acf_independent_checkbox is None or getattr(self, "_acf_gate_done", False):
            return
        self._acf_gate_done = True

        # Sanity check: Check SLS requirements to enable/disable experimental_acf_independent_checkbox
        try:
            from utils.yaml_config_manager import get_user_config_path
            from ui.dialogs.settings_sls import get_sls_paths
            from utils.helpers import is_arm64
            config_path = get_user_config_path()
            sls_paths = get_sls_paths()

            sls_detected = config_path.exists() and sls_paths.get("detected", False) and not is_arm64()

            if self.experimental_acf_independent_checkbox is not None:
                self._acf_gate_blocked = False
                if is_arm64():
                    self.experimental_acf_independent_checkbox.setChecked(False)
                    self.experimental_acf_independent_checkbox.setEnabled(False)
                    self.experimental_acf_independent_checkbox.setToolTip("Disabled: SLSsteam is unavailable on ARM64 architecture.")
                    self._acf_gate_blocked = True
                elif not sls_detected:
                    self.experimental_acf_independent_checkbox.setChecked(False)
                    self.experimental_acf_independent_checkbox.setEnabled(False)
                    tooltip_msg = "Disabled: SLSsteam config.yaml or SLSsteam installation not detected."
                    if not config_path.exists():
                        tooltip_msg = "Disabled: SLSsteam config.yaml not found."
                    elif not sls_paths.get("detected", False):
                        tooltip_msg = "Disabled: SLSsteam installation not detected."
                    self.experimental_acf_independent_checkbox.setToolTip(tooltip_msg)
                    # The gate may be reacting to a transient detection failure.
                    # Remember not to persist its forced-off state over the user's choice.
                    self._acf_gate_blocked = True
                else:
                    self.experimental_acf_independent_checkbox.setEnabled(True)
        except Exception as e:
            logger.warning(f"Error checking SLS requirements: {e}")

        # Apply initial state
        try:
            if (self.experimental_acf_independent_checkbox is not None
                    and self.experimental_acf_independent_checkbox.isChecked()):
                self._on_experimental_acf_toggled(True)
        except Exception as _silent_err:
            logger.debug("[settings] _after_page_built: ignored %s", _silent_err, exc_info=False)

    def update_plugins_tab_visibility(self) -> None:
        """Retained for backward compatibility; plugins are now inside at0-m."""
        pass

    def _on_tab_changed(self, index: int) -> None:
        """Handle tab change events."""
        tab_name = self.tab_widget.tabText(index)
        if tab_name and tab_name.lower() != "health":
            self._last_non_health_tab = tab_name
        if tab_name == "Health":
            # Sidebar arrival on an already-built page: refresh its tiles
            # from the cache only (no duplicate boot network check).
            if getattr(self, "health_sls_ver_btn", None) is not None:
                tabs.refresh_health_tab_status(self, automatic=True)
        elif (
            tab_name == "Providers"
            and not self.morrenus_tab_initialized
        ):
            self.morrenus_tab_initialized = True
            if self.morrenus_stats_widget:
                QTimer.singleShot(100, self.morrenus_stats_widget.refresh_stats)

        elif tab_name == "Tools":
            from ui.dialogs.settings_tabs.components_card import on_tools_tab_opened
            on_tools_tab_opened(self)

        elif tab_name == "LuaTools":
            if hasattr(self, "update_luatools_ui_status"):
                self.update_luatools_ui_status(validate=True)

    def _update_nav_item_sizes(self) -> None:
        """Dynamically distribute height across visible navigation items to fill sidebar cleanly."""
        if not hasattr(self, "_nav_list") or not self._nav_list:
            return
        visible_items = [
            self._nav_list.item(i)
            for i in range(self._nav_list.count())
            if not self._nav_list.item(i).isHidden()
        ]
        if not visible_items:
            return
        total_height = self._nav_list.viewport().height()
        if total_height <= 0:
            total_height = self._nav_list.height()
        if total_height <= 0:
            return

        count = len(visible_items)
        base_h = max(42, total_height // count)
        remainder = total_height - (base_h * count) if base_h * count < total_height else 0

        w = self._nav_list.width()
        for i, item in enumerate(visible_items):
            extra = 1 if i < remainder else 0
            item.setSizeHint(QSize(w - 12, base_h + extra))
            item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_nav_item_sizes()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._update_nav_item_sizes)

    # ── Signal Handlers & Delegation Slots ────────────────────────────────
    @pyqtSlot(object)
    def _handle_gateway_test_done(self, data) -> None:
        tabs.handle_gateway_test_done(self, data)

    @pyqtSlot(tuple)
    def _handle_assfixer_check_done(self, result) -> None:
        tabs.handle_assfixer_check_done(self, result)

    @pyqtSlot(object)
    def _handle_assfixer_repair_done(self, result) -> None:
        tabs.handle_assfixer_repair_done(self, result)

    @pyqtSlot(dict)
    def _handle_sls_version_check_done(self, result: dict) -> None:
        tabs.handle_sls_version_check_done(self, result)

    @pyqtSlot()
    def _on_denuvo_sync_finished(self) -> None:
        tabs.on_denuvo_sync_finished(self)

    def _update_asshead_status_ui(self) -> None:
        tabs.update_asshead_status_ui(self)

    def _update_achievements_button_state(self) -> None:
        tabs.update_achievements_button_state(self)

    def _test_single_gateway(self, gateway_key: str, btn, label: str) -> None:
        tabs.test_single_gateway(self, gateway_key, btn, label)

    def _on_isp_gateway_changed(self, index: int) -> None:
        tabs.on_isp_gateway_changed(self, index)

    def _on_experimental_acf_toggled(self, state) -> None:
        tabs.on_experimental_acf_toggled(self, state)

    def _on_clear_update_cache_clicked(self) -> None:
        tabs.on_clear_update_cache_clicked(self)

    def goldberg_checked_warning(self) -> None:
        tabs.goldberg_checked_warning(self)

    def goldberg_checked_warning_from_mode(self, mode_type) -> None:
        tabs.goldberg_checked_warning_from_mode(self, mode_type)

    def goldberg_warning_box(self, checkbox, warning: str) -> bool:
        return tabs.goldberg_warning_box(self, checkbox, warning)

    def uninstall_assela(self) -> None:
        tabs.uninstall_assela(self)

    # ── Style / Appearance Delegations ────────────────────────────────────
    def choose_accent_color(self) -> None:
        tabs.choose_accent_color(self)

    def reset_accent_color(self) -> None:
        tabs.reset_accent_color(self)

    def choose_bg_color(self) -> None:
        tabs.choose_bg_color(self)

    def reset_bg_color(self) -> None:
        tabs.reset_bg_color(self)

    def on_preset_changed(self, index: int) -> None:
        tabs.on_preset_changed(self, index)

    def choose_font(self) -> None:
        tabs.choose_font(self)

    def reset_font(self) -> None:
        tabs.reset_font(self)

    def update_font_button_text(self) -> None:
        tabs.update_font_button_text(self)

    def on_titlebar_position_changed(self, state: int) -> None:
        tabs.on_titlebar_position_changed(self, state)

    def _on_origins_toggled(self, state: int) -> None:
        tabs.on_origins_toggled(self, state)

    def _fade_origins_opacity(self) -> None:
        tabs.fade_origins_opacity(self)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        tabs.paint_origins_overlay(self, event)
        preset = self.settings.value("material_preset", "ocean", type=str) if self.settings else "ocean"
        if preset == "christmas":
            if not hasattr(self, "_snow_engine") or self._snow_engine is None:
                from ui.particles.snow_engine import SnowEngine
                self._snow_engine = SnowEngine(self, flake_count=65)
                self._snow_engine.start()
            elif not self._snow_engine.is_running():
                self._snow_engine.start()
            painter = QPainter(self)
            painter.setOpacity(0.20)
            self._snow_engine.paint(painter, self.width(), self.height())
        else:
            if hasattr(self, "_snow_engine") and self._snow_engine and self._snow_engine.is_running():
                self._snow_engine.stop()

    # ── Tools Delegations ─────────────────────────────────────────────────
    def run_schema_grabber_manually(self) -> None:
        tabs.run_schema_grabber_manually(self)

    def run_steamless_manually(self) -> None:
        tabs.run_steamless_manually(self)

    def run_steamless_aio_manually(self) -> None:
        tabs.run_steamless_aio_manually(self)

    def run_asshead_fixer(self) -> None:
        tabs.run_asshead_fixer(self)

    def run_denuvo_sync(self) -> None:
        tabs.run_denuvo_sync(self)

    def open_sls_config(self) -> None:
        tabs.open_sls_config(self)

    def restore_sls_backup(self) -> None:
        tabs.restore_sls_backup(self)

    # ── Static Helper Methods for Backward Compatibility ──────────────────
    @staticmethod
    def _is_too_dark(color: QColor) -> bool:
        return tabs.is_too_dark(color)

    @staticmethod
    def _is_too_close(accent: QColor, bg: QColor, threshold: int = 100) -> bool:
        return tabs.is_too_close(accent, bg, threshold)

    @staticmethod
    def _show_color_warning() -> None:
        tabs.show_color_warning()

    @staticmethod
    def _add_tool_button(layout: QVBoxLayout, text: str, tooltip: str, slot):
        return tabs.add_tool_button(layout, text, tooltip, slot)

    @staticmethod
    def _launch_terminal_command(cmd: list, cwd: str, needs_env: bool = False) -> bool:
        return tabs.launch_terminal_command(cmd, cwd, needs_env)

    @staticmethod
    def _toggle_api_key_visibility(input_field, toggle_btn) -> None:
        tabs.toggle_api_key_visibility(input_field, toggle_btn)

    # ── Dialog Lifecycle & Persistence ────────────────────────────────────
    def _stop_background_workers(self, timeout_ms: int = 5000) -> None:
        """Wait out any running QThread before this dialog is destroyed."""
        if hasattr(self, "_snow_engine") and self._snow_engine:
            self._snow_engine.stop()
        workers = []
        worker = getattr(self, "_manifest_worker", None)
        if worker is not None:
            workers.append(worker)
        for name in ("_sgdb_check_thread", "_plugin_manifest_worker"):
            extra = getattr(self, name, None)
            if extra is not None:
                workers.append(extra)
        for worker in (getattr(self, "_component_workers", None) or {}).values():
            if worker is not None:
                workers.append(worker)

        for w in workers:
            try:
                if w.isRunning():
                    w.requestInterruption()
            except RuntimeError as _silent_err:
                # Already torn down; nothing to wait for.
                logger.debug("[settings] _stop_background_workers: ignored %s", _silent_err, exc_info=False)

        for w in workers:
            try:
                if w.isRunning() and not w.wait(timeout_ms):
                    logger.warning(
                        "[Settings] Background worker still running after %dms; "
                        "detaching it so Qt does not abort on teardown.",
                        timeout_ms,
                    )
            except RuntimeError as _silent_err:
                logger.debug("[settings] _stop_background_workers: ignored %s", _silent_err, exc_info=False)

    def _save_all_settings(self) -> None:
        """Save all dialog settings to QSettings and disk."""
        try:
            if hasattr(self, "service_poll_timer") and self.service_poll_timer:
                self.service_poll_timer.stop()
            self._save_general_settings()
            self._save_download_settings()
            self._save_vapor_settings()
            self._save_style_settings()
            self.settings.sync()
            logger.info("All settings saved on close.")
        except Exception as e:
            import traceback
            logger.error(f"Error saving settings: {e}\n{traceback.format_exc()}")
            ThemedMessageBox.critical(
                self,
                "Error Saving Settings",
                f"An error occurred while saving settings:\n{e}\n\nSee log file for details."
            )

    # Settings has no Save / Cancel buttons: every way of closing it (the
    # power button, Esc, the window manager) saves. QDialog.closeEvent() calls
    # reject() on a visible dialog, so closing used to save and then
    # immediately run the "cancel" revert below, silently undoing the Hubcap
    # key, title bar position, Remember origins, Simplify Denuvo, ignore
    # online fixes, Workshop downloader, All games online and title bar
    # search changes. All three paths now go through accept().
    def _show_home_from_embedded(self) -> bool:
        """Embedded Esc/close means "go Home" in the hosting main window."""
        if not getattr(self, "_embedded", False) or getattr(self, "_embedded_paused", False):
            return False
        mw = getattr(self, "main_window", None) or self.parent()
        if mw is None or not hasattr(mw, "show_home"):
            return False
        if getattr(mw, "_shell_transitioning", False) or getattr(mw, "_shell_shutting_down", False):
            return False
        mw.show_home()
        return True

    def closeEvent(self, event) -> None:
        """Save settings and ensure no worker thread outlives this dialog."""
        if getattr(self, "_embedded", False):
            if self._show_home_from_embedded():
                event.accept()
                return
            if self.isVisible() and not getattr(self, "_embedded_paused", False):
                self._pause_for_embedded_hide()
            event.accept()
            return
        if self.isVisible() and not getattr(self, "_closing_saved", False):
            self.accept()
        event.accept()

    def _save_and_stop_workers(self) -> None:
        """Save once (caller sets ``_closing_saved``) and stop workers."""
        self._save_all_settings()
        self._stop_background_workers()
        if hasattr(self, "_origins_movie") and self._origins_movie:
            self._origins_movie.stop()
            self._origins_movie = None

    def _pause_for_embedded_hide(self) -> None:
        """Leaving the embedded page: save + stop workers, keep the widget."""
        if getattr(self, "_embedded_paused", False):
            return
        self._embedded_paused = True
        if not getattr(self, "_closing_saved", False):
            self._closing_saved = True
            self._save_and_stop_workers()

    def _resume_embedded(self) -> None:
        """Returning to the embedded page: fresh save snapshot, live again."""
        if not getattr(self, "_embedded_paused", False):
            return
        self._embedded_paused = False
        self._closing_saved = False
        self._capture_original_settings()
        timer = getattr(self, "service_poll_timer", None)
        if timer is not None:
            timer.start(2000)

    def accept(self) -> None:
        """Save all settings and close.

        Embedded, accept() must go Home through the shell like reject()
        does: the inherited QDialog.accept() would only hide the page
        and leave the shell on an invisible Settings page (blank window
        with just the centred titlebar).  Paused pages fall through to
        the save-once guard below, unchanged.
        """
        if getattr(self, "_embedded", False) and self._show_home_from_embedded():
            return
        if getattr(self, "_closing_saved", False):
            return
        self._closing_saved = True
        self._save_and_stop_workers()
        super().accept()

    def reject(self) -> None:
        """Esc / close: same as accept (there is no Cancel)."""
        if self._show_home_from_embedded():
            return
        self.accept()

    def _revert_to_original(self) -> None:
        """Undo the live-applied settings. Unused while Settings has no Cancel button."""
        self._stop_background_workers()
        self.settings.setValue("morrenus_api_key", self._original_morrenus_key)
        self.settings.setValue("titlebar_position", self._original_titlebar_position)
        if self.main_window and hasattr(self.main_window, "reposition_titlebar"):
            self.main_window.reposition_titlebar(self._original_titlebar_position)

        if hasattr(self, "_original_remember_origins"):
            self.settings.setValue("remember_origins", self._original_remember_origins)
        if hasattr(self, "_original_simplify_denuvo_status"):
            self.settings.setValue("simplify_denuvo_status", self._original_simplify_denuvo_status)
        if hasattr(self, "_original_ignore_online_fixes"):
            self.settings.setValue("luatools_ignore_online_fixes", self._original_ignore_online_fixes)
        if hasattr(self, "_original_enable_workshop_downloader"):
            self.settings.setValue(
                "enable_workshop_downloader", self._original_enable_workshop_downloader
            )
        for key in ("all_games_online", "all_games_online_beta"):
            original = getattr(self, f"_original_{key}", None)
            if original is None:
                self.settings.remove(key)
            else:
                self.settings.setValue(key, original)
        if hasattr(self, "_original_title_bar_search"):
            self.settings.setValue("title_bar_search_enabled", self._original_title_bar_search)
            if self.main_window and hasattr(self.main_window, "bottom_titlebar"):
                titlebar = getattr(self.main_window, "bottom_titlebar", None)
                if titlebar and hasattr(titlebar, "refresh_search_mode"):
                    titlebar.refresh_search_mode()

        if hasattr(self, "_origins_movie") and self._origins_movie:
            self._origins_movie.stop()
            self._origins_movie = None

        if hasattr(self, "service_poll_timer") and self.service_poll_timer:
            self.service_poll_timer.stop()

    def _save_general_settings(self) -> None:
        if hasattr(self, "api_key_input") and self.api_key_input is not None:
            api_key = self.api_key_input.text().strip()
            self.settings.setValue("morrenus_api_key", api_key)

        if hasattr(self, "steam_username_input") and self.steam_username_input is not None:
            self.settings.setValue("steam_username", self.steam_username_input.text().strip())
        if hasattr(self, "steam_password_input") and self.steam_password_input is not None:
            new_pass = self.steam_password_input.text()
            if new_pass:
                try:
                    from utils.helpers import encrypt_string
                    self._session_steam_password = new_pass
                    self.settings.setValue("steam_password", encrypt_string(new_pass))
                    self.settings.setValue("steam_password_session_only", encrypt_string(new_pass))
                    logger.info("[Settings] Saved encrypted Steam password locally.")
                except Exception as e:
                    logger.warning(f"Could not encrypt Steam password: {e}")
            elif new_pass == "":
                # User deliberately cleared the password field
                self.settings.remove("steam_password")
                self.settings.remove("steam_password_session_only")
        if hasattr(self, "log_level_combo") and self.log_level_combo is not None:
            self.settings.setValue("log_filter_level", self.log_level_combo.currentText())
        if hasattr(self, "log_category_combo") and self.log_category_combo is not None:
            self.settings.setValue("log_filter_category", self.log_category_combo.currentText())
        if hasattr(self, "ignore_online_fixes_checkbox") and self.ignore_online_fixes_checkbox is not None:
            self.settings.setValue(
                "luatools_ignore_online_fixes",
                self.ignore_online_fixes_checkbox.isChecked(),
            )

        try:
            from utils.logger import update_log_filters
            update_log_filters()
        except Exception as _silent_err:
            logger.debug("[settings] _save_general_settings: ignored %s", _silent_err, exc_info=False)

    def _save_download_settings(self) -> None:
        if self.sls_mode_checkbox is not None:
            self.settings.setValue("slssteam_mode", self.sls_mode_checkbox.isChecked())
        if hasattr(self, "sls_config_management_checkbox") and self.sls_config_management_checkbox is not None:
            self.settings.setValue(
                "sls_config_management",
                self.sls_config_management_checkbox.isChecked(),
            )
        if hasattr(self, "dl_location_combo") and self.dl_location_combo is not None:
            data = self.dl_location_combo.currentData() or ""
            if data != "custom":
                from utils.library_choice import set_preferences

                ask_cb = getattr(self, "ask_library_checkbox", None)
                set_preferences(data, ask_cb.isChecked() if ask_cb is not None else not data, self.settings)
        if hasattr(self, "library_mode_checkbox") and self.library_mode_checkbox is not None:
            self.settings.setValue("library_mode", self.library_mode_checkbox.isChecked())
        if hasattr(self, "auto_skip_single_choice_checkbox") and self.auto_skip_single_choice_checkbox is not None:
            self.settings.setValue(
                "auto_skip_single_choice",
                self.auto_skip_single_choice_checkbox.isChecked(),
            )
        # Only write this when Advanced actually built its widget. The old
        # else branch silently re-enabled probe_cdn on every Settings close,
        # even when the user had disabled it and never opened Advanced.
        if hasattr(self, "probe_cdn_checkbox") and self.probe_cdn_checkbox is not None:
            self.settings.setValue(
                "probe_cdn",
                self.probe_cdn_checkbox.isChecked(),
            )

        if hasattr(self, "manifest_provider_combo") and self.manifest_provider_combo is not None:
            self.settings.setValue(
                "manifest_provider",
                self.manifest_provider_combo.currentData() or "auto",
            )
        if hasattr(self, "custom_plugins_checkbox") and self.custom_plugins_checkbox is not None:
            self.settings.setValue(
                "custom_plugins_advanced",
                self.custom_plugins_checkbox.isChecked(),
            )

        if hasattr(self, "all_games_online_checkbox") and self.all_games_online_checkbox is not None:
            self.settings.setValue(
                "all_games_online",
                self.all_games_online_checkbox.isChecked(),
            )
        if self.use_lancache_checkbox is not None:
            self.settings.setValue(
                "use_lancache",
                self.use_lancache_checkbox.isChecked(),
            )
        if hasattr(self, "enable_stealth_proxy_checkbox") and self.enable_stealth_proxy_checkbox is not None:
            self.settings.setValue(
                "enable_stealth_proxy",
                self.enable_stealth_proxy_checkbox.isChecked(),
            )
        if hasattr(self, "stealth_proxy_mode_combo") and self.stealth_proxy_mode_combo is not None:
            self.settings.setValue(
                "stealth_proxy_mode",
                self.stealth_proxy_mode_combo.currentData() or "warp",
            )
        if hasattr(self, "stealth_proxy_wg_edit") and self.stealth_proxy_wg_edit is not None:
            self.settings.setValue(
                "stealth_proxy_wg_path",
                self.stealth_proxy_wg_edit.text().strip(),
            )
        if hasattr(self, "stealth_proxy_custom_edit") and self.stealth_proxy_custom_edit is not None:
            self.settings.setValue(
                "stealth_proxy_custom_url",
                self.stealth_proxy_custom_edit.text().strip(),
            )
        if hasattr(self, "prompt_steam_restart_checkbox") and self.prompt_steam_restart_checkbox is not None:
            self.settings.setValue(
                "prompt_steam_restart",
                self.prompt_steam_restart_checkbox.isChecked(),
            )
        if hasattr(self, "achievements_checkbox") and self.achievements_checkbox is not None:
            self.settings.setValue(
                "generate_achievements", self.achievements_checkbox.isChecked()
            )
        if hasattr(self, "rescan_library_checkbox") and self.rescan_library_checkbox is not None:
            self.settings.setValue(
                "rescan_library_after_download", self.rescan_library_checkbox.isChecked()
            )
        if self.auto_apply_goldberg_checkbox is not None:
            self.settings.setValue(
                "auto_apply_goldberg", self.auto_apply_goldberg_checkbox.isChecked()
            )

        if hasattr(self, "enable_workshop_downloader_checkbox") and self.enable_workshop_downloader_checkbox is not None:
            self.settings.setValue(
                "enable_workshop_downloader",
                self.enable_workshop_downloader_checkbox.isChecked(),
            )
        if self.workshop_steam_checkbox is not None:
            self.settings.setValue(
                "workshop_steam_enabled",
                self.workshop_steam_checkbox.isChecked(),
            )
        # Workshop fixed count is DDM-only in the UI; a disabled slider
        # (Omega selected) still holds its value, so saving it here
        # preserves the stored count across engine switches.
        _ws_slider = getattr(self, "workshop_max_dl_slider", None)
        if _ws_slider is not None:
            try:
                from utils.settings import normalize_max_downloads

                self.settings.setValue(
                    "workshop_max_downloads",
                    normalize_max_downloads(_ws_slider.value()),
                )
            except (RuntimeError, ValueError, TypeError, OverflowError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        # The legacy workshop auto-tune preference is deliberately not
        # written here any more (the toggle UI was removed); any stored
        # value is left untouched.
        if self.workshop_cell_id_input is not None:
            self.settings.setValue(
                "workshop_cell_id",
                self.workshop_cell_id_input.text().strip(),
            )


        # Save Soundtrack and Search Blacklist filtering toggles
        if hasattr(self, "filter_soundtracks_checkbox") and self.filter_soundtracks_checkbox is not None:
            self.settings.setValue("filter_soundtracks", self.filter_soundtracks_checkbox.isChecked())
        if hasattr(self, "filter_search_blacklist_checkbox") and self.filter_search_blacklist_checkbox is not None:
            self.settings.setValue("filter_search_blacklist", self.filter_search_blacklist_checkbox.isChecked())

        # Fake AppID DB toggle
        if hasattr(self, "fakeappid_db_integration_checkbox") and self.fakeappid_db_integration_checkbox is not None:
            old_val = self.settings.value("fakeappid_db_integration", False, type=bool)
            new_val = self.fakeappid_db_integration_checkbox.isChecked()
            self.settings.setValue("fakeappid_db_integration", new_val)
            if old_val != new_val:
                from utils.yaml_config_manager import get_user_config_path
                config_path = get_user_config_path()
                if config_path.exists():
                    try:
                        from utils.yaml_config_manager import check_and_merge_fakeappid_db, clean_fakeappid_db
                        if new_val:
                            check_and_merge_fakeappid_db(config_path)
                        else:
                            clean_fakeappid_db(config_path)
                    except Exception as ex:
                        logger.error(f"Failed to apply Fake AppID database integration changes: {ex}")

        # EOSProxy by default toggle
        if hasattr(self, "enable_eosproxy_default_checkbox") and self.enable_eosproxy_default_checkbox is not None:
            self.settings.setValue("enable_eosproxy_default", self.enable_eosproxy_default_checkbox.isChecked())

        # Download Animation setting
        if hasattr(self, "download_animation_combo") and self.download_animation_combo is not None:
            anim_val = self.download_animation_combo.currentData() or "standard"
            self.settings.setValue("download_animation", anim_val)
            if self.main_window and hasattr(self.main_window, "update_progress_bar_style"):
                self.main_window.update_progress_bar_style()

        # Remote Web UI toggle
        old_web_ui = self.settings.value("enable_remote_web_ui", False, type=bool)
        new_web_ui = self.remote_web_ui_checkbox.isChecked() if self.remote_web_ui_checkbox is not None else False
        old_port = self.settings.value("web_ui_port", 8765, type=int)
        new_port = self.web_ui_port_spinbox.value() if hasattr(self, "web_ui_port_spinbox") and self.web_ui_port_spinbox is not None else old_port

        self.settings.setValue("enable_remote_web_ui", new_web_ui)
        self.settings.setValue("web_ui_port", new_port)

        if self.main_window and hasattr(self.main_window, "toggle_web_server"):
            if old_web_ui != new_web_ui:
                if new_web_ui:
                    self.main_window.toggle_web_server(True, port=new_port)
                else:
                    self.main_window.toggle_web_server(False)
            elif new_web_ui and old_port != new_port:
                self.main_window.toggle_web_server(False)
                self.main_window.toggle_web_server(True, port=new_port)

        if hasattr(self, "update_interval_slider") and self.update_interval_slider:
            new_interval = self.update_interval_slider.value() * 5
            old_interval = getattr(self, "_original_update_interval", None)
            self.settings.setValue(
                "update_check_interval_minutes", new_interval
            )
            if old_interval is None or new_interval != old_interval:
                if self.main_window and hasattr(self.main_window, "apply_update_timer_settings"):
                    self.main_window.apply_update_timer_settings()

        if hasattr(self, "check_updates_on_boot_checkbox") and self.check_updates_on_boot_checkbox is not None:
            self.settings.setValue(
                "check_updates_on_boot",
                self.check_updates_on_boot_checkbox.isChecked()
            )
        if hasattr(self, "title_bar_search_checkbox") and self.title_bar_search_checkbox is not None:
            self.settings.setValue(
                "title_bar_search_enabled",
                self.title_bar_search_checkbox.isChecked(),
            )

        if hasattr(self, "update_provider_combo") and self.update_provider_combo:
            self.settings.setValue(
                "update_check_api_provider",
                self.update_provider_combo.currentData() or "auto"
            )

        # Persist the Downloads sliders only when the Downloads page was
        # actually built. Writing defaults here would silently overwrite a
        # stored preference whenever the user opened and closed Settings
        # without visiting Downloads (or after its widgets were destroyed).
        # Disabled sliders (wrong engine selected) still hold their value,
        # so switching engines preserves each engine's own preference. The
        # legacy auto-tune preference is deliberately left untouched: it is
        # no longer written by this UI and is ignored by the download path.
        max_slider = getattr(self, "max_downloads_slider", None)
        if max_slider is not None:
            try:
                from utils.settings import normalize_max_downloads

                val = normalize_max_downloads(max_slider.value())
                self.settings.setValue("max_downloads", val)
            except (RuntimeError, ValueError, TypeError, OverflowError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        # The speed slider is a fixed 0..1000 tick range over a smaller
        # display range (manual max or Auto estimate, expanded to include
        # the current limit), but ticks are display-only: the saved value
        # is the dialog's pending exact scalar (the stored value at page
        # build, replaced only by a genuine slider move).  Saving an
        # untouched dialog -- or one where only range/mode/max changed --
        # therefore preserves the exact cap (e.g. 0.015 MB/s at a 20 MB/s
        # range, 12.9 MB/s at a 1000 MB/s range) instead of quantizing it
        # to the nearest tick.  The tick conversion remains only as a
        # fallback for a built page that somehow never set the pending
        # scalar.  The range mode and manual max persist alongside it --
        # the learned observed estimate is independent and is only
        # written when the user pressed Reset estimate, never as a side
        # effect of saving the slider.  Each widget group is saved in its
        # own guard so a destroyed widget cannot block the others.
        speed_slider = getattr(self, "download_speed_limit_slider", None)
        if speed_slider is not None:
            try:
                from utils.settings import (
                    DOWNLOAD_SPEED_LIMIT_SETTING_KEY,
                    clamp_download_speed_limit_mbps,
                    download_speed_slider_tick_to_mbps,
                    get_download_speed_effective_range_max_mbps,
                )

                pending_mbps = getattr(self, "_download_speed_limit_pending_mbps", None)
                if pending_mbps is not None:
                    speed_mbps = clamp_download_speed_limit_mbps(pending_mbps)
                else:
                    range_max_mbps = getattr(self, "_download_speed_limit_range_mbps", None)
                    if range_max_mbps is None:
                        range_max_mbps = get_download_speed_effective_range_max_mbps(self.settings)
                    speed_mbps = download_speed_slider_tick_to_mbps(
                        speed_slider.value(), range_max_mbps
                    )
                self.settings.setValue(DOWNLOAD_SPEED_LIMIT_SETTING_KEY, speed_mbps)
            except (RuntimeError, ValueError, TypeError, OverflowError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        speed_auto_cb = getattr(self, "download_speed_limit_auto_checkbox", None)
        if speed_auto_cb is not None:
            try:
                from utils.settings import (
                    DOWNLOAD_SPEED_RANGE_MODE_AUTO,
                    DOWNLOAD_SPEED_RANGE_MODE_MANUAL,
                    DOWNLOAD_SPEED_RANGE_MODE_SETTING_KEY,
                )

                self.settings.setValue(
                    DOWNLOAD_SPEED_RANGE_MODE_SETTING_KEY,
                    DOWNLOAD_SPEED_RANGE_MODE_AUTO
                    if speed_auto_cb.isChecked()
                    else DOWNLOAD_SPEED_RANGE_MODE_MANUAL,
                )
            except (RuntimeError, ValueError, TypeError, OverflowError, AttributeError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        speed_max_spin = getattr(self, "download_speed_limit_max_spinbox", None)
        if speed_max_spin is not None:
            try:
                from utils.settings import (
                    DOWNLOAD_SPEED_MAX_SETTING_KEY,
                    normalize_download_speed_max_mbps,
                )

                self.settings.setValue(
                    DOWNLOAD_SPEED_MAX_SETTING_KEY,
                    normalize_download_speed_max_mbps(speed_max_spin.value()),
                )
            except (RuntimeError, ValueError, TypeError, OverflowError, AttributeError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if getattr(self, "_download_speed_observed_reset_pending", False):
            try:
                from utils.settings import clear_download_speed_observation

                if clear_download_speed_observation(self.settings):
                    self._download_speed_observed_reset_pending = False
            except (RuntimeError, ValueError, TypeError, OverflowError, AttributeError) as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if getattr(self, "download_region_combo", None) is not None:
            # Single resolver shared with the Downloads-tab preview: a
            # blank/invalid custom entry saves as Auto (0), exactly as
            # previewed.
            from utils.settings import resolve_download_region_cell

            data = self.download_region_combo.currentData()
            txt = (
                self.download_cell_id_input.text()
                if data == "custom" and getattr(self, "download_cell_id_input", None) is not None
                else ""
            )
            self.settings.setValue(
                "download_cell_id", resolve_download_region_cell(data, txt)
            )
        if getattr(self, "download_engine_combo", None) is not None:
            from core.download_engine import set_selected_download_engine

            set_selected_download_engine(
                self.settings, self.download_engine_combo.currentData()
            )


        if hasattr(self, "depot_toggles"):
            for tag, (btn, skey) in self.depot_toggles.items():
                try:
                    is_hidden = not btn.isChecked()
                    self.settings.setValue(skey, is_hidden)
                except Exception as e:
                    logger.warning(f"Error saving depot toggle {skey}: {e}")
        if hasattr(self, "hide_macos_depots_checkbox") and self.hide_macos_depots_checkbox is not None:
            try:
                self.settings.setValue("hide_macos_depots", self.hide_macos_depots_checkbox.isChecked())
            except RuntimeError as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if hasattr(self, "hide_android_depots_checkbox") and self.hide_android_depots_checkbox is not None:
            try:
                self.settings.setValue("hide_android_depots", self.hide_android_depots_checkbox.isChecked())
            except RuntimeError as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if hasattr(self, "show_hidden_depots_selector_checkbox") and self.show_hidden_depots_selector_checkbox is not None:
            try:
                self.settings.setValue("show_hidden_depots_in_selector", self.show_hidden_depots_selector_checkbox.isChecked())
            except RuntimeError as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if getattr(self, "classic_depot_selector_checkbox", None) is not None:
            try:
                self.settings.setValue("use_classic_depot_selector", self.classic_depot_selector_checkbox.isChecked())
            except RuntimeError as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if getattr(self, "ignore_steam_demos_checkbox", None) is not None:
            try:
                self.settings.setValue("ignore_steam_demos", self.ignore_steam_demos_checkbox.isChecked())
            except RuntimeError as _silent_err:
                logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)
        if hasattr(self, "isp_gateway_combo") and self.isp_gateway_combo is not None:
            mode = self.isp_gateway_combo.currentData() or "auto"
            self.settings.setValue("isp_bypass_mode", mode)
            self.settings.setValue("isp_bypass_hubcap", mode != "disabled")
            if mode == "disabled":
                try:
                    from utils.isp_bypass import TorManager
                    TorManager.stop_tor()
                except Exception as _silent_err:
                    logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)

        self._save_experimental_acf_setting()

    def _save_experimental_acf_setting(self) -> None:
        if hasattr(self, "experimental_acf_independent_checkbox") and self.experimental_acf_independent_checkbox is not None:
            if getattr(self, "_acf_gate_blocked", False):
                # The prerequisite gate disabled/unchecked this control. Don't
                # overwrite the user's stored preference with the gated value.
                return
            is_enabled = self.experimental_acf_independent_checkbox.isChecked()
            old_acf = getattr(self, "_original_experimental_acf", None)
            self.settings.setValue("experimental_acf_independent", is_enabled)
            if is_enabled and (old_acf is None or is_enabled != old_acf):
                try:
                    from utils.yaml_config_manager import ensure_slssteam_prerequisites
                    ensure_slssteam_prerequisites()
                except Exception as _silent_err:
                    logger.debug("[settings] _save_download_settings: ignored %s", _silent_err, exc_info=False)

    def _save_vapor_settings(self) -> None:
        """Save all at0-m / Vapor settings."""
        cb = getattr(self, "enable_at0m_checkbox", None) or getattr(self, "enable_vapor_checkbox", None)
        if cb is not None:
            val = cb.isChecked()
            self.settings.setValue("enable_at0m", val)
            self.settings.setValue("enable_vapor", val)
            self.settings.setValue("use_native_steam_download", val)
            try:
                from utils.yaml_config_manager import (
                    get_user_config_path,
                    update_yaml_boolean_value,
                )
                cfg = get_user_config_path()
                update_yaml_boolean_value(cfg, "Plugins", val)
            except Exception as e:
                logger.debug(f"Error syncing SLS Plugins setting: {e}")

        du_cb = getattr(self, "at0m_disable_updates_checkbox", None) or getattr(self, "vapor_disable_updates_checkbox", None)
        if du_cb is not None:
            val = du_cb.isChecked()
            self.settings.setValue("at0m_disable_updates", val)
            self.settings.setValue("vapor_disable_updates", val)
            try:
                from utils.yaml_config_manager import (
                    get_user_config_path,
                    update_yaml_boolean_value,
                )
                cfg = get_user_config_path()
                update_yaml_boolean_value(cfg, "DisableUpdates", val)
            except Exception as e:
                logger.warning(f"Error syncing SLS DisableUpdates setting: {e}")

        act_combo = getattr(self, "at0m_download_action_combo", None) or getattr(self, "vapor_download_action_combo", None)
        if act_combo is not None:
            action = act_combo.currentData() or "ask"
            self.settings.setValue("at0m_default_download_action", action)
            self.settings.setValue("vapor_default_download_action", action)
            self.settings.setValue("native_steam_default_action", action)

        dlc_act_combo = getattr(self, "at0m_dlc_action_combo", None)
        if dlc_act_combo is not None:
            dlc_action = dlc_act_combo.currentData() or "ask"
            self.settings.setValue("at0m_default_dlc_action", dlc_action)

        start_combo = getattr(self, "at0m_start_mode_combo", None) or getattr(self, "vapor_start_mode_combo", None)
        if start_combo is not None:
            start_act = start_combo.currentData() or "immediate"
            self.settings.setValue("at0m_start_download_action", start_act)
            self.settings.setValue("vapor_start_download_action", start_act)
            self.settings.setValue("at0m_start_download_immediately", start_act == "immediate")
            self.settings.setValue("vapor_start_download_immediately", start_act == "immediate")
        elif hasattr(self, "vapor_start_immediate_checkbox") and self.vapor_start_immediate_checkbox is not None:
            self.settings.setValue(
                "vapor_start_download_immediately",
                self.vapor_start_immediate_checkbox.isChecked(),
            )

    def _save_style_settings(self) -> bool:
        return tabs.save_style_settings(self)
