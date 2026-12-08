"""Headless SLSsteam registration helpers for native Steam handoff/downloads.

This module owns config-directory resolution, the atomic ``config.yaml`` patch,
and log polling. It deliberately has no Qt or task lifecycle dependency so the
handoff path can register a game without constructing a QObject.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PatchResult:
    """Outcome of a single atomic SLSsteam config patch."""

    ok: bool
    backup_path: Optional[Path] = None
    unkeyed_depots: Tuple[str, ...] = ()


def resolve_sls_config_dir() -> Optional[Path]:
    """Return the active SLSsteam config directory, creating the native path."""
    try:
        from core.steam_helpers import get_steam_env
        env = get_steam_env()
        if env.sls_config_dir and env.sls_config_dir.is_dir():
            return env.sls_config_dir
    except Exception as e:
        logger.debug("[SLSRegistration] SLS config dir lookup failed: %s", e)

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
        logger.debug("[SLSRegistration] Could not create %s: %s", native, e)
        return None


def get_sls_log_path() -> Path:
    """Return the SLSsteam log path."""
    try:
        from core.steam_helpers import get_steam_env
        return get_steam_env().sls_log_path
    except Exception as e:
        logger.debug("[SLSRegistration] SLS log path lookup failed: %s", e)
    flatpak_log = Path.home() / ".var/app/com.valvesoftware.Steam/.SLSsteam.log"
    native_log = Path.home() / ".SLSsteam.log"
    return flatpak_log if flatpak_log.exists() else native_log


def patch_sls_config(
    config_path: Path,
    appid: str,
    game_name: str,
    depot_keys: Dict[str, str],
    selected_depots: Optional[List[str]] = None,
    game_data: Optional[Dict[str, Any]] = None,
    dlc_appids: Optional[List[str]] = None,
    pinned_manifests: Optional[Dict[str, str]] = None,
) -> PatchResult:
    """
    Patch SLSsteam config.yaml in a single atomic write with:
      - Plugins: yes
      - AdditionalApps: [appid] or [dlc_appids] (if DLC-only mode)
      - AdditionalDepots: [depot_ids] with readable comments (# Game [Desc] (AppID))
      - DecryptionKeys: {depot/app: key}

    The whole read-modify-write runs under ``config_write_lock``, the same
    process-local lock ``BatchConfigEditor`` holds, so a concurrent AT0-M edit
    cannot interleave between our read and our write and lose either change.
    """
    from utils.yaml_config_manager import config_write_lock

    with config_write_lock(config_path):
        return _patch_sls_config_locked(
            config_path,
            appid,
            game_name,
            depot_keys,
            selected_depots=selected_depots,
            game_data=game_data,
            dlc_appids=dlc_appids,
            pinned_manifests=pinned_manifests,
        )


def _patch_sls_config_locked(
    config_path: Path,
    appid: str,
    game_name: str,
    depot_keys: Dict[str, str],
    selected_depots: Optional[List[str]] = None,
    game_data: Optional[Dict[str, Any]] = None,
    dlc_appids: Optional[List[str]] = None,
    pinned_manifests: Optional[Dict[str, str]] = None,
) -> PatchResult:
    """Body of :func:`patch_sls_config`; callers must already hold the config lock."""
    backup_path: Optional[Path] = None
    unkeyed_depots: List[str] = []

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
        backup_path = backup
        logger.info(f"[SLSRegistration] Backed up config.yaml to {backup}")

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
    unkeyed_depots = list(excluded_missing)
    if excluded_missing:
        logger.warning(
            f"[SLSRegistration] Excluded {len(excluded_missing)} depot(s) without keys for {appid_str}: {excluded_missing}"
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
            logger.debug(f"[SLSRegistration] Could not query DepotKeyManager for token: {e}")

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
            logger.debug(f"[SLSRegistration] Could not query DepotKeyManager for DLC tokens: {e}")

    # 4c. Format ManifestIds (for pinned/Voices builds) in the same single atomic
    # pass. Clear any stale pins belonging to this game's non-shared depots first
    # so switching pinned builds (A -> B with different depots) never leaves
    # older GIDs behind -- and so choosing "latest" really unpins the game
    # instead of leaving the previous build's ManifestIds in place.
    from core.native_steam.steam_manifest_pinning import (
        get_atom_game_depot_ids,
        is_unpinned_job,
        normalize_manifest_overrides,
    )

    unpin_requested = is_unpinned_job(game_data)
    if pinned_manifests or unpin_requested:
        pins = normalize_manifest_overrides(pinned_manifests) if pinned_manifests else {}
        if unpin_requested and pins:
            logger.warning(
                f"[SLSRegistration] Latest build requested for {appid_str}; ignoring "
                f"{len(pins)} pinned manifest(s) supplied by the caller."
            )
            pins = {}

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
            logger.debug(
                f"[SLSRegistration] Could not clear stale ManifestIds for {appid_str}: {e}"
            )

        # A pinned install with uncovered depots still fetches the live
        # manifest for them; surface that instead of silently mixing builds.
        if pins:
            try:
                uncovered = {
                    str(d).strip()
                    for d in (new_depot_ids or [])
                    if str(d).strip().isdigit()
                }
                uncovered.discard(appid_str)
                uncovered -= set(pins) | set(shared_redists)
                if uncovered:
                    logger.warning(
                        f"[SLSRegistration] {len(uncovered)} selected depot(s) have no pinned manifest "
                        f"for {appid_str}; Steam will fetch the latest build for: {sorted(uncovered)}"
                    )
            except Exception as e:
                logger.debug(
                    f"[SLSRegistration] Pin coverage check failed for {appid_str}: {e}"
                )

            pin_comment = f"{game_name} Pinned Build".strip()
            for did in sorted(pins, key=int):
                content, _ = _add_map_item_in_memory(
                    content, "ManifestIds", did, pins[did], pin_comment
                )

    # 5. Write atomically in a single pass to avoid multiple reload notifications
    if not _atomic_write(config_path, content):
        logger.error(f"[SLSRegistration] Failed to atomic-write {config_path}")
        return PatchResult(False, backup_path, tuple(unkeyed_depots))

    if is_dlc:
        remove_fake_app_id(config_path, appid_str)
        remove_launch_option(
            config_path,
            appid_str,
            markers=("netsock.so", "LD_AUDIT", "#assella-bypass"),
        )

    logger.info(f"[SLSRegistration] config.yaml successfully patched in single pass ({len(content)} chars)")
    return PatchResult(True, backup_path, tuple(unkeyed_depots))


def poll_license_unlocked(
    appid: str,
    start_offset: int,
    timeout_sec: float = 20.0,
    *,
    log_path: Optional[Path] = None,
    keep_waiting: Optional[Callable[[], bool]] = None,
) -> bool:
    """Poll the SLSsteam log for a license event for ``appid``."""
    sls_log = log_path or get_sls_log_path()
    if not sls_log.exists():
        return False

    pattern = re.compile(
        rf"(?:AppLicensesChanged.*?\b{re.escape(str(appid))}\b|Unlocked.*?\b{re.escape(str(appid))}\b)"
    )
    deadline = time.time() + timeout_sec
    curr_offset = start_offset

    while time.time() < deadline:
        if keep_waiting is not None and not keep_waiting():
            return False
        try:
            sz = sls_log.stat().st_size
            if sz > curr_offset:
                with open(sls_log, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(curr_offset)
                    for line in f:
                        if pattern.search(line):
                            logger.info("[SLSRegistration] License event confirmed: %s", line.strip())
                            return True
                curr_offset = sz
        except OSError as e:
            logger.debug("[SLSRegistration] content_log poll failed: %s", e)
        time.sleep(0.2)
    return False
