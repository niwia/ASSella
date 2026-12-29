"""
at0m_update_checker.py
──────────────────────
Intelligent, resource-efficient background update checker for AT0-M and DLC-only games.

Features:
- Discovers AT0-M / DLC-only games across config.yaml, atom_games.json, and GameManager.
- Fast multi-tier evaluation:
  1. Local Cache / TTL / Cooldown check (instant, zero network).
  2. Steam PICS / SteamCMD timeupdated diff (skip games if Steam hasn't pushed updates).
  3. Depot Delta calculation: compares Steam's current depots against the keys held locally.
  4. Hubcap lookup via the cached global depot-key index (no quota, one shared fetch).
  5. 6h cooldown on missing keys to protect Hubcap API.
  6. Non-blocking background worker with Qt signals.

The delta is about KEYS, not depot ids: a depot we have seen before but whose
key we do not hold is still missing. And only the depots the user's install
can use count - a Proton install never touches the Linux depot of a title
that also ships one.
"""

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import QObject, pyqtSignal

from core.native_steam.steam_manifest_pinning import (
    get_manifest_ids,
    is_atom_game_pinned_in_config,
)
from managers.db_manager import DatabaseManager
from managers.depot_key_manager import DepotKeyManager
from utils.helpers import get_base_path
from utils.lua_parsing import is_placeholder_key, iter_live_matches
from utils.paths import Paths
from utils.plugin_games import (
    SHARED_REDISTS,
    build_depot_comment,
    build_key_comment,
    load_plugin_library,
)
from utils.settings import get_settings
from utils.sls_bridge import SLSBridge
from utils.yaml_config_manager import (
    batch_config_edit,
    get_additional_apps,
    get_additional_depots,
    get_decryption_keys,
    get_user_config_path,
)

try:
    from core.depot_blacklist import DEPOT_BLACKLIST, all_shared_redists
except ImportError:
    DEPOT_BLACKLIST = set()

# A DecryptionKeys line looks like:  1234567890: abcd...   # 2230763
_KEY_LINE_RE = re.compile(r"^[ \t]*['\"]?(\d+)['\"]?[ \t]*:[ \t]*([^\r\n]*)")
_APPID_COMMENT_RE = re.compile(r"#\s*(\d+)")


def index_appids_in_key_comments(config_text: str) -> Dict[str, Set[str]]:
    """Map every appid mentioned in a key comment to the keys it sits under.

    The SLSsteam config can hold thousands of decryption keys. Looking for one
    appid at a time means re-reading the file and re-scanning every key for
    every appid, which crawls. One pass builds the whole index instead.
    """
    index: Dict[str, Set[str]] = {}
    for line in config_text.splitlines():
        match = _KEY_LINE_RE.match(line)
        if not match:
            continue
        key = match.group(1)
        for appid in _APPID_COMMENT_RE.findall(match.group(2)):
            index.setdefault(appid, set()).add(key)
    return index


logger = logging.getLogger(__name__)

ALL_SHARED_REDISTS: Set[str] = all_shared_redists(SHARED_REDISTS)

# Cache TTL for "up_to_date" entries (24 hours)
UP_TO_DATE_TTL_SECONDS = 24 * 3600
NO_DEPOTS_RETRY_SECONDS = 6 * 3600
# Cooldown for "key_pending" entries before re-checking Hubcap (6 hours)
KEY_PENDING_COOLDOWN_SECONDS = 6 * 3600
# A full scan walks every AT0-M game and asks Steam about each one. A second
# cycle launched moments after the first (a manual refresh right behind the
# scheduled check) would repeat that whole pass for the same answers, so a
# recently finished scan is reused instead.
MIN_RESCAN_INTERVAL_SECONDS = 120


