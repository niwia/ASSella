"""
native_steam_handoff.py
=======================
Self-contained engine for handing off games directly to the Steam client.

Performs full registration in SLSsteam (AdditionalApps, AdditionalDepots,
DecryptionKeys, and optional ManifestIds for pinned builds) and signals
Steam to install the game natively, then returns control immediately to
ASSella without blocking the task runner.
"""

import logging
import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Callable

from core.native_steam.sls_registration import (
    patch_sls_config,
    poll_license_unlocked,
    resolve_sls_config_dir,
)
from core.native_steam.steam_manifest_pinning import (
    resolve_pinned_manifests,
)

logger = logging.getLogger(__name__)

SLSSTEAM_API_PIPE = "/tmp/SLSsteam.API"


def check_slssteam_active() -> bool:
    """Check if SLSsteam.so is loaded in a running Steam process or active on its API pipe."""
    try:
        from utils.slssteam_integration import is_slssteam_process_active
        return is_slssteam_process_active()
    except Exception as e:
        logger.debug(f"[NativeHandoff] check_slssteam_active: {e}")
        return False


def get_primary_steamapps(dest_path: str) -> Optional[Path]:
    """Resolve steamapps directory for destination path."""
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
    except Exception:
        pass

    for p in [
        Path.home() / ".local/share/Steam/steamapps",
        Path.home() / ".steam/steam/steamapps",
        Path.home() / ".var/app/com.valvesoftware.Steam/data/Steam/steamapps",
    ]:
        if p.is_dir():
            return p
    return None


def resolve_library_index(dest_path: str) -> int:
    """Resolve Steam library folder index for dest_path."""
    try:
        from core.steam_helpers import get_library_index, find_steam_install
        steam_path = find_steam_install()
        return get_library_index(dest_path, steam_path)
    except Exception:
        return 0


def send_sls_api(command: str) -> bool:
    """Send command to /tmp/SLSsteam.API."""
    try:
        from utils.slssteam_integration import _slssteam_api_send
        ok = _slssteam_api_send(command)
        if ok:
            logger.info(f"[SteamHandoff] SLS sent: {command!r}")
            return True
        logger.warning(f"[SteamHandoff] SLS pipe write failed or pipe unavailable for: {command!r}")
    except Exception as e:
        logger.warning(f"[SteamHandoff] SLS send failed: {e}")
    return False


def deploy_bundled_plugins(plugins_dir: Path) -> bool:
    """Deploy the Katamari plugin family (interceptor, Styx, Katamari, Lobster, Lettuce) on demand."""
    try:
        from utils.plugin_manager import deploy_all_plugins
        ok, msgs = deploy_all_plugins(only_if_missing=True)  # never replace the user's files mid-download
        for m in msgs:
            logger.info(f"[SteamHandoff] {m}")
        return ok
    except Exception as e:
        logger.error(f"[SteamHandoff] Failed deploying plugins: {e}")
        return False


def get_depotcache_dirs(dest_path: str = "") -> List[Path]:
    """Resolve all active Steam depotcache directories."""
    dirs: List[Path] = []
    try:
        from core.steam_helpers import get_steam_env
        env = get_steam_env()
        if env.steam_path:
            p = Path(env.steam_path) / "depotcache"
            dirs.append(p)
    except Exception:
        pass

    for candidate in [
        Path.home() / ".local/share/Steam/depotcache",
        Path.home() / ".steam/steam/depotcache",
        Path.home() / ".var/app/com.valvesoftware.Steam/data/Steam/depotcache",
    ]:
        if candidate.is_dir() and candidate not in dirs:
            dirs.append(candidate)

    if dest_path:
        dp = Path(dest_path)
        for cand in [dp / "depotcache", dp.parent / "depotcache", dp.parent.parent / "depotcache"]:
            if cand.is_dir() and cand not in dirs:
                dirs.append(cand)

    return dirs


