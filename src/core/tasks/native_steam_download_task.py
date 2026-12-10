"""
NativeSteamDownloadTask
=======================
Backend that uses the native Steam client to download game files
instead of DepotDownloaderMod (DDM).

Workflow:
  1. Reads depot keys and manifest GIDs from the selected provider bundle / cache.
  2. Patches config.yaml with Plugins: yes, AdditionalApps, AdditionalDepots,
     and DecryptionKeys atomically with fsync.
  3. Deploys the Katamari plugin family to ~/.config/SLSsteam/plugins/
     (prioritizing locally bundled copies).
  4. Waits for AppLicensesChanged in .SLSsteam.log for the AppID, followed
     by a 1.5s delay for Steam memory propagation.
  5. Cleans up any stale stub ACF (buildid == 0) from past failed runs.
  6. Resolves library index and sends install|<appid>|<lib_idx> to /tmp/SLSsteam.API.
  7. Monitors content_log.txt and appmanifest_<appid>.acf for download progress,
     completion (StateFlags: 4), and fails fast on errors.
  8. Cleanup:
     - On success: keep AppID in AdditionalApps; remove AdditionalDepots,
       DecryptionKeys, and transient plugins.
     - On failure/cancel: restore config.yaml backup, remove plugins, delete
       incomplete ACF, and send uninstall|<appid> to Steam API.
"""

import logging
import re
import shutil
import time
from pathlib import Path
from typing import Dict, Any, List, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from core.native_steam.depot_metadata import fetch_depot_metadata
from core.native_steam.sls_registration import (
    get_sls_log_path,
    patch_sls_config,
    poll_license_unlocked,
    resolve_sls_config_dir,
)

logger = logging.getLogger(__name__)

SLSSTEAM_API_PIPE = "/tmp/SLSsteam.API"
MONITOR_TIMEOUT_SECONDS = 3600
POLL_INTERVAL_SECONDS = 1.5

ACF_STATE_UNINSTALLED = 0
ACF_STATE_INSTALLED = 4
ACF_STATE_INSTALLING = 1026
ACF_STATE_UPDATE_REQUIRED = 1028


