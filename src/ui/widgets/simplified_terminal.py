import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Optional

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from ui.widgets.active_game_card import ActiveGameCard
from ui.widgets.recent_activity_item import RecentActivityItemWidget
from ui.widgets.updates_panel import UpdatesPanel, UpdateItemWidget
from utils.qt_utils import clear_layout
from utils.paths import Paths

if TYPE_CHECKING:
    from ui.main_window import MainWindow

logger = logging.getLogger(__name__)


class SimplifiedTerminalWidget(QWidget):
    """A simplified terminal widget that displays stats and quotes when idle, and a job progress checklist when active."""

    def __init__(self, main_window: "MainWindow"):
        super().__init__(main_window)
        self.main_window = main_window
        self.settings = main_window.settings
        self.installation_history = []
        self._total_updates = 0
        # Reconciliation state: key -> live row widget, so refreshes reuse
        # unchanged rows instead of clear+rebuild (see _reconcile_layout).
        self._update_rows = {}
        self._history_rows = {}
        self._updates_placeholder = None
        self._history_placeholder = None

        self._stats_timer = QTimer(self)
        self._stats_timer.setSingleShot(True)
        self._stats_timer.setInterval(120)
        self._stats_timer.timeout.connect(self._do_update_stats)

        self.setStyleSheet("background: transparent;")
        self.init_ui()

        # Connect signals from GameManager to update stats & loading state
        if hasattr(self.main_window, "game_manager") and self.main_window.game_manager:
            gm = self.main_window.game_manager
            gm.library_updated.connect(self._on_library_updated, Qt.ConnectionType.QueuedConnection)
            gm.game_update_status_changed.connect(
                self._on_game_update_status_changed, Qt.ConnectionType.QueuedConnection
            )
            gm.scan_complete.connect(self._on_scan_complete, Qt.ConnectionType.QueuedConnection)
            gm.update_check_started.connect(self._on_update_check_started, Qt.ConnectionType.QueuedConnection)
            gm.all_updates_checked.connect(self._on_update_check_finished, Qt.ConnectionType.QueuedConnection)

        self._do_update_stats()
        self.update_history_display()
        self.update_style()

    @pyqtSlot()
    def _on_library_updated(self):
        self.update_stats(immediate=True)

    @pyqtSlot(str, str)
    def _on_game_update_status_changed(self, appid: str, status: str):
        self.update_stats(immediate=False)

    @pyqtSlot(int)
    @pyqtSlot()
    def _on_scan_complete(self, count: int = 0):
        self.update_stats(immediate=True)

    @pyqtSlot()
    def _on_update_check_started(self):
        if hasattr(self, "refresh_updates_btn") and self.refresh_updates_btn:
            self.refresh_updates_btn.set_loading(True)
            self.refresh_updates_btn.setToolTip("Checking for updates...")

    @pyqtSlot()
    def _on_update_check_finished(self):
        if hasattr(self, "refresh_updates_btn") and self.refresh_updates_btn:
            self.refresh_updates_btn.set_loading(False)
            self.refresh_updates_btn.setToolTip("Force re-check updates for all games")
        self.update_stats(immediate=True)

    def disconnect_signals(self):
        """Disconnect signals from GameManager on widget teardown."""
        if hasattr(self.main_window, "game_manager") and self.main_window.game_manager:
            gm = self.main_window.game_manager
            for sig, slot in [
                (gm.library_updated, self._on_library_updated),
                (gm.game_update_status_changed, self._on_game_update_status_changed),
                (gm.scan_complete, self._on_scan_complete),
                (gm.update_check_started, self._on_update_check_started),
                (gm.all_updates_checked, self._on_update_check_finished),
            ]:
                try:
                    sig.disconnect(slot)
                except Exception:
                    pass

    def init_ui(self):
        self.layout = QStackedLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(4)

        # --- VIEW 0: IDLE STATE (3-Column Dashboard) ---
        self.idle_widget = QWidget()
        idle_layout = QHBoxLayout(self.idle_widget)
        idle_layout.setContentsMargins(0, 0, 0, 0)
        idle_layout.setSpacing(8)

        panel_style = """
            QFrame {
                background-color: rgba(18, 18, 22, 230);
                border: 1px solid rgba(255, 255, 255, 12);
                border-radius: 6px;
            }
            QLabel {
                border: none;
                background: transparent;
            }
        """

        scrollbar_style = """
            QScrollBar:vertical {
                border: none;
                background: rgba(0, 0, 0, 10);
                width: 4px;
                margin: 0px;
                border-radius: 2px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 30);
                min-height: 20px;
                border-radius: 2px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(255, 255, 255, 60);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
        """

        # Column 1: Available Updates (formerly Column 2)
        self.panel_mid = UpdatesPanel(self)
        self.panel_mid.setFrameShape(QFrame.Shape.StyledPanel)
        self.panel_mid.setStyleSheet(panel_style)
        mid_layout = QVBoxLayout(self.panel_mid)
        mid_layout.setContentsMargins(8, 6, 8, 6)
        mid_layout.setSpacing(4)

        self.updates_title = QLabel("PENDING UPDATES")
        self.updates_scroll = QScrollArea()
        self.updates_scroll.setWidgetResizable(True)
        self.updates_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.updates_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.updates_scroll.verticalScrollBar().setStyleSheet(scrollbar_style)

        self.updates_scroll_widget = QWidget()
        self.updates_scroll_widget.setStyleSheet("background: transparent;")
        self.updates_scroll_layout = QVBoxLayout(self.updates_scroll_widget)
        self.updates_scroll_layout.setContentsMargins(0, 0, 0, 0)
        self.updates_scroll_layout.setSpacing(2)
        self.updates_scroll.setWidget(self.updates_scroll_widget)

        mid_layout.addWidget(self.updates_title)
        mid_layout.addWidget(self.updates_scroll, 1)

        # Floating Update All Action Button
        self.update_all_btn = QPushButton("⟳ Update All (0)", self.panel_mid)
        self.update_all_btn.setFixedHeight(36)
        self.update_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update_all_btn.clicked.connect(self.main_window.run_update_all_flow)
        self.update_all_btn.hide()

        # Floating Refresh Updates Button (ProgressButton with loading animation)
        from ui.progress_button import ProgressButton
        from utils.color_utils import get_best_foreground_color, get_dark_container_color, make_svg_icon
        from PyQt6.QtCore import QSize

        accent = getattr(self.main_window, "accent_color", "#C06C84") or "#C06C84"
        fg = get_best_foreground_color(accent, dark_color="#121214", light_color="#FFFFFF")
        disabled_bg = get_dark_container_color(accent)

        self.refresh_updates_btn = ProgressButton("", self.panel_mid)
        self.refresh_updates_btn.setFixedSize(36, 36)
        self.refresh_updates_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_updates_btn.clicked.connect(self.main_window.force_check_all_updates)
        icon_ref = make_svg_icon(Paths.icon("ref3.svg"), fg, size=20)
        self.refresh_updates_btn.setIcon(icon_ref)
        self.refresh_updates_btn.setIconSize(QSize(20, 20))
        self.refresh_updates_btn.setToolTip("Force re-check updates for all games")
        self.refresh_updates_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {accent};
                color: {fg};
                border: none;
                border-radius: 18px;
                padding: 0px;
            }}
            QPushButton:hover {{
                background-color: #FFFFFF;
                color: #000000;
            }}
            QPushButton:pressed {{
                background-color: {disabled_bg};
            }}
            QPushButton:disabled {{
                background-color: {disabled_bg};
                opacity: 0.5;
            }}
        """)
        self.refresh_updates_btn.show()
        self.refresh_updates_btn.raise_()

        # Column 2: Session Activity Log (formerly Column 3)
        self.panel_right = QFrame()
        self.panel_right.setFrameShape(QFrame.Shape.StyledPanel)
        self.panel_right.setStyleSheet(panel_style)
        right_layout = QVBoxLayout(self.panel_right)
        right_layout.setContentsMargins(8, 6, 8, 6)
        right_layout.setSpacing(4)

        self.history_title = QLabel("RECENT ACTIVITY")
        self.history_scroll = QScrollArea()
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_scroll.verticalScrollBar().setStyleSheet(scrollbar_style)

        self.history_scroll_widget = QWidget()
        self.history_scroll_widget.setStyleSheet("background: transparent;")
        self.history_scroll_layout = QVBoxLayout(self.history_scroll_widget)
        self.history_scroll_layout.setContentsMargins(0, 0, 0, 0)
        self.history_scroll_layout.setSpacing(4)
        self.history_scroll.setWidget(self.history_scroll_widget)

        right_layout.addWidget(self.history_title)
        right_layout.addWidget(self.history_scroll, 1)

        self.update_history_display()

        # Add panels to idle layout (now 2 columns instead of 3)
        idle_layout.addWidget(self.panel_mid, 1)
        idle_layout.addWidget(self.panel_right, 1)

        # --- VIEW 1: ACTIVE JOB STATE ---
        self.active_widget = QWidget()
        active_layout = QVBoxLayout(self.active_widget)
        active_layout.setContentsMargins(0, 0, 0, 0)
        active_layout.setSpacing(4)

        # Header aligned with "Download Queue" on the left
        self.active_title = QLabel("Active Download")
        active_layout.addWidget(self.active_title)

        # Hero Game Banner Card with Thumbnail Background
        self.active_game_card = ActiveGameCard(self)
        active_layout.addWidget(self.active_game_card, 1)

        self.layout.addWidget(self.idle_widget)
        self.layout.addWidget(self.active_widget)

        # Set to Idle by default
        self.layout.setCurrentIndex(0)

    def update_stats(self, immediate: bool = False):
        """Request stats update. Debounced by default to prevent UI freezes during batch checks."""
        if threading.current_thread() is not threading.main_thread():
            from utils.main_thread import post_to_main_thread
            post_to_main_thread(self.update_stats, immediate)
            return

        if immediate:
            self._stats_timer.stop()
            self._do_update_stats()
        else:
            # A bulk update check emits a status change per game. At 120 ms
            # that rebuilt the whole dashboard (and repainted it) more than a
            # hundred times while the check ran; half a second keeps the
            # pending-updates list live without flooding the paint queue.
            if not self._stats_timer.isActive():
                self._stats_timer.start(500)

    @staticmethod
    def _live_widget(widget) -> bool:
        """True when `widget` is a usable, non-deleted Qt widget."""
        if widget is None:
            return False
        try:
            return not sip.isdeleted(widget)
        except Exception:
            return True

    def _reconcile_layout(self, layout, desired, keep_detached=()):
        """Make `layout` hold exactly `desired` widgets (plus a trailing stretch).

        Widgets already in the layout are detached with takeAt() and re-added
        in the wanted order, so surviving rows keep their identity (and any
        artwork/state they already hold) across refreshes. Widgets that are
        no longer wanted are hidden, unparented and deleted — except those
        listed in `keep_detached`, which are only detached so the caller can
        re-add the very same placeholder object later.
        """
        keep_ids = {id(w) for w in keep_detached}
        desired_ids = {id(w) for w in desired}

        current = []
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                current.append(widget)
            else:
                sub_layout = item.layout()
                if sub_layout is not None:
                    clear_layout(sub_layout)
                    sub_layout.deleteLater()
                # Spacer items (the trailing stretch) are dropped and recreated.

        for widget in current:
            if id(widget) in desired_ids:
                continue
            widget.hide()
            widget.setParent(None)
            if id(widget) not in keep_ids:
                widget.deleteLater()

        for widget in desired:
            layout.addWidget(widget)
        layout.addStretch()

    def _updates_placeholder_widget(self, text: str) -> QLabel:
        """The single reusable 'no updates / scanning' row for the updates list."""
        placeholder = getattr(self, "_updates_placeholder", None)
        if not self._live_widget(placeholder):
            placeholder = QLabel(text)
            placeholder.setStyleSheet("color: #888888; font-style: italic; font-size: 9pt;")
            placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._updates_placeholder = placeholder
        elif placeholder.text() != text:
            placeholder.setText(text)
        return placeholder

    def _history_placeholder_widget(self) -> QLabel:
        """The single reusable empty-state row for the history list."""
        placeholder = getattr(self, "_history_placeholder", None)
        if not self._live_widget(placeholder):
            placeholder = QLabel("No recent installation activity")
            placeholder.setStyleSheet("color: #888888; font-style: italic; font-size: 9pt;")
            placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._history_placeholder = placeholder
        return placeholder

    def _do_update_stats(self):
        if sip.isdeleted(self):
            return

        if not hasattr(self.main_window, "game_manager") or not self.main_window.game_manager:
            return

        settings = self.main_window.settings
        gm = self.main_window.game_manager
        games = gm.games
        total_games = len(games)

        # Trigger system status refresh in the main window to update Row 1/2 size and updates count!
        if hasattr(self.main_window, "refresh_system_status"):
            self.main_window.refresh_system_status()

        # If scan is currently running and no games have been populated yet
        is_scanning = getattr(gm, "is_scanning", False)
        if total_games == 0 and is_scanning:
            placeholder = self._updates_placeholder_widget("Scanning installed games...")
            self._update_rows = {}
            self._reconcile_layout(
                self.updates_scroll_layout, [placeholder], keep_detached=(placeholder,)
            )
            return

        # Split the pending work by who owns it:
        #  - ASSella-managed games are downloaded by DepotDownloader.
        #  - Steam-managed (AT0-M) games are downloaded by Steam; ASSella only
        #    syncs the decryption keys SLSsteam needs.
        from utils.game_modes import is_atom_managed

        download_games = []
        at0m_key_ready = []
        has_key_pending = False
        for g in games:
            status = g.get("update_status")
            if status == "key_pending":
                has_key_pending = True
            if status != "update_available":
                continue
            appid = str(g.get("appid", ""))
            if settings.value(
                f"exclude_from_update_all/{appid}", False, type=bool
            ):
                continue
            if settings.value(f"pin_build/{appid}", False, type=bool):
                continue
            if is_atom_managed(g):
                at0m_key_ready.append(g)
            else:
                download_games.append(g)

        total_downloads = len(download_games)
        total_key_syncs = len(at0m_key_ready)
        total_updates = total_downloads + total_key_syncs

        # Show/Hide/Configure the Floating Update All Action Button
        accent = getattr(self.main_window, "accent_color", "#C06C84") or "#C06C84"
        bg = getattr(self.main_window, "background_color", "#000000") or "#000000"

        from utils.color_utils import get_best_foreground_color, get_dark_container_color, make_svg_icon
        from PyQt6.QtCore import QSize

        fg = get_best_foreground_color(accent, dark_color="#121214", light_color="#FFFFFF")
        disabled_bg = get_dark_container_color(accent)

        if hasattr(self, "update_all_btn") and self.update_all_btn:
            if total_updates > 0:
                if total_key_syncs and total_downloads:
                    self.update_all_btn.setText(
                        f" Update All ({total_downloads} games + {total_key_syncs} keys)"
                    )
                elif total_key_syncs:
                    self.update_all_btn.setText(f" Update All ({total_key_syncs} keys)")
                else:
                    self.update_all_btn.setText(f" Update All ({total_downloads})")
                icon_cloud = make_svg_icon(Paths.icon("dl_cloud.svg"), fg, size=18)
                self.update_all_btn.setIcon(icon_cloud)
                self.update_all_btn.setIconSize(QSize(18, 18))

                is_all_running = getattr(self.main_window, "_update_all_running", False)
                self.update_all_btn.setEnabled(not is_all_running)
                if is_all_running:
                    self.update_all_btn.setToolTip("Queueing updates...")
                elif total_key_syncs and total_downloads:
                    self.update_all_btn.setToolTip(
                        f"Queue updates for {total_downloads} game(s) and sync the "
                        f"decryption keys for {total_key_syncs} AT0-M game(s)"
                    )
                elif total_key_syncs:
                    self.update_all_btn.setToolTip(
                        f"Sync the decryption keys for {total_key_syncs} AT0-M game(s). "
                        f"Steam downloads the game itself."
                    )
                else:
                    self.update_all_btn.setToolTip("Queue updates for all pending games")

                self.update_all_btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {accent};
                        color: {fg};
                        border: none;
                        border-radius: 18px;
                        font-weight: bold;
                        font-size: 9.5pt;
                        padding-left: 10px;
                        padding-right: 14px;
                    }}
                    QPushButton:hover {{
                        background-color: #FFFFFF;
                        color: #000000;
                    }}
                    QPushButton:pressed {{
                        background-color: {disabled_bg};
                        color: #FFFFFF;
                    }}
                    QPushButton:disabled {{
                        background-color: {disabled_bg};
                        color: rgba(255, 255, 255, 0.4);
                    }}
                """)
                self.update_all_btn.show()
            else:
                self.update_all_btn.hide()

        # Show/Configure the Floating Refresh Updates Button (Always visible)
        if hasattr(self, "refresh_updates_btn") and self.refresh_updates_btn:
            is_checking = False
            if hasattr(self.main_window, "game_manager") and self.main_window.game_manager:
                gm = self.main_window.game_manager
                is_checking = (getattr(gm, "manifest_check_task", None) is not None or getattr(gm, "manifest_check_runner", None) is not None)

            if is_checking:
                self.refresh_updates_btn.set_loading(True)
                self.refresh_updates_btn.setToolTip("Checking for updates...")
            else:
                self.refresh_updates_btn.set_loading(False)
                self.refresh_updates_btn.setText("")
                icon_ref = make_svg_icon(Paths.icon("ref3.svg"), fg, size=20)
                self.refresh_updates_btn.setIcon(icon_ref)
                self.refresh_updates_btn.setIconSize(QSize(20, 20))
                self.refresh_updates_btn.setToolTip("Force re-check updates for all games")

            self.refresh_updates_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {accent};
                    color: {fg};
                    border: none;
                    border-radius: 18px;
                    padding: 0px;
                }}
                QPushButton:hover {{
                    background-color: #FFFFFF;
                    color: #000000;
                }}
                QPushButton:pressed {{
                    background-color: {disabled_bg};
                }}
                QPushButton:disabled {{
                    background-color: {disabled_bg};
                    opacity: 0.5;
                }}
            """)
            self.refresh_updates_btn.show()

        # Trigger positioning layout check
        self.main_window.position_update_all_btn()

        self._total_updates = total_updates
        if hasattr(self, "panel_mid") and self.panel_mid:
            self.panel_mid.update()

        if total_downloads + total_key_syncs == 0:
            msg = "No actionable updates (waiting for depot keys)" if has_key_pending else "All games up-to-date"
            placeholder = self._updates_placeholder_widget(msg)
            self._update_rows = {}
            self._reconcile_layout(
                self.updates_scroll_layout, [placeholder], keep_detached=(placeholder,)
            )
            return

        accent = getattr(self.main_window, "accent_color", "#C06C84") or "#C06C84"
        sync_callback = getattr(self.main_window, "sync_at0m_keys", None)
        running_appids = getattr(self.main_window, "_at0m_key_syncs_running", None) or set()
        action_tooltip = (
            "Fetch the decryption keys from the configured provider and add them to "
            "SLSsteam. Steam downloads the game itself."
        )

        def _row_label(g):
            name = g.get("game_name", "Unknown Game")
            appid = str(g.get("appid", ""))
            from utils.dlc_helpers import is_dlc_only_mode
            if appid and is_dlc_only_mode(appid):
                name = f"{name} [DLC MODE]"
            return name

        def _make_row(g, badge_text, badge_color, action_text="", action_callback=None):
            return UpdateItemWidget(
                str(g.get("appid", "")),
                _row_label(g),
                accent,
                self,
                badge_text=badge_text,
                badge_color=badge_color,
                action_text=action_text,
                action_callback=action_callback,
                action_tooltip=(
                    action_tooltip if action_text else ""
                ),
            )

        # Reconcile instead of clear+rebuild: a row is keyed by
        # (appid, kind, accent) — the kind fixes which badge/action the row
        # was built with, so a surviving row never needs its chrome swapped.
        # Unchanged rows keep their widget (and artwork); changed labels,
        # running state and callbacks are refreshed in place; vanished rows
        # are removed by _reconcile_layout.
        existing_rows = getattr(self, "_update_rows", None) or {}
        new_rows = {}
        desired_rows = []

        def _reconcile_row(g, kind, badge_text, action_text, action_callback):
            appid = str(g.get("appid", ""))
            key = (appid, kind, accent)
            label = _row_label(g)
            running = kind == "at0m" and appid in running_appids
            row = existing_rows.get(key)
            if not self._live_widget(row):
                row = _make_row(
                    g, badge_text, "#CE93D8",
                    action_text=action_text, action_callback=action_callback,
                )
                row._recon_callback = action_callback
            else:
                row.appid = appid
                row.name = label
                row.accent_color = accent

            if getattr(row, "lbl", None) is not None and row.lbl.text() != label:
                row.lbl.setText(label)
            badge = getattr(row, "badge", None)
            if badge is not None and badge.text() != badge_text:
                badge.setText(badge_text)
            btn = getattr(row, "action_btn", None)
            if btn is not None:
                want_text = "Syncing…" if running else action_text
                if btn.text() != want_text:
                    btn.setText(want_text)
                if btn.isEnabled() == running:
                    btn.setEnabled(not running)
                want_tooltip = action_tooltip if action_text else ""
                if btn.toolTip() != want_tooltip:
                    btn.setToolTip(want_tooltip)
                if getattr(row, "_recon_callback", None) != action_callback:
                    row._recon_callback = action_callback
                    try:
                        btn.clicked.disconnect()
                    except TypeError:
                        logger.debug("Dashboard button had no previous click handler", exc_info=True)
                    if action_callback is not None:
                        btn.clicked.connect(
                            lambda _checked=False, cb=action_callback, aid=appid: cb(aid)
                        )
            new_rows[key] = row
            desired_rows.append(row)

        for g in download_games:
            _reconcile_row(g, "download", "", "", None)
        for g in at0m_key_ready:
            _reconcile_row(g, "at0m", "AT0-M", "Sync Keys", sync_callback)

        self._update_rows = new_rows
        placeholder = getattr(self, "_updates_placeholder", None)
        keep = (placeholder,) if self._live_widget(placeholder) else ()
        self._reconcile_layout(self.updates_scroll_layout, desired_rows, keep_detached=keep)

    def add_history_entry(self, entry):
        from utils.history_cache import get_history_cache
        get_history_cache().add_entry(entry)
        self.update_history_display()

    @staticmethod
    def _history_entry_key(entry) -> tuple:
        """Stable content key for one history entry.

        Every field participates, so an unchanged entry always maps to the
        same widget across refreshes (even when newer entries push it down),
        while an entry whose content actually changed is rebuilt rather
        than left showing stale text.
        """
        if not isinstance(entry, dict):
            return (repr(entry),)
        parts = []
        for field in sorted(entry.keys(), key=lambda k: str(k)):
            value = entry[field]
            if not isinstance(value, (str, int, float, bool, type(None))):
                value = repr(value)
            parts.append((str(field), value))
        return tuple(parts)

    def update_history_display(self):
        from utils.history_cache import get_history_cache
        history = get_history_cache().get_history()

        if not history:
            placeholder = self._history_placeholder_widget()
            self._history_rows = {}
            self._reconcile_layout(self.history_scroll_layout, [placeholder])
            return

        # Reuse the separators already in the layout (they are stateless);
        # extras are dropped by _reconcile_layout with the removed rows.
        separators = []
        for index in range(self.history_scroll_layout.count()):
            item = self.history_scroll_layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is not None and getattr(widget, "_history_separator", False):
                separators.append(widget)

        # Reconcile instead of clear+rebuild: entries are keyed by content
        # (+ occurrence index for exact duplicates), so prepending a new
        # entry moves the surviving widgets down instead of recreating them.
        existing_rows = getattr(self, "_history_rows", None) or {}
        new_rows = {}
        desired = []
        occurrences = {}
        for index, entry in enumerate(history):
            base_key = self._history_entry_key(entry)
            occurrence = occurrences.get(base_key, 0)
            occurrences[base_key] = occurrence + 1
            key = (base_key, occurrence)

            item_widget = existing_rows.get(key)
            if not self._live_widget(item_widget):
                item_widget = RecentActivityItemWidget(entry, parent_terminal=self)
            new_rows[key] = item_widget
            desired.append(item_widget)

            if index < len(history) - 1:
                if separators:
                    line = separators.pop(0)
                else:
                    line = QFrame()
                    line.setFrameShape(QFrame.Shape.HLine)
                    line.setFrameShadow(QFrame.Shadow.Sunken)
                    line.setStyleSheet("background-color: rgba(255, 255, 255, 0.05); border: none; height: 1px;")
                    line._history_separator = True
                desired.append(line)

        self._history_rows = new_rows
        self._reconcile_layout(self.history_scroll_layout, desired)

    def _open_game_details(self, appid: str):
        """Open Game Details page for a game clicked in the recent activity list."""
        if not appid or not str(appid).isdigit() or str(appid).lower() == "workshop":
            return

        def _open():
            try:
                from ui.dialogs.gamelibrary import GameLibraryDialog
                dialog = GameLibraryDialog(self.main_window, show_details_for_appid=str(appid))
                dialog.exec()
            except Exception as e:
                logger.error(f"Failed to open game details from recent activity for {appid}: {e}")

        from PyQt6.QtCore import QTimer
        QTimer.singleShot(0, _open)

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes <= 0:
            return "0 B"
        size_name = ("B", "KB", "MB", "GB", "TB")
        import math
        i = int(math.floor(math.log(size_bytes, 1024)))
        p = math.pow(1024, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_name[i]}"

    @staticmethod
    def _format_duration(duration_seconds: float) -> str:
        if duration_seconds < 60:
            return f"{int(duration_seconds)}s"
        minutes = int(duration_seconds // 60)
        seconds = int(duration_seconds % 60)
        return f"{minutes}m {seconds}s"

    @staticmethod
    def _format_speed(speed_bps: float) -> str:
        if speed_bps < 1024:
            return f"{speed_bps:.2f} B/s"
        if speed_bps < 1024**2:
            return f"{(speed_bps / 1024):.2f} KB/s"
        return f"{(speed_bps / 1024**2):.2f} MB/s"

    def set_updates_checking_progress(self, current: int, total: int):
        if hasattr(self, "updates_title") and self.updates_title:
            if current >= 0 and total > 0:
                self.updates_title.setText(f"PENDING UPDATES (CHECKING {current}/{total})")
            else:
                self.updates_title.setText("PENDING UPDATES")

    def update_style(self):
        accent = self.main_window.accent_color or "#C06C84"
        accent_style = f"color: {accent};"

        hdr_sz = self.main_window.settings.value("font-size-headers", 11, type=int) if hasattr(self.main_window, "settings") and self.main_window.settings else 11
        title_style = f"font-weight: bold; font-size: {hdr_sz}pt; {accent_style} border: none; background: transparent;"
        if hasattr(self, "updates_title") and self.updates_title:
            self.updates_title.setStyleSheet(title_style)
        if hasattr(self, "history_title") and self.history_title:
            self.history_title.setStyleSheet(title_style)
        if hasattr(self, "active_title") and self.active_title:
            self.active_title.setStyleSheet(title_style)

    def set_stage_status(self, stage: str, status: str, count: Optional[int] = None):
        if not hasattr(self, "_stage_statuses"):
            self._stage_statuses = {}
        self._stage_statuses[stage] = (status, count)

        # Update subtitle text on active game card
        if hasattr(self, "active_game_card") and self.active_game_card:
            if stage == "download":
                if status == "in_progress":
                    self.active_game_card.set_sub_status("Downloading game files...")
                elif status == "completed":
                    self.active_game_card.set_sub_status("Download complete · Post-processing...")
            elif stage == "achievements" and status == "in_progress":
                self.active_game_card.set_sub_status("Generating achievements...")
            elif stage == "steamless" and status == "in_progress":
                self.active_game_card.set_sub_status("Applying game fixes...")

    def reset_stages(self):
        if hasattr(self, "active_game_card") and self.active_game_card:
            self.active_game_card.set_sub_status("Preparing download...")

    def show_idle(self):
        self.layout.setCurrentIndex(0)
        self.update_stats()
        # Re-position FABs now that idle view geometry is restored
        self.main_window.position_update_all_btn()
        if hasattr(self.main_window, "_update_tool_update_visibility"):
            self.main_window._update_tool_update_visibility()

    def show_active_job(self, game_name: str = "Installing Game...", appid: str = ""):
        if not appid and hasattr(self.main_window, "task_manager") and self.main_window.task_manager:
            gd = getattr(self.main_window.task_manager, "game_data", {}) or {}
            meta = getattr(self.main_window.task_manager, "current_job_metadata", {}) or {}
            appid = str(gd.get("appid") or meta.get("appid") or "")

        accent = getattr(self.main_window, "accent_color", "#C06C84") or "#C06C84"
        if hasattr(self, "active_game_card") and self.active_game_card:
            self.active_game_card.set_game(appid, game_name, accent)

            # Resolve installed and target build IDs
            installed_bid = ""
            target_bid = ""

            tm = getattr(self.main_window, "task_manager", None)
            gd = getattr(tm, "game_data", {}) or {} if tm else {}
            meta = getattr(tm, "current_job_metadata", {}) or {} if tm else {}

            target_candidates = [
                meta.get("pinned_build_id"),
                meta.get("target_buildid"),
                meta.get("buildid"),
                gd.get("target_buildid"),
                gd.get("branch_buildid"),
                gd.get("buildid"),
            ]
            for cand in target_candidates:
                if cand and str(cand).isdigit() and str(cand) != "0":
                    target_bid = str(cand).strip()
                    break

            installed_candidates = [
                meta.get("installed_buildid"),
                meta.get("current_buildid"),
                gd.get("installed_buildid"),
            ]
            for cand in installed_candidates:
                if cand and str(cand).isdigit() and str(cand) != "0":
                    installed_bid = str(cand).strip()
                    break

            if not installed_bid and appid and appid not in ("0", "unknown", "N/A", "Workshop"):
                settings = getattr(self.main_window, "settings", None)
                if settings:
                    from utils.build_identity import read_installed_build

                    branch = meta.get("branch") or gd.get("branch") or "public"
                    saved = read_installed_build(appid, branch=branch, settings=settings)
                    if saved:
                        installed_bid = saved

                if not installed_bid:
                    gm = getattr(self.main_window, "game_manager", None)
                    if gm and hasattr(gm, "games") and isinstance(gm.games, dict):
                        g_info = gm.games.get(str(appid))
                        if g_info and isinstance(g_info, dict):
                            g_bid = g_info.get("buildid")
                            if g_bid and str(g_bid).isdigit() and str(g_bid) != "0":
                                installed_bid = str(g_bid).strip()

                if not installed_bid:
                    try:
                        from core.steam_helpers import get_steam_libraries
                        for lib in get_steam_libraries():
                            acf_p = os.path.join(lib, "steamapps", f"appmanifest_{appid}.acf")
                            if os.path.exists(acf_p):
                                with open(acf_p, "r", encoding="utf-8", errors="ignore") as f:
                                    m = re.search(r'"buildid"\s+"([^"]+)"', f.read())
                                    if m and m.group(1).isdigit() and m.group(1) != "0":
                                        installed_bid = m.group(1).strip()
                                        break
                    except Exception:
                        pass

            self.active_game_card.set_version_info(installed_bid, target_bid, appid)

        self.layout.setCurrentIndex(1)
        # Hide FABs while active — they live inside panel_mid (idle-only view)
        if hasattr(self, "update_all_btn") and self.update_all_btn:
            self.update_all_btn.hide()
        if hasattr(self, "refresh_updates_btn") and self.refresh_updates_btn:
            self.refresh_updates_btn.hide()
        if hasattr(self.main_window, "_update_tool_update_visibility"):
            self.main_window._update_tool_update_visibility()
