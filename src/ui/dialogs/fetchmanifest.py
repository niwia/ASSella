import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QSize, Qt, QTimer, QRectF
from PyQt6.QtGui import QColor, QIcon, QPixmap, QPainter, QBrush, QLinearGradient, QPen, QMovie
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
    QTabWidget,
    QTextEdit,
    QSpinBox,
    QGroupBox,
    QCheckBox,
    QPushButton,
    QFrame,
    QSizePolicy,
    QAbstractItemView,
)
from ui.dialogs.themed_file_dialog import ThemedFileDialog
from ui.dialogs.themed_message_box import ThemedMessageBox


from core import morrenus_api
from utils.depot_selection_store import (
    load_depot_selection,
    save_depot_selection,
)
from utils.image_fetcher import ImageFetcher
from utils.main_thread import post_to_main_thread
from utils.task_runner import TaskRunner
from utils.helpers import get_base_path
from utils.paths import get_jumpscare_gif
from core import steam_helpers
from ui.dialogs.steamlibrary import SteamLibraryDialog

from ui.material_progress import MaterialSpinner

SEARCH_PLACEHOLDERS = (
    "Search: Cyberpunk 2077...",
    "Search: 1091500...",
    "Search: Elden Ring...",
    "Search: 1245620...",
    "Search: Baldur's Gate 3...",
    "Search: 1086940...",
    "Search: RimWorld...",
    "Search: 294100...",
    "Search: Black Myth: Wukong...",
    "Search: 2358720...",
    "Search: Vampire Survivors...",
    "Search: 1794680...",
    "Search: Hollow Knight...",
    "Search: 367520...",
    "Search: Hades II...",
    "Search: 1145350...",
    "Search: Palworld...",
    "Search: 1623730...",
    "Search by game name or AppID...",
)

from ui.dialogs.single_depot_timer_dialog import SingleDepotTimerDialog
from ui.widgets.search_item_widget import SearchItemWidget, SearchTileWidget, SearchCompactWidget
from utils.paths import Paths
from utils.search_ranking import (
    normalize_for_match,
    extract_game_name,
    extract_app_id,
    manifest_size,
    is_blacklisted,
    is_blacklisted_result,
    is_likely_media_variant,
    relevance_score,
    relevance_sort_key,
    dedupe_results_by_name,
    filter_and_rank_results,
    build_search_item_meta,
    _BLACKLIST_NAME_RE,
    _BLACKLIST_META_TOKENS,
    _RESULT_NAME_KEYS,
    _RESULT_ID_KEYS,
    _RESULT_FLAG_KEYS,
    _RESULT_META_KEYS,
    _RESULT_META_LIST_KEYS,
)
from utils.workshop_helpers import extract_workshop_id, parse_workshop_ids
from core.manifest_fetcher import verify_or_download_manifest

logger = logging.getLogger(__name__)

# Constants
_API_STATS_CACHE_DURATION = 300  # seconds (5 minutes)

# Global Cache State
_api_stats_cache = {"data": None, "timestamp": 0.0}


def _supported_platforms_from_meta(value):
    """Canonical platform names from search-item meta (Steam dict/list/str), or None."""
    if not value:
        return None
    from utils.depot_platforms import normalize_platform

    if isinstance(value, dict):
        tokens = [k for k, v in value.items() if v]
    elif isinstance(value, (list, tuple, set)):
        tokens = list(value)
    else:
        tokens = re.split(r"[^A-Za-z0-9_+-]+", str(value))
    out = []
    for tok in tokens:
        plat = normalize_platform(tok)
        if plat and plat not in out:
            out.append(plat)
    return out or None



def _get_cached_stats():
    """Returns cached stats if still valid, otherwise None."""
    if _api_stats_cache["data"] is not None:
        if time.time() - _api_stats_cache["timestamp"] < _API_STATS_CACHE_DURATION:
            return _api_stats_cache["data"]
    return None


def _cache_stats(data):
    """Store stats in cache."""
    _api_stats_cache["data"] = data
    _api_stats_cache["timestamp"] = time.time()


