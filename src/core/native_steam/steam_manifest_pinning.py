"""
steam_manifest_pinning.py
=========================
Modular utility for managing ManifestIds overrides in SLSsteam config.yaml.

SLSsteam hooks the Steam client to override the manifest GID requested for
specific depots. By writing depot-to-manifest mappings under the ManifestIds
section of config.yaml, Steam will download historical or pinned versions
via download.lua, and will be locked from auto-updating those depots.
"""

import logging
import os
import re
import zipfile
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from utils.settings import get_settings
from utils.yaml_config_manager import _atomic_write, _get_section_bounds, _normalize_flow_sections

logger = logging.getLogger(__name__)

# Job-scoped pin intent. This describes the choice made in the install dialog
# for THIS job only and is never persisted, so a later pin is not dictated by
# the previous download's decision.
PIN_MODE_KEY = "_pin_mode"
PIN_MODE_LATEST = "latest"
PIN_MODE_PINNED = "pinned"


def pin_mode_for(pinned: Optional[bool]) -> Optional[str]:
    """Translate a caller's tri-state pin choice into a job-scoped mode.

    True means "pin the selected build", False means "install the latest build
    and leave no pins behind", None means "no explicit choice in this job".
    """
    if pinned is None:
        return None
    return PIN_MODE_PINNED if pinned else PIN_MODE_LATEST


def is_unpinned_job(game_data: Optional[Dict[str, Any]]) -> bool:
    """True only when this job explicitly asked for the latest, unpinned build."""
    if not isinstance(game_data, dict):
        return False
    return str(game_data.get(PIN_MODE_KEY) or "").strip().lower() == PIN_MODE_LATEST


def get_manifest_ids_with_comments(config_path: Path) -> Dict[str, Tuple[str, str]]:
    """Parse and return all current ManifestIds mappings with comments from config.yaml: {depot_id: (gid, comment)}."""
    if not config_path.exists():
        return {}

    try:
        content = _normalize_flow_sections(
            config_path.read_text(encoding="utf-8", errors="ignore")
        )
    except OSError as e:
        logger.error(f"[ManifestPinning] Failed to read {config_path}: {e}")
        return {}

    bounds = _get_section_bounds(content, "ManifestIds")
    if not bounds:
        return {}

    _, content_start, section_end = bounds
    section_text = content[content_start:section_end]

    result: Dict[str, Tuple[str, str]] = {}
    for line in section_text.splitlines():
        comment = ""
        if "#" in line:
            parts = line.split("#", 1)
            line_part = parts[0].strip()
            comment = parts[1].strip()
        else:
            line_part = line.strip()

        if not line_part or ":" not in line_part:
            continue
        parts = line_part.split(":", 1)
        depot_id = parts[0].strip()
        gid = parts[1].strip().strip('"').strip("'")
        if depot_id.isdigit() and gid.isdigit():
            result[depot_id] = (gid, comment)

    return result


def get_manifest_ids(config_path: Path) -> Dict[str, str]:
    """Parse and return all current ManifestIds mappings from config.yaml."""
    full_map = get_manifest_ids_with_comments(config_path)
    return {d: gid for d, (gid, _) in full_map.items()}


def normalize_manifest_overrides(overrides: Any) -> Dict[str, str]:
    """
    Normalize a depot-override mapping into ``{depot_id: manifest_gid}``.

    Accepts both ``{"111": "222"}`` and ``{"111": {"manifest_id": "222"}}``
    shapes. Only pairs where both ids are positive integers are kept: GID 0
    means "unknown" in an adopted ACF and must never be pinned.
    """
    normalized: Dict[str, str] = {}
    if not isinstance(overrides, dict):
        return normalized
    for d, info in overrides.items():
        depot_id = str(d).strip()
        if isinstance(info, dict):
            gid = info.get("manifest_id") or info.get("gid", "")
        else:
            gid = info
        gid_str = str(gid).strip() if gid is not None else ""
        if (
            depot_id.isdigit()
            and int(depot_id) > 0
            and gid_str.isdigit()
            and int(gid_str) > 0
        ):
            normalized[depot_id] = gid_str
    return normalized


