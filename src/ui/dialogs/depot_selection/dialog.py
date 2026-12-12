"""The depot selection dialog.

Thin composer. Every behaviour lives in a mixin under ``_mixins`` - one module
per capability - and the mixins share instance state by design, because Qt
binds the signals, the slots and the event overrides to this one class.
``_mixins/__init__.py`` carries the same map.

What stays here is the public surface: the sibling-dialog routing in
``__new__``, construction and instance state, the result accessors, ``accept``
and the Qt event overrides.

The earlier split moved the classification rules, the table items and the
table views into their own modules; this one moves the behaviour into
``_mixins``. ``ui.dialogs.depotselection`` re-exports everything, so the
importers are unchanged either way.

Row order is fixed before the table is filled rather than by clicking column
headers. The header still carries the select-all checkbox - its only
interactive part.
"""

import logging
import tempfile
import threading

from pathlib import Path
from typing import Dict, Tuple

from PyQt6.QtCore import Qt, QTimer, QEvent, pyqtSignal

from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QVBoxLayout,
    QWidget,
)
from ui.dialogs.depot_selection._mixins.branch_build import _capture_public_baseline, _normalize_manifest_targets
from ui.dialogs.themed_message_box import ThemedMessageBox

from utils.depot_selection_store import load_depot_selection
from utils.image_fetcher import ImageFetcher
from utils.main_thread import post_to_main_thread
from utils.settings import get_settings
from utils.task_runner import TaskRunner

from ui.dialogs.depot_selection._mixins import (
    BuildUIMixin,
    DepotTableMixin,
    StorageMixin,
    DepotMetadataMixin,
    SelectionMixin,
    ExecutableVerifyMixin,
    HeaderImageMixin,
    FileCustomisationMixin,
    BranchBuildMixin,
    MigrationMixin,
)

logger = logging.getLogger(__name__)


def _generate_recovered_manifests(items, manifest_dirs, cancelled, progress_cb=None, generate_fn=None):
    """Generate missing recovered-depot manifests. Runs on a worker thread.

    ``items`` is a ``[(depot_id, manifest_id), ...]`` snapshot taken on the
    GUI thread, ``manifest_dirs`` the two cache directories resolved there,
    and ``cancelled`` a ``threading.Event`` checked between items (the item
    in flight always finishes; nothing is force-terminated). Per-item
    failures are collected, not raised, matching the old GUI loop: a failed
    generation is logged and the remaining depots are still attempted.
    """
    if generate_fn is None:
        from core import morrenus_api

        generate_fn = morrenus_api.generate_single_manifest

    generated: Dict[str, str] = {}
    failed = []
    was_cancelled = False
    total = len(items)
    for idx, (r_did, r_mid) in enumerate(items):
        if cancelled.is_set():
            was_cancelled = True
            break
        if progress_cb is not None:
            progress_cb(idx, total, str(r_did))
        try:
            raw_bytes, g_err = generate_fn(r_did, r_mid)
        except Exception as e:
            raw_bytes, g_err = None, str(e)
        if raw_bytes:
            try:
                from utils.manifest_resolver import sanitize_manifest_bytes

                raw_bytes = sanitize_manifest_bytes(raw_bytes)
            except Exception as e:
                logger.debug(f"[DepotSelection] Manifest sanitize unavailable for {r_did}_{r_mid}: {e}")
            for s_dir in manifest_dirs:
                try:
                    s_dir.mkdir(parents=True, exist_ok=True)
                    (s_dir / f"{r_did}_{r_mid}.manifest").write_bytes(raw_bytes)
                except Exception as e:
                    logger.debug(f"[DepotSelection] Could not write manifest for {r_did}_{r_mid} to {s_dir}: {e}")
            generated[str(r_did)] = str(r_mid)
            logger.info(f"[DepotSelection] Generated manifest for recovered depot {r_did}_{r_mid}")
        else:
            failed.append((str(r_did), str(g_err)))
            logger.warning(f"[DepotSelection] Failed to generate manifest for recovered depot {r_did}: {g_err}")
    return {"generated": generated, "failed": failed, "cancelled": was_cancelled}


