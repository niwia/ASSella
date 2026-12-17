import json
import logging
import os
import re
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from utils.branch_helpers import resolve_branch_manifest_gid
from utils.helpers import get_base_path
from utils.lua_parsing import iter_live_matches
from utils.settings import get_settings
from core.tasks.depot_reconcile import (
    installed_manifest_id,
    reconcile_saved_depots,
    write_depot_file,
)

logger = logging.getLogger(__name__)

# Maximum age (in seconds) of a cached LUA file before it is considered too stale
# to trust for update comparison. Default: 7 days.
_LUA_CACHE_MAX_AGE_SECONDS = 7 * 24 * 3600


def _is_network_available() -> bool:
    """Attempt the check unless connectivity is confirmed hard-down.

    The soft probe is only a hint (captive portals, dead DNS, blocked ICMP all
    produce false negatives); only :func:`utils.network_status.is_hard_offline`
    is a veto. Otherwise a user with flaky DNS would never get update checks.
    """
    from utils.network_status import is_hard_offline

    return not is_hard_offline()

def _get_batched_get_product_info():
    """Lazily import the PICS batch product-info fetcher.

    Imported on first use so that merely importing this module does not pull in
    core.steam_api (and its requests / steam-client stack), which is a large
    chunk of startup time. Returns None when the dependency is unavailable,
    which callers already treat as "PICS unavailable, fall back".
    """
    try:
        from core.steam_api import batched_get_product_info
        return batched_get_product_info
    except ImportError:
        return None


def _read_depotcache_manifest(appid, depot_id, manifest_gid):
    """Read an installed depot manifest from Steam's depotcache, if present."""
    try:
        from core.native_steam.native_steam_handoff import get_depotcache_dirs

        name = f"{depot_id}_{manifest_gid}.manifest"
        for cache_dir in get_depotcache_dirs() or []:
            candidate = Path(cache_dir) / name
            if candidate.is_file():
                return candidate.read_bytes()
            # Steam stores app-prefixed manifests too; accept either naming.
            prefixed = Path(cache_dir) / f"app{appid}_depot{depot_id}.manifest"
            if prefixed.is_file():
                return prefixed.read_bytes()
    except Exception as e:
        logger.debug(f"[UpdateCheck {appid}] Could not read depotcache manifest for depot {depot_id}: {e}")
    return None


def _fetch_new_manifest_bytes(appid, depot_diffs, proxy_url=None, require_proxy=False):
    """Fetch new manifest bytes for the depots whose GID changed.

    Rust-first: one batched ``omega_factor manifest`` fetch (no depotkeys
    passed — keys stay local), then Python-side filename decryption via
    ``unpack_and_process_manifest`` (decrypted normalized bytes are
    mandatory: ``estimate_patch_size`` rejects encrypted manifests, and
    encrypted bytes must never reach it). Depots the Rust path cannot
    serve fall back to the existing single-manifest generation path
    (provider order, proxy settings and depot keys are all owned by that
    layer). Any failure returns an empty mapping so the caller degrades
    to an unknown estimate.
    """
    fetched = {}
    try:
        from core import morrenus_api
        from managers.depot_key_manager import DepotKeyManager

        depot_keys = {}
        try:
            depot_keys = DepotKeyManager().get_depot_keys(str(appid)) or {}
        except Exception as e:
            logger.debug(f"[UpdateCheck {appid}] Could not load depot keys: {e}")

        targets = []
        for depot_id, _saved_gid, current_gid in depot_diffs or ():
            try:
                targets.append((int(depot_id), int(current_gid)))
            except (TypeError, ValueError) as e:
                logger.debug(f"[UpdateCheck {appid}] Skipping unparseable depot diff {depot_id}/{current_gid}: {e}")
                continue
        if targets:
            try:
                import tempfile

                from core.at0m import unpack_and_process_manifest
                from core.omega_query import omega_manifest as _omega_manifest

                with tempfile.TemporaryDirectory() as tmpdir:
                    res = _omega_manifest(
                        appid,
                        targets,
                        out_dir=tmpdir,
                        proxy=proxy_url,
                        require_proxy=require_proxy,
                    )
                    if res.error_kind == "proxy_rejected":
                        logger.warning(
                            f"[UpdateCheck {appid}] omega manifest fetch refused "
                            "(proxy route rejected); skipping patch estimate."
                        )
                        return {}
                    if res.ok and isinstance(res.data, dict):
                        entries = {}
                        for entry in res.data.get("manifests") or []:
                            if isinstance(entry, dict):
                                try:
                                    key = (
                                        int(entry.get("depot_id")),
                                        int(entry.get("manifest_id")),
                                    )
                                except (TypeError, ValueError) as e:
                                    logger.debug(f"[UpdateCheck {appid}] Skipping unparseable omega manifest entry: {e}")
                                    continue
                                entries[key] = entry
                        for depot_id, manifest_id in targets:
                            entry = entries.get((depot_id, manifest_id))
                            if entry is None:
                                continue
                            depot_key = depot_keys.get(str(depot_id))
                            if not depot_key:
                                # No local key: never hand encrypted bytes
                                # to estimate_patch_size; the fallback below
                                # generates with provider-side key handling.
                                continue
                            try:
                                file_bytes = Path(entry["path"]).read_bytes()
                                processed = unpack_and_process_manifest(
                                    file_bytes, depot_key=depot_key
                                )
                            except Exception as e:
                                logger.debug(
                                    f"[UpdateCheck {appid}] omega manifest depot {depot_id} read/decrypt failed: {e}"
                                )
                                continue
                            if processed:
                                fetched[str(depot_id)] = processed
                    else:
                        logger.debug(
                            f"[UpdateCheck {appid}] omega manifest fetch miss "
                            f"kind={res.error_kind} detail={res.detail}; "
                            "falling back to per-depot generation."
                        )
            except Exception as e:
                logger.debug(f"[UpdateCheck {appid}] omega manifest fetch failed: {e}")

        for depot_id, _saved_gid, current_gid in depot_diffs or ():
            if str(depot_id) in fetched:
                continue
            raw_bytes, err = morrenus_api.generate_single_manifest(
                str(depot_id),
                str(current_gid),
                depot_key=depot_keys.get(str(depot_id)),
                **(
                    {"proxy_url": proxy_url, "require_proxy": require_proxy}
                    if (proxy_url or require_proxy)
                    else {}
                ),
            )
            if raw_bytes:
                fetched[str(depot_id)] = raw_bytes
            else:
                logger.debug(
                    f"[UpdateCheck {appid}] Patch estimate skipped depot {depot_id}: {err}"
                )
    except Exception as e:
        logger.debug(f"[UpdateCheck {appid}] Patch estimate manifest fetch failed: {e}")
    # A subsequent Verify or Smart Update can consume these exact GIDs. Never
    # publish estimate inputs inside the installation or as installed evidence.
    from utils.manifest_resolver import write_validated_manifest_bytes

    for did, _old, gid in depot_diffs or ():
        raw = fetched.get(str(did))
        if raw and str(did).isdecimal() and str(gid).isdecimal():
            try:
                write_validated_manifest_bytes(
                    Path(get_base_path()) / "manifests" / f"{did}_{gid}.manifest",
                    raw, did, gid, allow_zip=False, require_identity=True,
                )
            except OSError as exc:
                logger.debug("Cannot cache patch manifest for depot %s: %s", did, exc)
    return fetched