class FetchManifestDialog(QDialog):
    """
    A dialog for searching and downloading manifests from the Morrenus API.
    """

    def __init__(self, parent=None, select_tab: int = 0, initial_query: str = ""):
        super().__init__(parent)
        self.parent_window = parent

        self.settings = getattr(parent, "settings", None)
        if not self.settings:
            from utils.settings import get_settings
            self.settings = get_settings()

        from core.manifest_provider import get_active_provider_label
        self._provider_full = get_active_provider_label(full=True)
        self._provider_short = get_active_provider_label(full=False)

        self.setWindowTitle(f"Fetch Manifest from {self._provider_full}")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setMinimumWidth(600)
        self.setMinimumHeight(500)

        self.accent_color = "#a1c9fd"
        self.background_color = "#111318"
        if self.settings:
            self.accent_color = self.settings.value("accent_color", "#a1c9fd")
            self.background_color = self.settings.value("background_color", "#111318")

        self._closing = False
        self.task_runner = TaskRunner()
        self.search_task_runner = TaskRunner()
        self.status_task_runner = TaskRunner()
        self._active_image_fetchers = {}
        self._pending_image_timers = []
        self._search_generation = 0
        self._cached_app_ids = self._scan_cached_app_ids()

        self._origins_movie = None
        if self.settings and self.settings.value("remember_origins", False, type=bool):
            gif_path = get_jumpscare_gif("lain3.gif")
            if gif_path and os.path.exists(gif_path):
                self._origins_movie = QMovie(gif_path)
                self._origins_movie.frameChanged.connect(self.update)
                self._origins_movie.start()

        self._view_mode = "detailed"
        if self.settings:
            self._view_mode = self.settings.value("fetch_manifest_view_mode", "detailed", type=str)
        self._last_results: List[Dict] = []
        self._last_raw_total: int = 0

        self._init_ui()
        self._apply_view_mode_to_results()
        self._update_view_mode_button()
        from core.ratings import subscribe_ratings
        subscribe_ratings(self._on_rating_updated)
        logger.debug("FetchManifestDialog initialized.")

        self._request_api_status_update()

        if hasattr(self, "tab_widget") and self.tab_widget:
            self.tab_widget.setCurrentIndex(select_tab)

        if initial_query and hasattr(self, "search_input") and self.search_input:
            self.search_input.setText(str(initial_query))
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(200, self.on_search)

        if self.parent():
            from ui.dialogs.dialog_raiser import DialogRaiser
            DialogRaiser(self.parent(), self)

    def _scan_cached_app_ids(self) -> set:
        """Scan disk for cached manifest zips and lua files."""
        cached = set()
        try:
            from utils.helpers import get_base_path
            base = Path(get_base_path())
            hubcap_dir = base / "hubcap_manifests"
            if hubcap_dir.exists():
                for fname in os.listdir(hubcap_dir):
                    m = re.match(r"^accela_fetch_(\d+)", fname)
                    if m:
                        cached.add(m.group(1))
            lua_dir = base / "cached_luas"
            if lua_dir.exists():
                for fname in os.listdir(lua_dir):
                    m = re.match(r"^(\d+)\.lua$", fname)
                    if m:
                        cached.add(m.group(1))
        except Exception as e:
            logger.debug(f"[FetchManifest] Error scanning cached appids: {e}")
        return cached

    def _is_app_cached(self, app_id: str) -> bool:
        if not app_id:
            return False
        aid = str(app_id).strip()
        if not aid.isdigit():
            return False
        if hasattr(self, "_cached_app_ids") and aid in self._cached_app_ids:
            return True
        try:
            from utils.helpers import get_base_path
            base = Path(get_base_path())
            if any((base / "hubcap_manifests").glob(f"accela_fetch_{aid}*.zip")):
                if hasattr(self, "_cached_app_ids"):
                    self._cached_app_ids.add(aid)
                return True
            if (base / "cached_luas" / f"{aid}.lua").exists():
                if hasattr(self, "_cached_app_ids"):
                    self._cached_app_ids.add(aid)
                return True
        except Exception:
            pass
        return False

    def _init_ui(self):
        window_layout = QVBoxLayout(self)
        window_layout.setContentsMargins(0, 0, 0, 0)
        window_layout.setSpacing(0)

        from ui.dialog_titlebar import DialogTitleBar
        prov_title = getattr(self, "_provider_full", "Manifest Provider")
        self.title_bar = DialogTitleBar(self, title=f"Fetch Manifest from {prov_title}", can_minimize=True, can_maximize=True)
        window_layout.addWidget(self.title_bar)

        content_widget = QWidget()
        layout = QVBoxLayout(content_widget)
        layout.setContentsMargins(12, 10, 12, 12)
        window_layout.addWidget(content_widget, 1)

        applist_2_0_enabled = True

        if applist_2_0_enabled:
            self.setStyleSheet(
                f"""
                QDialog {{
                    background-color: {self.background_color};
                    color: #FFFFFF;
                    border: 1px solid rgba(255, 255, 255, 0.15);
                }}
                QLabel {{
                    color: rgba(255, 255, 255, 0.85);
                }}
                QLineEdit {{
                    background-color: rgba(255, 255, 255, 0.05);
                    color: #FFFFFF;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 18px;
                    padding: 0px 16px;
                    height: 36px;
                    font-size: 12px;
                }}
                QLineEdit:focus {{
                    border: 2px solid {self.accent_color};
                    background-color: rgba(255, 255, 255, 0.08);
                    padding: 0px 15px;
                }}
                QListWidget {{
                    background: transparent;
                    border: none;
                    padding: 10px 0px;
                }}
                QListWidget::item {{
                    background-color: rgba(255, 255, 255, 0.03);
                    border: 1px solid transparent;
                    border-radius: 10px;
                    margin: 2px 16px;
                    color: #FFFFFF;
                    padding: 8px;
                }}
                QListWidget::item:hover {{
                    background-color: rgba(255, 255, 255, 0.08);
                    border: 1px solid rgba(255, 255, 255, 0.14);
                }}
                QListWidget::item:selected {{
                    background-color: rgba(255, 255, 255, 0.14);
                    border: 1px solid {self.accent_color};
                    color: #FFFFFF;
                }}
                QTabWidget::pane {{
                    border: none;
                    background-color: transparent;
                }}
                QTabBar::tab {{
                    background-color: rgba(255, 255, 255, 0.04);
                    color: rgba(255, 255, 255, 0.6);
                    padding: 8px 18px;
                    margin-right: 4px;
                    border-top-left-radius: 6px;
                    border-top-right-radius: 6px;
                    font-weight: bold;
                }}
                QTabBar::tab:selected {{
                    color: {self.accent_color};
                    background-color: rgba(255, 255, 255, 0.09);
                    border-bottom: 2px solid {self.accent_color};
                }}
                QTabBar::tab:hover {{
                    background-color: rgba(255, 255, 255, 0.07);
                }}
                QGroupBox {{
                    color: {self.accent_color};
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    margin-top: 10px;
                    padding-top: 15px;
                    border-radius: 6px;
                    font-weight: bold;
                }}
                QGroupBox::title {{
                    subcontrol-origin: margin;
                    left: 10px;
                    padding: 0 4px;
                }}
                QTextEdit {{
                    background-color: rgba(255, 255, 255, 0.04);
                    color: #FFFFFF;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 8px;
                    padding: 6px;
                }}
                QSpinBox {{
                    background-color: rgba(255, 255, 255, 0.04);
                    color: #FFFFFF;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    padding: 4px;
                    border-radius: 6px;
                }}
                QPushButton#workshopDlBtn {{
                    background-color: {self.accent_color};
                    color: #000000;
                    border: none;
                    font-weight: bold;
                    border-radius: 6px;
                    padding: 8px 16px;
                }}
                QPushButton#workshopDlBtn:hover {{
                    background-color: #FFFFFF;
                }}
                QPushButton#workshopDlBtn:disabled {{
                    background-color: rgba(255, 255, 255, 0.1);
                    color: rgba(255, 255, 255, 0.3);
                }}
                QPushButton#workshopSaveBtn {{
                    background-color: rgba(255, 255, 255, 0.05);
                    color: #FFFFFF;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 6px;
                    padding: 8px 16px;
                }}
                QPushButton#workshopSaveBtn:hover {{
                    background-color: rgba(255, 255, 255, 0.1);
                }}
                """
            )

        # Create Tab Widget
        self.tab_widget = QTabWidget()
        layout.addWidget(self.tab_widget)

        # --- Tab 1: Game Manifests ---
        self.games_tab = QWidget()
        games_layout = QVBoxLayout(self.games_tab)
        games_layout.setContentsMargins(10, 8, 10, 0)
        games_layout.setSpacing(4)

        # 1. Sleek Pill Search Input
        self._placeholder_idx = 0
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(SEARCH_PLACEHOLDERS[0])
        self.search_input.returnPressed.connect(self.on_search)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.setFixedHeight(42)
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: rgba(255, 255, 255, 0.05);
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 21px;
                padding: 0px 48px 0px 20px;
                font-size: 13px;
            }}
            QLineEdit:focus {{
                border: 1.5px solid {self.accent_color};
                background-color: rgba(255, 255, 255, 0.08);
                padding: 0px 47px 0px 19px;
            }}
        """)

        # Layout switcher button placed inside the search bar on the right
        search_inner_layout = QHBoxLayout(self.search_input)
        search_inner_layout.setContentsMargins(0, 0, 10, 0)
        search_inner_layout.addStretch()

        self.view_mode_btn = QPushButton(self.search_input)
        self.view_mode_btn.setFixedSize(28, 28)
        self.view_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.view_mode_btn.clicked.connect(self._cycle_view_mode)
        self.view_mode_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 14px;
                padding: 4px;
            }}
            QPushButton:hover {{
                background-color: rgba(255, 255, 255, 0.12);
            }}
            """
        )
        search_inner_layout.addWidget(self.view_mode_btn)
        games_layout.addWidget(self.search_input)

        # 3. Clean Sub-Status Row (online on left, status_label in center or right if no stats, user and quota on right)
        status_sub_widget = QWidget()
        status_sub_widget.setStyleSheet("background: transparent; border: none;")
        status_sub_layout = QHBoxLayout(status_sub_widget)
        status_sub_layout.setContentsMargins(14, 2, 14, 6)
        status_sub_layout.setSpacing(6)
        self._status_sub_layout = status_sub_layout

        self.api_status_dot = QLabel()
        self.api_status_dot.setVisible(False)

        self.top_spinner = MaterialSpinner(parent=status_sub_widget, size=12, color=self.accent_color, thickness=2)
        self.top_spinner.setVisible(True)

        self.api_status_text = QLabel("checking...")
        self.api_status_text.setStyleSheet("color: rgba(255, 255, 255, 0.5); font-size: 11px;")

        status_sub_layout.addWidget(self.top_spinner)
        status_sub_layout.addWidget(self.api_status_text)

        status_sub_layout.addStretch(1)

        # Center (or right when active provider has no account stats): Live status indicator
        self.footer_spinner = MaterialSpinner(parent=status_sub_widget, size=12, color=self.accent_color, thickness=2)
        self.footer_spinner.setVisible(False)
        status_sub_layout.addWidget(self.footer_spinner)

        self.status_label = QLabel("Search for a game to begin")
        self.status_label.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 11px;")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        status_sub_layout.addWidget(self.status_label)

        self._status_right_stretch_idx = status_sub_layout.count()
        status_sub_layout.addStretch(1)

        self._stats_container = QWidget(status_sub_widget)
        stats_layout = QHBoxLayout(self._stats_container)
        stats_layout.setContentsMargins(0, 0, 0, 0)
        stats_layout.setSpacing(4)

        self.username_label = QLabel("--:")
        self.username_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.username_label.setStyleSheet("color: #8ab4f8; font-size: 11px;")
        stats_layout.addWidget(self.username_label)

        self.usage_label = QLabel("--/--")
        self.usage_label.setStyleSheet("color: #8ab4f8; font-size: 11px;")
        stats_layout.addWidget(self.usage_label)

        status_sub_layout.addWidget(self._stats_container)

        from core.manifest_provider import Capability, active_provider_supports

        self._sync_status_bar_layout(active_provider_supports(Capability.ACCOUNT_STATS))

        games_layout.addWidget(status_sub_widget)

        # Debounce timer for live search suggestions (400ms, min 3 chars)
        self._live_search_timer = QTimer(self)
        self._live_search_timer.setSingleShot(True)
        self._live_search_timer.timeout.connect(self._fire_live_search)

        # Dynamic lightweight placeholder rotation timer
        self._placeholder_timer = QTimer(self)
        self._placeholder_timer.timeout.connect(self._rotate_placeholder)
        self._placeholder_timer.start(3500)

        self.results_list = QListWidget()
        self.results_list.setIconSize(QSize(230, 108))
        self.results_list.setSpacing(5)
        self.results_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results_list.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results_list.verticalScrollBar().setSingleStep(25)
        self.results_list.itemDoubleClicked.connect(self.on_item_double_clicked)
        self.results_list.itemClicked.connect(self._on_item_clicked)
        self.results_list.currentItemChanged.connect(lambda cur, _prev: self._on_item_clicked(cur) if cur else None)
        games_layout.addWidget(self.results_list)

        self.tab_widget.addTab(self.games_tab, "Game Manifests")

        # --- Tab 2: Workshop Downloader ---
        self.workshop_tab = QWidget()
        workshop_layout = QVBoxLayout(self.workshop_tab)
        workshop_layout.setContentsMargins(14, 12, 14, 12)
        workshop_layout.setSpacing(10)

        # Material Header Banner Card
        ws_card = QFrame()
        ws_card.setObjectName("WorkshopCard")
        ws_card.setStyleSheet("""
            QFrame#WorkshopCard {
                background: rgba(255, 255, 255, 0.03);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 10px;
            }
            QFrame#WorkshopCard QLabel {
                border: none !important;
                background: transparent !important;
                padding: 0px !important;
            }
        """)
        ws_card_lay = QVBoxLayout(ws_card)
        ws_card_lay.setContentsMargins(14, 14, 14, 14)
        ws_card_lay.setSpacing(8)

        ws_title = QLabel("Workshop Batch Downloader")
        ws_title.setStyleSheet(f"font-size: 11pt; font-weight: bold; color: {self.accent_color}; border: none; background: transparent;")
        ws_sub = QLabel("Paste Workshop item URLs or IDs below (one per line, or comma-separated):")
        ws_sub.setStyleSheet("color: rgba(255, 255, 255, 0.7); font-size: 8.5pt; border: none; background: transparent;")

        ws_card_lay.addWidget(ws_title)
        ws_card_lay.addWidget(ws_sub)

        self.ids_input = QTextEdit()
        self.ids_input.setFixedHeight(120)
        self.ids_input.setPlaceholderText("e.g. https://steamcommunity.com/sharedfiles/filedetails/?id=3772598164\nor 3772598164, 12345678")
        self.ids_input.setStyleSheet(f"""
            QTextEdit {{
                background: rgba(0, 0, 0, 0.25);
                border: 1px solid rgba(255, 255, 255, 0.18);
                border-radius: 8px;
                color: #FFFFFF;
                font-size: 9.5pt;
                padding: 8px;
            }}
            QTextEdit:focus {{
                border: 2px solid {self.accent_color};
            }}
        """)
        ws_card_lay.addWidget(self.ids_input)

        # Action Buttons
        btns_layout = QHBoxLayout()
        btns_layout.setContentsMargins(0, 4, 0, 0)
        btns_layout.setSpacing(10)

        from utils.color_utils import get_best_foreground_color
        text_color = get_best_foreground_color(self.accent_color)

        self.dl_btn = QPushButton("Download (Add to Queue)")
        self.dl_btn.setIcon(QIcon(str(Paths.icon("file_download.svg"))))
        self.dl_btn.setIconSize(QSize(16, 16))
        self.dl_btn.setFixedHeight(36)
        self.dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dl_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {self.accent_color};
                color: {text_color};
                border: none;
                font-weight: bold;
                font-size: 9.5pt;
                border-radius: 8px;
                padding: 0 18px;
            }}
            QPushButton:hover {{
                opacity: 0.9;
            }}
            QPushButton:disabled {{
                background-color: rgba(255, 255, 255, 0.06) !important;
                border: 1px solid rgba(255, 255, 255, 0.12) !important;
                color: rgba(255, 255, 255, 0.38) !important;
            }}
        """)
        self.dl_btn.setAutoDefault(False)
        self.dl_btn.setDefault(False)
        self.dl_btn.clicked.connect(self._download_workshop)
        
        self.workshop_status_label = QLabel()
        self.workshop_status_label.setStyleSheet(f"color: {self.accent_color}; font-weight: bold; font-size: 8.5pt;")

        btns_layout.addWidget(self.dl_btn)
        btns_layout.addWidget(self.workshop_status_label)
        btns_layout.addStretch()
        ws_card_lay.addLayout(btns_layout)

        workshop_layout.addWidget(ws_card)
        workshop_layout.addStretch()

        ws_enabled = self.settings.value("enable_workshop_downloader", False, type=bool) if self.settings else False
        if ws_enabled:
            self.tab_widget.addTab(self.workshop_tab, "Workshop Downloader")
            self.tab_widget.tabBar().setVisible(True)
        else:
            self.tab_widget.tabBar().setVisible(False)

    def _create_api_status_bar(self, parent_layout):
        """No-op: status is now cleanly rendered inside the games tab below the search pill."""
        pass

    # --------------------------
    # Status / Health Logic
    # --------------------------

    def _set_loading_active(self, active: bool):
        """Toggle loading spinners inside the dialog synchronously."""
        if hasattr(self, "footer_spinner") and self.footer_spinner:
            overlay = getattr(self, "_loading_overlay", None)
            if overlay and overlay.isVisible():
                self.footer_spinner.setVisible(False)
            else:
                self.footer_spinner.setVisible(active)

    # --------------------------
    # Loading Overlay Helpers
    # --------------------------

    def _show_loading_overlay(self, label: str) -> None:
        """Shows floating pixel loader overlay centered over the dialog."""
        self._dismiss_loading_overlay()
        try:
            from ui.widgets.pixel_loader_overlay import PixelLoadingOverlay
            accent = getattr(self, "accent_color", "#a1c9fd")
            self._loading_overlay = PixelLoadingOverlay(
                parent=self,
                label=label,
                accent_color=accent,
            )
            self._loading_overlay.show_centered()
            if hasattr(self, "status_label") and self.status_label:
                self.status_label.setText("")
            if hasattr(self, "footer_spinner") and self.footer_spinner:
                self.footer_spinner.setVisible(False)
            QApplication.processEvents()
        except Exception as e:
            logger.debug(f"[FetchManifest] Could not show loading overlay: {e}")

    def _on_zip_progress_ui(self, done: int, total: int) -> None:
        """Main-thread handler for ProcessZipTask manifest-fetch progress."""
        if getattr(self, "_closing", False) or not self.isVisible():
            return
        overlay = getattr(self, "_loading_overlay", None)
        if overlay is None or not overlay.isVisible():
            # The parse overlay is raised before the thread starts; if it is
            # gone the dialog is being torn down, so do not resurrect it.
            return
        label = f"Fetching manifests ({done}/{total})..."
        overlay.set_label(label)
        QApplication.processEvents()

    def _update_loading_overlay(self, label: str) -> None:
        """Update status text of existing loading overlay, or create if missing."""
        overlay = getattr(self, "_loading_overlay", None)
        if overlay and overlay.isVisible():
            overlay.set_label(label)
            if hasattr(self, "status_label") and self.status_label:
                self.status_label.setText("")
            if hasattr(self, "footer_spinner") and self.footer_spinner:
                self.footer_spinner.setVisible(False)
            QApplication.processEvents()
        else:
            self._show_loading_overlay(label)

    def _dismiss_loading_overlay(self) -> None:
        """Dismiss and clean up the floating loading overlay if active."""
        overlay = getattr(self, "_loading_overlay", None)
        if overlay:
            try:
                overlay.close()
                overlay.deleteLater()
            except (RuntimeError, AttributeError) as exc:
                logger.debug(f"[FetchManifest] Could not dismiss loading overlay: {exc}")
            self._loading_overlay = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        overlay = getattr(self, "_loading_overlay", None)
        if overlay and overlay.isVisible():
            overlay._center_on_parent()

    def _request_api_status_update(self):
        from core.manifest_provider import (
            Capability,
            active_provider_id,
            active_provider_supports,
            get_cached_health,
        )

        cached_health = get_cached_health(active_provider_id())
        has_stats = active_provider_supports(Capability.ACCOUNT_STATS)
        cached_stats = _get_cached_stats() if has_stats else {}

        if cached_health is not None and (not has_stats or (cached_stats and not cached_stats.get("error"))):
            self._apply_api_status({"health": cached_health, "stats": cached_stats})
            return

        self.top_spinner.setVisible(True)
        self.api_status_dot.setVisible(False)
        worker = self.status_task_runner.run(self._fetch_api_status)
        worker.finished.connect(self._apply_api_status)
        worker.error.connect(self._on_api_status_error)

    @staticmethod
    def _fetch_api_status():
        """Worker: Fetch health and user stats."""
        from core.manifest_provider import Capability, active_provider_supports

        health = morrenus_api.check_health()

        if not active_provider_supports(Capability.ACCOUNT_STATS):
            return {"health": health, "stats": {}}

        stats = _get_cached_stats()
        if not stats or stats.get("error"):
            stats = morrenus_api.get_user_stats()
            if "error" not in stats:
                _cache_stats(stats)

        return {"health": health, "stats": stats}

    def _sync_status_bar_layout(self, has_stats: bool) -> None:
        """Show account stats on the right when supported; otherwise align status_label right."""
        self._stats_container.setVisible(has_stats)
        self.username_label.setVisible(has_stats)
        self.usage_label.setVisible(has_stats)
        self._status_sub_layout.setStretch(self._status_right_stretch_idx, 1 if has_stats else 0)
        self.status_label.setAlignment(
            Qt.AlignmentFlag.AlignCenter if has_stats else (Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        )

    def _apply_api_status(self, result):
        """UI: Update status bar."""
        self.top_spinner.setVisible(False)
        self.api_status_dot.setVisible(False)
        health = result.get("health", {})
        is_healthy = health.get("status") == "healthy"

        from core.manifest_provider import get_active_provider_label, active_provider_supports, Capability

        prov_short = get_active_provider_label(full=False)
        has_stats = active_provider_supports(Capability.ACCOUNT_STATS)
        self._sync_status_bar_layout(has_stats)

        if not has_stats:
            if is_healthy:
                self.api_status_text.setText(f"{prov_short}: online")
                self.api_status_text.setStyleSheet("font-weight: 600; color: #81C784; font-size: 11px;")
            else:
                self.api_status_text.setText(f"{prov_short}: offline")
                self.api_status_text.setStyleSheet("font-weight: 600; color: #FF8A80; font-size: 11px;")
            return

        # Update Connection Status (text-only, green for online, red for offline)
        if is_healthy:
            self.api_status_text.setText("online")
            self.api_status_text.setStyleSheet("font-weight: 600; color: #81C784; font-size: 11px;")
        else:
            self.api_status_text.setText("offline")
            self.api_status_text.setStyleSheet("font-weight: 600; color: #FF8A80; font-size: 11px;")

        # Update User Stats
        stats = result.get("stats", {})
        if stats.get("error"):
            self.username_label.setText("Error:")
            self.usage_label.setText("--")
        else:
            uname = stats.get('username', 'Unknown')
            self.username_label.setText(f"{uname}:")
            usage = stats.get("daily_usage", 0)
            limit = stats.get("daily_limit", 0)
            self.usage_label.setText(f"{usage}/{limit}")

    def _on_api_status_error(self, error_info):
        """Handle errors during status check silently."""
        self.top_spinner.setVisible(False)
        self.api_status_dot.setVisible(False)

        from core.manifest_provider import get_active_provider_label, active_provider_supports, Capability
        prov_short = get_active_provider_label(full=False)
        has_stats = active_provider_supports(Capability.ACCOUNT_STATS)
        self._sync_status_bar_layout(has_stats)
        if not has_stats:
            self.api_status_text.setText(f"{prov_short}: offline")
        else:
            self.api_status_text.setText("offline")
        self.api_status_text.setStyleSheet("font-weight: 600; color: #FF8A80; font-size: 11px;")
        logger.error(f"Status check failed: {error_info}")

    # --------------------------
    # Search Logic
    # --------------------------

    def _on_search_text_changed(self, text: str) -> None:
        """Slot called on every keystroke — starts/restarts the 400ms debounce timer."""
        text_clean = text.strip().lower()
        if text_clean in ("wwssafafba", "wwssadadba"):
            if self.settings and not self.settings.value("konami_settings_unlocked", False, type=bool):
                self.settings.setValue("konami_settings_unlocked", True)
                self.settings.sync()
                self.status_label.setText("Cheat Code Activated: Settings tab unlocked!")
                self.status_label.setStyleSheet("color: #81C784; font-weight: bold;")
                logger.info("[FetchManifest] Keyboard cheat code unlocked Settings tab.")

        text = text.strip()
        # Don't fire live suggestions for numeric-only queries (those go via AppID
        # branch-check on Enter/Search press, not live suggestion mode)
        if len(text) < 3 or text.isdigit():
            self._live_search_timer.stop()
            return
        # Restart the debounce window
        self._live_search_timer.start(400)

    def _fire_live_search(self) -> None:
        """Called 400ms after the last keystroke — runs a lightweight suggestion search."""
        query = self.search_input.text().strip()
        if len(query) < 3 or query.isdigit():
            return
        # Don't clobber an in-progress explicit search or download
        if not self.search_input.isEnabled():
            return

        self._search_generation += 1
        gen = self._search_generation

        logger.debug(f"[LiveSearch] Firing suggestion search for '{query}' (gen {gen})")
        self._stop_active_image_fetchers()
        self.status_label.setText(f"Searching for '{query}'…")
        self._set_loading_active(True)
        worker = self.search_task_runner.run(self._search_and_filter_results, query)
        worker.finished.connect(lambda res, g=gen: self.on_search_finished(res, g, is_live=True))
        worker.error.connect(self._on_live_search_error)

    def _on_live_search_error(self, error_info):
        """Silently handles background live-search errors without interrupting typing."""
        self._set_loading_active(False)
        self._toggle_inputs(True)
        self.status_label.setText("Search error. Press Enter to retry.")

    def on_search(self):
        if getattr(self, "_selection_busy", False):
            return
        # Cancel any active background update checks to free up the Steam connection
        if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
            try:
                self.parent_window.game_manager.cancel_update_checks()
            except Exception as e:
                logger.error(f"Error cancelling background update checks: {e}")

        # Stop debounce timer if user pressed Enter
        if hasattr(self, "_live_search_timer"):
            self._live_search_timer.stop()

        query = self.search_input.text().strip()
        if len(query) < 2:
            self.status_label.setText("Enter at least 2 characters")
            self._set_loading_active(False)
            return

        self._set_loading_active(True)

        # Direct AppID bypass: check library status or fetch branches, fallback to text search
        if query.isdigit():
            in_library = False
            if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
                if self.parent_window.game_manager.get_game(query) is not None:
                    in_library = True

            if in_library:
                self.accept()
                from ui.dialogs.gamelibrary import GameLibraryDialog
                dialog = GameLibraryDialog(self.parent_window, show_details_for_appid=query)
                dialog.exec()
                dialog.deleteLater()
                return

            logger.info(f"Numeric AppID query '{query}' — handling game selection...")
            self._handle_game_selection(query, f"App {query}")
            return

        self._search_generation += 1
        gen = self._search_generation

        # Reset UI
        self.results_list.clear()
        self._stop_active_image_fetchers()
        self._toggle_inputs(False)
        self.status_label.setText("Searching...")

        # Run search + filtering in a dedicated search worker thread.
        worker = self.search_task_runner.run(self._search_and_filter_results, query)
        worker.finished.connect(lambda res, g=gen: self.on_search_finished(res, g))
        worker.error.connect(self.on_task_error)

    def _on_direct_manifest_finished(self, result, query: str):
        filepath, error_msg = result
        if filepath and not error_msg:
            self.on_download_finished(result)
        else:
            logger.info(f"Direct AppID lookup for '{query}' failed — falling back to standard text search.")
            self._search_generation += 1
            gen = self._search_generation
            self.results_list.clear()
            self._stop_active_image_fetchers()
            self.status_label.setText(f"Searching for '{query}'...")
            worker = self.search_task_runner.run(self._search_and_filter_results, query)
            worker.finished.connect(lambda res, g=gen: self.on_search_finished(res, g))
            worker.error.connect(self.on_task_error)

    def _on_direct_manifest_error(self, error_info, query: str):
        logger.info(f"Direct AppID lookup for '{query}' errored — falling back to standard text search.")
        self._search_generation += 1
        gen = self._search_generation
        self.results_list.clear()
        self._stop_active_image_fetchers()
        self.status_label.setText(f"Searching for '{query}'...")
        worker = self.search_task_runner.run(self._search_and_filter_results, query)
        worker.finished.connect(lambda res, g=gen: self.on_search_finished(res, g))
        worker.error.connect(self.on_task_error)

    def _search_and_filter_results(self, query: str) -> Dict[str, Any]:
        """Worker: search Morrenus and apply fast local relevance filtering."""
        results = morrenus_api.search_games(query)
        if isinstance(results, dict) and "error" in results:
            return results

        game_results = results.get("results", []) if isinstance(results, dict) else []
        from utils.settings import get_settings
        filter_blacklist = get_settings().value("filter_search_blacklist", False, type=bool)
        return filter_and_rank_results(game_results, query, filter_blacklist=filter_blacklist)

    # Static / Class method aliases for backward-compatibility
    _normalize_for_match = staticmethod(normalize_for_match)
    _relevance_score = staticmethod(relevance_score)
    _relevance_sort_key = staticmethod(relevance_sort_key)
    _dedupe_results_by_name = staticmethod(dedupe_results_by_name)
    _manifest_size = staticmethod(manifest_size)
    _is_likely_media_variant = staticmethod(is_likely_media_variant)

    # ─────────────────────────────────────────────────────────────────────────
    # Layout Switcher (Detailed Cards / 3x3 Grid Tiles / Compact Text List)
    # ─────────────────────────────────────────────────────────────────────────

    _FALLBACK_VIEW_ICONS = {
        "detailed": (
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            '<rect x="3" y="4" width="18" height="6" rx="2"/>'
            '<rect x="3" y="14" width="18" height="6" rx="2"/>'
            '<line x1="8" y1="4" x2="8" y2="10"/>'
            '<line x1="8" y1="14" x2="8" y2="20"/>'
            '</svg>'
        ),
        "tiles": (
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            '<rect x="3" y="3" width="7" height="7" rx="1.5"/>'
            '<rect x="14" y="3" width="7" height="7" rx="1.5"/>'
            '<rect x="3" y="14" width="7" height="7" rx="1.5"/>'
            '<rect x="14" y="14" width="7" height="7" rx="1.5"/>'
            '</svg>'
        ),
        "text": (
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
            '<line x1="4" y1="6" x2="20" y2="6"/>'
            '<line x1="4" y1="12" x2="20" y2="12"/>'
            '<line x1="4" y1="18" x2="20" y2="18"/>'
            '</svg>'
        ),
    }

    def _load_view_mode_svg(self, mode: str) -> str:
        file_map = {
            "detailed": ("icons/layout_detailed.svg", "001-Artboard-4.svg"),
            "tiles": ("icons/layout_tiles.svg", "001-Artboard-3.svg"),
            "text": ("icons/layout_text.svg", "001-Artboard-5.svg"),
        }
        rel_icon, fallback_name = file_map.get(mode, file_map["detailed"])

        target_path = Paths.resource(rel_icon)
        if not target_path or not target_path.exists():
            fb = Path.home() / ".local" / "share" / "ACCELA" / "Logo" / fallback_name
            if fb.exists():
                target_path = fb

        if target_path and target_path.exists():
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    content = f.read()
                # Apply tight viewBox if reading original artboards
                if mode == "tiles" and "259.583 259.583" in content:
                    content = content.replace("0 0 259.583 259.583", "82 73 106 106")
                elif mode == "detailed" and "288 253.226" in content:
                    content = content.replace("0 0 288 253.226", "94 73 106 106")
                elif mode == "text" and "290 259.445" in content:
                    content = content.replace("0 0 290 259.445", "92 90 106 106")
                return content
            except Exception as e:
                logger.warning(f"Failed to read view mode SVG {target_path}: {e}")

        return self._FALLBACK_VIEW_ICONS.get(mode, "")

    def _make_svg_icon(self, svg_str: str, color: str = None, size: int = 16) -> QIcon:
        try:
            from PyQt6.QtSvg import QSvgRenderer
            from PyQt6.QtGui import QIcon, QPainter, QPixmap
            import re
            c = color or getattr(self, "accent_color", "#a1c9fd")
            recolored = svg_str.replace("currentColor", c)
            recolored = re.sub(r"\.cls-1\s*\{[^}]*fill:[^};]+", f".cls-1{{fill:{c}", recolored)
            renderer = QSvgRenderer(recolored.encode("utf-8"))
            if not renderer.isValid():
                return QIcon()
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.GlobalColor.transparent)
            p = QPainter(pixmap)
            renderer.render(p)
            p.end()
            return QIcon(pixmap)
        except Exception as e:
            logger.warning(f"Failed to generate SVG icon: {e}")
            return QIcon()

    def _update_view_mode_button(self) -> None:
        if not hasattr(self, "view_mode_btn") or not self.view_mode_btn:
            return
        if hasattr(self, "settings") and self.settings:
            self.accent_color = self.settings.value("accent_color", getattr(self, "accent_color", "#a1c9fd"))
        mode = getattr(self, "_view_mode", "detailed")
        labels = {
            "detailed": "Layout: Detailed Cards (Click to switch to 3x3 Grid Tiles)",
            "tiles": "Layout: 3x3 Grid Tiles (Click to switch to Text List)",
            "text": "Layout: Compact Text List (Click to switch to Detailed Cards)",
        }
        svg_code = self._load_view_mode_svg(mode)
        self.view_mode_btn.setIcon(self._make_svg_icon(svg_code, size=16))
        self.view_mode_btn.setIconSize(QSize(16, 16))
        self.view_mode_btn.setToolTip(labels.get(mode, "Toggle layout"))

    def _cycle_view_mode(self) -> None:
        modes = ["detailed", "tiles", "text"]
        current = getattr(self, "_view_mode", "detailed")
        next_idx = (modes.index(current) + 1) % len(modes) if current in modes else 0
        self.set_view_mode(modes[next_idx])

    def set_view_mode(self, mode: str) -> None:
        if mode not in ("detailed", "tiles", "text"):
            mode = "detailed"
        self._view_mode = mode
        if hasattr(self, "settings") and self.settings:
            self.settings.setValue("fetch_manifest_view_mode", mode)
        self._update_view_mode_button()
        self._apply_view_mode_to_results()

    def _apply_view_mode_to_results(self) -> None:
        if not hasattr(self, "results_list") or not self.results_list:
            return
        self.results_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results_list.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results_list.verticalScrollBar().setSingleStep(25)

        mode = getattr(self, "_view_mode", "detailed")
        if mode == "tiles":
            self.results_list.setViewMode(QListWidget.ViewMode.IconMode)
            self.results_list.setResizeMode(QListWidget.ResizeMode.Adjust)
            self.results_list.setMovement(QListWidget.Movement.Static)
            self.results_list.setFlow(QListWidget.Flow.LeftToRight)
            self.results_list.setWrapping(True)
            self.results_list.setSpacing(10)
            self.results_list.setUniformItemSizes(True)
        else:
            self.results_list.setViewMode(QListWidget.ViewMode.ListMode)
            self.results_list.setResizeMode(QListWidget.ResizeMode.Fixed)
            self.results_list.setMovement(QListWidget.Movement.Static)
            self.results_list.setFlow(QListWidget.Flow.TopToBottom)
            self.results_list.setWrapping(False)
            self.results_list.setSpacing(4 if mode == "text" else 5)
            self.results_list.setUniformItemSizes(False)

        if hasattr(self, "_last_results") and self._last_results:
            self._repopulate_current_results()

    def _repopulate_current_results(self) -> None:
        if not hasattr(self, "_last_results") or not self._last_results:
            return
        self.results_list.clear()
        self._stop_active_image_fetchers()
        for idx, game in enumerate(self._last_results):
            self._add_game_to_list(game, gen=self._search_generation, delay_fetch=(idx >= 4), fetch_index=idx)

    def on_search_finished(self, results, gen: int = 0, is_live: bool = False):
        # Ignore stale search results from previous queries
        if gen and gen != self._search_generation:
            logger.debug(f"Ignoring stale search results (gen {gen} != current {self._search_generation})")
            return

        self._toggle_inputs(True)
        self._set_loading_active(False)

        if "error" in results:
            if is_live:
                self.status_label.setText("No results found")
                return
            self._handle_error(results["error"])
            return

        self.results_list.clear()
        self._stop_active_image_fetchers()

        filtered_results = results.get("results", [])
        raw_total = int(results.get("raw_total", len(filtered_results)))

        self._last_results = list(filtered_results)
        self._last_raw_total = raw_total

        if not filtered_results:
            self.status_label.setText("No results found")
            return

        for idx, game in enumerate(filtered_results):
            self._add_game_to_list(game, gen=gen, delay_fetch=(idx >= 4), fetch_index=idx)

        hidden_count = max(0, raw_total - len(filtered_results))
        status_msg = f"Found {len(filtered_results)} games"
        if hidden_count > 0:
            status_msg += f" ({hidden_count} hidden)"
        self.status_label.setText(status_msg + ". Double-click to download")

    _is_blacklisted = staticmethod(is_blacklisted)
    _extract_game_name = staticmethod(extract_game_name)
    _extract_app_id = staticmethod(extract_app_id)
    _is_blacklisted_result = staticmethod(is_blacklisted_result)

    def _add_game_to_list(self, game: Dict, gen: int = 0, delay_fetch: bool = False, fetch_index: int = 0):
        # Support both legacy and newer API response keys.
        app_id = self._extract_app_id(game)
        if not app_id:
            logger.debug(f"Skipping search result without AppID: {game}")
            return

        name = self._extract_game_name(game) or "Unknown"

        in_library = False
        if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
            if self.parent_window.game_manager.get_game(app_id) is not None:
                in_library = True

        is_cached = self._is_app_cached(app_id)

        mode = getattr(self, "_view_mode", "detailed")
        item = QListWidgetItem()
        meta = build_search_item_meta(game)

        if mode == "tiles":
            item.setSizeHint(QSize(236, 175))
            widget = SearchTileWidget(name, app_id, in_library, is_cached=is_cached, parent=self, meta=meta)
        elif mode == "text":
            item.setSizeHint(QSize(0, 36))
            widget = SearchCompactWidget(name, app_id, in_library, is_cached=is_cached, parent=self, meta=meta)
        else:
            item.setSizeHint(QSize(0, 98))
            widget = SearchItemWidget(name, app_id, in_library, is_cached=is_cached, parent=self, meta=meta)

        item.setData(Qt.ItemDataRole.UserRole, app_id)
        self.results_list.addItem(item)
        self.results_list.setItemWidget(item, widget)

        if mode != "text":
            if delay_fetch:
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(lambda w=widget, a=app_id, g=gen, t=timer: self._delayed_fetch_callback(w, a, g, t))
                self._pending_image_timers.append(timer)
                # Stagger delayed fetches smoothly so network and UI aren't flooded at the exact same moment
                delay_ms = min(3500, 200 + max(0, fetch_index - 4) * 60)
                timer.start(delay_ms)
            else:
                self._fetch_item_image(widget, app_id, gen)

    def _delayed_fetch_callback(self, widget, app_id: str, gen: int, timer: QTimer):
        if timer in self._pending_image_timers:
            self._pending_image_timers.remove(timer)
        if gen != self._search_generation:
            return
        try:
            from PyQt6 import sip
            if sip.isdeleted(widget):
                return
        except Exception:
            pass
        self._fetch_item_image(widget, app_id, gen)

    # --------------------------
    # Image Fetching
    # --------------------------

    def _fetch_item_image(self, widget, app_id: str, gen: int = 0, image_url=None):
        # Prefer the result's own artwork URL; only derive the canonical
        # header URL when the result carries none.
        if not image_url:
            meta = getattr(widget, "meta", None) or {}
            image_url = meta.get("header_image") or meta.get("tiny_image") or ImageFetcher.get_header_image_url(app_id)
        fetcher = ImageFetcher(image_url, ephemeral=True, parent=self)

        self._active_image_fetchers[app_id] = fetcher

        # Connect signals directly with widget, generation check, and fetcher reference
        fetcher.finished.connect(lambda data, w=widget, a=app_id, g=gen, f=fetcher, u=image_url: self._on_image_ready(data, w, a, g, f, image_url=u))
        fetcher.start()

    def _on_image_ready(self, image_data, widget, app_id: str, gen: int = 0, fetcher: Optional[ImageFetcher] = None, image_url=None):
        # Cleanup fetcher reference safely
        self._active_image_fetchers.pop(app_id, None)
        if fetcher:
            try:
                fetcher.deleteLater()
            except (RuntimeError, Exception):
                pass

        if gen != self._search_generation:
            return

        try:
            from PyQt6 import sip
            if sip.isdeleted(widget):
                return
        except Exception:
            pass

        applied = False
        if image_data:
            try:
                pixmap = QPixmap()
                pixmap.loadFromData(image_data)
                if not pixmap.isNull():
                    applied = True
                    if getattr(self, "_view_mode", "detailed") == "tiles":
                        scaled_tile = pixmap.scaled(
                            QSize(236, 110),
                            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                        widget.set_image(scaled_tile)
                    else:
                        target_size = QSize(230, 108)
                        scaled = pixmap.scaled(
                            target_size,
                            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                            Qt.TransformationMode.SmoothTransformation,
                        )

                        cropped_faded = QPixmap(target_size)
                        cropped_faded.fill(Qt.GlobalColor.transparent)

                        painter = QPainter(cropped_faded)
                        dx = (target_size.width() - scaled.width()) // 2
                        dy = (target_size.height() - scaled.height()) // 2
                        painter.drawPixmap(dx, dy, scaled)

                        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                        gradient = QLinearGradient(0, 0, target_size.width(), 0)
                        gradient.setColorAt(0.0, QColor(0, 0, 0, 255))
                        gradient.setColorAt(0.5, QColor(0, 0, 0, 255))
                        gradient.setColorAt(1.0, QColor(0, 0, 0, 0))

                        painter.fillRect(cropped_faded.rect(), QBrush(gradient))
                        if painter.isActive():
                            painter.end()

                        widget.set_image(cropped_faded)
            except Exception as e:
                logger.debug(f"Failed to process image for AppID {app_id}: {e}")

        if not applied and image_url:
            # Result artwork failed/absent: retry once with canonical URL.
            fallback_url = ImageFetcher.get_header_image_url(app_id)
            if image_url != fallback_url:
                self._fetch_item_image(widget, app_id, gen, image_url=fallback_url)

    # --------------------------
    # Download Logic
    # --------------------------

    def check_and_download_manifest(self, app_id, branch: str = "public"):
        """
        Worker function to check if cached manifest zip exists and is up to date with Steam.
        If up to date, returns (cached_path, None).
        Otherwise, downloads the manifest via morrenus_api.download_manifest and returns the result.
        """
        self._current_fetching_appid = str(app_id)
        res_tuple, refetched_depots, missing_depots_info_patch = verify_or_download_manifest(
            app_id, branch=branch, discovered_branches=getattr(self, "_discovered_branches", None)
        )
        self._last_refetched_depots = refetched_depots
        self._last_missing_depots_info_patch = missing_depots_info_patch
        return res_tuple

    def _fetch_branches_and_prompt(self, app_id: str):
        """Worker function to fetch branches for an AppID."""
        from core.steam_api import get_app_branches
        try:
            branches = get_app_branches(app_id, force_refresh=True)
            return app_id, branches
        except BaseException as e:
            logger.error(f"Failed to fetch branches for AppID {app_id}: {e}")
            return app_id, {"public": {"buildid": ""}}

    def _on_branches_fetched(self, result):
        app_id, branches = result
        self._toggle_inputs(True)
        self._set_loading_active(False)

        selected_branch = "public"
        if branches and len(branches) > 1:
            if getattr(self, "_loading_overlay", None):
                self._loading_overlay.hide()
            from ui.dialogs.branch_selection_dialog import BranchSelectionDialog
            branch_choice, ok = BranchSelectionDialog.select_branch(
                self, app_id=app_id, branches=branches, game_name=getattr(self, "_selected_game_name", "")
            )
            if ok and branch_choice:
                selected_branch = branch_choice
                prov_short = getattr(self, "_provider_short", "provider")
                self._show_loading_overlay(f"Processing {selected_branch} ({prov_short})...")
            else:
                self._dismiss_loading_overlay()
                self.status_label.setText("Fetch cancelled.")
                self._end_selection()
                return
        else:
            prov_short = getattr(self, "_provider_short", "provider")
            self._update_loading_overlay(f"Processing bundle ({prov_short})...")

        self._discovered_branches = branches or {"public": {}}
        self._current_selected_branch = selected_branch
        self.settings.setValue(f"selected_branch/{app_id}", selected_branch)
        self._toggle_inputs(False)
        self._set_loading_active(True)

        worker = self.task_runner.run(self.check_and_download_manifest, app_id, selected_branch)
        worker.finished.connect(self.on_download_finished)
        worker.error.connect(self.on_task_error)

    def _on_item_clicked(self, item):
        if not item:
            return
        app_id = item.data(Qt.ItemDataRole.UserRole)
        if not app_id:
            return
        widget = self.results_list.itemWidget(item)
        if not widget or not hasattr(widget, "set_proton_fetching"):
            return

        from core.ratings import _load_protondb_cache
        cache = _load_protondb_cache()
        if str(app_id) in cache:
            widget.update_ratings()
            return

        widget.set_proton_fetching()

        def _worker():
            try:
                import requests
                from core.ratings import _save_protondb_entry
                url = f"https://www.protondb.com/api/v1/reports/summaries/{app_id}.json"
                resp = requests.get(url, timeout=10)
                tier = "unknown"
                ok = False
                if resp.status_code == 200:
                    tier = resp.json().get("tier", "unknown").lower()
                    ok = True
                _save_protondb_entry(str(app_id), tier, ok)
                from core.ratings import notify_rating_updated
                notify_rating_updated(str(app_id))
            except Exception as e:
                logger.debug(f"ProtonDB on-demand fetch failed for {app_id}: {e}")

            def _finish(w=widget):
                if w:
                    w._is_fetching_proton = False
                    w.update_ratings()
            # NOTE: this worker thread has no event loop — QTimer.singleShot
            # would silently never fire. Route via the main-thread bridge.
            post_to_main_thread(_finish)

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    def on_item_double_clicked(self, item):
        if getattr(self, "_selection_busy", False):
            return
        self._on_item_clicked(item)
        # Cancel any active background update checks to free up the Steam connection
        if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
            try:
                self.parent_window.game_manager.cancel_update_checks()
            except Exception as e:
                logger.error(f"Error cancelling background update checks: {e}")

        app_id = item.data(Qt.ItemDataRole.UserRole)
        if not app_id:
            return

        applist_2_0_enabled = True

        in_library = False
        if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
            if self.parent_window.game_manager.get_game(app_id) is not None:
                in_library = True

        if applist_2_0_enabled and in_library:
            self.accept()
            from ui.dialogs.gamelibrary import GameLibraryDialog
            dialog = GameLibraryDialog(self.parent_window, show_details_for_appid=app_id)
            dialog.exec()
            dialog.deleteLater()
            return

        widget = self.results_list.itemWidget(item)
        game_name = getattr(widget, "name", "") if widget else f"App {app_id}"
        self._handle_game_selection(app_id, game_name)

    def _handle_game_selection(self, app_id: str, game_name: str = ""):
        """Route game download based on AT0-M / Native Steam settings and user preference."""
        if not app_id:
            return

        aid_str = str(app_id).strip()
        name = game_name or f"App {aid_str}"
        if not self._begin_selection(aid_str):
            return
        self._selected_game_name = game_name if game_name and not game_name.startswith("App ") else ""
        try:
            self._route_game_selection(aid_str, name)
        except Exception:
            self._end_selection()
            raise
        # Synchronous routes (native flow, backend dialog cancelled) are over
        # here; the ASSella flow keeps the lock until it finishes.
        if not getattr(self, "_async_pending", False) and self.isVisible() and self.result() == 0:
            self._end_selection()

    def _route_game_selection(self, aid_str: str, name: str):
        self._async_pending = False
        # If in library, redirect to GameLibraryDialog
        if self.parent_window and hasattr(self.parent_window, "game_manager") and self.parent_window.game_manager:
            if self.parent_window.game_manager.get_game(aid_str) is not None:
                self.accept()
                from ui.dialogs.gamelibrary import GameLibraryDialog
                dialog = GameLibraryDialog(self.parent_window, show_details_for_appid=aid_str)
                dialog.exec()
                dialog.deleteLater()
                return

        # For non-Hubcap providers (e.g. Ryu, LuaTools), there is no guaranteed pre-search
        # catalog, so probe/fetch the bundle FIRST before prompting for download backend or branch.
        from core.manifest_provider import active_provider_id, get_manifest_zip_path, get_active_provider_label
        prov_id = active_provider_id()
        if (
            prov_id != "hubcap"
            and getattr(self, "_preflight_done_appid", None) != aid_str
            and not get_manifest_zip_path(aid_str).is_file()
        ):
            prov_short = get_active_provider_label(full=False)
            prov_full = get_active_provider_label(full=True)
            self._async_pending = True
            self._toggle_inputs(False)
            self._set_loading_active(True)
            self._show_loading_overlay(f"Fetching from {prov_short}...")

            def _preflight_worker():
                from utils.main_thread import post_to_main_thread
                if prov_id == "luatools":
                    post_to_main_thread(
                        lambda: self._update_loading_overlay(f"Probing {prov_short}...")
                    )
                post_to_main_thread(
                    lambda: self._update_loading_overlay(f"Extracting from {prov_short}...")
                )
                res_tuple, _, _ = verify_or_download_manifest(aid_str, branch="public")
                return res_tuple

            def _finish_preflight_ok():
                if hasattr(self, "_cached_app_ids"):
                    self._cached_app_ids.add(aid_str)
                self._dismiss_loading_overlay()
                self._preflight_done_appid = aid_str
                try:
                    self._route_game_selection(aid_str, name)
                finally:
                    self._preflight_done_appid = None
                if not getattr(self, "_async_pending", False) and self.isVisible() and self.result() == 0:
                    self._end_selection()

            def _on_hubcap_fallback_done(fb_res):
                self._toggle_inputs(True)
                self._set_loading_active(False)
                fb_path, fb_err = fb_res if isinstance(fb_res, tuple) and len(fb_res) == 2 else (None, "Unexpected response")
                if fb_err or not fb_path:
                    self._dismiss_loading_overlay()
                    self._handle_error(fb_err or f"{name} is not available on Hubcap.")
                    self._end_selection()
                    return
                _finish_preflight_ok()

            def _on_preflight_done(res):
                self._toggle_inputs(True)
                self._set_loading_active(False)
                fpath, err = res if isinstance(res, tuple) and len(res) == 2 else (None, "Unexpected response")
                if err or not fpath:
                    self._dismiss_loading_overlay()
                    has_hubcap_key = bool(
                        str(self.settings.value("morrenus_api_key", "", type=str) or "").strip()
                        if self.settings
                        else ""
                    )
                    if has_hubcap_key:
                        from ui.dialogs.themed_message_box import ThemedMessageBox
                        reply = ThemedMessageBox.question(
                            self,
                            f"{prov_short} Unavailable",
                            f"'{name}' could not be fetched from {prov_full}:\n{err or 'Not found'}\n\n"
                            "A Hubcap API key is configured. Try fetching from Hubcap instead?",
                            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                            ThemedMessageBox.StandardButton.Yes,
                        )
                        if reply == ThemedMessageBox.StandardButton.Yes:
                            self._async_pending = True
                            self._toggle_inputs(False)
                            self._set_loading_active(True)
                            self._show_loading_overlay("Fetching from Hubcap...")

                            def _hubcap_fallback_worker():
                                from core.manifest_provider import download_manifest

                                return download_manifest(
                                    aid_str, branch="public", force_update=True, provider_id="hubcap"
                                )

                            fb_worker = self.task_runner.run(_hubcap_fallback_worker)
                            fb_worker.finished.connect(_on_hubcap_fallback_done)
                            fb_worker.error.connect(self.on_task_error)
                            return

                    self._handle_error(err or f"{name} is not available on {prov_full}.")
                    self._end_selection()
                    return
                _finish_preflight_ok()

            worker = self.task_runner.run(_preflight_worker)
            worker.finished.connect(_on_preflight_done)
            worker.error.connect(self.on_task_error)
            return

        enable_at0m = (
            sys.platform == "linux"
            and self.settings.value(
                "enable_at0m",
                self.settings.value("enable_vapor", True, type=bool),
                type=bool,
            )
        )

        if not enable_at0m:
            self._start_assella_flow(aid_str)
            return

        at0m_action = self.settings.value(
            "at0m_default_download_action",
            self.settings.value("vapor_default_download_action", "ask", type=str),
            type=str,
        )

        if at0m_action == "native":
            self._start_native_steam_flow(aid_str, name)
            return
        elif at0m_action == "assella":
            self._start_assella_flow(aid_str)
            return
        else:  # "ask"
            from ui.dialogs.download_backend_dialog import (
                DownloadBackendDialog,
                BACKEND_CANCEL,
                BACKEND_ASSELLA,
                BACKEND_NATIVE_STEAM,
            )
            dlg = DownloadBackendDialog(
                parent=self,
                app_id=aid_str,
                game_name=name,
                accent_color=self.accent_color,
            )
            dlg.exec()
            choice = dlg.get_choice()
            if choice == BACKEND_ASSELLA:
                self._start_assella_flow(aid_str)
            elif choice == BACKEND_NATIVE_STEAM:
                self._start_native_steam_flow(aid_str, name)
            else:
                self.status_label.setText("Download cancelled.")

    def _start_native_steam_flow(self, app_id: str, game_name: str = ""):
        """Handle Native Steam (AT0-M) installation flow without branch/depot/storage picker."""
        aid_str = str(app_id).strip()
        name = game_name or f"App {aid_str}"
        self._show_loading_overlay(f"Preparing Steam handoff for {name}...")

        # Run SteamCMD + Hubcap platform mismatch probe off the GUI thread
        def _probe_mismatch():
            try:
                from core.native_steam.compat_tool import check_native_steam_platform_mismatch
                return check_native_steam_platform_mismatch(appid=aid_str, game_name=name)
            except Exception as e:
                logger.debug(f"[FetchManifest] Error during platform mismatch check: {e}")
                return False, {}

        def _on_probe_done(res):
            from PyQt6 import sip
            if sip.isdeleted(self):
                return
            is_mismatch, mismatch_details = res if isinstance(res, tuple) and len(res) == 2 else (False, {})
            self._continue_native_steam_flow(aid_str, name, is_mismatch, mismatch_details)

        def _on_probe_err(err):
            from PyQt6 import sip
            if sip.isdeleted(self):
                return
            logger.debug(f"[FetchManifest] Platform mismatch worker failed: {err}")
            self._continue_native_steam_flow(aid_str, name, False, {})

        self._native_probe_runner = TaskRunner(self)
        self._native_probe_runner.run(
            _probe_mismatch,
            on_finished=_on_probe_done,
            on_error=_on_probe_err,
        )

    def _continue_native_steam_flow(
        self,
        aid_str: str,
        name: str,
        is_mismatch: bool,
        mismatch_details: dict,
    ):
        """Continue Native Steam (AT0-M) flow on GUI thread after mismatch probe."""
        platform_mismatch_acknowledged = False
        if is_mismatch:
            try:
                from ui.dialogs.platform_mismatch_dialog import (
                    PlatformMismatchDialog,
                    ACTION_PROCEED,
                    ACTION_ASSELLA_DOWNLOAD,
                )
                if getattr(self, "_loading_overlay", None):
                    self._loading_overlay.hide()
                m_dlg = PlatformMismatchDialog(
                    parent=self,
                    details=mismatch_details,
                    accent_color=self.accent_color,
                )
                m_dlg.exec()
                m_act = m_dlg.get_action()
                if m_act == ACTION_PROCEED:
                    platform_mismatch_acknowledged = True
                    self._show_loading_overlay(f"Preparing Steam handoff for {name}...")
                elif m_act == ACTION_ASSELLA_DOWNLOAD:
                    self._start_assella_flow(aid_str)
                    return
                else:  # ACTION_CANCEL
                    self._dismiss_loading_overlay()
                    self.status_label.setText("Download cancelled.")
                    return
            except Exception as e:
                logger.debug(f"[FetchManifest] Error showing platform mismatch dialog: {e}")

        # Check voices.json for recommended / curated build in AT0-M mode.
        # Tri-state: True pins the chosen build, False is an explicit "latest"
        # choice (the job unpins the game), None means the prompt never asked.
        pin_build: Optional[bool] = None
        pinned_bid = ""
        manifest_overrides = {}
        try:
            from core.native_steam.steam_manifest_pinning import normalize_manifest_overrides
        except Exception as _nmo_err:
            logger.debug(f"[FetchManifest] Override normalization unavailable: {_nmo_err}")
            normalize_manifest_overrides = None
        try:
            from managers.voices_manager import VoicesManager
            rec = VoicesManager.get_instance().get_recommendation(aid_str, name)
            if rec and rec.get("recommended_build_id"):
                rec_bid = str(rec["recommended_build_id"]).strip()
                is_already_pinned = self.settings.value(f"pin_build/{aid_str}", False, type=bool)
                if not is_already_pinned:
                    if getattr(self, "_loading_overlay", None):
                        self._loading_overlay.hide()
                    from ui.dialogs.recommended_build_dialog import (
                        RecommendedBuildPromptDialog,
                        ACTION_RECOMMENDED,
                        ACTION_LATEST,
                        ACTION_BROWSE,
                    )
                    prompt = RecommendedBuildPromptDialog(
                        parent=self,
                        app_id=aid_str,
                        game_name=name,
                        recommended_build_id=rec_bid,
                        current_build_id="",
                        reason=rec.get("reason", ""),
                        accent_color=self.accent_color,
                    )
                    prompt.exec()
                    action = prompt.get_action()
                    if action == ACTION_RECOMMENDED:
                        rec_overrides = rec.get("manifest_overrides", {})
                        if not rec_overrides:
                            try:
                                from core.steamdb_scraper import SteamDBBuildsCache, SteamDBScraper
                                cache = SteamDBBuildsCache()
                                c_depots = cache.get_build_depots(rec_bid, appid=aid_str)
                                if c_depots:
                                    rec_overrides = {
                                        str(d): str(info.get("manifest_id") or info.get("gid", "")) if isinstance(info, dict) else str(info)
                                        for d, info in c_depots.items()
                                    }
                                else:
                                    s_depots = SteamDBScraper().get_patch_depots(rec_bid) or {}
                                    rec_overrides = {
                                        str(d): str(info.get("manifest_id") or info.get("gid", "")) if isinstance(info, dict) else str(info)
                                        for d, info in s_depots.items()
                                    }
                            except Exception as _e:
                                logger.warning(f"Failed to resolve SteamDB depots for {rec_bid}: {_e}")
                        manifest_overrides = (
                            normalize_manifest_overrides(rec_overrides)
                            if normalize_manifest_overrides
                            else {str(d): str(m) for d, m in rec_overrides.items() if m}
                        )
                        if not manifest_overrides:
                            # A "pinned" AT0-M install with no ManifestIds silently
                            # downloads the latest build, so refuse instead.
                            reply = ThemedMessageBox.question(
                                self,
                                "Manifest IDs Unavailable",
                                f"Could not resolve depot manifest IDs for recommended build {rec_bid}.\n\n"
                                "In AT0-M mode, Steam requires ManifestIds in SLSsteam config to install a specific build - "
                                "otherwise it will download the latest build.\n\n"
                                "Would you like to open the Build Selector to choose a build manually?",
                                ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                                ThemedMessageBox.StandardButton.Yes,
                            )
                            if reply == ThemedMessageBox.StandardButton.Yes:
                                action = ACTION_BROWSE
                            else:
                                self._dismiss_loading_overlay()
                                self.status_label.setText("Download cancelled.")
                                return
                        else:
                            pin_build = True
                            pinned_bid = rec_bid
                            self.settings.setValue(f"pin_build/{aid_str}", True)
                            self.settings.setValue(f"pinned_build_id/{aid_str}", rec_bid)
                            logger.info(f"[FetchManifest] AT0-M pinned recommended build {rec_bid} with {len(manifest_overrides)} overrides")
                            self._show_loading_overlay(f"Preparing Steam handoff for {name}...")

                    if action == ACTION_BROWSE:
                        from ui.dialogs.build_selection_dialog import BuildSelectionDialog
                        b_dlg = BuildSelectionDialog(
                            parent=self,
                            app_id=aid_str,
                            game_name=name,
                            current_build_id="",
                            accent_color=self.accent_color,
                        )
                        if b_dlg.exec():
                            chosen_bid = b_dlg.get_selected_build_id()
                            chosen_overrides = b_dlg.get_patch_depots() or {}
                            resolved_browse = (
                                normalize_manifest_overrides(chosen_overrides)
                                if normalize_manifest_overrides
                                else {
                                    str(d): str(info.get("manifest_id") or info.get("gid", ""))
                                    for d, info in chosen_overrides.items()
                                    if info
                                }
                            )
                            if chosen_bid and resolved_browse:
                                pin_build = True
                                pinned_bid = str(chosen_bid).strip()
                                manifest_overrides = resolved_browse
                                self.settings.setValue(f"pin_build/{aid_str}", True)
                                self.settings.setValue(f"pinned_build_id/{aid_str}", pinned_bid)
                                logger.info(f"[FetchManifest] AT0-M user pinned browse build {pinned_bid} with {len(manifest_overrides)} overrides")
                                self._show_loading_overlay(f"Preparing Steam handoff for {name}...")
                            else:
                                self._dismiss_loading_overlay()
                                ThemedMessageBox.warning(
                                    self,
                                    "Manifest IDs Unavailable",
                                    f"No depot manifest IDs could be resolved for build {chosen_bid or 'selected'}.\n\n"
                                    "Cannot pin this build in AT0-M mode without ManifestIds.",
                                )
                                self.status_label.setText("Download cancelled.")
                                return
                        else:
                            self._dismiss_loading_overlay()
                            self.status_label.setText("Download cancelled.")
                            return
                    elif action == ACTION_LATEST:
                        # Explicit latest: install whatever Steam serves and make
                        # sure no stored pin survives to override that.
                        pin_build = False
                        pinned_bid = ""
                        manifest_overrides = {}
                        self.settings.setValue(f"pin_build/{aid_str}", False)
                        self.settings.setValue(f"pinned_build_id/{aid_str}", "")
                        logger.info(
                            f"[FetchManifest] AT0-M user chose latest build for {aid_str}; "
                            "existing pins will be cleared."
                        )
                        self._show_loading_overlay(f"Preparing Steam handoff for {name}...")
                    elif action != ACTION_RECOMMENDED:
                        self._dismiss_loading_overlay()
                        logger.info(f"[FetchManifest] AT0-M cancelled at recommended build prompt for {aid_str}")
                        self.status_label.setText("Download cancelled.")
                        return
        except Exception as _rec_err:
            logger.warning(f"[FetchManifest] Error checking voices recommendation in AT0-M flow: {_rec_err}")

        start_mode = self.settings.value(
            "at0m_start_download_action",
            self.settings.value("vapor_start_download_action", "", type=str),
            type=str,
        )
        if not start_mode:
            old_imm = self.settings.value(
                "at0m_start_download_immediately",
                self.settings.value("vapor_start_download_immediately", True, type=bool),
                type=bool,
            )
            start_mode = "immediate" if old_imm else "add_only"

        auto_install = True
        if platform_mismatch_acknowledged:
            # Never send install|appid|idx before the user enables Proton in Steam,
            # otherwise Steam on Linux tries to install the unkeyed native Linux depot.
            auto_install = False
            logger.info(
                f"[FetchManifest] Platform mismatch acknowledged for {aid_str}; "
                "adding to Steam without auto-install so user can set Proton first."
            )
        elif start_mode == "immediate":
            auto_install = True
        elif start_mode == "add_only":
            auto_install = False
        else:  # "ask"
            if getattr(self, "_loading_overlay", None):
                self._loading_overlay.hide()
            from ui.dialogs.native_steam_action_dialog import (
                NativeSteamActionDialog,
                ACTION_DOWNLOAD,
                ACTION_ADD_ONLY,
                ACTION_CANCEL,
                ACTION_TRACK,
            )
            dlg = NativeSteamActionDialog(
                parent=self,
                app_id=aid_str,
                game_name=name,
                accent_color=self.accent_color,
            )
            dlg.exec()
            act = dlg.get_action()
            if act == ACTION_CANCEL:
                self._dismiss_loading_overlay()
                self.status_label.setText("Download cancelled.")
                return
            if dlg.should_remember():
                saved_val = "immediate" if act in (ACTION_DOWNLOAD, ACTION_TRACK) else "add_only"
                self.settings.setValue("at0m_start_download_action", saved_val)
                self.settings.setValue("vapor_start_download_action", saved_val)
            auto_install = (act in (ACTION_DOWNLOAD, ACTION_TRACK))
            self._show_loading_overlay(f"Preparing Steam handoff for {name}...")

        selected_library_path = ""
        libraries = steam_helpers.get_steam_libraries()
        if not libraries:
            self._dismiss_loading_overlay()
            ThemedMessageBox.warning(
                self,
                "No Steam Library Found",
                "Steam has not initialized any library folders yet.\n\n"
                "Please install at least one free game using the Steam client to generate your library folders, then restart ASSella to continue."
            )
            self.status_label.setText("No Steam library found.")
            return

        from utils.library_choice import remembered_library

        remembered = remembered_library(libraries, self.settings)
        if remembered:
            selected_library_path = remembered
        elif len(libraries) == 1:
            selected_library_path = libraries[0]
        else:
            if getattr(self, "_loading_overlay", None):
                self._loading_overlay.hide()
            dialog = SteamLibraryDialog(libraries, self, accent_color=self.accent_color)
            if dialog.exec():
                selected_library_path = dialog.get_selected_path()
                if not selected_library_path:
                    self._dismiss_loading_overlay()
                    self.status_label.setText("Download cancelled.")
                    return
                from core.steam_helpers import ensure_steam_library, is_path_in_steam_library
                if is_path_in_steam_library(selected_library_path):
                    ensure_steam_library(selected_library_path)
            else:
                self._dismiss_loading_overlay()
                self.status_label.setText("Download cancelled.")
                return

        logger.info(
            f"[FetchManifest] Handing off {name} ({aid_str}) directly to Steam (auto_install={auto_install}, library={selected_library_path})"
        )
        self._dismiss_loading_overlay()
        self.accept()

        if self.parent_window and hasattr(self.parent_window, "task_manager") and self.parent_window.task_manager:
            self.parent_window.task_manager.start_native_steam_handoff(
                app_id=aid_str,
                game_name=name,
                auto_install=auto_install,
                library_path=selected_library_path,
                pin_build=pin_build,
                manifest_overrides=manifest_overrides,
                build_id=pinned_bid,
                platform_checked=True,
            )

    def _start_assella_flow(self, app_id: str):
        """Standard ASSella downloader flow: branch selection -> manifest fetch -> depot selection."""
        aid_str = str(app_id).strip()
        name = getattr(self, "_selected_game_name", "") or f"App {aid_str}"
        self._async_pending = True
        self._toggle_inputs(False)
        self._set_loading_active(True)
        self._show_loading_overlay("Checking branches...")
        worker = self.task_runner.run(self._fetch_branches_and_prompt, aid_str)
        worker.finished.connect(self._on_branches_fetched)
        worker.error.connect(self.on_task_error)

    def on_download_finished(self, result):
        filepath, error_msg = result

        if error_msg:
            self._dismiss_loading_overlay()
            self._handle_error(error_msg)
            self._end_selection()
            return

        logger.info(f"Manifest downloaded: {filepath}")
        if filepath:
            m = re.search(r"accela_fetch_(\d+)", str(filepath))
            if m and hasattr(self, "_cached_app_ids"):
                self._cached_app_ids.add(m.group(1))
        
        branch = getattr(self, "_current_selected_branch", "public")
        metadata = {"branch": branch, "download_backend": "assella"}
        
        self._update_loading_overlay("Processing manifests...")
        self._toggle_inputs(False)

        def _parse_task():
            try:
                from core.tasks.process_zip_task import ProcessZipTask
                from utils.main_thread import post_to_main_thread

                def _on_zip_progress(done: int, total: int):
                    if getattr(self, "_closing", False):
                        return
                    post_to_main_thread(
                        lambda d=done, t=total: self._on_zip_progress_ui(d, t)
                    )

                zip_task = ProcessZipTask()
                return zip_task.run(filepath, metadata=metadata, progress=_on_zip_progress)
            except Exception as e:
                logger.warning(f"Failed to pre-parse zip for depot selection: {e}", exc_info=True)
                return None

        self._parse_task_runner = TaskRunner(self)
        worker = self._parse_task_runner.run(_parse_task)
        worker.finished.connect(
            lambda parsed_data: QTimer.singleShot(
                0, lambda: self._on_parse_finished(parsed_data, filepath, branch, metadata)
            )
        )

    def _on_parse_finished(self, parsed_data, filepath, branch, metadata):
        self._redownload_pending = False
        try:
            self._on_parse_finished_impl(parsed_data, filepath, branch, metadata)
        finally:
            if not self._redownload_pending and self.result() == 0:
                self._end_selection()

    def _on_parse_finished_impl(self, parsed_data, filepath, branch, metadata):
        self._set_loading_active(False)

        if parsed_data and parsed_data.get("depots") and parsed_data.get("appid"):
            appid_str = str(parsed_data["appid"])
            if appid_str in parsed_data["depots"]:
                if not parsed_data.get("app_key") and parsed_data["depots"][appid_str].get("key"):
                    parsed_data["app_key"] = parsed_data["depots"][appid_str]["key"]
                del parsed_data["depots"][appid_str]

        if not parsed_data or not parsed_data.get("depots"):
            app_id = str(self._current_fetching_appid or (parsed_data and parsed_data.get("appid")) or "")
            if not getattr(self, "_is_manifest_retry", False) and app_id:
                prov_label = getattr(self, "_provider_full", "provider")
                logger.warning(
                    f"[FetchManifest] Manifest data for App {app_id} was empty or unparseable ({filepath}). "
                    f"Deleting bad cache and retrying fresh full download from {prov_label}..."
                )
                self._is_manifest_retry = True
                try:
                    if filepath and os.path.exists(filepath):
                        os.remove(filepath)
                except Exception as _del_err:
                    logger.debug(f"Could not remove corrupt zip {filepath}: {_del_err}")

                self._update_loading_overlay("Re-downloading manifests...")
                self._redownload_pending = True
                self._toggle_inputs(False)
                self._set_loading_active(True)
                worker = self.task_runner.run(self.check_and_download_manifest, app_id, branch)
                worker.finished.connect(self.on_download_finished)
                worker.error.connect(self.on_task_error)
                return
            else:
                self._dismiss_loading_overlay()
                self._is_manifest_retry = False
                logger.error(f"[FetchManifest] Failed to parse valid manifest data for {filepath}")
                self.status_label.setText("Error: Could not retrieve valid depot manifests for game.")
                return

        if parsed_data.get("appid"):
            appid = str(parsed_data["appid"])
            self.settings.setValue(f"selected_branch/{appid}", branch)

        if not parsed_data.get("depots"):
            self._dismiss_loading_overlay()
            logger.warning(f"[FetchManifest] No downloadable depots available for {parsed_data.get('appid')}")
            self.status_label.setText("No downloadable depots available for this game.")
            missing_depots = parsed_data.get("missing_depots_from_hubcap") or []
            msg = f"No downloadable depots with valid keys/manifests were found for {parsed_data.get('game_name', 'this game')}."
            if missing_depots:
                msg += f"\n\nUnavailable depots: {', '.join(str(d) for d in missing_depots)}"
            ThemedMessageBox.warning(self, "No Depots Available", msg)
            return

        if parsed_data.get("depots"):
            self._dismiss_loading_overlay()
            from ui.dialogs.depot_selection.operations import DepotOperation
            from ui.dialogs.depotselection import DepotSelectionDialog
            from utils.settings import get_settings
            from utils.paths import is_valid_download_directory
            settings = get_settings()
            auto_skip = settings.value("auto_skip_single_choice", True, type=bool)
            default_dl = settings.value("default_download_directory", "", type=str)
            has_default_dl = bool(default_dl and is_valid_download_directory(default_dl))
            depots = parsed_data.get("depots")
            appid = str(parsed_data.get("appid", ""))
            missing_depots = parsed_data.get("missing_depots_from_hubcap") or []
            
            from ui.dialogs.depot_selection.rules import is_effectively_single_depot, get_effective_single_depot

            selected_depots = None
            is_single = is_effectively_single_depot(depots, missing_depots)

            # DLC-only games must always get the depot selector (never the countdown).
            from utils.dlc_helpers import is_dlc_only_context
            is_dlc_only = is_dlc_only_context(appid, parsed_data, metadata)
            show_timer = (is_single and auto_skip and has_default_dl and not is_dlc_only)
            open_dialog = False

            if show_timer:
                dlg = SingleDepotTimerDialog(self, "Single Depot Option", "Game has only one depot.\n\nProceed to download and add it to queue?", seconds=3)
                res = dlg.exec()
                if res == SingleDepotTimerDialog.ACTION_YES:
                    single_id, _ = get_effective_single_depot(depots, appid)
                    selected_depots = [single_id] if single_id else list(depots.keys())
                    metadata["library_path"] = default_dl
                elif res == SingleDepotTimerDialog.ACTION_MANUAL:
                    open_dialog = True
                else:
                    logger.info("User cancelled single-depot download from search window.")
                    self.status_label.setText("Download cancelled.")
                    return
            else:
                open_dialog = True

            if open_dialog:
                saved_selection = (
                    (list(load_depot_selection(appid, settings).selected) or None)
                    if appid
                    else None
                )

                supported_platforms = _supported_platforms_from_meta(
                    parsed_data.get("supported_platforms")
                    or parsed_data.get("platforms")
                    or metadata.get("supported_platforms")
                    or metadata.get("platforms")
                )
                if not supported_platforms:
                    for _idx in range(self.results_list.count()):
                        _item = self.results_list.item(_idx)
                        if _item is not None and str(_item.data(Qt.ItemDataRole.UserRole)) == str(appid):
                            _meta = getattr(self.results_list.itemWidget(_item), "meta", None) or {}
                            supported_platforms = _supported_platforms_from_meta(
                                _meta.get("platforms") or _meta.get("supported_platforms")
                            )
                            break

                combined_missing_info = dict(parsed_data.get("missing_depots_info") or {})
                if hasattr(self, "_last_missing_depots_info_patch") and self._last_missing_depots_info_patch:
                    for p_did, p_val in self._last_missing_depots_info_patch.items():
                        combined_missing_info.setdefault(str(p_did), {}).update(p_val)

                combined_refetched = list(set(
                    (parsed_data.get("refetched_depots") or []) + getattr(self, "_last_refetched_depots", [])
                ))

                branches_dict = getattr(self, "_discovered_branches", None) or {"public": {}}
                current_bid = parsed_data.get("buildid") or ""
                is_bundle_stale = bool(parsed_data.get("is_bundle_stale", False))

                depot_dialog = DepotSelectionDialog(
                    parsed_data["appid"],
                    parsed_data.get("game_name", ""),
                    depots,
                    parsed_data.get("header_url"),
                    self,
                    selected_depots=saved_selection,
                    is_single_depot=is_single,
                    missing_hubcap_depots=missing_depots,
                    missing_depots_info=combined_missing_info,
                    library_path=metadata.get("library_path"),
                    refetched_depots=combined_refetched,
                    branch=branch,
                    branches=branches_dict,
                    current_build_id=current_bid,
                    editions=parsed_data.get("editions"),
                    supported_platforms=supported_platforms,
                    is_bundle_stale=is_bundle_stale,
                    stale_depots=parsed_data.get("stale_depots", []),
                    operation=(
                        DepotOperation.INSTALL_SELECTED_BUILD
                        if is_bundle_stale
                        else DepotOperation.INSTALL_GAME
                    ),
                )
                depot_dialog.raise_()
                depot_dialog.activateWindow()

                # Curated / Recommended Builds Check ("Voices")
                try:
                    from managers.voices_manager import VoicesManager
                    rec = VoicesManager.get_instance().get_recommendation(appid, parsed_data.get("game_name", ""))
                    if rec and rec.get("recommended_build_id"):
                        rec_bid = str(rec["recommended_build_id"]).strip()
                        is_already_pinned = self.settings.value(f"pin_build/{appid}", False, type=bool)
                        if not is_already_pinned or (current_bid and current_bid != rec_bid):
                            from ui.dialogs.recommended_build_dialog import (
                                RecommendedBuildPromptDialog,
                                ACTION_RECOMMENDED,
                                ACTION_LATEST,
                                ACTION_BROWSE,
                            )
                            prompt = RecommendedBuildPromptDialog(
                                parent=self,
                                app_id=str(appid),
                                game_name=parsed_data.get("game_name", ""),
                                recommended_build_id=rec_bid,
                                current_build_id=current_bid,
                                reason=rec.get("reason", ""),
                                accent_color=self.accent_color,
                            )
                            prompt.exec()
                            action = prompt.get_action()
                            if action == ACTION_RECOMMENDED:
                                rec_overrides = rec.get("manifest_overrides", {})
                                patch_depots = {}
                                if rec_overrides:
                                    patch_depots = {str(d): {"manifest_id": str(m)} for d, m in rec_overrides.items()}
                                else:
                                    try:
                                        from core.steamdb_scraper import SteamDBBuildsCache, SteamDBScraper
                                        cache = SteamDBBuildsCache()
                                        c_depots = cache.get_build_depots(rec_bid, appid=appid)
                                        if c_depots:
                                            patch_depots = c_depots
                                        else:
                                            patch_depots = SteamDBScraper().get_patch_depots(rec_bid) or {}
                                    except Exception as _e:
                                        logger.warning(f"Failed to resolve SteamDB depots for {rec_bid}: {_e}")

                                depot_dialog._apply_build_selection(rec_bid, patch_depots)
                                logger.info(f"[FetchManifest] Applied recommended build {rec_bid} with {len(patch_depots)} manifest overrides")
                            elif action == ACTION_BROWSE:
                                depot_dialog._on_builds_clicked()
                            elif action == ACTION_LATEST:
                                logger.info(f"[FetchManifest] User chose latest manifest build for {appid}")
                            else:
                                logger.info(f"[FetchManifest] User cancelled at recommended build prompt for {appid}")
                                self.status_label.setText("Download cancelled.")
                                return
                except Exception as _rec_err:
                    logger.warning(f"[FetchManifest] Error checking voices recommendation: {_rec_err}")

                from PyQt6.QtWidgets import QApplication
                QApplication.processEvents()
                depot_res = depot_dialog.exec()
                if not depot_res:
                    logger.info("User cancelled depot selection.")
                    self.status_label.setText("Download cancelled.")
                    return

                selected_depots = depot_dialog.get_selected_depots()
                selected_dlc_data = depot_dialog.get_selected_dlc_data() if hasattr(depot_dialog, "get_selected_dlc_data") else {}
                metadata["selected_dlc_appids"] = list(selected_dlc_data.keys())
                selected_storage = depot_dialog.get_selected_storage()
                if selected_storage:
                    metadata["library_path"] = selected_storage
                    if hasattr(depot_dialog, "should_remember_storage") and depot_dialog.should_remember_storage():
                        from utils.library_choice import remember_library

                        remember_library(selected_storage, self.settings)
                        logger.info(f"[FetchManifest] Remembered default storage library: {selected_storage}")

                chosen_branch = depot_dialog.get_selected_branch() if hasattr(depot_dialog, "get_selected_branch") else None
                if chosen_branch:
                    metadata["branch"] = chosen_branch
                    self.settings.setValue(f"selected_branch/{appid}", chosen_branch)

                if hasattr(depot_dialog, "is_build_pinned") and depot_dialog.is_build_pinned():
                    pinned_bid = depot_dialog.get_selected_build()
                    metadata["pin_build"] = True
                    metadata["pinned_build_id"] = pinned_bid
                    metadata["buildid"] = pinned_bid
                    metadata["is_rollback"] = True
                    if appid:
                        self.settings.setValue(f"pin_build/{appid}", True)
                        logger.info(f"Pinned build {pinned_bid} for AppID {appid} in fetchmanifest")

                if hasattr(depot_dialog, "get_manifest_overrides"):
                    overrides = depot_dialog.get_manifest_overrides()
                    if overrides:
                        metadata["manifest_overrides"] = overrides

                if hasattr(depot_dialog, "get_selected_files"):
                    sel_files = depot_dialog.get_selected_files()
                    if sel_files:
                        metadata["selected_files_list"] = sel_files
                        logger.info(f"[FetchManifest] Preserved {len(sel_files)} selective files for download")

                if getattr(depot_dialog, "_dlc_only_mode", False):
                    metadata["is_dlc_only"] = True
                    metadata["_dlc_only"] = True
                    if appid:
                        self.settings.setValue(f"dlc_only_mode/{appid}", True)
                        self.settings.setValue(
                            f"dlc_mode_source/{appid}",
                            "native" if getattr(depot_dialog, "_is_atom_mode", False) else "assella",
                        )

                if parsed_data.get("is_bundle_stale") or getattr(depot_dialog, "is_bundle_stale", False):
                    metadata["is_bundle_stale"] = True
                    metadata["stale_depots"] = parsed_data.get("stale_depots", [])
            
            if selected_depots:
                metadata["selected_depots_list"] = selected_depots
                metadata["game_name"] = parsed_data.get("game_name", "")
                if appid:
                    metadata["appid"] = str(appid)
                    metadata["app_id"] = str(appid)
                    if save_depot_selection(appid, selected_depots, depots, settings):
                        logger.info(f"Persisted depot selection for AppID {appid} in fetchmanifest: {selected_depots}")
            elif getattr(depot_dialog, "get_config_written", lambda: False)():
                logger.info(f"DLC configuration written for AppID {appid}; no depot downloads queued.")
                self.status_label.setText("DLC entitlements configured.")
                self.accept()
                return
            else:
                logger.info("User cancelled depot selection.")
                self.status_label.setText("Download cancelled.")
                return

        self.status_label.setText("Download complete! Adding to queue")

        if parsed_data and parsed_data.get("appid"):
            ImageFetcher.promote_to_permanent_cache(parsed_data["appid"])

        if self.parent_window and hasattr(self.parent_window, "job_queue"):
            self.parent_window.job_queue.add_job(filepath, metadata)

        self.accept()

    # --------------------------
    # Helpers & Cleanup
    # --------------------------

    def _toggle_inputs(self, enabled: bool):
        # While a game is being loaded, nothing else (a live search finishing,
        # a search error) may unlock the list; only _end_selection() does.
        if enabled and getattr(self, "_selection_busy", False):
            return
        self.search_input.setEnabled(enabled)
        self.results_list.setEnabled(enabled)

    def _begin_selection(self, app_id: str) -> bool:
        """Lock the dialog to one game. False when another game is already loading."""
        if getattr(self, "_selection_busy", False):
            logger.info(f"Ignoring selection of {app_id}: {self._selection_busy} is still loading")
            return False
        if hasattr(self, "_live_search_timer"):
            self._live_search_timer.stop()
        self._search_generation += 1  # results of a search still running are dropped
        self._toggle_inputs(False)
        self._selection_busy = str(app_id)
        return True

    def _end_selection(self) -> None:
        self._selection_busy = False
        self._toggle_inputs(True)
        self._dismiss_loading_overlay()

    def _handle_error(self, message):
        self._dismiss_loading_overlay()
        logger.error(f"Operation failed: {message}")
        self._set_loading_active(False)
        ThemedMessageBox.critical(self, "Error", message)
        self.status_label.setText("Error occurred")

    def on_task_error(self, error_info):
        _, error_value, _ = error_info
        self._handle_error(str(error_value))
        self._end_selection()

    def _stop_active_image_fetchers(self):
        """Safely stops all running image fetchers and cancels pending timers."""
        if hasattr(self, "_pending_image_timers"):
            for timer in list(self._pending_image_timers):
                try:
                    timer.stop()
                except Exception:
                    pass
            self._pending_image_timers.clear()

        for fetcher in list(self._active_image_fetchers.values()):
            try:
                fetcher.stop()
            except Exception:
                pass
        self._active_image_fetchers.clear()

    def _download_workshop(self):
        api_key = self.settings.value("morrenus_api_key", "", type=str) if self.settings else ""
        if not api_key:
            ThemedMessageBox.warning(self, "No API Key", "Please enter your Hubcab API key in ACCELA Settings first.")
            return

        raw = self.ids_input.toPlainText().strip()
        if not raw:
            ThemedMessageBox.warning(self, "No IDs", "Please enter at least one Workshop ID or URL.")
            return

        wids = parse_workshop_ids(raw)
        if not wids:
            ThemedMessageBox.warning(self, "No Valid IDs", "Could not parse any Workshop IDs from the input.")
            return

        max_downloads = self.settings.value("workshop_max_downloads", 4, type=int) if self.settings else 4
        cellid = self.settings.value("workshop_cell_id", "", type=str) if self.settings else ""
        steam_integration = self.settings.value("workshop_steam_enabled", True, type=bool) if self.settings else True

        dest_path = ""
        if steam_integration:
            libraries = steam_helpers.get_steam_libraries()
            if libraries:
                auto_skip_single_choice = self.settings.value("auto_skip_single_choice", True, type=bool) if self.settings else True
                from utils.library_choice import remembered_library

                remembered = remembered_library(libraries, self.settings)
                if remembered:
                    dest_path = remembered
                elif auto_skip_single_choice and len(libraries) == 1:
                    dest_path = libraries[0]
                else:
                    dialog = SteamLibraryDialog(libraries, self, accent_color=self.accent_color)
                    if dialog.exec():
                        dest_path = dialog.get_selected_path()
                        if dest_path:
                            from core.steam_helpers import ensure_steam_library, is_path_in_steam_library
                            if is_path_in_steam_library(dest_path):
                                ensure_steam_library(dest_path)
                    else:
                        return
            else:
                ThemedMessageBox.warning(
                    self,
                    "No Steam Library Found",
                    "Steam has not initialized any library folders yet.\n\n"
                    "Please install at least one free game using the Steam client to generate your library folders, then restart ASSella to continue."
                )
                return
        else:
            dest_path = ThemedFileDialog.getExistingDirectory(self, "Select Destination Folder")
            if not dest_path:
                return


        main_window = self.parent_window
        if main_window and hasattr(main_window, "job_queue") and main_window.job_queue:
            main_window.job_queue.add_workshop_job(wids, api_key, max_downloads, cellid, steam_integration, dest_path)
            ThemedMessageBox.information(self, "Job Queued", f"Successfully added Workshop download job with {len(wids)} items to the queue.")
            self.accept()
        else:
            ThemedMessageBox.critical(self, "Error", "Could not access the application job queue.")

    def _rotate_placeholder(self) -> None:
        if not hasattr(self, "search_input") or not self.search_input:
            return
        if self.search_input.text() or self.search_input.hasFocus():
            return
        self._placeholder_idx = (self._placeholder_idx + 1) % len(SEARCH_PLACEHOLDERS)
        self.search_input.setPlaceholderText(SEARCH_PLACEHOLDERS[self._placeholder_idx])

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if hasattr(self, "_origins_movie") and self._origins_movie and self._origins_movie.state() == QMovie.MovieState.Running:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            current_pixmap = self._origins_movie.currentPixmap()
            if not current_pixmap.isNull():
                painter.setOpacity(0.18)
                scaled_pixmap = current_pixmap.scaled(
                    self.size(),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation
                )
                x = (self.width() - scaled_pixmap.width()) // 2
                y = (self.height() - scaled_pixmap.height()) // 2
                painter.drawPixmap(x, y, scaled_pixmap)

    def _on_rating_updated(self, appid: str = "*") -> None:
        """Refresh rating badges for matching search result widgets."""
        if not hasattr(self, "results_list") or not self.results_list:
            return
        try:
            from PyQt6 import sip
            if sip.isdeleted(self.results_list):
                return
        except ImportError:
            sip = None

        for i in range(self.results_list.count()):
            item = self.results_list.item(i)
            if not item:
                continue
            item_appid = str(item.data(Qt.ItemDataRole.UserRole) or "")
            if appid not in ("*", item_appid):
                continue
            widget = self.results_list.itemWidget(item)
            if widget and hasattr(widget, "update_ratings"):
                try:
                    if sip and sip.isdeleted(widget):
                        continue
                    widget._is_fetching_proton = False
                    widget.update_ratings()
                except Exception as e:
                    logger.debug(f"[FetchManifest] Could not update rating for {item_appid}: {e}")

    def accept(self):
        from core.ratings import unsubscribe_ratings
        unsubscribe_ratings(self._on_rating_updated)
        if hasattr(self, "_origins_movie") and self._origins_movie:
            self._origins_movie.stop()
            self._origins_movie = None
        if hasattr(self, "_placeholder_timer") and self._placeholder_timer:
            self._placeholder_timer.stop()
        self._stop_active_image_fetchers()
        super().accept()

    def reject(self):
        from core.ratings import unsubscribe_ratings
        unsubscribe_ratings(self._on_rating_updated)
        if hasattr(self, "_origins_movie") and self._origins_movie:
            self._origins_movie.stop()
            self._origins_movie = None
        if hasattr(self, "_placeholder_timer") and self._placeholder_timer:
            self._placeholder_timer.stop()
        self._stop_active_image_fetchers()
        super().reject()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # If results list has focus or selection, open/download that item
            if self.results_list.hasFocus() or (self.results_list.currentItem() and not self.search_input.hasFocus()):
                cur = self.results_list.currentItem()
                if cur:
                    self.on_item_double_clicked(cur)
                    event.accept()
                    return
            # If search input has focus, trigger explicit search without closing dialog
            if self.search_input.hasFocus():
                self.on_search()
                event.accept()
                return
            event.accept()
            return
        elif event.key() == Qt.Key.Key_Escape:
            self.reject()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        from core.ratings import unsubscribe_ratings
        unsubscribe_ratings(self._on_rating_updated)
        # The parse thread is stopped cooperatively, so it can still emit
        # progress ticks after the dialog is gone. Mark it closed so those
        # callbacks never rebuild the overlay we just dismissed.
        self._closing = True
        self._dismiss_loading_overlay()
        if hasattr(self, "_origins_movie") and self._origins_movie:
            self._origins_movie.stop()
            self._origins_movie = None
        if hasattr(self, "_placeholder_timer") and self._placeholder_timer:
            self._placeholder_timer.stop()
        if hasattr(self, "_live_search_timer") and self._live_search_timer:
            self._live_search_timer.stop()
        self._stop_active_image_fetchers()

        for runner_name in ("search_task_runner", "status_task_runner", "task_runner", "_parse_task_runner"):
            runner = getattr(self, runner_name, None)
            if runner:
                try:
                    runner.stop(wait_ms=100, terminate_on_timeout=False)
                except (RuntimeError, Exception) as e:
                    logger.debug(f"Error stopping {runner_name}: {e}")

        super().closeEvent(event)