def sync_manifests_to_depotcache(appid: str, dest_path: str = "") -> int:
    """Extract all .manifest files for appid from the provider-independent cache.
    Pre-seeding Steam's depotcache allows Steam to install and verify depots locally
    without needing to query external MRC endpoints that may be Cloudflare-blocked.
    """
    try:
        from utils.helpers import get_base_path
        base_dir = Path(get_base_path())
    except Exception:
        base_dir = Path.home() / ".local" / "share" / "ACCELA"

    # The directory name is historical; bundles from every provider land here.
    manifests_dir = base_dir / "hubcap_manifests"
    if not manifests_dir.exists():
        return 0

    depotcache_dirs = get_depotcache_dirs(dest_path)
    if not depotcache_dirs:
        return 0

    copied = 0
    from utils.steam_manifest import tolerant_read_zip_member
    from utils.manifest_resolver import write_validated_manifest_bytes

    for zip_path in manifests_dir.glob(f"accela_fetch_{appid}*.zip"):
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                for name in zf.namelist():
                    if name.endswith(".manifest"):
                        data = tolerant_read_zip_member(zf, name, zip_path=str(zip_path))
                        base_name = os.path.basename(name)
                        parts = base_name[:-len(".manifest")].split("_")
                        exp_depot = parts[0] if len(parts) == 2 and parts[0].isdigit() else None
                        exp_gid = parts[1] if len(parts) == 2 and parts[1].isdigit() else None
                        for ddir in depotcache_dirs:
                            try:
                                target = ddir / base_name
                                ok, reason, _ = write_validated_manifest_bytes(
                                    target,
                                    data,
                                    expected_depot_id=exp_depot,
                                    expected_manifest_id=exp_gid,
                                    allow_zip=True,
                                    sanitize=True,
                                )
                                if not ok:
                                    logger.warning(
                                        f"[SteamHandoff] Skipping invalid manifest {name} in {zip_path.name}: {reason}"
                                    )
                                    break
                                copied += 1
                                logger.info(f"[SteamHandoff] Synced manifest to depotcache: {target}")
                            except OSError as e:
                                logger.debug(f"[SteamHandoff] Failed writing manifest to {ddir}: {e}")
        except Exception as e:
            logger.debug(f"[SteamHandoff] Error reading zip {zip_path}: {e}")

    return copied


