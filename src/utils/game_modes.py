"""Single source of truth for ASSella-managed vs AT0-M game classification.

An ASSella-managed install is identified by a physical marker (resolved from
.DepotDownloader, with legacy .ACCELA/.assella still recognised on read) or
an explicit ``source == "ACCELA"``. Everything else with atom/vapor/plugin
signals is Steam-managed (AT0-M): ASSella must never check it for updates —
only At0mUpdateChecker watches those for newly added depots.

Keep this logic here, not copy-pasted per call site, so the guard
(manifest_check_task), the headless filter (helper_manager) and discovery
(at0m_update_checker) can never drift apart again.
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def is_accela_managed(game: Any) -> bool:
    """True when the game dict describes an ASSella-managed install (including standalone custom folders)."""
    if not isinstance(game, dict):
        return False
    # A physical ACCELA marker is authoritative. Without one, an AT0-M /
    # plugin / Vapor signal wins over the legacy ``is_accela_install`` flag:
    # older scans stamped that flag on every managed game, including plugin
    # installs, which made is_atom_managed() reject real AT0-M games.
    if not game.get("accela_marker_path"):
        if (
            str(game.get("source") or "") in ("at0-m", "AT0-M", "plugin_native")
            or game.get("is_atom")
            or game.get("is_vapor")
            or game.get("is_plugin_game")
        ):
            return False
    return bool(
        game.get("accela_marker_path")
        or game.get("source") in ("ACCELA", "Standalone")
        or game.get("is_accela_install")
        or game.get("is_standalone")
    )


def resolve_install_layout(
    dest_path: str, game_data: Optional[Dict[str, Any]] = None
) -> Tuple[bool, str]:
    """Resolve install layout returning (is_standalone, resolved_game_directory).

    Single source of truth for determining whether an install destination / game
    is standalone, and what its final directory on disk should be.
    """
    if not dest_path:
        return False, ""

    game = game_data if isinstance(game_data, dict) else {}

    # Anything Steam or a plugin owns is never standalone: AT0-M/Vapor/plugin
    # games (which include ACCELA-managed installs, stamped is_accela_install
    # while source stays "Steam") and any game with a real appmanifest.
    if _is_steam_owned_game(game):
        is_standalone = False
    elif game.get("is_standalone") or game.get("source") == "Standalone":
        is_standalone = True
    else:
        # Everything else is decided by the destination: a path inside a Steam
        # library uses the library layout, a path outside one is standalone.
        from core.steam_helpers import is_path_in_steam_library
        is_standalone = not is_path_in_steam_library(dest_path)

    if is_standalone:
        return True, dest_path

    # For Steam library layout, nest inside steamapps/common/<installdir>.
    # A destination already inside a steamapps/common tree is a game directory,
    # not a library root, so returning it untouched avoids .../common/X/steamapps/common/...
    from utils.steam_manifest import get_install_folder_name
    folder_name = get_install_folder_name(game)
    norm = os.path.normpath(dest_path)
    common_parts = ("steamapps", "common")
    parts = Path(norm).parts
    if any(parts[i: i + 2] == common_parts for i in range(len(parts) - 1)):
        return False, dest_path

    return False, os.path.join(dest_path, "steamapps", "common", folder_name)


# Sources that mean "Steam or a plugin owns this install", so ASSella must treat
# it as a normal Steam-library game rather than a standalone custom folder.
# "ACCELA" is ASSella's own managed install inside a Steam library.
_STEAM_OWNED_SOURCES = frozenset(
    ("at0-m", "AT0-M", "Steam", "Vapor", "plugin_native", "ACCELA")
)


def _is_steam_owned_game(game: Dict[str, Any]) -> bool:
    """True when the game dict carries Steam/AT0-M/plugin ownership signals.

    Deliberately does not look at ``is_accela_install``: standalone custom
    folders carry it too, and they are the case this predicate must not catch.
    """
    return bool(
        game.get("is_atom")
        or game.get("is_vapor")
        or game.get("is_plugin_game")
        or game.get("appmanifest_path")
        or game.get("source") in _STEAM_OWNED_SOURCES
    )


def _has_steam_appmanifest(game: Dict[str, Any]) -> bool:
    """True when the app has an ``appmanifest_<appid>.acf`` in its library.

    A game can be installed outside ``steamapps/common`` (moved, custom
    library, legacy ACCELA path) and still be owned by Steam. If the manifest
    exists, Steam manages updates and uninstalling, so it is never standalone.
    """
    appid = str(game.get("appid") or "").strip()
    library_path = game.get("library_path")
    if not appid or not library_path:
        return False
    try:
        return os.path.isfile(
            os.path.join(str(library_path), "steamapps", f"appmanifest_{appid}.acf")
        )
    except OSError as e:
        logger.debug(f"[GameModes] ACF existence check failed for {appid}: {e}")
        return False


def is_standalone_game(game: Any) -> bool:
    """True when the game dict describes a Standalone Custom Folder install (decoupled from Steam/SLSsteam)."""
    if not isinstance(game, dict):
        return False
    if _is_steam_owned_game(game):
        return False
    if _has_steam_appmanifest(game):
        return False
    if game.get("is_standalone") or game.get("source") == "Standalone":
        return True
    install_path = game.get("install_path") or game.get("library_path")
    if install_path:
        is_standalone, _ = resolve_install_layout(install_path, game)
        return is_standalone
    return False


def is_atom_managed(game: Any) -> bool:
    """True when Steam (AT0-M/Vapor/plugin mode) owns updates for this game.

    Physical flags only — deliberately not keyed on the cached
    ``update_status`` string, so a stale status can never flip classification.
    Callers that also want the status string as a hint (e.g. the update
    checker facing hand-built dicts) OR it in themselves.
    """
    if not isinstance(game, dict):
        return False
    if is_accela_managed(game):
        return False
    return bool(
        game.get("is_atom")
        or game.get("is_vapor")
        or game.get("is_plugin_game")
        or game.get("source") == "at0-m"
    )


# ── Library / Game Details capability tiers ────────────────────────────────
# The Steam tab lists games ASSella does not own. Game Details used to classify
# them as "not AT0-M", which left "Verify Files", branch switching, uninstall
# and "Move to AT0-M" enabled on a Steam-managed install. Every action surface
# (library row, Game Details, tools) must resolve the same tier from the record
# itself — never from the library's `_active_tab` or an `is_steam_tab` flag,
# because details is also opened from the updates panel and terminal.
TIER_MANAGED = "managed"    # ACCELA/ASSella or AT0-M/plugin install
TIER_DLC_ONLY = "dlc_only"  # base game is Steam's; only DLC depots are registered
TIER_CATALOG = "catalog"    # unmanaged Steam catalogue entry


_DLC_ONLY_FLAG_KEYS = ("is_dlc_only", "dlc_only", "_dlc_only")


def explicit_dlc_only_flag(game: Any) -> Optional[bool]:
    """The record's own DLC-only verdict, or None when it carries none.

    Any flag set True wins: ``_dlc_only`` is a transient force-on override
    stamped on record copies (manual DLC-mode enable, scoped verify), so it
    must outrank a persisted ``is_dlc_only=False`` — same any-true contract
    as ``is_dlc_only_context``. With no True flag, an explicit False on any
    key is the verdict and must outrank the shared QSettings fallback — a
    stale ``dlc_only_mode/{appid}`` must not resurrect DLC-only mode for a
    game whose scan already resolved it as a full install.
    """
    if not isinstance(game, dict):
        return None
    seen = [bool(game.get(key)) for key in _DLC_ONLY_FLAG_KEYS if game.get(key) is not None]
    if any(seen):
        return True
    return False if seen else None


def resolve_game_tier(game: Any) -> str:
    """Resolve which set of Game Details actions a game record may expose.

    DLC-only is checked before managed/AT0-M: a native DLC-only game carries
    AT0-M flags too, but its base game still belongs to Steam, so it must never
    offer install/verify/move/uninstall for the base AppID.
    """
    if not isinstance(game, dict):
        return TIER_CATALOG

    appid = str(game.get("appid") or game.get("app_id") or "").strip()
    explicit_dlc = explicit_dlc_only_flag(game)
    dlc_only = bool(explicit_dlc)
    if explicit_dlc is None and appid and appid not in ("0", "N/A", "unknown"):
        try:
            from utils.dlc_helpers import is_dlc_only_mode

            dlc_only = is_dlc_only_mode(appid)
        except Exception as e:  # settings layer failures must not grant actions
            logger.debug(f"[GameModes] DLC-only lookup failed for {appid}: {e}")
            dlc_only = False
    if dlc_only:
        return TIER_DLC_ONLY
    if is_accela_managed(game) or is_atom_managed(game):
        return TIER_MANAGED
    return TIER_CATALOG


_ACCELA_MARKER_NAMES = (
    ".assella",
    ".ASSELLA",
    ".ACCELA",
    ".DepotDownloader",
    ".accela",
    ".depotdownloader",
)


def find_accela_marker(game_path: Optional[str]) -> Optional[str]:
    """Return the path to the ACCELA/ASSella marker inside ``game_path``, if present."""
    if not game_path:
        return None
    for marker_name in _ACCELA_MARKER_NAMES:
        candidate = os.path.join(str(game_path), marker_name)
        if os.path.exists(candidate):
            return candidate
    return None


def _canonical_path(path: Any) -> str:
    """Return a case-normalised real path, or an empty string for bad input."""
    try:
        return os.path.normcase(os.path.realpath(str(path)))
    except (OSError, TypeError, ValueError) as e:
        logger.debug(f"[GameModes] Path canonicalization failed for {path!r}: {e}")
        return ""


def _steam_library_roots() -> list:
    """Configured Steam library roots, with discovery failures treated as none."""
    try:
        from core.steam_helpers import get_steam_libraries

        return [str(root) for root in (get_steam_libraries() or []) if root]
    except Exception as e:
        logger.debug(f"[GameModes] Steam library discovery failed: {e}")
        return []


def _library_root_for_game_dir(path: str) -> Optional[str]:
    """Derive the library root from a ``<root>/steamapps/common/<game>`` path."""
    try:
        parts = Path(os.path.realpath(str(path))).parts
    except (OSError, TypeError, ValueError) as e:
        logger.debug(f"[GameModes] Could not resolve library root for {path!r}: {e}")
        return None
    for idx in range(len(parts) - 1):
        if parts[idx: idx + 2] == ("steamapps", "common"):
            return str(Path(*parts[:idx])) if idx > 0 else os.sep
    return None


def _is_steam_library_root(path: str) -> bool:
    """True when *path* is a Steam library root rather than a game folder."""
    target = _canonical_path(path)
    if not target:
        return False
    for root in _steam_library_roots():
        if target == _canonical_path(root):
            return True
    return False


def _acf_app_identity(acf_path: str) -> Tuple[str, str]:
    """Return ``(appid, installdir)`` declared by an ACF, best effort.

    ``parse_acf_file`` only surfaces InstalledDepots on its fallback path, so
    the identity fields are read directly. A named appid that does not match
    means the ACF belongs to another app and cannot vouch for the folder.
    """
    try:
        with open(acf_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError as e:
        logger.debug(f"[GameModes] Could not read ACF {acf_path}: {e}")
        return "", ""
    match_appid = re.search(r'"appid"\s+"(\d+)"', content)
    match_dir = re.search(r'"installdir"\s+"([^"]*)"', content)
    return (
        match_appid.group(1) if match_appid else "",
        match_dir.group(1).strip() if match_dir else "",
    )


def _acf_for_game_dir(appid: str, path: str) -> Optional[str]:
    """Return the appmanifest for *appid* that owns *path*, if one exists.

    The ACF must live in the same library as the game folder. Checking only
    ``appmanifest_{appid}.acf`` across every library would let a leftover ACF
    in one library vouch for a same-named folder in another.
    """
    target = _canonical_path(path)
    if not target:
        return None
    folder = os.path.basename(os.path.normpath(str(path)))
    if not folder:
        return None

    roots = _steam_library_roots()
    derived_root = _library_root_for_game_dir(path)
    if derived_root and _canonical_path(derived_root) not in {
        _canonical_path(root) for root in roots
    }:
        roots.append(derived_root)

    for root in roots:
        acf_path = os.path.join(root, "steamapps", f"appmanifest_{appid}.acf")
        expected_dir = os.path.join(root, "steamapps", "common", folder)
        if _canonical_path(expected_dir) != target or not os.path.isfile(acf_path):
            continue
        acf_appid, acf_installdir = _acf_app_identity(acf_path)
        if acf_appid and acf_appid != str(appid):
            continue
        if acf_installdir and os.path.normcase(acf_installdir) != os.path.normcase(folder):
            continue
        return acf_path
    return None

def _existing_install_evidence(
    appid: str, path: str
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Return (owned_by_appid, accela_marker, matching_acf) for *path*.

    A path is trusted only when it is not a library root and either its
    ACCELA metadata names this appid, an ACCELA marker exists (legacy installs
    have no metadata), or the ACF in the same library identifies this appid.
    """
    if not path or not os.path.isdir(str(path)) or _is_steam_library_root(path):
        return False, None, None

    try:
        from utils.assella_metadata import load_accela_metadata

        meta = load_accela_metadata(str(path))
    except Exception as e:
        logger.debug(f"[GameModes] Could not read ACCELA metadata at {path}: {e}")
        meta = None
    marker = find_accela_marker(str(path))
    if isinstance(meta, dict):
        meta_appid = str(meta.get("appid") or "").strip()
        if meta_appid:
            return meta_appid == str(appid), marker, None
    if marker:
        return True, marker, None
    acf_path = _acf_for_game_dir(str(appid), str(path))
    return bool(acf_path), None, acf_path


