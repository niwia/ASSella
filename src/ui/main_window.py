import atexit
import logging
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from collections import OrderedDict, deque
from queue import Queue
from typing import Dict, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from managers.app_update_manager import AppUpdateManager
from managers.game_manager import GameManager
from managers.job_queue_manager import JobQueueManager
from managers.task_manager import TaskManager
from managers.ui_state_manager import UIStateManager
from ui.bottom_titlebar import BottomTitleBar
from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.main_window_mixins import (
    DIALOG_WAIT_SECONDS,
    MainWindowNavigationMixin,
    MainWindowSelfUpdateMixin,
    MainWindowSystemStatusMixin,
    MainWindowUpdateAllMixin,
    MainWindowWebBridgeMixin,
)
from ui.shell_pages import SHELL_PAGES
from ui.widgets import (
    ResizeHandle,
    SimplifiedTerminalWidget,
)
from ui.widgets.elided_label import ElidedLabel
from utils.logger import qt_log_handler
from utils.paths import Paths
from utils.settings import get_settings, is_canary_welcome_needed
from utils.task_runner import TaskRunner
from utils.web_server import WebServerManager

logger = logging.getLogger(__name__)

# Re-export backward-compatible base class alias if imported externally
FramelessWindow = QMainWindow


class MainWindow(
    FramelessWindow,
    MainWindowNavigationMixin,
    MainWindowUpdateAllMixin,
    MainWindowSystemStatusMixin,
    MainWindowSelfUpdateMixin,
    MainWindowWebBridgeMixin,
):
    """Main application window."""

    refresh_system_status_signal = pyqtSignal()
    plugin_check_ready_signal = pyqtSignal(list)
    notify_sls_watcher_crashed_signal = pyqtSignal()
    # Signal used to safely invoke a callable on the main thread from a background thread.
    # Using a typed signal instead of Q_ARG(object, fn) avoids PyQt6 GIL/metatype crashes.
    _main_thread_callable = pyqtSignal(object)

    def _emit_to_main(self, fn) -> None:
        """Queue ``fn`` on the main thread, tolerating a window already torn down.

        Daemon workers can finish after shutdown, when emitting on the
        deleted C++ window raises RuntimeError. The work they post is moot
        then: the widget it would update is gone too.
        """
        try:
            self._main_thread_callable.emit(fn)
        except RuntimeError:
            pass

    def __init__(self):
        super().__init__()
        self.refresh_system_status_signal.connect(self.refresh_system_status)
        self.plugin_check_ready_signal.connect(self._on_plugin_check_ready)
        self.notify_sls_watcher_crashed_signal.connect(self.notify_sls_filewatcher_crashed)
        self._main_thread_callable.connect(self._run_on_main_thread)
        self._steamdb_verified = False
        self._steamdb_check_running = False
        self.resize_handles: Dict[str, ResizeHandle] = {}
        self.key_sequence = deque(maxlen=4)
        self.target_sequence = ["l", "a", "i", "n"]
        self.settings = None
        self.accent_color = None
        self.background_color = None
        self.task_manager = None
        self.ui_state = None
        self.job_queue = None
        self.game_manager = None
        self.exit_shortcut = None
        self.sequence_timeout = None
        self.central_widget = None
        self.layout = None
        self.titlebar_position = None
        self.bottom_titlebar = None

        self.downloads_bar = None
        self.downloads_bar_wrapper = None
        self.downloads_bar_name = None
        self.downloads_bar_detail = None
        self.downloads_bar_percent = None
        self.downloads_bar_progress = None
        self.downloads_bar_icon = None
        self._downloads_bar_fill_percent = 0
        self._downloads_bar_fill_hex = None
        self._downloads_bar_track_hex = None
        self._downloads_bar_ink_hex = None
        self._downloads_bar_styling = False
        self.downloads_surface = None
        self._downloads_open = False
        self._downloads_saved_visibility = None
        self._downloads_last_state = None
        self._downloads_active_info = ("", "", "", None)
        self._downloads_queue_rows = []
        self._downloads_queue_count = 0
        self._downloads_escape_shortcut = None
        # Inline shell navigation: one page at a time in this window.
        self._shell_page = "home"
        self._shell_previous_page = "home"
        self._settings_dialog = None
        self._library_dialog = None
        self._shell_transitioning = False
        self._shell_shutting_down = False
        self.main_container = None
        self.main_layout = None
        self.drop_zone_container = None
        self.drop_zone_layout = None
        self.status_pager = None
        self.pager_row = None
        self.pager_row_layout = None
        self.drop_text_label = None
        self.active_hubcap_label = None
        self.add_game_button = None
        self.dashboard_widget = None
        self.usage_value = None
        self.expiry_value = None
        self.update_all_btn = None
        self.steam_updates_value = None
        self.stealth_status_value = None
        self.sls_lbl = None
        self.sls_status_value = None
        self.slssteam_lbl = None
        self.slssteam_status_value = None
        self.denuvo_sync_lbl = None
        self.denuvo_sync_value = None
        self._denuvo_sync_status = "Idle"

        self.progress_container = None
        self.progress_layout = None
        self.progress_bar = None
        self.speed_label = None
        # Plain-Python mirror of the progress widgets, published for the web UI.
        # The web server answers requests on its own threads and must never read
        # QWidget state, so the GUI thread refreshes this snapshot instead.
        self._web_status_snapshot = {
            "progress": 0,
            "progress_visible": False,
            "speed": "",
            "speed_visible": False,
        }
        self.progress_controls_widget = None
        self.media_pause_button = None
        self.media_cancel_button = None
        self.bottom_widget = None
        self.bottom_layout = None
        self.log_output = None
        self.stacked_terminal_widget = None
        self.simplified_terminal = None
        self.stats_task_runner = None
        self._autofetch_on_boot_done = False
        self._autofetch_runner = None

        self.update_check_timer = None
        self._tool_update_status = "checking"
        self._tool_update_available_flag = False
        self._tool_update_check_running = False
        self._tool_update_recheck = False
        self._latest_remote_version = ""
        self._latest_update_source = ""
        # Track appids whose manifests have already been auto-fetched in this session
        self._autofetched_appids: set = set()

        self._setup_window_properties()
        self._initialize_managers()
        self._setup_ui()

        # Core denies Hubcap fallback by default; install the one UI prompt that
        # can approve it from a background handoff/recovery worker.
        try:
            from ui.dialogs.hubcap_fallback_prompt import (
                install_hubcap_fallback_prompt,
            )

            install_hubcap_fallback_prompt(self)
        except Exception as e:
            logger.debug("[MainWindow] Hubcap fallback prompt unavailable: %s", e)

        # Connect update progress signals after UI is initialized
        self.game_manager.update_check_progress.connect(
            self.simplified_terminal.set_updates_checking_progress
        )
        self.game_manager.all_updates_checked.connect(
            lambda: self.simplified_terminal.set_updates_checking_progress(-1, -1)
        )

        # Deferred refresh: run after the event loop processes the UI construction
        # so update_stats and refresh_system_status always see fully built widgets
        QTimer.singleShot(0, self._deferred_post_init_refresh)
        self._setup_resize_handles()
        if self.ui_state:
            self.ui_state.apply_style_settings()
        self.update_nerd_mode()
        self._setup_key_sequence_detector()
        self._setup_exit_shortcut()
        self._setup_update_timer()
        self._setup_system_status_timer()
        self._setup_gui_stall_watchdog()
        self.check_tool_updates()

        # Start Web Server on startup if enabled
        enable_web_ui = self.settings.value("enable_remote_web_ui", False, type=bool)
        if enable_web_ui:
            port = self.settings.value("web_ui_port", 8765, type=int)
            self.toggle_web_server(True, port=port)
        else:
            self._update_web_ui_status_label()

        # Trigger SLSsteam boot updates and config checks sequentially in a background thread
        from utils.assfixer import run_boot_config_check

        # Warm up Byparr and verify SteamDB Cloudflare bypass in the background.
        # Deferred on purpose: Byparr spawns a headless Chromium, which costs
        # seconds of CPU and RAM. Doing that while the library scan and the
        # update check are still running is what made the window feel stuck
        # right after boot.
        self._schedule_steamdb_warmup()

        def run_boot_checks():
            try:
                from utils.slssteam_integration import check_slssteam_binary_is_latest
                check_slssteam_binary_is_latest()
            except Exception as e:
                logger.debug(f"SLS binary boot version check skipped/failed: {e}")
            run_boot_config_check()

            # Pre-warm static depots.ini cache in background so opening Game Details has zero latency
            try:
                from core.ini_parser import parse_depots_ini
                parse_depots_ini()
            except Exception as e:
                logger.debug(f"depots.ini background warmup skipped/failed: {e}")

            # Plugin check (background thread): only works out what would
            # change (retired / remotely disabled plugins, missing family
            # plugins, updates). The user is asked before anything happens.
            try:
                from utils.plugin_manager import plan_plugin_maintenance
                actions = plan_plugin_maintenance()
                if actions:
                    self.plugin_check_ready_signal.emit(actions)
            except Exception as e:
                logger.debug(f"Plugin boot check skipped/failed: {e}")

            # The ProtonDB prefetch is queued behind the update check instead
            # of running here: it issues one HTTP request per installed game,
            # and doing that while the manifest check is still hammering Steam
            # is what made the first minute after boot feel crowded.

            # Run Denuvo cache prefetch and clean SLS config of any accidental blocklists (runs ONCE on v2.5.5 launch)
            try:
                from core.ratings import sync_denuvo_cache_and_config
                if self.settings and not self.settings.value("denuvo_config_cleaned_v255", False, type=bool):
                    from utils.yaml_config_manager import (
                        clean_denuvo_games_section,
                        get_user_config_path,
                    )
                    cfg = get_user_config_path()
                    if cfg and cfg.exists():
                        clean_denuvo_games_section(cfg)
                    self.settings.setValue("denuvo_config_cleaned_v255", True)
                    logger.info("Executed one-time SLS Denuvo blocklist cleanup for v2.5.5")
                sync_denuvo_cache_and_config(main_window=self, force=False)
            except Exception as e:
                logger.debug(f"Denuvo boot prefetch skipped/failed: {e}")

            # Safely refresh system status labels on the main window dashboard
            self.refresh_system_status_signal.emit()

            # Clean up orphaned non-installed search thumbnails from disk cache
            try:
                from utils.image_fetcher import ImageFetcher
                ImageFetcher.cleanup_uninstalled_cache()
            except Exception as e:
                logger.debug(f"Image cache cleanup skipped/failed: {e}")

        threading.Thread(target=run_boot_checks, daemon=True).start()

        # Show the Canary welcome slideshow on first launch. This replaced the
        # older Training Wheels Protocol dialog, which was removed: every action
        # it offered (recommended settings, config check/repair, SLS install +
        # version tiles) already exists in Settings -> Health.
        if is_canary_welcome_needed():
            QTimer.singleShot(1000, self._show_canary_welcome)
            QTimer.singleShot(4000, self._check_legacy_plugins_startup)
        else:
            QTimer.singleShot(1500, self._check_legacy_plugins_startup)

        QTimer.singleShot(3000, self._start_cef_store_injector)

    def _start_cef_store_injector(self) -> None:
        """Start the standalone CEF Store button injector if enabled and not managed by Uran."""
        try:
            from utils import store_patch
            from utils.cef_store_injector import get_cef_injector
            from utils.settings import get_settings

            state = store_patch.resolve_store_button_state()
            if (
                get_settings().value("at0m_enabled", False, type=bool)
                and state["owner"] == "assella"
            ):
                get_cef_injector().start()
        except Exception as e:
            logger.debug(f"[MainWindow] CEF store injector start skipped: {e}")

    def _on_plugin_check_ready(self, actions: list) -> None:
        """Ask the user what to do about the plugin check findings."""
        try:
            from ui.dialogs.plugin_check_dialog import PluginCheckDialog
            from utils.plugin_manager import apply_plugin_actions, snooze_plugin_actions

            dlg = PluginCheckDialog(actions, parent=self, accent_color=getattr(self, "accent_color", "#a1c9fd"))
            dlg.exec()
            if dlg.choice == "apply":
                chosen = dlg.selected()
                for msg in apply_plugin_actions(chosen):
                    logger.info(f"[PluginCheck] {msg}")
                snooze_plugin_actions(dlg.unselected())  # unticked = declined
            elif dlg.choice == "never":
                snooze_plugin_actions(actions)
        except Exception as e:
            logger.warning(f"[MainWindow] Plugin check prompt failed: {e}")

    def _check_legacy_plugins_startup(self) -> None:
        """Check for legacy or foreign plugins on startup and prompt user if needed."""
        try:
            from utils.plugin_manager import check_and_prompt_legacy_plugins
            check_and_prompt_legacy_plugins(parent_window=self)
        except Exception as e:
            logger.debug(f"[MainWindow] Error checking legacy plugins on startup: {e}")

    def _show_canary_welcome(self) -> None:
        """Display the Canary Welcome Slideshow onboarding dialog."""
        try:
            from ui.dialogs.canary_welcome_dialog import CanaryWelcomeDialog
            dlg = CanaryWelcomeDialog(parent=self, manual=False)
            dlg.exec()
        except Exception as e:
            logger.error(f"Failed to display Canary Welcome dialog: {e}", exc_info=True)

    def _prompt_experimental_features_once_if_needed(self) -> None:
        """Prompt user once on startup to try experimental features if not already enabled."""
        has_prompted = self.settings.value("has_prompted_experimental", False, type=bool)
        isp_bypass = self.settings.value("isp_bypass_hubcap", True, type=bool)
        sls_acf = self.settings.value("experimental_acf_independent", False, type=bool)

        if not has_prompted and (not isp_bypass or not sls_acf):
            dlg = QDialog(self)
            dlg.setWindowTitle("Experimental Features — Try & Feedback")
            dlg.setFixedWidth(540)
            dlg.setStyleSheet("""
                QDialog {
                    background-color: #1a1b26;
                    color: #a9b1d6;
                    border: 1px solid #3b4261;
                    border-radius: 8px;
                }
                QLabel { color: #c0caf5; }
                QCheckBox { color: #7aa2f7; font-size: 13px; font-weight: bold; }
                QCheckBox::indicator { width: 16px; height: 16px; }
                QPushButton {
                    background-color: #3b4261;
                    color: #c0caf5;
                    border: none;
                    border-radius: 4px;
                    padding: 8px 16px;
                    font-weight: bold;
                }
                QPushButton:hover { background-color: #7aa2f7; color: #15161e; }
            """)

            layout = QVBoxLayout(dlg)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(10)

            title_lbl = QLabel("Try ASSella Experimental Features!", dlg)
            title_lbl.setStyleSheet("font-size: 16px; font-weight: bold; color: #7aa2f7;")
            layout.addWidget(title_lbl)

            desc_lbl = QLabel(
                "Enhance your download stability and Steam integration by testing our experimental features. "
                "You can change these anytime in Settings -> Experimental.",
                dlg,
            )
            desc_lbl.setWordWrap(True)
            desc_lbl.setStyleSheet("color: #a9b1d6; font-size: 12px; margin-bottom: 6px;")
            layout.addWidget(desc_lbl)

            chk_isp = QCheckBox("Enable ISP Bypass (Hubcap API)", dlg)
            chk_isp.setChecked(True)
            layout.addWidget(chk_isp)

            isp_sub = QLabel(
                "Bypasses ISP DNS censorship on Hubcap API requests using Google/Cloudflare DNS (1.1.1.1/8.8.8.8) "
                "with background Tor fallback. (Only affects API calls, not game file downloads).",
                dlg,
            )
            isp_sub.setWordWrap(True)
            isp_sub.setStyleSheet("color: #565f89; font-size: 11px; margin-left: 22px; margin-bottom: 8px;")
            layout.addWidget(isp_sub)

            chk_acf = QCheckBox("Enable 'Let SLS handle ACF' (Native ACF Mode)", dlg)
            chk_acf.setChecked(True)
            layout.addWidget(chk_acf)

            acf_sub = QLabel(
                "Delegates .acf file creation and updates directly to Steam via SLSsteam API instead of writing them manually. "
                "Fixes 'Content Encrypted' errors, play instantly without Steam restarts, and clean native uninstallation.",
                dlg,
            )
            acf_sub.setWordWrap(True)
            acf_sub.setStyleSheet("color: #565f89; font-size: 11px; margin-left: 22px; margin-bottom: 12px;")
            layout.addWidget(acf_sub)

            btn_box = QHBoxLayout()
            btn_box.addStretch()

            skip_btn = QPushButton("Skip for Now", dlg)
            skip_btn.setStyleSheet("background-color: transparent; color: #565f89;")
            skip_btn.clicked.connect(dlg.reject)

            save_btn = QPushButton("Enable Selected & Continue", dlg)
            save_btn.clicked.connect(dlg.accept)

            btn_box.addWidget(skip_btn)
            btn_box.addWidget(save_btn)
            layout.addLayout(btn_box)

            res = dlg.exec()
            self.settings.setValue("has_prompted_experimental", True)
            if res == QDialog.DialogCode.Accepted:
                self.settings.setValue("isp_bypass_hubcap", chk_isp.isChecked())
                self.settings.setValue("experimental_acf_independent", chk_acf.isChecked())
                if chk_acf.isChecked():
                    try:
                        from utils.yaml_config_manager import ensure_slssteam_prerequisites
                        ensure_slssteam_prerequisites()
                    except Exception as e:
                        logger.debug(f"[MainWindow] Could not ensure SLSsteam prerequisites: {e}")

    def _setup_window_properties(self) -> None:
        """Configure basic window properties."""
        self.setWindowTitle("ASSELA")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)

        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            w = min(800, avail.width())
            h = min(486, avail.height())
            x = max(avail.x(), min(100, avail.x() + (avail.width() - w) // 2))
            y = max(avail.y(), min(100, avail.y() + (avail.height() - h) // 2))
            self.setGeometry(x, y, w, h)
        else:
            self.setGeometry(100, 100, 800, 486)

        from utils.color_utils import load_assella_app_icon
        app_icon = load_assella_app_icon()
        if not app_icon.isNull():
            self.setWindowIcon(app_icon)
        else:
            logger.warning("Could not load window icon from logo/icon.svg or fallbacks.")

        if sys.platform == "win32":
            MainWindow._setup_windows_taskbar()

    def _setup_exit_shortcut(self) -> None:
        """Setup Ctrl+Q shortcut to exit the application."""
        self.exit_shortcut = QShortcut(QKeySequence("Ctrl+Q"), self)
        self.exit_shortcut.activated.connect(self.close)
        logger.info("Ctrl+Q exit shortcut registered")

    def _setup_key_sequence_detector(self) -> None:
        """Setup key sequence detection for Easter egg."""
        self.sequence_timeout = QTimer(self)
        self.sequence_timeout.setSingleShot(True)
        self.sequence_timeout.timeout.connect(self.key_sequence.clear)

    def keyPressEvent(self, event) -> None:
        """Override keyPressEvent to detect key sequences."""
        if event.key() == Qt.Key.Key_Escape and getattr(
            self, "_downloads_open", False
        ):
            self.close_downloads_surface()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self._shell_current_page() not in (
            "home",
            "downloads",
        ):
            self.show_home()
            event.accept()
            return
        key_text = event.text().lower()

        if key_text:
            self.key_sequence.append(key_text)
            # Reset sequence after 3 seconds of inactivity
            self.sequence_timeout.start(3000)

            if list(self.key_sequence) == self.target_sequence:
                self._on_lain_sequence_activated()
                self.key_sequence.clear()

        super().keyPressEvent(event)

    def _on_lain_sequence_activated(self) -> None:
        """Handle L->A->I->N sequence activation."""
        logger.info("LAIN sequence detected!")
        self.open_lain_minigame()

    def open_lain_minigame(self) -> None:
        """Open the Serial Experiments Lain minigame."""
        from ui.dialogs.lain import LainMinigameDialog

        dialog = LainMinigameDialog(self)
        dialog.game_completed.connect(self.on_minigame_completed)
        dialog.exec()

    def on_minigame_completed(self, score: int) -> None:
        """Handle minigame completion."""
        logger.info(f"Lain minigame completed with score: {score}")
        ThemedMessageBox.information(
            self,
            "The Wired",
            f"Connection Terminated\n\nFinal Score: {score}",
        )

    @staticmethod
    def _setup_windows_taskbar() -> None:
        """Windows-specific taskbar configuration."""
        try:
            import ctypes

            app_id = "god.is.in.the.wired.accela"
            # noinspection PyUnresolvedReferences
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
        except (ImportError, AttributeError) as e:
            logger.warning(f"Could not set AppUserModelID: {e}")

    def _deferred_post_init_refresh(self) -> None:
        """Runs one event-loop tick after full UI construction.

        Guarantees update_stats and refresh_system_status always see fully
        built widgets even if the library scan completed before the UI was ready.
        """
        if self.simplified_terminal:
            self.simplified_terminal.update_stats()
        self.refresh_system_status()

    def _initialize_managers(self) -> None:
        """Initialize all manager classes."""
        self.settings = get_settings()
        if not self.settings.contains("update_check_api_provider"):
            self.settings.setValue("update_check_api_provider", "auto")

        self.accent_color = self.settings.value("accent_color", "#a1c9fd")
        self.background_color = self.settings.value("background_color", "#111318")

        self.task_manager = TaskManager(self)
        self.ui_state = UIStateManager(self)
        self.job_queue = JobQueueManager(self)
        self.game_manager = GameManager(self)
        self.app_update_manager = AppUpdateManager(self)

        # Initialize Web Server Manager
        self.web_command_queue = Queue()
        self.web_server_manager = WebServerManager(self, self.web_command_queue)
        self.web_command_timer = QTimer(self)
        self.web_command_timer.timeout.connect(self._process_web_commands)
        # The same GUI-thread timer publishes the progress state for the web UI.
        self.web_command_timer.timeout.connect(self._refresh_web_status_snapshot)
        # Timer is started/stopped dynamically when web server starts/stops

        logger.info("Starting initial game library scan...")
        self.game_manager.scan_complete.connect(self._on_initial_scan_complete)

        # Connect game manager signals to update the dashboard's elements & FAB loading state
        self.game_manager.library_updated.connect(self.update_dashboard_elements)
        self.game_manager.update_check_started.connect(
            lambda: self.simplified_terminal._on_update_check_started() if hasattr(self, "simplified_terminal") and self.simplified_terminal else None
        )
        self.game_manager.all_updates_checked.connect(self.update_dashboard_elements)
        self.game_manager.all_updates_checked.connect(
            lambda: self.simplified_terminal._on_update_check_finished() if hasattr(self, "simplified_terminal") and self.simplified_terminal else None
        )

        # AT0-M Sync: share the newest Hubcap key with katamari.conf.lua (which
        # Uran, Epsilon and the plugins read). Small file reads, off the GUI thread.
        if self.settings.value("atom_hubcap_sync_enabled", False, type=bool):
            def _sync_hubcap_key():
                try:
                    from utils.sls_lua_config import sync_hubcap_api_key

                    synced, msg = sync_hubcap_api_key(get_settings())
                    if synced:
                        logger.info(f"[AT0-M Sync] {msg}")
                except Exception as e:
                    logger.debug(f"[AT0-M Sync] startup sync skipped: {e}")

            threading.Thread(target=_sync_hubcap_key, name="hubcap-key-sync", daemon=True).start()

        # Initial stats fetch & optional Stealth proxy warm-up
        try:
            from utils.kuroko import warmup_stealth_proxy_async
            warmup_stealth_proxy_async(on_state_changed=self.refresh_system_status)
        except Exception as e:
            logger.debug(f"[MainWindow] Stealth warmup skipped: {e}")
        self.refresh_hubcap_stats()

        self.game_manager.scan_steam_libraries_async()

    def _on_initial_scan_complete(self, games_found: int) -> None:
        """Slot triggered when the initial library scan completes."""
        try:
            self.game_manager.scan_complete.disconnect(self._on_initial_scan_complete)
        except TypeError as e:
            logger.debug(f"[MainWindow] scan_complete signal already disconnected: {e}")

        # Routine network work that used to run next to the update check is
        # queued behind it, so the window settles first and the network is used
        # by one thing at a time.
        self._queue_after_update_check(self._run_boot_protondb_prefetch)

        if self.settings.value("check_updates_on_boot", True, type=bool):
            logger.info(f"Initial game library scan completed ({games_found} games found). Triggering staggered game updates check.")
            if self.game_manager:
                # Stagger by 2 seconds so the UI finishes rendering before Steam API storms begin
                self._gui_phase = "boot update check"
                QTimer.singleShot(2000, lambda: self.game_manager.check_game_updates_async())
        else:
            logger.info(f"Initial game library scan completed ({games_found} games found). Background boot updates check is disabled.")
            # No update check will run, so nothing will drain the queue.
            self._drain_after_update_check_queue()

        # Run depot key migration in the background (populates depot_keys.db from cached zips)
        self._run_depot_key_migration()

        # Scan once on startup for interrupted omega_factor downloads (.omega/job.json).
        self._start_incomplete_omega_scan()

    def _start_incomplete_omega_scan(self) -> None:
        """Scan Steam libraries & custom folders off the GUI thread for .omega/job.json."""
        if getattr(self, "_omega_resume_scan_started", False):
            return
        self._omega_resume_scan_started = True
        if not self.isVisible():
            return

        games_snapshot = (
            list(self.game_manager.get_all_games() or ())
            if self.game_manager
            else []
        )

        def _scan():
            from core.omega_resume import scan_incomplete_omega_jobs

            return scan_incomplete_omega_jobs(games=games_snapshot)

        self._omega_resume_runner = TaskRunner(self)
        try:
            self._omega_resume_runner.run(
                _scan,
                on_finished=self._on_incomplete_omega_jobs_found,
            )
        except Exception as e:
            logger.debug(f"[MainWindow] Startup omega resume scan skipped: {e}")

    def _retry_pending_omega_prompt(self) -> None:
        """Re-offer deferred resume jobs once the current job goes idle."""
        jobs = getattr(self, "_pending_omega_jobs", None)
        if not jobs:
            return
        if not self.isVisible():
            self._pending_omega_jobs = None
            return
        if self.task_manager and self.task_manager.is_processing:
            QTimer.singleShot(5000, self._retry_pending_omega_prompt)
            return
        self._pending_omega_jobs = None
        self._on_incomplete_omega_jobs_found(jobs)

    def _on_incomplete_omega_jobs_found(
        self, jobs, *, omega_conflict: bool = False
    ) -> bool:
        """Offer to resume interrupted omega_factor downloads discovered at startup.

        ``omega_conflict`` marks the fresh-launch collision flow: the same
        Resume/Later choices, with Discard relabelled Start Over (discard
        only that attempt's markers/intent, delete no game files, and tell
        the user to retry themselves after the reset).

        Returns True when this flow took ownership (prompt handled, or
        deferred into ``_pending_omega_jobs`` for retry), False when it
        did not (window not visible, or no job queue). Startup callers
        ignore the return value; TaskManager's conflict stash obeys it.
        """
        if not jobs or not self.isVisible():
            return False
        if self.task_manager and self.task_manager.is_processing:
            # A download/update is already running: defer the prompt
            # instead of dropping it for the whole session.
            self._pending_omega_jobs = list(jobs)
            QTimer.singleShot(5000, self._retry_pending_omega_prompt)
            return True
        if not self.job_queue:
            return False

        from ui.dialogs.themed_message_box import ThemedMessageBox
        from core.omega_resume import (
            build_resume_game_data,
            dismiss_incomplete_omega_job,
        )

        if len(jobs) == 1:
            job = jobs[0]
            depots_str = ", ".join(job.incomplete_depot_ids[:6])
            if len(job.incomplete_depot_ids) > 6:
                depots_str += f" (+{len(job.incomplete_depot_ids) - 6} more)"
            if getattr(job, "finalization_only", False):
                text = (
                    f"Downloaded content was found for '{job.game_name}' "
                    f"(AppID {job.app_id}) but installation finalization did not complete.\n\n"
                    "Would you like to finish finalizing it now (no download needed)?"
                )
            elif omega_conflict:
                text = (
                    f"A fresh download was refused for '{job.game_name}' "
                    f"(AppID {job.app_id}, depot(s): {depots_str}) because an "
                    "earlier unfinished attempt is still bound on disk.\n\n"
                    "Resume that original attempt, start over, or decide later?"
                )
            else:
                text = (
                    f"An interrupted download was found for '{job.game_name}' "
                    f"(AppID {job.app_id}, depot(s): {depots_str}).\n\n"
                    "Would you like to resume it now?"
                )
            if omega_conflict:
                informative_parts = [
                    "Resume continues the original attempt with its original "
                    "route/proxy guards. Start Over discards only this "
                    "attempt's job markers/intent — no installed or downloaded "
                    "game files are deleted — and does not retry for you: "
                    "after the reset, retry your download/verify yourself."
                ]
            else:
                informative_parts = [
                    "Some decryption keys are missing from cache; ASSella will attempt recovery from Hubcap."
                    if job.missing_key_depots
                    else f"Destination: {job.output_dir}"
                ]
            if getattr(job, "proxy_present", False):
                informative_parts.append(
                    "The interrupted job used a stealth proxy. Choosing Resume "
                    "does not consent to a direct connection: you will be asked "
                    "to supply a replacement proxy or explicitly choose direct."
                )
            if getattr(job, "filelist", None) and not getattr(
                job, "filelist_available", False
            ):
                informative_parts.append(
                    "The original selective file list is no longer available; "
                    "resuming will download the full depot(s)."
                )
            informative = "\n\n".join(informative_parts)
        else:
            lines = [
                f"- {j.game_name} (AppID {j.app_id}, {len(j.incomplete_depot_ids)} depot(s))"
                for j in jobs[:6]
            ]
            if len(jobs) > 6:
                lines.append(f"... and {len(jobs) - 6} more")
            text = (
                f"Found {len(jobs)} interrupted downloads on disk:\n\n"
                + "\n".join(lines)
                + "\n\nWould you like to resume them now?"
            )
            informative = (
                "Choose Start Over to discard these interrupted job markers "
                "without deleting files; you must retry any downloads yourself "
                "afterwards."
                if omega_conflict
                else "Choose Discard to ignore these interrupted job markers without deleting files."
            )

        choice = ThemedMessageBox.choices(
            self,
            "Incomplete Downloads Found",
            text,
            [("Resume", "resume"), ("Start Over", "start_over"), ("Later", "later")]
            if omega_conflict
            else [("Resume", "resume"), ("Discard", "discard"), ("Later", "later")],
            default="resume",
            severity="question",
            informative=informative,
        )
        if choice == "resume":
            for job in jobs:
                game_data, selected_depots, dest_path = build_resume_game_data(job)
                self.job_queue.add_resume_job(game_data, selected_depots, dest_path)
        elif choice in ("discard", "start_over"):
            discard_targets = []
            for job in jobs:
                # Bind the discard to the exact attempt that was prompted:
                # if a newer attempt replaced the spec in the meantime,
                # its state must survive this stale prompt.
                intent_fp = None
                if getattr(job, "install_intent", None):
                    from core.omega_resume import intent_fingerprint

                    intent_fp = intent_fingerprint(job.install_intent) or None
                discard_targets.append(
                    (
                        job.output_dir,
                        getattr(job, "job_id", None),
                        intent_fp,
                    )
                )

            def _discard_worker():
                failures = []
                removed_count = 0
                for out_dir, jid, fp in discard_targets:
                    try:
                        if dismiss_incomplete_omega_job(
                            out_dir,
                            expected_job_id=jid,
                            expected_intent_fingerprint=fp,
                        ):
                            removed_count += 1
                        else:
                            # Binding changed since the prompt (or the lease
                            # is held): surface the refusal, never silently
                            # treat a stale prompt as a successful reset.
                            failures.append(out_dir)
                            logger.warning(
                                f"Refused to discard incomplete Omega job at {out_dir}: "
                                "saved job/intent changed since the prompt"
                            )
                    except Exception as err:
                        failures.append(out_dir)
                        logger.warning(
                            f"Failed to discard incomplete Omega job at {out_dir}: {err}"
                        )
                if failures or (omega_conflict and removed_count):

                    def _surface_discard_result():
                        if failures:
                            ThemedMessageBox.warning(
                                self,
                                "Start Over Refused"
                                if omega_conflict
                                else "Discard Refused",
                                "The interrupted Omega attempt was NOT discarded "
                                "because it changed since the prompt (or is "
                                "currently in use). Nothing was removed and no "
                                "game files were deleted; resume or revisit "
                                "that attempt before starting over.\n\n"
                                + "\n".join(str(p) for p in failures),
                            )
                        else:
                            ThemedMessageBox.information(
                                self,
                                "Interrupted Attempt Discarded",
                                "The interrupted attempt's markers/intent were "
                                "discarded. No installed or downloaded game "
                                "files were deleted. Please retry your "
                                "download/verify yourself now.",
                            )

                    try:
                        poster = getattr(self, "_main_thread_callable", None)
                    except Exception:
                        poster = None
                    if poster is not None:
                        try:
                            poster.emit(_surface_discard_result)
                        except Exception as post_err:
                            logger.debug(
                                f"[MainWindow] Could not surface discard result: {post_err}"
                            )
                    else:
                        logger.debug(
                            "[MainWindow] Discard result could not be surfaced (no main-thread poster)"
                        )

            discard_thread = threading.Thread(
                target=_discard_worker,
                daemon=True,
                name="OmegaDiscardWorker",
            )
            self._omega_discard_thread = discard_thread
            discard_thread.start()
        return True

    def _queue_after_update_check(self, callback) -> None:
        """Run `callback` once, after the running (or next) update check ends.

        Work that is routine but network bound - the ProtonDB prefetch, the
        SteamDB warm-up - used to start in parallel with the boot update check.
        One thing at a time keeps the machine quiet while the window is still
        settling, which is the whole point of the calm boot.
        """
        queue = getattr(self, "_after_update_check_queue", None)
        if queue is None:
            queue = []
            self._after_update_check_queue = queue
        queue.append(callback)
        logger.debug(f"Queued {len(queue)} task(s) to run after the update check.")

        if getattr(self, "_after_update_check_connected", False):
            return
        self._after_update_check_connected = True
        try:
            # update_checks_finished covers the AT0-M stage too, so the queued
            # work really starts after every check of this cycle is over.
            self.game_manager.update_checks_finished.connect(
                self._drain_after_update_check_queue,
                Qt.ConnectionType.QueuedConnection,
            )
        except Exception as e:
            logger.debug(f"Could not connect the post-update-check queue: {e}")
            self._after_update_check_connected = False

    def _drain_after_update_check_queue(self) -> None:
        """Run everything that was waiting for the update check to finish."""
        queue = getattr(self, "_after_update_check_queue", None) or []
        self._after_update_check_queue = []
        if queue:
            logger.info(f"Running {len(queue)} routine task(s) queued behind the update check.")
        for callback in queue:
            try:
                callback()
            except Exception as e:
                logger.debug(f"Queued post-update-check task failed: {e}")

    def _run_boot_protondb_prefetch(self) -> None:
        """Queue ProtonDB ratings fetches for every installed game.

        Enqueue only: the fetches themselves run in a sequential worker thread,
        so this returns immediately.
        """
        try:
            from core.ratings import prefetch_protondb_for_appids

            if not self.game_manager:
                return
            all_appids = [
                str(g.get("appid", "0"))
                for g in self.game_manager.get_all_games()
                if g.get("appid") and str(g.get("appid")) not in ("0", "N/A", "unknown")
            ]
            if all_appids:
                prefetch_protondb_for_appids(all_appids)
                logger.debug(f"ProtonDB ratings prefetch queued for {len(all_appids)} game(s).")
        except Exception as e:
            logger.debug(f"ProtonDB boot prefetch failed: {e}")

    def _run_depot_key_migration(self) -> None:
        """
        One-time background migration: extracts AES keys and AppTokens from all cached
        hubcap_manifests/*.zip files and persists them to depot_keys.db.
        Progress messages are logged at INFO level so they appear in the main window pager.
        """
        from core.tasks.depot_key_migration_task import DepotKeyMigrationTask

        migration_task = DepotKeyMigrationTask()

        # Route progress messages through the standard logger so they appear in the pager
        migration_task.progress.connect(lambda msg: logger.info(msg))
        migration_task.finished.connect(self._on_depot_key_migration_finished)

        self._migration_runner = TaskRunner(self)
        self._migration_runner.run(migration_task.run)
        logger.info("[Depot Key Cache] Background migration started...")

    def _on_depot_key_migration_finished(self, migrated: int, skipped: int) -> None:
        """Called when depot key migration completes."""
        if migrated > 0:
            logger.info(
                f"[Depot Key Cache] Migration done: {migrated} game(s) migrated, "
                f"{skipped} skipped. Smart Update Mode is now available."
            )

    def _setup_system_status_timer(self) -> None:
        """Coalesce status-panel refreshes into one GUI pass per second.

        The dashboard rebuilds itself hundreds of times during a bulk update
        check, and every rebuild used to re-probe the filesystem and re-style
        every status label. One pass per second is indistinguishable to the eye
        and leaves the event loop free for actual input.
        """
        self._system_status_timer = QTimer(self)
        self._system_status_timer.setSingleShot(True)
        self._system_status_timer.setInterval(1000)
        self._system_status_timer.timeout.connect(self._apply_system_status_refresh)
        self._gui_phase = "startup"

    def _setup_gui_stall_watchdog(self) -> None:
        """Report event-loop stalls in the log.

        A 250 ms heartbeat on the Qt event loop. If the loop cannot run for
        more than half a second the elapsed time is logged together with the
        phase the UI was in, which turns "the UI felt stuck" into a number.
        """
        self._gui_watchdog_timer = QTimer(self)
        self._gui_watchdog_timer.setInterval(250)
        self._gui_watchdog_timer.timeout.connect(self._on_gui_heartbeat)
        self._gui_watchdog_timer.start()
        self._gui_last_heartbeat = time.monotonic()

    def _on_gui_heartbeat(self) -> None:
        """Watchdog tick: report a long event-loop stall."""
        now = time.monotonic()
        last = getattr(self, "_gui_last_heartbeat", None)
        if last is not None:
            gap = now - last
            if gap > 0.5:
                logger.warning(
                    f"[GUI] Main thread stalled for {gap:.2f}s "
                    f"(phase: {getattr(self, '_gui_phase', 'unknown')})"
                )
                if gap > 1.0:
                    self._log_gui_stall_stack(gap)
        self._gui_last_heartbeat = now

    def _log_gui_stall_stack(self, gap: float) -> None:
        """Print where the GUI thread was while the window was unresponsive."""
        try:
            frame = sys._current_frames().get(threading.get_ident())
            if frame is None:
                return
            stack = "".join(traceback.format_stack(frame))
            logger.warning(
                f"[GUI] Stall of {gap:.2f}s - main thread stack:\n{stack}"
            )
        except Exception as e:
            logger.debug(f"[GUI] Could not capture the stall stack: {e}")

    def _schedule_steamdb_warmup(self) -> None:
        """Start the Byparr/Chromium solver once the boot update storm settles."""
        if getattr(self, "_steamdb_warmup_scheduled", False):
            return
        self._steamdb_warmup_scheduled = True

        def _start() -> None:
            if getattr(self, "_steamdb_warmup_started", False):
                return
            self._steamdb_warmup_started = True
            try:
                self.check_steamdb_status()
            except Exception as e:
                logger.debug(f"[SteamDB] Warm-up failed: {e}")

        def _begin() -> None:
            """Let the window settle before the solver warms up.

            Byparr starts a headless Chromium, and that warm-up wants every
            core it can get. Starting it a few seconds after the update check
            keeps it away from the first render and the first interactions.
            """
            self._steamdb_warmup_settle = QTimer(self)
            self._steamdb_warmup_settle.setSingleShot(True)
            self._steamdb_warmup_settle.setInterval(3000)
            self._steamdb_warmup_settle.timeout.connect(_start)
            self._steamdb_warmup_settle.start()

        self._steamdb_warmup_fallback = QTimer(self)
        self._steamdb_warmup_fallback.setSingleShot(True)
        self._steamdb_warmup_fallback.setInterval(20000)
        self._steamdb_warmup_fallback.timeout.connect(_start)

        # Fire as soon as every check of the boot cycle is done.
        try:
            self.game_manager.update_checks_finished.connect(
                _begin, Qt.ConnectionType.QueuedConnection
            )
        except Exception as e:
            logger.debug(f"[SteamDB] Could not schedule the warm-up: {e}")
        self._steamdb_warmup_fallback.start()

    def _setup_update_timer(self) -> None:
        """Setup a timer to check for game updates periodically."""
        self.update_check_timer = QTimer(self)
        self.update_check_timer.timeout.connect(self._on_update_timer_timeout)
        self.apply_update_timer_settings()

    def apply_update_timer_settings(self) -> None:
        """Apply the interval setting for the update check timer."""
        interval_mins = self.settings.value("update_check_interval_minutes", 5, type=int)
        if interval_mins > 0:
            self.update_check_timer.start(interval_mins * 60 * 1000)
            logger.info(f"Update check timer started with interval: {interval_mins} minutes")
        else:
            self.update_check_timer.stop()
            logger.info("Update check timer disabled")

    def _on_update_timer_timeout(self) -> None:
        if self.game_manager:
            if getattr(self, "task_manager", None) and getattr(self.task_manager, "is_processing", False):
                logger.info("Download in progress — deferring periodic game update check")
                return
            logger.info("Running periodic game update check")
            # On a periodic check, reset 'up_to_date' games so they get re-verified.
            # 'update_available' games are left as-is (status won't change until downloaded).
            self.game_manager.reset_up_to_date_for_recheck()
            self.game_manager.check_game_updates_async(is_periodic=True)
        self.check_tool_updates()
        # Periodically refresh Hubcap connection & stats (every 5 mins)
        self.refresh_hubcap_stats()

    def _setup_ui(self) -> None:
        """Setup the main UI components."""
        # Shell state must exist before _install_shell_chrome() (end of this
        # method) reads it; bare test windows bypass __init__.
        if getattr(self, "_shell_page", None) not in SHELL_PAGES:
            self._shell_page = "home"
        if not hasattr(self, "_shell_previous_page"):
            self._shell_previous_page = "home"
        if not hasattr(self, "_settings_dialog"):
            self._settings_dialog = None
        if not hasattr(self, "_library_dialog"):
            self._library_dialog = None
        if not hasattr(self, "_shell_transitioning"):
            self._shell_transitioning = False
        if not hasattr(self, "_shell_shutting_down"):
            self._shell_shutting_down = False
        self.central_widget = QWidget()
        self.central_widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.central_widget.setStyleSheet("background: transparent;")
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)

        # The single titlebar (with its nav tabs) sits on top by default;
        # an explicit "bottom" preference moves the same bar down.
        self.titlebar_position = str(
            self.settings.value("titlebar_position", "top", type=str) or "top"
        ).strip().lower()
        if self.titlebar_position not in ("top", "bottom"):
            self.titlebar_position = "top"

        if self.titlebar_position == "top":
            self.bottom_titlebar = BottomTitleBar(self)
            self.layout.addWidget(self.bottom_titlebar)

        self._create_main_content()
        self._create_bottom_section()
        self._create_downloads_bar()

        if self.titlebar_position != "top":
            self.bottom_titlebar = BottomTitleBar(self)
            self.layout.addWidget(self.bottom_titlebar)

        self.setAcceptDrops(True)
        # Top header / dashboard redistribution / footer styling (system
        # status mixin). Runs last: every widget it touches now exists.
        self._install_shell_chrome()

    def _setup_resize_handles(self) -> None:
        """Setup invisible resize handles for all edges and corners."""
        edges = [
            "top_left",
            "top_right",
            "bottom_left",
            "bottom_right",
            "left",
            "right",
            "top",
            "bottom",
        ]

        for name in edges:
            handle = ResizeHandle(name, self)
            handle.setCursor(MainWindow._get_cursor_for_edge(name))
            self.resize_handles[name] = handle

        self._update_resize_handles_geometry()

    @staticmethod
    def _get_cursor_for_edge(edge: str) -> Qt.CursorShape:
        """Get appropriate cursor for each resize edge."""
        cursors = {
            "left": Qt.CursorShape.SizeHorCursor,
            "right": Qt.CursorShape.SizeHorCursor,
            "top": Qt.CursorShape.SizeVerCursor,
            "bottom": Qt.CursorShape.SizeVerCursor,
            "top_left": Qt.CursorShape.SizeFDiagCursor,
            "top_right": Qt.CursorShape.SizeBDiagCursor,
            "bottom_left": Qt.CursorShape.SizeBDiagCursor,
            "bottom_right": Qt.CursorShape.SizeFDiagCursor,
        }
        return cursors.get(edge, Qt.CursorShape.ArrowCursor)

    def _update_resize_handles_geometry(self) -> None:
        """Calculate and set geometry for all resize handles."""
        if not self.resize_handles:
            return

        w, h = self.width(), self.height()
        hw = 6  # Handle width

        # Define geometry calculations for each handle type
        geometries = {
            "top_left": (0, 0, hw, hw),
            "top_right": (w - hw, 0, hw, hw),
            "bottom_left": (0, h - hw, hw, hw),
            "bottom_right": (w - hw, h - hw, hw, hw),
            "left": (0, hw, hw, h - 2 * hw),
            "right": (w - hw, hw, hw, h - 2 * hw),
            "top": (hw, 0, w - 2 * hw, hw),
            "bottom": (hw, h - hw, w - 2 * hw, hw),
        }

        for name, (x, y, width, height) in geometries.items():
            if name in self.resize_handles:
                self.resize_handles[name].setGeometry(x, y, width, height)

    def resizeEvent(self, event) -> None:
        """Update resize handle positions when window is resized."""
        super().resizeEvent(event)
        self._update_resize_handles_geometry()
        self.position_update_all_btn()
        titlebar = getattr(self, "bottom_titlebar", None)
        if titlebar and titlebar.search_controller:
            titlebar.search_controller.reposition()
            # Re-clamp after the controller's own width reset so the field
            # can never grow over the centred tabs / window controls.
            clamp = getattr(titlebar, "_clamp_search_width", None)
            if callable(clamp):
                clamp()

    def _create_main_content(self) -> None:
        """Create the main content area with drop zone."""
        self.main_container = QWidget()
        # Content-height only (search row): the lists below take the rest
        # of the window, so there is no idle gap under the search field.
        self.main_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.layout.addWidget(self.main_container, 0)

        self.main_layout = QVBoxLayout(self.main_container)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        self._create_drop_zone()
        self._create_progress_section()

    def _create_drop_zone(self) -> None:
        """Create the drag and drop area and stats dashboard."""
        self.drop_zone_container = QWidget()
        self.drop_zone_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.drop_zone_layout = QVBoxLayout(self.drop_zone_container)
        self.drop_zone_layout.setContentsMargins(0, 0, 0, 0)
        self.drop_zone_layout.setSpacing(0)

        # Status Pager Display
        from ui.status_pager import StatusPagerWidget
        self.status_pager = StatusPagerWidget(self)

        # Backward compatibility wrapper for other modules setting drop_text_label text
        class DropTextLabelWrapper:
            def __init__(self, pager):
                self.pager = pager

            def setText(self, text, is_warning=False):
                if is_warning:
                    self.pager.show_warning(text)
                else:
                    self.pager.set_status(text)

            def setStyleSheet(self, style):
                pass

        self.drop_text_label = DropTextLabelWrapper(self.status_pager)

        # Dashboard container widget
        self.dashboard_widget = QWidget()
        self.dashboard_widget.setObjectName("dashboard_widget")
        self.dashboard_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.dashboard_widget.setMinimumHeight(65)
        self.dashboard_widget.setMaximumHeight(85)

        self.dashboard_widget.setStyleSheet("""
            #dashboard_widget {
                background-color: rgba(18, 18, 22, 235);
                border: 1px solid rgba(255, 255, 255, 12);
                border-radius: 8px;
                margin: 4px 15px;
            }
        """)

        dash_main_layout = QVBoxLayout(self.dashboard_widget)
        dash_main_layout.setContentsMargins(15, 6, 15, 6)
        dash_main_layout.setSpacing(4)

        row_item_style = "color: rgba(255, 255, 255, 0.90); font-size: 11px; font-weight: 600; background: transparent; border: none;"

        # --- ROW 1 ---
        row1_layout = QHBoxLayout()
        row1_layout.setSpacing(20)
        row1_layout.addStretch()

        # 1. API Stats
        self.hubcap_api_value = QLabel("API: --/-- | --")
        self.hubcap_api_value.setStyleSheet(row_item_style)
        hubcap_api_item = QHBoxLayout()
        hubcap_api_item.setSpacing(4)
        hubcap_api_item.addWidget(self.hubcap_api_value)
        row1_layout.addLayout(hubcap_api_item)

        # 2. SLS Config (hidden)
        self.sls_lbl = QLabel("SLS Config:")
        self.sls_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.sls_status_value = QLabel("Checking...")
        self.sls_status_value.setStyleSheet(self._get_status_style("neutral"))
        sls_item = QHBoxLayout()
        sls_item.setSpacing(4)
        sls_item.addWidget(self.sls_lbl)
        sls_item.addWidget(self.sls_status_value)

        # 3. SLSsteam Status (Online/Offline)
        self.slssteam_lbl = QLabel("SLSsteam:")
        self.slssteam_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.slssteam_status_value = QLabel("Checking...")
        self.slssteam_status_value.setStyleSheet(self._get_status_style("neutral"))
        slssteam_item = QHBoxLayout()
        slssteam_item.setSpacing(4)
        slssteam_item.addWidget(self.slssteam_lbl)
        slssteam_item.addWidget(self.slssteam_status_value)
        row1_layout.addLayout(slssteam_item)

        # 4. Steam Client Process Status (Online/Offline)
        steam_conn_lbl = QLabel("Steam:")
        steam_conn_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.steam_conn_value = QLabel("Checking...")
        self.steam_conn_value.setStyleSheet(self._get_status_style("neutral"))
        steam_conn_item = QHBoxLayout()
        steam_conn_item.setSpacing(4)
        steam_conn_item.addWidget(steam_conn_lbl)
        steam_conn_item.addWidget(self.steam_conn_value)
        row1_layout.addLayout(steam_conn_item)

        # 5. Overall System & SLS Health Status (lies after steam status thing but before steamdb status)
        health_lbl = QLabel("Health:")
        health_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.health_status_value = QLabel("Checking...")
        self.health_status_value.setStyleSheet(self._get_status_style("neutral"))
        self.health_status_value.setCursor(Qt.CursorShape.PointingHandCursor)
        self.health_status_value.setToolTip("System & SLSsteam Health Status. Click to open Health settings.")

        def _open_health_settings(_event):
            self.open_settings(initial_tab="Health")

        self.health_status_value.mousePressEvent = _open_health_settings
        health_item = QHBoxLayout()
        health_item.setSpacing(4)
        health_item.addWidget(health_lbl)
        health_item.addWidget(self.health_status_value)
        row1_layout.addLayout(health_item)

        # 6. SteamDB Solver Status (Right next to Health) - only visible if Byparr is installed
        self.steamdb_container = QWidget()
        self.steamdb_container.setStyleSheet("background: transparent; border: none;")
        self.steamdb_item = QHBoxLayout(self.steamdb_container)
        self.steamdb_item.setContentsMargins(0, 0, 0, 0)
        self.steamdb_item.setSpacing(4)

        self.steamdb_lbl = QLabel("SteamDB:")
        self.steamdb_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.steamdb_status_value = QLabel("Checking...")
        self.steamdb_status_value.setStyleSheet(self._get_status_style("neutral"))
        self.steamdb_item.addWidget(self.steamdb_lbl)
        self.steamdb_item.addWidget(self.steamdb_status_value)
        row1_layout.addWidget(self.steamdb_container)

        # Only show SteamDB if Byparr directory exists
        try:
            from core.steamdb_scraper import ByparrManager
            has_byparr = ByparrManager.find_byparr_dir() is not None
        except Exception as e:
            logger.debug(f"[MainWindow] Could not check Byparr directory during UI setup: {e}")
            has_byparr = False
        self.steamdb_container.setVisible(has_byparr)

        row1_layout.addStretch()
        dash_main_layout.addLayout(row1_layout)

        # --- ROW 2 ---
        row2_layout = QHBoxLayout()
        row2_layout.setSpacing(20)
        row2_layout.addStretch()

        # 1. Provider Connection Status
        from core.manifest_provider import active_provider_id, get_provider_label

        _init_prov_id = active_provider_id(self.settings) if self.settings else "hubcap"
        _init_prov_name = get_provider_label(_init_prov_id)
        self.hubcap_conn_lbl = QLabel(f"{_init_prov_name}:")
        self.hubcap_conn_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.hubcap_conn_value = QLabel("Connecting...")
        self.hubcap_conn_value.setStyleSheet(self._get_status_style("neutral"))
        hubcap_conn_item = QHBoxLayout()
        hubcap_conn_item.setSpacing(4)
        hubcap_conn_item.addWidget(self.hubcap_conn_lbl)
        hubcap_conn_item.addWidget(self.hubcap_conn_value)
        row2_layout.addLayout(hubcap_conn_item)

        # 2. Stealth Status
        stealth_lbl = QLabel("Stealth:")
        stealth_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        stealth_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        stealth_lbl.setToolTip("Click to open Stealth settings")

        def _open_stealth_settings(_event):
            self.open_settings(initial_tab="stealth")

        stealth_lbl.mousePressEvent = _open_stealth_settings
        self.stealth_status_value = QLabel("Checking...")
        self.stealth_status_value.setStyleSheet(self._get_status_style("neutral"))
        self.stealth_status_value.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stealth_status_value.setToolTip("Click to open Stealth settings")
        self.stealth_status_value.mousePressEvent = _open_stealth_settings
        stealth_item = QHBoxLayout()
        stealth_item.setSpacing(4)
        stealth_item.addWidget(stealth_lbl)
        stealth_item.addWidget(self.stealth_status_value)
        row2_layout.addLayout(stealth_item)

        # 3. ASSella Status
        assella_lbl = QLabel("ASSella:")
        assella_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.assella_status_value = QLabel("Checking...")
        self.assella_status_value.setStyleSheet(self._get_status_style("neutral"))
        assella_item = QHBoxLayout()
        assella_item.setSpacing(4)
        assella_item.addWidget(assella_lbl)
        assella_item.addWidget(self.assella_status_value)
        row2_layout.addLayout(assella_item)

        # 4. Library Size
        library_lbl = QLabel("Library:")
        library_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.70); font-size: 11px; background: transparent; border: none;")
        self.library_size_value = QLabel("-- GB (-- games)")
        self.library_size_value.setStyleSheet(row_item_style)
        library_item = QHBoxLayout()
        library_item.setSpacing(4)
        library_item.addWidget(library_lbl)
        library_item.addWidget(self.library_size_value)
        row2_layout.addLayout(library_item)

        row2_layout.addStretch()
        dash_main_layout.addLayout(row2_layout)

        # Unboxed Home headline row: the pager (count / ready line, or a
        # transient live ticker) owns the remaining width, and the pill
        # actions pin to its right edge — "Check again" / "Update all"
        # are inserted by the terminal before "+ Add game" on creation.
        # Click, or Space/Return/Enter while focused, opens the fetch
        # dialog exactly once with an empty query (the checked bool from
        # `clicked` must never leak in as the query, hence the lambda).
        pager_row = QWidget()
        pager_row.setObjectName("home_pager_row")
        pager_row.setStyleSheet("background: transparent; border: none;")
        self.pager_row = pager_row
        pager_row_layout = QHBoxLayout(pager_row)
        pager_row_layout.setContentsMargins(22, 12, 22, 12)
        pager_row_layout.setSpacing(10)
        self.pager_row_layout = pager_row_layout
        pager_row_layout.addWidget(self.status_pager, 1)

        self.add_game_button = QPushButton("+ Add game")
        self.add_game_button.setObjectName("add_game_button")
        self.add_game_button.setAccessibleName("Add game")
        self.add_game_button.setToolTip("Search games by name or App ID")
        self.add_game_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_game_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.add_game_button.setAutoDefault(False)
        self.add_game_button.setFixedHeight(36)
        self.add_game_button.clicked.connect(
            lambda _checked=False: self.open_fetch_dialog("")
        )
        # A focused QPushButton honours Space natively, but Return/Enter
        # only activate a dialog's default button — a QMainWindow has
        # none. Widget-scoped shortcuts fire only while this button holds
        # focus, so they never steal Enter from other widgets.
        for _seq in ("Return", "Enter"):
            _shortcut = QShortcut(QKeySequence(_seq), self.add_game_button)
            _shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            _shortcut.activated.connect(self.add_game_button.click)
        self._update_add_game_style()
        pager_row_layout.addWidget(self.add_game_button)

        self.drop_zone_layout.addWidget(pager_row)
        self.drop_zone_layout.addWidget(self.dashboard_widget, 0)
        self.main_layout.addWidget(self.drop_zone_container, 0)

    def _create_progress_section(self) -> None:
        """Create the progress bar, controls and speed label."""
        self.progress_container = QWidget()
        self.progress_layout = QVBoxLayout(self.progress_container)
        self.progress_layout.setContentsMargins(15, 4, 15, 4)

        # Active Hubcap Label (visible only when downloading, left-aligned)
        self.active_hubcap_layout = QHBoxLayout()
        self.active_hubcap_layout.setContentsMargins(2, 0, 2, 0)
        self.active_hubcap_label = QLabel("")
        self.active_hubcap_label.setStyleSheet("color: #888888; font-size: 11px; font-weight: bold;")
        self.active_hubcap_label.setVisible(False)
        self.active_hubcap_layout.addWidget(self.active_hubcap_label)
        self.active_hubcap_layout.addStretch()
        self.progress_layout.addLayout(self.active_hubcap_layout)

        from ui.animated_progress_bar import AnimatedProgressBar
        self.progress_bar = AnimatedProgressBar(self)
        self.progress_bar.setVisible(False)
        self._update_progress_bar_style()
        self.progress_layout.addWidget(self.progress_bar)

        # Inline text controls row: speed label (left) · Pause · Stop (right)
        self.progress_controls_widget = QWidget()
        self.progress_controls_layout = QHBoxLayout(self.progress_controls_widget)
        self.progress_controls_layout.setContentsMargins(2, 1, 2, 1)
        self.progress_controls_layout.setSpacing(6)

        # preserve_suffix: the fixed cap/region tail of the shared speed
        # format stays visible at narrow widths; the variable phase/path
        # head absorbs elision instead (all other labels keep defaults).
        self.speed_label = ElidedLabel(
            "", enable_tooltip=False, preserve_suffix=True
        )
        self.speed_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.speed_label.setVisible(False)
        self.progress_controls_layout.addWidget(self.speed_label, 1)

        self.progress_controls_layout.addStretch()

        # Separator dot between controls
        self._sep_label = QLabel("·")
        self._sep_label.setVisible(False)

        # Icon-only controls (pause/play glyph + stop square); the words
        # live in tooltip/accessible name. ui_state_manager swaps the
        # pause glyph for Pause <-> Resume without touching these actions.
        from managers.ui_state_manager import build_media_icon, media_ink_color

        _ink = "#FFFFFF"
        try:
            _ink = media_ink_color(self)
        except Exception:
            logger.debug("Could not resolve media icon ink", exc_info=True)
        self.media_pause_button = QPushButton("")
        self.media_pause_button.setIcon(build_media_icon("pause", _ink))
        self.media_pause_button.setToolTip("Pause")
        self.media_pause_button.setAccessibleName("Pause")
        self.media_pause_button.setFixedSize(28, 24)
        self.media_pause_button._media_state = "pause"
        self.media_cancel_button = QPushButton("")
        self.media_cancel_button.setIcon(build_media_icon("stop", _ink))
        self.media_cancel_button.setToolTip("Stop")
        self.media_cancel_button.setAccessibleName("Stop")
        self.media_cancel_button.setFixedSize(28, 24)

        self.media_pause_button.clicked.connect(self.task_manager.toggle_pause)
        self.media_cancel_button.clicked.connect(self.task_manager.cancel_current_job)

        self.media_pause_button.setVisible(False)
        self.media_cancel_button.setVisible(False)

        self.progress_controls_layout.addWidget(self.media_pause_button)
        self.progress_controls_layout.addWidget(self._sep_label)
        self.progress_controls_layout.addWidget(self.media_cancel_button)

        self.progress_layout.addWidget(self.progress_controls_widget)
        # Not placed in the visible layout: the flat bottom download bar
        # carries progress/speed/Pause/Stop now. These legacy widgets stay
        # alive (hidden, outside the layout) because status rendering and
        # other callers still update them by attribute.
        self.progress_container.setParent(self.main_container)
        self.progress_container.setVisible(False)

    def _create_bottom_section(self) -> None:
        """Create the bottom section with queue and logs."""
        self.bottom_widget = QWidget()
        self.bottom_layout = QHBoxLayout(self.bottom_widget)
        self.bottom_layout.setContentsMargins(15, 4, 15, 4)

        self.ui_state.setup_queue_panel()
        self.bottom_layout.addWidget(self.ui_state.queue_widget, 1)

        self.simplified_terminal = SimplifiedTerminalWidget(self)
        self.bottom_layout.addWidget(self.simplified_terminal, 1)

        self.layout.addWidget(self.bottom_widget, 1)
        self.ui_state.queue_widget.setVisible(False)

    def _create_downloads_bar(self) -> None:
        """Single-row compact pill footer, visible only while work is active.

        A floating flat bar with square corners (edge-to-edge horizontally,
        12px bottom breathing room in its wrapper): cached game thumbnail
        (contain-fit, alpha-rounded) + elided name on the left, the
        ``%`` label immediately left of the circular Pause/Resume +
        Stop controls on the right.  The whole pill is the progress
        bar -- its background gradient fill spans the progress
        percentage.  Phase words, the raw speed line and the queued
        count live in the tooltip/accessible description, not on
        screen.  Only layouts (no intermediate widgets) sit inside the
        button and every child carries a transparent background, so
        nothing covers the pill's fill when the central widget's
        cascading QSS paints its opaque background.  Children are
        mouse-transparent so the whole pill is the click target on
        every page.  Hidden at idle (no idle noise); the titlebar
        Downloads tab remains the always-available entry.
        """
        # Bounded cache-only footer artwork state (single init site:
        # every real/bare window builds the bar through _setup_ui).
        self._downloads_artwork_cache = OrderedDict()
        self._downloads_artwork_misses = OrderedDict()
        self._downloads_artwork_inflight = {}
        self._downloads_artwork_jobs = {}
        self._downloads_artwork_job_seq = 0
        self._downloads_artwork_current = None
        self._downloads_artwork_shown = None
        self._downloads_artwork_pool = None
        # Pill fill/theme state (see _update_downloads_footer_style).
        self._downloads_bar_fill_percent = 0
        self._downloads_bar_fill_hex = None
        self._downloads_bar_track_hex = None
        self._downloads_bar_ink_hex = None
        self._downloads_bar_styling = False
        bar = QPushButton(self.central_widget)
        bar.setObjectName("downloadsBar")
        bar.setAccessibleName("Downloads")
        bar.setToolTip("Show downloads")
        bar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        bar.setCursor(Qt.CursorShape.PointingHandCursor)
        bar.setAutoDefault(False)
        bar.setCheckable(True)
        bar.setFixedHeight(56)
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        bar.clicked.connect(self.toggle_downloads_surface)

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)

        # Left: cached-artwork thumbnail (tray-icon fallback) + elided name.
        icon = QLabel(bar)
        icon.setObjectName("downloadsBarIcon")
        icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)

        name = ElidedLabel("", bar)
        name.setObjectName("downloadsBarName")
        name.setAccessibleName("Active download")
        name.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        name.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(name, 1)

        # "%" immediately left of the Pause control: the last slot
        # before the right-hand button cluster (the name's stretch
        # pushes this cluster to the pill's right edge).
        percent = QLabel("", bar)
        percent.setObjectName("downloadsBarPercent")
        percent.setAccessibleName("Download percent complete")
        percent.setFixedWidth(54)
        percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        percent.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(percent, 0, Qt.AlignmentFlag.AlignVCenter)

        # Right (inset): the working icon-only Pause/Stop controls
        # (replacing the old duplicate progress section under the pager).
        # They are real child buttons with >=24px hit targets: clicking
        # one fires its action and does not toggle the bar; clicking
        # anywhere else on the bar opens Downloads. The legacy "·"
        # separator stays out of the bar entirely.
        right = QHBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(6)
        sep = getattr(self, "_sep_label", None)
        if sep is not None:
            old_layout = getattr(self, "progress_controls_layout", None)
            if old_layout is not None:
                old_layout.removeWidget(sep)
            sep.setVisible(False)
        for control in (
            getattr(self, "media_pause_button", None),
            getattr(self, "_sep_label", None),
            getattr(self, "media_cancel_button", None),
        ):
            if control is None or control is sep:
                continue
            old_layout = getattr(self, "progress_controls_layout", None)
            if old_layout is not None:
                old_layout.removeWidget(control)
            if isinstance(control, QPushButton):
                from PyQt6.QtCore import QSize

                control.setAutoDefault(False)
                control.setFixedSize(36, 36)
                control.setIconSize(QSize(18, 18))
                control.setCursor(Qt.CursorShape.PointingHandCursor)
                control.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            right.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        # QBoxLayout.addLayout takes no alignment: centre the sub-layout
        # vertically via setAlignment, keeping stretch 0 (name stretches).
        layout.addLayout(right, 0)
        right.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        # Breathing room around the raised card: the wrapper (not the
        # button) owns the window-edge margins, and it shows/hides with
        # the bar so idle collapses the whole footer footprint.
        wrapper = QWidget(self.central_widget)
        wrapper.setObjectName("downloadsBarWrapper")
        wrapper.setAutoFillBackground(False)
        wrapper.setStyleSheet("background: transparent; border: none;")
        wrapper.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        wrapper_layout = QVBoxLayout(wrapper)
        wrapper_layout.setContentsMargins(0, 8, 0, 12)
        wrapper_layout.setSpacing(0)
        wrapper_layout.addWidget(bar)

        self.downloads_bar = bar
        self.downloads_bar_wrapper = wrapper
        self.downloads_bar_name = name
        # No visible detail label / progress track any more: the pill
        # itself is the progress bar.  Kept as None for existing
        # getattr-guarded callers/tests that probe these attributes.
        self.downloads_bar_detail = None
        self.downloads_bar_percent = percent
        self.downloads_bar_progress = None
        self.downloads_bar_icon = icon
        bar.setVisible(False)
        wrapper.setVisible(False)
        self._update_downloads_footer_style()
        self.layout.addWidget(wrapper)

    # -- Inline Downloads surface (lazy, no modal, no second job session) ----

    @property
    def downloads_preview(self):
        """The hosted ``DownloadsPreview``, or ``None`` until first opened."""
        surface = getattr(self, "downloads_surface", None)
        return surface.preview if surface is not None else None

    def _update_add_game_style(self) -> None:
        """Style the "+ Add game" tile from the window background/accent.

        Smooth filled pill beside the headline actions: canvas ink on
        a faint surface fill that steps on hover/press, with a
        same-width transparent border in every state (no rough outline,
        no geometry shift). Ink and overlays follow the surface
        polarity (readable on light themes, where hard-coded white
        vanished); focus fills a step and gains a same-width
        readable-accent border following the radius, with Qt's
        jagged dotted focus rect switched off.
        """
        button = getattr(self, "add_game_button", None)
        if button is None:
            return
        accent = getattr(self, "accent_color", None) or "#C06C84"
        from ui.theme import _readable_on
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _bg = str(getattr(self, "background_color", "#111318") or "#111318")
        _ov = surface_overlay_rgb(_bg)
        _ink = get_best_foreground_color(_bg, dark_color="#121214", light_color="#FFFFFF")
        _focus = _readable_on(QColor(str(accent)), QColor(_bg), 4.5).name()
        button.setStyleSheet(f"""
            QPushButton {{
                background-color: rgba({_ov}, 0.05);
                border: 1px solid transparent;
                border-radius: 18px;
                color: {_ink};
                font-size: 11px;
                font-weight: 600;
                text-align: center;
                padding: 0px 16px;
                margin: 0px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.12);
                border: 1px solid transparent;
                color: {_ink};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.18);
                border: 1px solid transparent;
                color: {_ink};
            }}
            QPushButton:focus {{
                background-color: rgba({_ov}, 0.12);
                border: 1px solid {_focus};
                outline: none;
                color: {_ink};
            }}
            QPushButton:disabled {{
                color: rgba({_ov}, 0.38);
                border: 1px solid transparent;
            }}
        """)

    @staticmethod
    def _download_tray_pixmap(accent: str, size: int = 16) -> QPixmap:
        """Small accent download-to-tray glyph for the bottom footer."""
        from PyQt6.QtGui import QPen

        color = QColor(str(accent or "#a1c9fd"))
        if not color.isValid():
            color = QColor("#a1c9fd")
        size = max(8, int(size))
        scale = size / 16.0
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(color, max(1.2, 1.6 * scale))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        def line(x1, y1, x2, y2):
            painter.drawLine(
                int(round(x1 * scale)), int(round(y1 * scale)),
                int(round(x2 * scale)), int(round(y2 * scale)),
            )

        line(8, 2, 8, 9)
        line(4, 6, 8, 10)
        line(12, 6, 8, 10)
        line(3, 11, 3, 13)
        line(3, 13, 13, 13)
        line(13, 13, 13, 11)
        painter.end()
        return pixmap

    # -- footer artwork (bounded, cache-only, decoded off the GUI thread) --
    #
    # Reuses downloads_preview's private worker/pool/source helpers: RAM
    # session cache first, then the permanent-cache path; the decode runs
    # on the shared pool and only a QPixmap is made here.  No network, no
    # GUI-thread disk I/O, and a completion is applied only while its
    # AppID is still the footer's current one -- never stale art.

    def _downloads_artwork_pixmap(self, image) -> QPixmap:
        """Contain-fit ``image`` whole into the square slot, rounded.

        The full capsule is kept (``KeepAspectRatio`` -- no centre-crop
        cutting the edges); the scaled image is centred on a square
        transparent canvas and clipped to a rounded rect via an alpha
        mask painted with QPainter, so corners are truly transparent.
        """
        from PyQt6.QtGui import QPainterPath

        icon = getattr(self, "downloads_bar_icon", None)
        logical = icon.width() if icon is not None and icon.width() > 0 else 40
        dpr = float(icon.devicePixelRatioF()) if icon is not None else 1.0
        if not (dpr > 0):
            dpr = 1.0
        target = max(1, int(round(logical * dpr)))
        if image is None or image.width() <= 0 or image.height() <= 0:
            return QPixmap()
        scaled = image.scaled(
            target, target,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pixmap = QPixmap(target, target)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        radius = target * 0.28
        clip = QPainterPath()
        clip.addRoundedRect(0.0, 0.0, float(target), float(target), radius, radius)
        painter.setClipPath(clip)
        painter.drawImage(
            (target - scaled.width()) // 2,
            (target - scaled.height()) // 2,
            scaled,
        )
        painter.end()
        if not pixmap.isNull():
            pixmap.setDevicePixelRatio(dpr)
        return pixmap

    def _refresh_downloads_bar_icon(self) -> None:
        """Show the current game's cached art, else the tray glyph.

        Swapping the thumbnail also re-derives the pill theme (dominant
        colour when art is shown, accent fallback on the tray glyph),
        unless the footer style pass is already running (it calls this
        and computes the same theme itself -- the guard stops a loop).
        """
        icon = getattr(self, "downloads_bar_icon", None)
        if icon is None:
            return
        current = self._downloads_artwork_current
        image = self._downloads_artwork_cache.get(current) if current else None
        shown = False
        if image is not None:
            pixmap = self._downloads_artwork_pixmap(image)
            if not pixmap.isNull():
                icon.setPixmap(pixmap)
                icon.setAccessibleName("Download artwork")
                self._downloads_artwork_shown = current
                shown = True
        if not shown:
            accent = getattr(self, "accent_color", None) or "#a1c9fd"
            icon.setPixmap(self._download_tray_pixmap(str(accent), size=28))
            icon.setAccessibleName("Download")
            self._downloads_artwork_shown = None
        if not getattr(self, "_downloads_bar_styling", False):
            self._update_downloads_footer_style()

    def _sync_downloads_bar_artwork(self, appid_value) -> None:
        """Point the footer thumbnail at ``appid_value`` (resetting first).

        A change clears the previous game's art immediately (tray glyph
        until the new decode lands); repeating the same AppID per tick
        performs no lookup or I/O beyond adopting a now-cached image.
        """
        try:
            from ui.widgets import downloads_preview as preview_module

            requested = preview_module._canonical_appid(appid_value)
        except Exception:
            requested = None
        if requested == self._downloads_artwork_current:
            if requested is not None and self._downloads_artwork_shown != requested:
                self._refresh_downloads_bar_icon()
            return
        self._downloads_artwork_current = requested
        self._downloads_artwork_shown = None
        self._refresh_downloads_bar_icon()
        if requested is None:
            return
        if requested in self._downloads_artwork_cache:
            self._refresh_downloads_bar_icon()
            return
        self._request_downloads_bar_artwork(requested)

    def _request_downloads_bar_artwork(self, appid: str) -> None:
        """Start at most one bounded cache-only decode per AppID."""
        if (
            appid in self._downloads_artwork_cache
            or appid in self._downloads_artwork_misses
            or appid in self._downloads_artwork_inflight
        ):
            return
        try:
            from ui.widgets import downloads_preview as preview_module

            source = preview_module._cached_artwork_source(appid)
        except Exception:
            source = None
        if source is None:
            self._remember_downloads_artwork_miss(appid)
            return
        pool = getattr(self, "_downloads_artwork_pool", None)
        if pool is None:
            pool = preview_module._shared_artwork_pool()
            self._downloads_artwork_pool = pool
        self._downloads_artwork_job_seq += 1
        job_id = self._downloads_artwork_job_seq
        signals = preview_module._ArtworkSignals()
        signals.ready.connect(self._on_downloads_artwork_decoded)
        runnable = preview_module._ArtworkDecodeRunnable(
            job_id, appid, source[0], source[1], signals
        )
        self._downloads_artwork_jobs[job_id] = signals
        self._downloads_artwork_inflight[appid] = job_id
        try:
            pool.start(runnable)
        except Exception:
            logger.debug("Footer artwork decode could not start", exc_info=True)
            self._downloads_artwork_jobs.pop(job_id, None)
            self._downloads_artwork_inflight.pop(appid, None)
            self._remember_downloads_artwork_miss(appid)

    def _remember_downloads_artwork_miss(self, appid: str) -> None:
        try:
            from ui.widgets.downloads_preview import _ARTWORK_MISS_LIMIT

            limit = _ARTWORK_MISS_LIMIT
        except Exception:
            limit = 256
        self._downloads_artwork_misses[appid] = True
        self._downloads_artwork_misses.move_to_end(appid)
        while len(self._downloads_artwork_misses) > limit:
            self._downloads_artwork_misses.popitem(last=False)

    def _on_downloads_artwork_decoded(self, appid: str, job_id: int) -> None:
        """GUI-thread completion: cache bounded, apply only if current."""
        signals = self._downloads_artwork_jobs.pop(int(job_id), None)
        if signals is None:
            return
        if self._downloads_artwork_inflight.get(appid) == job_id:
            del self._downloads_artwork_inflight[appid]
        image = getattr(signals, "_image", None)
        if image is None or image.isNull():
            self._remember_downloads_artwork_miss(appid)
            return
        try:
            from ui.widgets.downloads_preview import _ARTWORK_CACHE_LIMIT

            limit = _ARTWORK_CACHE_LIMIT
        except Exception:
            limit = 64
        self._downloads_artwork_cache[appid] = image
        self._downloads_artwork_cache.move_to_end(appid)
        while len(self._downloads_artwork_cache) > limit:
            self._downloads_artwork_cache.popitem(last=False)
        if self._downloads_artwork_current == appid:
            self._refresh_downloads_bar_icon()

    def _set_downloads_bar_visible(self, visible: bool) -> None:
        """Show/hide bar + wrapper together (bare windows may lack one)."""
        bar = getattr(self, "downloads_bar", None)
        if bar is not None:
            bar.setVisible(bool(visible))
        wrapper = getattr(self, "downloads_bar_wrapper", None)
        if wrapper is not None:
            wrapper.setVisible(bool(visible))

    def _apply_downloads_bar_pill_style(self) -> None:
        """Repaint the flat two-tone pill background at the current fill %.

        Lightweight by design: only the bar stylesheet is rebuilt, so
        ``_set_downloads_bar`` can call it on integer-% changes without
        re-deriving the theme or the thumbnail.  Falls back to a full
        footer style pass when no theme has been derived yet.
        """
        bar = getattr(self, "downloads_bar", None)
        if bar is None:
            return
        fill_hex = getattr(self, "_downloads_bar_fill_hex", None)
        track_hex = getattr(self, "_downloads_bar_track_hex", None)
        if not fill_hex or not track_hex:
            self._update_downloads_footer_style()
            return
        # Flat two-tone pill: solid fill left of the percent, solid track
        # right, joined by a hard-stop qlineargradient — duplicate stops at
        # the same offset switch color with NO blend band, so the split
        # reads as two flat solids. No border (the :focus ring stays as
        # the keyboard affordance).
        accent = getattr(self, "accent_color", None) or "#a1c9fd"
        accent_color = QColor(str(accent))
        border_hex = accent_color.name() if accent_color.isValid() else "#a1c9fd"
        percent = getattr(self, "_downloads_bar_fill_percent", 0)
        try:
            percent = max(0, min(100, int(percent)))
        except (TypeError, ValueError):
            percent = 0
        if percent <= 0:
            background = track_hex
        elif percent >= 100:
            background = fill_hex
        else:
            stop = f"{percent / 100:.2f}"
            background = (
                "qlineargradient(x1:0, y1:0, x2:1, y2:0, "
                f"stop:0 {fill_hex}, stop:{stop} {fill_hex}, "
                f"stop:{stop} {track_hex}, stop:1 {track_hex})"
            )
        bar.setStyleSheet(
            "QPushButton#downloadsBar {"
            f" background: {background};"
            " border: none;"
            " border-radius: 0px;"
            " padding: 0px; }"
            f"QPushButton#downloadsBar:hover {{ background: {background}; border: none; }}"
            f"QPushButton#downloadsBar:pressed {{ background: {background}; border: none; }}"
            f"QPushButton#downloadsBar:checked {{ background: {background}; border: none; }}"
            f"QPushButton#downloadsBar:focus {{ border: 1px solid {border_hex}; }}"
        )

    def _resolve_downloads_bar_colors(self, dominant_hex, accent_hex, bg_hex):
        """(fill, track, ink) hex colours for the flat downloads bar.

        Per-channel precedence: ``download_bar_fill`` /
        ``download_bar_track`` / ``download_bar_text`` QSettings string
        overrides (empty/absent/invalid = auto) win verbatim, then the
        thumbnail's dominant colour, then the accent fallback (tinted
        track, accent fill).  Auto ink is the WCAG-best foreground on
        the (effective) track and an auto fill/track is value-stepped
        until that ink reaches 3:1 on it, so text stays readable on
        both zones; explicit overrides are never stepped.
        """
        from utils.color_utils import (
            get_best_foreground_color,
            get_contrast_ratio,
            get_dark_container_color,
        )

        accent = QColor(str(accent_hex or "#a1c9fd"))
        if not accent.isValid():
            accent = QColor("#a1c9fd")
        bg_color = QColor(str(bg_hex or "#111318"))
        if not bg_color.isValid():
            bg_color = QColor("#111318")
        dominant = QColor(str(dominant_hex)) if dominant_hex else None
        if dominant is not None and not dominant.isValid():
            dominant = None

        def _override(key):
            settings = getattr(self, "settings", None)
            if settings is None:
                return None
            try:
                raw = settings.value(key, "", type=str)
            except TypeError:
                raw = settings.value(key, "")
            text = str(raw or "").strip()
            if not text:
                return None
            color = QColor(text)
            return color.name() if color.isValid() else None

        def _stepped(base_hex, ink_hex):
            color = QColor(base_hex)
            if not color.isValid():
                return base_hex
            lighten = QColor(ink_hex).lightness() < 128
            for _ in range(26):
                if get_contrast_ratio(color.name(), ink_hex) >= 3.0:
                    break
                h, s, v, a = color.getHsv()
                v = min(255, v + 10) if lighten else max(0, v - 10)
                color = QColor.fromHsv(h, s, v, a)
            return color.name()

        if dominant is not None:
            auto_track = get_dark_container_color(dominant.name())
            auto_base = dominant.name()
        else:
            auto_track = QColor(
                round(bg_color.red() + (accent.red() - bg_color.red()) * 0.16),
                round(bg_color.green() + (accent.green() - bg_color.green()) * 0.16),
                round(bg_color.blue() + (accent.blue() - bg_color.blue()) * 0.16),
            ).name()
            auto_base = accent.name()

        track_override = _override("download_bar_track")
        ink_override = _override("download_bar_text")
        fill_override = _override("download_bar_fill")

        track_hex = track_override or auto_track
        if ink_override:
            ink_hex = ink_override
            if not track_override:
                track_hex = _stepped(auto_track, ink_hex)
        else:
            ink_hex = get_best_foreground_color(
                track_hex, dark_color="#121214", light_color="#FFFFFF"
            )
        fill_hex = fill_override or _stepped(auto_base, ink_hex)
        return fill_hex, track_hex, ink_hex

    def _update_downloads_footer_style(self) -> None:
        """Style the flat bar from surface/accent/dominant-colour tokens.

        Colour precedence per channel (see
        ``_resolve_downloads_bar_colors``): ``download_bar_*`` QSettings
        overrides, then the shown thumbnail's dominant colour (track =
        that colour darkened via ``get_dark_container_color``, fill =
        the dominant colour contrast-adjusted to readable ink), then
        the accent fallback.  The bar is flat: square corners
        (``border-radius: 0``) at the unchanged 56px height and a flat
        two-tone fill/track split (see ``_apply_downloads_bar_pill_style``;
        the fill/track derivation here also drives child ink colours).
        The wrapper and every
        child re-assert transparent backgrounds here: the central
        widget's cascading QSS would otherwise paint its opaque
        background over the fill.
        """
        if getattr(self, "_downloads_bar_styling", False):
            return
        self._downloads_bar_styling = True
        try:
            self._update_downloads_footer_style_inner()
        finally:
            self._downloads_bar_styling = False

    def _update_downloads_footer_style_inner(self) -> None:
        accent = getattr(self, "accent_color", None) or "#a1c9fd"
        _bg = str(getattr(self, "background_color", "#111318") or "#111318")

        # Theme base: dominant colour of the shown thumbnail, else accent.
        # Per-channel download_bar_* overrides resolve inside the helper.
        dominant_hex = None
        current = getattr(self, "_downloads_artwork_current", None)
        cache = getattr(self, "_downloads_artwork_cache", None) or {}
        image = cache.get(current) if current else None
        if image is not None:
            try:
                from utils.color_utils import extract_dominant_color

                pixmap = self._downloads_artwork_pixmap(image)
                dominant = (
                    extract_dominant_color(pixmap, app_id=str(current))
                    if not pixmap.isNull()
                    else None
                )
            except Exception:
                logger.debug("Footer dominant colour failed", exc_info=True)
                dominant = None
            if dominant is not None and dominant.isValid():
                dominant_hex = dominant.name()
        fill_hex, track_hex, ink_hex = self._resolve_downloads_bar_colors(
            dominant_hex, str(accent), _bg
        )
        self._downloads_bar_track_hex = track_hex
        self._downloads_bar_fill_hex = fill_hex
        self._downloads_bar_ink_hex = ink_hex

        wrapper = getattr(self, "downloads_bar_wrapper", None)
        if wrapper is not None:
            wrapper.setStyleSheet("background: transparent; border: none;")
        self._apply_downloads_bar_pill_style()
        icon = getattr(self, "downloads_bar_icon", None)
        if icon is not None:
            icon.setStyleSheet("background: transparent; border: none;")
            # Cached artwork survives a theme change; otherwise the tray.
            self._refresh_downloads_bar_icon()
        _name_label = getattr(self, "downloads_bar_name", None)
        if _name_label is not None:
            _name_label.setStyleSheet(
                f"font-size: 12px; font-weight: 600; color: {ink_hex};"
                " background: transparent; border: none;"
            )
        _percent_label = getattr(self, "downloads_bar_percent", None)
        if _percent_label is not None:
            _percent_label.setStyleSheet(
                f"font-size: 15px; font-weight: 700; color: {ink_hex};"
                " background: transparent; border: none;"
            )

    def _update_downloads_button_text(self) -> None:
        """Refresh the bottom bar (and Downloads tab tooltip) from the
        last rendered state plus the queue count. Kept under its legacy
        name: queue/status sync paths call it after every change."""
        tab = getattr(self, "shell_downloads_button", None)
        count = int(getattr(self, "_downloads_queue_count", 0) or 0)
        if tab is not None and not getattr(self, "_downloads_open", False):
            tab.setToolTip(
                f"Show downloads ({count} queued)" if count > 0 else "Show downloads"
            )
        state = getattr(self, "_downloads_last_state", None)
        active_name = getattr(self, "_downloads_active_info", ("",))[0]
        if state is not None:
            self._update_downloads_footer(state, active_name)
            return
        # No render yet: queue-only visibility.
        bar = getattr(self, "downloads_bar", None)
        if bar is None:
            return
        rows = getattr(self, "_downloads_queue_rows", []) or []
        if count > 0:
            first = rows[0][0] if rows else ""
            first_appid = rows[0][2] if rows and len(rows[0]) > 2 else None
            self._sync_downloads_bar_artwork(first_appid)
            self._set_downloads_bar(
                first or "Downloads", "", None, full_detail=f"{count} queued"
            )
        else:
            self._sync_downloads_bar_artwork(None)
            self._set_downloads_bar_visible(False)

    def _ensure_downloads_surface(self):
        """Build the Downloads surface on first use and insert it inline."""
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            return surface
        from ui.widgets.downloads_surface import DownloadsSurface

        background = getattr(self, "background_color", None) or "#111318"
        accent = getattr(self, "accent_color", None) or "#a1c9fd"
        surface = DownloadsSurface(self, background=background, accent=accent)
        surface.pause_requested.connect(self._on_downloads_pause_requested)
        surface.cancel_requested.connect(self._on_downloads_cancel_requested)
        surface.back_requested.connect(self.close_downloads_surface)
        surface.settings_requested.connect(
            lambda: self.open_settings(initial_tab="Downloads")
        )
        self._insert_shell_page_widget(surface)
        surface.hide()
        self.downloads_surface = surface
        self._ensure_downloads_escape_shortcut()
        # Replay the current plain-Python snapshot into the fresh preview.
        last_state = getattr(self, "_downloads_last_state", None)
        if last_state is not None:
            surface.render(last_state, stealth=self._downloads_job_is_proxied())
        name, subtitle, detail, appid = getattr(
            self, "_downloads_active_info", ("", "", "", None)
        )
        if name:
            surface.set_active(name, subtitle, detail, appid=appid)
        surface.set_queue(list(getattr(self, "_downloads_queue_rows", []) or []))
        return surface

    def _on_downloads_pause_requested(self) -> None:
        task_manager = getattr(self, "task_manager", None)
        if task_manager is not None:
            task_manager.toggle_pause()

    def _on_downloads_cancel_requested(self) -> None:
        task_manager = getattr(self, "task_manager", None)
        if task_manager is not None:
            task_manager.cancel_current_job()

    def _apply_downloads_theme(self) -> None:
        self._update_downloads_footer_style()
        self._update_add_game_style()
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            surface.apply_theme(
                getattr(self, "background_color", None) or "#111318",
                getattr(self, "accent_color", None) or "#a1c9fd",
            )

    @staticmethod
    def _downloads_numeric_appid(value):
        from ui.widgets.downloads_surface import numeric_appid

        return numeric_appid(value)

    def _describe_active_download(self, state):
        """Truthful ``(name, subtitle, detail, appid)`` for one render.

        The name comes from the session status line, falling back to the
        task manager's own game metadata.  No ETA, byte counts or other
        invented detail is produced: the subtitle is only a known
        action/job-type word from metadata, and the detail stays empty.
        """
        status_text = str(getattr(state, "status_text", "") or "").strip()
        name = ""
        if status_text:
            if ":" in status_text:
                prefix, rest = status_text.split(":", 1)
                name = rest.strip() if rest.strip() else prefix.strip()
            else:
                name = status_text
        task_manager = getattr(self, "task_manager", None)
        carriers = []
        for attr in ("game_data", "current_job_metadata"):
            carrier = getattr(task_manager, attr, None)
            if isinstance(carrier, dict):
                carriers.append(carrier)
        if not name:
            for carrier in carriers:
                candidate = carrier.get("game_name") or carrier.get("name")
                if candidate:
                    name = str(candidate).strip()
                    break
        if not name and task_manager is not None:
            current_job = getattr(task_manager, "current_job", None)
            if current_job:
                candidate = os.path.basename(str(current_job)).strip()
                if candidate and not candidate.startswith(
                    ("steam_handoff_", "accela_fetch_")
                ):
                    name = candidate
        appid = None
        for carrier in carriers:
            appid = self._downloads_numeric_appid(
                carrier.get("appid") or carrier.get("app_id")
            )
            if appid:
                break
        action_words = {
            "verify": "Verify",
            "validating": "Verify",
            "update": "Update",
            "install": "Install",
            "download": "Download",
            "workshop": "Workshop",
            "resume_omega": "Resume",
        }
        subtitle = ""
        for carrier in carriers:
            for key in ("action", "job_type", "type"):
                word = action_words.get(str(carrier.get(key) or "").strip().lower())
                if word:
                    subtitle = word
                    break
            if subtitle:
                break
        return name, subtitle, "", appid

    def _set_downloads_bar(
        self, name: str, detail: str, progress_value, full_detail: str = ""
    ) -> None:
        """Paint the pill: name, %, and the whole-pill progress fill.

        ``detail`` is accepted for caller compatibility but never shown:
        the pill is single-row, so the phase word, raw speed line and
        queued count (``full_detail``) live only in the tooltip /
        accessible description.  The percentage is derived from
        ``progress_value`` and painted immediately left of Pause (empty
        when indeterminate/failed/queue-only, which also clears the
        fill to the track).  The gradient is rebuilt only when the
        integer percent actually changes.
        """
        bar = getattr(self, "downloads_bar", None)
        if bar is None:
            return
        name_label = getattr(self, "downloads_bar_name", None)
        if name_label is not None and name_label.text() != name:
            name_label.setText(name)
        if name_label is not None:
            name_label.setToolTip(name)
        full = str(full_detail or detail or "").strip()
        value = None
        if progress_value is not None:
            try:
                value = max(0, min(100, int(progress_value)))
            except (TypeError, ValueError):
                value = None
        fill_percent = value if value is not None else 0
        if getattr(self, "_downloads_bar_fill_percent", 0) != fill_percent:
            self._downloads_bar_fill_percent = fill_percent
            self._apply_downloads_bar_pill_style()
        percent_label = getattr(self, "downloads_bar_percent", None)
        if percent_label is not None:
            percent_text = f"{value}%" if value is not None else ""
            if percent_label.text() != percent_text:
                percent_label.setText(percent_text)
            percent_label.setAccessibleDescription(
                f"{value}% complete" if value is not None else ""
            )
        bar.setChecked(bool(getattr(self, "_downloads_open", False)))
        hint = (
            "Back to main view (Esc)"
            if getattr(self, "_downloads_open", False)
            else "Show downloads"
        )
        description = " \u00b7 ".join(p for p in (name, full) if p)
        bar.setToolTip(f"{description} \u2014 {hint}" if description else hint)
        bar.setAccessibleDescription(
            f"{description}. {hint}" if description else hint
        )
        self._set_downloads_bar_visible(True)

    def _downloads_job_is_proxied(self) -> bool:
        """True only when the live task itself acquired a Stealth proxy.

        Real live fields only: ``download_task``/``workshop_task`` and, for
        Omega, its ``_helper`` (a DownloadDepotsTask), checked for an actual
        ``_kuroko_manager``/``_proxy_info_tag``.  Metadata/intent snapshots,
        the global enable toggle and bare proxy URLs are not evidence.
        """
        task_manager = getattr(self, "task_manager", None)
        if task_manager is None:
            return False
        for attr in ("download_task", "workshop_task"):
            task = getattr(task_manager, attr, None)
            if task is None:
                continue
            for candidate in (task, getattr(task, "_helper", None)):
                if candidate is not None and (
                    getattr(candidate, "_kuroko_manager", None) is not None
                    or getattr(candidate, "_proxy_info_tag", None)
                ):
                    return True
        return False

    def _update_downloads_footer(self, state, name: str) -> None:
        """Paint one status snapshot onto the bottom download footer."""
        phase = str(getattr(state, "phase", "idle") or "idle")
        active = phase in ("running", "paused", "cancelling", "completed", "failed")
        count = int(getattr(self, "_downloads_queue_count", 0) or 0)
        if not active and count <= 0:
            # Idle: hide the whole footer and drop any game's artwork so
            # nothing stale can reappear on the next job.
            self._sync_downloads_bar_artwork(None)
            self._set_downloads_bar_visible(False)
            return
        if not active:
            # Queue-only: no live job, but work is waiting. The count is
            # tooltip/accessible-only; the strip shows just the name
            # (and that queued game's cached thumbnail, if any).
            rows = getattr(self, "_downloads_queue_rows", []) or []
            first = rows[0][0] if rows else ""
            first_appid = rows[0][2] if rows and len(rows[0]) > 2 else None
            self._sync_downloads_bar_artwork(first_appid)
            self._set_downloads_bar(
                first or name or "Downloads",
                "",
                None,
                full_detail=f"{count} queued" if count > 0 else "",
            )
            return
        info = getattr(self, "_downloads_active_info", ("", "", "", None))
        active_appid = info[3] if info and len(info) > 3 else None
        self._sync_downloads_bar_artwork(active_appid)
        # On-screen: the percentage sits immediately left of Pause and
        # the whole pill fills to it.  The phase word, raw speed line
        # and queued count go to the tooltip/accessible description.
        progress = getattr(state, "progress", None)
        progress_value = None
        if progress is not None and phase != "failed":
            try:
                progress_value = max(0, min(100, int(progress)))
            except (TypeError, ValueError):
                pass
        speed_text = str(getattr(state, "speed_text", "") or "").strip()
        full = []
        phase_words = {
            "paused": "Paused",
            "cancelling": "Cancelling",
            "completed": "Completed",
            "failed": "Failed",
        }
        if phase in phase_words:
            full.append(phase_words[phase])
        if progress_value is not None:
            full.append(f"{progress_value}%")
        if speed_text and phase == "running":
            if self._downloads_job_is_proxied():
                full.append(f"[Stealth] {speed_text}")
            else:
                full.append(speed_text)
        if count > 0:
            full.append(f"{count} queued")
        self._set_downloads_bar(
            name or "Downloads",
            "",
            progress_value,
            full_detail=" \u00b7 ".join(full),
        )

    def _sync_downloads_from_status(self, state) -> None:
        """Footer + (already-created) surface update for one status render."""
        self._downloads_last_state = state
        name, subtitle, detail, appid = self._describe_active_download(state)
        if str(getattr(state, "phase", "idle") or "idle") == "idle":
            # An idle reset must not resurrect the previous game from the
            # metadata fallback, in the footer or in the preview card.
            name, subtitle, detail, appid = "", "", "", None
        if name:
            self._downloads_active_info = (name, subtitle, detail, appid)
        elif str(getattr(state, "phase", "idle") or "idle") == "idle":
            self._downloads_active_info = ("", "", "", None)
        self._update_downloads_footer(state, name)
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            surface.render(state, stealth=self._downloads_job_is_proxied())
            if name:
                surface.set_active(name, subtitle, detail, appid=appid)

    def _sync_downloads_queue(self, rows) -> None:
        """Store queue rows for footer/reopen and push them to a live surface."""
        cleaned = []
        for row in rows or []:
            try:
                name = row[0]
                action = row[1] if len(row) > 1 else ""
                appid = row[2] if len(row) > 2 else None
            except (TypeError, IndexError, KeyError):
                continue
            cleaned.append(
                (
                    str(name or ""),
                    str(action or ""),
                    self._downloads_numeric_appid(appid),
                )
            )
        self._downloads_queue_rows = cleaned
        self._downloads_queue_count = len(cleaned)
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            surface.set_queue(list(cleaned))
        self._update_downloads_button_text()
        last_state = getattr(self, "_downloads_last_state", None)
        if last_state is not None and str(
            getattr(last_state, "phase", "idle") or "idle"
        ) in ("running", "paused", "cancelling", "completed", "failed"):
            active_name = getattr(self, "_downloads_active_info", ("",))[0]
            self._update_downloads_footer(last_state, active_name)

    def update_nerd_mode(self, nerd: Optional[bool] = None) -> None:
        """Nerd mode has been permanently deprecated."""
        pass

    def update_progress_bar_style(self) -> None:
        self._update_progress_bar_style()
        self.update_media_buttons_style()

    def update_media_buttons_style(self) -> None:
        accent = self.accent_color or "#C06C84"
        # Icon-only flat tiles. Ink follows the window background so
        # hover/pressed stay readable on light themes (previously
        # hard-coded white); accent marks keyboard focus. Re-tinting the
        # glyphs here must preserve the current Pause/Resume state read
        # from the button itself, never reset it to Pause.
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _bg = str(getattr(self, "background_color", "#111318") or "#111318")
        _ov = surface_overlay_rgb(_bg)
        _ink = get_best_foreground_color(_bg, dark_color="#121214", light_color="#FFFFFF")
        btn_style = f"""
            QPushButton {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 18px;
                color: {accent};
                padding: 0px;
            }}
            QPushButton:hover {{
                color: {_ink};
                background-color: rgba({_ov}, 0.08);
            }}
            QPushButton:pressed {{
                color: {_ink};
                background-color: rgba({_ov}, 0.14);
            }}
            QPushButton:focus {{
                color: {_ink};
                border: 1px solid {accent};
            }}
            QPushButton:disabled {{
                color: rgba({_ov}, 0.38);
                background-color: transparent;
                border: 1px solid transparent;
            }}
        """
        sep_style = f"color: rgba({_ov},0.35); font-size: 9pt; padding: 0;"
        if self.media_pause_button:
            self.media_pause_button.setStyleSheet(btn_style)
            try:
                from managers.ui_state_manager import build_media_icon

                _state = getattr(self.media_pause_button, "_media_state", None) or (
                    "resume"
                    if self.media_pause_button.toolTip().strip().lower().startswith("resume")
                    else "pause"
                )
                self.media_pause_button.setIcon(
                    build_media_icon("play" if _state == "resume" else "pause", _ink)
                )
            except Exception:
                logger.debug("Could not re-tint pause icon", exc_info=True)
        if self.media_cancel_button:
            self.media_cancel_button.setStyleSheet(btn_style)
            try:
                from managers.ui_state_manager import build_media_icon

                self.media_cancel_button.setIcon(build_media_icon("stop", _ink))
            except Exception:
                logger.debug("Could not re-tint stop icon", exc_info=True)
        if hasattr(self, "_sep_label") and self._sep_label:
            self._sep_label.setStyleSheet(sep_style)

    def _update_progress_bar_style(self) -> None:
        """Update progress bar styling."""
        if hasattr(self, "progress_bar") and self.progress_bar:
            self.progress_bar.setStyleSheet("background: transparent; border: none;")
            self.progress_bar.update()

    def open_fetch_dialog(self, initial_query: str = "") -> None:
        from ui.dialogs.fetchmanifest import FetchManifestDialog

        self.ui_state.fetch_dialog = FetchManifestDialog(self, initial_query=initial_query)
        self.ui_state.fetch_dialog.exec()
        self.ui_state.fetch_dialog = None

    def open_status_dialog(self) -> None:
        from ui.dialogs.status import StatusDialog

        dialog = StatusDialog(self)
        dialog.exec()

    def open_credits_dialog(self) -> None:
        from ui.dialogs.credits import CreditsDialog

        dialog = CreditsDialog(self)
        dialog.exec()

    @pyqtSlot()
    def update_dashboard_elements(self) -> None:
        """Dynamically update dashboard elements and floating action button."""
        if hasattr(self, "simplified_terminal") and self.simplified_terminal:
            self.simplified_terminal.update_stats()
        self.refresh_system_status()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if not event.mimeData().hasUrls():
            return

        urls = event.mimeData().urls()
        acceptable = False
        for url in urls:
            if url.isLocalFile():
                path = url.toLocalFile()
                if (
                    path.lower().endswith(".zip")
                    or path.lower().endswith(".lua")
                    or path.lower().endswith(".manifest")
                    or os.path.isdir(path)
                ):
                    acceptable = True
                    break

        if acceptable:
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        # Only the (cheap) URL extraction runs here. Walking dropped
        # directories and writing the temporary zip run on a TaskRunner
        # worker (see _start_drop_packaging); the confirmation dialogs and
        # job submission happen on the GUI thread in _on_drop_packaged.
        urls = event.mimeData().urls()
        paths = [url.toLocalFile() for url in urls if url.isLocalFile()]
        if not paths:
            return
        self._gui_phase = "drop packaging"
        self._start_drop_packaging(paths)

    @staticmethod
    def _unlink_drop_temp(path) -> None:
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            pass

    @staticmethod
    def _package_dropped_files(paths, cancel_event=None):
        """Worker body for a drag-drop: collect paths, zip loose files.

        Runs on a TaskRunner thread and must not touch Qt widgets. Returns
        ``{"zips", "temp_path", "packaged", "error", "cancelled"}``. On
        error or cancellation the temporary zip created here is removed
        before returning, so the caller owns ``temp_path`` only on success.
        """
        zips_to_queue = []
        files_to_zip = []

        def _cancelled():
            return cancel_event is not None and cancel_event.is_set()

        for path in paths:
            if _cancelled():
                return {"zips": [], "temp_path": None, "packaged": 0,
                        "error": None, "cancelled": True}
            if path.lower().endswith(".zip"):
                zips_to_queue.append(path)
            elif path.lower().endswith(".lua") or path.lower().endswith(".manifest"):
                files_to_zip.append(path)
            elif os.path.isdir(path):
                for root, _, files in os.walk(path):
                    if _cancelled():
                        return {"zips": [], "temp_path": None, "packaged": 0,
                                "error": None, "cancelled": True}
                    for file in files:
                        if file.lower().endswith(".lua") or file.lower().endswith(".manifest"):
                            files_to_zip.append(os.path.join(root, file))

        if not files_to_zip:
            return {"zips": zips_to_queue, "temp_path": None, "packaged": 0,
                    "error": None, "cancelled": False}

        temp_path = None
        try:
            temp_fd, temp_path = tempfile.mkstemp(suffix=".zip")
            os.close(temp_fd)
            cancelled = False
            with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as zip_ref:
                added_names = set()
                for fpath in files_to_zip:
                    if _cancelled():
                        cancelled = True
                        break
                    bname = os.path.basename(fpath)
                    if bname not in added_names:
                        zip_ref.write(fpath, arcname=bname)
                        added_names.add(bname)
            if cancelled:
                MainWindow._unlink_drop_temp(temp_path)
                return {"zips": [], "temp_path": None, "packaged": 0,
                        "error": None, "cancelled": True}
        except Exception as e:
            MainWindow._unlink_drop_temp(temp_path)
            return {"zips": zips_to_queue, "temp_path": None, "packaged": 0,
                    "error": str(e), "cancelled": False}

        zips_to_queue.append(temp_path)
        return {"zips": zips_to_queue, "temp_path": temp_path,
                "packaged": len(files_to_zip), "error": None, "cancelled": False}

    def _start_drop_packaging(self, paths) -> None:
        """Start packaging a drop on a worker thread; ignore duplicates."""
        runner = getattr(self, "_drop_packaging_runner", None)
        if runner is not None:
            try:
                if runner.is_running():
                    logger.info(
                        "Drop packaging already in progress; ignoring duplicate drop."
                    )
                    return
            except RuntimeError:
                pass
        cancel_event = threading.Event()
        self._drop_cancel_event = cancel_event
        runner = TaskRunner(self)
        self._drop_packaging_runner = runner

        def _work():
            return self._package_dropped_files(paths, cancel_event)

        try:
            runner.run(
                _work,
                on_finished=self._on_drop_packaged,
                on_error=self._on_drop_packaging_error,
            )
        except Exception as e:
            logger.error(f"Failed to start drop packaging worker: {e}")
            self._on_drop_packaging_error((type(e), e, ""))

    def _on_drop_packaging_error(self, error_val) -> None:
        """GUI-thread error slot for the packaging worker (deleted-owner safe)."""
        try:
            from PyQt6 import sip

            if sip.isdeleted(self):
                return
        except Exception:
            pass
        exc = error_val[1] if isinstance(error_val, tuple) and len(error_val) > 1 else error_val
        logger.error(f"Failed to create temporary zip for dropped files: {exc}")
        ThemedMessageBox.critical(
            self, "Error", f"Failed to package dropped files: {exc}"
        )

    def _on_drop_packaged(self, result) -> None:
        """GUI-thread completion: confirm each zip, then queue accepted jobs."""
        try:
            from PyQt6 import sip

            if sip.isdeleted(self):
                return
        except Exception:
            pass
        if not isinstance(result, dict):
            logger.error(f"Unexpected drop packaging result: {result!r}")
            return
        if result.get("cancelled"):
            logger.info("Drop packaging cancelled (window closing).")
            return
        temp_path = result.get("temp_path")
        if result.get("error"):
            # The worker already removed its temp zip on error.
            self._unlink_drop_temp(temp_path)
            logger.error(
                f"Failed to create temporary zip for dropped files: {result['error']}"
            )
            ThemedMessageBox.critical(
                self, "Error", f"Failed to package dropped files: {result['error']}"
            )
            return

        zips_to_queue = result.get("zips") or []
        if temp_path:
            logger.info(
                f"Packaged {result.get('packaged', 0)} loose files into "
                f"temporary zip: {temp_path}"
            )
        if not zips_to_queue:
            return

        from ui.dialogs.zip_confirm_dialog import ZipImportConfirmationDialog

        logger.info(f"Inspecting {len(zips_to_queue)} file(s) for import via drag-drop.")
        for job_path in zips_to_queue:
            try:
                from PyQt6 import sip

                if sip.isdeleted(self):
                    if temp_path and temp_path not in getattr(
                        self, "_drop_temp_zips", set()
                    ):
                        self._unlink_drop_temp(temp_path)
                    return
            except Exception:
                pass
            try:
                dlg = ZipImportConfirmationDialog(
                    parent=self,
                    zip_path=job_path,
                    accent_color=self.accent_color,
                )
                accepted = dlg.exec() == QDialog.DialogCode.Accepted
            except Exception as e:
                logger.error(f"Drop import confirmation failed for {job_path}: {e}")
                if temp_path and temp_path not in getattr(
                    self, "_drop_temp_zips", set()
                ):
                    self._unlink_drop_temp(temp_path)
                return
            if accepted:
                meta = dlg.get_metadata()
                logger.info(f"User confirmed import for {job_path} with metadata: {meta}")
                try:
                    self.job_queue.add_job(job_path, metadata=meta)
                except Exception as e:
                    logger.error(f"Failed to queue dropped import {job_path}: {e}")
                    if job_path == temp_path:
                        self._unlink_drop_temp(job_path)
                else:
                    if job_path == temp_path:
                        # The queued job still needs the file; ownership is
                        # handed to the sweep below, never deleted here.
                        self._track_drop_temp(job_path)
            else:
                logger.info(f"User cancelled import for {job_path}")
                if job_path == temp_path:
                    self._unlink_drop_temp(job_path)

    def _track_drop_temp(self, path) -> None:
        """Track an accepted drop's temp zip until its job no longer uses it."""
        tracked = getattr(self, "_drop_temp_zips", None)
        if tracked is None:
            tracked = set()
            self._drop_temp_zips = tracked
        tracked.add(path)
        self._schedule_drop_temp_sweep()

    def _schedule_drop_temp_sweep(self) -> None:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(1000)
        timer.timeout.connect(self._sweep_drop_temp_files)
        self._drop_temp_sweep_timer = timer
        timer.start()

    def _sweep_drop_temp_files(self) -> None:
        """Delete tracked temp zips once no queued/running job references them."""
        tracked = getattr(self, "_drop_temp_zips", None)
        if not tracked:
            return
        queued_paths = set()
        for job in getattr(getattr(self, "job_queue", None), "job_queue", []) or []:
            try:
                queued_paths.add(job.get("path"))
            except AttributeError:
                continue
        processing = bool(
            getattr(getattr(self, "task_manager", None), "is_processing", False)
        )
        remaining = set()
        for path in tracked:
            if path in queued_paths or processing:
                remaining.add(path)
            else:
                self._unlink_drop_temp(path)
        self._drop_temp_zips = remaining
        if remaining:
            self._schedule_drop_temp_sweep()

    def closeEvent(self, event) -> None:
        """Handle application shutdown."""
        titlebar = getattr(self, "bottom_titlebar", None)
        if titlebar and titlebar.search_controller:
            titlebar.search_controller.close()
        # Embedded pages first: Settings saves (no network refresh while
        # shutting down) and Library stops its workers before teardown.
        self._shell_shutting_down = True
        self._shell_transitioning = True
        try:
            self._pause_embedded_settings(refresh=False)
            self._pause_embedded_library()
            self._hide_downloads_for_navigation()
        finally:
            self._shell_transitioning = False
        try:
            # Cancel any in-flight drop packaging (bounded wait) and remove
            # tracked temporary zips so none outlive the window. A worker
            # still running past the wait checks the cancel event between
            # files and removes its own temp zip before returning.
            cancel_event = getattr(self, "_drop_cancel_event", None)
            if cancel_event is not None:
                cancel_event.set()
            drop_runner = getattr(self, "_drop_packaging_runner", None)
            if drop_runner is not None:
                try:
                    drop_runner.stop(wait_ms=500, terminate_on_timeout=False)
                except Exception as e:
                    logger.debug(f"[MainWindow] Error stopping drop packaging on exit: {e}")
            for temp_path in list(getattr(self, "_drop_temp_zips", []) or []):
                self._unlink_drop_temp(temp_path)
            self._drop_temp_zips = set()
            if hasattr(self, "web_server_manager") and self.web_server_manager:
                self.web_server_manager.stop()
            try:
                from utils.isp_bypass import TorManager
                TorManager.stop_tor()
            except Exception as e:
                logger.debug(f"[MainWindow] Error stopping TorManager on exit: {e}")
            try:
                from core.steamdb_scraper import ByparrManager
                ByparrManager.stop()
            except Exception as e:
                logger.debug(f"[MainWindow] Error stopping ByparrManager on exit: {e}")
            # Signal SLS background retry workers to stop before teardown
            try:
                from utils.slssteam_integration import register_shutdown
                register_shutdown()
            except Exception as e:
                logger.debug(f"[MainWindow] Error registering SLS shutdown: {e}")
            from utils.update_status_cache import get_update_cache
            get_update_cache().save()  # Force synchronous save of status cache before exit
            self.task_manager.cleanup()
            self.job_queue.clear()
            self.game_manager.cleanup()
        except Exception as e:
            logger.error(f"Error during shutdown: {e}")
        finally:
            try:
                from utils.kuroko import stop_stealth_tunnels
                stop_stealth_tunnels()
            except Exception as e:
                logger.debug(f"[MainWindow] Error stopping stealth tunnels on exit: {e}")
            MainWindow._cleanup_logging()

        super().closeEvent(event)
        if event.isAccepted():
            QApplication.exit(0)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        settings = self.settings
        preset = settings.value("material_preset", "ocean", type=str) if settings else "ocean"
        custom_bg = settings.value("theme_background_image", "", type=str) if settings else ""

        painter = QPainter(self)
        rect = self.rect()

        bg_path_to_draw = None
        if custom_bg and os.path.exists(custom_bg):
            bg_path_to_draw = custom_bg
        elif preset == "halloween":
            bg_candidates = [
                os.path.expanduser("~/Pictures/halloween-scary-zombie-horror-graveyard-background-vector.jpg"),
                Paths.resource("halloween_bg.jpg"),
            ]
            for p in bg_candidates:
                if p and os.path.exists(str(p)):
                    bg_path_to_draw = str(p)
                    break
        elif preset == "christmas":
            christmas_bg = Paths.resource("christmas/christmas_bg.jpg")
            if christmas_bg.exists():
                bg_path_to_draw = str(christmas_bg)

        if bg_path_to_draw:
            if (
                not hasattr(self, "_active_bg_path")
                or self._active_bg_path != bg_path_to_draw
                or not hasattr(self, "_custom_bg_pixmap")
                or self._custom_bg_pixmap is None
            ):
                self._active_bg_path = bg_path_to_draw
                self._custom_bg_pixmap = QPixmap(bg_path_to_draw)

            # Deep dark background base
            base_col = QColor(self.background_color or "#0d0d0f")
            painter.fillRect(rect, base_col)

            if hasattr(self, "_custom_bg_pixmap") and self._custom_bg_pixmap and not self._custom_bg_pixmap.isNull():
                if (
                    not hasattr(self, "_cached_scaled_bg")
                    or self._cached_scaled_bg is None
                    or getattr(self, "_cached_scaled_size", None) != rect.size()
                    or getattr(self, "_cached_scaled_path", None) != bg_path_to_draw
                ):
                    self._cached_scaled_size = rect.size()
                    self._cached_scaled_path = bg_path_to_draw
                    self._cached_scaled_bg = self._custom_bg_pixmap.scaled(
                        rect.size(),
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )

                scaled = self._cached_scaled_bg
                x = (rect.width() - scaled.width()) // 2
                y = (rect.height() - scaled.height()) // 2

                # Atmospheric opacity
                bg_opacity = 0.35 if preset == "christmas" else 0.50
                painter.setOpacity(bg_opacity)
                painter.drawPixmap(x, y, scaled)
                painter.setOpacity(1.0)

                # Vertical gradient overlay: strong top vignette, gradually decreasing towards bottom
                gradient = QLinearGradient(0, 0, 0, rect.height())
                gradient.setColorAt(0.0, QColor(base_col.red(), base_col.green(), base_col.blue(), 235))
                gradient.setColorAt(0.18, QColor(base_col.red(), base_col.green(), base_col.blue(), 175))
                gradient.setColorAt(0.40, QColor(base_col.red(), base_col.green(), base_col.blue(), 115))
                gradient.setColorAt(0.65, QColor(base_col.red(), base_col.green(), base_col.blue(), 65))
                gradient.setColorAt(0.85, QColor(base_col.red(), base_col.green(), base_col.blue(), 35))
                gradient.setColorAt(1.0, QColor(base_col.red(), base_col.green(), base_col.blue(), 20))
                painter.fillRect(rect, gradient)
        else:
            bg_col = QColor(self.background_color or "#000000")
            painter.fillRect(rect, bg_col)

        # Christmas snowfall particle simulation overlay
        if preset == "christmas":
            if not hasattr(self, "_snow_engine") or self._snow_engine is None:
                from ui.particles.snow_engine import SnowEngine
                self._snow_engine = SnowEngine(
                    self,
                    flake_count=100,
                    on_flake_landed=lambda x_norm, amt: (
                        self.bottom_titlebar.add_snow_at(x_norm, amt)
                        if getattr(self, "bottom_titlebar", None)
                        else None
                    ),
                )
                self._snow_engine.start()
            elif not self._snow_engine.is_running():
                self._snow_engine.start()
            self._snow_engine.paint(painter, rect.width(), rect.height())
        else:
            if hasattr(self, "_snow_engine") and self._snow_engine and self._snow_engine.is_running():
                self._snow_engine.stop()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        pos = event.pos()
        prev = getattr(self, "_last_window_pos", None)
        self._last_window_pos = pos
        if prev is None:
            return
        dx = float(pos.x() - prev.x())
        dy = float(pos.y() - prev.y())
        if getattr(self, "_snow_engine", None) and self._snow_engine.is_running():
            self._snow_engine.apply_window_impulse(dx, dy)
            if getattr(self, "bottom_titlebar", None):
                self.bottom_titlebar.shake_snow(dx, dy)

    def reposition_titlebar(self, position: str) -> None:
        """Dynamically reposition the titlebar without restart."""
        if not hasattr(self, "bottom_titlebar") or not self.bottom_titlebar:
            return

        self.layout.removeWidget(self.bottom_titlebar)
        self.bottom_titlebar.setParent(None)

        if position == "top":
            self.layout.insertWidget(0, self.bottom_titlebar)
        else:
            self.layout.addWidget(self.bottom_titlebar)

        self.titlebar_position = position
        logger.info(f"Titlebar repositioned to: {position}")

    @staticmethod
    def _cleanup_logging() -> None:
        """Clean up logging system."""
        try:
            atexit.unregister(logging.shutdown)
            logging.getLogger().removeHandler(qt_log_handler)
            qt_log_handler.close()
            logger.info("QtLogHandler removed and atexit hook unregistered.")
            logging.shutdown()
        except Exception as e:
            # Last resort: the logger is being torn down here, so emit to stderr
            # directly rather than through it.
            print(f"Error during custom logger shutdown: {e}", file=sys.stderr)  # noqa: T201