def _estimate_patch_bytes(appid, depot_diffs, proxy_url=None, require_proxy=False):
    """Bytes to download for the changed depots, or None when unknown.

    Per-depot fast path: when a depotcache baseline exists, the Rust
    ``omega_diff`` compressed-byte accounting is preferred; any miss falls
    back per depot to ``estimate_patch_size`` (whole-file uncompressed).
    A depot whose fallback also fails makes the whole estimate ``None``
    (fail-closed, as before).
    """
    new_bytes = _fetch_new_manifest_bytes(
        appid, depot_diffs, proxy_url=proxy_url, require_proxy=require_proxy
    )
    if not new_bytes:
        return None

    depot_keys = {}
    try:
        from managers.depot_key_manager import DepotKeyManager

        depot_keys = DepotKeyManager().get_depot_keys(str(appid)) or {}
    except Exception as e:
        logger.debug(f"[UpdateCheck {appid}] Could not load depot keys for diff estimate: {e}")

    total = 0
    for depot_id, saved_gid, _current_gid in depot_diffs or ():
        did = str(depot_id)
        if did not in new_bytes:
            continue
        new_raw = new_bytes[did]
        old_raw = _read_depotcache_manifest(appid, depot_id, saved_gid)
        depot_total = None
        if old_raw:
            try:
                import tempfile

                from core.omega_query import omega_diff

                kw = {}
                depot_key = depot_keys.get(did)
                if depot_key:
                    kw["depotkey"] = depot_key
                with tempfile.TemporaryDirectory() as tmpdir:
                    old_path = Path(tmpdir) / "old.manifest"
                    new_path = Path(tmpdir) / "new.manifest"
                    old_path.write_bytes(old_raw)
                    new_path.write_bytes(new_raw)
                    res = omega_diff(old_path, new_path, **kw)
                if (
                    res.ok
                    and isinstance(res.data, dict)
                    and type(res.data.get("download_compressed_bytes")) is int
                ):
                    data = res.data
                    chunkless = (
                        data["download_compressed_bytes"] == 0
                        and data.get("download_uncompressed_bytes", 0) == 0
                        and (data.get("files_added", 0) > 0 or data.get("files_modified", 0) > 0)
                        and data.get("total_new_bytes", 0) > 0
                    )
                    if not chunkless:
                        depot_total = int(data["download_compressed_bytes"])
                    else:
                        logger.debug(
                            f"[UpdateCheck {appid}] omega diff depot {depot_id} reported zero "
                            "download bytes for changed files; falling back to estimate_patch_size."
                        )
                else:
                    logger.debug(
                        f"[UpdateCheck {appid}] omega diff miss for depot {depot_id} "
                        f"kind={getattr(res, 'error_kind', None)} "
                        f"detail={getattr(res, 'detail', '')}; falling back to estimate_patch_size."
                    )
            except Exception as e:
                logger.debug(
                    f"[UpdateCheck {appid}] omega diff depot {depot_id} failed: {e}; "
                    "falling back to estimate_patch_size."
                )
        if depot_total is None:
            depot_total = ManifestCheckTask.estimate_patch_size(
                {did: new_raw}, {did: old_raw}
            )
        if depot_total is None:
            return None
        total += depot_total
    return total


def _store_check_diag(appid, diag_meta):
    """Store depot diff data into QSettings for cache metadata assembly."""
    from utils.settings import get_settings
    s = get_settings()
    reason = diag_meta.get("reason", "")
    if reason:
        s.setValue(f"last_check_reason/{appid}", reason)
    diffs = diag_meta.get("depot_diffs", {})
    i = 0
    for depot_id, diff_data in diffs.items():
        val = f"{depot_id}|{diff_data.get('saved', '')}|{diff_data.get('current', '')}"
        s.setValue(f"last_check_depot_diff/{appid}/{i}", val)
        i += 1
    # Clean up any stale entries beyond the current count
    while True:
        stale_key = f"last_check_depot_diff/{appid}/{i}"
        if not s.value(stale_key, "", type=str):
            break
        s.remove(stale_key)
        i += 1