def resolve_installed_game_location(
    appid: Any,
    game_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Best-effort discovery of an installed game directory on disk.

    Used when opening Game Details from Recent / DB / History before or without
    a full library scan (or when ``install_path`` was omitted on ``game_data``).
    Returns a metadata subset (possibly empty) containing ``install_path`` and
    supporting fields when an existing install folder is found.
    """
    appid_str = str(appid or "").strip()
    if not appid_str or not appid_str.isdigit():
        return {}

    gd = dict(game_data) if isinstance(game_data, dict) else {}
    existing_path = gd.get("install_path")
    if existing_path and os.path.isdir(str(existing_path)):
        resolved_dir = str(existing_path)
        owned, marker, acf_path = _existing_install_evidence(appid_str, resolved_dir)
        if owned:
            out: Dict[str, Any] = {
                "install_path": resolved_dir,
                "install_dir": gd.get("install_dir") or os.path.basename(resolved_dir),
                "is_installed": True,
                "installed": True,
            }
            if not gd.get("library_path"):
                parts = Path(os.path.normpath(resolved_dir)).parts
                for idx in range(len(parts) - 2):
                    if parts[idx: idx + 2] == ("steamapps", "common"):
                        out["library_path"] = str(Path(*parts[:idx])) if idx > 0 else os.sep
                        break
                else:
                    out["library_path"] = resolved_dir
            if marker:
                out["accela_marker_path"] = marker
                out["depot_downloader_path"] = marker
            if acf_path:
                out["appmanifest_path"] = acf_path
            if marker and not (
                gd.get("is_atom") or gd.get("is_vapor") or gd.get("is_plugin_game")
            ):
                out["is_accela_install"] = True
            elif acf_path:
                out["is_accela_install"] = False
            if not gd.get("source") or gd.get("source") in ("database", "history"):
                out["source"] = "ACCELA" if marker else "Steam"
            return out

    # 1. Standalone Custom Folder records in SQLite DB
    try:
        from managers.db_manager import DatabaseManager

        s_info = DatabaseManager().get_standalone_games().get(appid_str)
        if isinstance(s_info, dict):
            inst_path = str(s_info.get("install_path") or "").strip()
            if inst_path and os.path.isdir(inst_path):
                out = {
                    "install_path": inst_path,
                    "library_path": inst_path,
                    "install_dir": os.path.basename(inst_path),
                    "is_standalone": True,
                    "is_accela_install": True,
                    "source": "Standalone",
                    "is_installed": True,
                    "installed": True,
                }
                if s_info.get("buildid"):
                    out["buildid"] = str(s_info["buildid"])
                return out
    except Exception as e:
        logger.debug(f"[GameModes] Standalone lookup failed for {appid_str}: {e}")

    # 2. Steam libraries (ACF manifest first, then physical ACCELA marker in common/<installdir>)
    try:
        from core.steam_helpers import get_steam_libraries
        from utils.steam_acf import parse_acf_file

        libraries = get_steam_libraries() or []
    except Exception as e:
        logger.debug(f"[GameModes] Steam library discovery failed: {e}")
        libraries = []

    acf_library: Optional[str] = None
    acf_path_found: Optional[str] = None
    acf_installdir: str = ""
    acf_buildid: str = ""
    acf_name: str = ""

    for lib in libraries:
        candidate_acf = os.path.join(lib, "steamapps", f"appmanifest_{appid_str}.acf")
        if os.path.isfile(candidate_acf):
            acf_library = lib
            acf_path_found = candidate_acf
            try:
                parsed = parse_acf_file(candidate_acf)
                app_state = parsed.get("AppState") if isinstance(parsed, dict) else None
                if not isinstance(app_state, dict):
                    app_state = parsed if isinstance(parsed, dict) else {}
                acf_appid = str(app_state.get("appid") or "").strip()
                if acf_appid and acf_appid != appid_str:
                    acf_library = None
                    acf_path_found = None
                    continue
                acf_installdir = str(app_state.get("installdir") or "").strip()
                acf_buildid = str(app_state.get("buildid") or "").strip()
                acf_name = str(app_state.get("name") or "").strip()
            except Exception as e:
                logger.debug(f"[GameModes] Failed to parse ACF {candidate_acf}: {e}")
            break


    candidate_dirs: list[str] = []
    for raw_name in (
        acf_installdir,
        gd.get("installdir"),
        gd.get("install_dir"),
    ):
        val = str(raw_name or "").strip()
        if val and val not in candidate_dirs:
            candidate_dirs.append(val)

    game_name_val = str(gd.get("game_name") or gd.get("name") or acf_name or "").strip()
    if game_name_val and game_name_val != f"App {appid_str}":
        try:
            from utils.steam_manifest import get_install_folder_name

            sanitized = get_install_folder_name({"game_name": game_name_val, "appid": appid_str})
            if sanitized and sanitized not in candidate_dirs:
                candidate_dirs.append(sanitized)
        except Exception as e:
            logger.debug(f"[GameModes] Could not sanitize folder name for {appid_str}: {e}")

    if libraries and candidate_dirs:
        from utils.assella_metadata import load_accela_metadata

        ordered_libs = (
            [acf_library] + [lib for lib in libraries if lib != acf_library]
            if acf_library
            else list(libraries)
        )
        for lib in ordered_libs:
            common_dir = os.path.join(lib, "steamapps", "common")
            if not os.path.isdir(common_dir):
                continue
            for folder_name in candidate_dirs:
                target_dir = os.path.join(common_dir, folder_name)
                if not os.path.isdir(target_dir):
                    continue
                marker = find_accela_marker(target_dir)
                meta = load_accela_metadata(target_dir) if marker else None
                meta_appid = str(meta.get("appid") or "").strip() if isinstance(meta, dict) else ""
                if meta_appid and meta_appid != appid_str:
                    continue
                lib_has_acf = bool(
                    acf_path_found
                    and _canonical_path(lib) == _canonical_path(acf_library)
                )
                if not lib_has_acf and not marker:
                    continue

                is_atom_flag = bool(
                    gd.get("is_atom") or gd.get("is_vapor") or gd.get("is_plugin_game")
                )
                out = {
                    "install_path": target_dir,
                    "library_path": lib,
                    "install_dir": folder_name,
                    "is_installed": True,
                    "installed": True,
                }
                if lib_has_acf:
                    out["appmanifest_path"] = acf_path_found
                    if acf_buildid:
                        out["buildid"] = acf_buildid
                if marker:
                    out["accela_marker_path"] = marker
                    out["depot_downloader_path"] = marker
                    out["is_accela_install"] = True
                    out["source"] = "ACCELA"
                elif is_atom_flag:
                    out["source"] = gd.get("source") or "at0-m"
                elif lib_has_acf:
                    out["is_accela_install"] = False
                    if not gd.get("source") or gd.get("source") in ("database", "history"):
                        out["source"] = "Steam"
                return out

    # 3. AT0-M / plugin library fallback
    try:
        from utils.plugin_games import get_atom_game_install_info

        atom_info = get_atom_game_install_info(appid_str)
        if isinstance(atom_info, dict) and atom_info.get("install_path"):
            atom_path = str(atom_info["install_path"])
            if os.path.isdir(atom_path):
                return {
                    "install_path": atom_path,
                    "library_path": atom_info.get("library_path") or "",
                    "install_dir": atom_info.get("installdir") or os.path.basename(atom_path),
                    "appmanifest_path": atom_info.get("appmanifest_path") or "",
                    "buildid": atom_info.get("buildid") or gd.get("buildid") or "",
                    "is_atom": True,
                    "is_vapor": True,
                    "is_plugin_game": True,
                    "source": "at0-m",
                    "is_installed": True,
                    "installed": True,
                }
    except Exception as e:
        logger.debug(f"[GameModes] AT0-M path lookup failed for {appid_str}: {e}")

    return {}