class NativeSteamDownloadTask(QObject):
    """
    Manages the native Steam client download pipeline for a game.

    Emits signals compatible with DownloadDepotsTask so task_manager
    and UI can track progress seamlessly.
    """

    progress = pyqtSignal(str)
    progress_percentage = pyqtSignal(int)
    speed_update = pyqtSignal(str)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)

    def __init__(self):
        super().__init__()
        self._is_running = True
        self._terminal_signal_emitted = False
        self.process = None
        self.process_pid = None
        self.total_download_size_for_this_job = 0
        self.actual_download_bytes_for_this_job = 0
        self.actual_uncompressed_bytes_for_this_job = 0
        self.completed_so_far_for_this_job = 0
        self.current_depot_size = 0
        self._config_backup_path: Optional[Path] = None
        self._deployed_plugins: List[Path] = []
        self._sls_config_dir: Optional[Path] = None
        self._appid: str = ""
        self._game_name: str = ""
        self._acf_path: Optional[Path] = None
        self.unkeyed_depots: List[str] = []

    def _emit_completed(self):
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.completed.emit()

    def _emit_error(self, payload):
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.error.emit(payload)

    @property
    def is_running_flag(self) -> bool:
        return self._is_running

    def stop(self):
        self._is_running = False

    def toggle_pause(self, pause: bool):
        logger.info(f"[NativeSteamDL] toggle_pause called (pause={pause}) - managed via Steam client")

    def run(self, game_data: Dict[str, Any], selected_depots: List[str], dest_path: str):
        appid = str(game_data.get("appid", ""))
        game_name = game_data.get("game_name", f"App {appid}")
        self._appid = appid
        self._game_name = game_name
        self._game_data = game_data

        logger.info(f"[NativeSteamDL] Starting native Steam download: {game_name} ({appid})")
        self.progress.emit(f"[Native Steam] Starting download for {game_name} ({appid})")

        self._terminal_signal_emitted = False
        try:
            self._run_impl(game_data, selected_depots, dest_path, appid, game_name)
        except Exception as e:
            logger.exception(f"[NativeSteamDL] Unexpected error: {e}")
            self._cleanup_failure()
            self._emit_error((type(e), str(e), None))
        finally:
            # Silent `return`s on cancellation must still release the job queue.
            if not self._terminal_signal_emitted:
                if self._is_running:
                    logger.error(
                        "[NativeSteamDL] Task ended without reporting a result; emitting error."
                    )
                    self._emit_error(
                        (RuntimeError, "Native Steam download ended without reporting a result", None)
                    )
                else:
                    self._emit_completed()

    def _run_impl(
        self,
        game_data: Dict[str, Any],
        selected_depots: List[str],
        dest_path: str,
        appid: str,
        game_name: str,
    ):
        # 1. Preflight checks
        self.progress.emit("[Native Steam] Checking prerequisites...")

        if not self._check_slssteam_active():
            msg = (
                "Steam is not running with SLSsteam active. "
                "Please start Steam first, then try again."
            )
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return

        sls_config_dir = resolve_sls_config_dir()
        if not sls_config_dir:
            msg = "SLSsteam config directory not found."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return
        self._sls_config_dir = sls_config_dir
        config_path = sls_config_dir / "config.yaml"

        steamapps_dir = self._get_primary_steamapps(dest_path)
        if not steamapps_dir:
            msg = f"Could not resolve a steamapps directory in: {dest_path}"
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return

        acf_path = steamapps_dir / f"appmanifest_{appid}.acf"
        self._acf_path = acf_path

        # Check and remove stale stub ACF from previous failed attempts
        if acf_path.exists():
            try:
                txt = acf_path.read_text(encoding="utf-8", errors="ignore")
                if '"StateFlags"\t\t"4"' in txt or '"StateFlags"\t"4"' in txt:
                    logger.info(f"[NativeSteamDL] Game {appid} is already installed with StateFlags=4")
                elif '"buildid"\t\t"0"' in txt or '"buildid"\t"0"' in txt or '"StateFlags"\t\t"1026"' in txt:
                    logger.info(f"[NativeSteamDL] Removing stale stub ACF: {acf_path}")
                    acf_path.unlink()
            except OSError as e:
                logger.warning(f"[NativeSteamDL] Error checking existing ACF: {e}")

        self.progress.emit("[Native Steam] Prerequisites OK")
        if not self._is_running:
            return

        # 2. Fetch manifest bundle & depot keys
        from core.manifest_provider import get_active_provider_label
        prov_label = get_active_provider_label(full=False)
        self.progress.emit(f"[Native Steam] Fetching depot keys from {prov_label}...")
        depot_keys, manifest_gids = fetch_depot_metadata(game_data, appid)
        if not depot_keys:
            msg = f"No depot keys available from {prov_label} for this game."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return
        self.progress.emit(f"[Native Steam] Got {len(depot_keys)} depot key(s) from {prov_label}")
        if not self._is_running:
            return

        # Record SLS log offset before patching config so we only detect new license events
        sls_log = get_sls_log_path()
        log_offset = sls_log.stat().st_size if sls_log.exists() else 0

        # 3. Patch config.yaml (BEFORE deploying plugins)
        from utils.dlc_helpers import is_dlc_only_mode, get_all_dlcs_for_app
        is_dlc = is_dlc_only_mode(appid) or bool(game_data.get("is_dlc_only"))
        discovered_dlcs = get_all_dlcs_for_app(appid, game_data, allow_network=not is_dlc)
        dlc_appids = [str(item["dlc_appid"]) for item in discovered_dlcs if item.get("dlc_appid")]
        # Resolve pins BEFORE patching so the pinned ManifestIds land in the same
        # atomic config write as the depot keys (one reload notification, and SLS
        # never sees the keys without the pins).
        try:
            from core.native_steam.steam_manifest_pinning import resolve_pinned_manifests
            pinned_manifests = resolve_pinned_manifests(game_data, appid)
        except Exception as e:
            logger.warning(f"[NativeSteamDL] Error resolving pinned manifests: {e}")
            pinned_manifests = {}
        if pinned_manifests:
            self.progress.emit(
                f"[Native Steam] Pinning {len(pinned_manifests)} depot manifest(s) for build stability..."
            )
        patch_result = patch_sls_config(
            config_path, appid, game_name, depot_keys, selected_depots=selected_depots,
            game_data=game_data, dlc_appids=dlc_appids,
            pinned_manifests=pinned_manifests,
        )
        self._config_backup_path = patch_result.backup_path
        self.unkeyed_depots = list(patch_result.unkeyed_depots)
        if not patch_result.ok:
            msg = "Failed to patch SLSsteam config.yaml."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._cleanup_failure()
            self._emit_error((RuntimeError, msg, None))
            return
        if self.unkeyed_depots:
            self.progress.emit(
                "[Native Steam] Warning: excluded depot(s) without decryption keys: "
                + ", ".join(self.unkeyed_depots)
            )
        self.progress.emit("[Native Steam] config.yaml patched with depot keys")

        if not self._is_running:
            self._cleanup_failure()
            return

        # 4. Verify SLSsteam plugins are present
        from utils.plugin_manager import are_plugins_present, is_plugin_check_bypassed
        if not are_plugins_present():
            msg = "AT0-M plugins (download interceptor / Styx) not found. Please enable and deploy plugin support from the AT0-M page in Settings, or enable 'I'm using custom plugins (Advanced)'."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._cleanup_failure()
            self._emit_error((RuntimeError, msg, None))
            return

        if is_plugin_check_bypassed() and not are_plugins_present(ignore_bypass=True):
            self.progress.emit("[Native Steam] WARNING: Custom plugins active — third-party plugin support cannot be guaranteed!")
        else:
            self.progress.emit("[Native Steam] AT0-M plugins verified")
        if not self._is_running:
            self._cleanup_failure()
            return

        # 5. Wait for SLSsteam to unlock license
        self.progress.emit("[Native Steam] Waiting for SLSsteam license unlock...")
        license_ok = poll_license_unlocked(
            appid,
            log_offset,
            timeout_sec=20.0,
            log_path=sls_log,
            keep_waiting=lambda: self._is_running,
        )
        if not license_ok:
            logger.warning(
                f"[NativeSteamDL] License event for {appid} not seen in SLS log within 20s. Proceeding anyway."
            )
        else:
            self.progress.emit("[Native Steam] License unlocked in Steam")

        # Sleep 1.5s for Steam internal memory propagation
        time.sleep(1.5)
        if not self._is_running:
            self._cleanup_failure()
            return

        # 5b. Sync manifests to Steam depotcache so Steam has them locally without needing MRC endpoints
        try:
            from core.native_steam.native_steam_handoff import sync_manifests_to_depotcache
            synced_mfs = sync_manifests_to_depotcache(appid, dest_path)
            if synced_mfs > 0:
                self.progress.emit(f"[Native Steam] Synced {synced_mfs} manifest(s) into Steam depotcache")
                logger.info(f"[NativeSteamDL] Synced {synced_mfs} manifest(s) for {appid} into depotcache")
        except Exception as e:
            logger.warning(f"[NativeSteamDL] Error syncing manifests to depotcache: {e}")

        # 6. Resolve library index and trigger install with pulsing smart retry
        library_index = self._resolve_library_index(dest_path)
        self.progress.emit(f"[Native Steam] Triggering Steam install (library {library_index})...")
        installed_triggered = self._trigger_steam_install_with_retry(
            appid, library_index, acf_path, game_name
        )
        if not installed_triggered and not self._is_running:
            self._cleanup_failure()
            return

        # 7. Monitor download progress
        self.progress.emit("[Native Steam] Monitoring Steam download progress...")
        self.progress_percentage.emit(0)
        success = self._monitor_download(acf_path, appid, steamapps_dir, game_name)

        # 8. Finalize / Cleanup
        if success and self._is_running:
            self.progress.emit(f"[Native Steam] Download complete: {game_name}")
            self._cleanup_success(config_path)

            # Register into plugin_library so AT0-M tracks it
            try:
                from utils.plugin_games import register_plugin_game
                from utils.dlc_helpers import is_dlc_only_mode, get_all_dlcs_for_app

                depot_names: Dict[str, str] = {}
                depots_meta = (game_data.get("depots") or {}) if game_data else {}
                for did in depot_keys.keys():
                    did_str = str(did)
                    meta = depots_meta.get(did_str) or depots_meta.get(int(did_str) if did_str.isdigit() else did_str) or {}
                    if isinstance(meta, dict) and meta.get("desc"):
                        depot_names[did_str] = meta["desc"]

                is_dlc = is_dlc_only_mode(appid) or bool(game_data and game_data.get("is_dlc_only"))
                dlc_appids: List[str] = []
                try:
                    d_info = get_all_dlcs_for_app(appid, game_data, allow_network=not is_dlc)
                    dlc_appids = [str(x["dlc_appid"]) for x in d_info if x.get("dlc_appid")]
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] DLC AppID lookup failed for {appid}: {e}")
                if not dlc_appids:
                    for did in depot_keys.keys():
                        did_str = str(did)
                        meta = depots_meta.get(did_str) or depots_meta.get(int(did_str) if did_str.isdigit() else did_str) or {}
                        if isinstance(meta, dict):
                            dlc_id = str(meta.get("dlcappid") or "").strip()
                            if dlc_id and dlc_id != appid and dlc_id not in dlc_appids:
                                dlc_appids.append(dlc_id)

                installdir = game_data.get("install_dir") or game_data.get("installdir") or ""
                register_plugin_game(
                    appid=appid,
                    name=game_name,
                    depot_ids=list(depot_keys.keys()),
                    decryption_keys=depot_keys,
                    installdir=installdir,
                    depot_names=depot_names,
                    dlc_appids=dlc_appids,
                    is_dlc_only=is_dlc,
                    app_token=game_data.get("app_token") or game_data.get("token"),
                )

                # Clean legacy ACCELA markers from install folder if any exist
                try:
                    dest_lib = game_data.get("library_path") or ""
                    if not dest_lib and acf_path:
                        dest_lib = str(Path(acf_path).parent.parent)
                    if installdir and dest_lib:
                        game_folder = Path(dest_lib) / "steamapps" / "common" / installdir
                        if game_folder.is_dir():
                            import shutil
                            for marker_name in (".assella", ".ASSELLA", ".ACCELA", ".accela", ".DepotDownloader", ".depotdownloader", ".omega"):
                                m_path = game_folder / marker_name
                                if m_path.exists():
                                    if m_path.is_dir():
                                        shutil.rmtree(m_path, ignore_errors=True)
                                    else:
                                        m_path.unlink(missing_ok=True)
                                    logger.info(f"[NativeSteamDL] Cleaned legacy ACCELA marker {m_path}")
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Could not clean legacy marker: {e}")

                # Clean legacy .depot file and update status cache
                try:
                    from utils.helpers import get_base_path
                    depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
                    if depot_file.exists():
                        depot_file.unlink()
                        logger.info(f"[NativeSteamDL] Removed legacy depot file {depot_file}")
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Failed to remove legacy depot file: {e}")

                try:
                    from utils.settings import get_settings
                    settings = get_settings()
                    settings.remove(f"game_update_status/{appid}")
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Could not clear game_update_status/{appid}: {e}")
            except Exception as e:
                logger.warning(f"[NativeSteamDL] Could not register into plugin_library: {e}")

            self._emit_completed()
        elif not self._is_running:
            self.progress.emit("[Native Steam] Download cancelled")
            self._cleanup_failure()
        else:
            msg = "Steam download did not complete successfully. Check Steam and logs for details."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._cleanup_failure()
            self._emit_error((RuntimeError, msg, None))

    def _check_slssteam_active(self) -> bool:
        """Check if SLSsteam.so is loaded in a running Steam process or listening on its API pipe."""
        try:
            from utils.slssteam_integration import is_slssteam_process_active
            return is_slssteam_process_active()
        except Exception as e:
            logger.debug(f"[NativeSteamDL] _check_slssteam_active: {e}")
            return False

    def _get_primary_steamapps(self, dest_path: str) -> Optional[Path]:
        """Resolve the steamapps directory for the destination library."""
        if dest_path:
            candidate = Path(dest_path) / "steamapps"
            if candidate.is_dir():
                return candidate
            if Path(dest_path).name == "steamapps" and Path(dest_path).is_dir():
                return Path(dest_path)

        try:
            from core.steam_helpers import get_steam_env
            env = get_steam_env()
            if env.steamapps_paths:
                return env.steamapps_paths[0]
        except Exception as e:
            logger.debug(f"[NativeSteamDL] Steam apps path lookup failed: {e}")

        for p in [
            Path.home() / ".local/share/Steam/steamapps",
            Path.home() / ".steam/steam/steamapps",
            Path.home() / ".var/app/com.valvesoftware.Steam/data/Steam/steamapps",
        ]:
            if p.is_dir():
                return p
        return None

    def _resolve_library_index(self, dest_path: str) -> int:
        """Resolve the Steam library folder index for dest_path."""
        try:
            from core.steam_helpers import get_library_index, find_steam_install
            steam_path = find_steam_install()
            idx = get_library_index(dest_path, steam_path)
            logger.info(f"[NativeSteamDL] Resolved library index {idx} for path: {dest_path}")
            return idx
        except Exception as e:
            logger.warning(f"[NativeSteamDL] Failed to resolve library index: {e}, using 0")
            return 0


    def _deploy_plugin(self, plugins_dir: Path) -> bool:
        """Deploy the Katamari plugin family to the SLSsteam plugins directory."""
        try:
            from utils.plugin_manager import deploy_all_plugins
            self.progress.emit("[Native Steam] Checking required plugins from Cloud...")
            ok, msgs = deploy_all_plugins(only_if_missing=True)  # never replace the user's files mid-download
            for m in msgs:
                logger.info(f"[NativeSteamDL] {m}")
            return ok
        except Exception as e:
            logger.error(f"[NativeSteamDL] Plugin deploy failed: {e}")
            return False


    def _send_sls(self, command: str) -> bool:
        """Send a command to the SLSsteam API pipe."""
        pipe = Path(SLSSTEAM_API_PIPE)
        if not pipe.exists():
            logger.warning(f"[NativeSteamDL] SLS pipe not found: {SLSSTEAM_API_PIPE}")
            return False
        try:
            with open(pipe, "w") as f:
                f.write(command.strip() + "\n")
                f.flush()
            logger.info(f"[NativeSteamDL] SLS sent: {command!r}")
            return True
        except OSError as e:
            logger.warning(f"[NativeSteamDL] SLS send failed: {e}")
            return False

    def _trigger_steam_install_with_retry(
        self,
        appid: str,
        library_index: int,
        acf_path: Path,
        game_name: str,
        max_attempts: int = 8,
        interval_sec: float = 3.0,
    ) -> bool:
        """
        Pulse the install command to /tmp/SLSsteam.API and Steam client every interval_sec
        until Steam confirms update started or ACF manifest appears on disk.
        """

        content_log = self._get_content_log_path()
        c_offset = content_log.stat().st_size if content_log and content_log.exists() else 0
        sls_log = get_sls_log_path()
        s_offset = sls_log.stat().st_size if sls_log and sls_log.exists() else 0

        started_pattern = re.compile(rf"AppID {re.escape(str(appid))} update started")
        installed_pattern = re.compile(rf"Installed {re.escape(str(appid))}")

        for attempt in range(1, max_attempts + 1):
            if not self._is_running:
                return False

            cmd = f"install|{appid}|{library_index}"
            logger.info(f"[NativeSteamDL] Triggering install attempt {attempt}/{max_attempts}: {cmd}")
            self._send_sls(cmd)

            # Poll for quick confirmation during the interval
            deadline = time.time() + interval_sec
            while time.time() < deadline:
                if not self._is_running:
                    return False

                # 1. Check if ACF created or installing
                if acf_path.exists():
                    logger.info(f"[NativeSteamDL] ACF confirmed for {appid} on attempt {attempt}")
                    return True

                # 2. Check content_log.txt for update started
                if content_log and content_log.exists():
                    try:
                        c_size = content_log.stat().st_size
                        if c_size > c_offset:
                            with open(content_log, "r", encoding="utf-8", errors="replace") as f:
                                f.seek(c_offset)
                                for line in f:
                                    if started_pattern.search(line):
                                        logger.info(
                                            f"[NativeSteamDL] Steam download started confirmed via content_log on attempt {attempt}"
                                        )
                                        self.progress.emit("[Native Steam] Steam download started...")
                                        return True
                            c_offset = c_size
                    except OSError as e:
                        logger.debug(f"[NativeSteamDL] content_log download poll failed: {e}")

                # 3. Check SLS log for "Installed <appid>"
                if sls_log and sls_log.exists():
                    try:
                        s_size = sls_log.stat().st_size
                        if s_size > s_offset:
                            with open(sls_log, "r", encoding="utf-8", errors="replace") as f:
                                f.seek(s_offset)
                                for line in f:
                                    if installed_pattern.search(line):
                                        logger.info(
                                            f"[NativeSteamDL] SLS log confirmed install for {appid} on attempt {attempt}"
                                        )
                            s_offset = s_size
                    except OSError as e:
                        logger.debug(f"[NativeSteamDL] SLS log install poll failed: {e}")

                time.sleep(0.5)

        logger.info(f"[NativeSteamDL] Retry loop completed for {appid}, proceeding to monitor")
        return True

    def _monitor_download(
        self,
        acf_path: Path,
        appid: str,
        steamapps_dir: Path,
        game_name: str,
    ) -> bool:
        """
        Poll ACF StateFlags, content_log.txt, and SLS log to track download progress.
        Returns True if download completed successfully (StateFlags: 4).
        """
        content_log = self._get_content_log_path()
        content_log_offset = content_log.stat().st_size if content_log and content_log.exists() else 0
        sls_log = get_sls_log_path()
        sls_log_offset = sls_log.stat().st_size if sls_log.exists() else 0

        deadline = time.time() + MONITOR_TIMEOUT_SECONDS
        last_pct = -1

        err_pattern = re.compile(
            rf"(?:Failed installing AppID {re.escape(str(appid))}|AppID {re.escape(str(appid))} update canceled : (?:No subscription|Missing configuration))"
        )
        started_pattern = re.compile(
            rf"AppID {re.escape(str(appid))} update started : download"
        )

        while time.time() < deadline and self._is_running:
            time.sleep(POLL_INTERVAL_SECONDS)

            # 1. Check content_log.txt for fast error detection
            if content_log and content_log.exists():
                try:
                    c_size = content_log.stat().st_size
                    if c_size > content_log_offset:
                        with open(content_log, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(content_log_offset)
                            for line in f:
                                if err_pattern.search(line):
                                    msg = f"Steam error: {line.strip()}"
                                    logger.error(f"[NativeSteamDL] {msg}")
                                    self.progress.emit(f"[Native Steam] {msg}")
                                    return False
                                if started_pattern.search(line):
                                    self.progress.emit("[Native Steam] Steam download started...")
                        content_log_offset = c_size
                except OSError as e:
                    logger.debug(f"[NativeSteamDL] content_log started poll failed: {e}")

            # 2. Check ACF file
            try:
                if acf_path.exists():
                    acf_text = acf_path.read_text(encoding="utf-8", errors="ignore")
                    m = re.search(r'"StateFlags"\s+"(\d+)"', acf_text)
                    if m:
                        state = int(m.group(1))
                        if state == ACF_STATE_INSTALLED:
                            self.progress.emit(
                                f"[Native Steam] StateFlags=4: {game_name} fully installed"
                            )
                            self.progress_percentage.emit(100)
                            return True

                        total_m = re.search(r'"BytesToDownload"\s+"(\d+)"', acf_text)
                        done_m = re.search(r'"BytesDownloaded"\s+"(\d+)"', acf_text)
                        if total_m and done_m:
                            total = int(total_m.group(1))
                            done = int(done_m.group(1))
                            self.total_download_size_for_this_job = total
                            self.actual_download_bytes_for_this_job = done
                            self.completed_so_far_for_this_job = done
                            if total > 0:
                                pct = min(99, int(done * 100 / total))
                                if pct != last_pct:
                                    last_pct = pct
                                    self.progress_percentage.emit(pct)
                                    done_mb = done / (1024 * 1024)
                                    total_mb = total / (1024 * 1024)
                                    self.progress.emit(
                                        f"[Native Steam] Downloading... {done_mb:.1f} / {total_mb:.1f} MB ({pct}%)"
                                    )
                                    self.speed_update.emit(
                                        f"{done_mb:.1f}/{total_mb:.1f} MB"
                                    )
            except OSError as e:
                logger.debug(f"[NativeSteamDL] progress poll failed: {e}")

            # 3. Check SLS log for debug lines
            if sls_log.exists():
                try:
                    s_size = sls_log.stat().st_size
                    if s_size > sls_log_offset:
                        with open(sls_log, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(sls_log_offset)
                            for line in f:
                                if "AuthenticateDepotID" in line or ".lua" in line:
                                    self.progress.emit(f"[SLS] {line.strip()}")
                        sls_log_offset = s_size
                except OSError as e:
                    logger.debug(f"[NativeSteamDL] SLS log poll failed: {e}")

        if not self._is_running:
            return False

        if acf_path.exists():
            try:
                acf_text = acf_path.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'"StateFlags"\s+"(\d+)"', acf_text)
                if m and int(m.group(1)) == ACF_STATE_INSTALLED:
                    self.progress_percentage.emit(100)
                    return True
            except OSError as e:
                logger.debug(f"[NativeSteamDL] Could not read ACF {acf_path}: {e}")

        return False

    def _get_content_log_path(self) -> Optional[Path]:
        """Return Steam content_log.txt path."""
        try:
            from core.steam_helpers import get_steam_env
            env = get_steam_env()
            if env.steam_path:
                p = Path(env.steam_path) / "logs" / "content_log.txt"
                if p.exists():
                    return p
        except Exception as e:
            logger.debug(f"[NativeSteamDL] content_log path lookup failed: {e}")

        for candidate in [
            Path.home() / ".local/share/Steam/logs/content_log.txt",
            Path.home() / ".steam/steam/logs/content_log.txt",
            Path.home() / ".var/app/com.valvesoftware.Steam/data/Steam/logs/content_log.txt",
        ]:
            if candidate.exists():
                return candidate
        return None

    def _cleanup_success(self, config_path: Optional[Path] = None, plugins_dir: Optional[Path] = None):
        """
        Clean up after a successful download:
        - Keep AppID in AdditionalApps (so the game stays unlocked).
        - Keep AdditionalDepots and DecryptionKeys (so Steam can decrypt and launch games).
        - Delete deployed Lua plugins.
        - Delete backup config file.
        """
        logger.info("[NativeSteamDL] Performing success cleanup...")

        # Remove deployed plugins
        for p in self._deployed_plugins:
            if p.exists():
                try:
                    p.unlink()
                    logger.info(f"[NativeSteamDL] Removed plugin: {p.name}")
                except OSError as e:
                    logger.debug(f"[NativeSteamDL] Could not remove plugin {p.name}: {e}")
        self._deployed_plugins.clear()

        # Delete backup
        if self._config_backup_path and self._config_backup_path.exists():
            try:
                self._config_backup_path.unlink()
            except OSError as e:
                logger.debug(f"[NativeSteamDL] Could not delete backup config: {e}")
            self._config_backup_path = None
        logger.info("[NativeSteamDL] Success cleanup done")

    def _cleanup_failure(self):
        """
        Clean up after failure or cancellation:
        - Restore config.yaml from backup.
        - Delete deployed plugins.
        - Delete incomplete ACF if present.
        - Send uninstall|<appid> to SLSsteam API to reset Steam's download state.
        """
        logger.info("[NativeSteamDL] Performing failure/cancel rollback...")
        if self._sls_config_dir:
            config_path = self._sls_config_dir / "config.yaml"
            if self._config_backup_path and self._config_backup_path.exists():
                try:
                    shutil.copy2(self._config_backup_path, config_path)
                    self._config_backup_path.unlink()
                    logger.info("[NativeSteamDL] Restored config.yaml from backup")
                except OSError as e:
                    logger.warning(f"[NativeSteamDL] Failed restoring backup config: {e}")
                self._config_backup_path = None
            elif self._appid:
                try:
                    from utils.yaml_config_manager import remove_additional_app
                    remove_additional_app(config_path, self._appid)
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Could not drop {self._appid} from {config_path}: {e}")

        # Remove deployed plugins
        for p in self._deployed_plugins:
            if p.exists():
                try:
                    p.unlink()
                    logger.info(f"[NativeSteamDL] Removed plugin: {p.name}")
                except OSError as e:
                    logger.debug(f"[NativeSteamDL] Could not remove plugin {p.name}: {e}")
        self._deployed_plugins.clear()

        # Remove incomplete ACF
        if self._acf_path and self._acf_path.exists():
            try:
                txt = self._acf_path.read_text(encoding="utf-8", errors="ignore")
                if '"StateFlags"\t\t"4"' not in txt and '"StateFlags"\t"4"' not in txt:
                    self._acf_path.unlink()
                    logger.info(f"[NativeSteamDL] Removed incomplete ACF: {self._acf_path}")
            except OSError as e:
                logger.debug(f"[NativeSteamDL] Could not remove incomplete ACF: {e}")

        # Send uninstall to SLSsteam API to clean Steam memory state
        if self._appid:
            self._send_sls(f"uninstall|{self._appid}")

        logger.info("[NativeSteamDL] Rollback complete")