def set_manifest_ids(
    config_path: Path,
    manifest_map: Dict[str, str],
    comment: str = "",
) -> bool:
    """
    Atomically add or update depot manifest GIDs under the ManifestIds section.
    Preserves other existing ManifestIds entries, comments, and other sections.
    """
    manifest_map = normalize_manifest_overrides(manifest_map)
    if not manifest_map:
        return True

    try:
        config_path = Path(config_path)
        if not config_path.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
            content = "Plugins: yes\nManifestIds:\n"
        else:
            content = _normalize_flow_sections(
                config_path.read_text(encoding="utf-8", errors="ignore")
            )

        # Read existing ManifestIds with comments
        current_map = get_manifest_ids_with_comments(config_path)
        # Merge new mappings
        for d, gid in manifest_map.items():
            current_map[str(d)] = (str(gid), comment.strip())

        # Format new ManifestIds block preserving comments
        lines = ["ManifestIds:"]
        for d in sorted(current_map.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            gid, c = current_map[d]
            suffix = f" # {c}" if c else ""
            lines.append(f"  {d}: {gid}{suffix}")
        new_block = "\n".join(lines) + "\n"

        bounds = _get_section_bounds(content, "ManifestIds")
        if bounds:
            content = content[: bounds[0]] + new_block + content[bounds[2] :]
        else:
            content = content.rstrip() + "\n\n" + new_block

        if not _atomic_write(config_path, content):
            logger.error(f"[ManifestPinning] Failed to atomic-write {config_path}")
            return False

        logger.info(
            f"[ManifestPinning] Successfully updated {len(manifest_map)} manifest ID(s) in {config_path}"
        )
        return True

    except Exception as e:
        logger.exception(f"[ManifestPinning] Error setting manifest IDs: {e}")
        return False


def remove_manifest_ids(config_path: Path, depot_ids: List[str]) -> bool:
    """Remove specific depot IDs from the ManifestIds section in config.yaml, preserving comments for remaining entries."""
    if not config_path or not depot_ids:
        return True

    try:
        config_path = Path(config_path)
        if not config_path.exists():
            return True
        content = _normalize_flow_sections(
            config_path.read_text(encoding="utf-8", errors="ignore")
        )
        bounds = _get_section_bounds(content, "ManifestIds")
        if not bounds:
            return True

        current_map = get_manifest_ids_with_comments(config_path)
        depot_set = set(str(d) for d in depot_ids)

        # Filter out requested depots
        remaining_map = {d: val for d, val in current_map.items() if d not in depot_set}

        if len(remaining_map) == len(current_map):
            return True  # Nothing changed

        if remaining_map:
            lines = ["ManifestIds:"]
            for d in sorted(remaining_map.keys(), key=lambda x: int(x) if x.isdigit() else 0):
                gid, c = remaining_map[d]
                suffix = f" # {c}" if c else ""
                lines.append(f"  {d}: {gid}{suffix}")
            new_block = "\n".join(lines) + "\n"
        else:
            new_block = "ManifestIds:\n"

        content = content[: bounds[0]] + new_block + content[bounds[2] :]
        if not _atomic_write(config_path, content):
            return False

        logger.info(f"[ManifestPinning] Removed {len(depot_ids)} depot manifest(s) from {config_path}")
        return True

    except Exception as e:
        logger.exception(f"[ManifestPinning] Error removing manifest IDs: {e}")
        return False


def resolve_pinned_manifests(game_data: Dict[str, Any], appid: str) -> Dict[str, str]:
    """
    Check if this game or job has a pinned build / manifest overrides,
    and return the mapping of {depot_id_str: manifest_gid_str}.

    Returns empty dict if the game is set to download latest unpinned version.
    """
    settings = get_settings()
    appid_str = str(appid)

    # 0. A job that asked for the latest build never pins, even when the game
    #    still carries stored pins or overrides from an earlier install.
    if is_unpinned_job(game_data):
        logger.info(
            f"[ManifestPinning] Latest build requested for {appid_str}: ignoring stored pins."
        )
        return {}

    # 1. Determine if this job is pinned. config.yaml is authoritative for
    # AT0-M pins, so a ManifestIds entry counts even when QSettings drifted.
    try:
        from utils.yaml_config_manager import get_user_config_path
        _cfg_path = get_user_config_path()
        config_pins = get_manifest_ids(Path(_cfg_path)) if _cfg_path else {}
    except Exception as e:
        logger.debug(f"[ManifestPinning] Could not read ManifestIds from config.yaml: {e}")
        config_pins = {}

    is_pinned = (
        game_data.get("pin_build") is True
        or game_data.get("_pin_build") is True
        or game_data.get("is_rollback") is True
        or settings.value(f"pin_build/{appid_str}", False, type=bool)
    )
    if not is_pinned:
        try:
            is_pinned = is_atom_game_pinned_in_config(
                appid_str, game_data=game_data, manifest_ids=config_pins
            )
        except Exception as e:
            logger.debug(f"[ManifestPinning] Config pin detection failed for {appid_str}: {e}")

    if not is_pinned:
        return {}

    manifest_map: Dict[str, str] = {}

    # 2. Explicit manifest_overrides (Voices / Build Selector) are authoritative:
    # never supplement them with stale or latest GIDs from another source.
    overrides = normalize_manifest_overrides(game_data.get("manifest_overrides"))
    if overrides:
        logger.info(
            f"[ManifestPinning] Resolved {len(overrides)} explicit pinned manifest(s) for {appid_str}: {overrides}"
        )
        return overrides

    # 2b. Seed from the pins already stored in config.yaml for this game's depots
    # so re-patching an install keeps them when supplement lookups come up empty.
    if config_pins:
        try:
            for d in get_atom_game_depot_ids(appid_str, game_data=game_data):
                gid = config_pins.get(d)
                if gid and str(gid).isdigit() and int(str(gid)) > 0:
                    manifest_map[d] = str(gid)
        except Exception as e:
            logger.debug(f"[ManifestPinning] Config pin seeding failed for {appid_str}: {e}")

    # 3. Check depots structure in game_data
    gd_depots = game_data.get("depots")
    if isinstance(gd_depots, dict):
        for depot_id, depot_info in gd_depots.items():
            if isinstance(depot_info, dict):
                gid = depot_info.get("manifest_id") or depot_info.get("gid")
                if (
                    gid
                    and str(gid).isdigit()
                    and int(str(gid)) > 0
                    and str(depot_id) not in manifest_map
                ):
                    manifest_map[str(depot_id)] = str(gid)

    # 4. Check installed appmanifest acf on disk if available
    try:
        from utils.steam_acf import find_appmanifest_path, parse_acf_file
        acf_path = find_appmanifest_path(game_data, appid_str)
        if acf_path and os.path.exists(acf_path):
            acf_data = parse_acf_file(acf_path)
            for did, dinfo in (acf_data.get("AppState", {}).get("InstalledDepots") or {}).items():
                if isinstance(dinfo, dict):
                    mid = dinfo.get("manifest")
                    if (
                        mid
                        and str(mid).isdigit()
                        and int(str(mid)) > 0
                        and str(did) not in manifest_map
                        and str(did) != appid_str
                    ):
                        manifest_map[str(did)] = str(mid)
    except Exception as e:
        logger.debug(f"[ManifestPinning] ACF manifest scan fallback error: {e}")

    # 5. Check local .DepotDownloader directory for *.manifest files
    try:
        from utils.plugin_games import _resolve_install_path
        install_path = _resolve_install_path(game_data)
        if install_path:
            for sub in (".DepotDownloader", ".assella", ".accela"):
                dd_dir = os.path.join(install_path, sub)
                if os.path.isdir(dd_dir):
                    for fname in os.listdir(dd_dir):
                        m_file = re.match(r"^(\d+)_(\d+)\.manifest$", fname)
                        if m_file:
                            did, mid = m_file.group(1), m_file.group(2)
                            if (
                                int(mid) > 0
                                and did not in manifest_map
                                and did != appid_str
                            ):
                                manifest_map[did] = mid
    except Exception as e:
        logger.debug(f"[ManifestPinning] .DepotDownloader manifest scan error: {e}")

    # 6. Supplement / discover from cached hubcap manifest bundles for this build/game
    try:
        from utils.build_identity import read_installed_build
        from utils.helpers import get_base_path

        hubcap_dir = Path(get_base_path()) / "hubcap_manifests"
        if hubcap_dir.exists():
            build_id = str(
                game_data.get("buildid")
                or (read_installed_build(appid_str, settings=settings) if settings else "")
            ).strip()
            zips = []
            if build_id:
                specific = hubcap_dir / f"accela_fetch_{appid_str}_build_{build_id}.zip"
                if specific.exists():
                    zips.append(specific)
            zips.extend(hubcap_dir.glob(f"accela_fetch_{appid_str}*.zip"))
            for z_path in zips:
                try:
                    with zipfile.ZipFile(z_path, "r") as zf:
                        for name in zf.namelist():
                            base_name = os.path.basename(name)
                            m_file = re.match(r"^(\d+)_(\d+)\.manifest$", base_name)
                            if m_file:
                                did, mid = m_file.group(1), m_file.group(2)
                                if (
                                    int(mid) > 0
                                    and did not in manifest_map
                                    and did != appid_str
                                ):
                                    manifest_map[did] = mid
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"[ManifestPinning] Zip manifest scan fallback error: {e}")

    if manifest_map:
        logger.info(
            f"[ManifestPinning] Resolved {len(manifest_map)} pinned manifest(s) for {appid_str}: {manifest_map}"
        )

    return manifest_map



