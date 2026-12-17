"""Reconcile a game's saved depot manifests against what is actually installed.

The update checker compares the depot file ACCELA wrote against Steam. That file
can be wrong in two ways that both read as a permanent pending update:

* it lists a depot the current install was not downloaded with (a depot left
  behind by an earlier selection, e.g. an inherited Windows depot on a Linux
  install), so a 2021-era manifest is compared against today's Steam build;
* it hints a manifest id from before the last update, when ``.DepotDownloader``
  already holds the manifest that was written.

``.DepotDownloader/metadata.json`` records the depot list the install was made
with and the directory holds the manifests that were written, so both are better
evidence than the depot file. This module reconciles the two and reports whether
the file needs rewriting.

Qt-free on purpose: every rule is driven against plain dicts and a temp dir.
"""
import json
import logging
import os
from pathlib import Path
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def installed_manifest_id(install_path: Optional[str], depot_id: str) -> Optional[str]:
    """Return the manifest id of the newest ``{depot_id}_*.manifest`` on disk."""
    if not install_path:
        return None
    ddm_dir = os.path.join(install_path, ".DepotDownloader")
    if not os.path.isdir(ddm_dir):
        return None
    try:
        candidates = [
            fname for fname in os.listdir(ddm_dir)
            if fname.startswith(f"{depot_id}_") and fname.endswith(".manifest")
        ]
        candidates.sort(
            key=lambda f: os.path.getmtime(os.path.join(ddm_dir, f)),
            reverse=True,
        )
        for fname in candidates:
            base = fname[:-9]  # strip ".manifest"
            parts = base.split("_", 1)
            if len(parts) == 2:
                return parts[1]
    except OSError as e:
        logger.debug(f"[DepotReconcile] Could not read manifest candidates from {ddm_dir}: {e}")
    return None


def read_install_metadata(install_path: str) -> dict:
    """Read ASSella's per-install selection; never use a different library's record."""
    meta_json = Path(install_path) / ".DepotDownloader" / "metadata.json"
    try:
        if meta_json.parent.is_symlink() or meta_json.is_symlink() or not meta_json.is_file():
            return {}
        data = json.loads(meta_json.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        logger.debug(f"[DepotReconcile] Could not read metadata.json: {e}")
        return {}


def recorded_gids(metadata: dict) -> Dict[str, str]:
    selected = metadata.get("selected_depots_list")
    recorded = metadata.get("installed_manifests")
    if not isinstance(selected, list) or not selected or not isinstance(recorded, dict):
        return {}
    gids = {str(d): str(recorded.get(str(d), "")) for d in selected}
    if not all(n.isdecimal() and 0 < int(n) < 2**64 for pair in gids.items() for n in pair):
        return {}
    return gids


def reconcile_saved_depots(
    saved_depots: Dict[str, str], install_path: Optional[str]
) -> Tuple[Dict[str, str], bool]:
    """Narrow *saved_depots* to the active selection and the installed manifests.

    Returns the reconciled mapping and whether it differs from ``saved_depots``.
    A selection that would empty the mapping is ignored: a depot file is only
    better replaced by evidence, never deleted by it.
    """
    if not saved_depots or not install_path or not os.path.isdir(install_path):
        return saved_depots, False

    reconciled = dict(saved_depots)
    changed = False

    metadata = read_install_metadata(install_path)
    recorded = recorded_gids(metadata)
    if recorded:
        return recorded, recorded != saved_depots
    selected = {str(d) for d in metadata.get("selected_depots_list") or []}
    if selected:
        kept = {did: mid for did, mid in reconciled.items() if did in selected}
        if kept and kept != reconciled:
            reconciled = kept
            changed = True

    for did in list(reconciled.keys()):
        installed = installed_manifest_id(install_path, did)
        if installed and installed != reconciled[did]:
            reconciled[did] = installed
            changed = True

    return reconciled, changed


def read_depot_file(depot_file: Path) -> Dict[str, str]:
    """Read the canonical ``depot_id: manifest_id`` file, ignoring bad lines."""
    saved: Dict[str, str] = {}
    try:
        if not Path(depot_file).exists():
            return saved
        with open(depot_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or ":" not in line:
                    continue
                parts = line.split(":", 2)
                did = parts[0].strip()
                mid = parts[1].strip()
                if did and mid:
                    saved[did] = mid
    except OSError as e:
        logger.debug(f"[DepotReconcile] Could not read {depot_file}: {e}")
    return saved


def read_installed_manifests(install_path: Optional[str]) -> Dict[str, str]:
    """Newest ``{depot}_{gid}.manifest`` per depot in ``.DepotDownloader``."""
    installed: Dict[str, str] = {}
    if not install_path:
        return installed
    ddm_dir = Path(install_path) / ".DepotDownloader"
    if not ddm_dir.is_dir():
        return installed
    try:
        for mf in ddm_dir.glob("*.manifest"):
            parts = mf.stem.split("_", 1)
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            did, mid = parts
            previous = installed.get(did)
            if previous is None:
                installed[did] = mid
                continue
            try:
                if mf.stat().st_mtime > (ddm_dir / f"{did}_{previous}.manifest").stat().st_mtime:
                    installed[did] = mid
            except OSError:
                installed[did] = mid
    except OSError as e:
        logger.debug(f"[DepotReconcile] Could not scan {ddm_dir}: {e}")
    return installed


def write_depot_file(depot_file: Path, saved_depots: Dict[str, str]) -> None:
    """Rewrite a depot file in its canonical ``depot_id: manifest_id`` form."""
    depot_file.parent.mkdir(parents=True, exist_ok=True)
    with open(depot_file, "w", encoding="utf-8") as f:
        for did, mid in sorted(
            saved_depots.items(), key=lambda x: int(x[0]) if x[0].isdigit() else x[0]
        ):
            f.write(f"{did}: {mid}\n")
