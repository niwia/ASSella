"""Startup discovery and resume payload builder for interrupted omega_factor jobs.

omega_factor writes ``<output_dir>/.omega/job.json`` (with key SHA-1
fingerprints, omitting raw secrets unless ``persist_keys`` was set) and
records depot progress in the CRC-framed ``<output_dir>/.omega/journal.log``.
This module stays Qt-free so both GUI startup and headless/CLI paths can scan
candidate game folders quickly off the main thread without spawning workers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_JOB_SPEC_SCHEMA = 1
_NON_TERMINAL_STATUSES = frozenset(("running", "failed"))


@dataclass
class IncompleteOmegaJob:
    """One interrupted ``omega_factor`` download found on disk."""

    app_id: str
    game_name: str
    output_dir: str
    dest_path: str
    install_dir_name: str
    is_standalone: bool
    status: str
    saved_unix: int
    verify: bool
    depots: List[Dict[str, Any]] = field(default_factory=list)
    incomplete_depot_ids: List[str] = field(default_factory=list)
    key_fingerprints: Dict[str, str] = field(default_factory=dict)
    matched_keys: Dict[str, str] = field(default_factory=dict)
    missing_key_depots: List[str] = field(default_factory=list)
    proxy_present: bool = False
    filelist: Optional[str] = None
    filelist_available: bool = False


def key_fingerprint(key_hex: str) -> str:
    """Compute the SHA-1 fingerprint matching ``omega_factor::jobspec``."""
    return hashlib.sha1(key_hex.strip().encode("utf-8")).hexdigest()


def _replay_crc_journal(journal_path: Path) -> List[Dict[str, Any]]:
    """Replay ``[u32 len LE][u32 crc32][json]`` frames, stopping at torn tails."""
    if not journal_path.is_file():
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(journal_path, "rb") as fh:
            while True:
                header = fh.read(8)
                if len(header) < 8:
                    break
                length, expected_crc = struct.unpack("<II", header)
                if length <= 0 or length > 16 * 1024 * 1024:
                    break
                payload = fh.read(length)
                if len(payload) < length:
                    break
                if (zlib.crc32(payload) & 0xFFFFFFFF) != expected_crc:
                    break
                try:
                    rec = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as err:
                    logger.debug(
                        f"[OmegaResume] Stopping journal replay at torn JSON frame: {err}"
                    )
                    break
                if isinstance(rec, dict):
                    records.append(rec)
    except OSError as err:
        logger.debug(f"[OmegaResume] Could not read journal {journal_path}: {err}")
    return records


def find_incomplete_journal_depots(output_dir: str | Path) -> List[Dict[str, str]]:
    """Mirror ``omega_factor::find_incomplete_jobs`` on ``.omega/journal.log``."""
    records = _replay_crc_journal(Path(output_dir) / ".omega" / "journal.log")
    open_depots: Dict[int, int] = {}
    for rec in records:
        did = rec.get("depot_id")
        if did is None:
            continue
        try:
            did_int = int(did)
        except (TypeError, ValueError) as err:
            logger.debug(f"[OmegaResume] Ignoring malformed depot_id in journal: {err}")
            continue
        kind = rec.get("kind")
        if kind == "depot_started":
            mid = rec.get("manifest_id")
            if mid is not None:
                try:
                    open_depots[did_int] = int(mid)
                except (TypeError, ValueError) as err:
                    logger.debug(
                        f"[OmegaResume] Ignoring malformed manifest_id in journal: {err}"
                    )
        elif kind == "depot_completed":
            open_depots.pop(did_int, None)
    return [
        {"depot_id": str(did), "manifest_id": str(mid)}
        for did, mid in sorted(open_depots.items())
    ]


def _journal_state_for_job(
    output_dir: str | Path,
    spec_depot_ids: List[str],
    job_id: Optional[str],
) -> Dict[str, Any]:
    """Replay only the journal slice belonging to `job_id`.

    A journal file outlives individual jobs (append-only until a success
    compacts it), so records from earlier jobs must not count. The slice
    starts after the `job_started` record carrying this job's id; without a
    matching start record the journal is not authoritative for this spec.

    Returns incomplete depot ids (spec order): depots still open, or — when
    the slice is authoritative, saw starts, and nothing is open — spec
    depots that never completed. The all-completed case (crash after
    compaction, before the spec was re-saved as `completed`) yields `[]`.
    """
    journal_path = Path(output_dir) / ".omega" / "journal.log"
    records = _replay_crc_journal(journal_path)
    start_idx: Optional[int] = None
    for idx, rec in enumerate(records):
        if rec.get("kind") != "job_started":
            continue
        rec_job = rec.get("job_id")
        if job_id is None or (rec_job is not None and str(rec_job) == str(job_id)):
            start_idx = idx
    authoritative = start_idx is not None
    scoped = records[start_idx + 1 :] if authoritative else []

    open_depots: Dict[int, int] = {}
    completed: set[int] = set()
    saw_started = False
    saw_finished_success = False
    for rec in scoped:
        kind = rec.get("kind")
        if kind == "job_finished":
            saw_finished_success = True
            continue
        did = rec.get("depot_id")
        if did is None:
            continue
        try:
            did_int = int(did)
        except (TypeError, ValueError) as err:
            logger.debug(f"[OmegaResume] Ignoring malformed depot_id in journal: {err}")
            continue
        if kind == "depot_started":
            saw_started = True
            completed.discard(did_int)
            mid = rec.get("manifest_id")
            if mid is not None:
                try:
                    open_depots[did_int] = int(mid)
                except (TypeError, ValueError) as err:
                    logger.debug(f"[OmegaResume] Ignoring malformed manifest_id in journal: {err}")
        elif kind == "depot_completed":
            open_depots.pop(did_int, None)
            completed.add(did_int)
        # depot_failed leaves the depot open/incomplete by design.

    spec_ints: List[int] = []
    for did_str in spec_depot_ids:
        try:
            spec_ints.append(int(did_str))
        except (TypeError, ValueError) as err:
            logger.debug(f"[OmegaResume] Ignoring malformed spec depot_id {did_str!r}: {err}")

    if open_depots:
        incomplete = [str(d) for d in spec_ints if d in open_depots]
        # Open depots outside the spec (should not happen for one job) still
        # count as activity so failed-job handling does not skip blindly.
        if not incomplete:
            incomplete = [str(d) for d in sorted(open_depots)]
    elif authoritative and saw_started:
        incomplete = [str(d) for d in spec_ints if d not in completed]
    else:
        incomplete = [str(d) for d in spec_ints]

    return {
        "authoritative": authoritative,
        "saw_started": saw_started,
        "saw_finished_success": saw_finished_success,
        "open_ids": [str(d) for d in sorted(open_depots)],
        "completed_ids": [str(d) for d in sorted(completed)],
        "incomplete_ids": incomplete,
    }


def infer_install_target(output_dir: str) -> Tuple[str, str, bool]:
    """Return ``(dest_path, install_dir_name, is_standalone)`` for ``output_dir``."""
    norm = os.path.normpath(output_dir)
    p = Path(norm)
    parts = p.parts
    # Standard Steam library layout: <library_root>/steamapps/common/<folder>
    if len(parts) >= 4 and parts[-3] == "steamapps" and parts[-2] == "common":
        library_root = str(p.parent.parent.parent)
        return library_root, p.name, False
    return norm, p.name, True


def _resolve_game_name(
    app_id: str,
    dest_path: str,
    install_dir_name: str,
    games_by_appid: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    if games_by_appid and app_id in games_by_appid:
        name = (
            games_by_appid[app_id].get("game_name")
            or games_by_appid[app_id].get("name")
        )
        if name:
            return str(name)
    if dest_path and app_id:
        acf_path = os.path.join(dest_path, "steamapps", f"appmanifest_{app_id}.acf")
        if os.path.isfile(acf_path):
            try:
                from utils.steam_acf import parse_acf_file

                parsed = parse_acf_file(acf_path)
                app_state = parsed.get("AppState") if isinstance(parsed, dict) else None
                acf_name = (
                    app_state.get("name")
                    if isinstance(app_state, dict) and app_state.get("name")
                    else (parsed.get("name") if isinstance(parsed, dict) else None)
                )
                if acf_name:
                    return str(acf_name)
            except Exception as err:
                logger.debug(f"[OmegaResume] Could not read ACF name {acf_path}: {err}")
    try:
        from managers.db_manager import DatabaseManager

        cached = DatabaseManager().get_game_info(app_id)
        if isinstance(cached, dict) and cached.get("name"):
            return str(cached["name"])
    except Exception as err:
        logger.debug(f"[OmegaResume] DB name lookup skipped for {app_id}: {err}")
    return install_dir_name or f"App {app_id}"


def _default_key_lookup(app_id: str) -> Dict[str, str]:
    try:
        from managers.depot_key_manager import DepotKeyManager

        return DepotKeyManager().get_depot_keys(app_id) or {}
    except Exception as err:
        logger.debug(f"[OmegaResume] DepotKeyManager lookup failed for {app_id}: {err}")
        return {}


def inspect_omega_job(
    output_dir: str,
    *,
    games_by_appid: Optional[Dict[str, Dict[str, Any]]] = None,
    key_lookup: Optional[Callable[[str], Dict[str, str]]] = None,
) -> Optional[IncompleteOmegaJob]:
    """Return an ``IncompleteOmegaJob`` if ``output_dir`` holds an interrupted job."""
    spec_file = Path(output_dir) / ".omega" / "job.json"
    if not spec_file.is_file():
        return None
    try:
        raw = json.loads(spec_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        logger.debug(f"[OmegaResume] Ignoring unreadable job.json at {spec_file}: {err}")
        return None
    if not isinstance(raw, dict) or raw.get("schema_version") != _JOB_SPEC_SCHEMA:
        return None

    status = str(raw.get("status") or "").strip().lower()
    if status not in _NON_TERMINAL_STATUSES:
        return None

    req = raw.get("request")
    if not isinstance(req, dict):
        return None
    app_id_val = req.get("app_id")
    depots = req.get("depots")
    if not app_id_val or not isinstance(depots, list) or not depots:
        return None
    app_id = str(app_id_val)

    spec_ids = list(
        dict.fromkeys(
            str(d.get("depot_id"))
            for d in depots
            if isinstance(d, dict) and d.get("depot_id") is not None
        )
    )
    if not spec_ids:
        return None

    state = _journal_state_for_job(output_dir, spec_ids, raw.get("job_id"))
    inc_ids = state["incomplete_ids"]
    if status == "failed":
        # Upfront configuration failure before any depot started writing;
        # nothing mid-transfer needs recovery. A failed job is resumable
        # only when its own journal slice shows started work outstanding.
        if not state["authoritative"] or not state["saw_started"] or not inc_ids:
            return None
    else:  # running (crashed/killed worker left the spec untouched)
        if (
            state["authoritative"]
            and state["saw_started"]
            and not inc_ids
        ):
            # Crash landed after journal compaction/depot completion but
            # before the spec was re-saved as "completed": work is done.
            return None
        if state["saw_finished_success"] and not state["open_ids"]:
            return None

    fingerprints: Dict[str, str] = {}
    raw_fps = raw.get("key_fingerprints")
    if isinstance(raw_fps, dict):
        for k, v in raw_fps.items():
            if v:
                fingerprints[str(k)] = str(v).lower()

    lookup_fn = key_lookup or _default_key_lookup
    stored_keys = lookup_fn(app_id) or {}
    matched_keys: Dict[str, str] = {}
    missing_key_depots: List[str] = []
    inc_set = set(inc_ids)

    # Key state only matters for depots that will actually be resumed.
    for depot in depots:
        if not isinstance(depot, dict) or depot.get("depot_id") is None:
            continue
        did_str = str(depot["depot_id"])
        if inc_set and did_str not in inc_set:
            continue
        candidate_key = str(depot.get("key_hex") or stored_keys.get(did_str) or "").strip()
        expected_fp = fingerprints.get(did_str)
        if candidate_key and (not expected_fp or key_fingerprint(candidate_key) == expected_fp):
            matched_keys[did_str] = candidate_key
        else:
            missing_key_depots.append(did_str)

    filelist_raw = req.get("filelist")
    filelist_path = str(filelist_raw).strip() if isinstance(filelist_raw, str) and filelist_raw.strip() else None
    filelist_available = bool(filelist_path and Path(filelist_path).is_file())
    try:
        saved_unix = int(raw.get("saved_unix") or 0)
    except (TypeError, ValueError):
        saved_unix = 0

    dest_path, install_dir_name, is_standalone = infer_install_target(output_dir)
    game_name = _resolve_game_name(app_id, dest_path, install_dir_name, games_by_appid)

    return IncompleteOmegaJob(
        app_id=app_id,
        game_name=game_name,
        output_dir=os.path.normpath(output_dir),
        dest_path=dest_path,
        install_dir_name=install_dir_name,
        is_standalone=is_standalone,
        status=status,
        saved_unix=saved_unix,
        verify=bool(req.get("verify", False)),
        depots=[d for d in depots if isinstance(d, dict)],
        incomplete_depot_ids=inc_ids,
        key_fingerprints=fingerprints,
        matched_keys=matched_keys,
        missing_key_depots=missing_key_depots,
        proxy_present=bool(req.get("proxy_present", False)),
        filelist=filelist_path,
        filelist_available=filelist_available,
    )


def collect_candidate_omega_dirs(
    *,
    steam_libraries: Optional[Iterable[str]] = None,
    games: Optional[Iterable[Dict[str, Any]]] = None,
    extra_dirs: Optional[Iterable[str]] = None,
) -> List[str]:
    """Gather unique candidate game directories without recursing deep trees."""
    candidates: List[str] = []
    seen: set[str] = set()

    def _add_if_dir(path: str) -> None:
        if not path or not os.path.isdir(path):
            return
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            candidates.append(path)

    def _add_children(parent_dir: str) -> None:
        if not parent_dir or not os.path.isdir(parent_dir):
            return
        try:
            with os.scandir(parent_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        _add_if_dir(entry.path)
        except OSError as err:
            logger.debug(f"[OmegaResume] Could not scan {parent_dir}: {err}")

    if steam_libraries is None:
        try:
            from core import steam_helpers

            steam_libraries = steam_helpers.get_steam_libraries()
        except Exception as err:
            logger.debug(f"[OmegaResume] Library discovery skipped: {err}")
            steam_libraries = ()

    for lib in steam_libraries:
        _add_children(os.path.join(lib, "steamapps", "common"))

    if games:
        for game in games:
            if isinstance(game, dict) and game.get("install_path"):
                _add_if_dir(str(game["install_path"]))

    if extra_dirs:
        for d in extra_dirs:
            _add_if_dir(str(d))
            _add_children(str(d))

    return candidates


def scan_incomplete_omega_jobs(
    *,
    steam_libraries: Optional[Iterable[str]] = None,
    games: Optional[Iterable[Dict[str, Any]]] = None,
    extra_dirs: Optional[Iterable[str]] = None,
    key_lookup: Optional[Callable[[str], Dict[str, str]]] = None,
) -> List[IncompleteOmegaJob]:
    """Scan Steam libraries and known install folders for incomplete omega jobs."""
    games_list = list(games or ())
    games_by_appid: Dict[str, Dict[str, Any]] = {}
    for g in games_list:
        if isinstance(g, dict) and g.get("appid"):
            games_by_appid[str(g["appid"])] = g

    if not extra_dirs:
        extras: List[str] = []
        try:
            from utils.settings import get_settings

            default_dir = get_settings().value("default_download_directory", "", type=str)
            if default_dir:
                extras.append(default_dir)
        except Exception as err:
            logger.debug(f"[OmegaResume] Could not read default download dir: {err}")
        try:
            from managers.db_manager import DatabaseManager

            for row in DatabaseManager().get_all_standalone_games() or ():
                if isinstance(row, dict) and row.get("install_path"):
                    extras.append(str(row["install_path"]))
        except Exception as err:
            logger.debug(f"[OmegaResume] Could not load standalone dirs from DB: {err}")
        extra_dirs = extras

    dirs = collect_candidate_omega_dirs(
        steam_libraries=steam_libraries,
        games=games_list,
        extra_dirs=extra_dirs,
    )
    found: List[IncompleteOmegaJob] = []
    for folder in dirs:
        job = inspect_omega_job(
            folder,
            games_by_appid=games_by_appid,
            key_lookup=key_lookup,
        )
        if job is not None:
            found.append(job)

    found.sort(key=lambda j: j.saved_unix, reverse=True)
    return found


def build_resume_game_data(job: IncompleteOmegaJob) -> Tuple[Dict[str, Any], List[str], str]:
    """Build ``(game_data, selected_depots, dest_path)`` for ``TaskManager``.

    Only incomplete depots are selected: completed depots from the same
    interrupted job are already on disk and re-running them (especially
    under `verify`) would rehash/recheck work that already finished.
    """
    selected_depots: List[str] = []
    manifests: Dict[str, str] = {}
    depots_map: Dict[str, Dict[str, Any]] = {}
    resume_manifest_paths: Dict[str, str] = {}

    inc_set = {str(d) for d in (job.incomplete_depot_ids or [])}
    entries = [
        e
        for e in job.depots
        if isinstance(e, dict)
        and e.get("depot_id") is not None
        and (not inc_set or str(e.get("depot_id")) in inc_set)
    ]

    for entry in entries:
        did = entry.get("depot_id")
        if did is None:
            continue
        did_str = str(did)
        selected_depots.append(did_str)
        mid = entry.get("manifest_id")
        if mid is not None:
            manifests[did_str] = str(mid)
        d_info: Dict[str, Any] = {}
        key = job.matched_keys.get(did_str)
        if key:
            d_info["key"] = key
        depots_map[did_str] = d_info
        mpath = entry.get("manifest_path")
        if mpath and os.path.isfile(str(mpath)):
            resume_manifest_paths[did_str] = str(mpath)

    game_data: Dict[str, Any] = {
        "appid": job.app_id,
        "game_name": job.game_name,
        "installdir": job.install_dir_name,
        "manifests": manifests,
        "depots": depots_map,
        "selected_depots_list": list(selected_depots),
        "download_backend": "assella",
        "job_type": "verify" if job.verify else "download",
        "_resume_manifest_paths": resume_manifest_paths,
        "from_omega_resume": True,
    }
    if job.is_standalone:
        game_data["is_standalone"] = True
        game_data["source"] = "Standalone"

    # Forward the original selective file list when it still exists.
    # _prepare_downloads turns `selected_files_list` back into a -filelist
    # for the worker; lines are parsed exactly as the Rust engine does
    # (trim, drop blanks/comments) with paths normalized to '/'.
    if getattr(job, "filelist_available", False) and getattr(job, "filelist", None):
        try:
            lines = []
            for raw_line in Path(job.filelist).read_text(
                encoding="utf-8", errors="ignore"
            ).splitlines():
                line = raw_line.strip().replace("\\", "/")
                if line and not line.startswith("#"):
                    lines.append(line)
            if lines:
                game_data["selected_files_list"] = lines
        except OSError as err:
            logger.debug(f"[OmegaResume] Could not read persisted filelist {job.filelist}: {err}")
    elif getattr(job, "filelist", None):
        game_data["_resume_filelist_missing"] = True

    return game_data, selected_depots, job.dest_path


def dismiss_incomplete_omega_job(output_dir: str) -> bool:
    """Remove ``.omega/job.json`` (and persisted filelist snapshot) so ASSella stops prompting."""
    omega_dir = Path(output_dir) / ".omega"
    spec_file = omega_dir / "job.json"
    removed = False
    try:
        if spec_file.is_file():
            spec_file.unlink()
            removed = True
    except OSError as err:
        logger.debug(f"[OmegaResume] Could not remove {spec_file}: {err}")
    fl_file = omega_dir / "filelist.txt"
    try:
        if fl_file.is_file():
            fl_file.unlink()
    except OSError as err:
        logger.debug(f"[OmegaResume] Could not remove {fl_file}: {err}")
    return removed