class DepotSelectionDialog(
    BuildUIMixin,
    DepotTableMixin,
    StorageMixin,
    DepotMetadataMixin,
    SelectionMixin,
    ExecutableVerifyMixin,
    HeaderImageMixin,
    FileCustomisationMixin,
    BranchBuildMixin,
    MigrationMixin,
    QDialog,
):
    """Thin composer; behaviours live in the ``_mixins`` package."""

    _depots_enriched_signal = pyqtSignal(dict)
    _missing_contents_checked_signal = pyqtSignal(dict)
    _missing_depots_updated_signal = pyqtSignal()

    def __new__(cls, *args, **kwargs):
        if cls is not DepotSelectionDialog:
            return super().__new__(cls)

        is_single = kwargs.get("is_single_depot", False)
        depots = kwargs.get("depots")
        if depots is None and len(args) >= 3:
            depots = args[2]

        missing = kwargs.get("missing_hubcap_depots")
        if missing is None and len(args) >= 9:
            missing = args[8]

        is_dlc = kwargs.get("dlc_only_mode", False) or kwargs.get("lock_dlc_only", False)
        if not is_dlc and len(args) > 16:
            is_dlc = bool(args[16])
        if not is_dlc and len(args) > 17:
            is_dlc = bool(args[17])

        # Only route to SingleDepotSelectionDialog if not DLC-only and there are NO missing depots from Hubcap.
        # If DLCs/depots are missing, full DepotSelectionDialog MUST be shown so the user sees
        # the greyed out missing depots and their statuses.
        from ui.dialogs.depot_selection.rules import is_effectively_single_depot
        effective_single = is_single or (isinstance(depots, dict) and is_effectively_single_depot(depots, missing))
        has_dlc_catalog = bool(kwargs.get("dlc_catalog"))
        if not is_dlc and not missing and not has_dlc_catalog and effective_single:
            from ui.dialogs.single_depot_dialog import SingleDepotSelectionDialog
            return SingleDepotSelectionDialog(*args, **kwargs)

        # Normal installs use the content-grouped layout by default; Settings ->
        # Downloads -> Depot selection -> "Use the classic depot selector" opts
        # back into the single-list window. DLC-only and AT0-M configuration
        # always keep the classic window.
        is_atom = bool(kwargs.get("is_atom_mode"))
        if not is_dlc and not is_atom:
            try:
                from utils.settings import get_settings
                use_classic = get_settings().value("use_classic_depot_selector", False, type=bool)
            except Exception:
                use_classic = False
            if not use_classic:
                from ui.dialogs.depot_selection.content_dialog import ContentDepotSelectionDialog
                return super().__new__(ContentDepotSelectionDialog)

        return super().__new__(cls)

    def __init__(
        self, app_id, game_name, depots, header_url=None, parent=None,
        selected_depots=None, show_storage=True, is_single_depot=False,
        missing_hubcap_depots=None, missing_depots_info=None,
        library_path=None, refetched_depots=None, branch="public",
        branches=None, current_build_id="", lock_storage=False,
        dlc_only_mode=False, lock_dlc_only=False, is_atom_mode=False,
        dlc_catalog=None, editions=None, require_proxy: bool = False, manifest_targets=None, **kwargs,
    ):
        super().__init__(parent)
        self._init_state(
            app_id, depots, game_name, header_url, selected_depots,
            show_storage, is_single_depot, library_path, refetched_depots,
            branch, branches, current_build_id, missing_hubcap_depots,
            missing_depots_info,
            lock_storage=lock_storage or kwargs.pop("lock_storage", False),
            dlc_only_mode=dlc_only_mode or kwargs.pop("dlc_only_mode", False),
            lock_dlc_only=lock_dlc_only or kwargs.pop("lock_dlc_only", False),
            dlc_catalog=dlc_catalog or kwargs.pop("dlc_catalog", None) or {},
            editions=editions or kwargs.pop("editions", None),
            is_atom_mode=is_atom_mode or kwargs.pop("is_atom_mode", False),
            require_proxy=require_proxy or kwargs.pop("require_proxy", False), manifest_targets=manifest_targets or kwargs.pop("manifest_targets", None),
            **kwargs,
        )
        self.resize(700, 540)
        self.setMinimumSize(620, 480)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.Dialog)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setStyleSheet("""
            QDialog {
                background-color: #121318;
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.15);
            }
        """)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        from ui.dialog_titlebar import DialogTitleBar
        bar_title = "Select DLC Depots (AT0-M)" if (self._is_atom_mode and self._dlc_only_mode) else ("Configure AT0-M Depots" if self._is_atom_mode else "Select Depots to Download")
        self.title_bar = DialogTitleBar(
            self,
            title=bar_title,
            can_minimize=True,
            can_maximize=True,
            use_power_close=True,
        )
        root_layout.addWidget(self.title_bar)

        content_container = QWidget()
        layout = QVBoxLayout(content_container)
        layout.setContentsMargins(0, 0, 0, 10)
        layout.setSpacing(10)
        root_layout.addWidget(content_container, 1)

        self.anchor_row = -1

        self._preload_cached_enrichments()
        self._load_settings()
        accent_r, accent_g, accent_b = self._resolve_accent_colors()
        self._build_header_section(layout)
        self._load_selection_state()

        content_widget = QVBoxLayout()
        content_widget.setContentsMargins(10, 0, 10, 0)

        self._build_depot_table(content_widget, accent_r, accent_g, accent_b)
        self._add_depot_rows(content_widget)
        self._build_bottom_bar(content_widget)
        layout.addLayout(content_widget)

        self._kick_off_enrichment_check()
        self._start_edition_prefetch()

    def _init_state(
        self, app_id, depots, game_name, header_url, selected_depots,
        show_storage, is_single_depot, library_path, refetched_depots,
        branch, branches, current_build_id, missing_hubcap_depots, missing_depots_info,
        lock_storage: bool = False,
        dlc_only_mode: bool = False,
        lock_dlc_only: bool = False,
        dlc_catalog: dict = None,
        editions: dict = None,
        is_atom_mode: bool = False,
        require_proxy: bool = False,
        manifest_targets=None,
        **kwargs,
    ) -> None:
        """Store every constructor argument and wire up signals and timers.

        Split out of __init__ so the constructor reads as a layout spine. All
        attributes the rest of the class relies on are established here.
        """
        self._depots_enriched_signal.connect(self._on_depots_enriched)
        self._missing_contents_checked_signal.connect(self._on_missing_contents_check_finished)
        self._missing_depots_updated_signal.connect(self._on_missing_depots_updated)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setWindowTitle("Select Depots to Download")
        self.app_id = app_id
        # Immutable job policy (bool only): established before any builder runs.
        self._require_proxy = bool(require_proxy or kwargs.get("require_proxy", False))
        self._manifest_targets = _normalize_manifest_targets(manifest_targets or kwargs.get("manifest_targets"), branch); self._require_proxy = bool(self._require_proxy or (self._manifest_targets or {}).get("require_proxy"))
        self.depots = {k: v for k, v in (depots or {}).items() if str(k) != str(app_id)}; self._baseline_public_targets = _capture_public_baseline(self.depots, self.app_id); self._accepted_selection = None; self._pending_accepted_selection = None
        self.game_name = game_name
        self.header_url = header_url
        self.selected_depots = selected_depots
        self.selected_files = []
        self.show_storage = show_storage
        self.is_single_depot = is_single_depot
        self.preferred_library_path = library_path
        self.lock_storage = lock_storage
        self.lock_dlc_only = lock_dlc_only
        self._is_atom_mode = bool(is_atom_mode or kwargs.get("is_atom_mode", False))
        self._settings = get_settings()
        self._dlc_only_mode = bool(
            dlc_only_mode
            or (self._settings.value(f"dlc_only_mode/{self.app_id}", False, type=bool) if self._settings else False)
        )
        self.refetched_depots = [str(d) for d in (refetched_depots or []) if str(d).strip()]
        self.branch = str(branch or "public")
        self.branches = dict(branches or {"public": {}}); self.branches.setdefault(self.branch, {})
        self.is_bundle_stale = bool(kwargs.get("is_bundle_stale", False))
        self.stale_depots = kwargs.get("stale_depots") or []
        self.current_build_id = str(current_build_id or "").strip()
        if not self.current_build_id and not self.is_bundle_stale and not (self._require_proxy and self._manifest_targets is not None and not self._manifest_targets.get("build_id")):
            self.current_build_id = self._resolve_local_buildid()  # never stale-installed fallback for required unknown-build jobs
        if not self.current_build_id and self.depots and not self.is_bundle_stale:
            for d_data in self.depots.values():
                if isinstance(d_data, dict) and d_data.get("buildid"):
                    self.current_build_id = str(d_data["buildid"]).strip()
                    break
        self._selected_build_id = self.current_build_id
        if self.is_bundle_stale and not self.current_build_id:
            self._try_resolve_historical_buildid_async()
        self._is_build_pinned = bool((self._manifest_targets or {}).get("pinned"))
        self._manifest_overrides: Dict[str, str] = {}
        # Recovered-manifest generation state: the runner is retained on the
        # dialog, the cancel event is replaced per run, and _dialog_closed
        # (set in closeEvent) stops a late completion from accepting.
        self._manifest_generation_runner = None
        self._manifest_generation_cancel = None
        self._dialog_closed = False
        self._recovered_depots_map: Dict[str, str] = {}
        self._is_checking_missing_contents = False
        self._spinner_angle = 0
        self._spinner_timer = QTimer(self)
        self._spinner_timer.timeout.connect(self._on_spinner_tick)

        if isinstance(missing_hubcap_depots, dict):
            if not missing_depots_info:
                # The keys are still worth keeping: we know which depots are
                # missing even before any metadata arrives. The values are
                # reason strings, not per-depot metadata, so seed empty dicts
                # rather than aliasing the whole mapping.
                missing_depots_info = {str(d): {} for d in missing_hubcap_depots}
            self.missing_hubcap_depots = [str(d) for d in missing_hubcap_depots.keys() if str(d).strip()]
        else:
            self.missing_hubcap_depots = [str(d) for d in (missing_hubcap_depots or []) if str(d).strip()]

        if self.missing_hubcap_depots:
            self._is_checking_missing_contents = True
            self._spinner_timer.start(16)

        # Every consumer of this mapping treats the values as per-depot
        # metadata dicts (minfo.get("name"), minfo.get("size"), and the
        # isinstance(d_data, dict) platform checks). Keep that invariant even if
        # a caller hands us something else.
        self.missing_depots_info = {
            str(k): (dict(v) if isinstance(v, dict) else {})
            for k, v in (missing_depots_info or {}).items()
        }
        self.selected_storage_path = None

        try:
            from utils.dlc_helpers import get_owned_dlcs_from_steam, get_injected_dlcs_from_config
            self._steam_owned_dlcs = get_owned_dlcs_from_steam(self.app_id)
            self._injected_dlcs = get_injected_dlcs_from_config(self.app_id)
            from core.steam_helpers import get_owned_steam_appids
            self._is_base_owned = str(self.app_id) in get_owned_steam_appids()
        except Exception as _dlc_init_err:
            logger.debug(f"[DepotSelectionDialog] Could not load owned/injected DLCs: {_dlc_init_err}")
            self._steam_owned_dlcs = set()
            self._injected_dlcs = set()
            self._is_base_owned = False

        self._injection_only = False
        self._config_written = False
        self.dlc_catalog = dlc_catalog or kwargs.get("dlc_catalog") or {}
        if editions or kwargs.get("editions"):
            self._multi_platform_editions = editions or kwargs.get("editions")

    def _load_selection_state(self) -> None:
        """Load DLC-only mode and whether a previous depot selection exists.

        Must run before the table is built: _populate_table reads these to
        decide what to preselect.
        """
        # Load DLC-only mode state
        self._dlc_only_mode = bool(
            self._dlc_only_mode
            or (self._settings.value(f"dlc_only_mode/{self.app_id}", False, type=bool) if self._settings else False)
        )

        # Check if saved depot selections exist from previous sessions
        if self.selected_depots is None and self._settings:
            saved_selection = load_depot_selection(self.app_id, self._settings)
            if saved_selection.selected:
                self.selected_depots = list(saved_selection.selected)

        self._has_saved_selection = bool(self.selected_depots is not None and len(self.selected_depots) > 0)
        self._user_interacted = False

    def get_selected_depots(self):
        if getattr(self, "_injection_only", False):
            return []
        selected = []
        for i in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(i, 0)
            if id_item is None:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased", "dlc_base_locked"):
                continue
            # Exclude depotless DlcData items from download queue
            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))
            if is_depotless:
                continue
            if id_item.checkState() == Qt.CheckState.Checked:
                depot_id = str(id_item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if depot_id and depot_id not in selected:
                    selected.append(depot_id)
        return selected

    def get_selected_dlc_data(self) -> Dict[str, str]:
        """Returns {dlc_app_id: dlc_name} for checked DLC rows in Col 0."""
        checked = {}
        import re
        for r in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(r, 0)
            if not id_item:
                continue
            if id_item.checkState() != Qt.CheckState.Checked:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased", "dlc_base_locked"):
                continue

            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))
            dlc_id = str(id_item.data(Qt.ItemDataRole.UserRole + 1) or "").strip()
            raw_id = str(id_item.data(Qt.ItemDataRole.UserRole) or "").strip()

            target_dlc = ""
            if is_depotless:
                target_dlc = raw_id
            elif dlc_id and dlc_id in self.dlc_catalog:
                target_dlc = dlc_id
            elif raw_id and raw_id in self.dlc_catalog:
                target_dlc = raw_id

            if target_dlc and target_dlc != str(self.app_id):
                config_item = self.table_widget.item(r, 1)
                raw_name = self.dlc_catalog.get(target_dlc) or (config_item.text() if config_item else "") or f"DLC {target_dlc}"
                clean_name = re.sub(r"^\[(?:DLC|SOUNDTRACK|ARTBOOK|WALLPAPER|EN|BR|AR|DE|FR|JA|KO|RU|ES|ZH-CN|ZH-TW)\]\s*", "", raw_name).strip()
                checked[target_dlc] = clean_name or f"DLC {target_dlc}"
        return checked

    def get_config_written(self) -> bool:
        """Returns whether DLC configuration was written to SLSsteam config."""
        return getattr(self, "_config_written", False)


    def get_selected_files(self):
        """Returns the list of custom checked relative file paths."""
        return self.selected_files

    def get_dlc_only_mode(self) -> bool:
        """Returns whether DLC Only mode is enabled for this dialog."""
        return self._dlc_only_mode

    def accept(self):
        if getattr(self, "_is_atom_mode", False):
            if hasattr(self, "_handle_move_to_atom_clicked"):
                self._handle_move_to_atom_clicked()
                return

        selected_depots = self.get_selected_depots()
        checked_dlcs = self.get_selected_dlc_data()

        if not selected_depots and not checked_dlcs:
            ThemedMessageBox.warning(self, "No Depots Selected", "Please select at least one depot or DLC to proceed.")
            return

        if getattr(self, "_require_proxy", False):
            _pre = self._required_accept_preflight(selected_depots, checked_dlcs)
            if _pre is None:
                return
            selected_depots, checked_dlcs = _pre

        # In DLC-only mode, ensure the base AppID never enters AdditionalApps and persist dlc_only_mode
        if getattr(self, "_dlc_only_mode", False):
            try:
                from utils.yaml_config_manager import get_user_config_path, remove_additional_app
                config_path = get_user_config_path()
                if config_path and config_path.exists():
                    remove_additional_app(config_path, self.app_id)
                get_settings().setValue(f"dlc_only_mode/{self.app_id}", True)
            except Exception as e:
                logger.warning(f"[DepotSelectionDialog] DLC-only config update failed: {e}")

        # Auto-inject any checked DLC entitlements into SLSsteam config
        if checked_dlcs:
            try:
                from utils.yaml.dlc import add_dlc_data_batch
                from utils.yaml_config_manager import get_user_config_path

                config_path = get_user_config_path()
                if config_path and config_path.exists():
                    add_dlc_data_batch(config_path, self.app_id, checked_dlcs)
                    self._config_written = True
            except Exception as e:
                logger.warning(f"[DepotSelectionDialog] Auto-injecting checked DLC data failed: {e}")

        # If only depotless DLCs were selected (no files to download)
        if not selected_depots:
            ThemedMessageBox.information(
                self,
                "DLC Mode Saved",
                f"DLC mode is enabled for '{self.game_name}'.\n\n"
                f"✓ Injected {len(checked_dlcs)} DLC(s) into SLSsteam config.\n"
                f"No downloads were queued because no downloadable depot files were selected.",
            )
            self._publish_pending_accepted_selection(); super().accept()
            return

        # 0. On-demand manifest generation for any selected recovered depots that lack files on disk.
        # Runs on a retained TaskRunner off the GUI thread (the required-Stealth
        # refusal above has already happened, so this never runs unrouted);
        # accept() resumes in _continue_accept() when generation settles.
        if hasattr(self, "_recovered_depots_map") and self._recovered_depots_map:
            needs_gen = [
                did for did in selected_depots
                if did in self._recovered_depots_map and not self._is_manifest_on_disk(did, self._recovered_depots_map[did])
            ]
            if needs_gen:
                self._start_recovered_manifest_generation(needs_gen, selected_depots)
                return

        self._continue_accept(selected_depots)

    def _continue_accept(self, selected_depots):
        """Accept tail after any recovered-manifest generation has settled."""
        if not getattr(self, "_require_proxy", False):  # 1b legacy exe guard position
            if not self._verify_executable_selection(selected_depots):
                return
            selected_depots = self.get_selected_depots()

        # 2. Validate storage selection if enabled
        if self.show_storage:
            if not self.selected_storage_path:
                if self.lock_storage:
                    ThemedMessageBox.warning(self, "Install Location Unavailable", "Could not determine the existing install location. Refresh the library and try again.")
                else:
                    ThemedMessageBox.warning(self, "No Storage Selected", "Please select a storage location before proceeding.")
                return

        # Ensure chosen storage library is registered in Steam libraryfolders.vdf (skip for standalone custom folders)
        if self.selected_storage_path:
            try:
                from core.steam_helpers import ensure_steam_library, is_path_in_steam_library
                is_standalone = getattr(self, "selected_is_standalone", False) or not is_path_in_steam_library(self.selected_storage_path)
                if not is_standalone:
                    ensure_steam_library(self.selected_storage_path)
            except Exception as e:
                logger.warning(f"[DepotSelection] Failed to register library in Steam config: {e}")

        # 3. Promote header image to permanent cache since user is downloading
        if hasattr(self, "app_id") and self.app_id:
            ImageFetcher.promote_to_permanent_cache(self.app_id)

        # Remember storage choice if requested
        if hasattr(self, "should_remember_storage") and self.should_remember_storage():
            chosen = self.get_selected_storage()
            if chosen and hasattr(self, "_settings") and self._settings:
                from utils.library_choice import remember_library

                remember_library(chosen, self._settings)
                logger.info(f"[DepotSelection] Remembered default storage library: {chosen}")

        self._publish_pending_accepted_selection(); super().accept()

    def _start_recovered_manifest_generation(self, needs_gen, selected_depots):
        """Generate missing recovered manifests off-thread, then resume accept.

        Cancellation is checked between depots and never terminates the
        worker; the runner is parented to this dialog, so closing the
        dialog bounds shutdown (TaskRunner stop, no terminate) and the
        completion handlers drop late results instead of accepting.
        """
        runner = getattr(self, "_manifest_generation_runner", None)
        if runner is not None and runner.is_running():
            return
        if runner is None:
            runner = TaskRunner(self)
            self._manifest_generation_runner = runner

        from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
        from utils.helpers import get_base_path

        items = [(str(did), str(self._recovered_depots_map[did])) for did in needs_gen]
        manifest_dirs = [
            Path(tempfile.gettempdir()) / "mistwalker_manifests",
            Path(get_base_path()) / "manifests",
        ]
        cancelled = threading.Event()
        self._manifest_generation_cancel = cancelled
        self._dialog_closed = False

        progress = ThemedProgressDialog(f"Generating manifest for {len(needs_gen)} recovered depot(s)...", "Cancel", 0, len(needs_gen), self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        state = {"settled": False}
        progress.canceled.connect(cancelled.set)

        def _paint(idx, total, did):
            from PyQt6 import sip

            if state["settled"] or cancelled.is_set():
                return
            if sip.isdeleted(self) or sip.isdeleted(progress):
                return
            progress.setValue(idx)
            progress.setLabelText(f"Generating manifest for depot {did}...")

        def _worker():
            return _generate_recovered_manifests(
                items,
                manifest_dirs,
                cancelled,
                progress_cb=lambda idx, total, did: post_to_main_thread(_paint, idx, total, did),
            )

        def _settle():
            from PyQt6 import sip

            if state["settled"]:
                return
            state["settled"] = True
            if not sip.isdeleted(progress):
                progress.close()

        def _done(result):
            from PyQt6 import sip

            _settle()
            if sip.isdeleted(self) or getattr(self, "_dialog_closed", False):
                return
            self._manifest_overrides.update(result.get("generated") or {})
            if result.get("cancelled") or cancelled.is_set():
                logger.info("[DepotSelection] Recovered manifest generation cancelled; accept aborted.")
                return
            self._continue_accept(selected_depots)

        def _failed(error):
            from PyQt6 import sip

            _settle()
            if sip.isdeleted(self) or getattr(self, "_dialog_closed", False):
                return
            _exc_type, exc, _tb = error
            logger.error(f"[DepotSelection] Recovered manifest generation failed: {exc}")
            ThemedMessageBox.critical(
                self,
                "Manifest Generation Failed",
                f"Could not generate the recovered manifest(s):\n{exc}",
            )

        progress.show()
        runner.run(_worker, on_finished=_done, on_error=_failed)

    def closeEvent(self, a0):
        """Ensure image fetch and animation timer are cleaned up when dialog closes."""
        # A late manifest-generation completion must never accept a closed
        # dialog; the worker itself is bounded by its TaskRunner parent.
        self._dialog_closed = True
        _cancel = getattr(self, "_manifest_generation_cancel", None)
        if _cancel is not None:
            _cancel.set()
        if hasattr(self, "_spinner_timer") and self._spinner_timer is not None:
            try:
                self._spinner_timer.stop()
            except Exception:
                pass
        if hasattr(self, "fetcher") and self.fetcher is not None:
            try:
                self.fetcher.stop()
            except RuntimeError:
                pass
        if hasattr(self, "retry_fetcher") and self.retry_fetcher is not None:
            try:
                self.retry_fetcher.stop()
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
