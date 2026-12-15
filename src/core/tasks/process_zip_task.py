import zipfile
import re
import os
import sys
import logging
import tempfile
from typing import Dict, Optional, Tuple

from core.depot_blacklist import DEPOT_BLACKLIST
from core.ini_parser import parse_depots_ini
from utils.helpers import get_base_path
from utils.lua_parsing import (
    coerce_depot_id,
    coerce_manifest_gid,
    extract_token,
    is_placeholder_key,
    iter_live_matches,
    select_lua_app,
)
from utils.yaml_config_manager import (
    get_user_config_path,
    add_app_token,
    is_slssteam_mode_enabled,
)
from core.appinfo_editor import get_appinfo_path, add_token_to_appinfo
from utils.settings import get_settings

try:
    from managers.depot_key_manager import DepotKeyManager
except Exception:
    DepotKeyManager = None

logger = logging.getLogger(__name__)


def _positive_int_size(value) -> Optional[int]:
    """int > 0 for a size candidate, else None ("0"/malformed are missing)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        logger.debug("[ProcessZipTask] Unparseable size value %r (%s); treating as missing.", value, exc)
        return None
    return parsed if parsed > 0 else None


def build_available_depots(filtered_depots, manifests) -> Dict[str, str]:
    """Depot baseline handed to check_hubcap_vs_steam_depots.

    A depot counts as "already available" only when the bundle actually knows
    its manifest GID. Lua-only bundles carry those GIDs without shipping
    .manifest files, so keying the baseline on file presence produced a false
    "missing" verdict for every depot and re-downloaded manifests the bundle
    already described. Depots with no GID must stay out of the map:
    check_hubcap_vs_steam_depots treats any present key (even None) as
    "we have it" and would stop reporting them as missing at all.
    """
    if not isinstance(manifests, dict):
        return {}
    out: Dict[str, str] = {}
    for did in filtered_depots:
        gid = manifests.get(str(did))
        if gid:
            out[str(did)] = str(gid)
    return out


class ProcessZipTask:
    @staticmethod
    def _parse_lua(content, game_data, expected_appid=None):
        logger.debug("Starting LUA content parsing...")
        game_data.setdefault("manifest_sizes", {})

        try:
            # Commented-out addappid() lines are how the manifest generator disables
            # depots it cannot serve (MISSING_KEY / empty depots). They must never be
            # parsed, otherwise disabled depots leak into game_data["depots"] with a
            # fake key or into game_data["dlcs"] as bogus DLC AppIDs.
            first_app_match, all_app_matches = select_lua_app(content, expected_appid)
            first_app_args = first_app_match.group(1).strip()

            # Explicitly break down operation to help static analysis
            args_list = [arg.strip() for arg in first_app_args.split(",")]
            # Remote-supplied identifier: validate before it can reach a path.
            app_id_val = coerce_depot_id(args_list[0])
            if app_id_val is None:
                raise ValueError(
                    f"LUA contains an invalid AppID: {args_list[0]!r}"
                )
            game_data["appid"] = app_id_val

            comment_part = first_app_match.group(2)
            game_name_match = re.search(r"--\s*(.*)", comment_part)
            game_data["game_name"] = (
                game_name_match.group(1).strip() if game_name_match else None
            )

            game_data["depots"] = {}
            game_data["dlcs"] = {}

            # Capture main application decryption key if defined
            if len(args_list) > 2 and args_list[2].strip('"'):
                main_app_key = args_list[2].strip('"')
                if not is_placeholder_key(main_app_key):
                    game_data["app_key"] = main_app_key
                else:
                    logger.warning(
                        f"Ignoring placeholder AppKey for {game_data.get('appid')}: {main_app_key!r}"
                    )
            for match in all_app_matches:
                args_str = match.group(1).strip()
                args = [arg.strip() for arg in args_str.split(",")]
                app_id = coerce_depot_id(args[0])
                if app_id is None:
                    logger.warning(
                        f"[ProcessZipTask] Skipping addappid with invalid identifier: {args[0]!r}"
                    )
                    continue

                comment_part = match.group(2)
                desc_match = re.search(r"--\s*(.*)", comment_part)
                desc = desc_match.group(1).strip() if desc_match else f"Depot {app_id}"

                if len(args) > 2 and args[2].strip('"'):
                    depot_key = args[2].strip('"')
                    if is_placeholder_key(depot_key):
                        # Sentinel (e.g. "MISSING_KEY"), not a usable key. Record it
                        # separately: it is a *depot* we cannot serve, not a DLC.
                        logger.warning(
                            f"Ignoring placeholder decryption key for depot {app_id}: {depot_key!r}"
                        )
                        game_data.setdefault("disabled_depots", {})[app_id] = desc
                    else:
                        game_data["depots"][app_id] = {"key": depot_key, "desc": desc}
                else:
                    game_data["dlcs"][app_id] = desc

            manifest_size_matches = list(
                iter_live_matches(
                    content,
                    r'setManifestid\(\s*(\d+)\s*,\s*".*?"\s*,\s*(\d+)\s*\)',
                    re.IGNORECASE,
                )
            )
            for match in manifest_size_matches:
                depot_id = coerce_depot_id(match.group(1))
                size_bytes = match.group(2).strip()
                if depot_id is None:
                    continue
                game_data["manifest_sizes"][depot_id] = size_bytes
                logger.debug(
                    f"Found LUA manifest size for Depot {depot_id}: {size_bytes} bytes"
                )

            # Parse manifest GIDs from LUA file (for branch/LUA-only matching)
            game_data.setdefault("manifests", {})
            manifest_gid_matches = list(
                iter_live_matches(
                    content,
                    r'setManifestid\(\s*(\d+)\s*,\s*"([^"]+)"',
                    re.IGNORECASE,
                )
            )
            for match in manifest_gid_matches:
                depot_id = coerce_depot_id(match.group(1))
                gid = coerce_manifest_gid(match.group(2))
                if depot_id is None or gid is None:
                    logger.warning(
                        f"[ProcessZipTask] Skipping invalid setManifestid: "
                        f"depot={match.group(1)!r} gid={match.group(2)!r}"
                    )
                    continue
                game_data["manifests"][depot_id] = gid
                logger.debug(
                    f"Found LUA manifest GID for Depot {depot_id}: {gid}"
                )

        except Exception as e:
            logger.error(f"Critical error during LUA parsing: {e}", exc_info=True)
            raise

    @staticmethod
    def _extract_app_token(lua_content: str, app_id: str) -> str | None:
        if not app_id:
            logger.debug("No app_id provided, skipping token extraction")
            return None

        try:
            # Extract token from LUA content, bound to this AppID and ignoring
            # commented-out statements.
            token_value = extract_token(lua_content, app_id)

            if not token_value:
                logger.debug(f"No addtoken pattern found for AppID {app_id}")
                return None

            app_token = token_value
            logger.info(f"Found token for AppID {app_id}: {app_token[:10]}...")

            if is_slssteam_mode_enabled():
                if sys.platform == "win32":
                    # Windows: Add token to Steam's appinfo.vdf
                    appinfo_path = get_appinfo_path()

                    if not appinfo_path:
                        logger.warning(
                            "Could not find Steam appinfo.vdf, skipping token addition"
                        )
                        return app_token

                    success = add_token_to_appinfo(appinfo_path, app_id, app_token)

                    if success:
                        logger.info(
                            f"Successfully added token for AppID {app_id} to Steam appinfo.vdf"
                        )

                    return app_token
                else:
                    # Linux: Add token to SLSsteam config.yaml
                    config_path = get_user_config_path()

                    if not config_path.exists():
                        logger.warning(f"SLSsteam config not found at {config_path}")
                        return app_token

                    success = add_app_token(config_path, app_id, app_token)

                    if success:
                        logger.info(
                            f"Successfully added token for AppID {app_id} to SLSsteam config"
                        )

                    return app_token
            return app_token

        except Exception as e:
            logger.error(f"Failed to extract/configure app token: {e}", exc_info=True)
            return None

    def run(self, zip_path, metadata=None, *, progress=None, proxy_url=None, require_proxy=False):
        """Parse a bundle zip, optionally under a required stealth route.

        Route policy (one immutable logical-job snapshot for the whole
        parse): effective-require is the explicit ``require_proxy`` arg OR
        the job flag in metadata (``_require_proxy=True``, stamped by Smart
        Update submission — a bool only; a credentialed URL must never be
        persisted into game_data/job intent/DB/history); neither source can
        weaken the other. An explicit URL is normalized (e.g. socks5 ->
        socks5h) BEFORE any parsing/mutation. Explicit
        ``require_proxy=True`` with no URL fails closed with zero network
        access; metadata-required with no URL reacquires a lease here, on
        this worker thread, via ``acquire_preparation_proxy(True)``. No
        requirement from either source preserves legacy behaviour exactly.
        """
        metadata = metadata or {}
        job_required = bool(metadata.get("_require_proxy"))
        if proxy_url is not None and not str(proxy_url).strip():
            proxy_url = None
        if require_proxy and not proxy_url:
            raise RuntimeError(
                "Refusing to process zip under a required stealth route "
                "with no proxy_url supplied; no network access attempted."
            )
        if proxy_url:
            from utils.kuroko.redact import normalize_proxy_route, redact_proxy_text

            effective_require = bool(require_proxy or job_required)
            try:
                proxy_url = normalize_proxy_route(
                    proxy_url, require_proxy=effective_require, what="zip processing"
                )
            except Exception as e:
                raise RuntimeError(redact_proxy_text(e, proxy_url=proxy_url)) from None
            return self._run_inner(
                zip_path, metadata, progress=progress,
                proxy_url=proxy_url, require_proxy=effective_require,
            )
        if job_required:
            from core.tasks.smart_update_task import (
                acquire_preparation_proxy,
                release_preparation_proxy,
            )

            proxy_url, _route_mgr, acquired_require = acquire_preparation_proxy(True)
            try:
                if not acquired_require:
                    # Defensive: a required acquire either returns a route
                    # or raises; never parse unrouted under a job snapshot.
                    raise RuntimeError(
                        "This job was prepared under a required stealth route "
                        "but no route could be acquired; refusing unrouted "
                        "zip processing. Retry the update to regenerate the route."
                    )
                return self._run_inner(
                    zip_path, metadata, progress=progress,
                    proxy_url=proxy_url, require_proxy=True,
                )
            finally:
                release_preparation_proxy(_route_mgr)
        return self._run_inner(
            zip_path, metadata, progress=progress,
            proxy_url=None, require_proxy=False,
        )

    def _run_inner(self, zip_path, metadata=None, *, progress=None, proxy_url=None, require_proxy=False):
        logger.info(f"Starting zip processing task for: {zip_path}")
        metadata = metadata or {}

        # Imported lazily (not at module import) to keep startup light.
        from core.steam_api import get_depot_info_from_api
        from utils.kuroko.redact import redact_proxy_text

        # Forward the route snapshot only when one is active: with no route
        # every leg below keeps its exact legacy call shape (and defaults).
        _route_kw = (
            {"proxy_url": proxy_url, "require_proxy": require_proxy}
            if (proxy_url or require_proxy)
            else {}
        )


        try:
            known_depot_descriptions = parse_depots_ini()
            logger.info(
                f"Successfully loaded {len(known_depot_descriptions)} depot descriptions from .ini."
            )
        except Exception as e:
            logger.error(f"Failed to load depots.ini: {e}", exc_info=True)
            known_depot_descriptions = {}

        game_data = {}
        fn = os.path.basename(zip_path)
        expected_appid = metadata.get("appid")
        if expected_appid is not None and coerce_depot_id(expected_appid) is None:
            raise ValueError(f"Invalid expected AppID: {expected_appid!r}")
        if expected_appid is None:
            zip_app = re.fullmatch(r"(?:accela_fetch_)?([0-9]{1,12})(?:_branch_[a-zA-Z0-9_-]+|_build_[0-9]+)?\.zip", fn)
            if zip_app:
                expected_appid = zip_app.group(1)
        b_match = re.search(r"_branch_([a-zA-Z0-9_-]+)\.zip$", fn)
        if b_match:
            game_data["branch"] = b_match.group(1)
            logger.info(f"[ProcessZipTask] Extracted branch '{game_data['branch']}' from zip filename {fn}")
        try:
            with zipfile.ZipFile(zip_path, "r") as zip_ref:
                lua_files = [f for f in zip_ref.namelist() if f.endswith(".lua")]
                lua_content = None
                lua_timestamp = None
                # Defaults live outside the `if lua_files:` branch: the demo-mode
                # check below is reached by manifest-only bundles too, where there
                # is no Lua at all.
                demo_mode = get_settings().value("demo_mode", False, type=bool)
                if lua_files:
                    # Prefer the requested app's script in multi-Lua bundles.
                    if expected_appid is not None:
                        expected_appid = str(expected_appid).strip()
                        lua_files.sort(key=lambda name: os.path.basename(name.replace("\\", "/")) != f"{expected_appid}.lua")
                    else:
                        lua_name = os.path.basename(lua_files[0].replace("\\", "/"))
                        lua_app = re.fullmatch(r"(?:accela_)?([0-9]{1,12})\.lua", lua_name)
                        if lua_app:
                            expected_appid = lua_app.group(1)
                    try:
                        lua_info = zip_ref.getinfo(lua_files[0])
                        dt = lua_info.date_time
                        import datetime, time
                        lua_timestamp = int(time.mktime(datetime.datetime(*dt).timetuple()))
                    except Exception as e:
                        logger.debug(f"[ProcessZipTask] could not read the LUA timestamp from the zip: {e}")
                    from utils.steam_manifest import tolerant_read_zip_member
                    lua_content = tolerant_read_zip_member(zip_ref, lua_files[0], zip_path=zip_path).decode("utf-8", errors="ignore")
                    if lua_content:
                        ProcessZipTask._parse_lua(lua_content, game_data, expected_appid=expected_appid)
                        token = ProcessZipTask._extract_app_token(lua_content, game_data.get("appid"))
                        if token:
                            game_data["app_token"] = token

                        from utils.lua_parsing import smart_merge_lua

                        try:
                            _extracted_appid = game_data.get("appid")
                            if not _extracted_appid and lua_files and lua_files[0].endswith(".lua"):
                                _extracted_appid = lua_files[0].replace(".lua", "").replace("accela_", "")
                            if _extracted_appid:
                                lua_dir = get_base_path() / "cached_luas"
                                lua_dir.mkdir(parents=True, exist_ok=True)
                                lua_save_file = lua_dir / f"{_extracted_appid}.lua"

                                # Smart LUA & Key Merging:
                                # If a cached LUA exists, supplement any missing keys or preserve extra depots/manifests!
                                if lua_save_file.exists():
                                    try:
                                        cached_lua_text = lua_save_file.read_text(encoding="utf-8", errors="ignore")
                                        extra_db_keys = {}
                                        if DepotKeyManager:
                                            try:
                                                extra_db_keys = DepotKeyManager.get_instance().get_depot_keys(_extracted_appid)
                                            except Exception as e:
                                                logger.debug(f"[ProcessZipTask] could not read extra keys for {_extracted_appid}: {e}")
                                        merged_lua = smart_merge_lua(lua_content, cached_lua_text, extra_depot_keys=extra_db_keys)
                                        if merged_lua and merged_lua != lua_content:
                                            lua_content = merged_lua
                                            # Re-parse game_data with merged Lua content so newly restored keys take effect
                                            ProcessZipTask._parse_lua(lua_content, game_data, expected_appid=expected_appid)
                                            token = ProcessZipTask._extract_app_token(lua_content, game_data.get("appid"))
                                            if token:
                                                game_data["app_token"] = token
                                            logger.info(f"[ProcessZipTask] Smart merged imported LUA with cached LUA for AppID {_extracted_appid}")
                                    except Exception as _merge_err:
                                        logger.warning(f"[ProcessZipTask] Smart LUA merge encountered error: {_merge_err}")

                                if not demo_mode:
                                    lua_save_file.write_text(lua_content, encoding="utf-8")
                                    logger.info(f"[ProcessZipTask] Archived LUA file to {lua_save_file.name}")
                                else:
                                    logger.info("[ProcessZipTask] Demo mode active: skipping writing LUA file to disk.")
                        except Exception as _lua_arch_err:
                            logger.debug(f"Failed to archive LUA backup: {_lua_arch_err}")

                from utils.manifest_resolver import sanitize_manifest_bytes, validate_manifest_identity

                manifest_files = {}
                for f in zip_ref.namelist():
                    if f.endswith(".manifest"):
                        from utils.steam_manifest import tolerant_read_zip_member
                        mf_data = tolerant_read_zip_member(zip_ref, f, zip_path=zip_path)
                        base_name = os.path.basename(f)
                        try:
                            mf_data = sanitize_manifest_bytes(mf_data)
                        except Exception as e:
                            logger.warning(f"[ProcessZipTask] manifest {base_name} could not be sanitised: {e}")
                        parts = base_name[:-len(".manifest")].split("_")
                        exp_did = parts[0] if len(parts) == 2 and parts[0].isdigit() else None
                        exp_gid = parts[1] if len(parts) == 2 and parts[1].isdigit() else None
                        id_res = validate_manifest_identity(
                            mf_data,
                            expected_depot_id=exp_did,
                            expected_manifest_id=exp_gid,
                            allow_zip=True,
                        )
                        if not id_res.valid:
                            logger.warning(
                                f"[ProcessZipTask] Ignoring invalid manifest {base_name} from ZIP: {id_res.reason}"
                            )
                            continue
                        manifest_files[base_name] = mf_data

                for depot_id_manifest in manifest_files:
                    # Validate both halves: these become depotcache filenames
                    # later, so a crafted member name must never get through.
                    parts = depot_id_manifest.replace(".manifest", "").split("_")
                    if len(parts) != 2:
                        continue
                    did_ok = coerce_depot_id(parts[0])
                    gid_ok = coerce_manifest_gid(parts[1])
                    if did_ok is None or gid_ok is None:
                        logger.warning(
                            f"[ProcessZipTask] Ignoring manifest with invalid filename: "
                            f"{depot_id_manifest!r}"
                        )
                        continue
                    game_data.setdefault("manifests", {})[did_ok] = gid_ok

                # ── Persist depot keys + AppToken to depot_keys.db ──
                # This enables Smart Update Mode for this game from here on.
                _appid_for_cache = game_data.get("appid")
                if DepotKeyManager and _appid_for_cache and lua_content and not demo_mode:
                    try:
                        _dkm = DepotKeyManager()
                        raw_depots = game_data.get("depots", {})
                        _keys_to_save = {
                            did: info.get("key")
                            for did, info in raw_depots.items()
                            if info.get("key") and not is_placeholder_key(info.get("key"))
                        }
                        if game_data.get("app_key") and _appid_for_cache:
                            _keys_to_save[str(_appid_for_cache)] = game_data["app_key"]
                        if _keys_to_save:
                            _persist_ok = _dkm.save_depot_keys(_appid_for_cache, _keys_to_save, timestamp=lua_timestamp)
                            _depot_key_count = sum(
                                1 for _did in _keys_to_save
                                if str(_did) != str(_appid_for_cache)
                            )
                            _has_app_key = any(
                                str(_did) == str(_appid_for_cache) for _did in _keys_to_save
                            )
                            if _persist_ok:
                                logger.info(
                                    f"[DepotKeyCache] Persisted {_depot_key_count} depot key(s)"
                                    f"{' and app key' if _has_app_key else ''} "
                                    f"for AppID {_appid_for_cache} to depot_keys.db"
                                )
                            else:
                                logger.warning(
                                    f"[DepotKeyCache] Failed to persist {_depot_key_count} depot key(s) "
                                    f"for AppID {_appid_for_cache} to depot_keys.db"
                                )
                        if token:
                            _dkm.save_app_token(_appid_for_cache, token, timestamp=lua_timestamp)
                            logger.info(
                                f"[DepotKeyCache] Persisted AppToken for AppID {_appid_for_cache} "
                                f"to depot_keys.db"
                            )
                    except Exception as _dkm_err:
                        logger.warning(
                            f"[DepotKeyCache] Failed to persist keys for AppID "
                            f"{_appid_for_cache}: {_dkm_err}"
                        )
                elif demo_mode:
                    logger.info("[ProcessZipTask] Demo mode active: skipped persisting depot keys to depot_keys.db")

                # Also discover standalone manifests on disk belonging to this app's depots
                from pathlib import Path
                known_app_depots = set(game_data.get("depots", {}).keys()) | set(game_data.get("manifests", {}).keys())
                if DepotKeyManager and _appid_for_cache:
                    try:
                        known_app_depots.update(DepotKeyManager().get_depot_keys(_appid_for_cache).keys())
                    except Exception as e:
                        logger.debug(f"[ProcessZipTask] could not read cached depot keys for {_appid_for_cache}: {e}")

                standalone_dirs = [
                    Path(tempfile.gettempdir()) / "mistwalker_manifests",
                    Path(get_base_path()) / "manifests",
                ]
                for s_dir in standalone_dirs:
                    if s_dir.exists():
                        for mf_file in s_dir.glob("*.manifest"):
                            parts = mf_file.stem.split("_")
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                did, mid = parts[0], parts[1]
                                if did in known_app_depots:
                                    if did not in game_data.get("manifests", {}):
                                        game_data.setdefault("manifests", {})[did] = mid
                                    if mf_file.name not in manifest_files:
                                        try:
                                            from utils.manifest_resolver import sanitize_manifest_bytes, validate_manifest_identity
                                            raw_bytes = mf_file.read_bytes()
                                            try:
                                                raw_bytes = sanitize_manifest_bytes(raw_bytes)
                                            except Exception as e:
                                                logger.warning(f"[ProcessZipTask] manifest {mf_file.name} could not be sanitised: {e}")
                                            id_res = validate_manifest_identity(
                                                raw_bytes,
                                                expected_depot_id=did,
                                                expected_manifest_id=mid,
                                                allow_zip=True,
                                            )
                                            if not id_res.valid:
                                                logger.warning(
                                                    f"[ProcessZipTask] Ignoring invalid cached manifest {mf_file}: {id_res.reason}"
                                                )
                                                continue
                                            manifest_files[mf_file.name] = raw_bytes
                                        except Exception as e:
                                            logger.debug(f"[ProcessZipTask] could not read {mf_file}: {e}")

                if game_data.get("dlcs"):
                    enriched_dlcs = {}
                    for dlc_id, lua_desc in game_data["dlcs"].items():
                        enriched_dlcs[dlc_id] = known_depot_descriptions.get(
                            dlc_id, lua_desc
                        )
                    game_data["dlcs"] = enriched_dlcs

                if not lua_content:
                    fn = os.path.basename(zip_path)
                    match = re.search(r"accela_fetch_(\d+)", fn)
                    inferred_appid = match.group(1) if match else None

                    # If not in filename, check metadata or resolve from manifest depot ID
                    if not inferred_appid and metadata:
                        inferred_appid = metadata.get("appid")
                    if not inferred_appid and game_data.get("manifests"):
                        try:
                            from utils.manifest_resolver import resolve_appid_from_depot
                            first_did = next(iter(game_data["manifests"].keys()))
                            resolved_aid, resolved_name = resolve_appid_from_depot(
                                first_did, **_route_kw
                            )
                            if resolved_aid:
                                inferred_appid = resolved_aid
                                if resolved_name and not game_data.get("game_name"):
                                    game_data["game_name"] = resolved_name
                        except Exception as _res_err:
                            logger.debug(f"[ProcessZipTask] Depot resolution failed: {redact_proxy_text(_res_err, proxy_url=proxy_url)}")

                    if inferred_appid and inferred_appid not in ("0", "unknown"):
                        game_data["appid"] = inferred_appid
                        logger.info(f"[ProcessZipTask] Inferred AppID {inferred_appid} from manifest/depot info")

                        # Ensure depot keys & latest live manifests are fetched if missing
                        d_keys = {}
                        d_token = None
                        latest_mfs = {}
                        try:
                            from utils.manifest_resolver import ensure_depot_keys_for_app
                            first_did = next(iter(game_data.get("manifests", {}).keys())) if game_data.get("manifests") else None
                            d_keys, d_token, latest_mfs = ensure_depot_keys_for_app(
                                inferred_appid, first_did,
                                **_route_kw,
                            )
                            if d_token and not game_data.get("app_token"):
                                game_data["app_token"] = d_token
                        except Exception as _k_err:
                            logger.debug(f"[ProcessZipTask] Failed to ensure depot keys: {redact_proxy_text(_k_err, proxy_url=proxy_url)}")

                        # Check user build preference: Latest Live Build vs Dropped Manifest Build
                        if metadata and metadata.get("use_latest_build") and latest_mfs:
                            logger.info(f"[ProcessZipTask] User chose Latest Live Build; switching manifests to {len(latest_mfs)} latest manifests.")
                            game_data["manifests"] = dict(latest_mfs)

                        if d_keys:
                            if d_keys.get(str(inferred_appid)) and not game_data.get("app_key"):
                                game_data["app_key"] = d_keys[str(inferred_appid)]
                            depots_map = {}
                            for did, k in d_keys.items():
                                if str(did) == str(inferred_appid):
                                    continue
                                desc = known_depot_descriptions.get(did, f"Depot {did}")
                                depots_map[did] = {"key": k, "desc": desc, "system": None}
                            game_data["depots"] = depots_map
                            logger.info(f"[ProcessZipTask] Reconstructed {len(depots_map)} depot(s) with keys for AppID {inferred_appid}")
                        elif DepotKeyManager:
                            try:
                                _dkm = DepotKeyManager()
                                cached_keys = _dkm.get_depot_keys(inferred_appid)
                                cached_token = _dkm.get_app_token(inferred_appid)
                                if cached_token:
                                    game_data["app_token"] = cached_token
                                if cached_keys:
                                    if cached_keys.get(str(inferred_appid)) and not game_data.get("app_key"):
                                        game_data["app_key"] = cached_keys[str(inferred_appid)]
                                    depots_map = {}
                                    for did, k in cached_keys.items():
                                        if str(did) == str(inferred_appid):
                                            continue
                                        desc = known_depot_descriptions.get(did, f"Depot {did}")
                                        depots_map[did] = {"key": k, "desc": desc, "system": None}
                                    game_data["depots"] = depots_map
                                    logger.info(f"[ProcessZipTask] Reconstructed {len(depots_map)} depot(s) from depot_keys.db for AppID {inferred_appid}")
                            except Exception as _recon_err:
                                logger.warning(f"[ProcessZipTask] Failed to reconstruct depots from cache: {_recon_err}")

                # Copy additional metadata if available
                if metadata:
                    if metadata.get("game_name") and not game_data.get("game_name"):
                        game_data["game_name"] = metadata["game_name"]
                    if metadata.get("buildid"):
                        game_data["buildid"] = metadata["buildid"]
                    if metadata.get("is_rollback"):
                        game_data["_is_rollback"] = metadata["is_rollback"]
                    if metadata.get("use_latest_build") and metadata.get("latest_bundle_manifests"):
                        logger.info(f"[ProcessZipTask] User chose Latest Live Build; switching manifests to {len(metadata['latest_bundle_manifests'])} latest manifests.")
                        game_data["manifests"] = dict(metadata["latest_bundle_manifests"])
                    if "pin_build" in metadata:
                        game_data["pin_build"] = bool(metadata["pin_build"])
                        game_data["_pin_build"] = bool(metadata["pin_build"])
                    if metadata.get("manifest_overrides"):
                        game_data.setdefault("manifests", {}).update(metadata["manifest_overrides"])
                        logger.info(f"[ProcessZipTask] Applied metadata manifest overrides: {metadata['manifest_overrides']}")
                    if metadata.get("download_backend"):
                        game_data["download_backend"] = metadata["download_backend"]
                    if metadata.get("register_at0m") or metadata.get("is_atom"):
                        game_data["register_at0m"] = bool(metadata.get("register_at0m"))
                        game_data["is_atom"] = bool(metadata.get("is_atom"))
                    if metadata.get("_live_gids"):
                        game_data["_live_gids"] = dict(metadata["_live_gids"])
                    if metadata.get("_smart_update"):
                        game_data["_smart_update"] = True

                unfiltered_depots = game_data.get("depots", {})

                # Supplement depots from depot_keys.db for any depots not in the current LUA (e.g. auto-fetched or updated depots)
                _cur_appid = game_data.get("appid")
                if DepotKeyManager and _cur_appid:
                    try:
                        _dkm = DepotKeyManager()
                        _cached_keys = _dkm.get_depot_keys(_cur_appid)
                        for did, k in _cached_keys.items():
                            if str(did) != str(_cur_appid):
                                if str(did) not in unfiltered_depots:
                                    desc = known_depot_descriptions.get(did, f"Depot {did}")
                                    unfiltered_depots[str(did)] = {"key": k, "desc": desc, "system": None}
                                    logger.info(f"[ProcessZipTask] Supplemented depot {did} from depot_keys.db")
                                elif not unfiltered_depots[str(did)].get("key") or is_placeholder_key(unfiltered_depots[str(did)].get("key")):
                                    unfiltered_depots[str(did)]["key"] = k
                                    logger.info(f"[ProcessZipTask] Replaced placeholder key for depot {did} with cached key from depot_keys.db")
                    except Exception as _supp_err:
                        logger.debug(f"[ProcessZipTask] Failed to supplement depots from depot_keys.db: {_supp_err}")

                # Also supplement depots from any standalone manifests found on disk for this app if key is available
                for s_did in list(game_data.get("manifests", {}).keys()):
                    if str(s_did) != str(_cur_appid) and str(s_did) not in unfiltered_depots:
                        d_key = ""
                        if DepotKeyManager and _cur_appid:
                            try:
                                d_key = DepotKeyManager.get_instance().get_depot_keys(_cur_appid).get(str(s_did), "")
                            except Exception as e:
                                logger.debug(f"[ProcessZipTask] no key available for depot {s_did}: {e}")
                        if d_key:
                            desc = known_depot_descriptions.get(s_did, f"Depot {s_did}")
                            unfiltered_depots[str(s_did)] = {"key": d_key, "desc": desc, "system": None}
                            logger.info(f"[ProcessZipTask] Supplemented depot {s_did} with key from discovered standalone manifest")

                if not unfiltered_depots:
                    logger.warning("LUA parsing did not identify any depots with keys.")
                else:
                    logger.info(
                        f"LUA parsing found {len(unfiltered_depots)} depots before filtering."
                    )

                    string_blacklist = {str(item) for item in DEPOT_BLACKLIST}
                    filtered_depots = {
                        depot_id: data
                        for depot_id, data in unfiltered_depots.items()
                        if depot_id not in string_blacklist
                    }
                    if len(unfiltered_depots) > len(filtered_depots):
                        logger.info(
                            f"Removed {len(unfiltered_depots) - len(filtered_depots)} depots based on blacklist."
                        )

                    game_data["depots"] = filtered_depots

                    if not filtered_depots:
                        logger.warning(
                            "All depots were filtered out. No depots to download."
                        )
                    else:
                        api_data = (
                            get_depot_info_from_api(
                                game_data["appid"], game_data.get("app_token"),
                                **_route_kw,
                            )
                            if game_data.get("appid")
                            else {}
                        )

                        # Enrichment records resolved below for depots the API
                        # payload does not know (see placeholder resolution);
                        # merged into the DB enrichments when final depot
                        # descriptions are built further down.
                        resolved_enrichments = {}

                        # If cached API info has unexpanded DLCs, or came from local DB and is missing depots from zip,
                        # refresh Steam API with DLC expansion. (Avoid redundant refreshes if already fresh from network)
                        if filtered_depots and api_data.get("depots"):
                            api_d = api_data["depots"]
                            missing_from_api = [
                                did for did in filtered_depots
                                if str(did) not in api_d and str(did) != str(game_data.get("appid"))
                            ]

                            _placeholder_re = re.compile(
                                r"(?:\[.*?\]\s*)?(?:Depot|DLC)\s+\d+", re.IGNORECASE
                            )

                            def _real_name(value) -> bool:
                                _name = str(value or "").strip()
                                return bool(_name) and not _placeholder_re.fullmatch(_name)

                            try:
                                from managers.db_manager import DatabaseManager
                                _db_enr = DatabaseManager().get_depot_enrichments(
                                    str(game_data.get("appid", ""))
                                ) or {}
                            except Exception as e:
                                logger.debug(f"[ProcessZipTask] depot enrichment lookup unavailable: {e}")
                                _db_enr = {}

                            def _depot_has_real_name(did) -> bool:
                                # A depot counts as named when any source
                                # already consulted says more than
                                # "Depot <n>": a resolved enrichment, the DB
                                # enrichment cache, the API payload, or the
                                # bundle description.
                                if _real_name((resolved_enrichments.get(str(did)) or {}).get("name")):
                                    return True
                                if _real_name((_db_enr.get(str(did)) or {}).get("name")):
                                    return True
                                if _real_name((api_d.get(str(did)) or {}).get("name")):
                                    return True
                                _desc = str((filtered_depots.get(did) or {}).get("desc") or "")
                                return _real_name(_desc)

                            # Placeholders the Store child-app resolver should
                            # try to name. Keyed on the placeholder itself,
                            # not on absence from the API payload: a cached
                            # payload can carry these depots with generic
                            # names and no manifests. Depots the API lists
                            # with manifests are known content depots whose
                            # naming fallbacks below already apply (this
                            # excludes the common unnamed base depot, so the
                            # resolver does not fire for every game).
                            placeholder_depots = []
                            for did in filtered_depots:
                                if str(did) == str(game_data.get("appid")):
                                    continue
                                _entry = api_d.get(str(did)) or {}
                                if _entry.get("manifests") or _entry.get("manifest_id"):
                                    continue
                                if not _depot_has_real_name(did):
                                    placeholder_depots.append(did)

                            if placeholder_depots:
                                try:
                                    from core.steam_api import resolve_unresolved_depot_names
                                    resolved_enrichments = resolve_unresolved_depot_names(
                                        game_data.get("appid"), placeholder_depots,
                                        **_route_kw,
                                    ) or {}
                                except Exception as e:
                                    logger.debug(
                                        f"[ProcessZipTask] placeholder depot resolution failed "
                                        f"for {game_data.get('appid')}: {redact_proxy_text(e, proxy_url=proxy_url)}"
                                    )

                            unresolved_missing = [
                                did for did in missing_from_api if not _depot_has_real_name(did)
                            ]

                            should_refresh = False
                            if api_data.get("hasdepotsindlc") and not api_data.get("dlcs_expanded"):
                                should_refresh = True
                            elif unresolved_missing and api_data.get("source") == "database":
                                should_refresh = True

                            if should_refresh:
                                logger.info(
                                    f"[ProcessZipTask] Cached API info missing depots found in zip or unexpanded DLCs "
                                    f"(missing={missing_from_api[:3]}). Refreshing Steam API with DLC expansion..."
                                )
                                fresh_api = get_depot_info_from_api(
                                    game_data["appid"], game_data.get("app_token"), force_refresh=True,
                                    **_route_kw,
                                )
                                if fresh_api and fresh_api.get("depots"):
                                    api_data = fresh_api

                        if api_data.get("installdir"):
                            game_data["installdir"] = api_data["installdir"]
                            logger.info(
                                f"Found official install directory: {game_data['installdir']}"
                            )

                        # Check if SteamDB builds cache has a match for the zip manifests
                        zip_manifests = game_data.get("manifests", {})
                        steamdb_matched_bid = None
                        # Initialised here (outside the `if api_data.get("buildid")` block
                        # below) so the freshness branch further down can read it even
                        # when the API response carries no live build id.
                        branch_live_bid = ""
                        if zip_manifests:
                            try:
                                from core.steamdb_scraper import SteamDBBuildsCache
                                aid_int = int(game_data["appid"]) if str(game_data.get("appid")).isdigit() else 0
                                if aid_int > 0:
                                    cached_builds = SteamDBBuildsCache().get_builds(aid_int) or []
                                    for cb in cached_builds:
                                        c_depots = cb.get("depots", {})
                                        if any(str(d_id) in c_depots and c_depots[str(d_id)].get("manifest_id") == str(m_id)
                                               for d_id, m_id in zip_manifests.items()):
                                            steamdb_matched_bid = str(cb.get("buildid", ""))
                                            logger.info(f"[ProcessZipTask] SteamDB matched manifest IDs to historical Build ID: {steamdb_matched_bid}")
                                            break
                            except Exception as _sdb_err:
                                logger.debug(f"SteamDB build matching failed in ProcessZipTask: {_sdb_err}")

                        if steamdb_matched_bid:
                            game_data["buildid"] = steamdb_matched_bid
                            if api_data.get("buildid") and str(api_data["buildid"]).isdigit() and steamdb_matched_bid.isdigit():
                                if int(steamdb_matched_bid) < int(api_data["buildid"]):
                                    game_data["_is_rollback"] = True
                        elif api_data.get("buildid"):
                            game_data["buildid"] = api_data["buildid"]

                        if api_data.get("buildid"):
                            logger.info(
                                f"Official live buildid: {api_data['buildid']} (Assigned package buildid: {game_data.get('buildid')})"
                            )
                            # Smart branch detection:
                            # 1. First, try to match by manifest GIDs (most robust, works regardless of zip name)
                            matched_branch = None
                            zip_manifests = game_data.get("manifests", {})
                            api_depots = api_data.get("depots", {})
                            if zip_manifests and api_depots:
                                try:
                                    # Find all branches mentioned in live depot manifests
                                    candidate_branches = set()
                                    for depot_id, depot_info in api_depots.items():
                                        if isinstance(depot_info, dict):
                                            manifests = depot_info.get("manifests", {})
                                            if isinstance(manifests, dict):
                                                candidate_branches.update(manifests.keys())

                                    branch_scores = {}
                                    for branch in candidate_branches:
                                        matches = 0
                                        total_checked = 0
                                        for depot_id, zip_gid in zip_manifests.items():
                                            depot_info = api_depots.get(str(depot_id)) or api_depots.get(int(depot_id))
                                            if isinstance(depot_info, dict):
                                                manifests = depot_info.get("manifests", {})
                                                if isinstance(manifests, dict) and branch in manifests:
                                                    branch_entry = manifests[branch]
                                                    expected_gid = ""
                                                    if isinstance(branch_entry, dict):
                                                        expected_gid = str(branch_entry.get("gid", ""))
                                                    elif isinstance(branch_entry, (str, int)):
                                                        expected_gid = str(branch_entry)
                                                    
                                                    if expected_gid and expected_gid == str(zip_gid):
                                                        matches += 1
                                                    total_checked += 1
                                        if total_checked > 0:
                                            branch_scores[branch] = (matches, total_checked)

                                    best_branch = None
                                    best_score = -1
                                    best_match_ratio = 0.0
                                    # Deterministic order: "public" first, then
                                    # lexical. Strict ">" below keeps the earliest
                                    # branch on a full tie, so public wins GID ties
                                    # and non-public ties go to the smallest name.
                                    for branch, (matches, total) in sorted(
                                        branch_scores.items(),
                                        key=lambda item: (item[0] != "public", str(item[0])),
                                    ):
                                        ratio = matches / total if total > 0 else 0.0
                                        # Prefer higher matches; tie-break on ratio
                                        if matches > best_score or (matches == best_score and ratio > best_match_ratio):
                                            best_branch = branch
                                            best_score = matches
                                            best_match_ratio = ratio

                                    if best_branch and best_score > 0:
                                        matched_branch = best_branch
                                        logger.info(
                                            f"[ProcessZipTask] Smart Branch Match: matched '{matched_branch}' via manifest GIDs "
                                            f"({best_score}/{len(zip_manifests)} depots match)."
                                        )
                                except Exception as _smart_err:
                                    logger.debug(f"Smart branch manifest matching failed: {_smart_err}")

                            # An explicit caller-requested branch (metadata) wins
                            # outright, including "public". Without one, a
                            # non-public UI/installed selection is preserved;
                            # otherwise the ZIP GID autodetect above applies.
                            from core.morrenus_api import get_selected_branch
                            explicit_branch = str((metadata or {}).get("branch") or "").strip() or None
                            if explicit_branch is not None:
                                requested_branch = explicit_branch
                            else:
                                _selected_branch = get_selected_branch(game_data["appid"])
                                requested_branch = (
                                    _selected_branch
                                    if _selected_branch and _selected_branch != "public"
                                    else None
                                )
                            if requested_branch is not None:
                                game_data["branch"] = requested_branch
                                logger.info(
                                    f"[ProcessZipTask] Preserving requested branch: '{requested_branch}' "
                                    f"(overriding ZIP matched branch '{matched_branch or 'public'}')"
                                )
                                # Update buildid from branch info if available
                                b_info = api_data.get("branches", {}).get(requested_branch)
                                if isinstance(b_info, dict) and b_info.get("buildid"):
                                    game_data["buildid"] = str(b_info["buildid"])
                                    logger.info(f"[ProcessZipTask] Updated buildid to branch build: {game_data['buildid']}")
                            elif matched_branch:
                                game_data["branch"] = matched_branch
                            elif not game_data.get("branch"):
                                # 2. Fallback to Steam PICS buildid matching
                                try:
                                    from core.steam_api import find_branch_for_buildid
                                    pics_branch = find_branch_for_buildid(
                                        game_data["appid"], game_data["buildid"],
                                        **_route_kw,
                                    )
                                    if pics_branch:
                                        game_data["branch"] = pics_branch
                                        logger.info(f"[ProcessZipTask] Steam PICS matched buildid {game_data['buildid']} -> branch '{pics_branch}'")
                                except Exception as _pb_err:
                                    logger.debug(f"PICS branch match failed: {redact_proxy_text(_pb_err, proxy_url=proxy_url)}")

                            # If still no branch resolved, fall back to what the user currently has selected in the UI, else "public"
                            if not game_data.get("branch"):
                                try:
                                    sel_b = get_selected_branch(game_data['appid'])
                                    game_data["branch"] = sel_b
                                    logger.info(f"[ProcessZipTask] Branch fallback to currently selected UI branch: '{sel_b}'")
                                except Exception:
                                    game_data["branch"] = "public"

                            # Branch build ID: api_data["buildid"] is always the PUBLIC build.
                            # For any other branch use that branch's own build so the
                            # installed/fetched build stamps and the rollback flag are right.
                            resolved_branch = game_data.get("branch") or "public"
                            branches_map = api_data.get("branches")
                            if isinstance(branches_map, dict):
                                game_data["branches"] = branches_map
                            branch_live_bid = ""
                            if resolved_branch != "public" and isinstance(branches_map, dict):
                                b_entry = branches_map.get(resolved_branch)
                                if isinstance(b_entry, dict):
                                    branch_live_bid = str(b_entry.get("buildid") or "")
                            if branch_live_bid:
                                if steamdb_matched_bid:
                                    # Re-evaluate the rollback flag against the branch build
                                    # (it was computed against the public build above).
                                    if not (metadata or {}).get("is_rollback"):
                                        game_data["_is_rollback"] = bool(
                                            steamdb_matched_bid.isdigit() and branch_live_bid.isdigit()
                                            and int(steamdb_matched_bid) < int(branch_live_bid)
                                        )
                                logger.info(
                                    f"[ProcessZipTask] Branch '{resolved_branch}' live buildid: {branch_live_bid} "
                                    f"(public: {api_data.get('buildid')}); package buildid={game_data.get('buildid')}"
                                )

                        if api_data.get("header_url"):
                            game_data["header_url"] = api_data["header_url"]
                        if not game_data.get("game_name") and api_data.get("name"):
                            game_data["game_name"] = api_data["name"]
                            logger.info(
                                f"Resolved game name from Steam API: {game_data['game_name']}"
                            )

                        api_details = api_data.get("depots", {})
                        # PICS names the depot carrying each language in
                        # `baselanguages`. Those are localisation files, absent
                        # from the manifest bundle by design, so they must never
                        # be reported as missing content.
                        _base_languages = api_data.get("baselanguages") or {}
                        # Counts only: raw depot payloads can carry decryption
                        # keys, so never log api_details itself.
                        logger.debug(
                            f"Received API details for {len(api_details or {})} depot(s) for processing"
                        )

                        game_data.setdefault("is_bundle_stale", False)
                        game_data.setdefault("stale_depots", [])

                        if not api_details:
                            logger.warning(
                                "Could not retrieve supplementary details from Steam API."
                            )
                        else:
                            from utils.depot_utils import check_hubcap_vs_steam_depots
                            available_depots = build_available_depots(
                                filtered_depots, game_data.get("manifests")
                            )
                            depot_comp = check_hubcap_vs_steam_depots(
                                available_depots,
                                api_details,
                                app_id=game_data.get("appid"),
                                branch=game_data.get("branch", "public"),
                                base_languages=_base_languages,
                            )
                            missing_from_hubcap = list(depot_comp.get("missing_from_hubcap") or [])
                            missing_depots_info = dict(depot_comp.get("missing_depots_info") or {})

                            is_bundle_stale = not depot_comp.get("is_up_to_date", True)
                            game_data["is_bundle_stale"] = is_bundle_stale
                            game_data["stale_depots"] = list(depot_comp.get("stale_depots") or [])

                            if is_bundle_stale:
                                # A bundle that merely lags live Steam is not a
                                # user rollback. Clear any rollback flag the
                                # branch comparison above may have inferred, so
                                # only an explicit pin/rollback keeps
                                # `_is_rollback`; freshness is carried by
                                # `is_bundle_stale` instead.
                                if not (metadata or {}).get("is_rollback"):
                                    game_data["_is_rollback"] = False
                                if steamdb_matched_bid:
                                    game_data["buildid"] = steamdb_matched_bid
                                    logger.info(
                                        f"[ProcessZipTask] Package for AppID {game_data.get('appid')} is older than live Steam release. "
                                        f"Matched historical buildid: {steamdb_matched_bid}"
                                    )
                                else:
                                    game_data["buildid"] = ""
                                    logger.info(
                                        f"[ProcessZipTask] Package for AppID {game_data.get('appid')} has {len(game_data['stale_depots'])} stale depot(s) "
                                        f"compared to live branch '{game_data.get('branch', 'public')}' (live build {api_data.get('buildid')}). "
                                        "Cleared buildid to prevent poisoning installed metadata."
                                    )
                                try:
                                    get_settings().remove(f"fetched_buildid/{game_data['appid']}")
                                except Exception as e:
                                    logger.debug(
                                        f"[ProcessZipTask] Could not clear fetched_buildid for "
                                        f"{game_data.get('appid')}: {e}"
                                    )
                            else:
                                if not game_data.get("buildid"):
                                    game_data["buildid"] = branch_live_bid or api_data.get("buildid") or ""
                                if game_data.get("buildid"):
                                    get_settings().setValue(f"fetched_buildid/{game_data['appid']}", game_data["buildid"])

                            # Lazily loaded once and reused for every missing
                            # depot below, instead of one DB read per depot.
                            cached_depot_keys = None

                            # Discover any missing depots that already have a manifest on disk, or fetch via at0-m
                            refetched_depots = list(game_data.get("refetched_depots") or [])
                            missing_list = list(depot_comp.get("missing_for_fetch", []))
                            resolved_from_disk: Dict[str, Tuple[Optional[str], bytes]] = {}
                            to_fetch: list = []

                            for m_did, m_mid, m_name in missing_list:
                                found_manifest = None
                                actual_mid = str(m_mid) if m_mid else None

                                # Check if already on disk (durable cache first, legacy temp last).
                                from utils.manifest_resolver import validate_manifest_identity
                                for s_dir in [
                                    Path(get_base_path()) / "manifests",
                                    Path(tempfile.gettempdir()) / "mistwalker_manifests",
                                ]:
                                    if not s_dir.exists():
                                        continue
                                    if actual_mid:
                                        cand = s_dir / f"{m_did}_{actual_mid}.manifest"
                                        if cand.exists():
                                            try:
                                                cand_bytes = cand.read_bytes()
                                                id_res = validate_manifest_identity(
                                                    cand_bytes,
                                                    expected_depot_id=m_did,
                                                    expected_manifest_id=actual_mid,
                                                    allow_zip=True,
                                                )
                                                if id_res.valid:
                                                    found_manifest = cand_bytes
                                                    break
                                                logger.warning(
                                                    f"[ProcessZipTask] Ignoring invalid cached manifest {cand}: {id_res.reason}"
                                                )
                                            except Exception as e:
                                                logger.debug(f"[ProcessZipTask] could not read {cand}: {e}")
                                        continue
                                    # Fallback only when manifest GID was not yet known
                                    for mf in sorted(s_dir.glob(f"{m_did}_*.manifest")):
                                        parts = mf.stem.split("_")
                                        if len(parts) == 2 and parts[1].isdigit():
                                            try:
                                                cand_bytes = mf.read_bytes()
                                                id_res = validate_manifest_identity(
                                                    cand_bytes,
                                                    expected_depot_id=m_did,
                                                    allow_zip=True,
                                                )
                                                if not id_res.valid:
                                                    logger.warning(
                                                        f"[ProcessZipTask] Ignoring invalid cached manifest {mf}: {id_res.reason}"
                                                    )
                                                    continue
                                                found_manifest = cand_bytes
                                                actual_mid = (
                                                    str(id_res.manifest_id)
                                                    if id_res.manifest_id is not None
                                                    else parts[1]
                                                )
                                                break
                                            except Exception as e:
                                                logger.debug(f"[ProcessZipTask] could not read {mf}: {e}")
                                    if found_manifest:
                                        break

                                if found_manifest and actual_mid:
                                    resolved_from_disk[str(m_did)] = (actual_mid, found_manifest)
                                elif actual_mid:
                                    depot_key = (game_data.get("depots", {}).get(str(m_did)) or {}).get("key")
                                    to_fetch.append((m_did, actual_mid, m_name, depot_key))
                                else:
                                    resolved_from_disk[str(m_did)] = (None, b"")

                            # Map/reduce bounded parallel fetch for genuinely missing depots
                            fetched_results: Dict[str, Tuple[Optional[str], Optional[bytes], Optional[str]]] = {}
                            if to_fetch:
                                import concurrent.futures
                                import threading
                                from core import morrenus_api

                                total_to_fetch = len(to_fetch)
                                done_count = 0
                                net_fail_count = 0
                                ok_count = 0
                                count_lock = threading.Lock()
                                stop_ev = threading.Event()

                                if callable(progress):
                                    try:
                                        progress(0, total_to_fetch)
                                    except Exception as e:
                                        logger.debug(f"[ProcessZipTask] progress callback error: {e}")

                                def _fetch_one(item):
                                    f_did, f_mid, f_name, f_key = item
                                    if stop_ev.is_set():
                                        return f_did, f_mid, None, "Aborted due to network/provider unavailability"
                                    try:
                                        logger.info(
                                            f"[ProcessZipTask] Depot {f_did} ({f_name}) missing from bundle. "
                                            "Attempting at0-m fetch..."
                                        )
                                        raw_bytes, g_err = morrenus_api.generate_single_manifest(
                                            f_did, f_mid, depot_key=f_key,
                                            **_route_kw,
                                        )
                                        return f_did, f_mid, raw_bytes, g_err
                                    except Exception as _v_err:
                                        return f_did, f_mid, None, redact_proxy_text(_v_err, proxy_url=proxy_url)

                                max_workers = min(4, total_to_fetch)
                                with concurrent.futures.ThreadPoolExecutor(
                                    max_workers=max_workers, thread_name_prefix="pzip-fetch"
                                ) as pool:
                                    futs = [pool.submit(_fetch_one, it) for it in to_fetch]
                                    for fut in concurrent.futures.as_completed(futs):
                                        f_did, f_mid, raw_bytes, g_err = fut.result()
                                        fetched_results[str(f_did)] = (f_mid, raw_bytes, g_err)
                                        with count_lock:
                                            done_count += 1
                                            if raw_bytes and not g_err:
                                                ok_count += 1
                                            elif g_err and any(
                                                tok in str(g_err).lower()
                                                for tok in ("timeout", "timed out", "connection", "unreachable", "429", "offline")
                                            ):
                                                net_fail_count += 1
                                                if ok_count == 0 and net_fail_count >= 3:
                                                    stop_ev.set()
                                            cur_done = done_count
                                        if callable(progress):
                                            try:
                                                progress(cur_done, total_to_fetch)
                                            except Exception as e:
                                                logger.debug(f"[ProcessZipTask] progress callback error: {e}")

                            for m_did, m_mid, m_name in missing_list:
                                found_manifest = None
                                actual_mid = str(m_mid) if m_mid else None

                                if str(m_did) in resolved_from_disk:
                                    actual_mid, disk_bytes = resolved_from_disk[str(m_did)]
                                    found_manifest = disk_bytes if disk_bytes else None
                                elif str(m_did) in fetched_results:
                                    actual_mid, raw_bytes, g_err = fetched_results[str(m_did)]
                                    if raw_bytes and not g_err:
                                        from utils.manifest_resolver import write_validated_manifest_bytes, sanitize_manifest_bytes
                                        try:
                                            clean_bytes = sanitize_manifest_bytes(raw_bytes)
                                        except Exception as san_err:
                                            logger.warning(f"[ProcessZipTask] manifest {m_did}_{actual_mid} could not be sanitised: {san_err}")
                                            clean_bytes = raw_bytes
                                        # Durable cache only: the fixed shared temp
                                        # dir is never written (per-run dir below
                                        # carries this copy to downstream tasks).
                                        saved_ok = False
                                        v_reason = ""
                                        for s_dir in [
                                            Path(get_base_path()) / "manifests",
                                        ]:
                                            try:
                                                ok, v_reason, validated_bytes = write_validated_manifest_bytes(
                                                    s_dir / f"{m_did}_{actual_mid}.manifest",
                                                    clean_bytes,
                                                    expected_depot_id=m_did,
                                                    expected_manifest_id=actual_mid,
                                                    allow_zip=True,
                                                )
                                                if ok and validated_bytes is not None:
                                                    found_manifest = validated_bytes
                                                    saved_ok = True
                                                else:
                                                    logger.warning(
                                                        f"[ProcessZipTask] Rejected invalid fetched manifest for depot {m_did} ({actual_mid}): {v_reason}"
                                                    )
                                            except Exception as e:
                                                logger.debug(f"[ProcessZipTask] could not cache the manifest in {s_dir}: {e}")
                                        if saved_ok:
                                            logger.info(
                                                f"[ProcessZipTask] at0-m successfully fetched missing manifest {m_did}_{actual_mid}"
                                            )
                                    elif g_err and "aborted" in str(g_err).lower():
                                        # Not a depot-specific failure: the breaker fired
                                        # because the network was already gone.
                                        logger.info(
                                            f"[ProcessZipTask] depot {m_did} skipped after the fetch breaker opened"
                                        )
                                    else:
                                        logger.warning(
                                            f"[ProcessZipTask] at0-m fallback failed for depot {m_did}: {g_err}"
                                        )

                                if found_manifest and actual_mid:
                                    try:
                                        from utils.manifest_resolver import sanitize_manifest_bytes
                                        found_manifest = sanitize_manifest_bytes(found_manifest)
                                    except Exception as e:
                                        logger.warning(f"[ProcessZipTask] manifest {m_did}_{actual_mid} could not be sanitised: {e}")
                                    manifest_files[f"{m_did}_{actual_mid}.manifest"] = found_manifest
                                    game_data.setdefault("manifests", {})[str(m_did)] = str(actual_mid)

                                    # Check if a valid AES decryption key exists for this depot.
                                    # The key map is loaded once for the whole loop
                                    # rather than per depot - it was a SQLite read
                                    # per missing depot, which fired 8 extra queries
                                    # on Dragon's Dogma 2 alone.
                                    depot_key = (game_data.get("depots", {}).get(str(m_did)) or {}).get("key")
                                    if not depot_key and cached_depot_keys is None and DepotKeyManager:
                                        try:
                                            cached_depot_keys = DepotKeyManager.get_instance().get_depot_keys(
                                                str(game_data.get("appid", ""))
                                            ) or {}
                                        except Exception:
                                            cached_depot_keys = {}
                                    if not depot_key and cached_depot_keys:
                                        depot_key = cached_depot_keys.get(str(m_did))

                                    if depot_key:
                                        if str(m_did) not in filtered_depots:
                                            filtered_depots[str(m_did)] = {"key": depot_key, "desc": m_name, "system": None}
                                        else:
                                            filtered_depots[str(m_did)]["key"] = depot_key
                                        refetched_depots.append(str(m_did))
                                        if str(m_did) in missing_from_hubcap:
                                            missing_from_hubcap.remove(str(m_did))
                                        if str(m_did) in missing_depots_info:
                                            del missing_depots_info[str(m_did)]
                                        try:
                                            from managers.db_manager import DatabaseManager
                                            DatabaseManager().clear_missing_hubcap_depot(str(game_data.get("appid")), str(m_did))
                                        except Exception as e:
                                            logger.debug(f"[ProcessZipTask] could not clear recovered depot {m_did} from the DB: {e}")
                                        logger.info(
                                            f"[ProcessZipTask] Seamlessly integrated recovered depot {m_did} ({m_name}) with manifest {actual_mid} and valid decryption key"
                                        )
                                    else:
                                        missing_depots_info.setdefault(str(m_did), {})["hubcap_status"] = "missing_key"
                                        missing_depots_info[str(m_did)]["name"] = m_name
                                        logger.warning(
                                            f"[ProcessZipTask] Depot {m_did} ({m_name}) has manifest {actual_mid} but lacks AES decryption key. "
                                            "Depot remains unavailable for download."
                                        )
                                else:
                                    missing_depots_info.setdefault(str(m_did), {})["hubcap_status"] = "missing"

                            if refetched_depots:
                                game_data["refetched_depots"] = refetched_depots

                            if missing_from_hubcap:
                                logger.warning(
                                    f"[DepotCheck {game_data.get('appid')}] Hubcap manifest is missing "
                                    f"{len(missing_from_hubcap)} official depot(s) listed on Steam: {missing_from_hubcap}"
                                )
                                game_data["missing_depots_from_hubcap"] = missing_from_hubcap
                                game_data["missing_depots_info"] = missing_depots_info

                                # Persist the missing depots to DB so future update-checks can
                                # use /contents (0 quota) to detect if Hubcap has added them back
                                _depots_to_track = []
                                for _m_did in missing_from_hubcap:
                                    _m_info = missing_depots_info.get(str(_m_did), {})
                                    # Only track if we have a manifest_id to re-fetch with later
                                    _m_mid = None
                                    for _fetch_did, _fetch_mid, _fetch_name in depot_comp.get("missing_for_fetch", []):
                                        if str(_fetch_did) == str(_m_did):
                                            _m_mid = str(_fetch_mid)
                                            break
                                    if _m_mid:
                                        _depots_to_track.append({
                                            "depot_id": str(_m_did),
                                            "manifest_id": _m_mid,
                                            "depot_name": _m_info.get("name") or f"Depot {_m_did}",
                                        })
                                if _depots_to_track:
                                    try:
                                        from managers.db_manager import DatabaseManager
                                        DatabaseManager().upsert_missing_hubcap_depots(
                                            str(game_data.get("appid", "")), _depots_to_track
                                        )
                                    except Exception as _dbe:
                                        logger.debug(f"[ProcessZipTask] Failed to persist missing depots to DB: {_dbe}")

                        enriched_depots = {}
                        filter_soundtracks = get_settings().value("filter_soundtracks", True, type=bool)
                        db_enrichments = {}
                        try:
                            from managers.db_manager import DatabaseManager
                            db_enrichments = DatabaseManager().get_depot_enrichments(str(game_data.get("appid", "")))
                        except Exception as e:
                            logger.debug(f"[ProcessZipTask] depot enrichments unavailable: {e}")
                        # Placeholder depots resolved through Store child
                        # apps above take precedence (they were persisted to
                        # the same cache, but merge anyway in case the save
                        # was unavailable).
                        if resolved_enrichments:
                            db_enrichments = {**db_enrichments, **resolved_enrichments}

                        for depot_id, lua_data in filtered_depots.items():
                            final_depot_data = {"key": lua_data["key"]}
                            details = api_details.get(str(depot_id))
                            base_appid = str(game_data.get("appid", "")).strip()

                            # 1. Start with Lua/Hubcap description as initial candidate
                            raw_lua_desc = lua_data.get("desc") or ""

                            # 2. Check local SQLite DB enrichment (first priority on disk)
                            e_info = db_enrichments.get(str(depot_id))
                            if not e_info and details and details.get("dlcappid"):
                                dlcapp_cand = str(details["dlcappid"]).strip()
                                if dlcapp_cand != base_appid:
                                    e_info = db_enrichments.get(dlcapp_cand)

                            base_description = ""
                            if e_info and e_info.get("name"):
                                e_dlc = str(e_info.get("dlcappid") or "").strip()
                                is_actually_dlc = bool(e_info.get("is_dlc")) and str(depot_id) != base_appid and e_dlc != base_appid
                                if is_actually_dlc:
                                    dlc_prefix = f"[DLC {e_dlc}]" if e_dlc else "[DLC]"
                                    if dlc_prefix.lower() not in e_info["name"].lower():
                                        base_description = f"{dlc_prefix} {e_info['name']}"
                                    else:
                                        base_description = e_info["name"]
                                else:
                                    base_description = e_info["name"]

                            if e_info:
                                is_actually_dlc = bool(e_info.get("is_dlc")) and str(depot_id) != base_appid and str(e_info.get("dlcappid") or "").strip() != base_appid
                                if not details and e_info.get("oslist"):
                                    final_depot_data["oslist"] = e_info["oslist"]
                                if not details and e_info.get("osarch"):
                                    final_depot_data["osarch"] = e_info["osarch"]
                                if e_info.get("size_bytes"):
                                    final_depot_data["size"] = e_info["size_bytes"]
                                if e_info.get("size_str"):
                                    final_depot_data["size_str"] = e_info["size_str"]
                                if is_actually_dlc:
                                    final_depot_data["is_dlc"] = True

                            # 3. Check live Steam PICS name: if present and valid, it takes priority or fills missing
                            if details and details.get("name"):
                                pics_name = str(details["name"]).strip()
                                is_pics_generic = bool(re.match(r"^(?:\[.*?\]\s*)?Depot \d+$", pics_name, re.IGNORECASE))
                                if pics_name and not is_pics_generic:
                                    base_description = pics_name

                            # 4. Fallback to Lua/Hubcap description if still empty or generic
                            if not base_description or bool(re.match(r"^(?:\[.*?\]\s*)?Depot \d+$", base_description, re.IGNORECASE)):
                                if raw_lua_desc and not bool(re.match(r"^(?:\[.*?\]\s*)?Depot \d+$", raw_lua_desc, re.IGNORECASE)):
                                    base_description = raw_lua_desc

                            # 5. Fallback to depots.ini as strictly the LAST offline fallback
                            if not base_description or bool(re.match(r"^(?:\[.*?\]\s*)?Depot \d+$", base_description, re.IGNORECASE)):
                                ini_desc = known_depot_descriptions.get(depot_id)
                                if ini_desc:
                                    base_description = ini_desc
                                elif not base_description:
                                    # The base app's own primary depot carries
                                    # no name in PICS/SteamCMD/SteamDB (name is
                                    # None everywhere), so label it with the
                                    # game name instead of "Depot <n>". Only
                                    # for depots the base app itself lists
                                    # with manifests and no DLC/language
                                    # attribution - shared redistributables
                                    # and language depots keep the generic
                                    # label rather than the game title.
                                    _game_name = str(game_data.get("game_name") or "").strip()
                                    _is_base_primary = bool(
                                        details
                                        and (details.get("manifests") or details.get("manifest_id"))
                                        and not details.get("dlcappid")
                                        and not details.get("is_dlc")
                                        and not details.get("language")
                                    )
                                    base_description = (
                                        _game_name if (_game_name and _is_base_primary)
                                        else f"Depot {depot_id}"
                                    )

                            # Normalized sizes first: "0" from the API is a
                            # placeholder (empty manifest), not a real size,
                            # and must not shadow a positive LUA/bundle size.
                            _api_size = None
                            if details:
                                _size_candidates = [details.get("size")]
                                _d_manifests = details.get("manifests")
                                if isinstance(_d_manifests, dict) and _d_manifests:
                                    _branch_entry = _d_manifests.get(
                                        game_data.get("branch", "public")
                                    ) or _d_manifests.get("public")
                                    if isinstance(_branch_entry, dict):
                                        _size_candidates.append(
                                            _branch_entry.get("download")
                                        )
                                        _size_candidates.append(
                                            _branch_entry.get("size")
                                        )
                                _size_candidates.append(details.get("maxsize"))
                                for _candidate in _size_candidates:
                                    _api_size = _positive_int_size(_candidate)
                                    if _api_size is not None:
                                        break
                            _manifest_sizes = game_data.get("manifest_sizes") or {}
                            _lua_size = _positive_int_size(
                                _manifest_sizes.get(depot_id)
                                if isinstance(_manifest_sizes, dict)
                                else None
                            )
                            if _lua_size is None and isinstance(
                                _manifest_sizes, dict
                            ):
                                _lua_size = _positive_int_size(
                                    _manifest_sizes.get(str(depot_id))
                                )
                            _skip_api_manifest = bool(
                                details
                                and _api_size is None
                                and _lua_size is not None
                            )

                            if details:
                                tags = []
                                if details.get("oslist"):
                                    tags.append(f"[{details['oslist'].upper()}]")
                                if details.get("steamdeck"):
                                    tags.append("[DECK]")

                                if details.get("language"):
                                    base_description += (
                                        f" ({details['language'].capitalize()})"
                                    )

                                final_description = (
                                    " ".join(tags) + " " + base_description
                                    if tags
                                    else base_description
                                )

                                final_depot_data["oslist"] = details.get("oslist")
                                if details.get("osarch"):
                                    final_depot_data["osarch"] = details.get("osarch")
                                final_depot_data["language"] = details.get("language") or (
                                    (e_info or {}).get("language")
                                )
                                if not _skip_api_manifest:
                                    if details.get("manifests"):
                                        final_depot_data["manifests"] = details["manifests"]
                                    if details.get("manifest_id"):
                                        final_depot_data["manifest_id"] = str(details["manifest_id"])
                                else:
                                    logger.warning(
                                        f"[ProcessZipTask] Depot {depot_id}: skipping API manifest/GID "
                                        f"(size 0/missing but LUA size {_lua_size} > 0); "
                                        "keeping bundle manifest identity."
                                    )
                                    _bundle_manifests = game_data.get("manifests") or {}
                                    _bundle_gid = None
                                    if isinstance(_bundle_manifests, dict):
                                        _bundle_gid = _bundle_manifests.get(
                                            depot_id
                                        ) or _bundle_manifests.get(str(depot_id))
                                    if _bundle_gid:
                                        final_depot_data["manifest_id"] = str(
                                            _bundle_gid
                                        )
                                dlcappid_val = str(details.get("dlcappid") or "").strip()
                                if not dlcappid_val:
                                    # Enrichment-only attribution (e.g. a
                                    # Store child-app resolver record): keep
                                    # the owning app id for classification.
                                    dlcappid_val = str((e_info or {}).get("dlcappid") or "").strip()
                                if dlcappid_val:
                                    final_depot_data["dlcappid"] = dlcappid_val
                                is_dlc_flag = bool(details.get("is_dlc"))
                                if (dlcappid_val and dlcappid_val != base_appid) or (is_dlc_flag and str(depot_id) != base_appid and dlcappid_val != base_appid):
                                    final_depot_data["is_dlc"] = True
                                _details_name = str(details.get("name") or "").strip()
                                if _details_name and not re.fullmatch(
                                    r"(?:\[.*?\]\s*)?Depot\s+\d+", _details_name, re.IGNORECASE
                                ):
                                    final_depot_data["name"] = details["name"]
                                elif base_description:
                                    final_depot_data["name"] = base_description
                            else:
                                final_description = base_description
                                if base_description:
                                    final_depot_data["name"] = base_description
                                # No API details for this depot (e.g. resolved
                                # via Store child apps): carry the enrichment's
                                # classification fields through so the depot
                                # selector's DLC/language detection sees them.
                                if e_info:
                                    if e_info.get("dlcappid"):
                                        final_depot_data["dlcappid"] = str(e_info["dlcappid"])
                                    if e_info.get("language"):
                                        final_depot_data["language"] = e_info["language"]

                            if filter_soundtracks:
                                lower_desc = final_description.lower()
                                if "soundtrack" in lower_desc or re.search(
                                    r"\bost\b", lower_desc
                                ):
                                    logger.info(
                                        f"Filtering out soundtrack depot {depot_id} ('{final_description}')."
                                    )
                                    continue

                            if _api_size is not None:
                                final_depot_data["size"] = str(_api_size)
                                logger.debug(
                                    f"Using API size for depot {depot_id}: {_api_size}"
                                )
                            else:
                                if _lua_size is not None:
                                    final_depot_data["size"] = str(_lua_size)
                                    logger.debug(
                                        f"Using LUA fallback size for depot {depot_id}: {_lua_size}"
                                    )
                                else:
                                    logger.debug(
                                        f"No size found for depot {depot_id} in API or LUA."
                                    )

                            final_depot_data["desc"] = final_description
                            enriched_depots[depot_id] = final_depot_data

                        game_data["depots"] = enriched_depots

                # Editions are resolved by the depot selector when it opens (offline
                # first, store tiers on demand), so the zip task does not block here.

                if not game_data.get("game_name"):
                    _fallback_name = f"App_{game_data.get('appid', 'Unknown')}"
                    game_data["game_name"] = _fallback_name
                    logger.warning(
                        f"Could not determine game name from Lua or API. Fallback to {_fallback_name}"
                    )

                if manifest_files:
                    # Per-run private dir: the fixed shared mistwalker_manifests
                    # dir is a read-only legacy fallback for other consumers,
                    # never written here (concurrent jobs must not collide).
                    from utils.manifest_resolver import write_validated_manifest_bytes
                    manifest_dir = tempfile.mkdtemp(prefix="mistwalker_manifests_")
                    for name, content in manifest_files.items():
                        parts = name.replace(".manifest", "").split("_")
                        exp_did = parts[0] if len(parts) == 2 and parts[0].isdigit() else None
                        exp_gid = parts[1] if len(parts) == 2 and parts[1].isdigit() else None
                        ok, reason, _ = write_validated_manifest_bytes(
                            os.path.join(manifest_dir, name),
                            content,
                            expected_depot_id=exp_did,
                            expected_manifest_id=exp_gid,
                            allow_zip=True,
                            sanitize=True,
                        )
                        if not ok:
                            logger.warning(
                                f"[ProcessZipTask] Skipping invalid manifest {name} during per-run staging: {reason}"
                            )
                    game_data["_manifest_dir"] = manifest_dir

            if require_proxy:
                # Retain the boolean job policy (never the URL) so ANY
                # queued reparse of this result reacquires its own lease
                # instead of going direct.
                game_data["_require_proxy"] = True
            logger.info("Zip processing task completed successfully.")
            return game_data
        except Exception as e:
            if require_proxy:
                # Sanitized boundary: log only the redacted message and
                # raise a NEW exception carrying it. Re-raising the original
                # would let TaskRunner/caller tracebacks (exc_info,
                # format_exc) print a credentialed proxy URL from the
                # original exception/context chain.
                msg = redact_proxy_text(e, proxy_url=proxy_url)
                logger.error(f"Zip processing failed: {msg}")
                raise RuntimeError(msg) from None
            logger.error(f"Zip processing failed: {e}", exc_info=True)
            raise