class At0mUpdateChecker(QObject):
    """Background checker for AT0-M and DLC-only depot/key updates."""

    # Signals
    # appid, status ('up_to_date' | 'update_available' | 'key_pending'), details dict
    game_checked = pyqtSignal(str, str, dict)
    progress = pyqtSignal(int, int)  # current, total
    all_checked = pyqtSignal()

    _instance: Optional["At0mUpdateChecker"] = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "At0mUpdateChecker":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.db = DatabaseManager()
        self._is_checking = False
        self._cancel_requested = False
        self._last_scan_finished = 0.0

    @property
    def is_checking(self) -> bool:
        return self._is_checking

    def cancel(self) -> None:
        """Cancel an in-progress scan."""
        self._cancel_requested = True

    # ── Discovery ────────────────────────────────────────────────────────────

    def get_all_at0m_games(self, live_games: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
        """
        Discovers all REAL AT0-M and DLC-mode games.
        CRITICAL: Normal ACCELA-mode games must be strictly excluded.

        live_games: optional snapshot of GameManager.games (in-memory scan
        results). The on-disk games cache can lag behind a just-finished
        scan, so live data joins the exclusion set; both are unioned.
        """
        discovered: Dict[str, Dict[str, Any]] = {}
        accela_installed: Set[str] = set()

        # 1. Collect all installed physical ACCELA games so we NEVER touch them
        from utils.games_cache import get_games_cache
        from utils.game_modes import is_accela_managed, is_atom_managed
        try:
            _live = list(live_games) if live_games else []
        except Exception:
            _live = []
        try:
            _cached = get_games_cache().get_games() or []
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading games cache for exclusions: {e}")
            _cached = []
        for g in _live + _cached:
            try:
                if is_accela_managed(g):
                    aid = str(g.get("appid", ""))
                    if aid and aid != "0":
                        accela_installed.add(aid)
            except Exception:
                pass

        # 2. Add installed AT0-M / Plugin games
        try:
            for g in get_games_cache().get_games():
                aid = str(g.get("appid", ""))
                if aid and aid != "0" and aid not in accela_installed:
                    if is_atom_managed(g):
                        discovered[aid] = {
                            "appid": aid,
                            "name": g.get("game_name", f"App {aid}"),
                            "source": "installed_atom",
                            "is_dlc_only": bool(g.get("is_dlc_only")),
                        }
        except Exception as e:
            logger.debug(f"[At0mChecker] Error collecting installed AT0-M games: {e}")

        # 3. Add registered games from atom_games.json / plugin_library.json that are NOT ACCELA installs
        try:
            plugin_lib = load_plugin_library()
            for aid_str, prec in plugin_lib.items():
                if aid_str and aid_str.isdigit() and aid_str not in ALL_SHARED_REDISTS:
                    if aid_str not in accela_installed and aid_str not in discovered:
                        name = prec.get("name") or prec.get("game_name") or f"App {aid_str}"
                        discovered[aid_str] = {
                            "appid": aid_str,
                            "name": name,
                            "source": "plugin_library",
                            "is_dlc_only": False,
                        }
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading plugin library: {e}")

        # 4. Check DLC-only games in settings (never ACCELA installs or games
        # whose scan explicitly resolved is_dlc_only=False)
        settings = get_settings()
        for k in settings.allKeys():
            if k.startswith("dlc_only_mode/"):
                aid = k.split("/", 1)[1]
                if aid.isdigit() and settings.value(k, False, type=bool):
                    if aid in accela_installed:
                        continue
                    if aid in discovered:
                        if discovered[aid].get("source") == "installed_atom" and discovered[aid].get("is_dlc_only") is False:
                            continue
                        discovered[aid]["is_dlc_only"] = True
                    else:
                        discovered[aid] = {
                            "appid": aid,
                            "name": f"App {aid}",
                            "source": "dlc_mode",
                            "is_dlc_only": True,
                        }

        # 5. Smart Config Discovery: Games in AdditionalApps that have matching decryption keys
        # (discovers games added outside ASSella, e.g. manual edits or external tools)
        try:
            cfg_path = get_user_config_path()
            if cfg_path and cfg_path.exists():
                cfg_apps = get_additional_apps(cfg_path)
                cfg_keys = get_decryption_keys(cfg_path)
                cfg_key_ids = set(str(k) for k in cfg_keys.keys())

                # Read and index the config once, not once per appid.
                cfg_text = ""
                appid_key_index: Dict[str, Set[str]] = {}
                try:
                    cfg_text = cfg_path.read_text(encoding="utf-8", errors="ignore")
                    appid_key_index = index_appids_in_key_comments(cfg_text)
                except Exception:
                    pass

                for aid in cfg_apps:
                    aid_str = str(aid)
                    if not aid_str.isdigit() or aid_str in accela_installed or aid_str in discovered:
                        continue

                    # Heuristic: Is this appid in DecryptionKeys (AppKey) OR
                    # does it have any associated content depots in DecryptionKeys?
                    has_key = (aid_str in cfg_key_ids)
                    app_info = self.db.get_app_info(aid_str) or {}
                    if not has_key and app_info:
                        deps = app_info.get("depots") or {}
                        for did in deps.keys():
                            if str(did) in cfg_key_ids and str(did) not in ALL_SHARED_REDISTS:
                                has_key = True
                                break

                    if not has_key and appid_key_index:
                        # The config comments name the app a key belongs to.
                        for kid in appid_key_index.get(aid_str, ()):  # noqa: B007
                            if kid in ALL_SHARED_REDISTS:
                                continue
                            if kid in cfg_key_ids:
                                has_key = True
                                break

                    if has_key:
                        name = app_info.get("name") or f"App {aid_str}"
                        discovered[aid_str] = {
                            "appid": aid_str,
                            "name": name,
                            "source": "config_atom",
                            "is_dlc_only": False,
                        }
                        logger.debug(f"[At0mChecker] Smart discovered external AT0-M game from config: {name} ({aid_str})")
        except Exception as e:
            logger.debug(f"[At0mChecker] Error in smart config discovery: {e}")

        return discovered

    def get_locally_known_depots(self, appid: str) -> Tuple[Set[str], Dict[str, str]]:
        """
        Gathers all currently known depot IDs and keys for this AppID locally.
        Zero network calls.
        Returns: (known_depot_ids, known_keys_dict)
        """
        appid_str = str(appid)
        known_depots: Set[str] = set()
        known_keys: Dict[str, str] = {}

        # A. keys.db (DepotKeyManager)
        try:
            db_keys = DepotKeyManager.get_instance().get_depot_keys(appid_str)
            for d, k in db_keys.items():
                d_str = str(d)
                known_depots.add(d_str)
                if k and len(str(k)) == 64:
                    known_keys[d_str] = str(k).lower()
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading DepotKeyManager for {appid_str}: {e}")

        # B. cached_luas/{appid}.lua
        try:
            lua_file = Path(get_base_path()) / "cached_luas" / f"{appid_str}.lua"
            if lua_file.exists():
                lua_text = lua_file.read_text(encoding="utf-8", errors="ignore")
                for m in iter_live_matches(
                    lua_text, r'addappid\((\d+),\s*\d+,\s*["\']([a-fA-F0-9]{64})["\']\)'
                ):
                    did, key = m.group(1), m.group(2).lower()
                    known_depots.add(did)
                    known_keys[did] = key
                # Depot IDs only (no key arg). Commented-out lines must be excluded,
                # otherwise a depot the generator disabled counts as "already known"
                # and its update is silently suppressed forever.
                for m in iter_live_matches(lua_text, r'addappid\((\d+)'):
                    known_depots.add(m.group(1))
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading cached lua for {appid_str}: {e}")

        # C. SLSsteam config.yaml DecryptionKeys & AdditionalDepots
        try:
            cfg_path = get_user_config_path()
            if cfg_path and cfg_path.exists():
                cfg_keys = get_decryption_keys(cfg_path)
                for d, k in cfg_keys.items():
                    d_str = str(d)
                    known_depots.add(d_str)
                    if k and len(str(k)) == 64:
                        known_keys[d_str] = str(k).lower()

                cfg_depots = get_additional_depots(cfg_path)
                for d in cfg_depots:
                    known_depots.add(str(d))
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading config.yaml depots/keys: {e}")

        # D. plugins/atom_games.json
        try:
            plugin_lib = load_plugin_library()
            prec = plugin_lib.get(appid_str, {})
            p_deps = prec.get("depots", [])
            if isinstance(p_deps, list):
                for d in p_deps:
                    known_depots.add(str(d))
            elif isinstance(p_deps, dict):
                for d in p_deps.keys():
                    known_depots.add(str(d))

            p_keys = prec.get("keys", {})
            if isinstance(p_keys, dict):
                for d, k in p_keys.items():
                    d_str = str(d)
                    known_depots.add(d_str)
                    if k and len(str(k)) == 64:
                        known_keys[d_str] = str(k).lower()
        except Exception as e:
            logger.debug(f"[At0mChecker] Error reading plugin_games for {appid_str}: {e}")

        # Remove shared redists
        known_depots.difference_update(ALL_SHARED_REDISTS)
        for r in ALL_SHARED_REDISTS:
            known_keys.pop(r, None)

        return known_depots, known_keys

    # ── Single Game Verification ─────────────────────────────────────────────

    def _installed_depot_ids(self, appid: str) -> Set[str]:
        """The depot ids this appid actually has installed.

        The library scan knows them, but the scan may not have run yet, so
        the appmanifest on disk is the fallback.
        """
        appid_str = str(appid)
        try:
            from utils.games_cache import get_games_cache
            for g in get_games_cache().get_games() or []:
                if str(g.get("appid", "")) != appid_str:
                    continue
                installed = g.get("installed_depots") or {}
                if isinstance(installed, dict):
                    return {str(d) for d in installed.keys()}
                break
        except Exception as e:
            logger.debug(f"[At0mChecker] Could not read the installed depots for {appid_str}: {e}")

        try:
            from utils.steam_acf import find_appmanifest_path, parse_acf_file

            acf_path = find_appmanifest_path({"appid": appid_str}, appid_str)
            if acf_path:
                parsed = parse_acf_file(acf_path)
                installed = (
                    parsed.get("AppState", {}).get("InstalledDepots", {}) or {}
                )
                return {str(d) for d in installed.keys()}
        except Exception as e:
            logger.debug(f"[At0mChecker] Could not read the appmanifest for {appid_str}: {e}")
        return set()

    def _detect_install_platform(self, appid: str, depots_dict: Dict[str, dict]) -> Optional[str]:
        """
        The platform the user has installed: "windows", "linux" or "macos".

        Steam ships one depot per platform for multi-platform titles. A Proton
        install only ever uses the Windows depot, so counting the Linux depot
        as missing keeps the game in key-pending forever.
        """
        installed = self._installed_depot_ids(appid)
        if not installed:
            return None

        platforms: Set[str] = set()
        for did in installed:
            ddata = depots_dict.get(did)
            if not isinstance(ddata, dict):
                continue
            parts = [p.strip().lower() for p in str(ddata.get("oslist") or "").split(",") if p.strip()]
            if len(parts) != 1:
                continue  # a depot that serves several platforms tells us nothing
            if parts[0] == "windows":
                platforms.add("windows")
            elif parts[0] == "linux":
                platforms.add("linux")
            elif parts[0] in ("macos", "macosx", "osx"):
                platforms.add("macos")

        if len(platforms) == 1:
            return platforms.pop()
        return None

    def _collect_steam_depots(
        self, appid: str, steam_info: Dict[str, Any]
    ) -> Tuple[Set[str], Dict[str, dict], Optional[str]]:
        """
        The depots of this game that the user's install can actually use.

        Returns (depot_ids, depots_dict, install_platform).
        """
        from ui.dialogs.depot_selection.rules import (
            _depot_is_android,
            _depot_is_macos,
            _depot_matches_platform,
        )
        import platform as _platform

        is_macos_system = _platform.system().lower() == "darwin"
        depots_dict = steam_info.get("depots") or {}
        install_platform = self._detect_install_platform(appid, depots_dict)

        steam_depots: Set[str] = set()
        for did, ddata in depots_dict.items():
            did_str = str(did)
            if not did_str.isdigit() or did_str in ALL_SHARED_REDISTS:
                continue
            if isinstance(ddata, dict):
                if install_platform:
                    # The install decides which depots matter: a Proton
                    # install never touches the Linux depot.
                    if not _depot_matches_platform(ddata, install_platform):
                        continue
                else:
                    # Filter out macOS-only depots on non-macOS platforms
                    if not is_macos_system and _depot_is_macos(ddata):
                        continue
                    # Filter out Android-only depots
                    if _depot_is_android(ddata):
                        continue
                # Filter out 0-byte or empty placeholder depots
                size = ddata.get("size")
                if size is not None and str(size).strip() == "0":
                    manifests = ddata.get("manifests") or {}
                    pub = manifests.get("public") if isinstance(manifests, dict) else {}
                    if not pub or (isinstance(pub, dict) and pub.get("download") in ("0", 0, None)):
                        continue

                # If depot has manifest or size, it is a content depot
                if ddata.get("manifest_id") or ddata.get("manifests") or ddata.get("size") or ddata.get("is_dlc"):
                    steam_depots.add(did_str)
            else:
                steam_depots.add(did_str)

        # Language depots are listed by PICS but never shipped in a manifest
        # bundle, so they would otherwise be reported as missing keys forever.
        language_depots = {
            str(v).strip()
            for v in (steam_info.get("baselanguages") or {}).values()
            if str(v).strip().isdigit()
        }
        steam_depots -= language_depots

        return steam_depots, depots_dict, install_platform

    def _classify_depots(self, depot_ids: List[str]) -> Tuple[List[str], List[str], Optional[str]]:
        """
        Split the depots by what the Hubcap index knows about them.

        Returns (ready, awaiting, error):
          ready    - Hubcap holds a decryption key for the depot.
          awaiting - Hubcap has no key yet, or has not indexed the depot.
          error    - set when the index could not be loaded, so nothing can
                     be said about any of the depots.
        """
        from core.hubcap_key_index import STATE_AVAILABLE, get_index

        index = get_index(allow_network=True)
        if not index.loaded:
            return (
                [],
                list(depot_ids),
                index.error or "the Hubcap depot-key index is unavailable",
            )

        ready: List[str] = []
        awaiting: List[str] = []
        for did in depot_ids:
            if index.state(did) == STATE_AVAILABLE:
                ready.append(did)
            else:
                awaiting.append(did)
        return ready, awaiting, None

    @staticmethod
    def _depot_info(depot_ids: List[str], depots_dict: Dict[str, dict], has_key: bool) -> List[Dict[str, Any]]:
        info: List[Dict[str, Any]] = []
        for did in depot_ids:
            ddata = depots_dict.get(did)
            name = ddata.get("name") if isinstance(ddata, dict) else ""
            info.append({"id": str(did), "name": name or f"Depot {did}", "has_key": has_key})
        return info

    def _promote_if_key_ready(self, appid_str: str, cached: Dict) -> Optional[Tuple[str, dict]]:
        """
        Re-classify a pending game against the local Hubcap index.

        The cooldown exists to spare Steam a request, not to freeze the
        verdict: the index lives in memory, so the moment Hubcap publishes
        the key the game can be promoted without asking anyone.
        """
        pending = [d for d in (cached.get("new_depots") or []) if isinstance(d, dict) and d.get("id")]
        if not pending:
            return None

        ready, awaiting, error = self._classify_depots([str(d["id"]) for d in pending])
        if error or not ready:
            return None

        # Verify against Hubcap manifest contents endpoint
        try:
            from core.morrenus_api import get_manifest_contents
            contents = get_manifest_contents(appid_str)
            if isinstance(contents, dict) and not contents.get("error"):
                hubcap_depots = contents.get("depot_ids") or set()
                if hubcap_depots:
                    ready = [d for d in ready if d in hubcap_depots]
        except Exception as e:
            logger.debug(f"[At0mChecker] Could not verify Hubcap manifest contents during promote for {appid_str}: {e}")

        if not ready:
            return None

        app_name = cached.get("game_title") or f"App {appid_str}"
        depots_info = [
            {"id": str(d["id"]), "name": d.get("name") or f"Depot {d['id']}", "has_key": True}
            for d in pending
            if str(d["id"]) in set(ready)
        ]
        pending_info = [
            {"id": str(d["id"]), "name": d.get("name") or f"Depot {d['id']}", "has_key": False}
            for d in pending
            if str(d["id"]) not in set(ready)
        ]

        self.db.save_at0m_update_status(
            appid=appid_str,
            game_title=app_name,
            last_timeupdated=int(cached.get("last_timeupdated") or 0),
            status="update_available",
            new_depots=depots_info + pending_info,
            cooldown_until=0,
        )
        logger.info(f"[At0mChecker] {appid_str} keys are on Hubcap now ({len(depots_info)} depot(s)).")
        return "update_available", {
            "appid": appid_str,
            "game_title": app_name,
            "status": "update_available",
            "new_depots": depots_info + pending_info,
            "pending_depots": pending_info,
            "awaiting_hubcap": bool(pending_info),
        }

    def check_game(
        self,
        appid: str,
        game_title: str = "",
        force_refresh: bool = False,
    ) -> Tuple[str, dict]:
        """
        Evaluates the key status for a single AT0-M game.

        Returns: (status, details)
        status can be:
          - 'up_to_date': every depot of this install has its key.
          - 'update_available': Hubcap has the keys for the new depots.
          - 'key_pending': Hubcap does not have those keys yet.
          - 'cannot_determine': nobody could be asked, so nothing is known.

        This method performs network calls, so it must never run on the GUI
        thread.
        """
        appid_str = str(appid)
        now = int(time.time())

        # Step 1: Check SQLite Cache (at0m_update_status)
        cached = self.db.get_at0m_update_status(appid_str)
        if cached and not force_refresh:
            c_status = cached.get("status", "up_to_date")
            c_checked = cached.get("last_checked", 0)
            c_cooldown = cached.get("cooldown_until", 0)

            # A. If keys were pending and the cooldown is still active, honor
            #    the cooldown for Steam - but the Hubcap index is local, so
            #    the verdict can still improve when the key shows up.
            if c_status == "key_pending" and now < c_cooldown:
                promoted = self._promote_if_key_ready(appid_str, cached)
                if promoted is not None:
                    return promoted
                logger.debug(f"[At0mChecker] {appid_str} key_pending in cooldown ({c_cooldown - now}s left)")
                return "key_pending", cached

            # B. If up_to_date and checked recently, skip
            if c_status == "up_to_date" and (now - c_checked) < UP_TO_DATE_TTL_SECONDS:
                logger.debug(f"[At0mChecker] {appid_str} up_to_date cached (fresh)")
                return "up_to_date", cached

        # Step 2: Fetch Steam app metadata (Steam PICS / SteamCMD)
        # An AppID Steam had no depots for (a removed app, a test entry) is
        # not asked again for NO_DEPOTS_RETRY_SECONDS: each miss costs ~2s.
        from utils.settings import get_settings

        miss_key = f"at0m_no_depots/{appid_str}"
        settings = get_settings()
        try:
            last_miss = int(settings.value(miss_key, 0) or 0)
        except (TypeError, ValueError):
            last_miss = 0
        api_paused = False
        if not force_refresh and last_miss and now - last_miss < NO_DEPOTS_RETRY_SECONDS:
            logger.debug(f"[At0mChecker] {appid_str}: Steam had no depots recently, not asking again yet")
            steam_info = self.db.get_app_info(appid_str)
        else:
            from core.steam_api import fetch_steamcmd_info, steamcmd_requests_paused

            api_paused = steamcmd_requests_paused()
            steam_info = fetch_steamcmd_info(appid_str, include_header=False)
            # The breaker can trip inside this very call; either way the empty
            # answer means "could not ask", not "no depots".
            api_paused = api_paused or steamcmd_requests_paused()
        if not steam_info or not steam_info.get("depots"):
            # Fallback to DB app info if remote fetch failed
            steam_info = self.db.get_app_info(appid_str)

        app_name = (
            (steam_info.get("name") if steam_info else None)
            or game_title
            or (cached.get("game_title") if cached else "")
            or f"App {appid_str}"
        )

        if not steam_info or not steam_info.get("depots"):
            # Nobody could be asked. Reporting "up_to_date" would tell the
            # user there is nothing to do, which is not what we know.
            if api_paused:
                # Never remember a miss caused by the API being unreachable:
                # the game may well have depots once the connection is back.
                logger.debug(
                    f"[At0mChecker] Not remembering the depot miss for {appid_str}: "
                    "the SteamCMD API is unavailable."
                )
            elif not last_miss or now - last_miss >= NO_DEPOTS_RETRY_SECONDS:
                settings.setValue(miss_key, now)
            logger.info(f"[At0mChecker] Could not fetch Steam depots for {appid_str}")
            return "cannot_determine", {
                "appid": appid_str,
                "game_title": app_name,
                "status": "cannot_determine",
                "new_depots": [],
                "pending_depots": [],
                "reason": "Steam did not answer",
            }

        time_updated = int(steam_info.get("timeupdated") or steam_info.get("buildid") or 0)

        # Step 3: Steam timeupdated diff check
        if cached and not force_refresh:
            last_tu = cached.get("last_timeupdated", 0)
            if last_tu > 0 and time_updated > 0 and time_updated == last_tu:
                # The Steam build cannot have changed, but the *local* key set
                # can (config.yaml / keys.db reset, SLSsteam wipe). Re-check the
                # local-only delta before trusting the cached "up_to_date".
                if not (cached.get("new_depots") or []):
                    cached_depots, _, _ = self._collect_steam_depots(appid_str, steam_info)
                    _, cached_known_keys = self.get_locally_known_depots(appid_str)
                    if not (cached_depots - set(cached_known_keys.keys())):
                        self.db.save_at0m_update_status(
                            appid=appid_str,
                            game_title=app_name,
                            last_timeupdated=time_updated,
                            status="up_to_date",
                            new_depots=[],
                        )
                        logger.debug(f"[At0mChecker] {appid_str} timeupdated unchanged ({time_updated}), skipping.")
                        return "up_to_date", {"appid": appid_str, "status": "up_to_date"}

        # Step 4: Depot Delta calculation
        steam_depots, depots_dict, install_platform = self._collect_steam_depots(appid_str, steam_info)

        # Step 5: the delta is about KEYS, not about depot ids. A depot id we
        # have seen before but whose key we do not hold is still missing.
        _known_depots, known_keys = self.get_locally_known_depots(appid_str)
        missing_depots = steam_depots - set(known_keys.keys())

        # If no missing depots, game is fully up to date!
        if not missing_depots:
            self.db.save_at0m_update_status(
                appid=appid_str,
                game_title=app_name,
                last_timeupdated=time_updated,
                status="up_to_date",
                new_depots=[],
            )
            return "up_to_date", {"appid": appid_str, "status": "up_to_date"}

        # Step 6: ask Hubcap what it can do with the missing depots (or pass through for external providers)
        logger.info(
            f"[At0mChecker] App {appid_str} ({app_name}) is missing the key for "
            f"{len(missing_depots)} depot(s): {sorted(missing_depots)}"
        )
        sorted_missing = sorted(missing_depots)
        from core.manifest_provider import active_provider_supports
        from core.providers import Capability

        # The depot-key index is a Hubcap capability. Ask the registry instead of
        # enumerating provider ids here, so a new provider inherits the right
        # behaviour rather than silently bootstrapping against Hubcap.
        has_key_index = active_provider_supports(Capability.DEPOT_KEY_INDEX)
        if has_key_index:
            ready_depots, awaiting_depots, index_error = self._classify_depots(sorted_missing)
        else:
            ready_depots, awaiting_depots, index_error = sorted_missing, [], None

        if index_error:
            # The Hubcap index is unavailable, so we cannot tell whether the
            # keys are published. That is not the same as "not published".
            status = "cannot_determine"
            details = {
                "appid": appid_str,
                "game_title": app_name,
                "status": status,
                "new_depots": [],
                "pending_depots": [],
                "reason": index_error,
                "install_platform": install_platform,
            }
            logger.info(f"[At0mChecker] {appid_str} cannot be determined ({index_error}).")
            return status, details

        if ready_depots and has_key_index:
            # Verify against Hubcap /contents: if Hubcap has a manifest bundle for this app,
            # ensure the ready depots are actually included in the bundle contents.
            try:
                from core.morrenus_api import get_manifest_contents
                contents = get_manifest_contents(appid_str)
                if isinstance(contents, dict) and not contents.get("error"):
                    hubcap_depots = contents.get("depot_ids") or set()
                    if hubcap_depots:
                        verified = [d for d in ready_depots if d in hubcap_depots]
                        unverified = [d for d in ready_depots if d not in hubcap_depots]
                        if unverified:
                            logger.info(
                                f"[At0mChecker] App {appid_str}: Depot(s) {unverified} have keys in index "
                                f"but are missing from Hubcap manifest contents. Marking as awaiting."
                            )
                            awaiting_depots.extend(unverified)
                            ready_depots = verified
            except Exception as e:
                logger.debug(f"[At0mChecker] Could not verify Hubcap manifest contents for {appid_str}: {e}")

        depots_info = self._depot_info(ready_depots, depots_dict, has_key=True)
        pending_info = self._depot_info(awaiting_depots, depots_dict, has_key=False)

        if ready_depots:
            # Hubcap holds the keys for at least one of the missing depots.
            status = "update_available"
            cooldown_until = 0
        else:
            # Steam has new depots, but Hubcap does not have the keys yet.
            status = "key_pending"
            cooldown_until = now + KEY_PENDING_COOLDOWN_SECONDS

        self.db.save_at0m_update_status(
            appid=appid_str,
            game_title=app_name,
            last_timeupdated=time_updated,
            status=status,
            new_depots=depots_info + pending_info,
            cooldown_until=cooldown_until,
        )
        details = {
            "appid": appid_str,
            "game_title": app_name,
            "status": status,
            "new_depots": depots_info + pending_info,
            "pending_depots": pending_info,
            "awaiting_hubcap": bool(pending_info),
            "install_platform": install_platform,
        }

        if status == "update_available":
            logger.info(
                f"[At0mChecker] Keys available for {appid_str}: {len(ready_depots)} depot(s) ready on Hubcap."
            )
        else:
            logger.info(
                f"[At0mChecker] Keys Pending for {appid_str}: {len(awaiting_depots)} depot(s) "
                f"pending on Hubcap (cooldown 6h)."
            )
        return status, details

    # ── Background Scan Runner ───────────────────────────────────────────────

    def check_all_games_async(self, force_refresh: bool = False,
                              live_games: Optional[List[Dict[str, Any]]] = None) -> bool:
        """Runs the update check asynchronously on a background thread.

        Returns True when this call started a scan, False when it did not (one
        is already running, or a finished one is still fresh enough to reuse).
        Callers use that to know whether a completion signal will follow.
        """
        if self._is_checking:
            logger.info("[At0mChecker] Scan already running.")
            return False

        age = time.time() - self._last_scan_finished
        if self._last_scan_finished and age < MIN_RESCAN_INTERVAL_SECONDS:
            logger.info(
                f"[At0mChecker] Reusing the scan that finished {int(age)}s ago; "
                f"the next full pass waits {MIN_RESCAN_INTERVAL_SECONDS - int(age)}s."
            )
            return False

        self._is_checking = True
        self._cancel_requested = False

        def _worker():
            try:
                from core.manifest_provider import active_provider_supports
                from core.providers import Capability

                if active_provider_supports(Capability.DEPOT_KEY_INDEX):
                    # The Hubcap depot-key index is a few megabytes and takes
                    # seconds to parse, so it is fetched here - on this background
                    # thread - and never on the GUI thread.
                    from core.hubcap_key_index import get_index
                    index = get_index(allow_network=True)
                    if not index.loaded:
                        logger.warning(
                            f"[At0mChecker] The Hubcap depot-key index is unavailable ({index.error}); "
                            f"key states cannot be determined."
                        )
                    else:
                        logger.info(
                            f"[At0mChecker] Hubcap index ready: {len(index.existing)} depot(s) with a key, "
                            f"{len(index.pending)} awaiting one."
                        )

                all_games = self.get_all_at0m_games(live_games=live_games)
                total = len(all_games)
                logger.info(f"[At0mChecker] Starting check for {total} AT0-M / DLC game(s)...")

                settings = get_settings()
                # Read ManifestIds once: it is the pin source of record (a build
                # pinned from Voice overrides or the Build selector lives in the
                # config, not in QSettings), and re-reading it per game would
                # mean one file read per installed game.
                try:
                    from utils.yaml_config_manager import get_user_config_path

                    cfg_manifest_ids = get_manifest_ids(get_user_config_path())
                except Exception as e:
                    logger.debug(f"[At0mChecker] ManifestIds pin detection unavailable: {e}")
                    cfg_manifest_ids = {}
                for idx, (aid, ginfo) in enumerate(all_games.items()):
                    if self._cancel_requested:
                        logger.info("[At0mChecker] Scan cancelled.")
                        break

                    try:
                        cfg_pinned = is_atom_game_pinned_in_config(
                            aid, game_data=ginfo, manifest_ids=cfg_manifest_ids
                        )
                    except Exception as e:
                        logger.debug(f"[At0mChecker] Pin detection failed for {aid}: {e}")
                        cfg_pinned = False
                    if cfg_pinned or settings.value(f"pin_build/{aid}", False, type=bool):
                        logger.debug(
                            f"[At0mChecker] Skipping pinned build game {aid}"
                            + (" (ManifestIds in config.yaml)" if cfg_pinned else "")
                        )
                        continue
                    if not force_refresh and settings.value(f"exclude_from_update_all/{aid}", False, type=bool):
                        logger.debug(f"[At0mChecker] Skipping excluded game {aid}")
                        continue

                    name = ginfo.get("name", "")
                    try:
                        status, details = self.check_game(aid, game_title=name, force_refresh=force_refresh)
                        self.game_checked.emit(aid, status, details)
                    except Exception as e:
                        logger.error(f"[At0mChecker] Error checking game {aid}: {e}")

                    self.progress.emit(idx + 1, total)
            finally:
                # The completion signal is emitted from the finally block so it
                # fires exactly once, also when the scan aborted early. Callers
                # use it to release whatever was queued behind this check.
                cancelled = self._cancel_requested
                self._is_checking = False
                self._cancel_requested = False
                # Only a completed scan is worth reusing; a cancelled one left
                # most games unexamined, so the next cycle must run.
                if not cancelled:
                    self._last_scan_finished = time.time()
                self.all_checked.emit()

        threading.Thread(target=_worker, daemon=True, name="At0mUpdateCheckerThread").start()
        return True

    # ── Apply / Sync Action ──────────────────────────────────────────────────

    def sync_keys(self, appid: str) -> Tuple[bool, str]:
        """
        Syncs the decryption keys Hubcap holds for this game into SLSsteam.

        The user does not download anything here: Steam downloads the game,
        ASSella only makes sure the keys SLSsteam needs are in place.

        1. Downloads the fresh manifest ZIP and Lua from Hubcap.
        2. Extracts the decryption keys into keys.db.
        3. Adds the missing keys and depots to config.yaml.
        4. Notifies the SLSsteam file watcher.
        5. Re-evaluates the game so the status reflects reality.
        """
        appid_str = str(appid)
        logger.info(f"[At0mChecker] Syncing keys for {appid_str}...")

        try:
            from core import morrenus_api
            zip_path, err = morrenus_api.download_manifest(appid_str, force_update=True)
            if not zip_path or not os.path.exists(zip_path):
                return False, f"Failed to download manifest from Hubcap: {err or 'Unknown error'}"

            import zipfile
            fresh_keys: Dict[str, str] = {}
            with zipfile.ZipFile(zip_path, "r") as zf:
                lua_files = [f for f in zf.namelist() if f.endswith(".lua")]
                if lua_files:
                    dest_lua = Path(get_base_path()) / "cached_luas" / f"{appid_str}.lua"
                    dest_lua.parent.mkdir(parents=True, exist_ok=True)
                    lua_data = zf.read(lua_files[0]).decode("utf-8", errors="ignore")
                    dest_lua.write_text(lua_data, encoding="utf-8")

                    for m in iter_live_matches(
                            lua_data, r'addappid\((\d+),\s*\d+,\s*["\']([a-fA-F0-9]{64})["\']\)'
                        ):
                        fresh_keys[m.group(1)] = m.group(2).lower()

                    if fresh_keys:
                        DepotKeyManager.get_instance().save_depot_keys(appid_str, fresh_keys)

            # Sync new keys and depots to config.yaml
            cfg_path = get_user_config_path()
            written = 0
            if cfg_path and cfg_path.exists():
                cached_status = self.db.get_at0m_update_status(appid_str)
                game_title = (cached_status.get("game_title") if cached_status else "") or f"App {appid_str}"

                # Only the keys we are missing. Rewriting a line that already
                # holds the key would take the comment away from the game the
                # key belongs to.
                try:
                    existing_keys = get_decryption_keys(cfg_path) or {}
                except Exception as e:
                    logger.debug(f"[At0mChecker] Could not read the existing keys: {e}")
                    existing_keys = {}
                todo = {
                    did: k
                    for did, k in fresh_keys.items()
                    if did not in ALL_SHARED_REDISTS
                    and did != appid_str
                    and str(existing_keys.get(did, "")).lower() != k
                }

                if todo:
                    with batch_config_edit(cfg_path) as editor:
                        for did, k in todo.items():
                            editor.add_depot(did, comment=build_depot_comment(game_title, did, "", appid_str), app_id=appid_str)
                            editor.add_key(did, k, comment=build_key_comment(game_title, did, "", appid_str))
                        written = len(todo)

                    if not editor.committed_successfully:
                        return False, "The SLSsteam configuration could not be updated."
                    if editor.has_changes:
                        SLSBridge.notify_reload()

            # Re-evaluate so the status reflects what is on disk now.
            status, details = self.check_game(appid_str, force_refresh=True)
            try:
                self.game_checked.emit(appid_str, status, details)
            except Exception as e:
                logger.debug(f"[At0mChecker] Could not publish the status of {appid_str}: {e}")
            if written:
                return True, (
                    f"Keys synced for {details.get('game_title') or appid_str}. "
                    f"Launch or update the game in Steam to finish."
                )
            if status == "update_available":
                return False, (
                    "Hubcap has not published the decryption keys for this game yet. "
                    "Nothing was written to the configuration."
                )
            return True, "The configuration already holds every key for this game."
        except Exception as e:
            logger.error(f"[At0mChecker] Error syncing keys for {appid_str}: {e}")
            return False, str(e)
