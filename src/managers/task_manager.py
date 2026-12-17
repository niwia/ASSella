import functools
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Set

from utils.depot_selection_store import (
    load_depot_selection,
    save_depot_selection,
)

# QObject and pyqtSlot for robust threading
from PyQt6.QtCore import (
    QFileSystemWatcher,
    QObject,
    Qt,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from ui.dialogs.themed_file_dialog import ThemedFileDialog
from ui.dialogs.themed_message_box import ThemedMessageBox

try:
    import psutil
except ImportError:
    psutil = None

from core import steam_helpers
from core.download_status import DownloadStatusSession
from managers.achievements import AchievementsMixin
from managers.emulation.chmod import ChmodMixin
from managers.emulation.goldberg import GoldbergMixin
from managers.emulation.steamless import SteamlessMixin
from managers.finalize import PostInstallMixin
from utils.steam_manifest import get_game_directory
from utils.task_runner import TaskRunner
from utils.yaml_config_manager import is_slssteam_mode_enabled

logger = logging.getLogger(__name__)


def _remove_entries_created_since(game_dir: str, keep: Set[str]) -> int:
    """Delete entries inside ``game_dir`` that were not there when the job began.

    Standalone downloads write straight into the folder the user picked, so a
    cancel cannot simply empty it: the folder may be a shared parent. ``keep``
    is the snapshot taken before the download started, and anything in it is
    left untouched. Returns the number of entries removed.
    """
    removed = 0
    with os.scandir(game_dir) as entries:
        for entry in entries:
            if entry.name in keep:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    os.unlink(entry.path)
                removed += 1
            except OSError as e:
                logger.debug(f"[CancelCleanup] Error removing partial file {entry.path}: {e}")
    return removed


def _job_continuation(method):
    """Guarantee that an async continuation still ends the job on failure.

    The _continue_* helpers below are entry points from TaskRunner signal slots
    rather than from the caller's stack. An exception raised inside one of them
    is swallowed by the excepthook, so without this wrapper nothing would call
    job_finished() and the job would sit in "downloading" forever.
    """

    @functools.wraps(method)
    def wrapper(self, **kwargs):
        try:
            return method(self, **kwargs)
        except Exception:
            logger.exception(
                f"[TaskManager] Unhandled error in {method.__name__}; ending the job as failed."
            )
            self._job_failed = True
            try:
                self.job_finished()
            except Exception:
                logger.exception(
                    "[TaskManager] job_finished() failed while recovering from an error"
                )
        return None

    return wrapper


class _DownloadStatusHostAdapter:
    """Adapt a Qt presenter (UIStateManager API) to the session host API."""

    def __init__(self, presenter, message_box_resolver=None):
        self._presenter = presenter
        self._resolve_message_box = message_box_resolver

    def _sync_message_box(self):
        if self._resolve_message_box is not None:
            self._presenter.message_box_class = self._resolve_message_box()

    def render(self, state):
        self._presenter.render_download_status(state)

    def ask(self, prompt):
        self._sync_message_box()
        return self._presenter.ask_download_prompt(prompt)

    def show_error(self, title, message):
        self._sync_message_box()
        self._presenter.show_download_error(title, message)


class TaskManager(
    PostInstallMixin,
    AchievementsMixin,
    GoldbergMixin,
    ChmodMixin,
    SteamlessMixin,
    QObject,
):
    achievements_checked = pyqtSignal(bool, int)
    handoff_status_updated = pyqtSignal(str)
    steamless_manual_started = pyqtSignal(str)
    steamless_manual_finished = pyqtSignal()

    def __init__(self, main_window):
        super().__init__(parent=main_window)
        self.main_window = main_window
        self.settings = main_window.settings

        self.achievements_checked.connect(
            self._on_achievements_checked, Qt.ConnectionType.QueuedConnection
        )
        self.handoff_status_updated.connect(
            self._on_handoff_status_updated, Qt.ConnectionType.QueuedConnection
        )

        # Task state
        self.speed_monitor_task = None
        self.speed_monitor_runner = None
        self.is_awaiting_speed_monitor_stop = False

        self.zip_task = None
        self.zip_task_runner = None
        self.is_awaiting_zip_task_stop = False

        self.download_task = None
        self.download_runner = None
        self.is_awaiting_download_stop = False
        self.workshop_task = None
        self.workshop_runner = None
        self.is_awaiting_workshop_stop = False
        self.active_workshop_job_id = None
        self.achievement_task = None
        self.achievement_task_runner = None
        self.achievement_worker = None
        self.steamless_task = None

        # Processing state
        self.is_processing = False
        self.is_download_paused = False
        self.is_cancelling = False
        self._download_probe_in_flight = False
        self._handoff_probe_in_flight = False
        # A task may report a failure both through its own ``error`` signal and
        # through the worker's (the task re-raises). Show the dialog once.
        self._error_reported_for_job = False
        # True when the current job failed for a reason other than user
        # cancellation (worker error, hand-off failure, finalisation error).
        # job_finished() used to treat any non-cancelled job as successful.
        self._job_failed = False
        self._finalize_error: Optional[str] = None
        # Required-write transaction outcome, recorded by the finalize
        # worker thread and consumed by _finalize_job_logic. The omega
        # lease is owned by the transaction thread (worker).
        self._finalize_tx_done = False
        self._finalize_tx_outcome = None
        self._finalize_worker_active = False
        self._omega_finalize_lease_cm = None
        self._omega_finalize_lease_owner = None
        self._omega_finalize_lease_dir = None
        self._omega_ack_required = False
        self._omega_ack_ok = True
        self._omega_cleanup_ok = True
        self._omega_consume_error = None
        self._pending_omega_conflict_job = None
        self._omega_conflict_offer_in_flight = False
        self._omega_conflict_retry_scheduled = False
        self.current_job: Optional[str] = None
        self.current_job_metadata: Optional[Dict[str, Any]] = None
        self.game_data: Optional[Dict[str, Any]] = None
        self.current_dest_path: Optional[str] = None
        # Names already in the standalone destination when this job started;
        # cancel cleanup must never delete them.
        self._pre_download_entries: Set[str] = set()
        self.slssteam_mode_was_active = False
        self.library_mode_was_active = False
        self._steamless_success = None
        self._steamless_manual_run = False

        # Job step states
        self._job_steps_completed: Set[str] = set()

        # Progress tracking
        self._steamless_progress_log = []
        self._steamless_game_name = ""
        self._steamless_appid = ""

        # Status tracking
        self._last_steamless_success = None
        self._last_steamless_summary: Optional[Dict[str, Any]] = None
        self._steamless_ran = False
        self._steamless_error = False
        self._last_slscheevo_success = None
        self._last_slscheevo_message = ""
        self._slscheevo_ran = False
        self._slscheevo_error = False
        self._slscheevo_completed = False
        self._waiting_for_achievements = False
        self._game_achievements_count = None

        self._last_ddm_status = "not_run"
        self._last_ddm_status_text = "N/A"
        self._last_slscheevo_status = "not_run"
        self._last_slscheevo_status_text = "N/A"
        self._last_steamless_status = "not_run"
        self._last_steamless_status_text = "N/A"
        self._last_installed_game = None

        # Download metrics and timing
        self._download_start_time = 0.0
        self._download_end_time = 0.0
        self._last_download_duration = 0.0
        self._last_download_size = 0
        self._last_total_size = 0
        self._last_uncompressed_size = 0
        self._last_download_avg_speed = 0.0

        self._delete_files_on_cancel: Optional[bool] = None
        # Lazily built by _download_status_session() (bare __new__ test
        # doubles never run __init__; the adapter binds on first use).
        self._download_status = None

        # Guards for post-download finalization
        self._current_active_step = None
        # Event used to abort the finalize IO thread early on job cancellation.
        self._finalize_cancel_event = threading.Event()

        # Status colors
        self.STATUS_OK = "#00FF00"
        self.STATUS_IN_PROGRESS = "#FFA500"
        self.STATUS_ERROR = "#FF0000"
        self.STATUS_NOT_RUN = "accent"

    @property
    def last_installed_game(self):
        return self._last_installed_game

    def _is_selected_depots_linux(self, selected_depots) -> bool:
        if not self.game_data or not selected_depots:
            return False
        depots = self.game_data.get("depots") or {}
        found_any = False
        for d_id in selected_depots:
            d_data = depots.get(str(d_id)) or {}
            if not d_data:
                # Depot not found in game_data — cannot confirm Linux, skip it
                continue
            found_any = True
            oslist = (d_data.get("oslist") or "").lower()
            desc = (d_data.get("desc") or "").lower()
            is_linux = (
                (oslist == "linux") or ("[linux]" in desc) or ("linux" in desc)
            )
            if not is_linux:
                return False
        # Only return True if we actually verified at least one depot is Linux
        return found_any

    def _is_current_job_linux(self) -> bool:
        if not self.game_data:
            return False
        selected_depots = self.game_data.get("selected_depots_list")
        return self._is_selected_depots_linux(selected_depots)

    def _init_simplified_stages(self, selected_depots=None):
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            st = self.main_window.simplified_terminal
            st.reset_stages()

            # Check Steamless status
            auto_run_steamless = self.settings.value(
                "auto_run_steamless_post_install", True, type=bool
            )
            steamless_enabled = auto_run_steamless and self.settings.value(
                "use_steamless", False, type=bool
            )
            steamless_aio_enabled = auto_run_steamless and self.settings.value(
                "use_steamless_aio", False, type=bool
            )

            depots_to_check = selected_depots or (
                self.game_data.get("selected_depots_list")
                if self.game_data
                else None
            )

            if not (steamless_enabled or steamless_aio_enabled):
                st.set_stage_status("steamless", "skipped")
            elif depots_to_check and self._is_selected_depots_linux(
                depots_to_check
            ):
                st.set_stage_status("steamless", "skipped_linux")
            else:
                st.set_stage_status("steamless", "pending")

            # Check Achievements status
            achievements_enabled = self.settings.value(
                "generate_achievements", False, type=bool
            )
            if not achievements_enabled:
                st.set_stage_status("achievements", "skipped")
            else:
                st.set_stage_status("achievements", "pending")

    def start_zip_processing(self, zip_path, metadata=None):
        self.is_processing = True
        self.current_job = zip_path
        self.current_job_metadata = metadata or {}

        self._job_steps_completed.clear()

        # If package was already preprocessed in ZipImportConfirmationDialog,
        # proceed directly to depot selection without flashing the download screen
        preprocessed = (metadata or {}).get("preprocessed_game_data")
        if preprocessed:
            logger.info(
                f"Using preprocessed package data for {zip_path}; launching depot selection directly."
            )
            QTimer.singleShot(
                0, lambda data=preprocessed: self._on_zip_processed(data)
            )
            return

        self._init_simplified_stages()
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            st = self.main_window.simplified_terminal
            if hasattr(st, "dl_text_2_0") and st.dl_text_2_0:
                st.dl_text_2_0.setText("Extracting Manifest Files")
            game_name = (metadata or {}).get("game_name") or os.path.basename(
                zip_path
            )
            appid_val = str((metadata or {}).get("appid") or "")
            st.set_stage_status("download", "in_progress")
            st.show_active_job(game_name, appid=appid_val)

        if self.main_window:
            self.main_window.progress_bar.setVisible(True)
            self.main_window.progress_bar.setRange(0, 0)
            self.main_window.drop_text_label.setText(
                f"Processing: {os.path.basename(zip_path)}"
            )

        from core.tasks.process_zip_task import ProcessZipTask

        self.zip_task = ProcessZipTask()
        self.zip_task_runner = TaskRunner()
        self.is_awaiting_zip_task_stop = True
        self.zip_task_runner.cleanup_complete.connect(self._on_zip_task_stopped)

        worker = self.zip_task_runner.run(
            self.zip_task.run, zip_path, self.current_job_metadata
        )
        worker.finished.connect(self._on_zip_processed)
        worker.error.connect(self._handle_task_error)

    def _on_zip_processed(self, game_data):
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            self.main_window.simplified_terminal.set_stage_status(
                "download", "completed"
            )

        self.main_window.progress_bar.setRange(0, 100)
        self.main_window.progress_bar.setValue(100)

        # Accepted-record anchor: capture + validate the frozen record
        # BEFORE any parser merge can touch identity fields. The record
        # (written by apply_accepted_selection at dialog accept) is the
        # authoritative branch/build/targets/pin/route for this job;
        # parser enrichment may add keys/names/sizes but must never
        # override it. Invalid records fail closed with no dispatch.
        accepted_record = None
        _parser_identity_mismatch = False
        # Resume precedence: a saved resume's canonical intent/spec owns
        # branch/build/targets/remaining scope. An old UI
        # ``_accepted_selection`` record retained on queued metadata
        # must never override it (or re-expand remaining depots to the
        # full accepted selection) - skip the record entirely here,
        # mirroring the _job_require_proxy resume exemption.
        _is_resume_job = (
            isinstance(game_data, dict) and game_data.get("from_omega_resume")
        ) or (
            isinstance(self.current_job_metadata, dict)
            and self.current_job_metadata.get("from_omega_resume")
        )
        if (
            not _is_resume_job
            and isinstance(self.current_job_metadata, dict)
            and "_accepted_selection" in self.current_job_metadata
        ):
            from utils.download_selection import freeze_accepted_selection

            _raw_record = self.current_job_metadata.get("_accepted_selection")
            try:
                if not isinstance(_raw_record, dict):
                    raise ValueError("invalid accepted download selection")
                accepted_record = freeze_accepted_selection(
                    branch=_raw_record.get("branch"),
                    targets=_raw_record.get("targets"),
                    build_id=_raw_record.get("build_id"),
                    pinned=_raw_record.get("pinned"),
                    require_proxy=bool(
                        _raw_record.get("require_proxy")
                        or self.current_job_metadata.get("require_proxy")
                        or self.current_job_metadata.get("_require_proxy")
                    ),
                )
                # Parser identity mismatch is judged NOW, before the
                # legacy merge/pin blocks can relabel the merged dict's
                # build back to the frozen one (which would make foreign
                # reparsed GIDs look same-identity to the shared apply).
                from utils.download_selection import positive_uint64_id

                _parser_build = (
                    positive_uint64_id(game_data.get("buildid"))
                    if isinstance(game_data, dict)
                    else None
                )
                _parser_branch = (
                    game_data.get("branch").strip()
                    if isinstance(game_data, dict)
                    and isinstance(game_data.get("branch"), str)
                    and game_data.get("branch").strip()
                    else None
                )
                _parser_identity_mismatch = bool(
                    (
                        _parser_build is not None
                        and accepted_record["build_id"] is not None
                        and _parser_build != accepted_record["build_id"]
                    )
                    or (
                        _parser_branch is not None
                        and _parser_branch != accepted_record["branch"]
                    )
                )
            except Exception:
                _record_msg = (
                    "This job carries an invalid accepted depot selection "
                    "snapshot; refusing to download with stale or guessed "
                    "manifest targets. Retry the update. No direct "
                    "download was attempted."
                )
                logger.error(f"[TaskManager] {_record_msg}")
                self._handle_task_error((RuntimeError, _record_msg, None))
                return

        # Merge pre-assembled metadata (from SmartUpdateTask or JobQueueManager) if present
        if self.current_job_metadata:
            merged = dict(self.current_job_metadata)
            if accepted_record is not None and isinstance(
                merged.get("manifests"), dict
            ):
                # Detach the nested map so the legacy merge below cannot
                # pollute the queued metadata identity in place.
                merged["manifests"] = dict(merged["manifests"])
            if game_data:
                if "manifests" in game_data:
                    if not merged.get("_smart_update"):
                        merged.setdefault("manifests", {}).update(
                            game_data.get("manifests", {})
                        )
                    else:
                        for m_k, m_v in game_data.get("manifests", {}).items():
                            merged.setdefault("manifests", {}).setdefault(
                                m_k, m_v
                            )

                # Deep merge for depots: ensure freshly parsed depot keys and info from game_data
                # are always preserved and never clobbered by keyless metadata (e.g. from Steam .acf)
                if "depots" in game_data and game_data["depots"]:
                    merged_depots = dict(merged.get("depots") or {})
                    for d_id, d_info in game_data["depots"].items():
                        if d_id not in merged_depots:
                            merged_depots[d_id] = dict(d_info)
                        else:
                            merged_item = dict(merged_depots[d_id])
                            merged_item.update(
                                {
                                    k: v
                                    for k, v in d_info.items()
                                    if v is not None
                                }
                            )
                            if not merged_item.get("key") and d_info.get("key"):
                                merged_item["key"] = d_info["key"]
                            merged_depots[d_id] = merged_item
                    merged["depots"] = merged_depots

                for k, v in game_data.items():
                    if k in ("manifests", "depots"):
                        continue
                    if k not in merged or merged[k] is None:
                        merged[k] = v

                # If game_data has a freshly parsed buildid and this is not a rollback/pin,
                # adopt the fresh buildid from the zip package over stale metadata
                if (
                    game_data.get("buildid")
                    and not merged.get("_verify_installed")
                    and not merged.get("pin_build")
                    and not merged.get("is_rollback")
                    and not merged.get("_is_rollback")
                ):
                    merged["buildid"] = game_data["buildid"]

            game_data = merged

            if "manifest_overrides" in merged and merged["manifest_overrides"]:
                overrides = merged["manifest_overrides"]
                if isinstance(overrides, dict) and overrides:
                    if "manifests" not in game_data:
                        game_data["manifests"] = {}
                    for d_id, m_id in overrides.items():
                        game_data["manifests"][str(d_id)] = str(m_id)
                        if (
                            "depots" in game_data
                            and str(d_id) in game_data["depots"]
                        ):
                            if isinstance(
                                game_data["depots"][str(d_id)], dict
                            ):
                                game_data["depots"][str(d_id)][
                                    "manifest_id"
                                ] = str(m_id)
                    logger.info(
                        f"[TaskManager] Applied manifest overrides: {overrides}"
                    )

            if merged.get("pin_build"):
                pinned_bid = merged.get("pinned_build_id") or merged.get(
                    "buildid"
                )
                if pinned_bid:
                    game_data["buildid"] = str(pinned_bid)
                    game_data["_is_rollback"] = True

        self.game_data = game_data

        if accepted_record is not None:
            # Reapply the frozen accepted record over the parser merge:
            # enrichment fields (depot keys/names/sizes) survive, but
            # branch/build/targets/pin/route/selected IDs are exactly
            # the accepted selection on BOTH actual job dicts - a
            # reparsed newer build or foreign GIDs never relabel them.
            from utils.download_selection import apply_accepted_selection

            try:
                for _carrier in (
                    self.game_data,
                    self.current_job_metadata,
                ):
                    if not isinstance(_carrier, dict):
                        continue
                    if _parser_identity_mismatch and isinstance(
                        _carrier.get("manifests"), dict
                    ):
                        # Foreign-build GIDs merged in by the parser are
                        # not same-identity enrichment: drop them from
                        # the authoritative map before applying, so the
                        # shared apply cannot preserve-relabeled them.
                        _carrier["manifests"] = dict(
                            accepted_record["targets"]
                        )
                    _updated = apply_accepted_selection(
                        _carrier, accepted_record
                    )
                    _carrier.clear()
                    _carrier.update(_updated)
            except Exception:
                _record_msg = (
                    "This job carries an invalid accepted depot selection "
                    "snapshot; refusing to download with stale or guessed "
                    "manifest targets. Retry the update. No direct "
                    "download was attempted."
                )
                logger.error(f"[TaskManager] {_record_msg}")
                self._handle_task_error((RuntimeError, _record_msg, None))
                return

        if self.game_data and self.game_data.get("depots"):
            pre_selected = (self.current_job_metadata or {}).get(
                "selected_depots_list"
            )
            if pre_selected:
                self.game_data["selected_depots_list"] = pre_selected
                pre_dlcs = (self.current_job_metadata or {}).get(
                    "selected_dlc_appids"
                )
                if pre_dlcs is not None:
                    self.game_data["selected_dlc_appids"] = pre_dlcs
                library_dest = (self.current_job_metadata or {}).get(
                    "library_path"
                ) or (self.game_data or {}).get("library_path")
                # Persist confirmed pre-selection so future updates recall it
                appid = str((self.game_data or {}).get("appid", ""))
                depots = (self.game_data or {}).get("depots") or {}
                if appid and pre_selected:
                    if save_depot_selection(appid, pre_selected, depots, self.settings):
                        logger.info(
                            f"Persisted pre-selected depot selection for AppID {appid}: {pre_selected}"
                        )
                self._start_download_with_destination(
                    pre_selected, library_dest
                )
            else:
                self._show_depot_selection_dialog()
        else:
            ThemedMessageBox.warning(
                self.main_window,
                "No Depots Found",
                "Zip file processed, but no downloadable depots were found.",
            )
            self.job_finished()

    def _show_depot_selection_dialog(self):
        # Deferred import to prevent circular dependency
        from ui.dialogs.depotselection import DepotSelectionDialog

        game_data = self.game_data
        if not game_data:
            self.job_finished()
            return

        appid = str(game_data.get("appid", ""))
        depots = game_data.get("depots") or {}

        # Load any previously saved depot selection so the dialog restores ticks
        saved_selection = (
            list(load_depot_selection(appid, self.settings).selected) if appid else None
        )
        if appid and not saved_selection:
            # Fallback: if not in QSettings, check if the game is already installed with an ACF containing InstalledDepots
            acf_installed = (self.game_data or {}).get("installed_depots")
            if acf_installed and isinstance(acf_installed, list):
                saved_selection = [str(d) for d in acf_installed]

        from utils.paths import is_valid_download_directory

        auto_skip_single_choice = self.settings.value(
            "auto_skip_single_choice", True, type=bool
        )
        default_dl = self.settings.value(
            "default_download_directory", "", type=str
        )
        has_default_dl = bool(
            default_dl and is_valid_download_directory(default_dl)
        )
        missing_depots = (self.game_data or {}).get(
            "missing_depots_from_hubcap"
        ) or []
        is_single = len(depots) == 1

        enable_at0m = sys.platform == "linux" and self.settings.value(
            "enable_at0m",
            self.settings.value("enable_vapor", True, type=bool),
            type=bool,
        )
        at0m_action = self.settings.value(
            "at0m_default_download_action",
            self.settings.value(
                "vapor_default_download_action", "ask", type=str
            ),
            type=str,
        )
        is_vapor_native = enable_at0m and (at0m_action == "native")

        # In AT0-M native mode, immediately hand off without dialog or timer
        if is_vapor_native:
            selected_depots = list(depots.keys())
            if self.game_data:
                self.game_data["selected_depots_list"] = selected_depots
            self._start_download_with_destination(selected_depots, "")
            return

        from utils.dlc_helpers import is_dlc_only_context

        is_dlc_only = is_dlc_only_context(
            appid, self.game_data, self.current_job_metadata
        )
        show_timer = (
            is_single
            and auto_skip_single_choice
            and has_default_dl
            and not is_dlc_only
        )

        if show_timer:
            from ui.dialogs.single_depot_timer_dialog import (
                SingleDepotTimerDialog,
            )

            dlg = SingleDepotTimerDialog(
                self.main_window,
                "Single Depot Option",
                "Game has only one depot.\n\nProceed to download and add it to queue?",
                seconds=3,
            )
            res = dlg.exec()
            if res == SingleDepotTimerDialog.ACTION_YES:
                selected_depots = list(depots.keys())
                if self.game_data:
                    self.game_data["selected_depots_list"] = selected_depots
                # Persist single-depot selection
                if appid and selected_depots:
                    save_depot_selection(appid, selected_depots, depots, self.settings)
                single_dest = (
                    (self.current_job_metadata or {}).get("library_path")
                    or (self.game_data or {}).get("library_path")
                    or default_dl
                )
                self._start_download_with_destination(
                    selected_depots, single_dest
                )
                return
            elif res == SingleDepotTimerDialog.ACTION_MANUAL:
                pass
            else:
                self.job_finished()
                return

        pref_lib = (self.current_job_metadata or {}).get("library_path") or (
            self.game_data or {}
        ).get("library_path")
        show_storage = not is_vapor_native
        lock_storage_tm = False
        try:
            gm_tm = getattr(self.main_window, "game_manager", None)
            get_game_tm = (
                getattr(gm_tm, "get_game", None) if gm_tm is not None else None
            )
            if (
                callable(get_game_tm)
                and appid
                and appid not in ("0", "N/A", "unknown")
            ):
                known_tm = get_game_tm(str(appid))
                lock_storage_tm = bool(
                    isinstance(known_tm, dict) and known_tm.get("library_path")
                )
        except Exception as e:
            logger.debug(f"[TaskManager] storage lock check failed: {e}")
        # Compute the job's authoritative target snapshot ONCE: the dialog
        # must open on the JOB's branch (not its public default) carrying
        # the transported targets, and the accepted branch/map are read
        # back after exec below. The effective branch comes from the job
        # carriers only - never re-read from settings.
        target_snapshot = self._depot_manifest_targets()
        _snap_branch = (
            target_snapshot.get("branch")
            if isinstance(target_snapshot, dict)
            else None
        )
        dialog_branch = (
            _snap_branch.strip()
            if isinstance(_snap_branch, str) and _snap_branch.strip()
            else "public"
        )
        dialog_build_id = (
            (target_snapshot.get("build_id") or "")
            if isinstance(target_snapshot, dict)
            else ""
        )
        self.main_window.ui_state.depot_dialog = DepotSelectionDialog(
            game_data["appid"],
            game_data["game_name"],
            game_data["depots"],
            game_data.get("header_url"),
            self.main_window,
            selected_depots=saved_selection,
            is_single_depot=is_single,
            missing_hubcap_depots=missing_depots,
            missing_depots_info=(self.game_data or {}).get(
                "missing_depots_info"
            ),
            library_path=pref_lib,
            refetched_depots=(self.game_data or {}).get("refetched_depots"),
            show_storage=show_storage,
            lock_storage=lock_storage_tm,
            require_proxy=self._job_require_proxy(),
            branch=dialog_branch,
            current_build_id=dialog_build_id,
            manifest_targets=target_snapshot,
        )

        if self.main_window.ui_state.depot_dialog.exec():
            selected_depots = (
                self.main_window.ui_state.depot_dialog.get_selected_depots()
            )
            selected_dlc_data = (
                self.main_window.ui_state.depot_dialog.get_selected_dlc_data()
            )
            selected_files = (
                self.main_window.ui_state.depot_dialog.get_selected_files()
            )
            selected_storage = (
                self.main_window.ui_state.depot_dialog.get_selected_storage()
            )
            depot_dlg = self.main_window.ui_state.depot_dialog
            if hasattr(depot_dlg, "should_remember_storage") and depot_dlg.should_remember_storage():
                if selected_storage:
                    from utils.library_choice import remember_library
                    remember_library(selected_storage, self.settings)
                    logger.info(f"[TaskManager] Remembered storage library: {selected_storage}")
            if self._job_require_proxy():
                # Required-contract jobs only: capture the dialog's ONE
                # accepted snapshot after exec, derive the dispatch
                # selection from its target keys (frozen insertion
                # order - the separate get_selected_depots() value
                # above may diverge and is not authoritative here), and
                # apply it to the exact job dicts
                # _start_download/_prepare consume, replacing any
                # source-bundle GIDs. Missing/invalid snapshot fails the
                # job closed here, before any dispatch below. Unflagged
                # legacy jobs keep their existing behavior untouched.
                accepted = self._apply_accepted_depot_targets(depot_dlg)
                if accepted is False:
                    return
                selected_depots = list(accepted["targets"].keys())
            if self.game_data:
                self.game_data["selected_depots_list"] = selected_depots
                self.game_data["selected_dlc_appids"] = list(
                    selected_dlc_data.keys()
                )
                if selected_files:
                    self.game_data["selected_files_list"] = selected_files
                if hasattr(depot_dlg, "is_standalone_storage_selected"):
                    self.game_data["is_standalone"] = bool(
                        depot_dlg.is_standalone_storage_selected()
                    )

            if not selected_depots:
                self.job_finished()
                return

            if self.settings.value("demo_mode", False, type=bool):
                logger.info(
                    "[DemoMode] Demo Mode active: reached depot selection successfully. Skipping download and caching."
                )
                ThemedMessageBox.information(
                    self.main_window,
                    "Demo Mode Active",
                    "Demo Mode: Reached the depot selection screen successfully!\n\n"
                    "Local caching and downloads are disabled in Demo Mode.",
                )
                self.job_finished()
                return

            # Persist the confirmed selection to QSettings so future updates recall it
            if appid and selected_depots:
                if save_depot_selection(appid, selected_depots, depots, self.settings):
                    logger.info(
                        f"Saved depot selection for AppID {appid}: {selected_depots}"
                    )

            self._start_download_with_destination(
                selected_depots, selected_storage
            )
        else:
            # User cancelled — do NOT save anything
            self.job_finished()

    def _start_download_with_destination(self, selected_depots, dest_path=None):
        if not dest_path:
            dest_path = self._get_destination_path()
        if dest_path:
            self._start_download(selected_depots, dest_path)
        else:
            self.job_finished()

    def _get_destination_path(self):
        from utils.paths import is_valid_download_directory

        current_job_metadata = self.current_job_metadata or {}
        existing_library_path = current_job_metadata.get("library_path") or (
            self.game_data or {}
        ).get("library_path")
        if existing_library_path and is_valid_download_directory(
            existing_library_path
        ):
            if is_slssteam_mode_enabled():
                self._handle_slssteam_mode()
            return existing_library_path

        default_dl_dir = self.settings.value("default_download_directory", "")
        if default_dl_dir and is_valid_download_directory(default_dl_dir):
            if is_slssteam_mode_enabled():
                self._handle_slssteam_mode()
            return default_dl_dir

        slssteam_mode = is_slssteam_mode_enabled()
        library_mode = self.settings.value("library_mode", False, type=bool)
        from_web = current_job_metadata.get("from_web_ui", False)
        is_headless = os.environ.get("QT_QPA_PLATFORM") == "offscreen" or (
            self.main_window and not self.main_window.isVisible()
        )

        if slssteam_mode:
            self._handle_slssteam_mode()
            return self._get_library_destination_path()
        elif library_mode:
            return self._get_library_destination_path()
        else:
            if from_web or is_headless:
                libraries = steam_helpers.get_steam_libraries()
                if libraries:
                    return libraries[0]
                default_dir = os.path.expanduser(
                    "~/.local/share/ACCELA/downloads"
                )
                os.makedirs(default_dir, exist_ok=True)
                return default_dir
            return ThemedFileDialog.getExistingDirectory(
                self.main_window, "Select Destination Folder"
            )

    def _get_library_destination_path(self):
        # Deferred import
        from ui.dialogs.steamlibrary import SteamLibraryDialog

        libraries = steam_helpers.get_steam_libraries()
        if libraries:
            auto_skip_single_choice = self.settings.value(
                "auto_skip_single_choice", True, type=bool
            )
            if auto_skip_single_choice and len(libraries) == 1:
                return libraries[0]

            current_job_metadata = self.current_job_metadata or {}
            from_web = current_job_metadata.get("from_web_ui", False)
            is_headless = os.environ.get("QT_QPA_PLATFORM") == "offscreen" or (
                self.main_window and not self.main_window.isVisible()
            )
            if from_web or is_headless:
                return libraries[0]

            accent_c = self.settings.value(
                "accent_color", "#6c5ce7", type=str
            )
            dialog = SteamLibraryDialog(
                libraries, self.main_window, accent_color=accent_c
            )
            if dialog.exec():
                if hasattr(dialog, "is_standalone_selected"):
                    if self.game_data:
                        self.game_data["is_standalone"] = bool(
                            dialog.is_standalone_selected()
                        )
                return dialog.get_selected_path()
            else:
                return None
        else:
            current_job_metadata = self.current_job_metadata or {}
            from_web = current_job_metadata.get("from_web_ui", False)
            is_headless = os.environ.get("QT_QPA_PLATFORM") == "offscreen" or (
                self.main_window and not self.main_window.isVisible()
            )
            if from_web or is_headless:
                default_dir = os.path.expanduser(
                    "~/.local/share/ACCELA/downloads"
                )
                os.makedirs(default_dir, exist_ok=True)
                return default_dir
            ThemedMessageBox.warning(
                self.main_window,
                "No Steam Library Found",
                "Steam has not initialized any library folders yet.\n\n"
                "Please install at least one free game using the Steam client to generate your library folders, then restart ASSella to continue.",
            )
            return None

    def _handle_slssteam_mode(self):
        # Deferred import
        from ui.dialogs.dlcselection import DlcSelectionDialog

        game_data = self.game_data
        if not game_data:
            return

        if sys.platform == "win32" and game_data.get("dlcs"):
            dlc_dialog = DlcSelectionDialog(
                game_data["dlcs"], self.main_window
            )
            if dlc_dialog.exec():
                game_data["selected_dlcs"] = dlc_dialog.get_selected_dlcs()

    def _start_download(self, selected_depots, dest_path):
        if not self.game_data:
            self.job_finished()
            return

        # Reset step tracker for this new download phase
        self._job_steps_completed.clear()

        self.current_dest_path = dest_path
        self.slssteam_mode_was_active = is_slssteam_mode_enabled()
        self.library_mode_was_active = self.settings.value(
            "library_mode", False, type=bool
        )
        self.is_cancelling = False

        # Determine if this is an update to a pre-existing installation
        self._pre_existing_install = False
        if dest_path and self.game_data:
            try:
                steamapps_dir = os.path.join(dest_path, "steamapps")
                acf_path = os.path.join(
                    steamapps_dir,
                    f"appmanifest_{self.game_data.get('appid', '')}.acf",
                )
                if os.path.exists(acf_path):
                    self._pre_existing_install = True
                else:
                    game_dir = get_game_directory(dest_path, self.game_data)
                    if os.path.isdir(game_dir):
                        with os.scandir(game_dir) as entries:
                            if any(entries):
                                self._pre_existing_install = True
            except Exception as e:
                logger.error(
                    f"Error checking pre-existing installation status: {e}"
                )

        # Snapshot the destination so cancel cleanup can tell files this job
        # created from files that were already there. It must never delete a
        # user's pre-existing folder contents (the folder may be a shared
        # parent such as ~/Games).
        self._pre_download_entries = set()
        if dest_path and self.game_data:
            try:
                game_dir = get_game_directory(dest_path, self.game_data)
                if game_dir and os.path.isdir(game_dir):
                    self._pre_download_entries = set(os.listdir(game_dir))
            except Exception as e:
                logger.debug(f"Could not snapshot download destination {dest_path}: {e}")

        self._last_steamless_success = None
        self._last_slscheevo_success = None
        self._last_slscheevo_message = ""
        self._steamless_ran = False
        self._steamless_error = False
        self._steamless_progress_log = []
        self._slscheevo_ran = False
        self._slscheevo_error = False
        self._slscheevo_completed = False
        self._waiting_for_achievements = False
        self._game_achievements_count = None

        # Reset per-job finalize guards
        self._current_active_step = None
        self._finalize_cancel_event.clear()

        self._download_start_time = time.time()
        self._download_end_time = 0.0
        self._last_download_duration = 0.0
        self._last_download_size = 0
        self._last_total_size = 0
        self._last_uncompressed_size = 0
        self._last_download_avg_speed = 0.0
        job_type = (
            self.game_data.get("job_type", "download")
            if self.game_data
            else "download"
        )
        action_verb = "Validating" if job_type == "verify" else "Downloading"
        action_noun = (
            "Validating Game Files"
            if job_type == "verify"
            else "Downloading Game Files"
        )

        self._last_ddm_status = "in_progress"
        self._last_ddm_status_text = f"{action_verb}..."
        self._last_slscheevo_status = "not_run"
        self._last_slscheevo_status_text = "N/A"
        self._last_steamless_status = "not_run"
        self._last_steamless_status_text = "N/A"

        logger.debug(f"{action_verb} started; GIF animation removed.")
        self._update_status_button_color()
        self._download_status_session().start(
            self.game_data.get("game_name", ""),
            job_type=job_type,
            job_label=os.path.basename(self.current_job or "")
            if self.current_job
            else (self.game_data.get("game_name", "") or ""),
        )

        self._init_simplified_stages(selected_depots)
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            st = self.main_window.simplified_terminal
            if hasattr(st, "dl_text_2_0") and st.dl_text_2_0:
                st.dl_text_2_0.setText(action_noun)
            game_name = self.game_data.get("game_name", "Game")
            appid_val = str(self.game_data.get("appid") or "")
            st.set_stage_status("download", "in_progress")
            st.show_active_job(game_name, appid=appid_val)

        # ── Choose download backend ──────────────────────────────────────────
        enable_at0m = sys.platform == "linux" and self.settings.value(
            "enable_at0m",
            self.settings.value("enable_vapor", True, type=bool),
            type=bool,
        )
        at0m_action = self.settings.value(
            "at0m_default_download_action",
            self.settings.value(
                "vapor_default_download_action", "ask", type=str
            ),
            type=str,
        )
        legacy_native = self.settings.value(
            "use_native_steam_download", True, type=bool
        )

        explicit_backend = (
            self.game_data.get("download_backend") if self.game_data else None
        )
        appid_str = (
            str(self.game_data.get("appid", "")).strip()
            if self.game_data
            else ""
        )
        game_title = (
            self.game_data.get("game_name", f"App {appid_str}")
            if self.game_data
            else f"App {appid_str}"
        )
        accent_c = getattr(self.main_window, "accent_color", "#6c5ce7")

        use_native_steam = False
        action_mode = "ask"

        is_rollback_requested = bool(
            (self.game_data and self.game_data.get("_is_rollback"))
            or (
                self.current_job_metadata
                and self.current_job_metadata.get("is_rollback")
            )
        )

        from utils.game_modes import is_standalone_game
        is_standalone = is_standalone_game(self.game_data)

        if is_standalone:
            logger.info(
                f"[TaskManager] Standalone custom folder game '{game_title}' — using ASSella Downloader backend"
            )
            use_native_steam = False
        elif (
            explicit_backend == "assella"
            or is_rollback_requested
            or (self.game_data and self.game_data.get("from_omega_resume"))
        ):
            # Omega resumes always stay on the ASSella/Omega pipeline: the
            # saved Rust job (and its proxy_present guard) must be resumed,
            # never converted into a native-steam handoff or a fresh job.
            logger.info(
                f"[TaskManager] Job explicitly requested ASSella Downloader "
                f"{'(Rollback/Downgrade)' if is_rollback_requested else ''} for '{game_title}'"
            )
            use_native_steam = False
        elif explicit_backend == "native":
            logger.info(
                f"[TaskManager] Job explicitly requested Native Steam for '{game_title}'"
            )
            use_native_steam = True
            action_mode = "handoff"
        elif getattr(self, "_pre_existing_install", False):
            is_plugin_game = False
            if self.game_data:
                if (
                    self.game_data.get("is_plugin_game")
                    or self.game_data.get("source") == "Plugin/Native"
                    or self.game_data.get("is_vapor")
                    or self.game_data.get("is_atom")
                ):
                    is_plugin_game = True
                elif appid_str and appid_str not in ("0", "N/A", "unknown"):
                    try:
                        from utils.plugin_games import get_plugin_game

                        if get_plugin_game(appid_str):
                            is_plugin_game = True
                    except Exception:
                        pass

            is_accela_game = False
            if self.game_data:
                if self.game_data.get(
                    "source"
                ) == "ACCELA" or self.game_data.get("accela_marker_path"):
                    is_accela_game = True
                else:
                    try:
                        game_dir = get_game_directory(dest_path, self.game_data)
                        if game_dir and os.path.isdir(game_dir):
                            for m in (
                                ".assella",
                                ".ASSELLA",
                                ".accela",
                                ".depotdownloader",
                                ".ACCELA",
                                ".DepotDownloader",
                            ):
                                if os.path.exists(os.path.join(game_dir, m)):
                                    is_accela_game = True
                                    break
                    except Exception:
                        pass

            if is_plugin_game and not is_accela_game:
                logger.info(
                    f"[TaskManager] Update for pre-existing Plugin/Native Steam game '{game_title}' — "
                    "defaulting to handoff"
                )
                use_native_steam = True
                action_mode = "handoff"
            else:
                logger.info(
                    f"[TaskManager] Update for pre-existing ACCELA game '{game_title}' — "
                    "using ASSella Downloader backend"
                )
                use_native_steam = False
        elif enable_at0m:
            if at0m_action == "native":
                use_native_steam = True
                action_mode = "handoff"
            elif at0m_action == "assella":
                use_native_steam = False
            else:  # "ask"
                from ui.dialogs.download_backend_dialog import (
                    BACKEND_ASSELLA,
                    BACKEND_CANCEL,
                    BACKEND_NATIVE_STEAM,
                    DownloadBackendDialog,
                )

                dlg = DownloadBackendDialog(
                    parent=self.main_window,
                    app_id=appid_str,
                    game_name=game_title,
                    accent_color=accent_c,
                )
                dlg.exec()
                choice = dlg.get_choice()
                if choice == BACKEND_CANCEL:
                    logger.info(
                        "[TaskManager] User cancelled download backend selection"
                    )
                    self.job_finished()
                    return
                elif choice == BACKEND_ASSELLA:
                    use_native_steam = False
                elif choice == BACKEND_NATIVE_STEAM:
                    use_native_steam = True
                    start_mode = self.settings.value(
                        "at0m_start_download_action",
                        self.settings.value(
                            "vapor_start_download_action", "ask", type=str
                        ),
                        type=str,
                    )
                    action_mode = start_mode or "ask"
        elif legacy_native:
            use_native_steam = True
            action_mode = self.settings.value(
                "at0m_start_download_action",
                self.settings.value(
                    "vapor_start_download_action", "ask", type=str
                ),
                type=str,
            )

        # Required-route jobs must never reach the native backend: refuse
        # HERE, before the platform-compatibility probe below (which makes
        # its own direct metadata requests) and before any native dialog.
        # Unflagged jobs are untouched.
        if use_native_steam and self._fail_required_route_unsupported("Native Steam"):
            return

        if not use_native_steam:
            self._continue_start_download(
                dest_path=dest_path,
                selected_depots=selected_depots,
                appid_str=appid_str,
                game_title=game_title,
                accent_c=accent_c,
                use_native_steam=False,
                action_mode=action_mode,
                is_mismatch=False,
                mismatch_details={},
            )
            return

        # A duplicate request while the previous probe is still running would start a
        # second continuation against the same job. Ignore it; the first one owns the job.
        if getattr(self, "_download_probe_in_flight", False):
            logger.warning(
                f"[TaskManager] Ignoring duplicate download request for {appid_str}: "
                "the platform compatibility probe for the running job is still in progress."
            )
            return
        self._download_probe_in_flight = True

        self._download_status_session().set_speed(
            "Checking platform compatibility..."
        )

        def _probe_download_mismatch():
            try:
                from core.native_steam.compat_tool import (
                    check_native_steam_platform_mismatch,
                )
                return check_native_steam_platform_mismatch(
                    appid=appid_str,
                    available_depots=selected_depots,
                    game_name=game_title,
                )
            except Exception as e:
                logger.debug(f"[TaskManager] Error during platform mismatch check: {e}")
                return False, {}

        def _on_dl_probe_done(res):
            self._download_probe_in_flight = False
            is_mm, mm_det = res if isinstance(res, tuple) and len(res) == 2 else (False, {})
            self._continue_start_download(
                dest_path=dest_path,
                selected_depots=selected_depots,
                appid_str=appid_str,
                game_title=game_title,
                accent_c=accent_c,
                use_native_steam=True,
                action_mode=action_mode,
                is_mismatch=is_mm,
                mismatch_details=mm_det,
            )

        def _on_dl_probe_err(err):
            self._download_probe_in_flight = False
            logger.debug(f"[TaskManager] Platform mismatch probe error: {err}")
            self._continue_start_download(
                dest_path=dest_path,
                selected_depots=selected_depots,
                appid_str=appid_str,
                game_title=game_title,
                accent_c=accent_c,
                use_native_steam=True,
                action_mode=action_mode,
                is_mismatch=False,
                mismatch_details={},
            )

        self._download_probe_runner = TaskRunner(self)
        try:
            self._download_probe_runner.run(
                _probe_download_mismatch,
                on_finished=_on_dl_probe_done,
                on_error=_on_dl_probe_err,
            )
        except Exception:
            # Never leave the flag (or the job) stuck if the worker cannot start.
            self._download_probe_in_flight = False
            logger.exception("[TaskManager] Could not start the platform mismatch probe")
            self._job_failed = True
            self.job_finished()

    @_job_continuation
    def _continue_start_download(
        self,
        *,
        dest_path: str,
        selected_depots: list,
        appid_str: str,
        game_title: str,
        accent_c: str,
        use_native_steam: bool,
        action_mode: str,
        is_mismatch: bool,
        mismatch_details: Dict[str, Any],
    ):
        if not self.is_processing or self.is_cancelling:
            # The job was cancelled (or already ended) while the platform probe was in
            # flight. Nothing else will close it out from here: leaving is_processing
            # set would keep the download controls disabled until a restart.
            logger.info(
                f"[TaskManager] Download of {game_title} abandoned after the platform "
                f"probe: job already {'cancelled' if self.is_cancelling else 'finished'}."
            )
            if self.is_processing:
                self._job_failed = True
                self.job_finished()
            return

        # Defense for direct continuation entry: a required-route job must
        # not reach the native mismatch dialog, handoff, or tracked
        # download from here either (the _start_download guard normally
        # refuses before the compat probe ever runs).
        if use_native_steam and self._fail_required_route_unsupported("Native Steam"):
            return

        force_add_only_mismatch = False
        if use_native_steam and is_mismatch:
            try:
                from ui.dialogs.platform_mismatch_dialog import (
                    ACTION_ASSELLA_DOWNLOAD,
                    ACTION_CANCEL,
                    ACTION_PROCEED,
                    PlatformMismatchDialog,
                )

                m_dlg = PlatformMismatchDialog(
                    parent=self.main_window,
                    details=mismatch_details,
                    accent_color=accent_c,
                )
                m_dlg.exec()
                m_act = m_dlg.get_action()
                if m_act == ACTION_PROCEED:
                    force_add_only_mismatch = True
                    logger.info(
                        f"[TaskManager] Platform mismatch acknowledged for {appid_str}; "
                        "forcing add-only handoff (no auto-install) so Proton can be set before installing."
                    )
                elif m_act == ACTION_ASSELLA_DOWNLOAD:
                    use_native_steam = False
                else:  # ACTION_CANCEL
                    logger.info(
                        "[TaskManager] User cancelled download on platform mismatch"
                    )
                    self.job_finished()
                    return
            except Exception as e:
                logger.debug(
                    f"[TaskManager] Error showing platform mismatch dialog: {e}"
                )

        if use_native_steam:
            steam_libs = steam_helpers.get_steam_libraries()
            if not steam_libs:
                ThemedMessageBox.warning(
                    self.main_window,
                    "No Steam Library Found",
                    "Steam has not initialized any library folders yet.\n\n"
                    "Please install at least one free game using the Steam client to generate your library folders, then restart ASSella to continue.",
                )
                logger.warning(
                    "[TaskManager] Aborting native Steam download: No Steam libraries found."
                )
                self.job_finished()
                return

            from utils.paths import is_valid_download_directory
            from utils.library_choice import remembered_library

            if not dest_path or not is_valid_download_directory(dest_path):
                remembered = remembered_library(steam_libs, self.settings)
                if remembered and is_valid_download_directory(remembered):
                    dest_path = remembered
                    self.current_dest_path = dest_path

            if not dest_path or not is_valid_download_directory(dest_path):
                auto_skip = self.settings.value(
                    "auto_skip_single_choice", True, type=bool
                )
                if auto_skip and len(steam_libs) == 1:
                    dest_path = steam_libs[0]
                    self.current_dest_path = dest_path
                else:
                    from ui.dialogs.steamlibrary import SteamLibraryDialog

                    candidate_libs = list(steam_libs)
                    pref = self.settings.value("default_download_directory", "", type=str)
                    if pref and is_valid_download_directory(pref):
                        real_p = os.path.realpath(pref)
                        if real_p not in [os.path.realpath(x) for x in candidate_libs]:
                            candidate_libs.append(real_p)

                    lib_dlg = SteamLibraryDialog(
                        candidate_libs, self.main_window, accent_color=accent_c
                    )
                    if lib_dlg.exec() and lib_dlg.get_selected_path():
                        dest_path = lib_dlg.get_selected_path()
                        self.current_dest_path = dest_path
                    else:
                        logger.info(
                            "[TaskManager] User cancelled Steam library selection"
                        )
                        self.job_finished()
                        return

            if dest_path and steam_helpers.is_path_in_steam_library(dest_path):
                try:
                    steam_helpers.ensure_steam_library(dest_path)
                except Exception as e:
                    logger.warning(
                        f"[TaskManager] Failed to ensure Steam library {dest_path}: {e}"
                    )

            if force_add_only_mismatch:
                chosen_action = "handoff"
            elif action_mode == "ask":
                from ui.dialogs.native_steam_action_dialog import (
                    ACTION_CANCEL,
                    ACTION_TRACK,
                    NativeSteamActionDialog,
                )

                dlg = NativeSteamActionDialog(
                    parent=self.main_window,
                    app_id=appid_str,
                    game_name=game_title,
                    accent_color=accent_c,
                )
                dlg.exec()
                action = dlg.get_action()
                if action == ACTION_CANCEL:
                    logger.info(
                        "[TaskManager] User cancelled native Steam download action dialog"
                    )
                    self.job_finished()
                    return
                if dlg.should_remember():
                    saved_val = (
                        "immediate" if action == ACTION_TRACK else "add_only"
                    )
                    self.settings.setValue(
                        "at0m_start_download_action", saved_val
                    )
                    self.settings.setValue(
                        "vapor_start_download_action", saved_val
                    )
                    logger.info(
                        f"[TaskManager] Remembered default native Steam action: {saved_val}"
                    )
                chosen_action = "track" if action == ACTION_TRACK else "handoff"
            else:
                chosen_action = (
                    "track" if action_mode == "immediate" else "handoff"
                )

            if chosen_action == "handoff":
                from core.native_steam.native_steam_handoff import (
                    perform_steam_handoff,
                )

                logger.info("[TaskManager] Initiating instant Steam handoff")
                game_name = (
                    self.game_data.get("game_name", "Game")
                    if self.game_data
                    else "Game"
                )

                def _update_handoff_progress(msg: str):
                    logger.info(f"[Handoff] {msg}")
                    self.handoff_status_updated.emit(msg)

                _update_handoff_progress(f"Handing off {game_name} to Steam...")
                if force_add_only_mismatch:
                    auto_inst = False
                else:
                    auto_inst = self.settings.value(
                        "at0m_start_download_immediately",
                        self.settings.value(
                            "vapor_start_download_immediately", True, type=bool
                        ),
                        type=bool,
                    )
                handoff_warnings: list[str] = []
                ok, msg = perform_steam_handoff(
                    self.game_data,
                    selected_depots,
                    dest_path,
                    progress_cb=_update_handoff_progress,
                    auto_install=auto_inst,
                    warnings_out=handoff_warnings,
                )
                if ok and handoff_warnings:
                    self._notify_handoff_warnings(handoff_warnings)
                self._last_handoff_success = ok
                self._is_handoff_job = True
                if ok:
                    logger.info(f"[TaskManager] Handoff complete: {msg}")
                    if (
                        auto_inst
                        and self.game_data
                        and self.game_data.get("appid")
                    ):
                        self._start_vapor_install_watcher(
                            str(self.game_data.get("appid"))
                        )
                else:
                    logger.error(f"[TaskManager] Handoff failed: {msg}")

                self.job_finished()
                return
            else:
                logger.info(
                    "[TaskManager] Using monitored native Steam client download backend"
                )
                from core.tasks.native_steam_download_task import (
                    NativeSteamDownloadTask,
                )

                self.download_task = NativeSteamDownloadTask()
        else:
            try:
                self.download_task = self._select_download_task_for_job()
            except RuntimeError as selection_err:
                # Capped Omega selection with no worker: never silently
                # fall back to unlimited DDM (see download_engine). Surface
                # the actionable remedy as this job's error instead.
                logger.error(f"[TaskManager] Download engine selection failed: {selection_err}")
                self._handle_task_error((RuntimeError, str(selection_err), None))
                return
            if self._job_require_proxy():
                # Required-route job: only the ACTUAL resolved Omega task
                # may run (explicit DDM selection, or Omega-missing falling
                # back to DDM, must refuse here - before signals, runner,
                # .NET bootstrap, prep, or any download). The resolved
                # instance type is authoritative, never settings text.
                from core.tasks.omega_download_task import OmegaDownloadTask

                if not isinstance(self.download_task, OmegaDownloadTask):
                    self._fail_required_route_unsupported("DepotDownloaderMod")
                    return
                # The flag may exist only on current_job_metadata (merge
                # order can drop the parsed True): stamp the exact dict
                # handed to the worker so its fresh-run gate sees the
                # job's effective policy, not a re-read setting.
                if isinstance(self.game_data, dict):
                    self.game_data["_require_proxy"] = True
        self._ensure_download_status_started(game_title)
        self.download_task.progress.connect(logger.info)
        self.download_task.progress_percentage.connect(
            self._on_download_progress,
            Qt.ConnectionType.QueuedConnection,
        )
        self.download_task.speed_update.connect(
            self._on_download_speed,
            Qt.ConnectionType.QueuedConnection,
        )
        _stats_sig = getattr(self.download_task, "stats_update", None)
        if _stats_sig is not None:
            _stats_sig.connect(
                self._on_download_stats,
                Qt.ConnectionType.QueuedConnection,
            )
        self.download_task.completed.connect(
            self._on_download_complete, Qt.ConnectionType.QueuedConnection
        )
        self.download_task.error.connect(
            self._handle_task_error, Qt.ConnectionType.QueuedConnection
        )

        self.download_runner = TaskRunner()
        self.is_awaiting_download_stop = True
        self.download_runner.cleanup_complete.connect(
            self._on_download_task_stopped
        )
        worker = self.download_runner.run(
            self.download_task.run, self.game_data, selected_depots, dest_path
        )
        worker.error.connect(self._handle_task_error)

        self._start_speed_monitor()
        self.is_download_paused = False
        self._download_status_session().show_controls()

        # Start achievement generation in parallel if enabled
        achievements_enabled = self.settings.value(
            "generate_achievements", False, type=bool
        )
        if (
            achievements_enabled
            and not self.is_cancelling
            and self._achievements_allowed_for_job()
        ):
            self._start_achievement_generation()

        if not self.slssteam_mode_was_active:
            app_token = self.game_data.get("app_token")
            if app_token:
                game_dir = get_game_directory(dest_path, self.game_data)
                token_file = os.path.join(game_dir, "apptoken.txt")
                try:
                    os.makedirs(game_dir, exist_ok=True)
                    with open(token_file, "w") as f:
                        f.write(app_token)
                except OSError as e:
                    logger.error(f"Failed to write app token: {e}")

    def _download_status_session(self):
        """The one download-status session, bound to the Qt adapter lazily.

        Real windows expose a ``UIStateManager`` (the Qt host); shells and
        ``__new__`` test doubles do not, so a UIStateManager-shaped
        presenter is bound to the same main window instead, resolving
        ``ThemedMessageBox`` through this module at prompt time so doubles
        patching ``managers.task_manager.ThemedMessageBox`` still work.
        """
        store = self.__dict__
        session = store.get("_download_status")
        if session is not None:
            return session
        mw = store.get("main_window")
        ui_state = getattr(mw, "ui_state", None) if mw is not None else None
        if ui_state is not None and hasattr(
            type(ui_state), "render_download_status"
        ):
            presenter = ui_state
            host = _DownloadStatusHostAdapter(presenter)
        else:
            from managers.ui_state_manager import UIStateManager

            presenter = UIStateManager.__new__(UIStateManager)
            presenter.main_window = mw
            presenter.settings = store.get("settings") or getattr(
                mw, "settings", None
            )
            presenter.pause_button = None
            presenter.cancel_button = None
            host = _DownloadStatusHostAdapter(
                presenter,
                message_box_resolver=lambda: globals().get("ThemedMessageBox"),
            )
        session = DownloadStatusSession(host)
        store["_download_status"] = session
        return session

    def _ensure_download_status_started(self, label: str = ""):
        """Start the session if a dispatch path bypassed ``_start_download``.

        Normal flow starts in ``_start_download``; direct
        ``_continue_start_download`` entry (and bare test doubles) arrive
        with no session state, and progress/speed must still render.
        """
        session = self._download_status_session()
        if session.state.phase != "idle":
            return session
        store = self.__dict__
        game_data = store.get("game_data")
        job_type = (
            game_data.get("job_type", "download")
            if isinstance(game_data, dict)
            else "download"
        )
        current_job = store.get("current_job")
        session.start(
            label,
            job_type=job_type,
            job_label=os.path.basename(current_job) if current_job else label,
        )
        return session

    # Plain methods (not @pyqtSlot): queued connections to bound methods
    # also work on the bare __new__ doubles used by existing tests.
    def _on_download_progress(self, percent):
        self._download_status_session().set_progress(percent)

    def _on_download_speed(self, text):
        self._download_status_session().set_speed(text)

    def _on_download_stats(self, stats):
        self._download_status_session().set_stats(stats)

    def _on_download_complete(self):
        # Status transition first (100% / cancelling), then the inherited
        # finalisation phase unchanged (PostInstallMixin).
        task = self.__dict__.get("download_task")
        stopped = (
            task is not None
            and getattr(task, "is_running_flag", True) is False
        )
        cancelled = bool(self.__dict__.get("is_cancelling", False) or stopped)
        self._download_status_session().complete(cancelled=cancelled)
        PostInstallMixin._on_download_complete(self)

    def _start_speed_monitor(self):
        pass

    def _stop_speed_monitor(self):
        self._download_status_session().set_speed("")
        self.is_awaiting_speed_monitor_stop = False

    def _on_speed_monitor_stopped(self):
        self.is_awaiting_speed_monitor_stop = False

    def _on_zip_task_stopped(self):
        self.zip_task_runner = None
        self.is_awaiting_zip_task_stop = False
        self.main_window.job_queue.check_if_safe_to_start_next_job()

    def _on_download_task_stopped(self):
        self.download_runner = None
        self.is_awaiting_download_stop = False
        # A stashed Omega conflict is offered after cleanup and before the
        # next queued job may dispatch (no concurrent dispatch). While the
        # stash survives (offer not taken / retry pending), hold dispatch.
        self._offer_pending_omega_conflict()
        if getattr(self, "_pending_omega_conflict_job", None) is None:
            self.main_window.job_queue.check_if_safe_to_start_next_job()

    def _on_workshop_task_stopped(self):
        self.workshop_runner = None
        self.is_awaiting_workshop_stop = False
        self.main_window.job_queue.check_if_safe_to_start_next_job()

    def _on_workshop_download_complete(self):
        if self.is_cancelling:
            self.job_finished()
            return
        self.main_window.progress_bar.setValue(100)
        self.job_finished()

    def start_workshop_download(self, workshop_data):
        self.is_processing = True
        display_name = workshop_data.get("display_name", "Workshop Items")
        self.current_job = display_name
        self.current_job_metadata = {"game_name": display_name}
        self.game_data = {"game_name": display_name, "appid": "Workshop"}
        self.active_workshop_job_id = workshop_data.get("job_id")
        self._job_steps_completed.clear()

        self._init_simplified_stages()
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            st = self.main_window.simplified_terminal
            if hasattr(st, "dl_text_2_0") and st.dl_text_2_0:
                st.dl_text_2_0.setText(f"Downloading {display_name}")
            st.set_stage_status("download", "in_progress")
            st.show_active_job(display_name)

        self.main_window.progress_bar.setVisible(True)
        self.main_window.progress_bar.setValue(0)
        # Visible status label: workshop tasks emit the shared
        # cap/region speed format on speed_update (see task wiring below).
        self.main_window.speed_label.setVisible(True)
        self.main_window.speed_label.setText("")

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        self.workshop_task = DownloadWorkshopTask()
        self.workshop_task.progress.connect(logger.info)
        self.workshop_task.speed_update.connect(
            self.main_window.speed_label.setText,
            Qt.ConnectionType.QueuedConnection,
        )
        self.workshop_task.progress_percentage.connect(
            self.main_window.progress_bar.setValue,
            Qt.ConnectionType.QueuedConnection,
        )
        self.workshop_task.completed.connect(
            self._on_workshop_download_complete,
            Qt.ConnectionType.QueuedConnection,
        )
        self.workshop_task.error.connect(
            self._handle_task_error, Qt.ConnectionType.QueuedConnection
        )

        self.workshop_runner = TaskRunner()
        self.is_awaiting_workshop_stop = True
        self.workshop_runner.cleanup_complete.connect(
            self._on_workshop_task_stopped
        )
        worker = self.workshop_runner.run(
            self.workshop_task.run, workshop_data
        )
        worker.error.connect(self._handle_task_error)

        self.is_download_paused = False
        self.main_window.ui_state.set_download_controls_visible(True)
        self.main_window.ui_state.set_pause_button_text("Pause")

    # _omega_proxy_gate_pending / _achievements_allowed_for_job live in
    # PostInstallMixin (shared with the finalize path).

    def _job_require_proxy(self) -> bool:
        """Effective required-route policy for the current logical job.

        Logical OR of the boolean snapshots carried on ``game_data`` and
        ``current_job_metadata`` (either may be the only carrier depending
        on entrypoint/merge order - the merge at _on_zip_processed keeps a
        metadata ``False`` over a parsed ``True``, so neither dict alone
        is authoritative). Non-dict carriers (e.g. attribute doubles in
        tests) never count as a snapshot. Omega resumes are exempt: the
        saved spec gate inside OmegaDownloadTask owns their policy.
        """
        game_data = getattr(self, "game_data", None)
        if isinstance(game_data, dict) and game_data.get("from_omega_resume"):
            return False
        for carrier in (game_data, getattr(self, "current_job_metadata", None)):
            if isinstance(carrier, dict) and carrier.get("_require_proxy"):
                return True
        return False

    def _depot_manifest_targets(self):
        """Canonical selection snapshot for the depot dialog (thin wrapper).

        Delegates entirely to the shared contract
        (``utils.download_selection.build_selection_snapshot``) over the
        two job carriers, low-to-high priority: ``game_data`` then
        ``current_job_metadata``. Non-dict carriers (attribute doubles
        included) contribute nothing. The whole canonical snapshot —
        branch, build_id, targets, require_proxy, pinned — is passed
        to the dialog as ``manifest_targets`` and its branch/build_id
        seed the dialog's initial branch/current build, so a keys-only
        beta job can never open as public/old-installed-build.
        """
        from utils.download_selection import build_selection_snapshot

        game_data = getattr(self, "game_data", None)
        metadata = getattr(self, "current_job_metadata", None)
        return build_selection_snapshot(
            game_data if isinstance(game_data, dict) else {},
            metadata if isinstance(metadata, dict) else {},
        )

    def _apply_accepted_depot_targets(self, depot_dlg):
        """Apply the dialog's ONE accepted snapshot to both job carriers.

        Reads ``get_accepted_selection()`` (the frozen canonical
        snapshot the dialog returns on successful accept), re-freezes
        it under required semantics via the shared contract, and stamps
        it onto copies of ``game_data`` and ``current_job_metadata``
        through ``apply_accepted_selection`` (in-place identity kept):
        exact branch/targets, known build always, pin flags true or
        explicit false with stale pinned id removed, independent
        rollback markers preserved, required never weakened.

        Returns the frozen snapshot on success (caller derives the
        dispatch selection from its target keys, in frozen insertion
        order), or False when the job was failed closed (caller must
        not start the download): a missing/invalid snapshot — including
        unknown build identity for a non-empty required selection —
        never falls back to stale bundle/installed IDs. A config-only
        empty-target snapshot is valid and returns frozen with no
        targets (no download follows).
        """
        from utils.download_selection import (
            apply_accepted_selection,
            freeze_accepted_selection,
        )

        selection = None
        get_accepted = getattr(depot_dlg, "get_accepted_selection", None)
        if callable(get_accepted):
            try:
                selection = get_accepted()
            except Exception:
                selection = None
        try:
            if not isinstance(selection, dict):
                raise ValueError("invalid accepted download selection")
            frozen = freeze_accepted_selection(
                branch=selection.get("branch"),
                targets=selection.get("targets"),
                build_id=selection.get("build_id"),
                pinned=selection.get("pinned"),
                require_proxy=True,
            )
        except Exception:
            msg = (
                "This job was prepared under a required stealth route, but the "
                "depot selection did not return a valid accepted selection "
                "snapshot; refusing to download with stale or guessed manifest "
                "targets. Retry the update. No direct download was attempted."
            )
            logger.error(f"[TaskManager] {msg}")
            self._handle_task_error((RuntimeError, msg, None))
            return False
        for carrier in (
            getattr(self, "game_data", None),
            getattr(self, "current_job_metadata", None),
        ):
            if not isinstance(carrier, dict):
                continue
            updated = apply_accepted_selection(carrier, frozen)
            carrier.clear()
            carrier.update(updated)
        return frozen

    def _fail_required_route_unsupported(self, backend_label: str) -> bool:
        """Refuse a required-route job on a backend that cannot honour it.

        Returns True when the job was refused (already failed through the
        normal task-error lifecycle: ``_job_failed`` set, no completed
        counter/success history). Returns False for unflagged jobs, which
        keep their exact legacy dispatch. No new prompt and no automatic
        backend change: the remedy is an explicit retry with the Omega
        backend, which is the only backend that can honour the route.
        """
        if not self._job_require_proxy():
            return False
        msg = (
            f"This job was prepared under a required stealth route, but the "
            f"{backend_label} backend cannot honour a required proxy route; "
            f"refusing to download directly. Retry this update with the "
            f"ASSella (Omega) download backend, or start a new update from "
            f"the library. No direct download was attempted."
        )
        logger.error(f"[TaskManager] {msg}")
        self._handle_task_error((RuntimeError, msg, None))
        return True

    def _select_download_task_for_job(self):
        """Download task for the current job.

        Omega resumes are forced onto OmegaDownloadTask regardless of the
        engine preference: the saved Rust job (proxy guard, spec-bound
        intent) can only be resumed by the omega pipeline, never by a
        fresh legacy/native attempt.
        """
        if self.game_data and self.game_data.get("from_omega_resume"):
            from core.tasks.omega_download_task import OmegaDownloadTask

            return OmegaDownloadTask()
        from core.tasks.omega_download_task import select_depot_download_task

        return select_depot_download_task(self.settings)

    def start_omega_resume(self, game_data, selected_depots, dest_path):
        """Resume an interrupted omega_factor download through the standard pipeline."""
        self.is_processing = True
        self._job_failed = False
        self._finalize_error = None
        self.is_cancelling = False
        self._delete_files_on_cancel = False
        game_name = (
            game_data.get("game_name")
            or f"App {game_data.get('appid', 'Unknown')}"
        )
        self.current_job = game_name
        self.current_job_metadata = {
            "game_name": game_name,
            "from_omega_resume": True,
        }
        # Seed branch/build/pin from the persisted intent (the original
        # job's recorded choices), never from current settings: an
        # explicit unpin (False) is a decision and is preserved as such.
        _intent = game_data.get("_omega_install_intent")
        if isinstance(_intent, dict):
            if _intent.get("branch"):
                self.current_job_metadata["branch"] = _intent["branch"]
            if _intent.get("buildid"):
                self.current_job_metadata["buildid"] = _intent["buildid"]
            if _intent.get("pin_build") is not None:
                self.current_job_metadata["pin_build"] = bool(_intent["pin_build"])
        self.game_data = dict(game_data)
        self.game_data["selected_depots_list"] = list(selected_depots)
        logger.info(
            f"[TaskManager] Resuming interrupted omega download for '{game_name}' "
            f"(AppID {self.game_data.get('appid')}, {len(selected_depots)} depot(s))"
        )
        self._start_download(list(selected_depots), dest_path)

    def _start_vapor_install_watcher(self, appid: str):
        """
        Watch for Steam to complete downloading a Vapor game using QFileSystemWatcher.
        When Steam marks the game StateFlags=4 (Fully Installed) in appmanifest_<appid>.acf,
        automatically trigger an async library scan so the game appears in the Library tab.
        """
        watchers = getattr(self, "_vapor_watchers", None)
        if watchers is None:
            watchers = self._vapor_watchers = {}
        if appid in watchers:
            logger.debug(f"[VaporWatcher] Watcher already active for AppID {appid}")
            return

        try:
            from core.steam_helpers import get_steam_env

            env = get_steam_env()
            steamapps_dirs = [
                Path(p) for p in env.steamapps_paths if os.path.exists(p)
            ]
            if not steamapps_dirs:
                logger.debug(
                    f"[VaporWatcher] No steamapps directories found for AppID {appid}"
                )
                return

            watchers[appid] = True
            closed = False
            watcher = QFileSystemWatcher(self)
            paths_to_watch = []
            for s_dir in steamapps_dirs:
                paths_to_watch.append(str(s_dir))
                acf_path = s_dir / f"appmanifest_{appid}.acf"
                if acf_path.exists():
                    paths_to_watch.append(str(acf_path))

            watcher.addPaths(paths_to_watch)

            timeout_timer = QTimer(self)
            timeout_timer.setSingleShot(True)
            timeout_timer.setInterval(1800 * 1000)

            poll_timer = QTimer(self)
            poll_timer.setInterval(15 * 1000)

            def _cleanup():
                nonlocal closed
                # One ACF write fires both directoryChanged and fileChanged, so
                # cleanup can be requested twice; touching an already-deleted
                # watcher inside a Qt slot aborts the process in PyQt6.
                if closed:
                    return
                closed = True
                watchers.pop(appid, None)
                try:
                    if timeout_timer.isActive():
                        timeout_timer.stop()
                    if poll_timer.isActive():
                        poll_timer.stop()
                    watcher.directoryChanged.disconnect()
                    watcher.fileChanged.disconnect()
                except Exception as ex:
                    logger.debug(
                        f"[VaporWatcher] Cleanup error for {appid}: {ex}"
                    )
                for obj in (watcher, timeout_timer, poll_timer):
                    try:
                        obj.deleteLater()
                    except RuntimeError as re:
                        logger.debug(f"[VaporWatcher] Object already deleted: {re}")

            def _check_acf():
                if closed:
                    return
                for s_dir in steamapps_dirs:
                    acf_path = s_dir / f"appmanifest_{appid}.acf"
                    if not acf_path.exists():
                        continue

                    str_acf = str(acf_path)
                    if str_acf not in watcher.files():
                        try:
                            watcher.addPath(str_acf)
                        except Exception as add_err:
                            logger.debug(
                                f"[VaporWatcher] Could not add path {str_acf}: {add_err}"
                            )

                    try:
                        text = acf_path.read_text(
                            encoding="utf-8", errors="ignore"
                        )
                        m = re.search(r'"StateFlags"\s+"(\d+)"', text)
                        if m and m.group(1) == "4":
                            m_size = re.search(r'"SizeOnDisk"\s+"(\d+)"', text)
                            size_on_disk = int(m_size.group(1)) if m_size else 0
                            m_depots = re.search(
                                r'"InstalledDepots"\s*\{([^}]*)\}',
                                text,
                                re.DOTALL,
                            )
                            depot_matches = (
                                re.findall(r'"(\d+)"\s*\{', m_depots.group(1))
                                if m_depots
                                else []
                            )

                            if size_on_disk == 0 or not depot_matches:
                                logger.warning(
                                    f"[VaporWatcher] AppID {appid} reached StateFlags=4 but SizeOnDisk={size_on_disk} "
                                    f"and InstalledDepots={depot_matches}. Ghost/empty download detected. "
                                    "Aborting watcher without marking up_to_date."
                                )
                                _cleanup()
                                return

                            logger.info(
                                f"[VaporWatcher] Steam download completed for AppID {appid} (StateFlags=4, SizeOnDisk={size_on_disk}). "
                                "Marking up_to_date and refreshing library..."
                            )
                            try:
                                from utils.update_status_cache import (
                                    get_update_cache,
                                )

                                cache = get_update_cache()
                                cache.set_status(appid, "up_to_date")
                                cache.save_async()
                                logger.info(
                                    f"[VaporWatcher] Set up_to_date for appid={appid} after confirmed Steam download"
                                )
                            except Exception as _cache_err:
                                logger.debug(
                                    f"[VaporWatcher] Error updating status cache for {appid}: {_cache_err}"
                                )

                            from utils.settings import get_settings
                            should_rescan = get_settings().value("rescan_library_after_download", True, type=bool)

                            if (
                                self.main_window
                                and hasattr(self.main_window, "game_manager")
                                and self.main_window.game_manager
                            ):
                                gm = self.main_window.game_manager
                                existing = gm.get_game(appid)
                                if existing:
                                    existing["update_status"] = "up_to_date"
                                if hasattr(gm, "game_update_status_changed"):
                                    gm.game_update_status_changed.emit(str(appid), "up_to_date")
                                if should_rescan:
                                    gm.scan_steam_libraries_async()
                                else:
                                    gm.library_updated.emit()

                            _cleanup()
                            return
                    except Exception as read_err:
                        logger.debug(
                            f"[VaporWatcher] Error reading {acf_path}: {read_err}"
                        )

            def _on_timeout():
                logger.warning(
                    f"[VaporWatcher] Timed out waiting for Steam to complete AppID {appid} download. "
                    "Update status will remain as-is (not marked up_to_date)."
                )
                _cleanup()

            watcher.directoryChanged.connect(lambda _path: _check_acf())
            watcher.fileChanged.connect(lambda _path: _check_acf())
            timeout_timer.timeout.connect(_on_timeout)
            poll_timer.timeout.connect(_check_acf)

            timeout_timer.start()
            poll_timer.start()

            _check_acf()

        except Exception as e:
            watchers.pop(appid, None)
            logger.debug(
                f"[VaporWatcher] Error setting up watcher for AppID {appid}: {e}"
            )

    @pyqtSlot(str)
    def _on_handoff_status_updated(self, msg: str):
        if (
            self.main_window
            and hasattr(self.main_window, "speed_label")
            and self.main_window.speed_label
        ):
            self.main_window.speed_label.setText(msg)
        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            st = self.main_window.simplified_terminal
            if hasattr(st, "active_game_card") and st.active_game_card:
                st.active_game_card.set_sub_status(msg)

    def start_native_steam_handoff(
        self,
        app_id: str,
        game_name: str = "",
        auto_install: bool = True,
        library_path: str = "",
        pin_build: Optional[bool] = None,
        manifest_overrides: Optional[Dict[str, str]] = None,
        build_id: str = "",
        platform_checked: bool = False,
    ):
        """
        Direct asynchronous handoff to Steam client without manifest zip preprocessing
        or depot selection dialogs.

        platform_checked: set by callers that already ran (and let the user answer)
        the platform mismatch check for this same handoff, so it is not asked twice.
        pin_build: tri-state choice from the install dialog. True pins the chosen
        build, False means "latest build" (no pins), None keeps the stored
        settings/config behaviour.
        """
        app_id_str = str(app_id).strip()
        name = game_name or f"App {app_id_str}"
        logger.info(
            f"[TaskManager] start_native_steam_handoff: {name} ({app_id_str}), auto_install={auto_install}"
        )

        # Direct-call safeguard: platform compatibility check (offloaded off GUI thread)
        if platform_checked:
            logger.debug(
                f"[TaskManager] Platform mismatch already handled for {app_id_str}; skipping duplicate prompt"
            )
            self._continue_native_steam_handoff(
                app_id_str=app_id_str,
                name=name,
                auto_install=auto_install,
                library_path=library_path,
                pin_build=pin_build,
                manifest_overrides=manifest_overrides,
                build_id=build_id,
                is_mismatch=False,
                mismatch_details={},
            )
            return

        # A second handoff click while the probe is still running would queue a
        # second continuation and re-prompt the platform mismatch dialog.
        if getattr(self, "_handoff_probe_in_flight", False):
            logger.warning(
                f"[TaskManager] Ignoring duplicate handoff for {app_id_str}: "
                "the platform compatibility probe for the running handoff is still in progress."
            )
            return
        self._handoff_probe_in_flight = True

        def _probe_handoff_mismatch():
            try:
                from core.native_steam.compat_tool import (
                    check_native_steam_platform_mismatch,
                )
                return check_native_steam_platform_mismatch(
                    appid=app_id_str,
                    game_name=name,
                )
            except Exception as e:
                logger.debug(
                    f"[TaskManager] Error checking mismatch in start_native_steam_handoff: {e}"
                )
                return False, {}

        def _on_handoff_probe_done(res):
            self._handoff_probe_in_flight = False
            is_mm, mm_det = res if isinstance(res, tuple) and len(res) == 2 else (False, {})
            self._continue_native_steam_handoff(
                app_id_str=app_id_str,
                name=name,
                auto_install=auto_install,
                library_path=library_path,
                pin_build=pin_build,
                manifest_overrides=manifest_overrides,
                build_id=build_id,
                is_mismatch=is_mm,
                mismatch_details=mm_det,
            )

        def _on_handoff_probe_err(err):
            self._handoff_probe_in_flight = False
            logger.debug(f"[TaskManager] Handoff mismatch probe error: {err}")
            self._continue_native_steam_handoff(
                app_id_str=app_id_str,
                name=name,
                auto_install=auto_install,
                library_path=library_path,
                pin_build=pin_build,
                manifest_overrides=manifest_overrides,
                build_id=build_id,
                is_mismatch=False,
                mismatch_details={},
            )

        self._handoff_probe_runner = TaskRunner(self)
        try:
            self._handoff_probe_runner.run(
                _probe_handoff_mismatch,
                on_finished=_on_handoff_probe_done,
                on_error=_on_handoff_probe_err,
            )
        except Exception:
            self._handoff_probe_in_flight = False
            logger.exception("[TaskManager] Could not start the handoff mismatch probe")
            self._job_failed = True
            self.job_finished()

    @_job_continuation
    def _continue_native_steam_handoff(
        self,
        *,
        app_id_str: str,
        name: str,
        auto_install: bool,
        library_path: str,
        pin_build: Optional[bool],
        manifest_overrides: Optional[Dict[str, str]],
        build_id: str,
        is_mismatch: bool,
        mismatch_details: Dict[str, Any],
    ):
        if self.is_cancelling:
            logger.info(
                f"[TaskManager] Handoff for {app_id_str} abandoned: the job was cancelled."
            )
            return

        if is_mismatch:
            try:
                from ui.dialogs.platform_mismatch_dialog import (
                    ACTION_ASSELLA_DOWNLOAD,
                    ACTION_CANCEL,
                    ACTION_PROCEED,
                    PlatformMismatchDialog,
                )
                accent_c = self.settings.value("accent_color", "#6c5ce7", type=str)
                m_dlg = PlatformMismatchDialog(
                    parent=self.main_window,
                    details=mismatch_details,
                    accent_color=accent_c,
                )
                m_dlg.exec()
                m_act = m_dlg.get_action()
                if m_act == ACTION_PROCEED:
                    auto_install = False
                    logger.info(
                        f"[TaskManager] Platform mismatch acknowledged for {app_id_str}; "
                        "adding to Steam with auto_install=False so user can enable Proton before installing."
                    )
                elif m_act == ACTION_ASSELLA_DOWNLOAD:
                    logger.info(
                        f"[TaskManager] User chose ASSella downloader for {app_id_str}"
                    )
                    if self.main_window and hasattr(
                        self.main_window, "open_download_dialog"
                    ):
                        self.main_window.open_download_dialog(app_id_str)
                    return
                else:  # ACTION_CANCEL
                    logger.info(
                        f"[TaskManager] Handoff cancelled due to platform mismatch: {app_id_str}"
                    )
                    return
            except Exception as e:
                logger.debug(
                    f"[TaskManager] Error showing mismatch dialog in _continue_native_steam_handoff: {e}"
                )

        steam_libs = steam_helpers.get_steam_libraries()
        if not steam_libs:
            ThemedMessageBox.warning(
                self.main_window,
                "No Steam Library Found",
                "Steam has not initialized any library folders yet.\n\n"
                "Please install at least one free game using the Steam client to generate your library folders, then restart ASSella to continue.",
            )
            return

        from utils.paths import is_valid_download_directory
        from utils.library_choice import remembered_library

        if not library_path or not is_valid_download_directory(library_path):
            remembered = remembered_library(steam_libs, self.settings)
            if remembered and is_valid_download_directory(remembered):
                library_path = remembered

        if not library_path or not is_valid_download_directory(library_path):
            auto_skip = self.settings.value(
                "auto_skip_single_choice", True, type=bool
            )
            if auto_skip and len(steam_libs) == 1:
                library_path = steam_libs[0]
            else:
                from ui.dialogs.steamlibrary import SteamLibraryDialog

                accent_c = self.settings.value(
                    "accent_color", "#6c5ce7", type=str
                )
                candidate_libs = list(steam_libs)
                pref = self.settings.value("default_download_directory", "", type=str)
                if pref and is_valid_download_directory(pref):
                    real_p = os.path.realpath(pref)
                    if real_p not in [os.path.realpath(x) for x in candidate_libs]:
                        candidate_libs.append(real_p)

                lib_dlg = SteamLibraryDialog(
                    candidate_libs, self.main_window, accent_color=accent_c
                )
                if lib_dlg.exec() and lib_dlg.get_selected_path():
                    library_path = lib_dlg.get_selected_path()
                else:
                    logger.info(
                        "[TaskManager] User cancelled Steam library selection"
                    )
                    return

        # Ensure the selected library path is registered with Steam if it is a Steam library
        if library_path and steam_helpers.is_path_in_steam_library(library_path):
            steam_helpers.ensure_steam_library(library_path)

        # Pin intent is tri-state: True = pin the selected build, False = install
        # the latest build and remove this game's existing pins, None = no
        # explicit choice, so the stored settings decide.
        from core.native_steam.steam_manifest_pinning import PIN_MODE_KEY, pin_mode_for

        pin_mode = pin_mode_for(pin_build)
        if pin_build is None:
            pin_build = self.settings.value(
                f"pin_build/{app_id_str}", False, type=bool
            )
            if pin_build and not build_id:
                build_id = self.settings.value(
                    f"pinned_build_id/{app_id_str}", "", type=str
                )
        elif not pin_build:
            # Latest build: never carry a stale overrides map or build id into
            # the unpinned install.
            manifest_overrides = {}
            build_id = ""

        self.is_processing = True
        self._is_handoff_job = True
        self.game_data = {
            "appid": app_id_str,
            "game_name": name,
            "library_path": library_path,
            "pin_build": bool(pin_build),
            "manifest_overrides": manifest_overrides or {},
            "buildid": build_id,
        }
        if pin_mode:
            self.game_data[PIN_MODE_KEY] = pin_mode
        self.current_job = f"steam_handoff_{app_id_str}"
        self.current_job_metadata = {
            "appid": app_id_str,
            "game_name": name,
            "auto_install": auto_install,
        }

        if self.main_window:
            if (
                hasattr(self.main_window, "simplified_terminal")
                and self.main_window.simplified_terminal
            ):
                st = self.main_window.simplified_terminal
                st.show_active_job(name, appid=app_id_str)
                st.set_stage_status("download", "running")
                if hasattr(st, "active_game_card") and st.active_game_card:
                    st.active_game_card.set_sub_status(
                        "Handing off to Steam..."
                    )
            if (
                hasattr(self.main_window, "progress_bar")
                and self.main_window.progress_bar
            ):
                self.main_window.progress_bar.setVisible(True)
                self.main_window.progress_bar.setRange(0, 0)
            if (
                hasattr(self.main_window, "speed_label")
                and self.main_window.speed_label
            ):
                self.main_window.speed_label.setVisible(True)
                self.main_window.speed_label.setText(
                    f"Handing off {name} to Steam..."
                )

        handoff_warnings: list[str] = []

        def _do_handoff():
            from core.native_steam.native_steam_handoff import (
                perform_steam_handoff,
            )

            def _update_msg(msg: str):
                logger.info(f"[Handoff] {msg}")
                self.handoff_status_updated.emit(msg)

            return perform_steam_handoff(
                self.game_data,
                selected_depots=None,
                dest_path=library_path,
                progress_cb=_update_msg,
                auto_install=auto_install,
                warnings_out=handoff_warnings,
            )

        def _on_handoff_finished(result):
            ok, msg = result
            self._last_handoff_success = ok
            if ok:
                logger.info(f"[TaskManager] Handoff succeeded: {msg}")
                if handoff_warnings:
                    self._notify_handoff_warnings(handoff_warnings)
                if auto_install:
                    self._start_vapor_install_watcher(app_id_str)
            else:
                logger.error(f"[TaskManager] Handoff failed: {msg}")

            if (
                self.main_window
                and hasattr(self.main_window, "progress_bar")
                and self.main_window.progress_bar
            ):
                self.main_window.progress_bar.setRange(0, 100)
                self.main_window.progress_bar.setValue(100 if ok else 0)

            self.job_finished()

        self._handoff_runner = TaskRunner(self)
        worker = self._handoff_runner.run(_do_handoff)
        worker.finished.connect(_on_handoff_finished)
        worker.error.connect(
            lambda err: (
                logger.error(f"[TaskManager] Handoff error: {err}"),
                _on_handoff_finished((False, str(err))),
            )
        )

    def _notify_handoff_warnings(self, warnings):
        """Tell the user which selected depots AT0-M had to exclude."""
        if not warnings or not self.main_window:
            return
        ThemedMessageBox.warning(
            self.main_window,
            "AT0-M Depots Excluded",
            "The hand-off continued, but some selected depots could not be added:\n\n"
            + "\n\n".join(str(w) for w in warnings),
        )

    def _omega_conflict_from_error(self, error_type, error_value):
        """``(job, True)`` when an error payload is a typed Omega conflict."""
        try:
            from core.tasks.omega_download_task import OmegaJobConflictError
        except Exception:
            return None, False
        typed = isinstance(error_value, OmegaJobConflictError) or (
            isinstance(error_type, type)
            and issubclass(error_type, OmegaJobConflictError)
        )
        if not typed:
            return None, False
        job = getattr(error_value, "omega_job", None)
        if job is None:
            job = getattr(
                getattr(self, "download_task", None),
                "_omega_conflict_job",
                None,
            )
        game_data = getattr(self, "game_data", None)
        if job is None and isinstance(game_data, dict):
            job = game_data.get("_omega_conflict_job")
        if job is None:
            # Fallback for a typed payload without the carried job:
            # re-inspect the resolved install dir (MainWindow resume
            # revalidates the exact binding at dispatch).
            candidates = []
            task_dir = getattr(
                getattr(self, "download_task", None), "download_dir", None
            )
            if task_dir:
                candidates.append(task_dir)
            if isinstance(game_data, dict) and game_data.get("_omega_output_dir"):
                candidates.append(game_data["_omega_output_dir"])
            for cand in candidates:
                if cand and os.path.isfile(
                    os.path.join(str(cand), ".omega", "job.json")
                ):
                    try:
                        from core.omega_resume import inspect_omega_job

                        job = inspect_omega_job(str(cand))
                    except Exception as err:
                        logger.debug(
                            f"[TaskManager] Omega conflict re-inspect failed for {cand}: {err}"
                        )
                    if job is not None:
                        break
        return job, True

    def _omega_conflict_dispatch_next(self, mw):
        """Dispatch-next tail, run only once a conflict stash is resolved."""
        jq = getattr(mw, "job_queue", None) if mw is not None else None
        check = (
            getattr(jq, "check_if_safe_to_start_next_job", None)
            if jq is not None
            else None
        )
        if callable(check) and not getattr(self, "is_processing", False):
            check()

    def _schedule_omega_conflict_retry(self):
        """Schedule one coalesced 5s retry; never pile up timers."""
        if self.__dict__.get("_omega_conflict_retry_scheduled", False):
            return
        self._omega_conflict_retry_scheduled = True
        try:
            QTimer.singleShot(5000, self._retry_pending_omega_conflict)
        except Exception as err:
            self._omega_conflict_retry_scheduled = False
            logger.warning(
                f"[TaskManager] Could not schedule Omega conflict retry: {err}"
            )

    def _retry_pending_omega_conflict(self):
        self._omega_conflict_retry_scheduled = False
        self._offer_pending_omega_conflict()

    def _offer_pending_omega_conflict(self):
        """Offer MainWindow recovery for a stashed conflict, once idle.

        Ownership contract: the stash is only peeked here. It is cleared
        (and the dispatch-next tail runs) only when the offer flow takes
        ownership — returns anything other than ``False`` — or when no
        offer callable exists at all (fail-open: startup scan re-offers
        next launch). On ``False``/raise the stash stays, queued dispatch
        stays held, and one coalesced 5s retry is scheduled. While an
        offer call is in flight, re-entrant calls return immediately.
        While the worker thread is still cleaning up (or another job is
        running) the stash also stays; ``_on_download_task_stopped``
        retries after clearing the runner flags, before dispatch.
        Existing MainWindow pending prompts are left untouched.
        """
        job = getattr(self, "_pending_omega_conflict_job", None)
        if job is None:
            return False
        if self.__dict__.get("_omega_conflict_offer_in_flight", False):
            return False
        if (
            getattr(self, "is_processing", False)
            or getattr(self, "is_awaiting_download_stop", False)
            or getattr(self, "download_runner", None) is not None
        ):
            return False
        mw = getattr(self, "main_window", None)
        offer = (
            getattr(mw, "_on_incomplete_omega_jobs_found", None)
            if mw is not None
            else None
        )
        if not callable(offer):
            logger.warning(
                "[TaskManager] Omega conflict recovery unavailable; "
                "clearing stash, queued jobs will continue (startup scan "
                "re-offers the interrupted attempt next launch)."
            )
            if getattr(self, "_pending_omega_conflict_job", None) is job:
                self._pending_omega_conflict_job = None
            self._omega_conflict_dispatch_next(mw)
            return False
        kwargs = {}
        try:
            import inspect

            params = inspect.signature(offer).parameters
            if "omega_conflict" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in params.values()
            ):
                kwargs["omega_conflict"] = True
        except (TypeError, ValueError):
            kwargs["omega_conflict"] = True
        self._omega_conflict_offer_in_flight = True
        try:
            result = offer([job], **kwargs)
        except Exception:
            logger.exception(
                "[TaskManager] Failed to offer Omega conflict recovery; "
                "keeping the stash and retrying shortly"
            )
            result = False
        finally:
            self._omega_conflict_offer_in_flight = False
        if result is False:
            logger.warning(
                "[TaskManager] Omega conflict recovery not taken; "
                "keeping the stash, holding queued dispatch, retrying in 5s."
            )
            self._schedule_omega_conflict_retry()
            return False
        # Offer took ownership (handled or deferred into MainWindow's own
        # pending retry): clear only this exact stash entry.
        if getattr(self, "_pending_omega_conflict_job", None) is job:
            self._pending_omega_conflict_job = None
        # Resume/Start Over/Later resolved: let the queue proceed if the
        # flow did not already dispatch the resumed job.
        self._omega_conflict_dispatch_next(mw)
        return True

    def _handle_task_error(self, error_info):
        if not self.is_processing:
            return
        if self.is_cancelling:
            self._job_failed = True
            self.job_finished()
            return
        if getattr(self, "_error_reported_for_job", False):
            return
        self._error_reported_for_job = True
        self._job_failed = True

        error_type, error_value, _ = error_info
        conflict_job, is_omega_conflict = self._omega_conflict_from_error(
            error_type, error_value
        )
        if is_omega_conflict:
            # Fresh launch refused on a bound unfinished attempt: finish
            # this attempt as failed (never successful), then offer the
            # original attempt's recovery only once worker cleanup is
            # done (see _offer_pending_omega_conflict /
            # _on_download_task_stopped).
            self._pending_omega_conflict_job = conflict_job
            self._download_status_session().fail(error_value)
            self.job_finished()
            self._offer_pending_omega_conflict()
            return
        if (
            isinstance(error_type, type) and issubclass(error_type, InterruptedError)
        ) or isinstance(error_value, InterruptedError):
            self.is_cancelling = True
            self._job_failed = True
            self._download_status_session().mark_cancelling()
            self.job_finished()
            return
        self._download_status_session().fail(error_value)
        if not self.is_cancelling:
            self.job_finished()

    @staticmethod
    def _history_entry_kind(*, success, is_handoff, game_data=None, metadata=None, pre_existing_install=False):
        """Kind for a history entry, from flags present at job end.

        Failure overrides every other flag.  No transfer flag exists on
        either carrier at this point, so a transfer is indistinguishable
        from a handoff here and maps to ``handed_off`` (never invented
        plumbing for a distinct ``transferred`` kind).
        """
        if not success:
            return "failed"
        carriers = [c for c in (game_data, metadata) if isinstance(c, dict)]

        def _flag(*names):
            return any(carrier.get(name) for carrier in carriers for name in names)

        def _is_verify():
            if _flag("_is_verify"):
                return True
            return any(
                str(carrier.get("_operation") or carrier.get("job_type") or "").strip().lower()
                == "verify"
                for carrier in carriers
            )

        if _is_verify():
            return "verified"
        if is_handoff:
            return "handed_off"
        if (
            _flag("_is_rollback", "is_rollback", "pin_build", "_smart_update")
            or pre_existing_install
        ):
            return "updated"
        return "installed"

    def job_finished(self):
        """Clean up after job completion"""
        if not self.is_processing:
            return

        logger.info(
            f"Job '{os.path.basename(self.current_job or 'Unknown')}' finished."
        )

        if self.game_data:
            self._last_installed_game = self.game_data.get(
                "game_name", "Unknown"
            )

        is_handoff = getattr(self, "_is_handoff_job", False)
        if is_handoff:
            ddm_ok = getattr(self, "_last_handoff_success", True)
            self._last_handoff_success = None
            self._is_handoff_job = False
        else:
            ddm_ok = not self.is_cancelling and not self._job_failed

        if not self._slscheevo_ran:
            slscheevo_ok = None
        elif self._slscheevo_error:
            slscheevo_ok = False
        else:
            slscheevo_ok = True

        if not self._steamless_ran:
            steamless_ok = None
        elif self._steamless_error:
            steamless_ok = False
        else:
            steamless_ok = True

        self._update_status_for_job(
            ddm_ok=ddm_ok,
            slscheevo_ok=slscheevo_ok,
            steamless_ok=steamless_ok,
        )
        if is_handoff and ddm_ok:
            self._last_ddm_status_text = "Handed Off"

        # Record installation log entry for SimplifiedTerminalWidget
        if self.game_data:
            game_name = self.game_data.get("game_name", "Unknown")
            appid = self.game_data.get("appid", "N/A")

            download_duration = getattr(self, "_last_download_duration", 0)
            download_size = getattr(self, "_last_download_size", 0)
            total_size = getattr(self, "_last_total_size", 0)
            uncompressed_size = getattr(self, "_last_uncompressed_size", 0)
            avg_speed_bps = getattr(self, "_last_download_avg_speed", 0)

            self._last_download_duration = 0.0
            self._last_download_size = 0
            self._last_total_size = 0
            self._last_uncompressed_size = 0
            self._last_download_avg_speed = 0.0

            last_ach_status = getattr(self, "_last_slscheevo_status", "")
            ach_count = getattr(self, "_game_achievements_count", None)
            if last_ach_status == "skipped_no_ach":
                ach_status = "N/A"
            elif not self._slscheevo_ran:
                ach_status = "Skipped"
            else:
                if self._last_slscheevo_success:
                    ach_status = (
                        f"Generated ({ach_count})" if ach_count else "Generated"
                    )
                else:
                    ach_status = "Failed"
                sl_msg = getattr(self, "_last_slscheevo_message", "")
                if (
                    "no missing stats" in sl_msg.lower()
                    or "already exist" in sl_msg.lower()
                ):
                    ach_status = (
                        f"Up-to-date ({ach_count})"
                        if ach_count
                        else "Up-to-date"
                    )

            steamless_status = self.parse_steamless_result()

            history_entry = {
                "game_name": game_name,
                "appid": appid,
                "download_size": download_size,
                "total_size": total_size,
                "uncompressed_download_size": uncompressed_size,
                "download_duration": download_duration,
                "avg_speed": avg_speed_bps,
                "ach_status": ach_status,
                "steamless_status": steamless_status,
                "timestamp": time.time(),
                "success": ddm_ok,
                "handed_off": is_handoff,
                "kind": self._history_entry_kind(
                    success=ddm_ok,
                    is_handoff=is_handoff,
                    game_data=self.game_data,
                    metadata=getattr(self, "current_job_metadata", None),
                    pre_existing_install=bool(
                        getattr(self, "_pre_existing_install", False)
                    ),
                ),
            }

            if (
                self.main_window
                and hasattr(self.main_window, "simplified_terminal")
                and self.main_window.simplified_terminal
            ):
                self.main_window.simplified_terminal.add_history_entry(
                    history_entry
                )

        logger.debug("Job finished; GIF animation removed.")
        self._download_status_session().reset()
        self.game_data = None
        self.current_dest_path = None
        self._pre_download_entries = set()
        self.current_job_metadata = None
        self.slssteam_mode_was_active = False
        self.library_mode_was_active = False
        self.is_processing = False

        pending_component = getattr(self, "_pending_component_prompt", None)
        if pending_component:
            self._pending_component_prompt = None
            try:
                from ui.dialogs.settings_tabs.components_card import (
                    prompt_component_missing,
                )

                prompt_component_missing(self.main_window, pending_component)
            except Exception as e:
                logger.debug(f"Could not prompt for optional component: {e}")

        try:
            from core.steam_api import disconnect_shared_client

            disconnect_shared_client()
        except Exception as e:
            logger.debug(f"Error disconnecting shared client after job: {e}")

        try:
            from core.morrenus_api import pop_hubcap_manifest_used

            if pop_hubcap_manifest_used():
                if self.main_window and hasattr(
                    self.main_window, "refresh_hubcap_stats"
                ):
                    self.main_window.refresh_hubcap_stats()
            else:
                logger.debug(
                    "[Hubcap] Skipping post-job stats refresh (no Hubcap manifest quota was consumed)"
                )
        except Exception as e:
            logger.debug(f"[Hubcap] Error checking manifest usage flag: {e}")

        self._update_status_button_color()
        self.current_job = None

        self.is_download_paused = False
        self.download_task = None
        self.is_cancelling = False
        self._download_probe_in_flight = False
        self._handoff_probe_in_flight = False
        self._error_reported_for_job = False
        self._job_failed = False
        self._finalize_error = None
        self._finalize_tx_done = False
        self._finalize_tx_outcome = None
        self._finalize_worker_active = False
        self._omega_ack_required = False
        self._omega_ack_ok = True
        self._omega_cleanup_ok = True
        self._omega_consume_error = None
        self._delete_files_on_cancel = None
        self.active_workshop_job_id = None

        if self.speed_monitor_task:
            self.is_awaiting_speed_monitor_stop = True
            self._stop_speed_monitor()
        else:
            self.is_awaiting_speed_monitor_stop = False

        if self.download_runner is None:
            self.is_awaiting_download_stop = False

        if self.workshop_runner is None:
            self.is_awaiting_workshop_stop = False

        self.workshop_task = None

        if self.zip_task_runner is None:
            self.is_awaiting_zip_task_stop = False

        if (
            self.main_window
            and hasattr(self.main_window, "simplified_terminal")
            and self.main_window.simplified_terminal
        ):
            self.main_window.simplified_terminal.show_idle()

        # A stashed Omega conflict blocks dispatch until its recovery
        # prompt has been offered after worker cleanup.
        if getattr(self, "_pending_omega_conflict_job", None) is None:
            self.main_window.job_queue.check_if_safe_to_start_next_job()

    def _update_status_button_color(self):
        status = self.get_component_status()
        settings = self.main_window.settings
        accent_color = settings.value("accent_color", "#C06C84")

        ddm_status = status["ddm_status"]
        slscheevo_status = status["slscheevo_status"]
        steamless_status = status["steamless_status"]

        if (
            ddm_status == "error"
            or slscheevo_status == "error"
            or steamless_status == "error"
        ):
            overall_color = self.STATUS_ERROR
        elif (
            ddm_status == "in_progress"
            or slscheevo_status == "in_progress"
            or steamless_status == "in_progress"
        ):
            overall_color = self.STATUS_IN_PROGRESS
        elif (
            ddm_status == "ok"
            or slscheevo_status == "ok"
            or steamless_status == "ok"
        ):
            overall_color = self.STATUS_OK
        else:
            overall_color = accent_color

        if (
            self.main_window
            and hasattr(self.main_window, "bottom_titlebar")
            and self.main_window.bottom_titlebar
        ):
            self.main_window.bottom_titlebar.update_colored_circle_button(
                self.main_window.bottom_titlebar.status_button, overall_color
            )
            self.main_window.bottom_titlebar.no_previous_state = False

    def toggle_pause(self):
        if not self.download_task:
            return

        def _apply_toggle(paused):
            self.download_task.toggle_pause(paused)
            if paused:
                self._stop_speed_monitor()
            else:
                self._start_speed_monitor()

        try:
            session = self._ensure_download_status_started()
            paused = session.toggle_pause(_apply_toggle)
        except Exception as e:
            logger.error(f"Failed to toggle pause: {e}")
            return
        if paused is not None:
            self.is_download_paused = paused

    def cancel_current_job(self):
        if self.workshop_task and self.current_job:
            reply = ThemedMessageBox.question(
                self.main_window,
                "Cancel Job",
                "Are you sure you want to cancel the Workshop download?",
                ThemedMessageBox.StandardButton.Yes
                | ThemedMessageBox.StandardButton.No,
                ThemedMessageBox.StandardButton.No,
            )
            if reply == ThemedMessageBox.StandardButton.No:
                return
            logger.info("--- Cancelling Workshop job ---")
            self.is_cancelling = True
            if self.workshop_runner is not None:
                self.is_awaiting_workshop_stop = True
            if self.workshop_task:
                self.workshop_task.stop()
            return

        if not self.is_processing or (
            not self.download_task and not self.zip_task and not self.current_job
        ):
            return

        display_name = ""
        if self.game_data and isinstance(self.game_data, dict):
            display_name = str(
                self.game_data.get("game_name")
                or self.game_data.get("name")
                or ""
            ).strip()
        if not display_name and self.current_job:
            display_name = os.path.basename(self.current_job)

        existing_install = getattr(self, "_pre_existing_install", False)
        session = self._download_status_session()

        # Identity of the job being cancelled, captured before the first
        # modal. Task/session objects are compared by identity (a
        # replacement job may reuse the same current_job path) and the
        # session generation catches a reset/restart while prompting.
        def _identity_snapshot():
            return (
                session,
                getattr(session, "generation", None),
                self.__dict__.get("download_task"),
                self.__dict__.get("zip_task"),
                self.__dict__.get("download_runner"),
                self.__dict__.get("zip_task_runner"),
                self.__dict__.get("game_data"),
                self.__dict__.get("current_job"),
                self.__dict__.get("current_dest_path"),
                bool(self.__dict__.get("is_processing", False)),
            )

        _identity_before_prompt = _identity_snapshot()

        def _job_is_current():
            now = _identity_snapshot()
            return (
                now[1] == _identity_before_prompt[1]
                and all(
                    now[i] is _identity_before_prompt[i] for i in range(7)
                )
                and now[7:] == _identity_before_prompt[7:]
                and self.__dict__.get("_download_status", session) is session
            )

        def _mark_cancelling_now():
            # Runs after the user confirms the cancel and before the
            # delete question: a completion arriving during that modal
            # must already read as a cancellation (default: keep files).
            if not _job_is_current():
                return False
            self.is_cancelling = True
            self._finalize_cancel_event.set()
            if getattr(self, "download_runner", None) is not None:
                self.is_awaiting_download_stop = True
            self._delete_files_on_cancel = False
            return True

        if session.state.phase in ("running", "paused"):
            decision = session.request_cancel(
                display_name, existing_install=existing_install,
                on_confirmed=_mark_cancelling_now,
            )
            if not decision.confirmed:
                return
            if not _job_is_current():
                return
            delete_on_cancel = decision.delete_on_cancel
        else:
            # Pre-download phase (e.g. zip extraction) or a bare test
            # double that never started the session: keep the original
            # prompt order in TaskManager, with the delete prompt still
            # routed through the status host.
            reply = ThemedMessageBox.question(
                self.main_window,
                "Cancel Job",
                f"Are you sure you want to cancel the download for '{display_name}'?",
                ThemedMessageBox.StandardButton.Yes
                | ThemedMessageBox.StandardButton.No,
                ThemedMessageBox.StandardButton.No,
            )
            if reply == ThemedMessageBox.StandardButton.No:
                return
            if not _mark_cancelling_now():
                return
            session.mark_cancelling()
            delete_on_cancel = (
                False
                if existing_install
                else self._confirm_delete_on_cancel(existing_install)
            )
            if not _job_is_current():
                return

        logger.info(
            f"--- Cancelling job: {os.path.basename(self.current_job)} ---"
        )
        self.is_cancelling = True
        self._finalize_cancel_event.set()
        if self.download_runner is not None:
            self.is_awaiting_download_stop = True

        self._delete_files_on_cancel = delete_on_cancel

        if self.download_task:
            self.download_task.stop()
        if getattr(self, "zip_task", None) and hasattr(self.zip_task, "stop"):
            try:
                self.zip_task.stop()
            except Exception as e:
                logger.debug(f"Error stopping zip_task on cancel: {e}")
        if (
            self.download_task is not None
            and self.download_task.__class__.__name__ == "OmegaDownloadTask"
        ):
            # Pin the specific worker process at cancel time so a stale grace
            # timer can never SIGKILL a subsequent job's worker if the user
            # starts a new download within the 3-second grace window.
            target_proc = getattr(self.download_task, "process", None)
            if target_proc is not None:
                grace = threading.Timer(
                    3.0, self._kill_download_process, args=(target_proc,)
                )
                grace.daemon = True
                grace.start()
        else:
            self._kill_download_process()

        if self.achievement_task:
            self.achievement_task.stop()

        if self.steamless_task:
            self.steamless_task.stop()

    def _detect_existing_installation(self) -> bool:
        if not self.current_dest_path or not self.game_data:
            return False

        current_job_metadata = self.current_job_metadata or {}
        install_path = current_job_metadata.get("install_path")
        if install_path and os.path.exists(install_path):
            return True

        steamapps_dir = os.path.join(self.current_dest_path, "steamapps")
        appmanifest_path = os.path.join(
            steamapps_dir,
            f"appmanifest_{self.game_data.get('appid', '')}.acf",
        )
        if os.path.exists(appmanifest_path):
            return True

        game_dir = get_game_directory(self.current_dest_path, self.game_data)
        if os.path.isdir(game_dir):
            try:
                with os.scandir(game_dir) as entries:
                    for _ in entries:
                        return True
            except OSError:
                return True

        return False

    def _confirm_delete_on_cancel(self, existing_install: bool) -> bool:
        # Prompt wording/defaults live in the download-status session; the
        # Qt adapter (or the fallback host for test doubles) asks it.
        return self._download_status_session().ask_delete_on_cancel(
            existing_install
        )

    def _kill_download_process(self, target_proc=None):
        proc = (
            target_proc
            if target_proc is not None
            else getattr(self.download_task, "process", None)
        )
        if proc is not None:
            if target_proc is not None and proc.poll() is not None:
                # Parent already reaped: stale timers for a PREVIOUS job
                # must never touch another process (identity check), but
                # if this is still the current task's proc and its owned
                # group lives (descendant holding inherited stdout),
                # schedule bounded group cleanup off-thread.
                _task = getattr(self, "download_task", None)
                if _task is None or getattr(_task, "process", None) is not proc:
                    return
                _pgid = getattr(_task, "_owned_pgid", None)
                try:
                    from core.download_engine import process_group_alive

                    _group_alive = process_group_alive(_pgid)
                except Exception:
                    _group_alive = False
                if not _group_alive:
                    return

                def _group_cleanup(_p=proc, _pgid=_pgid):
                    try:
                        from core.download_engine import shutdown_process

                        shutdown_process(
                            _p,
                            grace_timeout=2,
                            kill_timeout=2,
                            owned_pgid=_pgid,
                        )
                    except Exception as cleanup_err:
                        logger.debug(
                            f"[TaskManager] Owned-group cleanup failed: {cleanup_err}"
                        )

                threading.Thread(
                    target=_group_cleanup,
                    name="omega-owned-group-cleanup",
                    daemon=True,
                ).start()
                return
            if psutil is None:
                logger.error(
                    "psutil unavailable; cannot terminate process safely."
                )
                return
            try:
                p = psutil.Process(proc.pid)
                for child in p.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                p.kill()
            except psutil.NoSuchProcess:
                pass
            except Exception as e:
                logger.error(f"Failed to kill process: {e}")

            # Leave the handle owned by the worker thread; nulling it here raced
            # the reader/wait path (AttributeError / false success). The task
            # reaps and clears it itself.

    def _cleanup_cancelled_job_files(self):
        if not self.game_data or not self.current_dest_path:
            return

        if getattr(self, "_pre_existing_install", False):
            logger.info(
                "Skipping cancelled job file cleanup: Pre-existing installation detected."
            )
            return

        try:
            from core.steam_helpers import is_path_in_steam_library
            from utils.game_modes import resolve_install_layout

            # Decide from the destination this job actually used, not from
            # game_data: the plain "Select Destination Folder" flow leaves
            # install_path/is_standalone unset, and reading game_data there
            # classified a custom folder as a Steam library and rmtree'd it.
            is_standalone = not is_path_in_steam_library(self.current_dest_path)
            _, game_dir = resolve_install_layout(
                self.current_dest_path, self.game_data
            )

            if is_standalone:
                # Never delete the user-selected destination folder itself (e.g.
                # ~/Games), and never delete entries that were already there
                # when the download started.
                logger.info(f"[CancelCleanup] Preserving standalone custom root folder: {game_dir}")
                if os.path.isdir(game_dir):
                    keep = getattr(self, "_pre_download_entries", set())
                    removed = _remove_entries_created_since(game_dir, keep)
                    if removed:
                        logger.info(
                            f"[CancelCleanup] Removed {removed} partial entr{'y' if removed == 1 else 'ies'} "
                            f"from {game_dir}"
                        )
            else:
                steamapps_dir = os.path.join(self.current_dest_path, "steamapps")
                common_dir = os.path.join(steamapps_dir, "common")
                acf_path = os.path.join(
                    steamapps_dir, f"appmanifest_{self.game_data['appid']}.acf"
                )

                if os.path.exists(game_dir):
                    shutil.rmtree(game_dir)
                if os.path.exists(acf_path):
                    os.remove(acf_path)

                if not self.slssteam_mode_was_active:
                    try:
                        if os.path.exists(common_dir):
                            os.rmdir(common_dir)
                        if os.path.exists(steamapps_dir):
                            os.rmdir(steamapps_dir)
                    except OSError:
                        pass

            # Per-run manifest dirs only: never rmtree the fixed shared
            # mistwalker_manifests dir (legacy read-only fallback that other
            # jobs/processes may still be reading).
            _fixed_manifest_dir = os.path.normpath(
                os.path.join(tempfile.gettempdir(), "mistwalker_manifests")
            )
            _per_run_dirs = []
            if isinstance(self.game_data, dict) and self.game_data.get("_manifest_dir"):
                _per_run_dirs.append(self.game_data["_manifest_dir"])
            _dl_task = getattr(self, "download_task", None)
            _prep_dir = getattr(_dl_task, "_prep_manifest_dir", None) if _dl_task is not None else None
            if _prep_dir:
                _per_run_dirs.append(_prep_dir)
            for _cand in _per_run_dirs:
                _cand_norm = os.path.normpath(_cand)
                if (
                    _cand_norm != _fixed_manifest_dir
                    and os.path.basename(_cand_norm).startswith("mistwalker_manifests_")
                    and os.path.isdir(_cand_norm)
                ):
                    shutil.rmtree(_cand_norm)

        except OSError as e:
            logger.error(f"Failed during cancel cleanup: {e}")

    def cleanup(self):
        """Clean up all tasks during shutdown"""
        self._stop_speed_monitor()

        if self.download_task and self.download_task.process:
            self.download_task.stop()
            self._kill_download_process()

        if self.achievement_task:
            self.achievement_task.stop()

        if self.steamless_task:
            self.steamless_task.stop()

        TaskRunner.stop_all_active()

    def get_component_status(self):
        if self.is_processing:
            if self.download_task or self.zip_task:
                ddm_status = "in_progress"
                ddm_status_text = "Downloading..."
                slscheevo_status = self._last_slscheevo_status
                slscheevo_status_text = self._last_slscheevo_status_text
                steamless_status = self._last_steamless_status
                steamless_status_text = self._last_steamless_status_text
            elif self.steamless_task:
                ddm_status = "ok"
                ddm_status_text = "Completed"
                slscheevo_status = self._last_slscheevo_status
                slscheevo_status_text = self._last_slscheevo_status_text
                steamless_status = "in_progress"
                steamless_status_text = "Running..."
            elif self.achievement_task:
                ddm_status = "ok"
                ddm_status_text = "Completed"
                slscheevo_status = "in_progress"
                slscheevo_status_text = "Generating achievements..."
                steamless_status = self._last_steamless_status
                steamless_status_text = self._last_steamless_status_text
            else:
                ddm_status = self._last_ddm_status
                ddm_status_text = self._last_ddm_status_text
                slscheevo_status = self._last_slscheevo_status
                slscheevo_status_text = self._last_slscheevo_status_text
                steamless_status = self._last_steamless_status
                steamless_status_text = self._last_steamless_status_text
        else:
            ddm_status = self._last_ddm_status
            ddm_status_text = self._last_ddm_status_text
            slscheevo_status = self._last_slscheevo_status
            slscheevo_status_text = self._last_slscheevo_status_text
            steamless_status = self._last_steamless_status
            steamless_status_text = self._last_steamless_status_text

        return {
            "ddm_status": ddm_status,
            "ddm_status_text": ddm_status_text,
            "slscheevo_status": slscheevo_status,
            "slscheevo_status_text": slscheevo_status_text,
            "steamless_status": steamless_status,
            "steamless_status_text": steamless_status_text,
        }

    def _update_status_for_job(
        self, ddm_ok=True, slscheevo_ok=None, steamless_ok=None
    ):
        self._last_ddm_status = "ok" if ddm_ok else "error"
        self._last_ddm_status_text = "Completed" if ddm_ok else "Failed"

        if slscheevo_ok is None:
            self._last_slscheevo_status = "not_run"
            self._last_slscheevo_status_text = "N/A"
        else:
            self._last_slscheevo_status = "ok" if slscheevo_ok else "error"
            if slscheevo_ok:
                ach_count = getattr(self, "_game_achievements_count", None)
                sl_msg = getattr(self, "_last_slscheevo_message", "")
                if (
                    "already exist" in sl_msg.lower()
                    or "no missing stats" in sl_msg.lower()
                    or "already exists" in sl_msg.lower()
                ):
                    self._last_slscheevo_status_text = (
                        f"Up-to-date ({ach_count})"
                        if ach_count
                        else "Up-to-date"
                    )
                else:
                    self._last_slscheevo_status_text = (
                        f"Generated ({ach_count})" if ach_count else "Generated"
                    )
            else:
                self._last_slscheevo_status_text = "Failed"

        if steamless_ok is None:
            self._last_steamless_status = "not_run"
            self._last_steamless_status_text = "N/A"
        else:
            log_text = "\n".join(self._steamless_progress_log).lower()
            is_linux_no_drm = "no suitable game executables found" in log_text
            self._last_steamless_status = (
                "ok" if (steamless_ok or is_linux_no_drm) else "error"
            )
            self._last_steamless_status_text = self._get_steamless_status_text()