import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot, QSize
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from ui.widgets.modern_dropdown import ModernComboBox

# Re-exports for 100% backward compatibility
from ui.dialogs.library.widgets import (
    format_game_display_name,
    format_size,
    search_icon_pixmap,
    ElidedLabel,
    BlurredHeaderWidget,
    GameItemWidget,
    GameTileWidget,
    GameCompactWidget,
)
from ui.dialogs.library.scanner import LibraryScannerMixin
from ui.dialogs.library.filter_sort import LibraryFilterSortMixin
from ui.dialogs.library.image_loader import LibraryImageLoaderMixin
from ui.dialogs.library.actions import LibraryActionsMixin
from ui.dialogs.library.tab_bar import (
    LibraryTabBar,
    TAB_ACCELA,
    TAB_ATOM,
    TAB_STEAM,
)
from ui.dialogs.library.steam_tab_cache import load_steam_cache, save_steam_cache
from ui.dialogs.library.acf_scanner import scan_acf_files

logger = logging.getLogger(__name__)


class GameLibraryDialog(
    QDialog,
    LibraryScannerMixin,
    LibraryFilterSortMixin,
    LibraryImageLoaderMixin,
    LibraryActionsMixin,
):
    """Dialog to display and manage the game library."""

    goldberg_check_complete = pyqtSignal(bool)  # is_applied
    manifest_download_complete = pyqtSignal(str, str, dict)  # fpath, error, game_data
    uninstall_complete = pyqtSignal(bool, str)  # success, error_message
    zip_parse_complete = pyqtSignal(object, str, dict, object, object)  # parsed_data, filepath, game_data, dialog, parse_progress
    steam_scan_complete = pyqtSignal(list)  # games list

    # Backward compatible static methods
    _format_size = staticmethod(format_size)
    _is_goldberg_applied = staticmethod(LibraryActionsMixin._is_goldberg_applied)
    _wipe_sls_only = LibraryActionsMixin._wipe_sls_only
    _open_folder = staticmethod(LibraryActionsMixin._open_folder)
    _resolve_appid_by_name = staticmethod(LibraryFilterSortMixin._resolve_appid_by_name)
    _get_sort_key = staticmethod(LibraryFilterSortMixin._get_sort_key)
    _current_pinned_cache = None

    def __init__(self, main_window, show_details_for_appid=None, embedded=False):
        super().__init__(main_window)
        # Embedded pages live inside the main window (Qt.Widget, no window
        # chrome / sizing / raiser); standalone dialogs are unchanged.
        self._embedded = bool(embedded)
        self._embedded_paused = False
        self._executor_shutdown = False
        self.main_window = main_window
        self.game_manager = getattr(main_window, "game_manager", None)
        self.settings = getattr(main_window, "settings", None)
        if not self.settings:
            from utils.settings import get_settings
            self.settings = get_settings()
        self.executor = ThreadPoolExecutor(max_workers=4)

        # Load theme colors
        self.accent_color = "#a1c9fd"
        self.background_color = "#111318"

        if self.settings:
            self.accent_color = self.settings.value("accent_color", "#a1c9fd")
            self.background_color = self.settings.value("background_color", "#111318")
        self.applist_2_0_enabled = True

        # Search debounce timer (triggers fast in-place filtering)
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self._apply_search_filter)

        # State tracking
        self._active_fetchers = {}
        self._image_fetch_queue = deque()
        self._max_concurrent_fetches = 5
        self._current_fetches = 0
        self._image_cache = {}
        self._items_by_appid = {}
        self._manifest_mtimes = {}
        self._pending_image_fetches = []
        # Deferred-enrichment / chunk-stream state (owned by filter_sort):
        # the not-yet-added tail, the full sorted dataset for the current
        # generation, installed-only tab counts, and the generation whose
        # enrichment has already been applied.
        self._chunk_remaining = []
        self._sorted_dataset = []
        self._base_tab_counts = {}
        self._deferred_enrichment_gen = None
        self._prewarmed_ws_keys = None
        self._dialog_open = False
        self._refreshing = False
        self._closing = False
        self._scanning = False
        self._checking_updates = False
        self._download_progress_dialog = None
        self._uninstall_progress_dialog = None
        self._details_dialog = None

        # Multi-select state
        self._select_mode = False
        self._selected_appids: set = set()

        # Tab state
        self._active_tab = TAB_ACCELA
        self._steam_tab_games = []
        self._steam_scan_in_progress = False
        self._steam_scanned_this_session = False
        try:
            self._steam_tab_games = load_steam_cache()
        except Exception as e:
            logger.warning(f"Failed to load steam tab cache on startup: {e}")
        # Last known Steam-tab count (raw cache size until the Steam source
        # is loaded by an explicit tab switch). No Steam scan runs on open:
        # a normal open shows ASSella games only, and the ACF scan is
        # triggered by switching to the Steam tab (or an explicit rescan).
        self._steam_tab_count = len(self._steam_tab_games)

        # Search lifecycle: idle shows only the normal tab source; the first
        # non-empty query searches every source (see filter_sort). The tab
        # a search started from is remembered so clearing the query can
        # restore it exactly, and the applied flags record which dataset
        # shape the list currently holds so keystrokes can stay in-place.
        self._search_query = ""
        self._is_searching = False
        self._search_source_filter = None
        self._pre_search_tab = TAB_ACCELA
        self._applied_search_active = False
        self._applied_source_filter = None
        self._search_steam_scan_requested = False

        self._setup_window()
        self._setup_ui()
        self._connect_signals()

        if self.parent() and not self._embedded:
            from ui.dialogs.dialog_raiser import DialogRaiser
            DialogRaiser(self.parent(), self)

        # Initial Load: defer to next event tick so dialog window paints instantly
        QTimer.singleShot(0, self._refresh_game_list)

        if show_details_for_appid:
            QTimer.singleShot(0, lambda: self._show_details_for_appid(show_details_for_appid))

    def _setup_window(self) -> None:
        """Configure main window properties and styles."""
        self.setWindowTitle("Game Library")
        if getattr(self, "_embedded", False):
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.setMinimumWidth(0)
            self.setMinimumHeight(0)
        else:
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
            self.setMinimumWidth(640)
            self.setMinimumHeight(400)
            self.resize(750, 500)

        # Ink/overlay polarity follows the chosen background (same helper the
        # Game Details window uses): identical alphas on dark themes, dark
        # ink/tints instead of vanishing white on light ones.
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _ov = surface_overlay_rgb(str(self.background_color))
        _ink = get_best_foreground_color(
            str(self.background_color), dark_color="#121214", light_color="#FFFFFF"
        )
        _on_accent = get_best_foreground_color(
            str(self.accent_color), dark_color="#121214", light_color="#FFFFFF"
        )
        self._lib_ov = _ov
        self._lib_ink = _ink
        self.setStyleSheet(
            f"""
            QDialog {{ background-color: {self.background_color}; color: {_ink}; border: 1px solid rgba({_ov}, 0.15); }}

            /* Text widgets never paint a surface of their own: the row card
               behind them owns the background (embedded, the shell's global
               sheet would otherwise fill each label with the base colour). */
            QLabel {{ background: transparent; }}
            QCheckBox {{ background: transparent; }}

            QListWidget {{
                background-color: {self.background_color};
                border: none;
                padding: 10px 0px;
            }}
            QListWidget::item {{
                background-color: rgba({_ov}, 0.03);
                border: 1px solid transparent;
                border-radius: 12px;
                margin: 2px 0px;
                color: {_ink};
            }}
            QListWidget::item:hover {{
                background-color: rgba({_ov}, 0.08);
                border: 1px solid rgba({_ov}, 0.1);
            }}
            QListWidget::item:selected {{
                background-color: rgba({_ov}, 0.12);
                border: 1px solid {self.accent_color};
                color: {_ink};
            }}

            QPushButton {{
                background-color: {self.accent_color};
                color: {_on_accent};
                border: 1px solid {self.accent_color};
                padding: 6px 16px;
                border-radius: 8px;
                font-weight: bold;
            }}
            QPushButton:hover {{ background-color: rgba({_ov}, 0.18); color: {_ink}; border-color: {self.accent_color}; }}
            QPushButton:pressed {{ background-color: rgba({_ov}, 0.24); color: {_ink}; }}
            QPushButton:focus {{ border: 2px solid {self.accent_color}; }}
            QPushButton:disabled {{ background-color: rgba({_ov}, 0.08); color: rgba({_ov}, 0.38); border: 1px solid rgba({_ov}, 0.12); }}

            QLineEdit {{
                background-color: rgba({_ov}, 0.07);
                color: {_ink};
                border: 1px solid rgba({_ov}, 0.2);
                padding: 5px 12px;
                border-radius: 8px;
            }}
            QLineEdit:focus {{ border: 2px solid {self.accent_color}; }}

            QLabel[cardRole="title"] {{
                color: {_ink};
                font-size: 12pt;
                font-weight: bold;
            }}
            QLabel[cardRole="size"] {{
                color: rgba({_ov}, 0.65);
                font-size: 12px;
            }}
            QLabel[cardRole="manifest"] {{
                color: rgba({_ov}, 0.45);
                font-size: 12px;
                font-style: italic;
            }}
            QLabel[cardRole="cover"] {{
                border-top-left-radius: 11px;
                border-bottom-left-radius: 11px;
                border-top-right-radius: 0px;
                border-bottom-right-radius: 0px;
                background-color: rgba({_ov}, 0.02);
                color: {self.accent_color};
            }}
            
            QLabel[badgeRole="proton"] {{
                font-size: 10px;
                font-weight: bold;
                letter-spacing: 0.3px;
                background: transparent;
                border: none;
                padding: 0px;
            }}
            QLabel[badgeRole="proton"][protonTier="platinum"] {{
                color: #CFD8DC;
            }}
            QLabel[badgeRole="proton"][protonTier="gold"] {{
                color: #FFE082;
            }}
            QLabel[badgeRole="proton"][protonTier="silver"] {{
                color: #B0BEC5;
            }}
            QLabel[badgeRole="proton"][protonTier="bronze"] {{
                color: #FFAB91;
            }}
            QLabel[badgeRole="proton"][protonTier="borked"] {{
                color: #EF9A9A;
            }}
            QLabel[badgeRole="proton"][protonTier="native"] {{
                color: #A5D6A7;
            }}
        """
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "settings") and self.settings:
            self.accent_color = self.settings.value("accent_color", getattr(self, "accent_color", "#a1c9fd"))

    def update_style(self) -> None:
        """Update colors and icons when theme or accent color changes."""
        if hasattr(self, "settings") and self.settings:
            self.accent_color = self.settings.value("accent_color", getattr(self, "accent_color", "#a1c9fd"))
            self.background_color = self.settings.value("background_color", getattr(self, "background_color", "#000000"))
        self._setup_style()

    def _show_sort_menu(self) -> None:
        """Show the sort options in the shared dropdown popup."""
        from ui.widgets.modern_dropdown import ModernPopup, PopupEntry

        button = getattr(self, "sort_button", None)
        if not button or not hasattr(self, "sort_combo"):
            return
        current = self.sort_combo.currentIndex()
        entries = [
            PopupEntry(text=self.sort_combo.itemText(i), checked=(i == current), payload=i)
            for i in range(self.sort_combo.count())
        ]
        popup = ModernPopup(
            self,
            entries,
            accent_color=self.accent_color,
            on_selected=lambda idx: self._on_sort_menu_item_selected(idx, self.sort_combo.itemText(idx)),
            filter_threshold=0,
        )
        popup.show_at(button, min_width=200)

    def _on_sort_menu_item_selected(self, index: int, label: str) -> None:
        if hasattr(self, "sort_combo"):
            self.sort_combo.setCurrentIndex(index)
        if hasattr(self, "sort_button"):
            self.sort_button.setText(f"{label} ▾")
            self.sort_button.setToolTip(f"Sort by: {label}")



    def _setup_ui(self) -> None:
        """Create and arrange UI elements."""
        window_layout = QVBoxLayout(self)
        window_layout.setContentsMargins(0, 0, 0, 0)
        window_layout.setSpacing(0)

        from ui.dialog_titlebar import DialogTitleBar
        self.title_bar = DialogTitleBar(self, title="Game Library", can_minimize=True, can_maximize=True)
        if getattr(self, "_embedded", False):
            # The main window shell owns the chrome when embedded.
            self.title_bar.hide()
        else:
            window_layout.addWidget(self.title_bar)

        content_widget = QWidget()
        layout = QVBoxLayout(content_widget)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(12)
        window_layout.addWidget(content_widget, 1)

        # Hidden compatibility controls for the scanner mixin (it sets
        # text/enabled on these). The visible entry points live in the
        # toolbar overflow menu below; these are never laid out.
        self.scan_button = QPushButton("Scan Libraries")
        self.scan_button.clicked.connect(self._scan_for_games)
        self.scan_imports_button = QPushButton("Scan for LUA")
        self.scan_imports_button.clicked.connect(self._on_scan_imports_clicked)

        self.sort_combo = ModernComboBox()
        self.sort_combo.addItem("Pinned First", "pinned_first")
        self.sort_combo.addItem("Recently Installed", "recently_installed")
        self.sort_combo.addItem("Has Update First", "update_first")
        self.sort_combo.addItem("DLC Only First", "dlc_only_first")
        self.sort_combo.addItem("Name (A-Z)", "name_asc")
        self.sort_combo.addItem("Name (Z-A)", "name_desc")
        self.sort_combo.addItem("Size (Smallest)", "size_asc")
        self.sort_combo.addItem("Size (Largest)", "size_desc")
        self.sort_combo.addItem("AppID", "appid")

        # Load last saved sort option
        if self.settings:
            saved_sort = self.settings.value("library_sort_option", "pinned_first", type=str)
            idx = self.sort_combo.findData(saved_sort)
            if idx != -1:
                self.sort_combo.setCurrentIndex(idx)

        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)

        _ov = getattr(self, "_lib_ov", "255, 255, 255")
        _ink = getattr(self, "_lib_ink", "#FFFFFF")

        # --- Floating-inset search on its own top row, source filters below ---
        # The search island sits in normal layout flow (no floating widgets to
        # misplace on resize); its inset card styling is what makes it read as
        # detached. It is the only expanding element, so at narrow widths it
        # shrinks first. Row two holds the source buttons (tabs when idle,
        # toggle filters while searching) plus sort/select/overflow.
        self.search_island = QWidget()
        self.search_island.setObjectName("LibrarySearchIsland")
        self.search_island.setStyleSheet(
            f"""
            QWidget#LibrarySearchIsland {{
                background-color: rgba({_ov}, 0.06);
                border: 1px solid rgba({_ov}, 0.14);
                border-radius: 10px;
            }}
            """
        )
        search_layout = QHBoxLayout(self.search_island)
        search_layout.setContentsMargins(12, 2, 6, 2)
        search_layout.setSpacing(6)

        _bg_ink = QColor(self.background_color)
        _fg_ink = QColor(_ink)
        _muted_ink = QColor(
            round(_bg_ink.red() + (_fg_ink.red() - _bg_ink.red()) * 0.55),
            round(_bg_ink.green() + (_fg_ink.green() - _bg_ink.green()) * 0.55),
            round(_bg_ink.blue() + (_fg_ink.blue() - _bg_ink.blue()) * 0.55),
        ).name()
        _search_icon = QLabel()
        _search_icon.setObjectName("LibrarySearchIcon")
        _search_icon.setFixedSize(16, 16)
        _search_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _search_icon.setPixmap(search_icon_pixmap(_muted_ink, 16))
        _search_icon.setStyleSheet("background: transparent; border: none; padding: 0px;")
        search_layout.addWidget(_search_icon)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search all sources...")
        self.search_input.setFixedHeight(34)
        self.search_input.setMinimumWidth(90)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setAccessibleName("Search games in all sources")
        self.search_input.setToolTip("Search ASSella, AT0-M and Steam games")
        self.search_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        _input_palette = self.search_input.palette()
        _input_palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(_muted_ink))
        self.search_input.setPalette(_input_palette)
        self.search_input.setStyleSheet(
            f"""
            QLineEdit {{
                background-color: transparent;
                color: {_ink};
                border: none;
                border-bottom: 2px solid transparent;
                padding: 0px 4px;
                font-family: "Segoe UI", "Noto Sans", sans-serif;
                font-size: 13px;
                font-weight: 400;
                letter-spacing: 0.3px;
            }}
            QLineEdit:focus {{
                border-bottom: 2px solid {self.accent_color};
            }}
            QLineEdit QToolButton {{
                background: transparent;
                border: none;
            }}
            """
        )
        self.search_input.textChanged.connect(self._on_search_changed)
        search_layout.addWidget(self.search_input, 1)
        layout.addWidget(self.search_island)

        # Second row: source buttons | stretch | sort | select | overflow.
        toolbar_layout = QHBoxLayout()
        toolbar_layout.setContentsMargins(0, 0, 0, 0)
        toolbar_layout.setSpacing(8)

        self.tab_bar = LibraryTabBar(accent_color=self.accent_color, parent=self)
        self.tab_bar.current_tab_changed.connect(self._on_tab_changed)
        self.tab_bar.source_filter_changed.connect(self._on_search_source_filter_changed)
        toolbar_layout.addWidget(self.tab_bar)
        toolbar_layout.addStretch(1)

        _toolbar_btn_style = f"""
            QPushButton {{
                background-color: transparent;
                color: rgba({_ov}, 0.78);
                border: none;
                border-bottom: 2px solid transparent;
                border-radius: 0px;
                padding: 4px 10px;
                font-family: "Segoe UI", "Noto Sans", sans-serif;
                font-size: 12px;
                font-weight: 400;
                letter-spacing: 0.3px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.08);
                color: {_ink};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.14);
                color: {_ink};
            }}
            QPushButton:focus {{
                border-bottom: 2px solid rgba({_ov}, 0.45);
                color: {_ink};
            }}
            QPushButton:checked {{
                background-color: transparent;
                color: {_ink};
                border-bottom: 2px solid {self.accent_color};
                font-weight: 600;
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.05);
                color: rgba({_ov}, 0.38);
            }}
            """

        # Compact sort button: current option visible, "Sort by:" in the tooltip.
        saved_label = self.sort_combo.currentText() or "Pinned First"
        self.sort_button = QPushButton(f"{saved_label} ▾")
        self.sort_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sort_button.setFixedHeight(30)
        self.sort_button.setToolTip(f"Sort by: {saved_label}")
        self.sort_button.setStyleSheet(_toolbar_btn_style)
        self.sort_button.clicked.connect(self._show_sort_menu)
        toolbar_layout.addWidget(self.sort_button)

        self.select_mode_button = QPushButton("Select")
        self.select_mode_button.setCheckable(True)
        self.select_mode_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_mode_button.setFixedHeight(30)
        self.select_mode_button.setToolTip("Select games for bulk actions")
        self.select_mode_button.setStyleSheet(_toolbar_btn_style)
        self.select_mode_button.clicked.connect(self._toggle_select_mode)
        toolbar_layout.addWidget(self.select_mode_button)

        self.overflow_button = QPushButton("⋮")
        self.options_button = self.overflow_button
        self.overflow_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.overflow_button.setFixedHeight(30)
        self.overflow_button.setMinimumWidth(34)
        self.overflow_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.overflow_button.setToolTip("More options")
        self.overflow_button.setStyleSheet(_toolbar_btn_style)
        self.overflow_button.clicked.connect(self._show_options_menu)
        toolbar_layout.addWidget(self.overflow_button)

        layout.addLayout(toolbar_layout)

        # --- Contextual bulk actions: in-flow bar, visible only on selection ---
        self.selection_bar = QWidget()
        self.selection_bar.setObjectName("SelectionBar")
        self.bulk_bar = self.selection_bar
        bulk_layout = QHBoxLayout(self.selection_bar)
        bulk_layout.setContentsMargins(0, 0, 0, 0)
        bulk_layout.setSpacing(8)

        self.selection_count_label = QLabel("0 selected")
        self.selection_count_label.setStyleSheet("font-weight: 600;")
        bulk_layout.addWidget(self.selection_count_label)
        bulk_layout.addStretch(1)

        self.btn_select_all = QPushButton("Select All")
        self.btn_select_all.clicked.connect(self._on_select_all_action_clicked)
        bulk_layout.addWidget(self.btn_select_all)

        self.btn_move_atom = QPushButton("Move to AT0-M")
        self.btn_move_atom.clicked.connect(self._on_move_to_atom_action_clicked)
        bulk_layout.addWidget(self.btn_move_atom)

        self.btn_update = QPushButton("Update Selected")
        self.btn_update.clicked.connect(self._on_update_action_clicked)
        bulk_layout.addWidget(self.btn_update)

        self.btn_uninstall = QPushButton("Uninstall Selected")
        self.btn_uninstall.clicked.connect(self._on_uninstall_action_clicked)
        bulk_layout.addWidget(self.btn_uninstall)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.clicked.connect(self._on_clear_selection_clicked)
        bulk_layout.addWidget(self.btn_clear)

        self.btn_done_selection = QPushButton("Done")
        self.btn_done_selection.clicked.connect(lambda: self._toggle_select_mode(False))
        bulk_layout.addWidget(self.btn_done_selection)

        self.selection_bar.setStyleSheet(
            f"""
            QWidget#SelectionBar QPushButton {{
                background-color: rgba({_ov}, 0.07);
                color: {_ink};
                border: 1px solid rgba({_ov}, 0.15);
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QWidget#SelectionBar QPushButton:hover {{
                background-color: rgba({_ov}, 0.14);
                border-color: {self.accent_color};
            }}
            QWidget#SelectionBar QPushButton:focus {{
                border: 2px solid {self.accent_color};
            }}
            QWidget#SelectionBar QPushButton:disabled {{
                background-color: rgba({_ov}, 0.04);
                color: rgba({_ov}, 0.38);
                border-color: rgba({_ov}, 0.08);
            }}
            """
        )
        self.selection_bar.setVisible(False)
        layout.addWidget(self.selection_bar)

        # --- Games List ---
        self.games_list = QListWidget()
        self.games_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.games_list.setSpacing(2)
        layout.addWidget(self.games_list)

        # The floating options button is gone; kept as None for any caller
        # that still probes for it (all such probes are truthiness-guarded).
        self.selection_fab = None
        self.fab_menu_container = None

        # --- Status Footer (omitted from layout to maximize space for games list) ---
        self.info_label = QLabel("Found 0 installed Steam games")
        self.info_label.setVisible(False)

    def _connect_signals(self) -> None:
        """Connect GameManager and local signals."""
        from core.ratings import subscribe_ratings
        subscribe_ratings(self._on_rating_updated)

        if not self.game_manager:
            return

        self.game_manager.scan_complete.connect(
            self._on_scan_complete, Qt.ConnectionType.UniqueConnection
        )
        self.game_manager.library_updated.connect(
            self._refresh_game_list, Qt.ConnectionType.UniqueConnection
        )
        self.game_manager.game_update_status_changed.connect(
            self._on_game_update_status_changed, Qt.ConnectionType.UniqueConnection
        )
        self.game_manager.all_updates_checked.connect(
            self._on_all_updates_checked, Qt.ConnectionType.UniqueConnection
        )

        self.games_list.itemClicked.connect(self._on_item_selected)
        self.games_list.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.games_list.customContextMenuRequested.connect(self._show_games_list_context_menu)
        self.goldberg_check_complete.connect(self._on_goldberg_check_complete)
        self.manifest_download_complete.connect(self._on_manifest_download_complete)
        self.uninstall_complete.connect(self._on_uninstall_complete)
        self.zip_parse_complete.connect(self._on_zip_parse_complete)
        self.steam_scan_complete.connect(self._on_steam_scan_complete)

    @pyqtSlot(object)
    def _run_on_main_thread(self, fn) -> None:
        """Slot to execute a callable on the main thread (used by background threads)."""
        fn()

    def _on_tab_changed(self, tab: str) -> None:
        # While searching, a tab-bar change narrows the search instead of
        # switching the normal source (the island toggles normally report
        # through source_filter_changed; this covers programmatic calls).
        if getattr(self, "_is_searching", False) or (
            hasattr(self, "search_input")
            and self.search_input.text().strip()
        ):
            self._on_search_source_filter_changed(tab)
            return
        self._active_tab = tab
        if tab == TAB_STEAM:
            if not self._steam_scanned_this_session or not self._steam_tab_games:
                self._trigger_steam_scan()
        self._refresh_game_list()

    def _reset_to_default_tab(self) -> None:
        """Land on the ASSella source (normal fresh openings only).

        Downloads Back resumes via _resume_embedded without calling this,
        so a Steam visit interrupted by Downloads keeps its source.
        A stale search from a previous visit is cleared first so the
        fresh ASSella landing is not secretly filtered.
        """
        self._active_tab = TAB_ACCELA
        self._pre_search_tab = TAB_ACCELA
        search_input = getattr(self, "search_input", None)
        if search_input is not None and search_input.text():
            search_input.setText("")
        self._is_searching = False
        self._search_source_filter = None
        tab_bar = getattr(self, "tab_bar", None)
        if tab_bar is not None:
            tab_bar.set_search_mode(False)
            tab_bar.set_current_tab(TAB_ACCELA)

    def _trigger_steam_scan(self) -> None:
        if getattr(self, "_steam_scan_in_progress", False) or getattr(self, "_closing", False):
            return
        self._steam_scan_in_progress = True
        if hasattr(self, "tab_bar"):
            self.tab_bar.set_scanning(TAB_STEAM, True)
        if getattr(self, "_active_tab", "") == TAB_STEAM and not self._steam_tab_games:
            self.info_label.setText("Scanning Steam libraries for installed games... Please wait.")
        self.executor.submit(self._bg_scan_steam_games)

    def _bg_scan_steam_games(self) -> None:
        try:
            games = scan_acf_files()
            if games:
                save_steam_cache(games)
            self._steam_scanned_this_session = True
            # Safely emit cross-thread signal to GUI thread
            self.steam_scan_complete.emit(games)
        except Exception as e:
            logger.error(f"[GameLibrary] Steam ACF scan error: {e}")
            self.steam_scan_complete.emit([])

    def _on_steam_scan_complete(self, games: list) -> None:
        self._steam_scan_in_progress = False
        if games:
            self._steam_tab_games = games
            self._steam_tab_count = len(games)
            self._steam_scanned_this_session = True
        if getattr(self, "_embedded_paused", False) or getattr(self, "_closing", False):
            # Hidden (embedded page paused): retain the scan data only --
            # no tab-bar/list updates until resume refreshes from it.
            return
        if hasattr(self, "tab_bar"):
            self.tab_bar.set_scanning(TAB_STEAM, False)
            self.tab_bar.update_counts(steam=len(self._steam_tab_games))
        # Refresh whichever view is live: a search that asked for every
        # source, or the Steam tab itself. A scan that lands after the
        # query was cleared only updates the retained data/counts above.
        _searching = getattr(self, "_is_searching", False) or (
            hasattr(self, "search_input") and bool(self.search_input.text().strip())
        )
        if _searching or getattr(self, "_active_tab", "") == TAB_STEAM:
            self._refresh_game_list()

    def _show_game_details_dialog(self, game_data: dict) -> None:
        try:
            from ui.dialogs.gamelibrary_v2 import GameDetailsDialogV2
            dialog = GameDetailsDialogV2(self, game_data)
            self._details_dialog = dialog
            dialog.exec()
            self._details_dialog = None
        except Exception as e:
            logger.error(f"Failed to load Game Details V2: {e}", exc_info=True)

    def _show_details_for_appid(self, appid: str) -> None:
        if getattr(self, "_embedded_paused", False):
            return
        appid_str = str(appid).strip()
        game_data = None
        if self.game_manager:
            game_data = self.game_manager.get_game(appid_str)
        if not game_data:
            from utils.plugin_games import get_plugin_game
            game_data = get_plugin_game(appid_str)
        if not game_data:
            # Fallback to local SQLite DatabaseManager & history cache for uninstalled games
            try:
                from managers.db_manager import DatabaseManager
                db_info = DatabaseManager().get_app_info(appid_str, bypass_expiration=True)
                if db_info and isinstance(db_info, dict):
                    game_data = {
                        "appid": appid_str,
                        "game_name": db_info.get("name") or f"App {appid_str}",
                        "header_url": db_info.get("header_url"),
                        "installdir": db_info.get("installdir", ""),
                        "depots": db_info.get("depots", {}),
                        "buildid": db_info.get("buildid", ""),
                        "branches": db_info.get("branches", {}),
                        "is_installed": False,
                        "installed": False,
                        "install_path": None,
                        "source": "database",
                    }
            except Exception as e:
                logger.debug(f"[GameLibrary] Database lookup fallback for {appid_str}: {e}")

        if not game_data:
            # Check recent history cache for game name
            try:
                from utils.history_cache import get_history_cache
                for h_entry in get_history_cache().get_history():
                    if str(h_entry.get("appid")) == appid_str:
                        game_data = {
                            "appid": appid_str,
                            "game_name": h_entry.get("game_name") or f"App {appid_str}",
                            "is_installed": False,
                            "installed": False,
                            "install_path": None,
                            "source": "history",
                        }
                        break
            except Exception as e:
                logger.debug(f"[GameLibrary] History lookup fallback for {appid_str}: {e}")

        if not game_data:
            game_data = {"appid": appid_str, "game_name": f"App {appid_str}", "is_installed": False, "installed": False}

        # Hydrate install_path/library_path/source when opened from Recent, DB, or an
        # in-memory record created without a full library scan. This also revalidates
        # an existing path, so a stale row cannot point Game Details (or Verify) at a
        # library root or another game's folder.
        if isinstance(game_data, dict):
            try:
                from utils.game_modes import resolve_installed_game_location

                resolved = resolve_installed_game_location(appid_str, game_data)
                if resolved:
                    game_data = dict(game_data)
                    for key, val in resolved.items():
                        if val is not None and (key not in game_data or not game_data.get(key) or key in ("is_installed", "installed", "install_path", "library_path", "source")):
                            game_data[key] = val
                elif game_data.get("install_path") or game_data.get("is_installed"):
                    game_data = dict(game_data)
                    for key in (
                        "install_path",
                        "install_dir",
                        "library_path",
                        "appmanifest_path",
                        "accela_marker_path",
                        "depot_downloader_path",
                        "is_standalone",
                        "is_accela_install",
                    ):
                        game_data.pop(key, None)
                    game_data["is_installed"] = False
                    game_data["installed"] = False
            except Exception as e:
                logger.debug(f"[GameLibrary] Could not resolve install path for {appid_str}: {e}")

        self._show_game_details_dialog(game_data)

    def _on_rating_updated(self, appid: str = "*") -> None:
        """Refresh rating badge for a specific appid (or all items if '*')."""
        if getattr(self, "_closing", False) or not hasattr(self, "games_list"):
            return

        if appid and appid != "*":
            entry = self._items_by_appid.get(str(appid))
            if entry:
                widget = entry[1] if isinstance(entry, tuple) else self.games_list.itemWidget(entry)
                if widget and hasattr(widget, "update_proton_badge"):
                    try:
                        widget.update_proton_badge()
                    except Exception as e:
                        logger.debug(f"[GameLibrary] Could not update proton badge for {appid}: {e}")
                return

        # Fallback for bulk updates ("*") or if _items_by_appid wasn't populated for this item
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            if not item:
                continue
            widget = self.games_list.itemWidget(item)
            if not widget:
                continue
            if appid in ("*", None) or str(getattr(widget, "appid", "")) == str(appid):
                try:
                    if hasattr(widget, "update_denuvo_badge"):
                        widget.update_denuvo_badge()
                    if hasattr(widget, "update_proton_badge"):
                        widget.update_proton_badge()
                except Exception as e:
                    logger.debug(f"[GameLibrary] Could not update badges for item {i}: {e}")

    def _pause_for_embedded_hide(self) -> None:
        """Leaving the embedded page: stop fetchers/executor, keep the widget."""
        if getattr(self, "_embedded_paused", False):
            return
        self._embedded_paused = True
        self._closing = True
        from core.ratings import unsubscribe_ratings
        unsubscribe_ratings(self._on_rating_updated)
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        search_timer = getattr(self, "search_timer", None)
        if search_timer is not None:
            search_timer.stop()
        for fetcher in list(self._active_fetchers.values()):
            try:
                fetcher.stop()
            except Exception:
                pass
        self._active_fetchers.clear()
        self.executor.shutdown(wait=False)
        self._executor_shutdown = True

    def _resume_embedded(self) -> None:
        """Returning to the embedded page: fresh executor/subscription/refresh."""
        if not getattr(self, "_embedded_paused", False):
            return
        self._embedded_paused = False
        self._closing = False
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        if getattr(self, "_executor_shutdown", False):
            self.executor = ThreadPoolExecutor(max_workers=4)
            self._executor_shutdown = False
        from core.ratings import subscribe_ratings
        subscribe_ratings(self._on_rating_updated)
        tab_bar = getattr(self, "tab_bar", None)
        if tab_bar is not None:
            tab_bar.set_scanning(TAB_STEAM, False)
        QTimer.singleShot(0, self._refresh_game_list)

    def _show_home_from_embedded(self) -> bool:
        """Embedded Esc/close means "go Home" in the hosting main window."""
        if not getattr(self, "_embedded", False) or getattr(self, "_embedded_paused", False):
            return False
        mw = getattr(self, "main_window", None)
        if mw is None or not hasattr(mw, "show_home"):
            return False
        if getattr(mw, "_shell_transitioning", False) or getattr(mw, "_shell_shutting_down", False):
            return False
        mw.show_home()
        return True

    def reject(self) -> None:
        """Esc: embedded pages go Home; standalone keeps QDialog behaviour."""
        if self._show_home_from_embedded():
            return
        super().reject()

    def closeEvent(self, event) -> None:
        """Cleanup resources on close."""
        if getattr(self, "_embedded", False) and self._show_home_from_embedded():
            event.accept()
            return
        self._pause_for_embedded_hide()
        super().closeEvent(event)
