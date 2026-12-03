"""
NativeSteamDownloadTask
=======================
Backend that uses the native Steam client to download game files
instead of DepotDownloaderMod (DDM).

Workflow:
  1. Reads depot keys and manifest GIDs from Hubcap bundle / cache.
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

import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from PyQt6.QtCore import QObject, pyqtSignal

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

        sls_config_dir = self._get_config_dir()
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

        # 2. Fetch Hubcap bundle
        self.progress.emit("[Native Steam] Fetching depot keys from Hubcap...")
        depot_keys, manifest_gids = self._fetch_hubcap_keys(game_data, appid)
        if not depot_keys:
            msg = "No depot keys available from Hubcap for this game."
            self.progress.emit(f"[Native Steam] ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return
        self.progress.emit(f"[Native Steam] Got {len(depot_keys)} depot key(s) from Hubcap")
        if not self._is_running:
            return

        # Record SLS log offset before patching config so we only detect new license events
        sls_log = self._get_sls_log_path()
        log_offset = sls_log.stat().st_size if sls_log.exists() else 0

        # 3. Resolve pinned manifests (if any) and patch config.yaml in ONE atomic pass
        pinned_manifests: Dict[str, str] = {}
        try:
            from core.native_steam.steam_manifest_pinning import resolve_pinned_manifests
            pinned_manifests = resolve_pinned_manifests(game_data, appid)
            if pinned_manifests:
                self.progress.emit(
                    f"[Native Steam] Pinning {len(pinned_manifests)} depot manifest(s) for build stability..."
                )
        except Exception as e:
            logger.warning(f"[NativeSteamDL] Error resolving pinned manifests: {e}")

        from utils.dlc_helpers import is_dlc_only_mode, get_all_dlcs_for_app
        is_dlc = is_dlc_only_mode(appid) or bool(game_data.get("is_dlc_only"))
        discovered_dlcs = get_all_dlcs_for_app(appid, game_data, allow_network=not is_dlc)
        dlc_appids = [str(item["dlc_appid"]) for item in discovered_dlcs if item.get("dlc_appid")]
        patch_ok = self._patch_config(
            config_path, appid, game_name, depot_keys, selected_depots=selected_depots,
            game_data=game_data, dlc_appids=dlc_appids, pinned_manifests=pinned_manifests,
        )
        if not patch_ok:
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
        license_ok = self._poll_license_unlocked(appid, log_offset, timeout_sec=20.0)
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
                            for marker_name in (".assella", ".ASSELLA", ".ACCELA", ".accela", ".DepotDownloader", ".depotdownloader"):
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

    def _get_config_dir(self) -> Optional[Path]:
        """Return the active SLSsteam config directory."""
        try:
            from core.steam_helpers import get_steam_env
            env = get_steam_env()
            if env.sls_config_dir and env.sls_config_dir.is_dir():
                return env.sls_config_dir
        except Exception as e:
            logger.debug(f"[NativeSteamDL] SLS config dir lookup failed: {e}")

        flatpak = Path.home() / ".var/app/com.valvesoftware.Steam/.config/SLSsteam"
        native = Path.home() / ".config/SLSsteam"
        flatpak_steam = Path.home() / ".var/app/com.valvesoftware.Steam/.steam/steam"
        if flatpak_steam.is_dir() and flatpak.is_dir():
            return flatpak
        if native.is_dir():
            return native
        try:
            native.mkdir(parents=True, exist_ok=True)
            return native
        except OSError as e:
            logger.debug(f"[NativeSteamDL] Could not create {native}: {e}")
            return None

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

    def _fetch_hubcap_keys(
        self,
        game_data: Dict[str, Any],
        appid: str,
        force_refresh: bool = False,
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Fetch depot decryption keys, DLC info, and manifest GIDs.

        The local Lua cache is preferred, but not forever: a stale cache is
        refreshed after 24 hours, and callers can force a Hubcap fetch when a
        selected depot is missing a key.
        """
        depot_keys: Dict[str, str] = {}
        manifest_gids: Dict[str, str] = {}
        appid_str = str(appid).strip()

        from utils.helpers import get_base_path
        from core.tasks.process_zip_task import ProcessZipTask
        from managers.depot_key_manager import DepotKeyManager

        cached_lua = Path(get_base_path()) / "cached_luas" / f"{appid_str}.lua"
        lua_txt = None
        cached_txt = None
        cache_is_stale = False

        # 1. Try reading from cached_luas/{appid}.lua
        if cached_lua.exists():
            try:
                cached_txt = cached_lua.read_text(encoding="utf-8", errors="ignore")
                age = time.time() - cached_lua.stat().st_mtime
                cache_is_stale = age > 24 * 60 * 60
                if not force_refresh and not cache_is_stale:
                    lua_txt = cached_txt
                    logger.info(f"[NativeSteamDL] Using local cached Lua: {cached_lua}")
                elif cache_is_stale:
                    logger.info(
                        f"[NativeSteamDL] Local Lua cache is {age / 3600:.1f}h old; "
                        "refreshing from Hubcap"
                    )
            except Exception as e:
                logger.debug(f"[NativeSteamDL] Error reading cached_luas: {e}")

        # 2. If not cached (or refresh requested/stale), fetch manifest from Hubcap API
        if not lua_txt:
            try:
                from core import morrenus_api
                logger.info(f"[NativeSteamDL] Resolving Lua metadata from Hubcap API for {appid_str}...")
                branch = morrenus_api.get_selected_branch(appid_str)
                zip_path, err = morrenus_api.download_manifest(appid_str, branch=branch)
                if zip_path and os.path.exists(zip_path):
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        lua_files = [f for f in zf.namelist() if f.endswith(".lua")]
                        manifest_files = [f for f in zf.namelist() if f.endswith(".manifest")]

                        if lua_files:
                            lua_txt = zf.read(lua_files[0]).decode("utf-8", errors="ignore")
                            try:
                                cached_lua.parent.mkdir(parents=True, exist_ok=True)
                                cached_lua.write_text(lua_txt, encoding="utf-8")
                                logger.info(f"[NativeSteamDL] Saved Lua to cache: {cached_lua}")
                            except Exception as e:
                                logger.debug(f"[NativeSteamDL] Could not save Lua to cache: {e}")

                        for mf in manifest_files:
                            base = os.path.basename(mf).replace(".manifest", "")
                            parts = base.split("_")
                            if len(parts) == 2:
                                manifest_gids.setdefault(parts[0], parts[1])
                else:
                    logger.warning(f"[NativeSteamDL] Hubcap download failed: {err}")
            except Exception as e:
                logger.exception(f"[NativeSteamDL] Hubcap fetch error: {e}")

        # A failed refresh must not throw away the last usable cache.
        if not lua_txt and cached_txt:
            lua_txt = cached_txt
            logger.warning(
                "[NativeSteamDL] Hubcap refresh failed; falling back to cached Lua"
            )

        # 3. Parse Lua if available to extract root app key, DLCs, and depot keys
        if lua_txt:
            parsed_gd: Dict[str, Any] = {}
            try:
                ProcessZipTask._parse_lua(lua_txt, parsed_gd)
                if not game_data.get("game_name") and parsed_gd.get("game_name"):
                    game_data["game_name"] = parsed_gd["game_name"]
                if parsed_gd.get("app_key"):
                    game_data["app_key"] = parsed_gd["app_key"]
                    depot_keys[appid_str] = parsed_gd["app_key"]
                if parsed_gd.get("dlcs"):
                    game_data.setdefault("dlcs", {}).update(parsed_gd["dlcs"])
                if parsed_gd.get("depots"):
                    game_data.setdefault("depots", {}).update(parsed_gd["depots"])
                    for d, info in parsed_gd["depots"].items():
                        if isinstance(info, dict) and info.get("key"):
                            depot_keys[str(d)] = info["key"]
                if parsed_gd.get("manifests"):
                    game_data.setdefault("manifests", {}).update(parsed_gd["manifests"])
                    for d, gid in parsed_gd["manifests"].items():
                        manifest_gids.setdefault(str(d), str(gid))

                # Persist to DepotKeyManager (SQLite)
                try:
                    from utils.lua_parsing import extract_all_tokens, extract_token
                    dkm = DepotKeyManager.get_instance()
                    keys_to_save = {str(d): k for d, k in depot_keys.items()}
                    if keys_to_save:
                        dkm.save_depot_keys(appid_str, keys_to_save)
                        logger.info(f"[NativeSteamDL] Persisted {len(keys_to_save)} keys to DepotKeyManager for {appid_str}")
                    tokens_map = extract_all_tokens(lua_txt)
                    if not tokens_map:
                        single_t = extract_token(lua_txt, appid_str)
                        if single_t:
                            tokens_map[appid_str] = single_t
                    for aid, tok in tokens_map.items():
                        dkm.save_app_token(aid, tok)
                        if aid == appid_str:
                            game_data["token"] = tok
                            game_data["app_token"] = tok
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Error persisting keys/tokens to DepotKeyManager: {e}")

            except Exception as e:
                logger.error(f"[NativeSteamDL] Error parsing Lua content: {e}")

        # 4. Fallback/merge from DepotKeyManager (SQLite) if any keys are missing
        try:
            dkm = DepotKeyManager.get_instance()
            cached_dkm_keys = dkm.get_keys_for_app(appid_str)
            if cached_dkm_keys:
                for d, k in cached_dkm_keys.items():
                    depot_keys.setdefault(str(d), k)
            cached_tok = dkm.get_app_token(appid_str)
            if cached_tok:
                game_data.setdefault("token", cached_tok)
                game_data.setdefault("app_token", cached_tok)
        except Exception as e:
            logger.debug(f"[NativeSteamDL] Error checking DepotKeyManager: {e}")

        # 5. Fallback/merge from game_data
        depots_raw = game_data.get("depots")
        if isinstance(depots_raw, dict):
            for depot_id, depot_info in depots_raw.items():
                if isinstance(depot_info, dict):
                    k = depot_info.get("key") or depot_info.get("decryption_key")
                    if k:
                        depot_keys.setdefault(str(depot_id), k)
                    m = depot_info.get("manifest_id") or depot_info.get("gid")
                    if m:
                        manifest_gids.setdefault(str(depot_id), str(m))
        if game_data.get("app_key"):
            depot_keys.setdefault(appid_str, game_data["app_key"])

        # Auto-bridge known workshop keys from db/workshop_keys.txt
        try:
            from utils.paths import Paths
            ws_keys_file = Paths.workshop_keys()
            if ws_keys_file.exists():
                ws_depot_id = None
                if isinstance(depots_raw, dict):
                    raw_ws = depots_raw.get("workshopdepot")
                    if raw_ws and str(raw_ws).strip().isdigit():
                        ws_depot_id = str(raw_ws).strip()
                if not ws_depot_id:
                    try:
                        from managers.db_manager import DatabaseManager
                        app_info = DatabaseManager().get_app_info(appid_str, bypass_expiration=True)
                        if app_info and isinstance(app_info.get("depots"), dict):
                            raw_ws = app_info["depots"].get("workshopdepot")
                            if raw_ws and str(raw_ws).strip().isdigit():
                                ws_depot_id = str(raw_ws).strip()
                    except Exception as e:
                        logger.debug(f"[NativeSteamDL] workshopdepot lookup: {e}")

                with open(ws_keys_file, "r", encoding="utf-8") as f:
                    for line in f:
                        parts = line.strip().split(";")
                        if len(parts) >= 2:
                            k_id = parts[0].strip()
                            k_val = parts[1].strip()
                            if len(k_val) == 64 and (
                                k_id == appid_str
                                or k_id in depot_keys
                                or (ws_depot_id and k_id == ws_depot_id)
                                or (isinstance(depots_raw, dict) and k_id in depots_raw)
                            ):
                                depot_keys.setdefault(k_id, k_val)
                                if k_id == appid_str:
                                    game_data.setdefault("app_key", k_val)
        except Exception as e:
            logger.debug(f"[NativeSteamDL] Error reading workshop keys: {e}")

        logger.info(f"[NativeSteamDL] Resolved {len(depot_keys)} depot keys and {len(game_data.get('dlcs', {}))} DLCs for {appid_str}")
        return depot_keys, manifest_gids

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

    def _patch_config(
        self,
        config_path: Path,
        appid: str,
        game_name: str,
        depot_keys: Dict[str, str],
        selected_depots: Optional[List[str]] = None,
        game_data: Optional[Dict[str, Any]] = None,
        dlc_appids: Optional[List[str]] = None,
        pinned_manifests: Optional[Dict[str, str]] = None,
    ) -> bool:
        """
        Patch SLSsteam config.yaml in a single atomic write with:
          - Plugins: yes
          - AdditionalApps: [appid] or [dlc_appids] (if DLC-only mode)
          - AdditionalDepots: [depot_ids] with readable comments (# Game [Desc] (AppID))
          - DecryptionKeys: {depot/app: key}
        """
        from utils.yaml_config_manager import (
            _atomic_write,
            _get_section_bounds,
            _fix_additional_apps_indentation,
            _append_to_additional_apps,
            _add_dlc_batch_in_memory,
            _remove_entry_in_memory,
            _normalize_flow_sections,
            remove_fake_app_id,
            remove_launch_option,
        )
        from utils.dlc_helpers import (
            DLC_DATA_THRESHOLD,
            is_dlc_only_mode,
            get_base_depot_ids_for_app,
        )

        appid_str = str(appid).strip()
        is_dlc = is_dlc_only_mode(appid_str) or bool(game_data and game_data.get("is_dlc_only"))

        # Resolve DLC AppIDs so they are never accidentally added to AdditionalDepots or DecryptionKeys
        resolved_dlc_appids = set(str(d) for d in (dlc_appids or []))
        if game_data:
            if game_data.get("dlcs"):
                dlc_iter = game_data["dlcs"].keys() if isinstance(game_data["dlcs"], dict) else game_data["dlcs"]
                for d in dlc_iter:
                    resolved_dlc_appids.add(str(d))
            if game_data.get("depots"):
                for dinfo in game_data["depots"].values():
                    if isinstance(dinfo, dict) and dinfo.get("dlcappid"):
                        resolved_dlc_appids.add(str(dinfo["dlcappid"]))
        resolved_dlc_appids.discard(appid_str)
        dlc_appids = sorted(
            resolved_dlc_appids, key=lambda x: int(x) if str(x).isdigit() else 0
        )
        use_dlc_data = len(dlc_appids) >= DLC_DATA_THRESHOLD
        dlc_names = {}
        if game_data and isinstance(game_data.get("dlcs"), dict):
            dlc_names = {
                str(k): str(v) for k, v in game_data.get("dlcs", {}).items()
            }

        if not config_path.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text("Plugins: yes\nAdditionalApps:\n", encoding="utf-8")

        # Create backup if not already present
        backup = config_path.parent / "config.yaml.native_steam_backup"
        if not backup.exists():
            shutil.copy2(config_path, backup)
            self._config_backup_path = backup
            logger.info(f"[NativeSteamDL] Backed up config.yaml to {backup}")

        content = config_path.read_text(encoding="utf-8", errors="ignore")
        # The AT0-M writer parses sections line by line; make flow-style
        # collections visible before any bounds lookup rebuilds a section.
        content = _normalize_flow_sections(content)

        # 1. Enable Plugins: yes in-memory
        if not re.search(r"^[ \t]*Plugins[ \t]*:[ \t]*(?:yes|true)\b", content, re.MULTILINE | re.IGNORECASE):
            if re.search(r"^[ \t]*Plugins[ \t]*:", content, re.MULTILINE):
                content = re.sub(r"^[ \t]*Plugins[ \t]*:.*$", "Plugins: yes", content, flags=re.MULTILINE)
            else:
                content = "Plugins: yes\n" + content

        # 2. AdditionalApps
        fixed_content, _ = _fix_additional_apps_indentation(content)
        app_bounds = _get_section_bounds(fixed_content, "AdditionalApps")
        dlc_entries_for_data = dlc_appids

        if is_dlc:
            from utils.dlc_helpers import resolve_dlc_mapping_for_selection
            sel_dlcs, sel_dlc_depots = resolve_dlc_mapping_for_selection(
                appid_str, selected_items=selected_depots, game_data=game_data
            )
            dlc_entries_for_data = [
                str(did) for did in sel_dlcs if str(did) != appid_str
            ]

            # In DLC mode: If parent AppID was NOT explicitly selected, remove it from AdditionalApps.
            # If parent AppID WAS explicitly selected, keep/add it in AdditionalApps.
            if appid_str not in sel_dlcs:
                if app_bounds:
                    content = re.sub(
                        rf"^[ \t]*-[ \t]*{re.escape(appid_str)}[ \t]*(?:#[^\r\n]*)?\r?\n?",
                        "",
                        fixed_content,
                        flags=re.MULTILINE,
                    )
                else:
                    content = fixed_content
            else:
                content = fixed_content

            for did, label in sel_dlcs.items():
                if use_dlc_data and str(did) != appid_str:
                    continue
                comment = f"[DLC] {label} / {game_name}" if (game_name and did != appid_str) else (label or game_name)
                bounds = _get_section_bounds(content, "AdditionalApps")
                if bounds:
                    if not re.search(rf"^[ \t]*-[ \t]*{re.escape(did)}[ \t]*(?:#[^\r\n]*)?$", content[bounds[1]:bounds[2]], re.MULTILINE):
                        content = _append_to_additional_apps(content, did, comment, bounds)
                else:
                    content = content.rstrip() + f"\n\nAdditionalApps:\n  - {did} # {comment}\n"
        else:
            # Regular game mode: ensure base game in AdditionalApps
            app_id_pattern = re.compile(
                rf"^[ \t]*-[ \t]*{re.escape(appid_str)}[ \t]*(?:#[^\r\n]*)?$",
                re.MULTILINE,
            )
            entry_line = f"  - {appid_str} # {game_name}\n" if game_name else f"  - {appid_str}\n"
            if app_bounds:
                _, content_start, section_end = app_bounds
                sec_content = fixed_content[content_start:section_end]
                if not app_id_pattern.search(sec_content):
                    content = _append_to_additional_apps(fixed_content, appid_str, game_name, app_bounds)
                else:
                    content = fixed_content
            else:
                content = fixed_content.rstrip() + f"\n\nAdditionalApps:\n{entry_line}"
            if not use_dlc_data:
                for did in dlc_appids:
                    bounds = _get_section_bounds(content, "AdditionalApps")
                    section = content[bounds[1]:bounds[2]] if bounds else ""
                    if not re.search(rf"^[ \t]*-[ \t]*{re.escape(did)}(?:[ \t]*#[^\r\n]*)?$", section, re.MULTILINE):
                        if bounds:
                            content = _append_to_additional_apps(content, did, f"[DLC] {game_name} ({did})", bounds)
                        else:
                            content = content.rstrip() + f"\n\nAdditionalApps:\n  - {did} # [DLC] {game_name}\n"

        # Steam/SLS handlers cap AdditionalApps; move large DLC sets to DlcData
        # (and remove any old AdditionalApps copies so there is one source of truth).
        if use_dlc_data and dlc_entries_for_data:
            for did in dlc_entries_for_data:
                content, _ = _remove_entry_in_memory(
                    content,
                    "AdditionalApps",
                    re.compile(
                        rf"^[ \t]*-[ \t]*['\"]?{re.escape(did)}['\"]?[ \t]*(?:#[^\r\n]*)?$",
                        re.MULTILINE,
                    ),
                )
            content, _ = _add_dlc_batch_in_memory(
                content,
                appid_str,
                {
                    did: dlc_names.get(did, f"DLC {did}")
                    for did in dlc_entries_for_data
                },
            )

        # 3. Format AdditionalDepots with descriptive comments
        from utils.yaml_config_manager import SHARED_REDISTS
        shared_redists = SHARED_REDISTS

        # 3. Format AdditionalDepots with descriptive comments (ONLY depots, NEVER AppIDs!)
        if is_dlc:
            new_depot_ids = list(sel_dlc_depots)
        else:
            from utils.depot_utils import extract_depot_ids
            raw_candidates = set(str(d) for d in selected_depots) if selected_depots else (
                set(str(d) for d in depot_keys.keys()) | (
                    extract_depot_ids(game_data.get("depots")) if game_data else set()
                )
            )
            new_depot_ids = [d for d in raw_candidates if d != appid_str]

        # In AT0-M mode: Only include depots that have decryption keys (or are shared redists)
        # to prevent Steam "DepotWithoutKey" errors (e.g. blacklisted/missing depots like in 883710)
        valid_keyed_depots = {str(d) for d, k in depot_keys.items() if k and str(d) != appid_str}
        filtered_depots = []
        excluded_missing = []
        for d in new_depot_ids:
            if d in shared_redists or d in valid_keyed_depots:
                filtered_depots.append(d)
            else:
                excluded_missing.append(d)
        self.unkeyed_depots = list(excluded_missing)
        if excluded_missing:
            logger.warning(
                f"[NativeSteamDL] Excluded {len(excluded_missing)} depot(s) without keys for {appid_str}: {excluded_missing}"
            )
        new_depot_ids = filtered_depots

        # Parse existing depots and comments
        existing_depots_comments: Dict[str, str] = {}
        bounds_depots = _get_section_bounds(content, "AdditionalDepots")
        if bounds_depots:
            depots_text = content[bounds_depots[1] : bounds_depots[2]]
            for line in depots_text.splitlines():
                m = re.match(r"^[ \t]*-[ \t]*(\d+)(?:[ \t]*#[ \t]*(.*))?$", line)
                if m:
                    did = m.group(1)
                    # Never keep base AppIDs in AdditionalDepots
                    if did != appid_str:
                        existing_depots_comments[did] = m.group(2).strip() if m.group(2) else ""

        # If user explicitly selected depots, prune any depots of THIS game that are not selected
        if game_data and game_data.get("depots") and selected_depots:
            all_game_depots = {str(d) for d in extract_depot_ids(game_data["depots"]) if str(d) != appid_str}
            user_depots_set = set(new_depot_ids)
            for d in all_game_depots:
                if d in existing_depots_comments and d not in user_depots_set and d not in shared_redists:
                    existing_depots_comments.pop(d, None)

        # Merge new depot IDs with comments
        depots_meta = game_data.get("depots") if (game_data and isinstance(game_data.get("depots"), dict)) else {}
        for d in new_depot_ids:
            if d in shared_redists:
                existing_depots_comments[d] = "Steamworks Shared"
            else:
                meta = depots_meta.get(d) or depots_meta.get(int(d) if d.isdigit() else d) or {}
                desc = meta.get("desc", "") if isinstance(meta, dict) else ""
                if desc:
                    depot_comment = f"{game_name} [{desc}] ({appid_str})"
                else:
                    depot_comment = f"{game_name} ({appid_str})"
                existing_depots_comments[d] = depot_comment

        depot_lines = ["AdditionalDepots:"]
        for d in sorted(existing_depots_comments.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            cm = existing_depots_comments[d]
            depot_lines.append(f"  - {d} # {cm}" if cm else f"  - {d}")
        depot_block = "\n".join(depot_lines) + "\n"

        bounds_depots = _get_section_bounds(content, "AdditionalDepots")
        if bounds_depots:
            content = content[: bounds_depots[0]] + depot_block + content[bounds_depots[2] :]
        else:
            content = content.rstrip() + "\n\n" + depot_block

        # 4. Format DecryptionKeys (merge with existing and keep/add descriptive comments, NEVER AppIDs!)
        all_keys: Dict[str, str] = {}
        key_comments: Dict[str, str] = {}
        bounds_keys = _get_section_bounds(content, "DecryptionKeys")
        if bounds_keys:
            keys_text = content[bounds_keys[1] : bounds_keys[2]]
            for m in re.finditer(r"^[ \t]*['\"]?(\d+)['\"]?[ \t]*:[ \t]*['\"]?([a-fA-F0-9]{64})['\"]?(?:[ \t]*#[ \t]*(.*))?$", keys_text, re.MULTILINE):
                did = m.group(1)
                if did not in dlc_appids:
                    all_keys[did] = m.group(2)
                    if m.group(3):
                        key_comments[did] = m.group(3).strip()

        # Retain root Game AppID in DecryptionKeys if available
        app_key_val = depot_keys.get(appid_str) or (game_data.get("app_key") if game_data else None)
        if not is_dlc:
            # Retain root Game AppID in DecryptionKeys only in non-DLC mode
            if app_key_val:
                all_keys[appid_str] = str(app_key_val)
                key_comments[appid_str] = f"{game_name} [AppKey] ({appid_str})" if game_name else f"AppKey ({appid_str})"

        if is_dlc:
            if appid_str not in sel_dlcs:
                all_keys.pop(appid_str, None)
                key_comments.pop(appid_str, None)
            else:
                app_key_val = depot_keys.get(appid_str) or (game_data.get("app_key") if game_data else None)
                if app_key_val:
                    all_keys[appid_str] = str(app_key_val)
                    key_comments[appid_str] = f"{game_name} [AppKey] ({appid_str})" if game_name else f"AppKey ({appid_str})"

            if game_data and game_data.get("depots"):
                all_game_depots = {str(d) for d in extract_depot_ids(game_data["depots"]) if str(d) != appid_str}
                user_depots_set = set(new_depot_ids)
                for d in all_game_depots:
                    if d not in user_depots_set and d not in sel_dlcs and d not in shared_redists:
                        all_keys.pop(d, None)
                        key_comments.pop(d, None)
            for d, k in depot_keys.items():
                did_str = str(d)
                if did_str == appid_str and appid_str not in sel_dlcs:
                    continue  # do not add root app key unless parent was selected
                if k and (did_str in set(new_depot_ids) or did_str in sel_dlcs):
                    all_keys[did_str] = str(k)
                    if did_str in shared_redists:
                        key_comments[did_str] = "Steamworks Shared"
                    elif did_str == appid_str:
                        key_comments[did_str] = f"{game_name} [AppKey] ({appid_str})" if game_name else f"AppKey ({appid_str})"
                    else:
                        meta = depots_meta.get(did_str) or depots_meta.get(int(did_str) if did_str.isdigit() else did_str) or {}
                        desc = meta.get("desc", "") if isinstance(meta, dict) else ""
                        if desc:
                            key_comments[did_str] = f"{game_name} [{desc}] ({appid_str})"
                        else:
                            key_comments[did_str] = f"{game_name} ({appid_str})" if game_name else f"Depot {did_str}"
        else:
            for d, k in depot_keys.items():
                did_str = str(d)
                if did_str == appid_str:
                    if k:
                        all_keys[did_str] = str(k)
                        key_comments[did_str] = f"{game_name} [AppKey] ({appid_str})" if game_name else f"AppKey ({appid_str})"
                    continue
                if k:
                    all_keys[did_str] = str(k)
                    if did_str in shared_redists:
                        key_comments[did_str] = "Steamworks Shared"
                    else:
                        meta = depots_meta.get(did_str) or depots_meta.get(int(did_str) if did_str.isdigit() else did_str) or {}
                        desc = meta.get("desc", "") if isinstance(meta, dict) else ""
                        if desc:
                            key_comments[did_str] = f"{game_name} [{desc}] ({appid_str})"
                        else:
                            key_comments[did_str] = f"{game_name} ({appid_str})" if game_name else f"Depot {did_str}"

        key_lines = ["DecryptionKeys:"]
        for d in sorted(all_keys.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            cm = key_comments.get(d, "")
            if cm:
                key_lines.append(f"  {d}: {all_keys[d]} # {cm}")
            else:
                key_lines.append(f"  {d}: {all_keys[d]}")
        key_block = "\n".join(key_lines) + "\n"

        # Re-evaluate bounds since content changed after AdditionalDepots insertion
        bounds_keys = _get_section_bounds(content, "DecryptionKeys")
        if bounds_keys:
            content = content[: bounds_keys[0]] + key_block + content[bounds_keys[2] :]
        else:
            content = content.rstrip() + "\n\n" + key_block

        # 4b. Format AppTokens
        from utils.yaml_config_manager import _add_map_item_in_memory, _remove_entry_in_memory
        token_val = None
        if game_data and (game_data.get("app_token") or game_data.get("token")):
            token_val = str(game_data.get("app_token") or game_data.get("token")).strip()
        if not token_val:
            try:
                from managers.depot_key_manager import DepotKeyManager
                tok = DepotKeyManager.get_instance().get_app_token(appid_str)
                if tok:
                    token_val = str(tok).strip()
            except Exception as e:
                logger.debug(f"[NativeSteamDL] Could not query DepotKeyManager for token: {e}")

        if token_val and not is_dlc:
            content, _ = _add_map_item_in_memory(
                content, "AppTokens", appid_str, token_val, game_name
            )
        elif is_dlc:
            bounds_tok = _get_section_bounds(content, "AppTokens")
            if bounds_tok:
                pattern_tok = re.compile(
                    rf"^[ \t]*['\"]?{re.escape(appid_str)}['\"]?[ \t]*:[ \t]*[^\r\n#]+(?:#[^\r\n]*)?$",
                    re.MULTILINE,
                )
                content, _ = _remove_entry_in_memory(content, "AppTokens", pattern_tok)
            try:
                from managers.depot_key_manager import DepotKeyManager
                dkm = DepotKeyManager.get_instance()
                if dlc_appids:
                    for dlc_id in dlc_appids:
                        dlc_tok = dkm.get_app_token(dlc_id)
                        if dlc_tok:
                            content, _ = _add_map_item_in_memory(
                                content, "AppTokens", dlc_id, str(dlc_tok).strip(), f"[DLC] {game_name} ({dlc_id})"
                            )
                for did in (new_depot_ids or []):
                    did_str = str(did).strip()
                    if did_str != appid_str and (not dlc_appids or did_str not in dlc_appids):
                        depot_tok = dkm.get_app_token(did_str)
                        if depot_tok:
                            content, _ = _add_map_item_in_memory(
                                content, "AppTokens", did_str, str(depot_tok).strip(), f"[DLC Depot] {game_name} ({did_str})"
                            )
            except Exception as e:
                logger.debug(f"[NativeSteamDL] Could not query DepotKeyManager for DLC tokens: {e}")

        # 4c. Format ManifestIds (for pinned/Voices builds) in the same single atomic pass.
        if pinned_manifests:
            from core.native_steam.steam_manifest_pinning import (
                get_atom_game_depot_ids,
                normalize_manifest_overrides,
            )

            pins = normalize_manifest_overrides(pinned_manifests)
            if pins:
                # Clear stale pins belonging to this game's non-shared depots first
                # so switching pinned builds (A -> B with different depots) never
                # leaves older GIDs behind.
                try:
                    stale_depots = (
                        get_atom_game_depot_ids(appid_str, game_data=game_data)
                        | {str(d).strip() for d in (new_depot_ids or []) if str(d).strip().isdigit()}
                    ) - set(shared_redists)
                    stale_depots.discard(appid_str)
                    for old_did in stale_depots:
                        pattern_mid = re.compile(
                            rf"^[ \t]*['\"]?{re.escape(old_did)}['\"]?[ \t]*:[ \t]*[^\r\n#]+(?:#[^\r\n]*)?$",
                            re.MULTILINE,
                        )
                        content, _ = _remove_entry_in_memory(content, "ManifestIds", pattern_mid)
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Could not clear stale ManifestIds for {appid_str}: {e}")

                # A pinned install with uncovered depots still fetches the live
                # manifest for them; surface that instead of silently mixing builds.
                try:
                    selected = {
                        str(d).strip()
                        for d in (new_depot_ids or [])
                        if str(d).strip().isdigit()
                    }
                    selected.discard(appid_str)
                    uncovered = selected - set(pins) - set(shared_redists)
                    if uncovered:
                        logger.warning(
                            f"[NativeSteamDL] {len(uncovered)} selected depot(s) have no pinned manifest for "
                            f"{appid_str}; Steam will fetch the latest build for: {sorted(uncovered)}"
                        )
                except Exception as e:
                    logger.debug(f"[NativeSteamDL] Pin coverage check failed for {appid_str}: {e}")

                pin_comment = f"{game_name} Pinned Build".strip()
                for did in sorted(pins, key=int):
                    content, _ = _add_map_item_in_memory(
                        content, "ManifestIds", did, pins[did], pin_comment
                    )

        # 5. Write atomically in a single pass to avoid multiple reload notifications
        if not _atomic_write(config_path, content):
            logger.error(f"[NativeSteamDL] Failed to atomic-write {config_path}")
            return False

        if is_dlc:
            remove_fake_app_id(config_path, appid_str)
            remove_launch_option(
                config_path,
                appid_str,
                markers=("netsock.so", "LD_AUDIT", "#assella-bypass"),
            )

        logger.info(f"[NativeSteamDL] config.yaml successfully patched in single pass ({len(content)} chars)")
        return True

    def _poll_license_unlocked(self, appid: str, start_offset: int, timeout_sec: float = 20.0) -> bool:
        """Poll SLSsteam log for AppLicensesChanged or Unlocked for this AppID."""
        sls_log = self._get_sls_log_path()
        if not sls_log.exists():
            return False

        pattern = re.compile(
            rf"(?:AppLicensesChanged.*?\b{re.escape(str(appid))}\b|Unlocked.*?\b{re.escape(str(appid))}\b)"
        )
        deadline = time.time() + timeout_sec
        curr_offset = start_offset

        while time.time() < deadline and self._is_running:
            try:
                sz = sls_log.stat().st_size
                if sz > curr_offset:
                    with open(sls_log, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(curr_offset)
                        for line in f:
                            if pattern.search(line):
                                logger.info(f"[NativeSteamDL] License event confirmed: {line.strip()}")
                                return True
                    curr_offset = sz
            except OSError as e:
                logger.debug(f"[NativeSteamDL] content_log poll failed: {e}")
            time.sleep(0.2)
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
        sls_log = self._get_sls_log_path()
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
        sls_log = self._get_sls_log_path()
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

    def _get_sls_log_path(self) -> Path:
        """Return the SLSsteam log path."""
        try:
            from core.steam_helpers import get_steam_env
            return get_steam_env().sls_log_path
        except Exception as e:
            logger.debug(f"[NativeSteamDL] SLS log path lookup failed: {e}")
        flatpak_log = Path.home() / ".var/app/com.valvesoftware.Steam/.SLSsteam.log"
        native_log = Path.home() / ".SLSsteam.log"
        return flatpak_log if flatpak_log.exists() else native_log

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