def perform_steam_handoff(
    game_data: Dict[str, Any],
    selected_depots: Optional[List[str]] = None,
    dest_path: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
    auto_install: bool = False,
    warnings_out: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """
    Perform the complete handoff flow to the Steam client:
      1. Verify Steam + SLSsteam active.
      2. Fetch depot keys & manifest GIDs (using cache / DB first).
      3. Resolve pinned manifests if applicable.
      4. Patch config.yaml atomically with AdditionalApps, AdditionalDepots, and DecryptionKeys.
      5. Deploy plugins.
      6. Wait for SLS license propagation.
      7. Remove stale stub ACF.
      8. If auto_install is True, signal Steam via install|<appid>|<library_index>.
         If auto_install is False (default), unlock in Steam library and return.
    """
    def _emit(msg: str):
        logger.info(f"[SteamHandoff] {msg}")
        if progress_cb:
            progress_cb(msg)

    appid = str(game_data.get("appid", "")).strip()
    game_name = game_data.get("game_name", f"App {appid}")

    if not appid or appid in ("0", "N/A", "unknown"):
        return False, "Invalid AppID provided."

    _emit(f"Initiating Steam handoff for {game_name} ({appid})...")

    # 1. Preflight
    if not check_slssteam_active():
        return False, "Steam is not running with SLSsteam active. Please start Steam first."

    sls_config_dir = resolve_sls_config_dir()
    if not sls_config_dir:
        return False, "SLSsteam config directory not found."

    steamapps_dir = get_primary_steamapps(dest_path)
    if not steamapps_dir:
        return False, f"Could not resolve steamapps directory for: {dest_path}"

    # 2. Check and clean stale stub ACF
    acf_path = steamapps_dir / f"appmanifest_{appid}.acf"
    if acf_path.exists():
        try:
            txt = acf_path.read_text(encoding="utf-8", errors="ignore")
            if '"buildid"\t\t"0"' in txt or '"buildid"\t"0"' in txt or '"StateFlags"\t\t"1026"' in txt:
                _emit(f"Cleaning up stale stub ACF: {acf_path}")
                acf_path.unlink()
        except OSError as e:
            logger.warning(f"[SteamHandoff] Error checking existing ACF: {e}")

    # 3. Retrieve depot keys and manifest GIDs (cache-first via the headless resolver)
    from core.native_steam.depot_metadata import fetch_depot_metadata
    from core.manifest_provider import get_active_provider_label

    depot_keys, manifest_gids = fetch_depot_metadata(game_data, appid)

    if not depot_keys:
        provider_label = get_active_provider_label(full=True)
        return False, (
            f"Cannot proceed with Steam handoff for {game_name} ({appid}): "
            f"Missing Lua metadata and {provider_label} resolution failed."
        )

    if game_data.get("game_name") and game_name.startswith("App "):
        game_name = game_data["game_name"]

    # Resolve depots if none explicitly selected
    from utils.dlc_helpers import is_dlc_only_mode, filter_dlc_depots_only
    is_dlc = is_dlc_only_mode(appid) or bool(game_data.get("is_dlc_only"))
    depots_meta = game_data.get("depots") if (game_data and isinstance(game_data.get("depots"), dict)) else {}

    if not selected_depots:
        from utils.depot_utils import extract_depot_ids
        all_d = set(str(d) for d in depot_keys.keys())
        if manifest_gids:
            all_d.update(str(d) for d in manifest_gids.keys())
        if game_data and game_data.get("depots"):
            all_d.update(extract_depot_ids(game_data["depots"]))
        if is_dlc:
            selected_depots = filter_dlc_depots_only(all_d, appid, depots_meta=depots_meta)
        else:
            selected_depots = [d for d in all_d if str(d) != str(appid)]
    elif is_dlc:
        selected_depots = filter_dlc_depots_only(selected_depots, appid, depots_meta=depots_meta, keep_unknown_explicit=True)

    # Exclude any depots without decryption keys (except shared redists) to avoid Steam DepotWithoutKey errors
    from utils.plugin_games import SHARED_REDISTS

    def _partition_keyed(selected):
        valid = {
            str(d)
            for d, k in depot_keys.items()
            if k and str(d) != str(appid)
        } | SHARED_REDISTS
        excluded = [str(d) for d in selected if str(d) not in valid]
        return [str(d) for d in selected if str(d) in valid], excluded

    original_selected = list(selected_depots)
    selected_depots, unkeyed_depots = _partition_keyed(original_selected)

    if unkeyed_depots:
        # The cache may simply be older than the selected depot. Refresh it
        # once before telling the user content is unavailable.
        fresh_keys, fresh_gids = fetch_depot_metadata(
            game_data, appid, force_refresh=True
        )
        if fresh_keys:
            depot_keys.update(fresh_keys)
            manifest_gids.update(fresh_gids)
            selected_depots, unkeyed_depots = _partition_keyed(original_selected)

    unkeyed_warning = ""
    if unkeyed_depots:
        unkeyed_warning = (
            f"{len(unkeyed_depots)} selected depot(s) were excluded because no "
            f"decryption key is available: {', '.join(unkeyed_depots)}. "
            "Steam will install the remaining keyed depots, but content in "
            "these depots may be missing until a key becomes available."
        )
        _emit(f"Warning: {unkeyed_warning}")
        logger.warning(
            f"[SteamHandoff] Excluded {len(unkeyed_depots)} unkeyed depot(s) "
            f"for {appid}: {unkeyed_depots}"
        )
        if warnings_out is not None:
            warnings_out.append(unkeyed_warning)

    if not selected_depots and (not is_dlc or bool(original_selected)):
        reason = (
            f"No valid keyed content depots could be resolved for {game_name} "
            f"({appid}). Steam cannot download without valid depots."
        )
        if unkeyed_warning:
            reason = f"{reason} {unkeyed_warning}"
        return False, reason

    # AdditionalDepots gets only actual depots. DecryptionKeys keeps depot keys AND the root AppID key.
    active_keys = {str(d): k for d, k in depot_keys.items()}
    if is_dlc and selected_depots:
        sel_set = {str(d) for d in selected_depots}
        active_keys = {d: k for d, k in active_keys.items() if str(d) in sel_set or str(d) == str(appid)}

    # 4. Check pinned manifests
    pinned_manifests = resolve_pinned_manifests(game_data, appid)
    if pinned_manifests:
        _emit(f"Pinning {len(pinned_manifests)} depot manifest(s) for build stability")

    # 5. Verify plugins are present BEFORE mutating configuration
    from utils.plugin_manager import are_plugins_present, is_plugin_check_bypassed
    if not are_plugins_present():
        return False, "AT0-M plugins (download interceptor / Styx) not found. Please enable and deploy plugin support from the AT0-M page in Settings, or enable 'I'm using custom plugins (Advanced)'."
    if is_plugin_check_bypassed() and not are_plugins_present(ignore_bypass=True):
        _emit("WARNING: Custom plugins active — third-party plugin support cannot be guaranteed.")

    # 6. Patch config.yaml atomically in a single pass
    config_path = sls_config_dir / "config.yaml"
    _emit("Patching SLSsteam config.yaml with game and depot keys...")

    # Record SLS log offset
    sls_log = sls_config_dir.parent / ".SLSsteam.log"
    if not sls_log.exists():
        sls_log = Path.home() / ".SLSsteam.log"
    log_offset = sls_log.stat().st_size if sls_log.exists() else 0

    from utils.dlc_helpers import get_all_dlcs_for_app
    discovered_dlcs = get_all_dlcs_for_app(appid, game_data, allow_network=not is_dlc)
    dlc_appids = [str(item["dlc_appid"]) for item in discovered_dlcs if item.get("dlc_appid")]
    if is_dlc:
        from utils.dlc_helpers import resolve_dlc_mapping_for_selection
        selected_dlc_apps, _ = resolve_dlc_mapping_for_selection(appid, selected_depots, game_data)
        dlc_appids = list(selected_dlc_apps)
    # Pins ride along in the same atomic write as the keys: SLS never reloads a
    # config that has the depots but not the ManifestIds.
    patch_result = patch_sls_config(
        config_path, appid, game_name, active_keys, selected_depots=selected_depots,
        game_data=game_data, dlc_appids=dlc_appids,
        pinned_manifests=pinned_manifests,
    )
    if not patch_result.ok:
        return False, "Failed to patch SLSsteam config.yaml."

    # 7. Wait for license event
    _emit("Waiting for Steam license propagation...")
    poll_license_unlocked(appid, log_offset, timeout_sec=15.0, log_path=sls_log)
    time.sleep(1.5)

    # 8. Sync manifests to Steam depotcache so Steam has them locally without needing MRC endpoints
    synced_mfs = sync_manifests_to_depotcache(appid, dest_path)
    if synced_mfs > 0:
        _emit(f"Synced {synced_mfs} manifest(s) into Steam depotcache.")

    # 9. Send install to Steam API only if auto_install is requested
    if auto_install:
        library_index = resolve_library_index(dest_path)
        _emit(f"Signalling Steam to install {game_name} into library folder {library_index}...")

        # Schedule smart background retry pipe to bridge the 15-20s Steam scheduler delay
        try:
            from utils.slssteam_integration import _silent_background_retry_pipe
            _silent_background_retry_pipe(appid, library_index, max_retries=6, library_path=dest_path)
        except Exception as e:
            logger.debug(f"[SteamHandoff] Error scheduling background retry: {e}")

        sent_pipe = send_sls_api(f"install|{appid}|{library_index}")
        if not sent_pipe:
            logger.warning(f"[SteamHandoff] Named pipe send failed for {appid}; config is written, Steam will pick it up on start.")

        success_msg = (
            f"Successfully handed off {game_name} ({appid}) to Steam! "
            f"The download has been queued directly inside the Steam client."
        )
    else:
        success_msg = (
            f"Successfully added {game_name} ({appid}) to Steam! "
            f"The game and depot keys are unlocked in your Steam library, ready to install."
        )

    if unkeyed_warning:
        success_msg = f"{success_msg}\n\nWarning: {unkeyed_warning}"

    # Register into plugin_library so AT0-M and library management track it
    try:
        from utils.plugin_games import register_plugin_game
        depot_names: Dict[str, str] = {}
        depots_meta = game_data.get("depots") if (game_data and isinstance(game_data.get("depots"), dict)) else {}
        for did in (selected_depots or []):
            meta = depots_meta.get(did) or depots_meta.get(int(did) if str(did).isdigit() else did) or {}
            if isinstance(meta, dict) and meta.get("desc"):
                depot_names[str(did)] = meta["desc"]

        if not dlc_appids and is_dlc:
            try:
                from utils.dlc_helpers import get_dlc_only_info
                d_info = get_dlc_only_info(appid)
                if d_info:
                    dlc_appids = [str(x["dlc_appid"]) for x in d_info if x.get("dlc_appid")]
            except Exception:
                pass
            if not dlc_appids:
                for did in (selected_depots or []):
                    meta = depots_meta.get(did) or depots_meta.get(int(did) if str(did).isdigit() else did) or {}
                    if isinstance(meta, dict):
                        dlc_id = str(meta.get("dlcappid") or "").strip()
                        if dlc_id and dlc_id != appid and dlc_id not in dlc_appids:
                            dlc_appids.append(dlc_id)

        installdir = game_data.get("install_dir") or game_data.get("installdir") or ""
        register_plugin_game(
            appid=appid,
            name=game_name,
            depot_ids=selected_depots or list(depot_keys.keys()),
            decryption_keys=active_keys,
            installdir=installdir,
            depot_names=depot_names,
            dlc_appids=dlc_appids,
            is_dlc_only=is_dlc,
            app_token=game_data.get("app_token") or game_data.get("token"),
        )

        # Clean legacy ACCELA markers from install folder if any exist
        try:
            dest_lib = game_data.get("library_path") or ""
            if not dest_lib and "appmanifest_path" in game_data and game_data["appmanifest_path"]:
                dest_lib = str(Path(game_data["appmanifest_path"]).parent.parent)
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
                            logger.info(f"[SteamHandoff] Cleaned legacy ACCELA marker {m_path}")
        except Exception as e:
            logger.debug(f"[SteamHandoff] Could not clean legacy marker: {e}")

        # Clean legacy .depot file and update status cache
        try:
            from utils.helpers import get_base_path
            depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
            if depot_file.exists():
                depot_file.unlink()
                logger.info(f"[SteamHandoff] Removed legacy depot file {depot_file}")
        except Exception as e:
            logger.debug(f"[SteamHandoff] Failed to remove legacy depot file: {e}")

        try:
            from utils.settings import get_settings
            settings = get_settings()
            settings.remove(f"game_update_status/{appid}")
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[SteamHandoff] Could not register into plugin_library: {e}")

    _emit(success_msg)
    return True, success_msg