class ManifestCheckTask(QObject):
    """
    Asynchronous task to check game updates by comparing .depot files
    with current Steam API manifest data without updating the database.
    """

    # Signals
    game_update_checked = pyqtSignal(str, str, object)  # (appid, update_status, patch_size_bytes|None)
    progress = pyqtSignal(int, int)  # (current, total)
    batch_progress = pyqtSignal(int, int)  # (current_batch, total_batches)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)  # (Exception, message, traceback)

    def __init__(self, games_list, trigger: str = "AUTO_TIMER", estimate_patch: bool = False):
        """
        Args:
            games_list: List of game dictionaries to check
            trigger: Trigger source ('USER_MANUAL', 'AUTO_TIMER', 'BOOT_CHECK', 'USER_SINGLE')
            estimate_patch: Fetch depot manifests to estimate patch download size.
                Opt-in and only used by single-game checks; the full-library
                periodic loops must not pay for extra manifest traffic.
        """
        super().__init__()
        self.games_list = games_list
        self.trigger = trigger
        self.estimate_patch = estimate_patch
        if estimate_patch:
            from utils.kuroko.categories import cdn_requires_route

            self._require_patch_proxy = any(g.get("_require_proxy") for g in games_list) or cdn_requires_route()
        self.patch_size_estimates = {}  # appid -> patch bytes (None when unknown)
        self._is_running = False

    def _estimate_patch(self, appid, depot_diffs):
        if not self._require_patch_proxy:
            return _estimate_patch_bytes(appid, depot_diffs)
        from core.tasks.smart_update_task import acquire_preparation_proxy, release_preparation_proxy

        try:
            proxy, manager, _ = acquire_preparation_proxy(True)
        except RuntimeError:
            logger.info("Skipping patch estimate: required proxy unavailable")
            return None
        try:
            return _estimate_patch_bytes(appid, depot_diffs, proxy_url=proxy, require_proxy=True)
        finally:
            release_preparation_proxy(manager)

    def run(self):
        """Run the update checks asynchronously using batched API calls"""
        logger.info(f"Starting async update check for {len(self.games_list)} games")
        self._is_running = True

        # Resolved lazily here (not at module import) to keep startup light.
        batched_get_product_info = _get_batched_get_product_info()

        try:
            total_games = len(self.games_list)
            checked_games = 0

            # Collect all valid appids
            valid_games = []
            for game in self.games_list:
                # Check if task was stopped
                if not self._is_running:
                    logger.debug("Update check task was stopped, exiting")
                    return

                appid = game.get("appid")

                # Skip invalid appids
                if not appid or appid in ("0", "N/A", "unknown"):
                    logger.debug(f"Skipping update check for invalid appid: {appid}")
                    checked_games += 1
                    self.progress.emit(checked_games, total_games)
                    continue

                valid_games.append(game)

            if not valid_games:
                logger.warning("No valid games to check")
                return

            logger.info(f"Valid games to check: {len(valid_games)}")

            # Read tokens from depot files for token-gated apps
            access_tokens = {}
            additional_appids = set()
            for game in valid_games:
                appid = game.get("appid")
                
                # Check for DLC-only mode state
                is_dlc_mode = False
                try:
                    from utils.settings import get_settings
                    _s = get_settings()
                    is_dlc_mode = _s.value(f"dlc_only_mode/{appid}", False, type=bool)
                except Exception:
                    pass

                depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
                if depot_file.exists():
                    try:
                        content = depot_file.read_text(encoding="utf-8", errors="replace").strip()
                        for line in content.splitlines():
                            line = line.strip()
                            if not line or ":" not in line:
                                continue
                            parts = line.split(":", 2)
                            depot_id = parts[0].strip()
                            # Note: depot_id is a depot of this app, not a standalone appid.
                            # It is already returned in the parent game's depots payload.

                            if len(parts) >= 3 and parts[2].strip():
                                token = parts[2].strip()
                                access_tokens[appid] = token
                                access_tokens[depot_id] = token
                    except OSError:
                        pass

                if is_dlc_mode:
                    # In DLC mode, collect all DLC AppIDs associated with this game:
                    # 1. From cached LUA (matches addappid(...) for dedicated DLC appids)
                    lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
                    if lua_file.exists():
                        try:
                            for m in iter_live_matches(lua_file.read_text(encoding="utf-8", errors="ignore"), r"addappid\(\s*(\d+)"):
                                additional_appids.add(m.group(1))
                        except Exception as e:
                            logger.error(f"Error parsing cached LUA for DLC appids ({appid}): {e}")

                    # 2. From dlc_helpers / .depot file
                    try:
                        from utils.dlc_helpers import get_dlc_only_info
                        for dlc_entry in get_dlc_only_info(appid):
                            additional_appids.add(dlc_entry["dlc_appid"])
                    except Exception as e:
                        logger.error(f"Error collecting DLC appids for {appid}: {e}")

            # Use batched API call for all valid games and any DLC depot IDs
            appid_list = list({game.get("appid") for game in valid_games if game.get("appid")} | additional_appids)
            batch_size = 20
            rate_limit_delay = 0.3

            # Calculate number of batches for progress reporting
            num_batches = (len(appid_list) + batch_size - 1) // batch_size
            logger.info(
                f"Will process {len(appid_list)} appids in {num_batches} batches"
            )

            # 1. Pre-flight connectivity check — abort early if offline to avoid
            #    25 concurrent worker threads all failing with timeout errors, which
            #    wastes ~6s per game × 3 retries = significant UI freeze for large libraries.
            if not _is_network_available():
                logger.warning(
                    "Update check aborted: network is not reachable (pre-flight check failed). "
                    "Skipping API fetch — all games will retain their current update status."
                )
                # Emit cannot_determine only for games whose status is not already known
                # (i.e. don't downgrade update_available to cannot_determine)
                for game in valid_games:
                    appid = game.get("appid")
                    current_status = game.get("update_status", "")
                    if current_status not in ("update_available",):
                        self.game_update_checked.emit(appid, "cannot_determine", None)
                return

            # 2. Check update check provider preference from QSettings (default: steampics)
            settings = get_settings()
            update_provider = settings.value("update_check_api_provider", "auto", type=str)
            batched_results = {}

            if update_provider == "auto":
                # HYBRID DUAL-ENGINE RACE (Option 1):
                # Runs SteamCMD REST API (50 workers) and live Steam PICS in parallel!
                from core.steam_api import batched_fetch_steamcmd_info
                import concurrent.futures

                logger.info(
                    f"Starting Auto (Hybrid) update check for {len(appid_list)} games (SteamCMD + Steam PICS in parallel)..."
                )
                cmd_results = {}
                pics_results = {}

                def _fetch_cmd_job():
                    try:
                        def on_cmd_progress(current_fetched, total_to_fetch):
                            progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                            self.progress.emit(progress_val, total_games)

                        return batched_fetch_steamcmd_info(
                            appid_list,
                            max_workers=50,
                            on_progress=on_cmd_progress,
                        )
                    except Exception as cmd_err:
                        logger.debug(f"Auto-hybrid SteamCMD fetch error: {cmd_err}")
                        return {}

                def _fetch_pics_job():
                    if batched_get_product_info is None:
                        return {}
                    try:
                        from core.steam_api import STEAM_WORKER_STARTUP_TIMEOUT, get_steam_worker
                        _worker = get_steam_worker()
                        _ready = _worker._started_evt.wait(timeout=STEAM_WORKER_STARTUP_TIMEOUT)
                        if not (_ready and getattr(_worker.client, "connected", False) and getattr(_worker.client, "logged_on", False)):
                            logger.debug("Auto-hybrid Steam PICS worker not logged on; relying silently on SteamCMD.")
                            return {}

                        def on_pics_progress(current_fetched, total_to_fetch):
                            progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                            self.progress.emit(progress_val, total_games)

                        return batched_get_product_info(
                            appid_list,
                            access_tokens=access_tokens,
                            batch_size=50,
                            rate_limit_delay=0.15,
                            is_cancelled=lambda: not self._is_running,
                            request_timeout=10,
                            on_progress=on_pics_progress,
                        )
                    except Exception as pics_err:
                        logger.debug(f"Auto-hybrid Steam PICS fetch error: {pics_err}")
                        return {}

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    f_cmd = executor.submit(_fetch_cmd_job)
                    f_pics = executor.submit(_fetch_pics_job)
                    cmd_results = f_cmd.result()
                    pics_results = f_pics.result()

                # Merge with "Highest BuildID Wins" & "PICS Preferred on Tie"
                for aid in appid_list:
                    aid_str = str(aid)
                    c_data = cmd_results.get(aid_str)
                    p_data = pics_results.get(aid_str)

                    if not c_data and not p_data:
                        continue
                    if p_data and not c_data:
                        batched_results[aid_str] = p_data
                        continue
                    if c_data and not p_data:
                        batched_results[aid_str] = c_data
                        continue

                    # Both available: compare build IDs
                    try:
                        c_bid = int(c_data.get("buildid") or 0)
                    except (ValueError, TypeError):
                        c_bid = 0
                    try:
                        p_bid = int(p_data.get("buildid") or 0)
                    except (ValueError, TypeError):
                        p_bid = 0

                    if p_bid > c_bid:
                        batched_results[aid_str] = p_data
                    elif c_bid > p_bid:
                        batched_results[aid_str] = c_data
                    else:
                        # Equal build ID: Prefer PICS because its depot manifests are direct from Valve,
                        # but if PICS has empty depots for an app and CMD has them, use CMD
                        p_depots = p_data.get("depots", {})
                        if not p_depots and c_data.get("depots"):
                            batched_results[aid_str] = c_data
                        else:
                            batched_results[aid_str] = p_data

                logger.info(
                    f"Auto (Hybrid) check resolved {len(batched_results)}/{len(appid_list)} games "
                    f"(SteamCMD: {len(cmd_results)}, Steam PICS: {len(pics_results)})."
                )

            elif update_provider == "steamcmd":
                # Primary: SteamCMD REST API (Fast concurrent HTTP via CDN)
                from core.steam_api import batched_fetch_steamcmd_info
                try:
                    logger.info(f"Starting SteamCMD REST API primary batch check for {len(appid_list)} games...")
                    def on_cmd_progress(current_fetched, total_to_fetch):
                        progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                        self.progress.emit(progress_val, total_games)

                    batched_results = batched_fetch_steamcmd_info(
                        appid_list,
                        max_workers=50,
                        on_progress=on_cmd_progress,
                    )
                except Exception as cmd_err:
                    logger.warning(f"SteamCMD REST API primary batch fetch error: {cmd_err}")
                    batched_results = {}

                # Fallback: Live Steam PICS for any missing or unresolved games
                missing_appids = [aid for aid in appid_list if str(aid) not in batched_results]
                if missing_appids and batched_get_product_info is not None:
                    logger.info(
                        f"{len(missing_appids)} games missing from SteamCMD REST API; falling back to Steam PICS..."
                    )
                    try:
                        pics_results = batched_get_product_info(
                            missing_appids,
                            access_tokens=access_tokens,
                            batch_size=50,
                            rate_limit_delay=0.15,
                            is_cancelled=lambda: not self._is_running,
                            request_timeout=10,
                        )
                        batched_results.update(pics_results)
                    except BaseException as pics_err:
                        if isinstance(pics_err, (KeyboardInterrupt, SystemExit)):
                            raise
                        logger.error(f"PICS fallback error in update check: {pics_err}")
            else:
                # Primary: Live Steam PICS client (Direct from Valve, authoritative, zero stale cache)
                if batched_get_product_info is not None:
                    _worker_ok = False
                    try:
                        from core.steam_api import STEAM_WORKER_STARTUP_TIMEOUT, get_steam_worker
                        _worker = get_steam_worker()
                        _ready = _worker._started_evt.wait(timeout=STEAM_WORKER_STARTUP_TIMEOUT)
                        _worker_ok = (
                            _ready
                            and _worker.client is not None
                            and getattr(_worker.client, "connected", False)
                            and getattr(_worker.client, "logged_on", False)
                        )
                        if _worker_ok:
                            logger.info("Steam PICS worker pre-warmed and logged on — starting batch check.")
                        else:
                            logger.debug(
                                "Steam PICS worker not logged on; seamlessly falling back to SteamCMD REST API."
                            )
                    except Exception as _pw_err:
                        logger.debug(f"Steam PICS worker pre-warm failed: {_pw_err}")
                        _worker_ok = False

                    if _worker_ok:
                        try:
                            logger.info(f"Starting live Steam PICS primary batch check for {len(appid_list)} games...")
                            def on_pics_progress(current_fetched, total_to_fetch):
                                progress_val = min(total_games, int(current_fetched * total_games / max(1, total_to_fetch)))
                                self.progress.emit(progress_val, total_games)

                            batched_results = batched_get_product_info(
                                appid_list,
                                access_tokens=access_tokens,
                                batch_size=50,
                                rate_limit_delay=0.15,
                                is_cancelled=lambda: not self._is_running,
                                request_timeout=10,
                                on_progress=on_pics_progress,
                            )
                        except BaseException as pics_err:
                            if isinstance(pics_err, (KeyboardInterrupt, SystemExit)):
                                raise
                            logger.debug(f"Steam PICS batch fetch error: {pics_err}")
                            batched_results = {}

                # Robust Fallback: SteamCMD REST API for any missing, unresolved, or failed games
                missing_appids = [aid for aid in appid_list if str(aid) not in batched_results]
                if missing_appids and self._is_running:
                    from core.steam_api import batched_fetch_steamcmd_info
                    logger.debug(
                        f"{len(missing_appids)}/{len(appid_list)} games missing or failed from Steam PICS; "
                        "silently falling back to SteamCMD REST API..."
                    )
                    try:
                        def on_cmd_fallback_progress(current_fetched, total_to_fetch):
                            already_done = len(appid_list) - len(missing_appids)
                            current_total = already_done + current_fetched
                            progress_val = min(total_games, int(current_total * total_games / max(1, len(appid_list))))
                            self.progress.emit(progress_val, total_games)

                        cmd_results = batched_fetch_steamcmd_info(
                            missing_appids,
                            max_workers=50,
                            on_progress=on_cmd_fallback_progress,
                        )
                        batched_results.update(cmd_results)
                    except Exception as cmd_fallback_err:
                        logger.debug(f"SteamCMD REST API fallback error: {cmd_fallback_err}")

            if not self._is_running:
                logger.debug("Update check task was stopped after batched fetch")
                return

            # Process each game with the batched results
            up_to_date_count = 0
            update_available_count = 0
            cannot_determine_count = 0
            update_games_list = []

            for game in valid_games:
                # Check if task was stopped
                if not self._is_running:
                    break

                appid = game.get("appid")

                try:
                    # Use batched results to determine update status
                    update_status, depot_diffs = self._check_game_update_with_batched_data(
                        game, batched_results
                    )
                    # Estimate download size only for the opt-in single-game path.
                    patch_size = None
                    if self.estimate_patch and update_status == "update_available":
                        patch_size = self._estimate_patch(appid, depot_diffs)
                    if patch_size is not None:
                        self.patch_size_estimates[str(appid)] = patch_size
                    # Emit signal with results
                    self.game_update_checked.emit(appid, update_status, patch_size)

                    if update_status == "update_available":
                        update_available_count += 1
                        g_name = game.get("name") or game.get("clean_name") or str(appid)
                        update_games_list.append(g_name)
                    elif update_status in ("up_to_date", "at0m"):
                        up_to_date_count += 1
                    else:
                        cannot_determine_count += 1

                except Exception as e:
                    logger.error(f"Error checking update for game {appid}: {e}")
                    self.error.emit((type(e), str(e), traceback.format_exc()))
                    self.game_update_checked.emit(appid, "cannot_determine", None)
                    cannot_determine_count += 1

                checked_games += 1
                self.progress.emit(checked_games, total_games)

            logger.info("Async update check complete")

        finally:
            self.completed.emit()

    @staticmethod
    def estimate_patch_size(new_manifest_bytes_by_depot, old_manifest_bytes_by_depot):
        """Estimate download size of a pending patch from depot manifests.

        Sums the size of every file in the NEW manifest whose content differs
        from the OLD one (new, changed hash/size, or deleted-then-readded).
        Identical manifests return 0. Any unparseable manifest makes the
        estimate unavailable (None) rather than lying about size.

        Note: this is the uncompressed on-disk patch estimate; actual wire
        bytes differ (chunk compression, chunking and CDN dedup).

        Returns:
            int | None: bytes to download, or None when it cannot be estimated.
        """
        from steam.core.manifest import DepotManifest

        def _load(raw):
            if not raw:
                return None
            try:
                return DepotManifest(raw)
            except Exception:
                return None

        total = 0
        try:
            for depot_id, new_raw in (new_manifest_bytes_by_depot or {}).items():
                new_manifest = _load(new_raw)
                if new_manifest is None or new_manifest.filenames_encrypted:
                    return None
                old_raw = (old_manifest_bytes_by_depot or {}).get(depot_id)
                old_manifest = _load(old_raw) if old_raw else None
                if old_raw and old_manifest is None:
                    return None  # unparseable baseline: size would be a guess
                old_files = {}
                if old_manifest is not None and not old_manifest.filenames_encrypted:
                    for f in old_manifest.iter_files():
                        if not f.is_file:
                            continue
                        old_files[f.filename_raw] = (f.sha_content, f.size)
                for f in new_manifest.iter_files():
                    if not f.is_file:
                        continue
                    signature = (f.sha_content, f.size)
                    if old_files.get(f.filename_raw) != signature:
                        total += int(f.size or 0)
            return total
        except Exception as e:
            logger.debug(f"[UpdateCheck] Patch size estimate failed: {e}")
            return None

    @staticmethod
    def _check_game_update_with_batched_data(game_data, batched_results):
        """
        Check if a game has an update available using pre-fetched batched data.

        This method uses the results from a batched API call to determine if a game
        has an update, comparing the saved manifest ID with the current manifest ID on the
        branch the user has selected for the game (selected_branch/{appid}, default public).

        Args:
            game_data: Dictionary containing game information
            batched_results: Dict mapping appid -> product_info from batched_get_product_info()

        Returns:
            tuple: (status, depot_diffs) where status is a constant
                ('update_available', 'up_to_date', 'cannot_determine', ...) and
                depot_diffs is a list of (depot_id, saved_gid, current_gid) for
                depots whose manifest changed (empty unless update_available).
        """
        appid = game_data.get("appid")

        # Skip if no valid appid
        if not appid or appid in ("0", "N/A", "unknown"):
            logger.info(f"[UpdateCheck] Cannot determine status: Invalid/missing AppID '{appid}' in game_data")
            return "cannot_determine", []

        # Pinned build bypass: If game is pinned to a specific build, ignore updates and treat as up-to-date
        settings = get_settings()
        if settings.value(f"pin_build/{appid}", False, type=bool):
            logger.info(f"[UpdateCheck {appid}] Game build is pinned. Ignoring updates. Status: up_to_date.")
            return "up_to_date", []

        # Standalone custom-folder games bypass: files are not managed via Steam manifests or ACF
        from utils.game_modes import is_accela_managed, is_atom_managed, is_standalone_game
        if is_standalone_game(game_data):
            logger.info(f"[UpdateCheck {appid}] Standalone custom-folder game. Updates are not managed via Steam manifests. Status: standalone.")
            return "standalone", []

        # AT0-M / Vapor / Plugin games bypass: Steam manages file and manifest updates natively.
        # ASSella only checks for the addition of new depots, which is handled exclusively by At0mUpdateChecker.
        is_accela = is_accela_managed(game_data)
        is_atom = (not is_accela) and (
            is_atom_managed(game_data)
            or game_data.get("update_status") in ("vapor", "at0m", "at0-m")
        )
        if is_atom:
            logger.info(f"[UpdateCheck {appid}] AT0-M/Plugin game bypass. Steam manages updates natively. Status: at0m.")
            return "at0m", []

        # DLC-Only mode: the normal .depot file comparison below handles this correctly.
        # It reads all DLC depot IDs from {appid}.depot and looks each one up across ALL
        # entries in batched_results (including DLC appids fetched via additional_appids
        # in run()), so no special branch is needed here.

        # Read saved manifest ID from depot file
        depots_dir = Path(get_base_path()) / "depots"
        depot_file = depots_dir / f"{appid}.depot"

        saved_depots = {}
        if depot_file.exists() and depot_file.stat().st_size > 0:
            try:
                with open(depot_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or ":" not in line:
                            continue
                        parts = line.split(":", 2)
                        depot_id = parts[0].strip()
                        manifest_id = parts[1].strip()
                        saved_depots[depot_id] = manifest_id
            except Exception as e:
                logger.error(f"[UpdateCheck {appid}] Error reading depot file {depot_file}: {e}")

        # Self-healing fallback: If depot file is missing or empty, recover from installed files
        if not saved_depots:
            saved_depots = ManifestCheckTask._recover_saved_depots(appid, game_data, depot_file)

        if not saved_depots:
            logger.info(f"[UpdateCheck {appid}] Cannot determine status: Local depot file ({depot_file}) is missing/empty and could not be recovered")
            return "cannot_determine", []

        # Reconcile the depot file against what is actually installed, so a depot
        # from an older selection or a pre-update manifest id cannot be compared
        # against Steam forever.
        saved_depots, depot_file_needs_sync = reconcile_saved_depots(
            saved_depots, game_data.get("install_path")
        )
        if depot_file_needs_sync and depot_file:
            try:
                write_depot_file(depot_file, saved_depots)
                logger.info(f"[UpdateCheck {appid}] Synchronized depot file with active selection and manifests: {list(saved_depots.keys())}")
            except OSError as sync_err:
                logger.debug(f"[UpdateCheck {appid}] Could not sync updated depot file: {sync_err}")

        # Compare manifest IDs for each saved depot
        try:
            any_update_available = False
            all_cannot_determine = True
            reasons = []
            _depot_diffs = []  # (depot_id, saved_manifest, current_manifest)

            # Read Steam API data
            steam_client_data = batched_results.get(appid, {})
            from utils.dlc_helpers import is_dlc_only_mode
            is_dlc_mode = is_dlc_only_mode(appid)

            # Resolve branch and build IDs for diagnostic logging only.
            # The depot manifest comparison below is the authoritative update signal.
            # Branch build IDs can increment for metadata-only pushes that don't
            # change depot content, so we never short-circuit on build ID alone.
            settings = get_settings()
            from core.morrenus_api import get_selected_branch
            selected_branch = get_selected_branch(appid)
            branch_info = steam_client_data.get("branches", {}).get(selected_branch, {})
            branch_buildid = str(branch_info.get("buildid", "")) if isinstance(branch_info, dict) else ""
            
            settings = get_settings()
            installed_branch = settings.value(f"installed_branch/{appid}", "public", type=str)
            from utils.build_identity import read_installed_build

            installed_bid = read_installed_build(appid, branch=selected_branch, settings=settings)

            local_buildid = str(game_data.get("buildid") or "")
            effective_local_bid = installed_bid if (installed_branch == selected_branch and installed_bid) else local_buildid

            branch_bid_changed = False
            if branch_buildid and effective_local_bid and effective_local_bid not in ("", "0", "Unknown"):
                try:
                    branch_bid_changed = int(branch_buildid) > int(effective_local_bid)
                except (ValueError, TypeError):
                    branch_bid_changed = branch_buildid != effective_local_bid

            if branch_bid_changed:
                logger.info(
                    f"[UpdateCheck {appid}] Branch '{selected_branch}' build ID changed "
                    f"(local={effective_local_bid}, branch={branch_buildid}) — "
                    "checking depot manifests for actual content changes"
                )

            # Guard against stale API mirrors / lagging CDN caches offering older builds:
            # On Steam, build IDs are strictly sequential and monotonically increasing.
            # If the remote API build ID is strictly lower than the local installed build ID,
            # the API is returning stale/older data (or local install is newer).
            # We must NOT declare an update, which would downgrade the game!
            if not is_dlc_mode and branch_buildid and effective_local_bid and effective_local_bid not in ("", "0", "Unknown"):
                try:
                    if int(branch_buildid) < int(effective_local_bid):
                        logger.info(
                            f"[UpdateCheck {appid}] API build ID ({branch_buildid}) is older than local build ID ({effective_local_bid}) "
                            f"on branch '{selected_branch}'. Upstream API mirror may be stale; ignoring downgrade trigger. Status: up_to_date."
                        )
                        diag_meta = {
                            "branch": selected_branch,
                            "branch_buildid": branch_buildid,
                            "local_buildid": effective_local_bid,
                            "reason": "local_build_newer_than_api",
                        }
                        _store_check_diag(appid, diag_meta)
                        return "up_to_date", []
                except (ValueError, TypeError):
                    pass

            # Persist build ID info so cache can record diagnostic data
            settings.setValue(f"last_checked_branch_buildid/{appid}", branch_buildid)
            settings.setValue(f"last_checked_local_buildid/{appid}", effective_local_bid or local_buildid)
            settings.setValue(f"last_checked_branch/{appid}", selected_branch)

            if not steam_client_data:
                # If remote lookup failed/unavailable, preserve previously known valid status if available
                current_status = game_data.get("update_status", "")
                if current_status in ("up_to_date", "update_available"):
                    logger.info(
                        f"[UpdateCheck {appid}] AppID {appid} not found in remote API response; preserving existing status '{current_status}'"
                    )
                    return current_status, []

                logger.info(
                    f"[UpdateCheck {appid}] Cannot determine status: AppID {appid} was not returned in remote Steam API results payload"
                )
                return "cannot_determine", []


            for saved_depot_id, saved_manifest_id in saved_depots.items():
                try:
                    # 1. Try in base game depots
                    depots = steam_client_data.get("depots", {})
                    # Depots owned by the base app must resolve on the selected branch;
                    # depots that live in a DLC app (hasdepotsindlc) usually only carry
                    # a "public" entry, so those may fall back to it.
                    in_base_app = bool(depots) and saved_depot_id in depots

                    # 2. Try in DLC depots
                    if saved_depot_id not in depots:
                        for app_info in batched_results.values():
                            if isinstance(app_info, dict):
                                dlc_depots = app_info.get("depots", {})
                                if saved_depot_id in dlc_depots:
                                    depots = dlc_depots
                                    break

                    # 2b. If still not in depots and base game listed DLCs (hasdepotsindlc), fetch DLC AppIDs live
                    if saved_depot_id not in depots:
                        dlc_list_str = steam_client_data.get("listofdlc", "")
                        if dlc_list_str:
                            try:
                                dlc_ids = [int(x) for x in dlc_list_str.split(",") if x.strip()]
                                if dlc_ids:
                                    res_dlc = None
                                    try:
                                        from core.steam_api import _execute_pics_product_info, get_steam_worker
                                        worker = get_steam_worker()
                                        if getattr(worker.client, "connected", False) and getattr(worker.client, "logged_on", False):
                                            res_dlc = _execute_pics_product_info(worker, dlc_ids, timeout=10)
                                    except Exception:
                                        res_dlc = None

                                    if not res_dlc:
                                        try:
                                            from core.steam_api import batched_fetch_steamcmd_info
                                            cmd_dlc_results = batched_fetch_steamcmd_info([str(x) for x in dlc_ids])
                                            for d_app_id, d_app in cmd_dlc_results.items():
                                                if isinstance(d_app, dict):
                                                    d_depots = d_app.get("depots", {})
                                                    batched_results[str(d_app_id)] = {"depots": d_depots}
                                                    if saved_depot_id in d_depots or str(saved_depot_id) in d_depots:
                                                        depots = d_depots
                                                        break
                                        except Exception as cmd_dlc_err:
                                            logger.debug(f"[UpdateCheck {appid}] SteamCMD DLC lookup error: {cmd_dlc_err}")
                                    elif res_dlc and isinstance(res_dlc, dict):
                                        for d_app_id, d_app in res_dlc.get("apps", {}).items():
                                            if isinstance(d_app, dict):
                                                d_depots = d_app.get("depots", {})
                                                batched_results[str(d_app_id)] = {"depots": d_depots}
                                                if saved_depot_id in d_depots or str(saved_depot_id) in d_depots:
                                                    depots = d_depots
                                                    break
                            except Exception as dlc_fetch_err:
                                logger.debug(f"[UpdateCheck {appid}] Live listofdlc lookup error for depot {saved_depot_id}: {dlc_fetch_err}")

                    current_manifest_id = None
                    if depots and saved_depot_id in depots:
                        depot_info = depots[saved_depot_id]
                        current_manifest_id = resolve_branch_manifest_gid(
                            depot_info, selected_branch, allow_public_fallback=not in_base_app
                        )
                        if not current_manifest_id and in_base_app and selected_branch != "public":
                            # The depot has no manifest on this branch, i.e. it is not part of
                            # the branch's build. Comparing it against the public GID would
                            # produce a false "update available" that pulls the public build.
                            reason_msg = (
                                f"Depot {saved_depot_id} has no manifest on branch '{selected_branch}' "
                                f"(not part of this branch's build); skipping"
                            )
                            reasons.append(reason_msg)
                            logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                            continue

                    # 3. Fallback: Parse from cached Hubcap LUA file.
                    #    IMPORTANT: Only use if the LUA cache is fresh enough (≤7 days).
                    #    A stale LUA from a previous successful fetch could contain an old
                    #    manifest GID that no longer matches the .depot file, causing a
                    #    false-positive update_available when the network is unavailable.
                    if not current_manifest_id:
                        lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
                        if lua_file.exists():
                            try:
                                lua_age = time.time() - lua_file.stat().st_mtime
                                if lua_age > _LUA_CACHE_MAX_AGE_SECONDS:
                                    logger.debug(
                                        f"[UpdateCheck {appid}] Skipping stale LUA cache for depot {saved_depot_id} "
                                        f"(age={lua_age/86400:.1f}d > {_LUA_CACHE_MAX_AGE_SECONDS/86400:.0f}d limit)"
                                    )
                                else:
                                    lua_text = lua_file.read_text(encoding="utf-8", errors="ignore")
                                    pattern = r"setManifestid\(\s*" + re.escape(saved_depot_id) + r'\s*,\s*"([^"]+)"'
                                    m = re.search(pattern, lua_text)
                                    if m:
                                        current_manifest_id = m.group(1).strip()
                                        logger.debug(f"[UpdateCheck {appid}] Resolved manifest for depot {saved_depot_id} from cached LUA: {current_manifest_id}")
                            except Exception as e:
                                logger.error(f"Error parsing cached LUA for depot {saved_depot_id} manifest: {e}")

                    if not current_manifest_id:
                        reason_msg = f"Depot {saved_depot_id} not found in Steam depots payload or cached LUA file"
                        reasons.append(reason_msg)
                        logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                        continue

                    if current_manifest_id:
                        all_cannot_determine = False

                        # Save the latest manifest ID to settings for tracking
                        settings = get_settings()
                        settings.setValue(f"latest_steam_manifest_id/{appid}", current_manifest_id)

                        branch_timeupdated = branch_info.get("timeupdated") if isinstance(branch_info, dict) else None
                        timeupdated = branch_timeupdated or steam_client_data.get("timeupdated")
                        if timeupdated:
                            settings.setValue(f"latest_steam_timeupdated/{appid}", timeupdated)

                        # Compare manifest IDs
                        if saved_manifest_id != current_manifest_id:
                            logger.info(
                                f"[UpdateCheck {appid}] Update available for depot {saved_depot_id} (branch '{selected_branch}'): saved={saved_manifest_id}, current={current_manifest_id}"
                            )
                            any_update_available = True
                            _depot_diffs.append((saved_depot_id, saved_manifest_id, current_manifest_id))
                        else:
                            logger.debug(
                                f"[UpdateCheck {appid}] Depot {saved_depot_id} manifest matches remote ({current_manifest_id})"
                            )
                    else:
                        reason_msg = f"Steam API returned no manifest_id for depot {saved_depot_id} on branch '{selected_branch}'"
                        reasons.append(reason_msg)
                        logger.debug(f"[UpdateCheck {appid}] {reason_msg}")
                    
                except Exception as e:
                    logger.error(f"[UpdateCheck {appid}] Error checking depot {saved_depot_id} update: {e}")

            # Build diagnostic metadata for the result
            diag_meta = {
                "branch": selected_branch,
                "branch_buildid": branch_buildid,
                "local_buildid": effective_local_bid or local_buildid,
            }

            if any_update_available:
                diag_meta["reason"] = "depot_manifest_mismatch"
                diag_meta["depot_diffs"] = {
                    did: {"saved": sv, "current": cv}
                    for did, sv, cv in _depot_diffs
                }
                _store_check_diag(appid, diag_meta)
                return "update_available", list(_depot_diffs)
            if all_cannot_determine:
                diag_meta["reason"] = "no_manifest_resolved"
                logger.info(
                    f"[UpdateCheck {appid}] Update status: cannot_determine. Reason: None of the {len(saved_depots)} saved depot(s) ({list(saved_depots.keys())}) resolved to a manifest ID on branch '{selected_branch}' from Steam API data. Details: {'; '.join(reasons)}"
                )
                return "cannot_determine", []
            diag_meta["reason"] = "manifests_match"
            if branch_buildid:
                from utils.build_identity import stamp_installed_build

                settings = get_settings()
                stamp_installed_build(appid, branch_buildid, branch=selected_branch, settings=settings)
                game_data["buildid"] = branch_buildid

                # Synchronize metadata.json in game directory if present so local metadata doesn't stay stale
                install_path = game_data.get("install_path")
                if install_path:
                    meta_json_path = Path(install_path) / ".DepotDownloader" / "metadata.json"
                    if meta_json_path.exists():
                        try:
                            m_dict = json.loads(meta_json_path.read_text(encoding="utf-8"))
                            if str(m_dict.get("buildid")) != str(branch_buildid):
                                m_dict["buildid"] = str(branch_buildid)
                                m_dict["schema_version"] = m_dict.get("schema_version", 1)
                                tmp_p = meta_json_path.with_suffix(f".json.tmp.{os.getpid()}")
                                with open(tmp_p, "w", encoding="utf-8") as tf:
                                    json.dump(m_dict, tf, indent=4)
                                    tf.flush()
                                    os.fsync(tf.fileno())
                                os.replace(tmp_p, meta_json_path)
                        except Exception as meta_err:
                            logger.debug(f"[UpdateCheck {appid}] Could not update metadata.json buildid: {meta_err}")

            logger.info(
                f"[UpdateCheck {appid}] All installed depot manifests match remote ({list(saved_depots.keys())}). Status: up_to_date."
            )
            _store_check_diag(appid, diag_meta)
            return "up_to_date", []

        except Exception as e:
            logger.error(f"[UpdateCheck {appid}] Exception checking for updates: {e}")
            return "cannot_determine", []

    @staticmethod
    def _get_depot_latest_manifest(depot_id: str, appid: str, batched_results: dict) -> str:
        # 1. Try in base game depots
        base_depots = batched_results.get(appid, {}).get("depots", {})
        if depot_id in base_depots:
            m = base_depots[depot_id].get("manifest_id")
            if not m:
                m = base_depots[depot_id].get("manifests", {}).get("public", {}).get("gid")
            if m:
                return str(m)

        # 2. Try in all loaded appids in batched_results
        for app_info in batched_results.values():
            if isinstance(app_info, dict):
                dlc_depots = app_info.get("depots", {})
                if depot_id in dlc_depots:
                    m = dlc_depots[depot_id].get("manifest_id")
                    if not m:
                        m = dlc_depots[depot_id].get("manifests", {}).get("public", {}).get("gid")
                    if m:
                        return str(m)

        # 3. Fallback: Parse from cached Hubcap LUA file
        lua_file = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
        if lua_file.exists():
            try:
                lua_text = lua_file.read_text(encoding="utf-8", errors="ignore")
                pattern = r"setManifestid\(\s*" + re.escape(depot_id) + r'\s*,\s*"([^"]+)"'
                m = re.search(pattern, lua_text)
                if m:
                    latest_manifest = m.group(1).strip()
                    logger.debug(f"[DLC Update Check] Resolved latest manifest for depot {depot_id} from cached LUA: {latest_manifest}")
                    return latest_manifest
            except Exception as e:
                logger.error(f"Error parsing cached LUA for depot {depot_id} manifest: {e}")

        return None

    @staticmethod
    def _get_installed_depot_manifest(depot_id: str, game_data: dict) -> str:
        return installed_manifest_id(game_data.get("install_path"), str(depot_id))

    @staticmethod
    def _check_dlc_only_update(appid, selected_depot_ids, batched_results, game_data):
        has_changes = False
        any_resolved = False

        for depot_id in selected_depot_ids:
            depot_id_str = str(depot_id)
            latest_manifest = ManifestCheckTask._get_depot_latest_manifest(depot_id_str, appid, batched_results)
            if not latest_manifest:
                continue

            any_resolved = True
            installed_manifest = ManifestCheckTask._get_installed_depot_manifest(depot_id_str, game_data)

            # If we don't have it installed yet, or it matches, it's not a pending update
            if installed_manifest and installed_manifest != latest_manifest:
                logger.info(
                    f"[DLC Only Check] Update available for depot {depot_id_str} "
                    f"of app {appid}: installed={installed_manifest}, latest={latest_manifest}"
                )
                has_changes = True

        if has_changes:
            return "update_available"
        if any_resolved:
            return "up_to_date"
        logger.info(
            f"[UpdateCheck {appid}] [DLC Only] Cannot determine status: None of the selected DLC depots {selected_depot_ids} resolved to a public manifest ID in Steam API data"
        )
        return "cannot_determine"

    @staticmethod
    def _recover_saved_depots(appid: str, game_data: dict, depot_file: Path) -> dict:
        """
        Self-healing helper: If {appid}.depot is missing or empty, attempt to recover
        installed depot manifests from .DepotDownloader directory or appmanifest ACF.
        If successfully recovered, writes the .depot file for future checks.
        """
        recovered = {}
        # 1. Try scanning .DepotDownloader folder in install_path
        install_path = game_data.get("install_path")
        if install_path and os.path.exists(install_path):
            ddm_dir = os.path.join(install_path, ".DepotDownloader")
            if os.path.exists(ddm_dir):
                try:
                    for fname in os.listdir(ddm_dir):
                        if fname.endswith(".manifest") and not fname.endswith(".manifest.sha"):
                            base = fname[:-9]
                            parts = base.split("_", 1)
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                did, mid = parts[0], parts[1]
                                if did not in recovered:
                                    recovered[did] = mid
                                else:
                                    prev_file = os.path.join(ddm_dir, f"{did}_{recovered[did]}.manifest")
                                    curr_file = os.path.join(ddm_dir, fname)
                                    if os.path.exists(curr_file) and os.path.exists(prev_file):
                                        if os.path.getmtime(curr_file) > os.path.getmtime(prev_file):
                                            recovered[did] = mid
                except Exception as e:
                    logger.debug(f"[UpdateCheck {appid}] Error recovering depots from .DepotDownloader: {e}")

        # 2. Try scanning appmanifest ACF InstalledDepots
        if not recovered:
            acf_path = game_data.get("appmanifest_path")
            if not acf_path and appid and appid not in ("0", "N/A", "unknown"):
                try:
                    from core.steam_helpers import get_steam_libraries
                    for lib in get_steam_libraries():
                        cand = Path(lib) / "steamapps" / f"appmanifest_{appid}.acf"
                        if cand.exists():
                            acf_path = str(cand)
                            break
                except Exception as lib_err:
                    logger.debug(f"[UpdateCheck {appid}] Could not discover Steam libraries for ACF: {lib_err}")
                    acf_path = None

            if acf_path and os.path.exists(acf_path):
                try:
                    from utils.steam_acf import parse_acf_file
                    acf_data = parse_acf_file(acf_path)
                    installed_depots = (
                        acf_data.get("AppState", {}).get("InstalledDepots")
                        or acf_data.get("InstalledDepots", {})
                    )
                    if isinstance(installed_depots, dict):
                        for did, dinfo in installed_depots.items():
                            if str(did).isdigit():
                                mid = ""
                                if isinstance(dinfo, dict):
                                    mid = str(dinfo.get("manifest") or dinfo.get("manifest_id") or "").strip()
                                elif isinstance(dinfo, (str, int)):
                                    mid = str(dinfo).strip()
                                if mid and mid.isdigit():
                                    recovered[str(did)] = mid
                except Exception as e:
                    logger.debug(f"[UpdateCheck {appid}] Error recovering depots from ACF: {e}")

        # Filter recovered depots with metadata.json if present
        if recovered and install_path:
            meta_json = Path(install_path) / ".DepotDownloader" / "metadata.json"
            if meta_json.exists():
                try:
                    mdata = json.loads(meta_json.read_text(encoding="utf-8"))
                    sel_list = mdata.get("selected_depots_list")
                    if isinstance(sel_list, list) and sel_list:
                        sel_set = {str(d) for d in sel_list}
                        filtered_recovered = {
                            did: mid for did, mid in recovered.items() if did in sel_set
                        }
                        if filtered_recovered:
                            recovered = filtered_recovered
                except Exception as meta_err:
                    logger.debug(f"[UpdateCheck {appid}] Could not filter recovered depots with metadata.json: {meta_err}")

        # If recovered, write out the .depot file so subsequent checks are fast
        if recovered:
            try:
                depot_file.parent.mkdir(parents=True, exist_ok=True)
                with open(depot_file, "w", encoding="utf-8") as f:
                    for did, mid in sorted(recovered.items(), key=lambda x: int(x[0]) if x[0].isdigit() else x[0]):
                        f.write(f"{did}: {mid}\n")
                logger.info(f"[UpdateCheck {appid}] Successfully self-healed missing depot file with {len(recovered)} depot(s): {recovered}")
            except Exception as e:
                logger.warning(f"[UpdateCheck {appid}] Recovered depots but failed to persist {depot_file}: {e}")

        return recovered

    def stop(self):
        """Stop the task"""
        logger.debug("Stopping manifest check task")
        self._is_running = False
