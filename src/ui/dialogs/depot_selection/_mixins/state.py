"""Instance state established at construction, plus saved-selection loading."""

import logging

from typing import Dict

from PyQt6.QtCore import QTimer

from ui.dialogs.depot_selection._mixins.branch_build import _capture_public_baseline, _normalize_manifest_targets
from ui.dialogs.depot_selection.operations import operation_label
from utils.depot_selection_store import load_depot_selection
from utils.settings import get_settings

logger = logging.getLogger(__name__)


class DepotStateMixin:
    """Constructor state and timer/signal wiring shared by the other mixins."""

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
        operation=None,
        **kwargs,
    ) -> None:
        """Store every constructor argument and wire up signals and timers.

        Split out of __init__ so the constructor reads as a layout spine. All
        attributes the rest of the class relies on are established here.
        """
        self._depots_enriched_signal.connect(self._on_depots_enriched)
        self._missing_contents_checked_signal.connect(self._on_missing_contents_check_finished)
        self._missing_depots_updated_signal.connect(self._on_missing_depots_updated)
        # Contextual operation resolved before any UI is built (default Download).
        self._operation = operation if operation is not None else kwargs.get("operation")
        self._operation_label = operation_label(self._operation)
        # Headless dialog: no native "Select Depots to ..." title text. The
        # frameless window title (taskbar/accessibility only) carries the
        # game name, mirroring the Game Details overlay pattern.
        _title_name = str(game_name or "").strip()
        if app_id and f"({app_id})" in _title_name:
            _title_name = _title_name.replace(f"({app_id})", "").strip()
        self.setWindowTitle(_title_name or "Depot selection")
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
