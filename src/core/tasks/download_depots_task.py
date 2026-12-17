import logging
import os
from collections.abc import Mapping
from pathlib import Path
import hashlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import List, Tuple, Optional, Dict, Any

from PyQt6.QtCore import QObject, pyqtSignal

from utils.helpers import (
    resource_path,
    ensure_dotnet_availability,
    get_dotnet_path,
    get_dotnet_env,
    get_base_path,
)
from utils.settings import get_settings
from utils.lua_parsing import iter_live_matches

from core.download_engine import (
    get_fixed_max_downloads,
    proxy_provider_kwargs,
    redact_proxy_text,
    redact_proxy_url,
    region_suffix,
)
from core.tasks.prepared_download import PreparedDepot, PreparedDownload

# Third-party imports
try:
    import psutil
except ImportError:
    logging.critical(
        "Failed to import 'psutil'. Pausing/resuming downloads will not work."
    )
    psutil = None

logger = logging.getLogger(__name__)


class DownloadDepotsTask(QObject):
    """
    Manages the downloading of Steam depots. Handles process management,
    progress tracking, and pause/resume functionality.
    """

    progress = pyqtSignal(str)
    progress_percentage = pyqtSignal(int)
    speed_update = pyqtSignal(str)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)

    _dl_retry_delays = (30, 60, 120)
    _max_total_resume_attempts = 10
    _dl_stall_secs = 600
    _dl_stall_errors = 1000
    _dl_silence_reset = 60

    def __init__(self):
        super().__init__()
        self._is_running = True
        self.last_plan_preview = None
        self.percentage_regex = re.compile(r"(\d{1,3}(?:\.\d{1,2})?)%")
        self.last_percentage = -1
        self.process: Optional[subprocess.Popen] = None
        # Set once the task has emitted completed/error, so a stray return path
        # can be caught in run()'s finally instead of leaving the queue stalled.
        self._terminal_signal_emitted = False

        self.total_download_size_for_this_job = 0
        self.actual_download_bytes_for_this_job = 0
        self.actual_uncompressed_bytes_for_this_job = 0
        self._current_depot_downloaded_bytes = 0
        self._current_depot_uncompressed_bytes = 0
        self.completed_so_far_for_this_job = 0
        self.current_depot_size = 0
        self._last_log_time = 0
        self._log_buffer = []
        self.temp_file_list = None
        self.temp_file_lists = []
        self._temp_keys_files = []
        self._prep_manifest_dir = None
        self.download_dir = ""
        self._last_speed_calc_time = 0.0
        self._last_downloaded_bytes = 0.0
        self._smooth_speed_bps = 0.0
        self._is_validating = False
        self._lancache_error_detected = False
        self._current_depot_key_denied = False
        self._current_depot_error_reason = ""
        self._current_depot_zero_downloaded = False
        self._current_depot_errors = 0
        self._current_depot_network_error = ""
        self._current_depot_last_errors: List[str] = []
        self._current_depot_manifest_error = False
        self._current_depot_last_recovery_err = ""
        self._flood_count = 0
        self._flood_chunks: set = set()
        self._flood_last = 0.0
        self._flood_last_line = ""
        self._dl_last_pct: Optional[float] = None
        self._dl_pct_time: Optional[float] = None
        self._dl_err_since_pct = 0
        self._dl_last_output = 0.0
        # Requested download region for speed labels: set by
        # _prepare_downloads from the -cellid the request actually carries
        # (0 = auto; the label then omits the region entirely).
        self._requested_cell_id = 0
        self._kuroko_manager = None
        self._proxy_info_tag = None

    def _emit_completed(self):
        """Emit the terminal 'task ended' signal exactly once."""
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.completed.emit()

    def _emit_error(self, payload):
        """Emit the terminal error signal exactly once."""
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.error.emit(payload)

    def _emit_plan_preview(self, prepared, app_id=None, *, is_running=None):
        """Best-effort read-only plan preview over prepared records.

        Emits the formatted one-line summary (plus an unknown-legacy note)
        on ``progress`` and stores the result on ``last_plan_preview``.
        Never raises and emits nothing when no preview is available.
        ``is_running`` overrides the liveness source (the Omega task's
        helper instance never runs its own run() loop, so its flag does
        not track the owning task's cancellation).
        """
        self.last_plan_preview = None
        running = is_running or (lambda: self._is_running)
        if not running():
            return None
        event = threading.Event()

        def _watch():
            while running():
                if event.wait(0.1):
                    return
            event.set()

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        try:
            from core.tasks.prepared_download import (
                format_plan_preview_line,
                run_plan_preview,
            )

            preview = run_plan_preview(
                prepared, app_id=app_id, cancel_event=event
            )
        except Exception as e:
            logger.debug(f"[DownloadDepotsTask] Plan preview failed: {e}")
            preview = None
        finally:
            event.set()
            watcher.join(timeout=2.0)
        self.last_plan_preview = preview
        if preview is not None:
            self.progress.emit(format_plan_preview_line(preview))
            if preview.unknown_legacy:
                self.progress.emit(
                    "Plan: unknown legacy depots not tracked: "
                    + ", ".join(preview.unknown_legacy)
                )
        return preview

    def _requested_region_suffix(self) -> str:
        """Region suffix for speed labels (requested cellid only; no cap).

        DDM has no speed-cap argument or label — the region tag names the
        cellid this request actually carried (captured in prep), nothing
        more.
        """
        return region_suffix(getattr(self, "_requested_cell_id", 0))

    @property
    def is_running_flag(self) -> bool:
        """Property to access the private running state safely."""
        return self._is_running

    @property
    def _wireproxy_manager(self):
        """Backward-compatibility alias for _kuroko_manager."""
        return self._kuroko_manager

    @_wireproxy_manager.setter
    def _wireproxy_manager(self, value):
        self._kuroko_manager = value

    def run(
        self, game_data: Dict[str, Any], selected_depots: List[str], dest_path: str
    ):
        """
        Main execution method to download selected depots.
        """
        logger.info(f"Download task starting for {len(selected_depots)} depots.")
        self.game_data = game_data
        self.dest_path = dest_path
        self._terminal_signal_emitted = False
        self._temp_files_cleaned = False
        current_cmd: Optional[List[str]] = None

        try:
            # Required-route jobs cannot be honoured by this backend: the
            # .NET bootstrap below may fetch before any proxy exists, prep
            # legs run unrequired, and the stealth fallback prompt times
            # out to direct. Fail closed HERE - before dotnet setup, proxy
            # setup, or prep - exactly once (the finally still cleans up
            # the absent proxy manager). Unflagged jobs are untouched.
            if isinstance(game_data, dict) and game_data.get("_require_proxy"):
                _req_msg = (
                    "This job was prepared under a required stealth route, but the "
                    "DepotDownloaderMod backend cannot honour a required proxy "
                    "route; refusing to download directly. Retry this update with "
                    "the ASSella (Omega) download backend, or start a new update "
                    "from the library. No direct download was attempted."
                )
                logger.error(f"[DownloadDepotsTask] {_req_msg}")
                self.progress.emit(f"ERROR: {_req_msg}")
                self._emit_error((RuntimeError, _req_msg, None))
                return

            # Check for .NET 9 availability before proceeding (will attempt auto-install if missing)
            self.progress.emit("Checking .NET 9 runtime availability...")
            if not ensure_dotnet_availability():
                self.progress.emit(
                    "ERROR: .NET 9 runtime is required and could not be installed automatically."
                )
                logger.critical(".NET 9 runtime not available")
                self._emit_error((RuntimeError, ".NET 9 runtime not available", None))
                return

            settings = get_settings()
            proxy_url = None
            failover_from = None
            while self._is_running:
                try:
                    proxy_url = self._setup_stealth_proxy(settings, failover_from=failover_from)
                    break
                except Exception as e:
                    logger.warning(f"[DownloadDepotsTask] Stealth proxy setup failed: {redact_proxy_text(e)}")
                    if not self._is_running:
                        self._emit_completed()
                        return
                    from utils.kuroko import prompt_stealth_fallback
                    user_action = prompt_stealth_fallback(redact_proxy_text(str(e)))
                    if user_action == "retry":
                        self.progress.emit("Retrying stealth connection (reconnecting/rotating)...")
                        failover_from = getattr(getattr(self, "_kuroko_manager", None), "endpoint_id", None) or "active"
                        self._cleanup_stealth_proxy()
                        continue
                    elif user_action == "direct":
                        self.progress.emit("[Warning] Stealth connection failed. Continuing with direct (non-stealth) connection per user request.")
                        proxy_url = None
                        break
                    else:
                        self._is_running = False
                        self.progress.emit("Download cancelled due to stealth connection failure.")
                        logger.info(f"[DownloadDepotsTask] User cancelled download on stealth failure: {redact_proxy_text(e)}")
                        self._emit_error((InterruptedError, "Download cancelled due to stealth connection failure.", None))
                        return

            if not self._is_running:
                logger.info("[DownloadDepotsTask] Download task stopped during stealth setup.")
                self._emit_completed()
                return

            prepared = self._prepare_downloads(
                game_data, selected_depots, dest_path, proxy_url=proxy_url
            )
            commands, skipped_depots, depot_sizes = prepared
            self._emit_plan_preview(prepared, app_id=game_data.get("appid"))
            if not self._is_running:
                logger.info("[DownloadDepotsTask] Download task stopped during plan preview.")
                self._emit_completed()
                return

            if not commands:
                if skipped_depots:
                    err_msg = (
                        f"Download aborted: Unable to obtain valid manifests for depot(s): {', '.join(skipped_depots)}. "
                        "Please verify the depot ID or manifest ID, or choose another build."
                    )
                    logger.error(f"[DownloadDepotsTask] {err_msg}")
                    self.progress.emit(f"ERROR: {err_msg}")
                    self._emit_error((RuntimeError, err_msg, None))
                else:
                    self.progress.emit(
                        "No valid download commands to execute. Task finished."
                    )
                    self._emit_completed()
                return

            total_depots = len(commands)
            self.total_download_size_for_this_job = sum(depot_sizes)

            # Disk-space pre-check: fail fast with a clear message instead of
            # dying mid-download on a full disk. 1.2x margin covers the
            # unpacked (uncompressed) size overshoot. Unknown sizes (0)
            # never block the download.
            if self.total_download_size_for_this_job > 0:
                try:
                    import shutil

                    needed = int(self.total_download_size_for_this_job * 1.2)
                    free = shutil.disk_usage(dest_path).free
                    if free < needed:
                        err_msg = (
                            f"Not enough disk space: need ~{needed / 1e9:.1f} GB, "
                            f"only {free / 1e9:.1f} GB free at {dest_path}. "
                            "Free space or choose another download location."
                        )
                        logger.error(f"[DownloadDepotsTask] {err_msg}")
                        self.progress.emit(f"ERROR: {err_msg}")
                        self._emit_error((RuntimeError, err_msg, None))
                        return
                except Exception as _disk_err:
                    logger.debug(f"[DownloadDepotsTask] Disk-space pre-check skipped: {_disk_err}")

            self.actual_download_bytes_for_this_job = 0
            self.actual_uncompressed_bytes_for_this_job = 0
            self.completed_so_far_for_this_job = 0

            logger.info(
                f"Task tracking total download size: {self.total_download_size_for_this_job} bytes"
            )

            # Track sidecar writes across all depots — determines DD_DELTA vs DD_FULL
            _sidecar_written_count = 0
            for i, current_cmd in enumerate(commands):
                if not self._is_running:
                    logger.info("Download task stopping before next depot.")
                    break

                try:
                    depot_id = current_cmd[current_cmd.index("-depot") + 1]
                except (ValueError, IndexError):
                    depot_id = f"depot_{i}"
                self.current_depot_size = depot_sizes[i]

                self.progress.emit(
                    f"--- Starting download for depot {depot_id} "
                    f"({i + 1}/{total_depots}) [Size: {self.current_depot_size} bytes] ---"
                )
                depot_start_time = time.time()

                # Determine creation flags for Windows to hide the console window
                creation_flags = 0
                if sys.platform == "win32":
                    creation_flags = subprocess.CREATE_NO_WINDOW

                return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                if not self._is_running:
                    logger.info("Download task stopping because stop() was called.")
                    self._emit_completed()
                    return

                # 1. Automatic LanCache fallback: if LanCache was used and failed, retry directly
                if return_code != 0 and "-use-lancache" in current_cmd and self._is_running:
                    fallback_msg = (
                        f"LanCache download issue encountered for depot {depot_id} (exit code {return_code}). "
                        "Automatically falling back to direct connection without LanCache..."
                    )
                    self.progress.emit(fallback_msg)
                    logger.warning(fallback_msg)

                    fallback_cmd = [arg for arg in current_cmd if arg != "-use-lancache"]
                    current_cmd = fallback_cmd
                    commands[i] = current_cmd
                    return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                    if not self._is_running:
                        logger.info("Download task stopping because stop() was called.")
                        self._emit_completed()
                        return

                # 2. Check for mid-flight stealth proxy or network connection failure
                if return_code != 0 and not self._current_depot_key_denied and self._is_running:
                    is_stealth_active = bool(self._kuroko_manager or "-proxy" in current_cmd)
                    is_stealth_dropped = is_stealth_active and (
                        bool(self._current_depot_network_error)
                        or (self._kuroko_manager and not self._kuroko_manager.is_running)
                    )

                    if is_stealth_dropped:
                        net_err = self._current_depot_network_error or "Stealth connection dropped or timed out mid-download."
                        logger.warning(f"[DownloadDepotsTask] Mid-flight stealth error on depot {depot_id}: {net_err}")

                        # 2a. Attempt automatic pool rotation failover if rotation is enabled
                        rotation_on = settings.value("stealth_rotation_enabled", False, type=bool)
                        failed_over = False
                        if rotation_on:
                            self.progress.emit(f"Stealth connection interrupted on depot {depot_id}. Attempting pool failover...")
                            prev_id = getattr(self._kuroko_manager, "endpoint_id", None)
                            self._cleanup_stealth_proxy()
                            try:
                                new_url = self._setup_stealth_proxy(settings, failover_from=prev_id)
                                active_url = self._kuroko_manager.proxy_url if self._kuroko_manager else new_url
                                if active_url:
                                    for c in commands[i:]:
                                        if "-proxy" in c:
                                            p_idx = c.index("-proxy")
                                            c[p_idx + 1] = active_url
                                        else:
                                            c.extend(["-proxy", active_url])
                                    current_cmd = commands[i]
                                    self.progress.emit(f"Failed over to new stealth endpoint: {redact_proxy_url(active_url)}. Resuming depot {depot_id}...")
                                    return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                                    if not self._is_running:
                                        logger.info("Download task stopping because stop() was called.")
                                        self._emit_completed()
                                        return
                                    if return_code == 0:
                                        failed_over = True
                            except Exception as failover_err:
                                logger.warning(f"[DownloadDepotsTask] Stealth pool failover failed: {redact_proxy_text(failover_err)}")

                        # 2b. If rotation failed or is disabled, prompt user with modal fallback
                        if not failed_over and return_code != 0:
                            if not self._is_running:
                                logger.info("Download task stopping because stop() was called.")
                                self._emit_completed()
                                return
                            from utils.kuroko import prompt_stealth_fallback
                            user_action = prompt_stealth_fallback(redact_proxy_text(net_err))
                            if user_action == "retry":
                                self.progress.emit(f"Stealth dropped mid-download. Reconnecting stealth proxy for depot {depot_id}...")
                                prev_id = getattr(getattr(self, "_kuroko_manager", None), "endpoint_id", None) or "active"
                                self._cleanup_stealth_proxy()
                                try:
                                    new_proxy_url = self._setup_stealth_proxy(settings, failover_from=prev_id)
                                    active_url = self._kuroko_manager.proxy_url if self._kuroko_manager else new_proxy_url
                                    if active_url:
                                        for c in commands[i:]:
                                            if "-proxy" in c:
                                                p_idx = c.index("-proxy")
                                                c[p_idx + 1] = active_url
                                            else:
                                                c.extend(["-proxy", active_url])
                                        current_cmd = commands[i]
                                        return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                                        if not self._is_running:
                                            logger.info("Download task stopping because stop() was called.")
                                            self._emit_completed()
                                            return
                                except Exception as retry_err:
                                    logger.warning(f"[DownloadDepotsTask] Stealth retry failed: {redact_proxy_text(retry_err)}")
                            elif user_action == "direct":
                                self.progress.emit(f"Stealth dropped mid-download. Proceeding directly (non-stealth) for depot {depot_id}...")
                                self._cleanup_stealth_proxy()
                                for c in commands[i:]:
                                    while "-proxy" in c:
                                        p_idx = c.index("-proxy")
                                        if p_idx + 1 < len(c):
                                            del c[p_idx:p_idx + 2]
                                        else:
                                            del c[p_idx]
                                current_cmd = commands[i]
                                return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                                if not self._is_running:
                                    logger.info("Download task stopping because stop() was called.")
                                    self._emit_completed()
                                    return
                            else:
                                self._is_running = False
                                self.progress.emit("Download cancelled due to stealth connection failure.")
                                logger.info(f"[DownloadDepotsTask] Download cancelled by user after stealth drop: {net_err}")
                                self._cleanup_temp_files()
                                self._emit_error((InterruptedError, "Download cancelled due to stealth connection failure.", None))
                                return

                # 2.5. Resume-retry for transient drops: do not treat a dropped network run
                # or chunk-retry stall as a poisoned manifest when the local manifest is valid.
                try:
                    manifest_idx = current_cmd.index("-manifest")
                    cur_manifest_id = current_cmd[manifest_idx + 1]
                    mf_idx = current_cmd.index("-manifestfile")
                    cur_manifest_file_path = current_cmd[mf_idx + 1]
                except (ValueError, IndexError):
                    cur_manifest_id = None
                    cur_manifest_file_path = None

                manifest_ok_locally = False
                manifest_check_reason = ""
                if cur_manifest_file_path and os.path.exists(cur_manifest_file_path):
                    try:
                        from utils.manifest_resolver import is_valid_manifest, validate_manifest_reason
                        if is_valid_manifest(cur_manifest_file_path):
                            manifest_ok_locally = True
                        else:
                            _, manifest_check_reason = validate_manifest_reason(cur_manifest_file_path)
                    except Exception as _mv_err:
                        manifest_check_reason = f"validation check error: {_mv_err}"

                should_resume_retry = (
                    return_code != 0
                    and self._is_running
                    and not self._current_depot_key_denied
                    and not self._current_depot_manifest_error
                    and (
                        self.last_percentage != -1
                        or self._current_depot_downloaded_bytes > 0
                        or bool(self._current_depot_network_error)
                        or self._current_depot_errors > 0
                        or manifest_ok_locally
                    )
                )
                resume_exhausted_msg = ""
                if should_resume_retry:
                    _dl_tries = 0
                    _total_resumes = 0
                    _prev_pct = self._dl_last_pct if self._dl_last_pct is not None else (
                        float(self.last_percentage) if self.last_percentage >= 0 else None
                    )
                    while (
                        return_code != 0
                        and self._is_running
                        and not self._current_depot_key_denied
                        and not self._current_depot_manifest_error
                        and _dl_tries < len(self._dl_retry_delays)
                        and _total_resumes < self._max_total_resume_attempts
                    ):
                        _delay = self._dl_retry_delays[_dl_tries]
                        _dl_tries += 1
                        _total_resumes += 1
                        _msg = (
                            f"DepotDownloader stopped for depot {depot_id} (exit code {return_code}). "
                            f"Manifest is intact; resuming in {_delay}s "
                            f"(attempt {_dl_tries}/{len(self._dl_retry_delays)}, total {_total_resumes}/{self._max_total_resume_attempts})..."
                        )
                        self.progress.emit(_msg)
                        logger.warning(_msg)
                        _t_end = time.time() + _delay
                        while self._is_running and time.time() < _t_end:
                            time.sleep(0.25)
                        if not self._is_running:
                            logger.info("Download task stopping because stop() was called.")
                            self._emit_completed()
                            return
                        retry_cmd = [arg for arg in current_cmd if arg != "-use-lancache"]
                        current_cmd = retry_cmd
                        commands[i] = current_cmd
                        return_code = self._execute_depot_cmd(current_cmd, creation_flags, depot_id)
                        if not self._is_running:
                            logger.info("Download task stopping because stop() was called.")
                            self._emit_completed()
                            return
                        _cur_pct = self._dl_last_pct if self._dl_last_pct is not None else (
                            float(self.last_percentage) if self.last_percentage >= 0 else None
                        )
                        if return_code != 0 and (
                            (_cur_pct is not None and _cur_pct != _prev_pct)
                            or self._current_depot_downloaded_bytes > 0
                        ):
                            _dl_tries = 0
                            _prev_pct = _cur_pct
                    if return_code != 0 and _total_resumes >= self._max_total_resume_attempts:
                        resume_exhausted_msg = (
                            f"Stalled after {_total_resumes} resume attempts without completing."
                        )

                # 3. Attempt smart manifest recovery via wudrm / Steam CDN ONLY when the
                # manifest is actually missing, corrupt/unparseable, or DepotDownloader
                # reported a manifest parsing/verification failure.
                self._current_depot_last_recovery_err = ""
                if (
                    return_code != 0
                    and not self._current_depot_key_denied
                    and self._is_running
                    and (not manifest_ok_locally or self._current_depot_manifest_error)
                ):
                    recovered_manifest = False
                    if cur_manifest_id and cur_manifest_file_path:
                        rec_msg = (
                            f"DepotDownloader failed for depot {depot_id} (exit code {return_code}). "
                            f"Suspecting corrupted/invalid manifest ({manifest_check_reason or 'manifest error'}). "
                            f"Attempting fresh recovery via wudrm (Steam CDN)..."
                        )
                        self.progress.emit(rec_msg)
                        logger.warning(rec_msg)

                        # Purge suspected bad manifest from disk
                        for bad_p in [
                            cur_manifest_file_path,
                            cur_manifest_file_path + ".sha",
                            os.path.join(self.download_dir, ".DepotDownloader", f"{depot_id}_{cur_manifest_id}.manifest"),
                            os.path.join(self.download_dir, ".DepotDownloader", f"{depot_id}_{cur_manifest_id}.manifest.sha"),
                        ]:
                            try:
                                if os.path.exists(bad_p):
                                    os.remove(bad_p)
                            except OSError as rm_err:
                                logger.debug(f"[DownloadDepotsTask] Could not remove {bad_p}: {rm_err}")

                        try:
                            from core import morrenus_api
                            depots_map = game_data.get("depots", {})
                            d_info = depots_map.get(str(depot_id)) or depots_map.get(int(depot_id)) or {}
                            d_key = d_info.get("key") if isinstance(d_info, dict) else None
                            if not d_key:
                                from managers.depot_key_manager import DepotKeyManager
                                d_key = DepotKeyManager().get_depot_keys(str(game_data.get("appid", ""))).get(str(depot_id))

                            raw_bytes, gen_err = morrenus_api.generate_single_manifest(
                                depot_id, cur_manifest_id, depot_key=d_key
                            )
                            if raw_bytes:
                                from utils.manifest_resolver import sanitize_manifest_bytes, is_valid_manifest, validate_manifest_reason
                                clean_bytes = sanitize_manifest_bytes(raw_bytes)
                                if is_valid_manifest(clean_bytes):
                                    os.makedirs(os.path.dirname(cur_manifest_file_path), exist_ok=True)
                                    with open(cur_manifest_file_path, "wb") as mf:
                                        mf.write(clean_bytes)
                                    recovered_manifest = True
                                    self.progress.emit(f"Successfully re-fetched clean manifest for depot {depot_id} via wudrm/Steam CDN. Retrying download...")
                                    logger.info(f"[DownloadDepotsTask] Re-fetched clean manifest for depot {depot_id} ({len(clean_bytes)} bytes)")
                                else:
                                    _, v_err = validate_manifest_reason(clean_bytes)
                                    self._current_depot_last_recovery_err = f"Re-fetched manifest failed validation ({v_err})"
                                    logger.error(f"[DownloadDepotsTask] Re-fetched manifest for depot {depot_id} is invalid: {v_err}")
                            else:
                                self._current_depot_last_recovery_err = gen_err or "Unknown recovery error"
                                logger.error(f"[DownloadDepotsTask] wudrm manifest recovery failed for depot {depot_id}: {gen_err}")
                        except Exception as _rec_e:
                            self._current_depot_last_recovery_err = str(_rec_e)
                            logger.error(f"[DownloadDepotsTask] Error during wudrm manifest recovery: {_rec_e}")

                    if recovered_manifest and self._is_running:
                        retry_cmd = [arg for arg in current_cmd if arg != "-use-lancache"]
                        return_code = self._execute_depot_cmd(retry_cmd, creation_flags, depot_id)
                        if not self._is_running:
                            logger.info("Download task stopping because stop() was called.")
                            self._emit_completed()
                            return

                if not self._is_running:
                    logger.info("Download task stopping because stop() was called.")
                    self._emit_completed()
                    return

                # 4. Final failure check: report accurate, detailed process diagnostics
                if return_code != 0:
                    if self._current_depot_key_denied:
                        error_msg = (
                            f"Download aborted: No valid decryption key for depot {depot_id}. "
                            f"{self._current_depot_error_reason or 'AccessDenied from Steam'}"
                        )
                    elif self._current_depot_zero_downloaded and self.current_depot_size > 0:
                        detail = "; ".join(self._current_depot_last_errors[-3:]) if self._current_depot_last_errors else ""
                        error_msg = (
                            f"Download aborted: 0 bytes downloaded for depot {depot_id} "
                            f"(expected {self.current_depot_size} bytes, exit code {return_code})."
                            + (f"\nLast downloader output: {detail}" if detail else "")
                        )
                    else:
                        mf_id_disp = cur_manifest_id or "unknown"
                        details: List[str] = [f"DepotDownloader exit code: {return_code}"]
                        if self._current_depot_error_reason:
                            details.append(f"Reason: {self._current_depot_error_reason}")
                        if self._current_depot_network_error:
                            details.append(f"Network error: {self._current_depot_network_error}")
                        if resume_exhausted_msg:
                            details.append(resume_exhausted_msg)
                        if self._current_depot_last_errors:
                            details.append("Last output:\n  - " + "\n  - ".join(self._current_depot_last_errors[-4:]))
                        if not manifest_ok_locally or self._current_depot_manifest_error:
                            if manifest_check_reason:
                                details.append(f"Manifest check: {manifest_check_reason}")
                            if self._current_depot_last_recovery_err:
                                details.append(f"Manifest recovery failed: {self._current_depot_last_recovery_err}")
                            header = (
                                f"Poisoned/corrupted manifest for depot {depot_id} (Manifest {mf_id_disp}): "
                                "failed validation or manifest recovery."
                            )
                        else:
                            details.append("Local manifest file passed validation (not corrupted).")
                            header = (
                                f"Download failed for depot {depot_id} (Manifest {mf_id_disp}) "
                                "after retries."
                            )
                        error_msg = redact_proxy_text(header + "\n\n" + "\n".join(details))
                    self.progress.emit(f"ERROR: {error_msg}")
                    logger.error(f"[DownloadDepotsTask] {error_msg}")
                    self._cleanup_temp_files()
                    self._emit_error((RuntimeError, error_msg, None))
                    return

                # 5. Success accounting and post-depot artifacts
                self.completed_so_far_for_this_job += self.current_depot_size
                self.actual_download_bytes_for_this_job += self._current_depot_downloaded_bytes
                self.actual_uncompressed_bytes_for_this_job += self._current_depot_uncompressed_bytes
                # No legacy autotune: DDM runs at the fixed max_downloads
                # captured by _prepare_downloads; nothing is learned here.
                self._current_depot_downloaded_bytes = 0
                self._current_depot_uncompressed_bytes = 0
                self._last_speed_calc_time = 0.0
                self._smooth_speed_bps = 0.0
                # Copy manifest and create .sha sidecar in .DepotDownloader to enable future delta updates
                try:
                    # Safely extract manifest_id and manifest_file_path via flag names
                    manifest_idx = current_cmd.index("-manifest")
                    manifest_id = current_cmd[manifest_idx + 1]
                    mf_idx = current_cmd.index("-manifestfile")
                    manifest_file_path = current_cmd[mf_idx + 1]

                    dest_depot_downloader = os.path.join(self.download_dir, ".DepotDownloader")
                    os.makedirs(dest_depot_downloader, exist_ok=True)

                    dest_manifest_path = os.path.join(dest_depot_downloader, f"{depot_id}_{manifest_id}.manifest")

                    if os.path.exists(manifest_file_path):
                        from utils.manifest_resolver import copy_validated_manifest
                        ok, reason, _ = copy_validated_manifest(
                            manifest_file_path,
                            dest_manifest_path,
                            expected_depot_id=depot_id,
                            expected_manifest_id=manifest_id,
                            allow_zip=True,
                            sanitize=True,
                            write_sha=True,
                        )
                        if ok:
                            _sidecar_written_count += 1
                            logger.info(f"Successfully copied manifest and created SHA sidecar for depot {depot_id} to enable delta patching.")

                            try:
                                from utils.manifest_resolver import restore_depot_symlinks
                                restored_symlinks = restore_depot_symlinks(dest_manifest_path, self.download_dir)
                                if restored_symlinks:
                                    logger.info(f"Restored {len(restored_symlinks)} symlinks for depot {depot_id}")
                            except Exception as e:
                                logger.debug(f"Failed restoring symlinks for depot {depot_id}: {e}")
                        else:
                            logger.warning(f"Skipping invalid manifest sidecar seed for depot {depot_id} ({manifest_id}): {reason}")
                    else:
                        logger.warning(f"Manifest file not found at {manifest_file_path}, skipping delta manifest setup.")
                except Exception as e:
                    logger.warning(f"Failed to copy manifest for depot {depot_id}: {e}", exc_info=True)

            if skipped_depots:
                # Never finalise an install with missing depots: that would write
                # an ACF/buildid for content which was never downloaded.
                err_msg = (
                    f"Download incomplete: {len(skipped_depots)} depot(s) were skipped due to "
                    f"missing or invalid manifests: {', '.join(skipped_depots)}"
                )
                logger.error(f"[DownloadDepotsTask] {err_msg}")
                self.progress.emit(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            if not self._is_running:
                logger.info("Download task stopped before cleanup.")
                self._emit_completed()
                return

            self._copy_manifests_to_steam_depotcache()
            self._cleanup_temp_files()

            self._emit_completed()

        except FileNotFoundError:
            binary = "executable"
            if current_cmd:
                binary = current_cmd[0]

            error_msg = (
                f"ERROR: '{binary}' command not found. "
                "Ensure .NET Runtime is installed and 'dotnet' is in your PATH."
            )
            self.progress.emit(error_msg)
            logger.critical(f"'{binary}' not found.")
            self._emit_error((FileNotFoundError, f"'{binary}' not found", None))
            raise

        except (OSError, subprocess.SubprocessError) as e:
            self.progress.emit(f"An unexpected error occurred during download: {redact_proxy_text(e)}")
            logger.error(f"Download subprocess failed: {e}", exc_info=True)
            self.process = None
            self._emit_error((type(e), str(e), None))
            raise
        except Exception as e:
            self.progress.emit(f"An unexpected error occurred during download: {redact_proxy_text(e)}")
            logger.error(f"Download task failed: {e}", exc_info=True)
            self.process = None
            self._emit_error((type(e), str(e), None))
            raise
        finally:
            self._cleanup_stealth_proxy()
            # Plaintext depot keys and manifests live in the temp dir; remove
            # them on every exit path, not only on success.
            self._cleanup_temp_files()
            # Safety net: no return path may leave the job queue waiting for a
            # terminal signal that never comes.
            if not self._terminal_signal_emitted:
                if self._is_running:
                    logger.error(
                        "[DownloadDepotsTask] Task ended without reporting a result; emitting error."
                    )
                    self._emit_error(
                        (RuntimeError, "Download task ended without reporting a result", None)
                    )
                else:
                    self._emit_completed()

    def _execute_depot_cmd(
        self, cmd: List[str], creation_flags: int, depot_id: str = ""
    ) -> int:
        """Executes a DepotDownloader command for a single depot attempt.

        Resets per-attempt failure flags, spawns the process, processes stdout,
        flushes log buffers, and verifies the exit code against key authorization
        errors and empty download states.
        """
        self.last_percentage = -1
        self._is_validating = False
        self._lancache_error_detected = False
        self._current_depot_key_denied = False
        self._current_depot_error_reason = ""
        self._current_depot_zero_downloaded = False
        self._current_depot_network_error = ""
        self._current_depot_downloaded_bytes = 0
        self._current_depot_uncompressed_bytes = 0
        self._current_depot_errors = 0
        self._current_depot_last_errors = []
        self._current_depot_manifest_error = False
        self._flood_count = 0
        self._flood_chunks = set()
        self._flood_last = 0.0
        self._flood_last_line = ""
        self._dl_last_pct = None
        self._dl_pct_time = None
        self._dl_err_since_pct = 0
        self._dl_last_output = time.time()
        self._dl_phase_start = 0.0
        self._dl_phase_end = 0.0

        if not self._is_running:
            return -1

        self.process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,  # never block on an interactive prompt
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,  # Binary mode
            creationflags=creation_flags,
            env=get_dotnet_env(),
        )

        self._read_process_output()

        if self.process and self.process.stdout:
            try:
                self.process.stdout.close()
            except OSError as pipe_err:
                logger.debug(f"[DownloadDepotsTask] Pipe close error: {pipe_err}")

        self._flush_chunk_summary()
        self._flush_log_buffer()

        if not self._is_running:
            if self.process and self.process.poll() is None:
                try:
                    self.process.terminate()
                except Exception as term_err:
                    logger.debug(f"[DownloadDepotsTask] Terminate error: {term_err}")
            self.process = None
            return -1

        # If the process handle disappeared (e.g. toggle_pause cleared it after a
        # psutil race) the downloader never finished — never report success.
        return_code = -1
        if self.process:
            try:
                return_code = self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning(
                    f"[DownloadDepotsTask] Process for depot {depot_id or 'unknown'} did not exit within 5s after EOF, terminating."
                )
                try:
                    self.process.terminate()
                    return_code = self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        f"[DownloadDepotsTask] Process for depot {depot_id or 'unknown'} did not exit after SIGTERM, killing."
                    )
                    try:
                        self.process.kill()
                        return_code = self.process.wait(timeout=2)
                    except Exception as kill_err:
                        logger.debug(f"[DownloadDepotsTask] Kill error: {kill_err}")
                        return_code = -1
                except Exception as wait_err:
                    logger.debug(f"[DownloadDepotsTask] Teardown wait error: {wait_err}")
                    return_code = -1
            self.process = None

        if return_code == 0 and (
            self._current_depot_key_denied
            or (self._current_depot_zero_downloaded and self.current_depot_size > 0)
        ):
            return_code = 1
            if not self._current_depot_error_reason:
                self._current_depot_error_reason = (
                    "No valid decryption key (AccessDenied) or 0 bytes downloaded"
                )
            logger.error(
                f"[DownloadDepotsTask] Depot {depot_id or 'unknown'} failed download: {self._current_depot_error_reason}"
            )

        return return_code

    def _read_process_output(self):
        """Reads process output in chunks, splitting on \\r and \\n for progress updates."""
        if not self.process or not self.process.stdout:
            return

        buffer = bytearray()
        while self._is_running:
            if self.process is None:
                break

            # Read in chunks to avoid one syscall per byte
            try:
                chunk = self.process.stdout.read1(4096)
            except (OSError, AttributeError):
                try:
                    chunk = self.process.stdout.read(4096)
                except OSError:
                    break

            if not chunk:
                if self.process and self.process.poll() is not None:
                    break
                time.sleep(0.01)
                continue

            now = time.time()
            if self._dl_last_output and (now - self._dl_last_output > self._dl_silence_reset):
                # Downloader was paused or silent: reset stall clock so paused runs are never killed
                self._dl_pct_time = now
                self._dl_err_since_pct = 0
            self._dl_last_output = now

            buffer.extend(chunk)
            parts = re.split(rb"[\r\n]", bytes(buffer))
            buffer = bytearray(parts.pop())
            for part in parts:
                if part:
                    try:
                        line = part.decode("utf-8", errors="replace")
                        self._handle_downloader_output(line)
                    except UnicodeDecodeError as dec_err:
                        logger.debug(f"[DownloadDepotsTask] Output decode skipped: {dec_err}")

        # Process remaining buffer
        if buffer:
            try:
                line = buffer.decode("utf-8", errors="replace")
                self._handle_downloader_output(line)
            except UnicodeDecodeError:
                pass

    def _copy_manifests_to_steam_depotcache(self):
        """Copy downloaded manifests to Steam's central depotcache for native ACF creation via SLSsteam.

        Must be called BEFORE _cleanup_temp_files() because cleanup deletes
        /tmp/mistwalker_manifests/.  Without these manifests in Steam's depotcache,
        the install|appid|index API command cannot verify local files and Steam
        falls back to 'needs download' state (blue Install button).
        """
        try:
            from utils.game_modes import is_standalone_game
            if getattr(self, "game_data", None) and (
                self.game_data.get("is_standalone")
                or is_standalone_game(
                    {**self.game_data, "install_path": getattr(self, "dest_path", "")}
                )
            ):
                return
            from utils.slssteam_integration import _experimental_mode_enabled
            if not _experimental_mode_enabled():
                return
        except Exception:
            return

        from core.steam_helpers import find_steam_install
        _gd = getattr(self, "game_data", None)
        temp_manifest_dir = (
            getattr(self, "_prep_manifest_dir", None)
            or ((_gd.get("_manifest_dir") if isinstance(_gd, dict) else None))
            or os.path.join(tempfile.gettempdir(), "mistwalker_manifests")
        )
        if not os.path.exists(temp_manifest_dir):
            return

        steam_path = find_steam_install()
        if not steam_path:
            return

        central_depotcache_dir = os.path.join(steam_path, "depotcache")
        try:
            os.makedirs(central_depotcache_dir, exist_ok=True)
        except Exception as e:
            logger.error(f"Failed to create central depotcache directory: {e}")
            return

        try:
            from utils.manifest_resolver import copy_validated_manifest
            for fname in sorted(os.listdir(temp_manifest_dir)):
                if fname.endswith(".manifest"):
                    src = os.path.join(temp_manifest_dir, fname)
                    dst = os.path.join(central_depotcache_dir, fname)
                    stem = fname[:-len(".manifest")]
                    parts = stem.split("_")
                    exp_depot = parts[0] if len(parts) == 2 and parts[0].isdigit() else None
                    exp_gid = parts[1] if len(parts) == 2 and parts[1].isdigit() else None
                    ok, reason, _ = copy_validated_manifest(
                        src,
                        dst,
                        expected_depot_id=exp_depot,
                        expected_manifest_id=exp_gid,
                        allow_zip=True,
                        sanitize=True,
                    )
                    if ok:
                        logger.info(f"Copied manifest {fname} to Steam's central depotcache")
                    else:
                        logger.warning(f"Skipped invalid manifest {fname} for central depotcache: {reason}")
        except Exception as e:
            logger.error(f"Failed to copy manifests to central depotcache: {e}")

    def _cleanup_temp_files(self):
        """Cleans up temporary files created during the download process."""
        if getattr(self, "_temp_files_cleaned", False):
            return
        self._temp_files_cleaned = True
        self.progress.emit("--- Cleaning up temporary files ---")
        temp_dir = tempfile.gettempdir()
        items_to_clean = {}
        _owned_manifest_dir = getattr(self, "_prep_manifest_dir", None)
        if _owned_manifest_dir:
            items_to_clean["mistwalker_manifests"] = _owned_manifest_dir
            self._prep_manifest_dir = None
        # Per-run handoff dir from ProcessZipTask extraction: owned by this
        # job once it ran, so clean it too when distinct. The fixed legacy
        # shared dir is never deleted here.
        _handoff_dir = None
        _gd = getattr(self, "game_data", None)
        if isinstance(_gd, dict):
            _handoff_dir = _gd.get("_manifest_dir")
        _fixed_manifest_dir = os.path.join(tempfile.gettempdir(), "mistwalker_manifests")
        if (
            _handoff_dir
            and _handoff_dir != _owned_manifest_dir
            and os.path.normpath(_handoff_dir) != os.path.normpath(_fixed_manifest_dir)
        ):
            items_to_clean["mistwalker_manifests_handoff"] = _handoff_dir

        for keys_path in getattr(self, "_temp_keys_files", []):
            try:
                if keys_path and os.path.exists(keys_path):
                    os.remove(keys_path)
            except OSError as e:
                self.progress.emit(f"Error removing temp keys file '{keys_path}': {e}")
        self._temp_keys_files = []

        for name, path in items_to_clean.items():
            if os.path.exists(path):
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                        self.progress.emit(f"Removed temp directory '{name}'.")
                    else:
                        os.remove(path)
                        self.progress.emit(f"Removed temp file '{name}'.")
                except OSError as e:
                    self.progress.emit(f"Error removing temp item '{name}': {e}")

        for fl_path in getattr(self, "temp_file_lists", []):
            if fl_path and os.path.exists(fl_path):
                try:
                    os.remove(fl_path)
                    self.progress.emit(f"Removed temporary selective filelist '{os.path.basename(fl_path)}'.")
                except OSError as e:
                    self.progress.emit(f"Error removing selective filelist temp file '{os.path.basename(fl_path)}': {e}")
        self.temp_file_lists = []

        if self.temp_file_list:
            if os.path.exists(self.temp_file_list):
                try:
                    os.remove(self.temp_file_list)
                    self.progress.emit("Removed temporary selective filelist.")
                except OSError as e:
                    self.progress.emit(f"Error removing selective filelist temp file: {e}")
            self.temp_file_list = None

    def _flush_chunk_summary(self):
        """Append any pending throttled chunk-retry summary to the log buffer."""
        if getattr(self, "_flood_count", 0) > 0:
            now = time.time()
            span = (now - self._flood_last) if self._flood_last else 0.0
            if self._flood_count > 1:
                summary = (
                    f"[chunk retry] {self._flood_count} chunk errors"
                    + (f" in the last {span:.0f}s" if span >= 1.0 else "")
                    + f" ({len(self._flood_chunks)} distinct chunks). Last: {self._flood_last_line}"
                )
            else:
                summary = self._flood_last_line
            if summary:
                self._log_buffer.append(summary)
            self._flood_count = 0
            self._flood_chunks = set()
            self._flood_last = now
            self._flood_last_line = ""

    def _flush_log_buffer(self):
        """Emits any buffered log lines."""
        if self._log_buffer:
            # Join buffered lines and emit as a single signal
            # This reduces the number of signals sent to the main thread
            combined_log = "\n".join(self._log_buffer)
            # Worker-controlled text crosses the status boundary redacted.
            self.progress.emit(redact_proxy_text(combined_log))
            self._log_buffer.clear()
            self._last_log_time = time.time()

    def _handle_downloader_output(self, line: str):
        """Parses output lines from the downloader to update progress."""
        if not self._is_running:
            return

        line = line.strip()
        if not line:
            return

        # Tag depot lines with stealth proxy details without adding extra lines
        if line.startswith("Downloading depot ") and getattr(self, "_proxy_info_tag", None):
            line = f"{line} {self._proxy_info_tag}"

        # Add to buffer
        self._log_buffer.append(line)

        # Check for LanCache CDN error lines
        if "Got CDN auth token=" in line and "result: Fail" in line:
            self._lancache_error_detected = True

        # Check for depot key denial / authorization errors
        lower_line = line.lower()
        if "no valid depot key" in lower_line or ("depot key" in lower_line and "accessdenied" in lower_line) or "result: accessdenied" in lower_line:
            self._current_depot_key_denied = True
            self._current_depot_error_reason = line
        else:
            from utils.kuroko import is_network_or_proxy_error
            if is_network_or_proxy_error(line):
                self._current_depot_network_error = line
        # Count chunk-level trouble for flood throttling / error reporting.
        is_chunk_retry = (
            "failed to download chunk" in lower_line
            or "encountered error downloading chunk" in lower_line
            or "encountered unexpected error downloading chunk" in lower_line
            or "connection timeout downloading chunk" in lower_line
            or "failed to retrieve any download servers" in lower_line
            or "failed to find any server with chunk" in lower_line
        )
        if is_chunk_retry:
            self._current_depot_errors += 1
            if "chunk" in lower_line:
                if self._log_buffer and self._log_buffer[-1] == line:
                    self._log_buffer.pop()
                now = time.time()
                self._flood_count += 1
                self._flood_last_line = line
                if len(self._flood_chunks) < 1000:
                    m_chunk = re.search(r"chunk ([0-9a-f]{8,})", lower_line)
                    if m_chunk:
                        self._flood_chunks.add(m_chunk.group(1))
                if self._flood_last == 0.0:
                    self._flood_last = now
                if now - self._flood_last >= 5.0:
                    self._flush_chunk_summary()
                    self._flush_log_buffer()

                # Stall watchdog: endless chunk retries with no % progress -> restart to refresh connections
                self._dl_err_since_pct += 1
                if self._dl_pct_time is None:
                    self._dl_pct_time = now
                elif (
                    now - self._dl_pct_time > self._dl_stall_secs
                    and self._dl_err_since_pct >= self._dl_stall_errors
                    and self.process is not None
                    and self.process.poll() is None
                ):
                    self._flush_chunk_summary()
                    self._log_buffer.append(
                        f"No download progress for {(now - self._dl_pct_time) / 60:.0f} min while chunks keep failing "
                        f"({self._dl_err_since_pct} errors). Restarting DepotDownloader to resume with fresh connections..."
                    )
                    self._flush_log_buffer()
                    self._dl_pct_time = now
                    self._dl_err_since_pct = 0
                    try:
                        self.process.terminate()
                    except Exception as term_err:
                        logger.debug(f"[DownloadDepotsTask] Stall watchdog terminate failed: {term_err}")
                return

        if (
            "error" in lower_line
            or "exception" in lower_line
            or "failed" in lower_line
            or "lost connection" in lower_line
            or "accessdenied" in lower_line
            or "timed out" in lower_line
            or "unable to" in lower_line
        ):
            if not self._current_depot_last_errors or self._current_depot_last_errors[-1] != line:
                self._current_depot_last_errors.append(line)
                if len(self._current_depot_last_errors) > 5:
                    self._current_depot_last_errors.pop(0)

        if (
            ("manifest" in lower_line and any(tok in lower_line for tok in (
                "corrupt", "invalid", "magic", "protobuf", "decompress",
                "failed to load", "could not find", "parse", "unexpected", "checksum"
            )))
            or "endofstreamexception" in lower_line
            or "invaliddataexception" in lower_line
        ):
            self._current_depot_manifest_error = True
        if line.strip().startswith("Downloading depot ") and not getattr(self, "_dl_phase_start", 0.0):
            self._dl_phase_start = time.time()  # planning/validation is over
        if "total downloaded:" in lower_line:
            self._dl_phase_end = time.time()
            if "from 0 depots" in lower_line and "0 bytes" in lower_line:
                self._current_depot_zero_downloaded = True
            m_wire = re.search(r"total downloaded:\s*(\d+)\s*bytes", lower_line)
            if m_wire:
                self._current_depot_downloaded_bytes = int(m_wire.group(1))
            m_uncomp = re.search(r"\(\s*(\d+)\s*bytes uncompressed\)", lower_line)
            if m_uncomp:
                self._current_depot_uncompressed_bytes = int(m_uncomp.group(1))

        # Check validation phase vs real chunk download
        is_validation_line = line.startswith("Validating ") or line.startswith("Checking ")
        if is_validation_line:
            self._is_validating = True
            current_time = time.time()
            if current_time - self._last_speed_calc_time >= 1.0:
                self._last_speed_calc_time = current_time
                self._smooth_speed_bps = 0.0
                self.speed_update.emit(
                    f"Validating local files... | ETA: Calculating...{self._requested_region_suffix()}"
                )

        # Check for percentage update
        match = self.percentage_regex.search(line)
        if match:
            self._is_validating = False
            try:
                percentage = float(match.group(1))
                current_time = time.time()
                if percentage != self._dl_last_pct:
                    self._dl_last_pct = percentage
                    self._dl_pct_time = current_time
                    self._dl_err_since_pct = 0

                if self.total_download_size_for_this_job > 0:
                    progress_of_current_depot = (
                        percentage / 100.0
                    ) * self.current_depot_size

                    total_progress_bytes = (
                        self.completed_so_far_for_this_job + progress_of_current_depot
                    )

                    total_percentage = int(
                        (total_progress_bytes / self.total_download_size_for_this_job)
                        * 100
                    )

                    total_percentage = max(0, min(100, total_percentage))

                    if total_percentage != self.last_percentage:
                        self.progress_percentage.emit(total_percentage)
                        self.last_percentage = total_percentage
                        self._current_depot_network_error = ""

                    # Real network chunk downloading phase
                    if self._last_speed_calc_time == 0.0:
                        self._last_speed_calc_time = current_time
                        self._last_downloaded_bytes = total_progress_bytes
                        self.speed_update.emit(
                            f"Speed: 0.00 B/s | ETA: Calculating...{self._requested_region_suffix()}"
                        )
                    elif current_time - self._last_speed_calc_time >= 1.0:
                        elapsed = current_time - self._last_speed_calc_time
                        bytes_diff = total_progress_bytes - self._last_downloaded_bytes
                        self._last_downloaded_bytes = total_progress_bytes
                        self._last_speed_calc_time = current_time

                        # Guard against negative diffs (e.g. depot switch or validation transition)
                        if bytes_diff < 0:
                            bytes_diff = 0.0

                        inst_speed_bps = bytes_diff / elapsed

                        # Exponential moving average for smooth speed display (alpha = 0.35)
                        if self._smooth_speed_bps == 0.0:
                            self._smooth_speed_bps = inst_speed_bps
                        else:
                            self._smooth_speed_bps = 0.35 * inst_speed_bps + 0.65 * self._smooth_speed_bps

                        speed_bps = self._smooth_speed_bps
                        remaining_bytes = max(0.0, float(self.total_download_size_for_this_job - total_progress_bytes))

                        # Format Speed
                        if speed_bps < 1024:
                            speed_str = f"{speed_bps:.2f} B/s"
                        elif speed_bps < 1024**2:
                            speed_str = f"{(speed_bps / 1024):.2f} KB/s"
                        else:
                            speed_str = f"{(speed_bps / (1024**2)):.2f} MB/s"

                        # Format ETA (always included, never hidden)
                        if speed_bps > 1024:  # At least 1 KB/s to give meaningful ETA
                            eta_seconds = int(remaining_bytes / speed_bps)
                            if eta_seconds < 60:
                                eta_str = f"{eta_seconds}s remaining"
                            elif eta_seconds < 3600:
                                eta_str = f"{eta_seconds // 60}m {eta_seconds % 60}s remaining"
                            else:
                                eta_str = f"{eta_seconds // 3600}h {(eta_seconds % 3600) // 60}m remaining"
                        else:
                            eta_str = "Calculating..."

                        speed_display = f"Speed: {speed_str} | ETA: {eta_str}{self._requested_region_suffix()}"
                        self.speed_update.emit(speed_display)
                        logger.debug(f"Download Progress: {total_percentage}% | {speed_display} | Completed: {total_progress_bytes:.0f} bytes")
                else:
                    # Fallback when total download size is unannounced
                    int_percentage = int(percentage)
                    if int_percentage != self.last_percentage:
                        self.progress_percentage.emit(int_percentage)
                        self.last_percentage = int_percentage
                        self._current_depot_network_error = ""

                    if self._last_speed_calc_time == 0.0:
                        self._last_speed_calc_time = current_time
                        self._last_downloaded_bytes = percentage
                        self.speed_update.emit(
                            f"Downloading game files... | ETA: Calculating...{self._requested_region_suffix()}"
                        )
                    elif current_time - self._last_speed_calc_time >= 1.0:
                        elapsed = current_time - self._last_speed_calc_time
                        pct_diff = percentage - self._last_downloaded_bytes
                        self._last_downloaded_bytes = percentage
                        self._last_speed_calc_time = current_time

                        if pct_diff > 0:
                            pct_per_sec = pct_diff / elapsed
                            remaining_pct = max(0.0, 100.0 - percentage)
                            eta_seconds = int(remaining_pct / pct_per_sec) if pct_per_sec > 0 else 0
                            if eta_seconds < 60:
                                eta_str = f"{eta_seconds}s remaining"
                            elif eta_seconds < 3600:
                                eta_str = f"{eta_seconds // 60}m {eta_seconds % 60}s remaining"
                            else:
                                eta_str = f"{eta_seconds // 3600}h {(eta_seconds % 3600) // 60}m remaining"
                        else:
                            eta_str = "Calculating..."

                        self.speed_update.emit(
                            f"Downloading... ({percentage:.1f}%) | ETA: {eta_str}{self._requested_region_suffix()}"
                        )
            except ValueError:
                pass

        # Check if we should flush the buffer
        is_important = "error" in line.lower() or "warning" in line.lower()
        current_time = time.time()

        # Flush if important message or time interval passed (80ms)
        if is_important or (current_time - self._last_log_time > 0.08):
            self._flush_log_buffer()

    def _prepare_downloads(
        self,
        game_data: Dict[str, Any],
        selected_depots: List[str],
        dest_path: str,
        proxy_url: Optional[str] = None,
        require_dotnet: bool = True,
        for_omega: Optional[bool] = None,
        require_proxy: bool = False,
    ) -> PreparedDownload:
        """
        Resolves keys/manifests/sizes into structured prepared records.

        Returns a :class:`PreparedDownload` capturing every per-depot
        input (manifest GID/file, keys file, size, validate/branch/route
        flags, filelist, requested cell, launch policy) plus the skipped
        depots, in selection order. The legacy DDM argv is rendered from
        these records only at the DDM edge (``PreparedDownload.commands``,
        reached by unpacking the return value); the Omega backend
        consumes the records directly and never reverse-parses argv.

        ``for_omega`` selects the launch policy captured in the records:
        DDM records carry the fixed ``max_downloads`` setting, while Omega
        records carry NO ``-max-downloads`` at all (the Omega builder adds
        the worker's internal ``-auto-downloads`` defaults and must never
        read or reverse-parse a legacy settings value). ``None`` infers the
        policy from ``require_dotnet`` (the historical Omega-prep signal).

        ``require_proxy`` (Omega only; DDM callers leave the default) makes
        prep's own network fallbacks request-scoped to ``proxy_url``: they
        are passed the explicit provider kwargs, and anything that cannot
        route per-client fails closed to local-cache-only inputs instead
        of being invoked direct.
        """
        if game_data.get("_resume_filelist_missing"):
            raise RuntimeError(
                "Selective resume aborted: persisted filelist is missing or invalid; "
                "refusing to download unfiltered."
            )
        if for_omega is None:
            for_omega = not require_dotnet
        _require_proxy = bool(require_proxy and for_omega)
        # Stash for cleanup/copy helpers (run() sets it too; direct prep
        # callers rely on this so job cleanup removes the handoff dir).
        self.game_data = game_data
        from utils.game_modes import resolve_install_layout

        is_standalone, download_dir = resolve_install_layout(dest_path, game_data)
        appid_str = str(game_data.get("appid", ""))
        verify_targets = game_data.get("_verify_target_gids") or {}
        selective = bool(game_data.get("selected_files_list") or game_data.get("selected_files_by_depot"))
        if verify_targets and (selective or game_data.get("_verify_installed")):
            # Targets describe the whole audited selection; only selected_files_by_depot
            # narrows execution. A changed sibling set invalidates ownership and finalization.
            from core.verify_flow import read_installed_gids

            installed = read_installed_gids(appid_str, download_dir)
            if game_data.get("_update_and_verify") or installed != {
                str(d): str(gid) for d, gid in verify_targets.items()
            }:
                raise RuntimeError("Repair cannot change builds. Run Verify again or choose Update & Verify.")
        temp_dir = tempfile.gettempdir()
        # Per-attempt exclusive keys file (mkstemp: O_EXCL, 0600): a fixed
        # shared name let concurrent/leftover processes truncate each
        # other's keys between write and worker spawn.
        fd, keys_path = tempfile.mkstemp(prefix="mistwalker_keys_", suffix=".vdf")
        if not hasattr(self, "_temp_keys_files") or self._temp_keys_files is None:
            self._temp_keys_files = []
        self._temp_keys_files.append(keys_path)
        # Private per-attempt manifest workspace: the legacy shared
        # mistwalker_manifests dir remains a read-only input fallback
        # (candidates below) but is never written to or deleted here.
        manifest_dir = tempfile.mkdtemp(prefix="mistwalker_manifests_")
        self._prep_manifest_dir = manifest_dir

        self.progress.emit(f"Generating depot keys file at {keys_path}")
        cached_dkm_keys = None

        with open(fd, "w", encoding="utf-8") as f:
            for depot_id in selected_depots:
                depots_map = game_data.get("depots", {})
                depot_info = depots_map.get(str(depot_id))
                if depot_info is None and str(depot_id).isdigit():
                    depot_info = depots_map.get(int(depot_id))
                if not isinstance(depot_info, dict):
                    depot_info = {}

                key = depot_info.get("key")

                # Fallback 1: query DepotKeyManager directly if key is missing from in-memory game_data
                if not key and appid_str:
                    try:
                        if cached_dkm_keys is None:
                            from managers.depot_key_manager import DepotKeyManager
                            cached_dkm_keys = DepotKeyManager().get_depot_keys(appid_str) or {}
                        key = cached_dkm_keys.get(str(depot_id))
                        if key:
                            logger.info(
                                f"[DownloadDepotsTask] Recovered missing key for depot {depot_id} "
                                f"from DepotKeyManager"
                            )
                    except Exception as e:
                        logger.warning(
                            f"[DownloadDepotsTask] Failed to query DepotKeyManager for depot {depot_id}: {e}"
                        )

                # Fallback 2: If key is still missing, attempt live Hubcap API bundle download to extract fresh keys
                if not key and appid_str:
                    try:
                        self.progress.emit(f"Fetching fresh decryption key for depot {depot_id} via Hubcap...")
                        from core import morrenus_api
                        _dl_kw = proxy_provider_kwargs(
                            morrenus_api.download_manifest, proxy_url, _require_proxy
                        )
                        if _dl_kw is None:
                            raise RuntimeError(
                                "proxied Hubcap key fetch unavailable (provider cannot route per-client); failing closed to local keys"
                            )
                        zip_res, z_err = morrenus_api.download_manifest(
                            appid_str, force_update=True, **_dl_kw
                        )
                        if zip_res and os.path.exists(zip_res):
                            import zipfile
                            recovered_keys = {}
                            with zipfile.ZipFile(zip_res, "r") as zf:
                                for name in zf.namelist():
                                    if name.endswith(".lua"):
                                        lua_txt = zf.read(name).decode("utf-8", errors="ignore")
                                        for m in iter_live_matches(lua_txt, r'addappid\((\d+),\s*\d+,\s*["\']([a-fA-F0-9]{64})["\']\)'):
                                            if m.group(1) != str(appid_str):
                                                recovered_keys[m.group(1)] = m.group(2)
                            if recovered_keys:
                                from managers.depot_key_manager import DepotKeyManager
                                DepotKeyManager().save_depot_keys(appid_str, recovered_keys)
                                cached_dkm_keys = DepotKeyManager().get_depot_keys(appid_str) or {}
                                key = recovered_keys.get(str(depot_id))
                                if key:
                                    logger.info(f"[DownloadDepotsTask] Recovered fresh key for depot {depot_id} via live Hubcap bundle")
                                    self.progress.emit(f"Successfully recovered decryption key for depot {depot_id}")
                    except Exception as fetch_err:
                        logger.warning(f"[DownloadDepotsTask] Failed live key fetch for depot {depot_id}: {redact_proxy_text(fetch_err)}")

                if key:
                    f.write(f"{depot_id};{key}\n")
                else:
                    logger.warning(
                        f"[DownloadDepotsTask] No decryption key available for depot {depot_id}"
                    )
                    self.progress.emit(
                        f"Warning: No decryption key found for depot {depot_id}. Download may fail or be skipped."
                    )

        if is_standalone:
            game_data["is_standalone"] = True
        self.download_dir = download_dir
        os.makedirs(download_dir, exist_ok=True)
        self.progress.emit(f"Download destination set to: {download_dir}")

        # Use dotnet to run the .NET 9 DLL (multiplatform, like Steamless)
        # Get the full path to dotnet, checking both PATH and default install location.
        # When require_dotnet is False (the Omega/Rust path, which never
        # executes these commands), do not probe for a .NET runtime at
        # all: the literal name only shapes the returned command lists.
        if require_dotnet:
            dotnet_path = get_dotnet_path()
            if not dotnet_path:
                raise RuntimeError(
                    "dotnet command not found. Please install .NET 9 runtime manually."
                )
        else:
            dotnet_path = "dotnet"
        dotnet_cmd = dotnet_path
        dll_path = resource_path(os.path.join("deps", "DepotDownloader.dll"))

        # Launch-policy split (shared helper in core.download_engine):
        # DDM keeps the fixed max_downloads setting exactly; the legacy
        # autotuner is gone. Omega prep must not read max_downloads or any
        # autotuner state at all — its commands simply omit the flag and
        # OmegaDownloadTask stages the worker's internal defaults instead.
        settings = get_settings()
        max_downloads = None if for_omega else get_fixed_max_downloads(settings)
        self._requested_cell_id = 0

        prepared_depots: List[PreparedDepot] = []
        skipped_depots = []

        # Per-depot selective repair (audit-stamped): when the mapping has
        # any affected depot, depots absent/empty in it are intact siblings
        # and are skipped entirely (not prepared, not failed).
        selected_by_depot = game_data.get("selected_files_by_depot")
        by_depot_active = isinstance(selected_by_depot, Mapping) and any(
            isinstance(v, (list, tuple)) and len(v) > 0
            for v in selected_by_depot.values()
        )

        for depot_id in selected_depots:
            depot_id_str = str(depot_id)
            # 1. Primary: check explicit manifest_overrides
            manifest_id = (game_data.get("manifest_overrides") or {}).get(depot_id_str)
            if not manifest_id and depot_id_str.isdigit():
                manifest_id = (game_data.get("manifest_overrides") or {}).get(int(depot_id_str))

            if verify_targets:
                expected = verify_targets.get(depot_id_str)
                if not expected or (manifest_id and str(manifest_id) != str(expected)):
                    raise RuntimeError(f"Verify target changed for depot {depot_id_str}; refusing a different build.")
                manifest_id = str(expected)
            # 2. Check game_data manifests
            if not manifest_id:
                manifest_id = game_data.get("manifests", {}).get(depot_id_str)
            if not manifest_id and depot_id_str.isdigit():
                manifest_id = game_data.get("manifests", {}).get(int(depot_id_str))

            # Fallback 2: check if any {depot_id}_*.manifest exists on disk (manifest_dir, base manifests, depotcache)
            if not manifest_id:
                from utils.manifest_resolver import validate_manifest_identity
                for search_dir in [
                    manifest_dir,
                    os.path.join(get_base_path(), "manifests"),
                    os.path.join(dest_path, "depotcache"),
                ]:
                    if os.path.exists(search_dir):
                        try:
                            for fn in sorted(os.listdir(search_dir)):
                                if fn.startswith(f"{depot_id_str}_") and fn.endswith(".manifest"):
                                    parts = fn[:-len(".manifest")].split("_")
                                    if len(parts) == 2 and parts[1].isdigit():
                                        cand_path = os.path.join(search_dir, fn)
                                        id_res = validate_manifest_identity(
                                            cand_path,
                                            expected_depot_id=depot_id_str,
                                            allow_zip=True,
                                        )
                                        if not id_res.valid:
                                            logger.warning(
                                                f"[DownloadDepotsTask] Skipping invalid manifest candidate {cand_path}: {id_res.reason}"
                                            )
                                            continue
                                        manifest_id = (
                                            str(id_res.manifest_id)
                                            if id_res.manifest_id is not None
                                            else parts[1]
                                        )
                                        logger.info(
                                            f"[DownloadDepotsTask] Recovered manifest ID {manifest_id} for depot {depot_id_str} from disk ({fn})"
                                        )
                                        break
                        except Exception as _disc_err:
                            logger.debug(f"[DownloadDepotsTask] Error inspecting {search_dir}: {_disc_err}")
                    if manifest_id:
                        break

            # Fallback 3: Live Steam PICS query for depot manifest GID
            if not manifest_id and appid_str:
                try:
                    from core import steam_api
                    _pics_kw = proxy_provider_kwargs(
                        steam_api.get_app_depots, proxy_url, _require_proxy
                    )
                    if _pics_kw is None:
                        # Cold PICS cannot route per-client here: fail
                        # closed to the local-cache manifest resolution
                        # already attempted above; never invoke it direct.
                        raise RuntimeError(
                            "proxied PICS lookup unavailable (provider cannot route per-client); failing closed to local manifests"
                        )
                    app_depots = steam_api.get_app_depots(appid_str, **_pics_kw) or {}
                    pics_depot_info = app_depots.get(depot_id_str)
                    if not pics_depot_info and depot_id_str.isdigit():
                        pics_depot_info = app_depots.get(int(depot_id_str))
                    pics_depot_info = pics_depot_info or {}
                    from utils.depot_utils import get_depot_manifest_gid
                    manifest_id = get_depot_manifest_gid(pics_depot_info, branch=game_data.get("branch", "public"))
                    if not manifest_id and depot_id_str:
                        _mid_kw = proxy_provider_kwargs(
                            steam_api.get_manifest_id, proxy_url, _require_proxy
                        )
                        if _mid_kw is None:
                            raise RuntimeError(
                                "proxied PICS manifest lookup unavailable; failing closed to local manifests"
                            )
                        m_res = steam_api.get_manifest_id(appid_str, depot_id_str, **_mid_kw)
                        if isinstance(m_res, dict) and m_res.get("success"):
                            manifest_id = m_res.get("manifest_id")
                    if manifest_id:
                        logger.info(
                            f"[DownloadDepotsTask] Recovered manifest ID {manifest_id} for depot {depot_id_str} from Steam PICS"
                        )
                except Exception as e:
                    logger.warning(f"[DownloadDepotsTask] Failed Steam PICS lookup for depot {depot_id_str}: {redact_proxy_text(e)}")

            if manifest_id:
                game_data.setdefault("manifests", {})[depot_id_str] = str(manifest_id)
            else:
                self.progress.emit(
                    f"Warning: No manifest ID for depot {depot_id}. Skipping."
                )
                skipped_depots.append(str(depot_id))
                continue

            manifest_file_path = os.path.join(
                manifest_dir, f"{depot_id}_{manifest_id}.manifest"
            )

            # Fallback 0: resume job carried an existing manifest path on disk.
            resume_paths = game_data.get("_resume_manifest_paths") or {}
            resume_manifest = resume_paths.get(depot_id_str)
            if (
                (not os.path.exists(manifest_file_path) or os.path.getsize(manifest_file_path) == 0)
                and resume_manifest
                and os.path.isfile(resume_manifest)
                and os.path.getsize(resume_manifest) > 0
            ):
                try:
                    from utils.manifest_resolver import copy_validated_manifest
                    ok, reason, _ = copy_validated_manifest(
                        resume_manifest,
                        manifest_file_path,
                        expected_depot_id=depot_id,
                        expected_manifest_id=manifest_id,
                        allow_zip=True,
                        sanitize=True,
                    )
                    if ok:
                        self.progress.emit(
                            f"Restored manifest for resume: {depot_id}_{manifest_id}.manifest"
                        )
                    else:
                        logger.warning(
                            f"[DownloadDepotsTask] Rejected resume manifest {resume_manifest} for depot {depot_id} ({manifest_id}): {reason}"
                        )
                except Exception as e:
                    self.progress.emit(f"Warning: Failed to copy resume manifest: {e}")

            # Fallback 1: check if the manifest exists locally in depotcache,
            # the game's .DepotDownloader folder, or ACCELA's manifests cache.
            if not os.path.exists(manifest_file_path) or os.path.getsize(manifest_file_path) == 0:
                from utils.manifest_resolver import sanitize_manifest_file, validate_manifest_identity

                local_candidates = []
                _handoff_dir = game_data.get("_manifest_dir")
                if _handoff_dir:
                    # Per-run dir from ProcessZipTask extraction wins first.
                    local_candidates.append(
                        os.path.join(_handoff_dir, f"{depot_id}_{manifest_id}.manifest")
                    )
                local_candidates += [
                    os.path.join(dest_path, "depotcache", f"{depot_id}_{manifest_id}.manifest"),
                    os.path.join(download_dir, ".DepotDownloader", f"{depot_id}_{manifest_id}.manifest"),
                    os.path.join(get_base_path(), "manifests", f"{depot_id}_{manifest_id}.manifest"),
                    # Legacy shared temp workspace: read-only input only, last.
                    os.path.join(temp_dir, "mistwalker_manifests", f"{depot_id}_{manifest_id}.manifest"),
                ]
                for local_mf_cand in local_candidates:
                    if os.path.isfile(local_mf_cand) and os.path.getsize(local_mf_cand) > 0:
                        tmp_cand_path = None
                        try:
                            import shutil
                            os.makedirs(manifest_dir, exist_ok=True)
                            fd, tmp_cand_path = tempfile.mkstemp(
                                prefix=f".{depot_id}_{manifest_id}.cand-",
                                dir=manifest_dir,
                            )
                            os.close(fd)
                            shutil.copy2(local_mf_cand, tmp_cand_path)
                            try:
                                sanitize_manifest_file(tmp_cand_path)
                            except Exception as san_err:
                                logger.debug(f"[DownloadDepotsTask] Local manifest sanitize skipped ({local_mf_cand}): {san_err}")
                            cand_res = validate_manifest_identity(
                                tmp_cand_path,
                                expected_depot_id=depot_id,
                                expected_manifest_id=manifest_id,
                                allow_zip=True,
                            )
                            if not cand_res.valid:
                                logger.warning(
                                    f"[DownloadDepotsTask] Cached manifest rejected for depot {depot_id} ({manifest_id}) at {local_mf_cand}: {cand_res.reason}"
                                )
                                try:
                                    os.remove(tmp_cand_path)
                                except OSError as rm_err:
                                    logger.debug(f"[DownloadDepotsTask] Could not remove invalid cached manifest {tmp_cand_path}: {rm_err}")
                                continue
                            os.replace(tmp_cand_path, manifest_file_path)
                            tmp_cand_path = None
                            self.progress.emit(
                                f"Recovered manifest from local cache: {depot_id}_{manifest_id}.manifest"
                            )
                            break
                        except Exception as e:
                            if tmp_cand_path and os.path.exists(tmp_cand_path):
                                try:
                                    os.remove(tmp_cand_path)
                                except OSError:
                                    pass
                            self.progress.emit(f"Warning: Failed to copy local cached manifest: {e}")

            # Fallback 2: if manifest is missing or empty, generate single manifest directly via at0-m/Hubcap
            prep_gen_err = ""
            if not os.path.exists(manifest_file_path) or os.path.getsize(manifest_file_path) == 0:
                from utils.manifest_resolver import write_validated_manifest_bytes
                self.progress.emit(f"Manifest file {os.path.basename(manifest_file_path)} is missing/invalid. Requesting manifest via at0-m (Steam CDN) / Hubcap...")
                try:
                    from core import morrenus_api
                    depots_map = game_data.get("depots", {})
                    d_info = depots_map.get(str(depot_id)) or depots_map.get(int(depot_id)) or {}
                    depot_key = d_info.get("key") if isinstance(d_info, dict) else None
                    _gen_kw = proxy_provider_kwargs(
                        morrenus_api.generate_single_manifest, proxy_url, _require_proxy
                    )
                    if _gen_kw is None:
                        manifest_bytes, gen_err = None, "proxied manifest generation unavailable (provider cannot route per-client)"
                    else:
                        manifest_bytes, gen_err = morrenus_api.generate_single_manifest(
                            depot_id, manifest_id, depot_key=depot_key, **_gen_kw
                        )
                    if gen_err:
                        prep_gen_err = redact_proxy_text(gen_err)
                    if manifest_bytes:
                        ok, v_reason, _ = write_validated_manifest_bytes(
                            manifest_file_path,
                            manifest_bytes,
                            expected_depot_id=depot_id,
                            expected_manifest_id=manifest_id,
                            allow_zip=True,
                            sanitize=True,
                        )
                        if ok:
                            self.progress.emit(f"Successfully generated single manifest: {os.path.basename(manifest_file_path)}")
                        else:
                            msg = f"Generated manifest rejected for depot {depot_id} ({manifest_id}): {v_reason}"
                            logger.warning(f"[DownloadDepotsTask] {msg}")
                            prep_gen_err = f"{prep_gen_err}; {msg}" if prep_gen_err else msg
                    else:
                        logger.warning(f"Single manifest generation failed ({gen_err}). Falling back to bundle download...")
                        import zipfile
                        from utils.steam_manifest import tolerant_read_zip_member
                        app_id = appid_str
                        target_branch = game_data.get("branch") or morrenus_api.get_selected_branch(app_id)
                        _bundle_kw = proxy_provider_kwargs(
                            morrenus_api.download_manifest, proxy_url, _require_proxy
                        )
                        if _bundle_kw is None:
                            fpath, err = None, "proxied bundle download unavailable (provider cannot route per-client)"
                        else:
                            fpath, err = morrenus_api.download_manifest(app_id, target_branch, **_bundle_kw)
                        if err:
                            prep_gen_err = f"{prep_gen_err}; bundle: {redact_proxy_text(err)}" if prep_gen_err else redact_proxy_text(err)
                        if fpath and os.path.exists(fpath):
                            with zipfile.ZipFile(fpath, "r") as zip_ref:
                                for item_name in zip_ref.namelist():
                                    if item_name.endswith(".manifest"):
                                        base_mf = os.path.basename(item_name)
                                        stem_parts = base_mf[:-len(".manifest")].split("_")
                                        item_did = stem_parts[0] if len(stem_parts) == 2 and stem_parts[0].isdigit() else depot_id
                                        item_gid = stem_parts[1] if len(stem_parts) == 2 and stem_parts[1].isdigit() else None
                                        dest_item_path = os.path.join(manifest_dir, base_mf)
                                        raw_member = tolerant_read_zip_member(zip_ref, item_name, zip_path=fpath)
                                        ok, m_reason, _ = write_validated_manifest_bytes(
                                            dest_item_path,
                                            raw_member,
                                            expected_depot_id=item_did,
                                            expected_manifest_id=item_gid,
                                            allow_zip=True,
                                            sanitize=True,
                                        )
                                        if ok:
                                            self.progress.emit(f"Successfully extracted fallback manifest: {base_mf}")
                                        else:
                                            logger.warning(
                                                f"[DownloadDepotsTask] Skipping invalid bundle member {base_mf}: {m_reason}"
                                            )
                except Exception as e:
                    prep_gen_err = redact_proxy_text(e)
                    self.progress.emit(f"Warning: Failed to fetch fallback manifest from Hubcap: {redact_proxy_text(e)}")

            # Pre-download Sanity Check: Ensure valid identity-verified manifest file exists on disk
            from utils.manifest_resolver import (
                sanitize_manifest_file,
                validate_manifest_identity,
                write_validated_manifest_bytes,
            )
            try:
                if os.path.exists(manifest_file_path):
                    sanitize_manifest_file(manifest_file_path)
            except Exception as _m_san_err:
                logger.debug(f"[DownloadDepotsTask] Failed to sanitize manifest {manifest_file_path}: {_m_san_err}")

            pre_res = validate_manifest_identity(
                manifest_file_path,
                expected_depot_id=depot_id,
                expected_manifest_id=manifest_id,
                allow_zip=True,
            )
            if not pre_res.valid:
                pre_reason = pre_res.reason
                if os.path.exists(manifest_file_path):
                    try:
                        os.remove(manifest_file_path)
                    except OSError as rm_err:
                        logger.debug(f"[DownloadDepotsTask] Failed removing invalid manifest {manifest_file_path}: {rm_err}")
                # Try emergency wudrm recovery before giving up
                emergency_ok = False
                em_err = ""
                try:
                    from core import morrenus_api
                    depots_map = game_data.get("depots", {})
                    d_info = depots_map.get(str(depot_id)) or depots_map.get(int(depot_id)) or {}
                    d_key = d_info.get("key") if isinstance(d_info, dict) else None
                    if not d_key and appid_str:
                        from managers.depot_key_manager import DepotKeyManager
                        d_key = DepotKeyManager().get_depot_keys(appid_str).get(str(depot_id))
                    _em_kw = proxy_provider_kwargs(
                        morrenus_api.generate_single_manifest, proxy_url, _require_proxy
                    )
                    if _em_kw is None:
                        em_bytes, em_gen_err = None, "proxied emergency generation unavailable (provider cannot route per-client)"
                    else:
                        em_bytes, em_gen_err = morrenus_api.generate_single_manifest(
                            depot_id, manifest_id, depot_key=d_key, **_em_kw
                        )
                    if em_gen_err:
                        em_err = redact_proxy_text(em_gen_err)
                    if em_bytes:
                        ok, v_reason, _ = write_validated_manifest_bytes(
                            manifest_file_path,
                            em_bytes,
                            expected_depot_id=depot_id,
                            expected_manifest_id=manifest_id,
                            allow_zip=True,
                            sanitize=True,
                        )
                        if ok:
                            emergency_ok = True
                            self.progress.emit(f"Emergency recovered valid manifest for depot {depot_id} via wudrm/Steam CDN")
                        else:
                            em_err = f"recovered payload invalid ({v_reason})"
                except Exception as _em_err:
                    em_err = redact_proxy_text(_em_err)
                    logger.debug(f"[DownloadDepotsTask] Emergency wudrm pre-check failed: {redact_proxy_text(_em_err)}")

                if not emergency_ok:
                    reason_parts = [f"Validation: {pre_reason}"]
                    if prep_gen_err:
                        reason_parts.append(f"Fetch error: {prep_gen_err}")
                    if em_err:
                        reason_parts.append(f"Recovery error: {em_err}")
                    err_msg = (
                        f"Manifest unavailable/corrupt for depot {depot_id} (Manifest ID: {manifest_id}). "
                        + " | ".join(reason_parts)
                    )
                    logger.error(f"[DownloadDepotsTask] {err_msg}")
                    self.progress.emit(f"ERROR: {err_msg}")
                    skipped_depots.append(str(depot_id))
                    continue

            # Structured capture: every field the backends need is recorded
            # here; DDM argv is rendered from the record only at the DDM
            # edge (see PreparedDepot.to_ddm_argv). Capture order mirrors
            # the historical argv construction exactly (settings reads,
            # login-id draw, region snapshotting) so side effects match.
            #
            # DDM fixed concurrency (the Omega builder never sees this
            # value: Omega prep captures None entirely, by policy above).
            prepared_max_downloads = None if for_omega else max_downloads

            # Only validate existing files when explicitly verifying integrity or requested
            is_verify = bool(
                game_data.get("job_type") == "verify" or game_data.get("validate", False)
            )

            # Check selected branch (falls back to the installed ACF betakey, then public)
            from core.morrenus_api import get_selected_branch
            target_branch = game_data.get("branch") or get_selected_branch(appid_str)
            prepared_branch = (
                str(target_branch) if target_branch and target_branch != "public" else None
            )

            # 1. LanCache support (only if stealth proxy is not active)
            use_lancache = bool(settings.value("use_lancache", True, type=bool)) and not proxy_url

            # 2. Stealth proxy support is captured on the record below
            # (in-memory only; rendered as -proxy <url> for DDM only).

            # 3. Adaptive CDN latency probe support (only if stealth proxy is not active)
            probe_cdn = bool(settings.value("probe_cdn", True, type=bool)) and not proxy_url

            # 4. LoginID session isolation (randomized 32-bit integer)
            login_id = random.randint(1, 2147483647)

            # 4b. Steam download region (cell_id; 0 = auto geolocation).
            # Recorded as THIS request's requested region for speed labels;
            # a later settings change must not relabel a running job.
            from utils.settings import get_download_cell_id
            cell_id = get_download_cell_id(settings)
            self._requested_cell_id = int(cell_id or 0)

            # 5. Selective files list support (-filelist)
            if by_depot_active:
                depot_entries = selected_by_depot.get(str(depot_id), [])
                if not isinstance(depot_entries, (list, tuple)) or len(depot_entries) == 0:
                    # Intact sibling (or not an audit target): nothing to
                    # repair in this depot. Absent from the mapping means
                    # no affected files (the audit stamps every target).
                    logger.info(f"[DownloadDepotsTask] Skipping depot {depot_id}: no affected files to repair")
                    continue
                selected_files = list(depot_entries)
            else:
                selected_files = game_data.get("selected_files_list")
            filelist_path = None
            if selected_files is not None:
                # Per-attempt exclusive filelist; a write or parse failure is FATAL
                # for this depot — silently continuing would download the
                # whole depot instead of the user's selective filter.
                from utils.manifest_resolver import normalize_filelist_line

                raw_entries = list(selected_files)
                normalized_entries: List[str] = []
                try:
                    for raw_entry in raw_entries:
                        norm_line = normalize_filelist_line(str(raw_entry))
                        if norm_line is not None:
                            normalized_entries.append(norm_line)
                    if raw_entries and not normalized_entries:
                        raise ValueError("selective filelist contains no valid entries")
                except ValueError as e:
                    raise RuntimeError(
                        f"Invalid selective filelist for depot {depot_id}: {e}; "
                        "refusing to download unfiltered"
                    ) from e

                fl_path = None
                try:
                    fd, fl_path = tempfile.mkstemp(
                        prefix=f"selective_filelist_{depot_id}_", suffix=".txt"
                    )
                    with os.fdopen(fd, "w", encoding="utf-8") as fl:
                        for line in normalized_entries:
                            fl.write(line + "\n")
                    self.temp_file_list = fl_path
                    if not hasattr(self, "temp_file_lists") or self.temp_file_lists is None:
                        self.temp_file_lists = []
                    self.temp_file_lists.append(fl_path)
                    filelist_path = fl_path
                    self.progress.emit(f"Using selective filelist: {len(normalized_entries)} file(s) checked")
                except OSError as e:
                    if fl_path:
                        try:
                            os.unlink(fl_path)
                        except OSError as rm_err:
                            logger.debug(f"[DownloadDepotsTask] Failed filelist cleanup skipped: {rm_err}")
                    raise RuntimeError(
                        f"Failed to write selective filelist for depot {depot_id}: {e}; "
                        "refusing to download unfiltered"
                    ) from e

            # Size is resolved here (not earlier) so it stays 1:1 with the
            # prepared records: a depot skipped above must not leave a size
            # behind, or every later depot would report the wrong size and
            # inflate the job total.
            depot_size = 0
            try:
                d_info = (game_data.get("depots") or {}).get(depot_id) or (game_data.get("depots") or {}).get(depot_id_str) or {}
                size_str = d_info.get("size")
                if size_str:
                    depot_size = int(size_str)
                else:
                    self.progress.emit(
                        f"Warning: No size data for depot {depot_id}. "
                        "Total progress may be inaccurate."
                    )
            except (ValueError, TypeError):
                depot_size = 0
                self.progress.emit(
                    f"Warning: Invalid size data for depot {depot_id}. "
                    "Total progress may be inaccurate."
                )

            prepared_depots.append(
                PreparedDepot(
                    depot_id=str(depot_id),
                    manifest_id=str(manifest_id),
                    manifest_file_path=manifest_file_path,
                    depot_keys_path=keys_path,
                    download_dir=download_dir,
                    size=depot_size,
                    validate=is_verify,
                    branch=prepared_branch,
                    use_lancache=use_lancache,
                    probe_cdn=probe_cdn,
                    login_id=login_id,
                    cell_id=int(cell_id or 0),
                    filelist_path=filelist_path,
                    max_downloads=prepared_max_downloads,
                    proxy_url=str(proxy_url) if proxy_url else None,
                )
            )

        return PreparedDownload(
            depots=tuple(prepared_depots),
            skipped_depots=tuple(skipped_depots),
            app_id=appid_str,
            download_dir=download_dir,
            dotnet_cmd=dotnet_cmd,
            dll_path=dll_path,
        )

    def _setup_stealth_proxy(
        self, settings, failover_from: Optional[str] = None
    ) -> Optional[str]:
        """
        Configure userspace stealth proxy (Kuroko / custom SOCKS5) if enabled in settings.
        Returns the proxy URL to pass to DepotDownloader (-proxy <url>), or None if disabled.
        Fails closed (raises RuntimeError) if proxy is enabled but fails to initialize.
        """
        from utils.kuroko import resolve_stealth_proxy_url
        from utils.kuroko.categories import cdn_requires_route

        self._proxy_info_tag = None
        if not cdn_requires_route(settings=settings):
            # Master OFF, or the CDN mask is OFF while Stealth is on:
            # CDN fetches/downloads run direct (legacy), no tunnel lease.
            return None
        # Join an in-flight startup warm-up with a bounded wait instead of
        # racing it: resolve below would otherwise stop/restart the tunnel
        # the warm-up is still converging.
        try:
            if settings.value("enable_stealth_proxy", False, type=bool):
                from utils.kuroko import ensure_stealth_started

                ensure_stealth_started(timeout=10.0)
        except Exception as e:
            logger.debug(f"[DownloadDepotsTask] Stealth warm-up join skipped: {e}")
        proxy_url, manager = resolve_stealth_proxy_url(settings, failover_from=failover_from)
        if manager is not None:
            self._kuroko_manager = manager
            endpoint_id = getattr(manager, "endpoint_id", None)
            if endpoint_id:
                if endpoint_id == "warp":
                    mode_display = "WARP"
                elif endpoint_id.startswith("wg:"):
                    prof_name = Path(endpoint_id[3:]).stem
                    mode_display = f"WireGuard ({prof_name})"
                elif endpoint_id.startswith("custom"):
                    mode_display = "Custom"
                else:
                    mode_display = endpoint_id.capitalize()
            else:
                mode = settings.value("stealth_proxy_mode", "warp", type=str).strip().lower()
                mode_display = "WARP" if mode == "warp" else ("WireGuard" if mode == "wireguard" else mode.capitalize())
            endpoint = redact_proxy_url(manager.proxy_url)
            self._proxy_info_tag = f"[via Stealth: {mode_display} ({endpoint})]"
            self.progress.emit(f"Stealth proxy active: {mode_display} ({endpoint})")
            logger.info(f"[DownloadDepotsTask] Stealth proxy active: mode={mode_display}, endpoint={endpoint}")
        elif proxy_url:
            endpoint = redact_proxy_url(proxy_url)
            self._proxy_info_tag = f"[via Stealth: Proxy ({endpoint})]"
            self.progress.emit(f"Routing download through custom proxy: {endpoint}")
            logger.info(f"[DownloadDepotsTask] Custom proxy active: {endpoint}")
        return proxy_url

    def _cleanup_stealth_proxy(self):
        """Shut down userspace Kuroko proxy if it was started by this download task."""
        self._proxy_info_tag = None
        manager, self._kuroko_manager = self._kuroko_manager, None
        if manager is not None:
            try:
                manager.stop()
                logger.info("[DownloadDepotsTask] Kuroko stealth proxy stopped.")
            except Exception as e:
                logger.debug(f"[DownloadDepotsTask] Error stopping Kuroko proxy: {e}")

    def stop(self):
        """Signals the task to stop."""
        logger.debug("Stop signal received by download task.")
        self._is_running = False
        # Resume any paused (SIGSTOP) process tree before terminating so SIGTERM is handled immediately
        proc = self.process
        if proc is not None and proc.poll() is None:
            if psutil:
                try:
                    parent = psutil.Process(proc.pid)
                    for p in [parent] + parent.children(recursive=True):
                        try:
                            p.resume()
                        except psutil.Error as ps_err:
                            logger.debug(f"[DownloadDepotsTask] psutil resume skipped for {p.pid}: {ps_err}")
                except psutil.Error as ps_err:
                    logger.debug(f"[DownloadDepotsTask] psutil process lookup failed in stop(): {ps_err}")
            import signal as _sig
            if hasattr(_sig, "SIGCONT"):
                try:
                    os.kill(proc.pid, _sig.SIGCONT)
                except OSError as sig_err:
                    logger.debug(f"[DownloadDepotsTask] SIGCONT skipped in stop(): {sig_err}")
            try:
                proc.terminate()
            except Exception as e:
                logger.debug(f"[DownloadDepotsTask] Error terminating process in stop(): {e}")
        self._cleanup_stealth_proxy()

    def toggle_pause(self, pause: bool):
        """
        Pauses or resumes the download process tree.
        """
        if not psutil:
            logger.error("psutil not found. Cannot pause or resume.")
            raise RuntimeError("psutil library is not loaded.")

        if not self.process:
            logger.warning("Attempted to pause/resume, but no process is running.")
            return

        target_action = "pausing" if pause else "resuming"

        try:
            parent = psutil.Process(self.process.pid)
            children = parent.children(recursive=True)
            processes = [parent] + children

            for proc in processes:
                try:
                    if pause:
                        proc.suspend()
                    else:
                        proc.resume()
                except psutil.NoSuchProcess:
                    logger.warning(f"Process {proc.pid} no longer exists. Skipping.")

            result_status = "paused" if pause else "resumed"
            logger.info(f"Download process tree {result_status}.")

        except psutil.NoSuchProcess:
            logger.error(
                f"Main process {self.process.pid} not found. Cannot pause/resume."
            )
            # Do not clear the handle here: the worker thread still owns it and
            # needs it to reap the child and read the remaining stdout. Clearing
            # it from another thread raced the reader and could report success.
        except psutil.Error as e:
            logger.error(f"An error occurred while {target_action} process: {e}")
            raise
