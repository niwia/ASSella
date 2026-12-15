import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Optional, List, Dict, Any

from PyQt6.QtCore import Qt, pyqtSignal, QEvent, QTimer
from PyQt6.QtGui import QPixmap, QIcon, QColor
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QCheckBox,
    QFrame,
    QApplication,
    QSizePolicy,
    QWidget,
)
from ui.widgets.modern_dropdown import ModernComboBox
from ui.dialogs.themed_message_box import ThemedMessageBox

from ui.dialogs.depotselection import format_size
from ui.dialogs.depot_selection import storage_targets
from ui.dialogs.depot_selection.dump_runner import ManifestDumpRunner
from ui.dialogs.depot_selection.manifest_dump import (
    ManifestDumpError,
    discard_keys_file,
    prepare_manifest_dump,
)
from ui.dialogs.depot_selection.operations import operation_label
from utils.image_fetcher import ImageFetcher
from utils.logger import logger


class SingleDepotSelectionDialog(QDialog):
    """A sleek, compact download configuration dialog for games with only a single depot.
    
    Eliminates the large multi-depot table and dead space, presenting a tight card layout
    with depot details, selective file downloads, and storage library selection.
    """

    _depots_enriched_signal = pyqtSignal(dict)

    def __init__(
        self,
        app_id,
        game_name,
        depots,
        header_url=None,
        parent=None,
        selected_depots=None,
        show_storage=True,
        is_single_depot=True,
        missing_hubcap_depots=None,
        missing_depots_info=None,
        library_path=None,
        refetched_depots=None,
        branch="public",
        branches=None,
        current_build_id="",
        lock_storage=False,
        require_proxy: bool = False,
        manifest_targets=None,
        operation=None,
        **kwargs,
    ):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self._depots_enriched_signal.connect(self._on_depots_enriched)
        # Contextual operation resolved before any UI is built (default Download).
        self._operation = operation if operation is not None else kwargs.get("operation")
        self._operation_label = operation_label(self._operation)
        self.setWindowTitle(f"Select Depots to {self._operation_label}")

        self.app_id = str(app_id)
        self.game_name = game_name or "Unknown Game"
        self.depots = {str(k): v for k, v in (depots or {}).items() if str(k) != str(app_id)}
        self.header_url = header_url
        self.selected_files: List[str] = []
        self.show_storage = show_storage
        self.is_single_depot = True
        self.preferred_library_path = library_path
        self.lock_storage = lock_storage or kwargs.get("lock_storage", False)
        # Immutable job policy (bool only, never a URL), established before
        # any builder/network start below.
        self._require_proxy = bool(require_proxy or kwargs.get("require_proxy", False))
        from ui.dialogs.depot_selection._mixins.branch_build import (
            _normalize_manifest_targets,
        )

        self._manifest_targets = _normalize_manifest_targets(
            manifest_targets or kwargs.get("manifest_targets"), branch
        )
        # Canonical snapshot require joins the ctor flag (OR, never weaken).
        self._require_proxy = bool(
            self._require_proxy or (self._manifest_targets or {}).get("require_proxy")
        )
        self._accepted_selection = None
        self._pending_accepted_selection = None
        self.refetched_depots = [str(d) for d in (refetched_depots or []) if str(d).strip()]
        self.selected_storage_path: Optional[str] = None

        if isinstance(missing_hubcap_depots, dict):
            if not missing_depots_info:
                missing_depots_info = missing_hubcap_depots
            self.missing_hubcap_depots = [str(d) for d in missing_hubcap_depots.keys() if str(d).strip()]
        else:
            self.missing_hubcap_depots = [str(d) for d in (missing_hubcap_depots or []) if str(d).strip()]

        self.missing_depots_info = dict(missing_depots_info or {})
        self.is_bundle_stale = bool(kwargs.get("is_bundle_stale", False))
        self.stale_depots = list(kwargs.get("stale_depots", []))

        # Load accent color & settings
        try:
            from utils.settings import get_settings
            self._settings = get_settings()
            self.accent_color = self._settings.value("accent_color", "#C06C84", type=str)
        except Exception:
            self._settings = None
            self.accent_color = "#C06C84"

        # Check for cached thumbnail color to apply on first paint immediately
        try:
            from utils.settings import get_settings
            s = getattr(self, "_settings", None) or get_settings()
            if not s.value("enable_adaptive_game_theming", False, type=bool):
                raise ValueError("Adaptive game theming disabled")
            from utils.color_utils import get_cached_thumbnail_color
            cached_col = get_cached_thumbnail_color(str(self.app_id))
            if cached_col and cached_col.isValid():
                self._ambient_color = cached_col
                self.accent_color = cached_col.name()
        except Exception:
            pass

        # Resolve the single depot ID and metadata
        if self.depots:
            from ui.dialogs.depot_selection.rules import get_effective_single_depot
            self.single_depot_id, self.single_depot_data = get_effective_single_depot(self.depots, self.app_id)
            if not isinstance(self.single_depot_data, dict):
                self.single_depot_data = {}
        else:
            self.single_depot_id = self.app_id
            self.single_depot_data = {}

        from ui.dialogs.depot_selection._mixins.branch_build import (
            _capture_public_baseline,
        )

        self._baseline_public_targets = _capture_public_baseline(
            self.depots
            if getattr(self, "depots", None)
            else {str(self.single_depot_id): self.single_depot_data},
            self.app_id,
        )
        self.branch = str(branch or "public")
        self.branches = dict(branches or {"public": {}})
        self.branches.setdefault(self.branch, {})
        self.current_build_id = str(current_build_id or self.single_depot_data.get("buildid") or "").strip()
        if not self.current_build_id and not self.is_bundle_stale and not (
            getattr(self, "_require_proxy", False)
            and getattr(self, "_manifest_targets", None) is not None
            and not self._manifest_targets.get("build_id")
        ):
            self.current_build_id = self._resolve_local_buildid()
        self._selected_build_id = self.current_build_id
        if self.is_bundle_stale and not self.current_build_id:
            self._try_resolve_historical_buildid_async()
        self._is_build_pinned = bool((getattr(self, "_manifest_targets", None) or {}).get("pinned"))
        self._manifest_overrides: Dict[str, str] = {}

        # Determine pre-checked state
        if selected_depots is not None:
            pre_selected_set = {str(d) for d in selected_depots}
            self._is_pre_checked = str(self.single_depot_id) in pre_selected_set
        else:
            self._is_pre_checked = True

        # Pre-apply any cached enrichments from database
        try:
            from managers.db_manager import DatabaseManager
            db = DatabaseManager()
            cached_enrichments = db.get_depot_enrichments(str(self.app_id))
            if cached_enrichments:
                self._apply_depot_enrichments(cached_enrichments)
        except Exception as e:
            logger.debug(f"[SingleDepot] Could not load cached enrichments: {e}")

        self._build_ui()

        # Start header image fetch
        self._fetch_header_image(self.app_id)

        # Async enrichment if generic or missing size
        needs_enrichment = (
            (not self.single_depot_data.get("size") and not self.single_depot_data.get("size_str"))
            or re.match(r"^(?:\[.*?\]\s*)?(?:Depot|DLC)\s+\d+$", str(self.single_depot_data.get("desc") or "").strip(), re.IGNORECASE)
            or not str(self.single_depot_data.get("desc") or "").strip()
        )
        if needs_enrichment and self.app_id not in ("0", "N/A", "unknown"):
            self._start_enrichment_async()

    def _build_ui(self):
        self.setMinimumWidth(520)
        self.setMaximumWidth(580)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.Dialog)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setStyleSheet("""
            QDialog {
                background-color: #12131a;
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.15);
            }
        """)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        from ui.dialog_titlebar import DialogTitleBar
        self.title_bar = DialogTitleBar(
            self,
            title=f"Select Depots to {self._operation_label}",
            can_minimize=True,
            can_maximize=False,
            use_power_close=True,
        )
        root_layout.addWidget(self.title_bar)

        content_widget = QWidget()
        main_layout = QVBoxLayout(content_widget)
        main_layout.setContentsMargins(14, 12, 14, 14)
        main_layout.setSpacing(10)
        root_layout.addWidget(content_widget, 1)

        # --- 1. Header Row ---
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 2)
        header_layout.setSpacing(12)

        # Banner Thumbnail
        self.header_label = QLabel()
        self.header_label.setFixedSize(110, 52)
        self.header_label.setScaledContents(True)
        self.header_label.setStyleSheet("background-color: rgba(255, 255, 255, 0.04); border-radius: 6px;")
        header_layout.addWidget(self.header_label)

        # Title & Subtitle
        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)

        title_hlayout = QHBoxLayout()
        title_hlayout.setSpacing(6)
        title_hlayout.setContentsMargins(0, 0, 0, 0)

        clean_name = str(self.game_name)
        if self.app_id and f"({self.app_id})" in clean_name:
            clean_name = clean_name.replace(f"({self.app_id})", "").strip()

        self.title_label = QLabel(clean_name)
        self.title_label.setStyleSheet("font-size: 12pt; font-weight: bold; color: #FFFFFF;")
        title_hlayout.addWidget(self.title_label)

        if self.app_id and str(self.app_id) not in ("0", "unknown", "None", ""):
            aid_str = str(self.app_id).strip()
            self.appid_btn = QPushButton(f"({aid_str})")
            self.appid_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.appid_btn.setToolTip(f"Click to copy AppID ({aid_str})")
            self.appid_btn.setStyleSheet("""
                QPushButton {
                    background: transparent;
                    border: none;
                    color: rgba(255, 255, 255, 0.55);
                    font-style: italic;
                    font-size: 11pt;
                    padding: 0px 2px;
                    text-align: left;
                }
                QPushButton:hover {
                    color: #FFFFFF;
                    text-decoration: underline;
                }
                QPushButton:pressed {
                    color: #4CAF50;
                }
            """)

            def _copy_appid_single():
                from PyQt6.QtWidgets import QApplication, QToolTip
                from PyQt6.QtCore import QRect
                QApplication.clipboard().setText(aid_str)
                pos = self.appid_btn.mapToGlobal(self.appid_btn.rect().bottomLeft())
                QToolTip.showText(pos, f"✓ Copied AppID: {aid_str}", self.appid_btn, QRect(), 2000)

            self.appid_btn.clicked.connect(_copy_appid_single)
            title_hlayout.addWidget(self.appid_btn)

        title_hlayout.addStretch()
        title_layout.addLayout(title_hlayout)

        # --- Branch & Builds Row ---
        controls_row = QHBoxLayout()
        controls_row.setSpacing(8)
        controls_row.setContentsMargins(0, 4, 0, 0)

        # Check saved branch if not explicitly given
        if not self.branch or self.branch == "public":
            try:
                from utils.settings import get_settings
                saved_b = get_settings().value(f"selected_branch/{self.app_id}", "", type=str)
                if saved_b:
                    self.branch = saved_b
            except Exception:
                pass

        branch_list = sorted(self.branches.keys(), key=lambda k: (0 if k == "public" else 1, k)) if self.branches else ["public"]
        if "public" not in branch_list:
            branch_list.insert(0, "public")
        if self.branch and self.branch not in branch_list:
            branch_list.append(self.branch)

        has_other_branches = any(b.lower() != "public" for b in branch_list)

        if has_other_branches:
            branch_lbl = QLabel("Branch:")
            branch_lbl.setStyleSheet("font-size: 8.5pt; color: rgba(255, 255, 255, 0.7);")
            controls_row.addWidget(branch_lbl)

            self.branch_combo = ModernComboBox()
            self.branch_combo.setFixedHeight(28)
            self.branch_combo.setMinimumWidth(110)
            self.branch_combo.addItems(branch_list)
            self.branch_combo.currentTextChanged.connect(self._on_branch_changed)
            if self.branch in branch_list:
                self.branch_combo.setCurrentText(self.branch)
            controls_row.addWidget(self.branch_combo)
        else:
            self.branch_combo = None
            self.branch_btn = QPushButton(f"Branch: {self.branch or 'public'}")
            self.branch_btn.setFixedHeight(28)
            self.branch_btn.setMinimumWidth(110)
            self.branch_btn.setEnabled(False)
            self.branch_btn.setToolTip("No alternative branches available")
            hex_c = self.accent_color.lstrip('#')
            try:
                ar, ag, ab = int(hex_c[0:2], 16), int(hex_c[2:4], 16), int(hex_c[4:6], 16)
            except Exception:
                ar, ag, ab = 192, 108, 132
            self.branch_btn.setStyleSheet(f"""
                QPushButton, QPushButton:disabled {{
                    background-color: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba({ar}, {ag}, {ab}, 0.35);
                    border-radius: 6px;
                    color: rgba(255, 255, 255, 0.85);
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 12px;
                }}
            """)
            controls_row.addWidget(self.branch_btn)

        controls_row.addSpacing(4)

        if self.is_bundle_stale:
            display_bid = f"Build: {self.current_build_id} (Older)" if self.current_build_id else "Older Build"
            tooltip_bid = (
                f"Manifests in this package are older than the latest release on branch '{self.branch}'.\n"
                "Click to switch builds or view build details."
            )
        else:
            display_bid = f"Build: {self.current_build_id}" if self.current_build_id else "Build: Latest"
            tooltip_bid = f"Build ID: {self.current_build_id or 'Latest'} (Click to switch builds)"
        self.builds_btn = QPushButton(display_bid)
        self.builds_btn.setToolTip(tooltip_bid)
        self.builds_btn.setFixedHeight(28)
        self.builds_btn.setMinimumWidth(110)
        self.builds_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_build_btn_style()
        self.builds_btn.clicked.connect(self._on_builds_clicked)
        controls_row.addWidget(self.builds_btn)

        if self.branch and self.branch != "public":
            self._on_branch_changed(self.branch)

        controls_row.addStretch()
        title_layout.addLayout(controls_row)

        header_layout.addLayout(title_layout, 1)

        main_layout.addLayout(header_layout)

        # --- 2. Compact Single Depot Card ---
        card_frame = QFrame()
        card_frame.setObjectName("single_depot_card")
        card_frame.setCursor(Qt.CursorShape.PointingHandCursor)
        card_frame.setStyleSheet("""
            QFrame#single_depot_card {
                background-color: rgba(255, 255, 255, 0.035);
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 6px;
            }
            QFrame#single_depot_card:hover {
                background-color: rgba(255, 255, 255, 0.055);
                border-color: rgba(255, 255, 255, 0.20);
            }
        """)

        card_layout = QHBoxLayout(card_frame)
        card_layout.setContentsMargins(12, 10, 12, 10)
        card_layout.setSpacing(10)

        # Checkbox with custom SVG checkmark
        from utils.color_utils import get_best_foreground_color
        tick_color = "black" if get_best_foreground_color(self.accent_color, "#000000", "#FFFFFF") == "#000000" else "white"
        tick_svg_path = os.path.join(tempfile.gettempdir(), f"assella_tick_{tick_color}.svg")
        if not os.path.exists(tick_svg_path):
            try:
                with open(tick_svg_path, "w", encoding="utf-8") as f:
                    f.write(
                        f'<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" '
                        f'fill="none" stroke="{tick_color}" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round">'
                        f'<polyline points="20 6 9 17 4 12"></polyline></svg>'
                    )
            except Exception:
                pass

        self.depot_checkbox = QCheckBox()
        self.depot_checkbox.setChecked(self._is_pre_checked)
        self.depot_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        card_layout.addWidget(self.depot_checkbox)

        # Depot ID
        self.depot_id_lbl = QLabel(str(self.single_depot_id))
        self.depot_id_lbl.setStyleSheet("font-weight: bold; font-size: 9pt; color: #FFFFFF;")
        card_layout.addWidget(self.depot_id_lbl)

        # OS Logo Icon
        from utils.depot_tag_helpers import get_os_icon, format_depot_row_label
        tint = QColor(self.accent_color) if hasattr(self, "accent_color") and self.accent_color else None
        os_icon = get_os_icon(self.single_depot_data.get("oslist"), tint_color=tint)
        if os_icon:
            os_lbl = QLabel()
            os_lbl.setPixmap(os_icon.pixmap(16, 16))
            os_lbl.setToolTip(str(self.single_depot_data.get("oslist") or "").capitalize())
            card_layout.addWidget(os_lbl)

        # Depot Description / Name
        raw_desc = self._get_depot_display_desc()
        compact_desc = format_depot_row_label(
            self.single_depot_id,
            self.single_depot_data,
            raw_desc,
            has_os_icon=bool(os_icon),
            base_appid=str(self.app_id),
        )
        self.depot_name_lbl = QLabel(compact_desc)
        self.depot_name_lbl.setStyleSheet("font-size: 9pt; color: rgba(255, 255, 255, 0.85);")
        card_layout.addWidget(self.depot_name_lbl, 1)

        # Depot Size
        size_text = self._get_depot_display_size()
        self.depot_size_lbl = QLabel(size_text)
        self.depot_size_lbl.setStyleSheet("font-size: 9pt; color: rgba(255, 255, 255, 0.6); font-weight: 500;")
        card_layout.addWidget(self.depot_size_lbl)

        # Click on card toggles checkbox
        card_frame.mousePressEvent = lambda event: self.depot_checkbox.toggle()

        main_layout.addWidget(card_frame)

        # --- 4. Action Row 1: Select Files (Full Width) ---
        file_sel_layout = QHBoxLayout()
        file_sel_layout.setContentsMargins(0, 0, 0, 0)

        self.select_files_button = QPushButton("Select Files...")
        self.select_files_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_files_button.setFixedHeight(30)
        self.select_files_button.clicked.connect(self._on_select_files_clicked)
        self.select_files_button.setStyleSheet(f"""
            QPushButton {{
                background-color: rgba(255, 255, 255, 0.04);
                color: rgba(255, 255, 255, 0.85);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 8px;
                padding: 4px 12px;
                font-size: 8.5pt;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: rgba(255, 255, 255, 0.08);
                border-color: {self.accent_color};
                color: #FFFFFF;
            }}
            QPushButton:pressed {{
                background-color: rgba(255, 255, 255, 0.14);
                border-color: {self.accent_color};
                color: #FFFFFF;
            }}
            QPushButton:focus {{
                border: 2px solid {self.accent_color};
            }}
            QPushButton:disabled {{
                background-color: rgba(255, 255, 255, 0.03);
                color: rgba(255, 255, 255, 0.35);
                border: 1px solid rgba(255, 255, 255, 0.08);
            }}
        """)
        file_sel_layout.addWidget(self.select_files_button, 1)

        main_layout.addLayout(file_sel_layout)

        # --- 5. Action Row 2: Storage Selector + OK / Cancel ---
        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(0, 2, 0, 0)
        bottom_bar.setSpacing(6)

        if self.show_storage:
            self._setup_storage_buttons(bottom_bar)
        else:
            bottom_bar.addStretch(1)

        from utils.color_utils import get_best_foreground_color
        btn_text_color = get_best_foreground_color(self.accent_color, dark_color="#111318", light_color="#FFFFFF")

        # Button display text only: escape '&' so it renders literally
        # (window/title-bar text above keeps the single '&').
        _ok_text = self._operation_label.replace("&", "&&")
        self.ok_btn = QPushButton(_ok_text)
        self.ok_btn.setObjectName("ok_button")
        self.ok_btn.setFixedHeight(30)
        self.ok_btn.setMinimumWidth(max(80, self.ok_btn.fontMetrics().horizontalAdvance(_ok_text) + 32))
        self.ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ok_btn.clicked.connect(self._on_ok_clicked)
        self.ok_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {self.accent_color};
                color: {btn_text_color};
                border: 1px solid {self.accent_color};
                border-radius: 8px;
                font-weight: bold;
                padding: 6px 16px;
            }}
            QPushButton:hover {{
                background-color: {self.accent_color};
                color: {btn_text_color};
                border: 1px solid {btn_text_color};
            }}
            QPushButton:pressed {{
                background-color: {self.accent_color};
                color: {btn_text_color};
                border: 1px solid {btn_text_color};
            }}
            QPushButton:focus {{
                border: 2px solid {btn_text_color};
            }}
            QPushButton:disabled {{
                background-color: rgba(255, 255, 255, 0.04);
                color: rgba(255, 255, 255, 0.35);
                border: 1px solid rgba(255, 255, 255, 0.08);
            }}
        """)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("cancel_button")
        cancel_btn.setFixedHeight(30)
        cancel_btn.setMinimumWidth(80)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        cancel_btn.setStyleSheet("""
            QPushButton {{
                background-color: rgba(255, 255, 255, 0.05);
                color: rgba(255, 255, 255, 0.8);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 8px;
                padding: 6px 16px;
            }}
            QPushButton:hover {{
                background-color: rgba(255, 255, 255, 0.1);
                color: #FFFFFF;
            }}
            QPushButton:pressed {{
                background-color: rgba(255, 255, 255, 0.16);
                color: #FFFFFF;
            }}
            QPushButton:focus {{
                border: 2px solid rgba(255, 255, 255, 0.5);
            }}
            QPushButton:disabled {{
                background-color: rgba(255, 255, 255, 0.03);
                color: rgba(255, 255, 255, 0.35);
                border: 1px solid rgba(255, 255, 255, 0.08);
            }}
        """)

        bottom_bar.addWidget(self.ok_btn)
        bottom_bar.addWidget(cancel_btn)

        main_layout.addLayout(bottom_bar)

        # Shrink dialog snugly to fit content
        self.adjustSize()

    def _get_depot_display_desc(self) -> str:
        d_data = self.single_depot_data
        desc = str(d_data.get("desc") or d_data.get("name") or "").strip()
        if not desc or re.match(r"^(?:\[.*?\]\s*)?(?:Depot|DLC)\s+\d+$", desc, re.IGNORECASE):
            desc = f"{self.game_name} Content"
        return desc

    def _get_depot_display_size(self) -> str:
        d_data = self.single_depot_data
        if d_data.get("size"):
            try:
                return format_size(int(d_data["size"]))
            except (ValueError, TypeError):
                pass
        return str(d_data.get("size_str") or "0.00 B")

    def _setup_storage_buttons(self, layout: QHBoxLayout) -> None:
        """Build the single-depot drive picker.

        Which drives are worth offering and how each one reads come from
        :mod:`storage_targets`; this assembles the widgets around that.
        """
        def_dir = self._settings.value("default_download_directory", "", type=str) if self._settings else ""

        # Offer all candidate drives with preferred first so the user can easily
        # switch to another drive or custom directory even if a default is configured.
        storage_paths = storage_targets.candidate_drives(
            def_dir,
            self.preferred_library_path,
            only_default_when_configured=False,
            preferred_first=True,
        )

        self._storage_paths = storage_paths or []
        self._custom_storage_path = None

        # Locked storage display (verify / update / DLC flows over installed
        # games): greyed-out label showing the install location, no choice.
        # Fresh installs (lock_storage unset) always get the selectable UI.
        from ui.dialogs.storage_lock import (
            create_locked_storage_button,
            resolve_locked_target,
        )
        _locked_target = resolve_locked_target(
            self.parent(),
            getattr(self, "app_id", ""),
            self.preferred_library_path,
            storage_paths,
            bool(getattr(self, "lock_storage", False)),
        )
        if _locked_target:
            target = storage_targets.describe(_locked_target)
            btn = create_locked_storage_button(
                _locked_target, target.label, target.free, height=28, radius=4, accent_color=self.accent_color
            )
            self._locked_storage_btn = btn
            layout.addWidget(btn, 1)
            self.selected_storage_path = _locked_target
            return

        if self.lock_storage:
            btn = QPushButton("Install location unavailable")
            btn.setEnabled(False)
            layout.addWidget(btn, 1)
            return

        from ui.widgets.modern_dropdown import ModernComboBox
        from core.steam_helpers import is_path_in_steam_library

        combo = ModernComboBox()
        combo.setFixedHeight(30)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo.setCursor(Qt.CursorShape.PointingHandCursor)

        for spath in storage_paths:
            target = storage_targets.describe(spath)
            label = target.label or str(spath)
            sub = f"{target.free} free · {spath}" if target.free else str(spath)
            combo.add_item(label, spath, subtitle=sub)
            combo.setItemData(combo.count() - 1, target.tooltip or sub, Qt.ItemDataRole.ToolTipRole)

        default_target = storage_targets.preselect(
            storage_paths, self.preferred_library_path, def_dir
        )
        self.selected_storage_path = default_target

        if default_target and default_target not in storage_paths:
            self._custom_storage_path = default_target
            is_in_steam = is_path_in_steam_library(default_target)
            self.selected_is_standalone = not is_in_steam
            if is_in_steam:
                target = storage_targets.describe(default_target)
                c_label = target.label or str(default_target)
                c_sub = f"{target.free} free · {default_target}" if target.free else str(default_target)
            else:
                c_label = f"{os.path.basename(default_target) or 'Folder'} (Standalone)"
                c_sub = str(default_target)
            combo.add_item(c_label, default_target, subtitle=c_sub)
            combo.setItemData(combo.count() - 1, c_sub, Qt.ItemDataRole.ToolTipRole)
        else:
            self.selected_is_standalone = bool(
                default_target and not is_path_in_steam_library(default_target)
            )

        combo.add_item(
            "Custom folder...",
            "__custom__",
            subtitle="Select a custom directory or external drive",
        )

        sel_idx = combo.findData(default_target) if default_target else 0
        if sel_idx < 0:
            sel_idx = 0
        combo.setCurrentIndex(sel_idx)
        self._prev_storage_idx = sel_idx
        self._storage_combo = combo

        def _on_storage_changed(index: int) -> None:
            data = combo.itemData(index)
            if data == "__custom__":
                from ui.dialogs.themed_file_dialog import ThemedFileDialog
                from ui.dialogs.themed_message_box import ThemedMessageBox
                from utils.paths import is_valid_download_directory

                chosen_dir = ThemedFileDialog.getExistingDirectory(
                    self, "Select Installation Directory / Steam Library"
                )
                if not chosen_dir:
                    combo.blockSignals(True)
                    combo.setCurrentIndex(self._prev_storage_idx)
                    combo.blockSignals(False)
                    return

                real_p = os.path.realpath(os.path.expanduser(chosen_dir))
                if not is_valid_download_directory(real_p):
                    ThemedMessageBox.warning(
                        self,
                        "Invalid Location",
                        "System temporary directories (/tmp, AppImage mounts, etc.) cannot be used as a download location.",
                    )
                    combo.blockSignals(True)
                    combo.setCurrentIndex(self._prev_storage_idx)
                    combo.blockSignals(False)
                    return

                self._custom_storage_path = real_p
                self.selected_storage_path = real_p
                is_in_steam = is_path_in_steam_library(real_p)
                self.selected_is_standalone = not is_in_steam

                if is_in_steam:
                    target = storage_targets.describe(real_p)
                    c_label = target.label or str(real_p)
                    c_sub = f"{target.free} free · {real_p}" if target.free else str(real_p)
                    c_tip = target.tooltip or c_sub
                else:
                    folder_name = os.path.basename(real_p) or "Folder"
                    c_label = f"{folder_name} (Standalone)"
                    c_sub = real_p
                    c_tip = f"Standalone custom folder: {real_p}"

                combo.blockSignals(True)
                existing_idx = combo.findData(real_p)
                if existing_idx >= 0:
                    combo.setCurrentIndex(existing_idx)
                    self._prev_storage_idx = existing_idx
                else:
                    custom_sentinel_idx = combo.findData("__custom__")
                    insert_at = custom_sentinel_idx if custom_sentinel_idx >= 0 else combo.count()
                    combo.insertItem(insert_at, c_label, real_p)
                    combo.setItemSubtitle(insert_at, c_sub)
                    combo.setItemData(insert_at, c_tip, Qt.ItemDataRole.ToolTipRole)
                    combo.setCurrentIndex(insert_at)
                    self._prev_storage_idx = insert_at
                combo.blockSignals(False)
                logger.info(f"[SingleDepot] Custom storage library selected: {real_p}")
                return

            if data:
                self.selected_storage_path = data
                self.selected_is_standalone = not is_path_in_steam_library(data)
                self._prev_storage_idx = index
                logger.info(f"[SingleDepot] Storage library selected: {data}")

        combo.currentIndexChanged.connect(_on_storage_changed)
        layout.addWidget(combo, 1)

    def _fetch_header_image(self, app_id):
        from utils.kuroko.categories import Category, is_category_masked

        if getattr(self, "_require_proxy", False) or is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        ):
            self.fetcher = None
            self._current_app_id = app_id
            try:
                cached = ImageFetcher.get_cached_image_bytes(app_id)
            except Exception:
                cached = None
            if cached:
                self._on_image_fetched(cached)
            else:
                self._show_no_image()
            return
        self._current_app_id = app_id
        url = ImageFetcher.get_header_image_url(app_id)
        self.fetcher = ImageFetcher(url, ephemeral=True)
        self.fetcher.finished.connect(self._on_image_fetched)
        self.fetcher.start()

    def _on_image_fetched(self, image_data):
        try:
            if image_data:
                pixmap = QPixmap()
                if pixmap.loadFromData(image_data) and not pixmap.isNull():
                    self.header_label.setPixmap(pixmap)
                    from utils.color_utils import extract_dominant_color
                    dom_col = extract_dominant_color(pixmap, app_id=str(self.app_id) if hasattr(self, "app_id") else None)
                    if dom_col and dom_col.isValid():
                        self._apply_dynamic_theme(dom_col)
                else:
                    self._show_no_image()
            else:
                self._show_no_image()
        except Exception:
            self._show_no_image()

    def _show_no_image(self):
        try:
            from PyQt6.QtGui import QPainter, QColor, QFont
            pixmap = QPixmap(110, 52)
            pixmap.fill(QColor(25, 25, 35))
            painter = QPainter(pixmap)
            painter.setPen(QColor(255, 255, 255, 100))
            painter.setFont(QFont("Arial", 8))
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "No Image")
            painter.end()
            self.header_label.setPixmap(pixmap)
        except Exception:
            pass

    def _on_select_files_clicked(self):
        from utils.kuroko.categories import Category, is_category_masked

        if getattr(self, "_require_proxy", False) or is_category_masked(
            Category.CDN, settings=getattr(self, "_settings", None)
        ):
            ThemedMessageBox.warning(
                self,
                "Browse Files Unavailable",
                "Browsing depot files requires a network manifest listing, "
                "which is unavailable under this job's required Stealth "
                "route. Continue without custom file selection.",
            )
            return
        if not self.depot_checkbox.isChecked():
            ThemedMessageBox.warning(self, "Warning", "Please check the depot first before selecting files.")
            return

        target_depot = str(self.single_depot_id)
        target_manifest_id = getattr(self, "_manifest_overrides", {}).get(target_depot)
        if not target_manifest_id and hasattr(self, "depots") and target_depot in self.depots:
            d_info = self.depots[target_depot]
            if isinstance(d_info, dict):
                target_manifest_id = d_info.get("manifest_id")

        runner = ManifestDumpRunner(
            self,
            app_id=str(self.app_id),
            depot_id=str(target_depot),
            manifest_id=str(target_manifest_id) if target_manifest_id else None,
        )
        runner.finished.connect(lambda ok, message, r=runner: self._on_dump_finished(r.dump, ok, message))
        runner.start()

    def _on_dump_finished(self, dump, ok, message):
        """Open the file-selection tree over a listing that was written."""
        if not ok or not dump:
            if message:
                ThemedMessageBox.critical(self, "Error", message)
            return

        from ui.dialogs.fileselection import FileSelectionDialog
        sel_dialog = FileSelectionDialog(
            app_id=dump.app_id,
            depot_id=dump.depot_id,
            manifest_txt_path=dump.txt_path,
            parent=self,
            manifest_file=dump.manifest_file,
            keys_path=dump.keys_path,
            manifest_id=dump.manifest_id,
        )
        try:
            if sel_dialog.exec():
                self.selected_files = sel_dialog.selected_files
                if self.selected_files:
                    self.select_files_button.setText(f"Select Files... ({len(self.selected_files)} files selected)")
                else:
                    self.select_files_button.setText("Select Files...")
        finally:
            discard_keys_file(dump.keys_path)

    def _start_enrichment_async(self):
        from utils.task_runner import TaskRunner
        from core.steam_api import get_depot_info_from_api
        from utils.kuroko.categories import Category, is_category_masked

        # Snapshot category masks on the main thread before the worker
        # starts; each network leg below is guarded by its snapshot bool.
        _mask_live_api = is_category_masked(
            Category.LIVE_API, settings=getattr(self, "_settings", None)
        )
        _mask_third_party = is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        )

        try:
            app_id_int = int(self.app_id)
        except (ValueError, TypeError):
            return

        def _fetch():
            # 1. Try local database cache first
            try:
                from managers.db_manager import DatabaseManager
                db = DatabaseManager()
                enrichments = db.get_depot_enrichments(str(self.app_id)) or {}
                if self.single_depot_id in enrichments:
                    return enrichments
                app_info = db.get_app_info(str(self.app_id))
                if app_info and app_info.get("depots"):
                    return app_info["depots"]
            except Exception:
                pass

            if _mask_live_api and _mask_third_party:
                return {}

            # 2. Query via steam_api (PICS / SteamCMD)
            if not _mask_live_api:
                try:
                    info = get_depot_info_from_api(app_id_int)
                    if info and isinstance(info, dict) and info.get("depots"):
                        return info["depots"]
                except Exception as e:
                    logger.debug(f"[SingleDepot] API enrichment error: {e}")

            # 3. Fallback to SteamDB scraper (via Fast-Path race or Byparr)
            if not _mask_third_party:
                try:
                    from core.steamdb_scraper import SteamDBScraper
                    scraper = SteamDBScraper()
                    depots_info = scraper.get_app_depots(str(self.app_id))
                    if depots_info:
                        return depots_info
                except Exception:
                    pass
            return {}

        def _on_done(enriched):
            if enriched and isinstance(enriched, dict):
                self._depots_enriched_signal.emit(enriched)

        self._enrich_runner = TaskRunner(self)
        self._enrich_runner.run(_fetch, on_finished=_on_done)

    def _on_depots_enriched(self, enriched_depots: dict):
        if not enriched_depots:
            return
        self._apply_depot_enrichments(enriched_depots)

    def _apply_depot_enrichments(self, enrichments: dict):
        d_info = enrichments.get(self.single_depot_id) or enrichments.get(int(self.single_depot_id))
        if d_info and isinstance(d_info, dict):
            self.single_depot_data.update(d_info)
            self.depots[self.single_depot_id] = self.single_depot_data
            if hasattr(self, "depot_name_lbl"):
                from utils.depot_tag_helpers import get_os_icon, format_depot_row_label
                tint = QColor(self.accent_color) if hasattr(self, "accent_color") and self.accent_color else None
                os_icon = get_os_icon(self.single_depot_data.get("oslist"), tint_color=tint)
                raw_desc = self._get_depot_display_desc()
                compact_desc = format_depot_row_label(
                    self.single_depot_id,
                    self.single_depot_data,
                    raw_desc,
                    has_os_icon=bool(os_icon),
                    base_appid=str(self.app_id),
                )
                self.depot_name_lbl.setText(compact_desc)
            if hasattr(self, "depot_size_lbl"):
                self.depot_size_lbl.setText(self._get_depot_display_size())

    def _on_ok_clicked(self):
        if not self.depot_checkbox.isChecked():
            ThemedMessageBox.warning(self, "No Depots Selected", "Please select the depot to proceed with download.")
            return
        if getattr(self, "_require_proxy", False):
            from ui.dialogs.depot_selection._mixins.branch_build import (
                _validated_final_targets,
            )

            _source = self.depots if getattr(self, "depots", None) else {
                str(getattr(self, "single_depot_id", "")): getattr(self, "single_depot_data", {})
            }
            _branch_now = getattr(self, "branch", "public") or "public"
            _job = getattr(self, "_manifest_targets", None) or {}
            _final, _invalid = _validated_final_targets(
                _source, _branch_now, self.app_id, self.get_selected_depots(),
                job_targets=_job.get("targets"), job_branch=_job.get("branch"),
                existing_overrides=getattr(self, "_manifest_overrides", None),
                recovered=getattr(self, "_recovered_depots_map", None),
                baseline_public=getattr(self, "_baseline_public_targets", None),
                job_build_id=_job.get("build_id"),
                accepted_build_id=self.get_selected_build(),
                authoritative=getattr(self, "_manifest_targets", None) is not None,
            )
            if _invalid:
                ThemedMessageBox.warning(
                    self,
                    "Branch Manifests Unavailable",
                    f"Depot(s) {', '.join(_invalid)} have no usable manifest "
                    f"for branch '{_branch_now}' under this job's required "
                    "Stealth route. Deselect them to continue.",
                )
                return
            try:
                from utils.download_selection import freeze_accepted_selection

                self._pending_accepted_selection = freeze_accepted_selection(
                    branch=_branch_now,
                    targets=_final,
                    build_id=self.get_selected_build(),
                    pinned=self.is_build_pinned(),
                    require_proxy=True,
                )
            except ValueError:
                ThemedMessageBox.warning(
                    self,
                    "Build Identity Unavailable",
                    "The build ID for the selected branch is not known "
                    "locally, so this selection cannot be stamped under "
                    "the required Stealth route. Choose a branch with a "
                    "known build ID.",
                )
                return
            self._manifest_overrides = dict(_final)
        if self.show_storage and not self.selected_storage_path:
            if self.lock_storage:
                ThemedMessageBox.warning(self, "Install Location Unavailable", "Could not determine the existing install location. Refresh the library and try again.")
            else:
                ThemedMessageBox.warning(self, "No Storage Selected", "Please select a storage location before proceeding.")
            return
        if self.selected_storage_path:
            try:
                from core.steam_helpers import ensure_steam_library, is_path_in_steam_library
                if is_path_in_steam_library(self.selected_storage_path):
                    ensure_steam_library(self.selected_storage_path)
            except Exception as e:
                logger.warning(f"[SingleDepot] Failed to register library in Steam config: {e}")
        if hasattr(self, "should_remember_storage") and self.should_remember_storage():
            chosen = self.get_selected_storage()
            if chosen and hasattr(self, "_settings") and self._settings:
                from utils.library_choice import remember_library

                remember_library(chosen, self._settings)
                logger.info(f"[SingleDepot] Remembered default storage library: {chosen}")
        _pending = getattr(self, "_pending_accepted_selection", None)
        if isinstance(_pending, dict):
            self._accepted_selection = {**_pending, "targets": dict(_pending.get("targets") or {})}
        self.accept()

    def should_remember_storage(self) -> bool:
        """Legacy hook kept for callers; storage choice is configured in Settings -> Downloads."""
        return False

    def is_standalone_storage_selected(self) -> bool:
        """Whether the user selected a standalone custom folder."""
        from core.steam_helpers import is_path_in_steam_library
        if getattr(self, "selected_is_standalone", False):
            return True
        if self.selected_storage_path and not is_path_in_steam_library(self.selected_storage_path):
            return True
        return False

    # Public API conforming with DepotSelectionDialog
    def get_selected_depots(self) -> List[str]:
        if self.depot_checkbox.isChecked():
            return [str(self.single_depot_id)]
        return []

    def get_selected_dlc_data(self) -> Dict[str, str]:
        """Single depot base games have no separate DLC selections."""
        return {}

    def get_selected_files(self) -> List[str]:
        return self.selected_files

    def get_selected_storage(self) -> Optional[str]:
        return self.selected_storage_path

    def get_selected_branch(self) -> str:
        if getattr(self, "branch_combo", None) is not None:
            return self.branch_combo.currentText().strip()
        return getattr(self, "branch", "public") or "public"

    def _resolve_local_buildid(self) -> str:
        """Attempt to resolve installed build ID from local appmanifest or QSettings."""
        aid = str(getattr(self, "app_id", "") or "").strip()
        if not aid or aid in ("0", "N/A", "unknown"):
            return ""
        try:
            from utils.build_identity import resolve_installed_build
            from utils.settings import get_settings

            return resolve_installed_build(aid, prefer="acf", settings=get_settings()).build_id
        except Exception:
            return ""

    def _try_resolve_historical_buildid_async(self):
        """If bundle is stale and build ID is unknown, check SteamDB cache in background."""
        aid_str = str(getattr(self, "app_id", "") or "").strip()
        if not aid_str.isdigit() or aid_str in ("0", "N/A", "unknown"):
            return
        aid_int = int(aid_str)

        def _worker():
            try:
                from core.steamdb_scraper import SteamDBBuildsCache
                cached_builds = SteamDBBuildsCache().get_builds(aid_int) or []
                if not cached_builds:
                    return

                from utils.depot_utils import iter_depot_manifest_gids
                sel_branch = getattr(self, "branch", "public")
                zip_manifests = {}
                single_gids = iter_depot_manifest_gids(getattr(self, "single_depot_data", {}) or {}, sel_branch)
                single_id = str(getattr(self, "single_depot_id", "") or "").strip()
                if single_id and single_gids:
                    zip_manifests[single_id] = single_gids
                for did, ddata in (self.depots or {}).items():
                    gids = iter_depot_manifest_gids(ddata, sel_branch)
                    if gids:
                        zip_manifests[str(did)] = gids

                if not zip_manifests:
                    return

                for cb in cached_builds:
                    c_depots = cb.get("depots", {})
                    if any(
                        str(d_id) in c_depots and str(c_depots[str(d_id)].get("manifest_id")) in m_ids
                        for d_id, m_ids in zip_manifests.items()
                    ):
                        matched_bid = str(cb.get("buildid", "")).strip()
                        if matched_bid:
                            def _update_ui(bid=matched_bid):
                                if not getattr(self, "_selected_build_id", None) or self._selected_build_id == getattr(self, "current_build_id", ""):
                                    self.current_build_id = bid
                                    self._selected_build_id = bid
                                    if hasattr(self, "builds_btn") and self.builds_btn is not None:
                                        self.builds_btn.setText(f"Build: {bid} (Older)")
                            from utils.main_thread import post_to_main_thread
                            post_to_main_thread(_update_ui)
                            break
            except Exception as e:
                logger.debug(f"[SingleDepot] Background build ID match failed: {e}")

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    def get_selected_build(self) -> Optional[str]:
        return getattr(self, "_selected_build_id", None) or self.current_build_id

    def get_accepted_selection(self):
        snap = getattr(self, "_accepted_selection", None)
        if not isinstance(snap, dict):
            return None
        return {**snap, "targets": dict(snap.get("targets") or {})}

    def is_build_pinned(self) -> bool:
        return getattr(self, "_is_build_pinned", False)

    def get_manifest_overrides(self) -> Dict[str, str]:
        return getattr(self, "_manifest_overrides", {})

    def _on_branch_changed(self, new_branch: str):
        if not new_branch:
            return
        _validated_targets = None
        if getattr(self, "_require_proxy", False):
            from ui.dialogs.depot_selection._mixins.branch_build import (
                _usable_uint64,
                _validated_branch_targets,
            )

            _local_source = self.depots if getattr(self, "depots", None) else {
                str(getattr(self, "single_depot_id", "")): getattr(self, "single_depot_data", {})
            }
            try:
                _checked_now = self.get_selected_depots()
            except Exception:
                _checked_now = list(_local_source.keys())
            # All-available validated map (legacy loop semantics): checked
            # depots must be covered; the map itself is applied below.
            _validated_targets, _all_invalid = _validated_branch_targets(
                _local_source, new_branch, self.app_id, None,
                baseline_public=getattr(self, "_baseline_public_targets", None),
            )
            _invalid_targets = [
                str(d) for d in _checked_now if str(d) not in _validated_targets
            ]
            _branch_info = (getattr(self, "branches", {}) or {}).get(new_branch)
            _known_bid = _branch_info.get("buildid") if isinstance(_branch_info, dict) else None
            _snap_now = getattr(self, "_manifest_targets", None) or {}
            if _snap_now.get("branch") == new_branch and _usable_uint64(_snap_now.get("build_id")):
                _known_bid = _snap_now.get("build_id")
            _bid_known = _usable_uint64(_known_bid)
            if _invalid_targets or not _bid_known:
                if hasattr(self, "branch_combo") and self.branch_combo is not None:
                    _prev_branch = getattr(self, "branch", "public") or "public"
                    self.branch_combo.blockSignals(True)
                    try:
                        _idx = self.branch_combo.findText(_prev_branch)
                        if _idx >= 0:
                            self.branch_combo.setCurrentIndex(_idx)
                    finally:
                        self.branch_combo.blockSignals(False)
                if _invalid_targets:
                    _refusal_text = (
                        f"Depot(s) {', '.join(_invalid_targets)} have no usable "
                        f"manifest for branch '{new_branch}', and the live lookup "
                        "is unavailable under this job's required Stealth route. "
                        f"Staying on branch '{getattr(self, 'branch', 'public')}'."
                    )
                else:
                    _refusal_text = (
                        f"The build ID for branch '{new_branch}' is not known "
                        "locally, so it cannot be presented as that branch's "
                        "build under this job's required Stealth route. "
                        f"Staying on branch '{getattr(self, 'branch', 'public')}'."
                    )
                ThemedMessageBox.warning(self, "Branch Change Unavailable", _refusal_text)
                return
        self.branch = new_branch
        b_info = self.branches.get(new_branch)
        new_bid = ""
        if isinstance(b_info, dict) and b_info.get("buildid"):
            new_bid = str(b_info["buildid"]).strip()
        _snap_now = getattr(self, "_manifest_targets", None) or {}
        if _snap_now.get("branch") == new_branch and _usable_uint64(_snap_now.get("build_id")):
            new_bid = str(_snap_now.get("build_id"))
        if new_bid:
            self.current_build_id = new_bid
            self._selected_build_id = new_bid
            if hasattr(self, "builds_btn") and self.builds_btn is not None:
                self.builds_btn.setText(f"Build: {new_bid}")

        self._is_build_pinned = (new_branch != "public")
        if hasattr(self, "builds_btn") and self.builds_btn is not None:
            self._update_build_btn_style()

        # Update manifest overrides for the selected branch
        from utils.branch_helpers import resolve_branch_manifest_gid
        self._manifest_overrides.clear()

        depots_source = self.depots if self.depots else {str(self.single_depot_id): self.single_depot_data}
        has_branch_manifests = any(
            isinstance(d, dict) and "manifests" in d for d in depots_source.values()
        )
        from utils.kuroko.categories import Category, is_category_masked

        if (
            not has_branch_manifests
            and self.app_id
            and not getattr(self, "_require_proxy", False)
            and not is_category_masked(
                Category.LIVE_API, settings=getattr(self, "_settings", None)
            )
        ):
            try:
                from core.steam_api import get_depot_info_from_api
                pics_info = get_depot_info_from_api(self.app_id)
                if pics_info and pics_info.get("depots"):
                    depots_source = pics_info["depots"]
                    if str(self.single_depot_id) in depots_source and "manifests" in depots_source[str(self.single_depot_id)]:
                        self.single_depot_data["manifests"] = depots_source[str(self.single_depot_id)]["manifests"]
            except Exception as e:
                logger.debug(f"[SingleDepot] Could not fetch PICS depot info for branch manifests: {e}")

        if _validated_targets is not None:
            for did, gid in _validated_targets.items():
                self._manifest_overrides[str(did)] = gid
                if str(did) == str(self.single_depot_id):
                    self.single_depot_data["manifest_id"] = gid
                if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                    self.depots[str(did)]["manifest_id"] = gid
            logger.info(f"[SingleDepot] Branch '{new_branch}' (Build {new_bid}) manifest overrides: {self._manifest_overrides}")
        elif new_branch != "public":
            for did, d_info in depots_source.items():
                if str(did) == str(self.app_id) and len(depots_source) > 1:
                    continue
                gid = resolve_branch_manifest_gid(d_info, new_branch)
                if gid:
                    self._manifest_overrides[str(did)] = str(gid)
                    if str(did) == str(self.single_depot_id):
                        self.single_depot_data["manifest_id"] = str(gid)
            logger.info(f"[SingleDepot] Branch '{new_branch}' (Build {new_bid}) manifest overrides: {self._manifest_overrides}")
        else:
            for did, d_info in depots_source.items():
                if str(did) == str(self.app_id) and len(depots_source) > 1:
                    continue
                gid = resolve_branch_manifest_gid(d_info, "public")
                if gid:
                    if str(did) == str(self.single_depot_id):
                        self.single_depot_data["manifest_id"] = str(gid)
            logger.info(f"[SingleDepot] Switched to public branch (Build {new_bid})")

    def _update_build_btn_style(self):
        if getattr(self, "_is_build_pinned", False):
            self.builds_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(255, 255, 255, 0.08);
                    border: 1px solid {self.accent_color};
                    border-radius: 6px;
                    color: {self.accent_color};
                    font-size: 8.5pt;
                    font-weight: bold;
                    padding: 2px 10px;
                }}
                QPushButton:hover {{
                    background-color: rgba(255, 255, 255, 0.14);
                }}
            """)
        elif getattr(self, "is_bundle_stale", False):
            self.builds_btn.setStyleSheet("""
                QPushButton {
                    background-color: rgba(230, 126, 34, 0.12);
                    border: 1px solid rgba(230, 126, 34, 0.6);
                    border-radius: 6px;
                    color: #f39c12;
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 10px;
                }
                QPushButton:hover {
                    background-color: rgba(230, 126, 34, 0.22);
                    border-color: #f39c12;
                    color: #f39c12;
                }
            """)
        else:
            hex_c = self.accent_color.lstrip('#')
            try:
                ar, ag, ab = int(hex_c[0:2], 16), int(hex_c[2:4], 16), int(hex_c[4:6], 16)
            except Exception:
                ar, ag, ab = 192, 108, 132
            self.builds_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(255, 255, 255, 0.06);
                    border: 1px solid rgba({ar}, {ag}, {ab}, 0.35);
                    border-radius: 6px;
                    color: #FFFFFF;
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 10px;
                }}
                QPushButton:hover {{
                    background-color: rgba(255, 255, 255, 0.12);
                    border-color: {self.accent_color};
                    color: {self.accent_color};
                }}
            """)

    def _apply_build_selection(self, selected_bid: str, patch_depots: dict):
        if not selected_bid:
            return
        self._selected_build_id = selected_bid
        self.builds_btn.setText(f"Build: {selected_bid}")
        has_mid_diff = bool(patch_depots)
        if self.current_build_id and selected_bid == self.current_build_id and not has_mid_diff:
            self._is_build_pinned = False
        else:
            self._is_build_pinned = True
        self._update_build_btn_style()

        if patch_depots:
            for did, info in patch_depots.items():
                mid = info.get("manifest_id") if isinstance(info, dict) else str(info)
                if mid:
                    self._manifest_overrides[str(did)] = str(mid)
                    if str(did) == str(self.single_depot_id):
                        self.single_depot_data["manifest_id"] = str(mid)
                        logger.info(f"[SingleDepot] Overrode depot {did} manifest to {mid} for build {selected_bid}")

    def _on_builds_clicked(self):
        from utils.kuroko.categories import Category, is_category_masked

        if is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        ):
            ThemedMessageBox.warning(
                self,
                "Browse Builds Unavailable",
                "Browsing historical builds requires network lookups that "
                "cannot honor this job's required Stealth route. Staying on "
                "the current build.",
            )
            return
        active_bid = getattr(self, "_selected_build_id", None) or self.current_build_id

        from ui.dialogs.build_selection_dialog import BuildSelectionDialog
        dlg = BuildSelectionDialog(
            parent=self,
            app_id=self.app_id,
            game_name=self.game_name,
            current_build_id=active_bid,
            accent_color=self.accent_color,
            depots_dict=self.depots,
            default_depot_id=self.single_depot_id,
        )
        if dlg.exec():
            selected_bid, patch_depots = dlg.get_selected_build()
            self._apply_build_selection(selected_bid, patch_depots)

    def _apply_dynamic_theme(self, color: QColor) -> None:
        """Dynamically adapt ambient color, titlebar, checkbox and action button styling."""
        from utils.settings import get_settings
        s = getattr(self, "_settings", None) or get_settings()
        if not s.value("enable_adaptive_game_theming", False, type=bool):
            return
        if not color or not isinstance(color, QColor) or not color.isValid():
            return
        self._ambient_color = color
        self.accent_color = color.name()

        if hasattr(self, "ok_btn") and self.ok_btn:
            from utils.color_utils import get_best_foreground_color
            btn_text_color = get_best_foreground_color(self.accent_color, dark_color="#111318", light_color="#FFFFFF")
            self.ok_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {self.accent_color};
                    color: {btn_text_color};
                    border: 1px solid {self.accent_color};
                    border-radius: 8px;
                    font-weight: bold;
                    padding: 6px 16px;
                }}
                QPushButton:hover {{
                    background-color: {self.accent_color};
                    color: {btn_text_color};
                    border: 1px solid {btn_text_color};
                }}
                QPushButton:focus {{
                    border: 2px solid {btn_text_color};
                }}
            """)

        if hasattr(self, "_update_build_btn_style"):
            self._update_build_btn_style()

        hex_c = self.accent_color.lstrip('#')
        try:
            ar, ag, ab = int(hex_c[0:2], 16), int(hex_c[2:4], 16), int(hex_c[4:6], 16)
        except Exception:
            ar, ag, ab = 192, 108, 132

        if hasattr(self, "select_files_button") and self.select_files_button:
            self.select_files_button.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(255, 255, 255, 0.04);
                    color: rgba(255, 255, 255, 0.85);
                    border: 1px solid rgba({ar}, {ag}, {ab}, 0.30);
                    border-radius: 8px;
                    padding: 4px 12px;
                    font-size: 8.5pt;
                    font-weight: 500;
                }}
                QPushButton:hover {{
                    background-color: rgba(255, 255, 255, 0.08);
                    border-color: {self.accent_color};
                    color: {self.accent_color};
                }}
            """)

        if hasattr(self, "branch_btn") and self.branch_btn:
            self.branch_btn.setStyleSheet(f"""
                QPushButton, QPushButton:disabled {{
                    background-color: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba({ar}, {ag}, {ab}, 0.35);
                    border-radius: 6px;
                    color: rgba(255, 255, 255, 0.85);
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 12px;
                }}
            """)
        if hasattr(self, "_locked_storage_btn") and self._locked_storage_btn:
            from ui.dialogs.storage_lock import style_locked_storage_button
            style_locked_storage_button(self._locked_storage_btn, self.accent_color)

        self.update()

    def closeEvent(self, a0):
        if hasattr(self, "_enrich_runner") and self._enrich_runner:
            try:
                self._enrich_runner.stop(wait_ms=500, terminate_on_timeout=True)
            except Exception as e:
                logger.debug(f"[SingleDepot] Error stopping enrich runner: {e}")
        if hasattr(self, "fetcher") and self.fetcher is not None:
            try:
                self.fetcher.stop()
            except RuntimeError:
                pass
        super().closeEvent(a0)

    def changeEvent(self, a0):
        super().changeEvent(a0)
        if a0 and a0.type() == QEvent.Type.WindowStateChange:
            if not self.isMinimized():
                self.raise_()
                self.activateWindow()

    def paintEvent(self, event):
        super().paintEvent(event)
        try:
            from PyQt6.QtGui import QPainter, QColor, QRadialGradient
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            w = self.width()
            center_x = w * 0.5
            center_y = 65.0
            radius = max(w * 0.65, 320.0)

            grad = QRadialGradient(center_x, center_y, radius)

            # Prioritize extracted thumbnail color for ambient background, falling back to accent_color
            base_col = getattr(self, "_ambient_color", None)
            if not base_col or not isinstance(base_col, QColor) or not base_col.isValid():
                accent_hex = getattr(self, "accent_color", "#C06C84") or "#C06C84"
                base_col = QColor(accent_hex)
                if not base_col.isValid():
                    base_col = QColor(192, 108, 132)

            # Subtle atmospheric glow (~10% center, ~4% mid, 0% edge)
            center_col = QColor(base_col.red(), base_col.green(), base_col.blue(), 26)
            mid_col = QColor(base_col.red(), base_col.green(), base_col.blue(), 10)
            outer_col = QColor(base_col.red(), base_col.green(), base_col.blue(), 0)

            grad.setColorAt(0.0, center_col)
            grad.setColorAt(0.45, mid_col)
            grad.setColorAt(1.0, outer_col)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(grad)
            painter.drawRect(self.rect())
            painter.end()
        except Exception:
            pass

    def showEvent(self, a0):
        super().showEvent(a0)
        self.raise_()
        self.activateWindow()

