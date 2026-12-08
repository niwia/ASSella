"""Headless depot metadata resolution for native Steam handoff and downloads.

This module owns the cache/provider/DepotKeyManager merge that used to live
inside ``NativeSteamDownloadTask``. It has no Qt or task lifecycle dependency so
handoff and compatibility checks can call it without constructing a QObject.
"""

from __future__ import annotations

import logging
import os
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Tuple

logger = logging.getLogger(__name__)


def fetch_depot_metadata(
    game_data: Dict[str, Any],
    appid: str,
    force_refresh: bool = False,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Fetch depot decryption keys, DLC info, and manifest GIDs.

    The local Lua cache is preferred, but not forever: a stale cache is
    refreshed after 24 hours, and callers can force a provider refresh when a
    selected depot is missing a key.

    ``game_data`` is enriched in place with names, keys, DLCs, and tokens,
    matching the historical task helper behaviour.
    """
    depot_keys: Dict[str, str] = {}
    manifest_gids: Dict[str, str] = {}
    appid_str = str(appid).strip()

    from utils.helpers import get_base_path
    from core.tasks.process_zip_task import ProcessZipTask
    from managers.depot_key_manager import DepotKeyManager

    from core import morrenus_api

    branch = morrenus_api.get_selected_branch(appid_str) or "public"
    cached_lua = Path(get_base_path()) / "cached_luas" / f"{appid_str}.lua"
    lua_txt = None
    cached_txt = None
    cache_is_stale = False

    # 1. Try reading from cached_luas/{appid}.lua (public branch only, so a cached
    # public Lua never shadows a selected beta/staging branch).
    if branch == "public" and cached_lua.exists():
        try:
            cached_txt = cached_lua.read_text(encoding="utf-8", errors="ignore")
            age = time.time() - cached_lua.stat().st_mtime
            cache_is_stale = age > 24 * 60 * 60
            if not force_refresh and not cache_is_stale:
                lua_txt = cached_txt
                logger.info("[DepotMetadata] Using local cached Lua: %s", cached_lua)
            elif cache_is_stale:
                logger.info(
                    "[DepotMetadata] Local Lua cache is %.1fh old; "
                    "refreshing from the active manifest provider",
                    age / 3600,
                )
        except Exception as e:
            logger.debug("[DepotMetadata] Error reading cached_luas: %s", e)

    # 2. If not cached (or refresh requested/stale), fetch via the provider facade.
    # Lightweight providers (Ryuu / LuaTools) can serve just the .lua script;
    # Hubcap downloads the bundle so we also capture manifest GIDs in one pass.
    if not lua_txt:
        try:
            logger.info(
                "[DepotMetadata] Resolving Lua metadata from the active provider for %s...",
                appid_str,
            )
            active_pid = morrenus_api.active_provider_id()
            if active_pid in ("ryuu", "luatools"):
                lua_txt, err = morrenus_api.download_lua(
                    appid_str, branch=branch, use_cache=False
                )
                if err and not lua_txt:
                    logger.warning("[DepotMetadata] Lua download failed (%s); trying bundle fallback.", err)

            if not lua_txt:
                zip_path, err = morrenus_api.download_manifest(appid_str, branch=branch)
                if zip_path and os.path.exists(zip_path):
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        lua_files = [f for f in zf.namelist() if f.endswith(".lua")]
                        manifest_files = [f for f in zf.namelist() if f.endswith(".manifest")]

                        if lua_files:
                            lua_txt = zf.read(lua_files[0]).decode("utf-8", errors="ignore")
                            if branch == "public":
                                try:
                                    cached_lua.parent.mkdir(parents=True, exist_ok=True)
                                    cached_lua.write_text(lua_txt, encoding="utf-8")
                                    logger.info("[DepotMetadata] Saved Lua to cache: %s", cached_lua)
                                except Exception as e:
                                    logger.debug("[DepotMetadata] Could not save Lua to cache: %s", e)

                        for mf in manifest_files:
                            # Bundle members are "{depot}_{gid}.manifest"; anything
                            # else (valve/extra files) is not a selectable depot manifest.
                            base = os.path.basename(mf).replace(".manifest", "")
                            parts = base.split("_")
                            if len(parts) == 2:
                                manifest_gids.setdefault(parts[0], parts[1])
                            else:
                                logger.debug("[DepotMetadata] Ignoring bundle member: %s", mf)
        except Exception as e:
            logger.exception("[DepotMetadata] Manifest provider fetch error: %s", e)

    # A failed refresh must not throw away the last usable cache.
    if not lua_txt and cached_txt:
        lua_txt = cached_txt
        logger.warning(
            "[DepotMetadata] Provider refresh failed; falling back to cached Lua"
        )

    # 3. Parse Lua if available to extract root app key, DLCs, and depot keys
    if lua_txt:
        parsed_gd: Dict[str, Any] = {}
        try:
            ProcessZipTask._parse_lua(lua_txt, parsed_gd, expected_appid=appid_str)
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
                    logger.info(
                        "[DepotMetadata] Persisted %s keys to DepotKeyManager for %s",
                        len(keys_to_save),
                        appid_str,
                    )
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
                logger.debug(
                    "[DepotMetadata] Error persisting keys/tokens to DepotKeyManager: %s",
                    e,
                )

        except Exception as e:
            logger.error("[DepotMetadata] Error parsing Lua content: %s", e)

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
        logger.debug("[DepotMetadata] Error checking DepotKeyManager: %s", e)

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
                    logger.debug("[DepotMetadata] workshopdepot lookup: %s", e)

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
        logger.debug("[DepotMetadata] Error reading workshop keys: %s", e)

    logger.info(
        "[DepotMetadata] Resolved %s depot keys and %s DLCs for %s",
        len(depot_keys),
        len(game_data.get("dlcs", {})),
        appid_str,
    )
    return depot_keys, manifest_gids