def get_atom_game_depot_ids(appid: str, game_data: Optional[Dict[str, Any]] = None) -> set:
    """Collect non-shared depot IDs belonging to an AT0-M game (from plugin_library, game_data, and ACF)."""
    appid_str = str(appid).strip()
    depots = set()

    try:
        from utils.plugin_games import get_plugin_game, SHARED_REDISTS
    except Exception:
        SHARED_REDISTS = set()
        get_plugin_game = None

    if get_plugin_game is not None:
        try:
            rec = get_plugin_game(appid_str)
            if isinstance(rec, dict):
                for d in rec.get("depots") or []:
                    ds = str(d).strip()
                    if ds.isdigit() and ds != appid_str and ds not in SHARED_REDISTS:
                        depots.add(ds)
        except Exception as e:
            logger.debug(f"[ManifestPinning] plugin_library depot lookup failed for {appid_str}: {e}")

    if isinstance(game_data, dict):
        raw_deps = game_data.get("depots")
        if isinstance(raw_deps, dict):
            for d in raw_deps.keys():
                ds = str(d).strip()
                if ds.isdigit() and ds != appid_str and ds not in SHARED_REDISTS:
                    depots.add(ds)
        elif isinstance(raw_deps, (list, tuple, set)):
            for d in raw_deps:
                ds = str(d).strip()
                if ds.isdigit() and ds != appid_str and ds not in SHARED_REDISTS:
                    depots.add(ds)

    try:
        from utils.steam_acf import find_appmanifest_path, parse_acf_file
        acf_path = find_appmanifest_path(game_data or {}, appid_str)
        if acf_path and os.path.exists(acf_path):
            acf_data = parse_acf_file(acf_path)
            for d in (acf_data.get("AppState", {}).get("InstalledDepots") or {}).keys():
                ds = str(d).strip()
                if ds.isdigit() and ds != appid_str and ds not in SHARED_REDISTS:
                    depots.add(ds)
    except Exception as e:
        logger.debug(f"[ManifestPinning] ACF depot lookup failed for {appid_str}: {e}")

    return depots


def is_atom_game_pinned_in_config(
    appid: str,
    game_data: Optional[Dict[str, Any]] = None,
    config_path: Optional[Path] = None,
    manifest_ids: Optional[Dict[str, str]] = None,
) -> bool:
    """Pure read-only predicate: True if any non-shared depot of an AT0-M game is pinned in ManifestIds."""
    appid_str = str(appid).strip()
    if not appid_str:
        return False

    if manifest_ids is None:
        if config_path is None:
            try:
                from utils.yaml_config_manager import get_user_config_path
                config_path = get_user_config_path()
            except Exception as e:
                logger.debug(f"[ManifestPinning] Could not resolve config path: {e}")
                return False
        manifest_ids = get_manifest_ids(Path(config_path))

    if not manifest_ids:
        return False

    game_depots = get_atom_game_depot_ids(appid_str, game_data=game_data)
    for d in game_depots:
        gid = manifest_ids.get(d)
        if gid and str(gid).isdigit() and int(str(gid)) > 0:
            return True
    return False
