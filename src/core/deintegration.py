"""De-integration: retire an ACCELA/SLS install without touching game files.

This is the core seam behind "I bought the game". It owns the order in which
external state is retired (SLS config, ACF adoption, EOS proxy, Goldberg
backups, markers, caches) so the UI, ``utils`` and ``managers`` call one
function instead of importing a Qt mixin.

No work happens at import time, and Qt is never imported here.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import shutil
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

#: Human-readable summary of the last wipe, rendered by the caller.
last_wipe_summary: Optional[str] = None

_GOLDBERG_BACKUPS = (
    "steam_api.dll.valve",
    "steam_api64.dll.valve",
    "libsteam_api.so.valve",
    "libsteam_api64.so.valve",
)


class GoldbergRestore:
    """Outcome of restoring original Steam binaries from Goldberg backups."""

    __slots__ = ("restored", "restore_failures", "cleanup_failures")

    def __init__(self, restored, restore_failures, cleanup_failures):
        self.restored = list(restored)
        self.restore_failures = list(restore_failures)
        self.cleanup_failures = list(cleanup_failures)

    @property
    def ok(self) -> bool:
        return not self.restore_failures and not self.cleanup_failures


def is_goldberg_applied(game_dir: str) -> bool:
    """True when a Goldberg backup (``*.valve``) is present in ``game_dir``."""
    if not game_dir or game_dir == "N/A" or not os.path.exists(game_dir):
        return False

    for _root, _dirs, files in os.walk(game_dir):
        for fname in files:
            if fname.lower() in _GOLDBERG_BACKUPS:
                return True
    return False


def restore_goldberg(game_dir: str) -> GoldbergRestore:
    """Restore original binaries and retire Goldberg settings.

    Binaries are swapped with :func:`os.replace` so a failed restore never
    leaves the game without a binary. ``steam_settings`` and
    ``steam_appid.txt`` are only removed from roots whose binaries were all
    restored, keeping a failed restore diagnosable and retryable.
    """
    restored = []
    restore_failures = []
    cleanup_failures = []
    if not game_dir or not os.path.isdir(game_dir):
        return GoldbergRestore(restored, restore_failures, cleanup_failures)

    for root, _dirs, files in os.walk(game_dir):
        backups = [f for f in files if f.lower().endswith((".dll.valve", ".so.valve"))]
        if not backups:
            continue

        root_failed = False
        for fname in backups:
            orig_name = fname[:-6]
            bak_path = os.path.join(root, fname)
            orig_path = os.path.join(root, orig_name)
            try:
                os.replace(bak_path, orig_path)
                restored.append(orig_name)
                logger.info(f"[Deintegration] Restored Goldberg backup {orig_name} in {root}")
            except Exception as r_err:
                root_failed = True
                restore_failures.append(bak_path)
                logger.warning(f"[Deintegration] Failed to restore {bak_path}: {r_err}")

        if root_failed:
            continue

        st_dir = os.path.join(root, "steam_settings")
        if os.path.isdir(st_dir):
            try:
                shutil.rmtree(st_dir)
            except Exception as e:
                cleanup_failures.append(st_dir)
                logger.warning(f"[Deintegration] Could not remove {st_dir}: {e}")
        aid_txt = os.path.join(root, "steam_appid.txt")
        if os.path.exists(aid_txt):
            try:
                os.remove(aid_txt)
            except Exception as e:
                cleanup_failures.append(aid_txt)
                logger.warning(f"[Deintegration] Could not remove {aid_txt}: {e}")

    return GoldbergRestore(restored, restore_failures, cleanup_failures)


def wipe_sls_only(game_data: dict) -> Tuple[bool, Optional[str]]:
    """Retire ACCELA/SLS ownership while preserving the installed game.

    Returns ``(ok, error)``. Sets :data:`last_wipe_summary` for the caller to
    render; the game directory, saves, achievements and Proton prefix are
    never deleted.
    """
    global last_wipe_summary

    appid = str(game_data.get("appid", "")).strip()
    install_path = game_data.get("install_path", "")
    errors = []

    if not install_path or not os.path.exists(install_path):
        try:
            from utils.plugin_games import get_atom_game_install_info

            atom_info = get_atom_game_install_info(appid)
            if atom_info:
                install_path = atom_info.get("common_path") or atom_info.get("install_path") or ""
        except Exception as e:
            logger.debug(f"Could not resolve AT0-M install info in wipe_sls_only: {e}")

    # 1. Discover all associated DLC AppIDs and Depot IDs
    target_ids = {appid} if appid and appid not in ("0", "N/A", "unknown") else set()
    dlc_ids = set()
    depot_ids = set()

    try:
        from utils.yaml_config_manager import get_user_config_path, get_dlc_data

        cfg_p = get_user_config_path()
        if cfg_p.exists() and appid:
            sls_dlcs = get_dlc_data(cfg_p, appid)
            if sls_dlcs:
                for d_id in sls_dlcs.keys():
                    if str(d_id).strip().isdigit():
                        dlc_ids.add(str(d_id).strip())
    except Exception as e:
        logger.debug(f"Could not read DlcData for AppID {appid}: {e}")

    try:
        from utils.dlc_helpers import get_all_dlcs_for_app

        known_dlcs = get_all_dlcs_for_app(appid, game_data, allow_network=True)
        if known_dlcs:
            for d_entry in known_dlcs:
                did = str(d_entry.get("dlc_appid", "")).strip()
                if did.isdigit():
                    dlc_ids.add(did)
    except Exception as e:
        logger.debug(f"Could not fetch known DLCs for AppID {appid}: {e}")

    try:
        from utils.helpers import get_base_path

        depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
        if depot_file.exists():
            for line in depot_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split(":")
                if parts and parts[0].strip().isdigit():
                    depot_ids.add(parts[0].strip())
    except Exception as e:
        logger.debug(f"Could not read depot IDs from {appid}.depot: {e}")

    target_ids.update(dlc_ids)
    target_ids.update(depot_ids)
    target_ids.discard("")
    target_ids.discard("0")
    target_ids.discard("N/A")
    target_ids.discard("unknown")

    # 2. SLSsteam config cleanups
    try:
        from utils.yaml_config_manager import (
            _remove_entry_from_section,
            get_user_config_path,
            remove_additional_app,
            remove_app_token,
            remove_dlc_data,
            remove_fake_app_id,
            remove_launch_option,
        )

        config_path = get_user_config_path()
        if config_path.exists():
            for tid in target_ids:
                remove_additional_app(config_path, tid)
                remove_fake_app_id(config_path, tid)
                remove_app_token(config_path, tid)
                remove_launch_option(config_path, tid)

            if appid:
                remove_dlc_data(config_path, appid)

            for sec in (
                "GameTitles",
                "ManifestIds",
                "DepotBlacklist",
                "CDKeys",
                "FakeOffline",
                "SubscriptionTimestamps",
                "DenuvoGames",
            ):
                for tid in target_ids:
                    pattern = re.compile(
                        rf"^[ \t]*['\"]?{re.escape(str(tid))}['\"]?[ \t]*(?::|$)[\s\S]*?$",
                        re.MULTILINE,
                    )
                    _remove_entry_from_section(
                        config_path,
                        sec,
                        pattern,
                        f"Removed {tid} from {sec}",
                        f"Failed to remove {tid} from {sec}: {{e}}",
                    )

            logger.info(
                f"I bought the game: Removed AppID {appid} and related IDs {target_ids} from SLS config"
            )

        # Unregister from AT0-M plugin library
        if appid and appid not in ("0", "N/A", "unknown"):
            try:
                from utils.plugin_games import unregister_plugin_game

                unregister_plugin_game(appid)
            except Exception as e:
                logger.debug(f"Failed to unregister plugin game {appid} in wipe_sls_only: {e}")

        # Notify SLSsteam of config updates without dispatching uninstall commands to Steam client
        try:
            from utils.sls_bridge import SLSBridge

            SLSBridge.notify_reload()
        except Exception as notify_err:
            logger.debug(f"SLS reload notification error in wipe_sls_only: {notify_err}")
    except Exception as e:
        logger.error(f"Error cleaning SLS config for {appid}: {e}", exc_info=True)
        errors.append(f"SLS config: {e}")

    # Prime existing appmanifest ACF file for Steam native adoption if present
    acf_adopted = False
    if appid and appid not in ("0", "N/A", "unknown"):
        try:
            from core.steam_helpers import get_steam_libraries
            from utils.steam_acf import set_acf_state_flags

            libs = get_steam_libraries() or []
            lib_p = game_data.get("library_path")
            if lib_p and lib_p not in libs:
                libs.append(lib_p)
            for lib in libs:
                acf_path = Path(lib) / "steamapps" / f"appmanifest_{appid}.acf"
                if acf_path.is_file():
                    set_acf_state_flags(acf_path, 6)
                    acf_adopted = True
                    logger.info(f"I bought the game: Set StateFlags=6 on {acf_path} for Steam adoption")
        except Exception as acf_err:
            logger.debug(f"Failed to prime ACF for {appid} in wipe_sls_only: {acf_err}")

    # On Windows, clean GreenLuma AppList files if wrapper mode is enabled
    if platform.system() == "Windows" and appid and appid.isdigit():
        try:
            from utils.yaml_config_manager import is_greenluma_wrapper_mode_enabled

            if is_greenluma_wrapper_mode_enabled():
                from core.steam_helpers import find_steam_install

                steam_path = find_steam_install()
                if steam_path:
                    app_list_dir = os.path.join(steam_path, "AppList")
                    if os.path.isdir(app_list_dir):
                        for fname in os.listdir(app_list_dir):
                            if fname.endswith(".txt"):
                                fpath = os.path.join(app_list_dir, fname)
                                try:
                                    with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                                        c = f.read().strip()
                                    if c in target_ids:
                                        os.remove(fpath)
                                        logger.info(f"I bought the game: Removed GreenLuma AppList file {fpath}")
                                except Exception as f_err:
                                    logger.debug(f"Failed removing GreenLuma file {fpath}: {f_err}")
        except Exception as gl_err:
            logger.debug(f"GreenLuma AppList cleanup failed in wipe_sls_only: {gl_err}")

    # 3. Restore original EOS binaries and remove EOS proxy (if applied)
    if install_path and os.path.isdir(install_path):
        try:
            from utils.eos_detector import EOSDetector

            status = EOSDetector.get_proxy_status(install_path)
            if status in ("active", "stale"):
                EOSDetector.remove_proxy(install_path)
                logger.info(f"I bought the game: Removed EOS proxy and restored original DLL in {install_path}")
        except Exception as e:
            logger.error(f"Error removing EOS proxy for {appid}: {e}", exc_info=True)
            errors.append(f"EOS proxy: {e}")

    # 4. Restore Goldberg emulator backups (if applied)
    if install_path and os.path.isdir(install_path) and is_goldberg_applied(install_path):
        try:
            result = restore_goldberg(install_path)
            if not result.ok:
                detail = len(result.restore_failures)
                errors.append(f"Goldberg restore: {detail} backup(s) could not be restored")
        except Exception as gb_err:
            logger.error(f"Error restoring Goldberg backups for {appid}: {gb_err}")
            errors.append(f"Goldberg restore: {gb_err}")

    # 5. Remove .DepotDownloader, .assella and legacy marker folders (leave game files intact)
    if install_path and os.path.isdir(install_path):
        for marker_name in (".assella", ".ASSELLA", ".DepotDownloader", ".ACCELA", ".accela"):
            marker_path = os.path.join(install_path, marker_name)
            if os.path.exists(marker_path):
                try:
                    if os.path.isdir(marker_path):
                        shutil.rmtree(marker_path)
                    else:
                        os.remove(marker_path)
                    logger.info(f"I bought the game: Removed {marker_name} from {install_path}")
                except Exception as e:
                    logger.error(f"Error removing {marker_name}: {e}")
                    errors.append(f"{marker_name}: {e}")

    # 6. Remove .depot tracking file and custom depot definitions
    try:
        from utils.helpers import get_base_path

        depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
        if depot_file.exists():
            depot_file.unlink()
            logger.info(f"I bought the game: Removed depot file {depot_file}")
        custom_depot = Path(get_base_path()) / "depots" / f"{appid}_custom.json"
        if custom_depot.exists():
            custom_depot.unlink()
    except Exception as e:
        logger.error(f"Error removing depot files for {appid}: {e}")
        errors.append(f".depot tracking: {e}")

    # 7. Clear QSettings branch, build, and manifest cache keys
    try:
        from utils.build_identity import clear_installed_build
        from utils.settings import get_settings

        settings = get_settings()
        for tid in target_ids:
            for key in (
                f"manifest_is_fresh/{tid}",
                f"fetched_manifest_id/{tid}",
                f"latest_steam_manifest_id/{tid}",
                f"installed_branch/{tid}",
                f"selected_branch/{tid}",
                f"fetched_buildid/{tid}",
                f"pin_build/{tid}",
                f"exclude_from_update_all/{tid}",
                f"auto_update_manifest/{tid}",
                f"dlc_only_mode/{tid}",
                f"depot_selection/{tid}",
            ):
                settings.remove(key)
            clear_installed_build(tid, settings=settings)
    except Exception as _set_err:
        logger.debug(f"Failed to clear settings keys for appid {appid}: {_set_err}")

    # 8. Clear update status cache for the game and its target IDs
    try:
        from utils.update_status_cache import get_update_status_cache

        usc = get_update_status_cache()
        for tid in target_ids:
            usc.clear_status(str(tid))
        usc.save()
    except Exception as _usc_err:
        logger.debug(f"Failed to clear update status cache in wipe_sls_only: {_usc_err}")

    compatdata_path = None
    if platform.system() == "Linux" and appid and appid not in ("0", "N/A", "unknown"):
        try:
            from core.steam_helpers import get_steam_libraries

            for lib in get_steam_libraries() or []:
                cp = os.path.join(lib, "steamapps", "compatdata", appid)
                if os.path.exists(cp):
                    compatdata_path = cp
                    break
        except Exception as e:
            logger.debug(f"Error checking compatdata in wipe_sls_only: {e}")

    summary_lines = [
        f"Cleaned integrations for '{game_data.get('game_name', appid)}'.",
        "",
        "[Cleaned]",
        "• SLSsteam configuration entries",
        "• AT0-M plugin library registration",
        "• ASSella & DepotDownloader markers",
        f"• Depot tracking metadata ({appid}.depot)",
    ]
    if platform.system() == "Windows":
        summary_lines.append("• GreenLuma AppList entries (if present)")
    summary_lines.extend([
        "",
        "[Preserved & Adopted]",
        f"• Game directory: {install_path or 'Intact'} (100% intact)",
    ])
    if acf_adopted:
        summary_lines.append("• Steam app manifest: Primed for native verification (StateFlags=6)")
    else:
        summary_lines.append("• Steam app manifest: Steam will discover existing files upon install")
    if compatdata_path:
        summary_lines.append(f"• Proton prefix (Windows saves): {compatdata_path} (intact)")
    else:
        summary_lines.append("• Proton prefix: Intact / not modified")
    summary_lines.extend([
        "• Local & Steam Cloud saves (intact)",
        "",
        "Please restart Steam so your legitimate purchase can verify and adopt the installed files.",
    ])
    last_wipe_summary = "\n".join(summary_lines)

    if errors:
        return False, "; ".join(errors)
    return True, None