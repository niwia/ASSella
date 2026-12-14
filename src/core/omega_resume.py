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
import secrets
import struct
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_JOB_SPEC_SCHEMA = 1
_NON_TERMINAL_STATUSES = frozenset(("running", "failed"))
_INTENT_SCHEMA = 1
_INTENT_FILENAME = "install-intent.json"
_PENDING_FILENAME = "pending-finalization.json"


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
    job_id: Optional[str] = None
    install_intent: Optional[Dict[str, Any]] = None
    finalization_only: bool = False
    # Fingerprint-matched keys for *every* depot in the saved spec (the Rust
    # `resume` command needs a key per spec depot, including completed ones).
    # Runtime-only: never persisted into the install intent.
    resume_matched_keys: Dict[str, str] = field(default_factory=dict)


def key_fingerprint(key_hex: str) -> str:
    """Compute the SHA-1 fingerprint matching ``omega_factor::jobspec``."""
    return hashlib.sha1(key_hex.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Durable installation intent + pending-finalization marker
#
# The Rust job spec records one *execution* (which may be a resume subset).
# ASSella finalization, however, owns the *whole installation*: which depots
# are desired, at which manifests/build/branch/pin. Persisting that intent
# separately (before the first worker launch mutates content) lets a resume
# execute only the missing depots while finalizing the full desired set.
# The intent is a strict allowlist: no depot keys, app tokens, proxy URLs or
# direct-resume consent are ever stored in it.
# ---------------------------------------------------------------------------

# Field set must stay byte-for-byte the Rust ``InstallIntent`` struct
# (omega_factor::jobspec, ``deny_unknown_fields``): the staged file Python
# writes is parsed by the worker, and the worker-persisted file is parsed
# back here. ``intent_id`` is the caller binding for one logical install;
# ``worker_job_id`` is written by Rust on bind (this run's job id) and is
# never trusted from a staged file.
_INTENT_FIELDS = (
    "intent_id",
    "worker_job_id",
    "schema_version",
    "appid",
    "game_name",
    "installdir",
    "desired_depot_ids",
    "manifests",
    "buildid",
    "branch",
    "pin_build",
    "is_rollback",
    "is_bundle_stale",
    "is_dlc_only",
    "selected_dlcs",
    "selected_files",
    "proxy_required",
    "is_standalone",
)


def _clean_str_list(value: Any) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    if isinstance(value, (list, tuple)):
        for item in value:
            text = str(item).strip() if item is not None else ""
            if text and text not in seen:
                seen.add(text)
                out.append(text)
    return out


def _clean_file_list(value: Any) -> List[str]:
    # Mirror the Rust planner's relative-path rule for literal paths while
    # preserving `regex:` entries verbatim (never slash-normalize regex escapes).
    out: List[str] = []
    for path in _clean_str_list(value):
        stripped = path.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("regex:"):
            if len(stripped) > len("regex:"):
                out.append(stripped)
            continue
        norm = stripped.replace("\\", "/")
        parts = [p for p in norm.split("/") if p not in ("", ".")]
        if not parts or norm.startswith("/") or ".." in parts:
            continue
        if len(parts[0]) == 2 and parts[0][1] == ":":
            continue
        out.append("/".join(parts))
    return out


_INTENT_ID_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)


def _clean_intent_id(value: Any) -> Optional[str]:
    """Validate an intent id the way Rust does; ``None`` when absent/invalid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 128 or any(c not in _INTENT_ID_CHARS for c in text):
        return None
    return text


def _new_intent_id() -> str:
    return uuid.uuid4().hex


def _intent_pin_value(source: Dict[str, Any]) -> Optional[bool]:
    for key in ("pin_build", "_pin_build"):
        if key in source and source[key] is not None:
            return bool(source[key])
    return None


def _intent_is_dlc_only(source: Dict[str, Any]) -> bool:
    return any(
        bool(source.get(k))
        for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
    )


def sanitize_install_intent(raw: Any) -> Optional[Dict[str, Any]]:
    """Return an allowlisted intent dict, or ``None`` when invalid.

    Unknown keys (which could carry secrets) are dropped rather than kept,
    so a hand-edited or future file cannot smuggle credentials into the
    durable record.
    """
    if not isinstance(raw, dict) or raw.get("schema_version") != _INTENT_SCHEMA:
        return None
    appid = str(raw.get("appid") or "").strip()
    desired = _clean_str_list(raw.get("desired_depot_ids"))
    if not appid or not appid.isdigit() or not desired:
        return None
    if any(not did.isdigit() for did in desired):
        return None
    # A present-but-invalid intent_id makes the whole record untrustworthy
    # (Rust would reject the staged file); an absent one is a legacy record
    # and stays ``None`` until a producer (build/stage) assigns identity.
    intent_id: Optional[str] = None
    if raw.get("intent_id") is not None:
        intent_id = _clean_intent_id(raw.get("intent_id"))
        if intent_id is None:
            return None
    worker_job_id = raw.get("worker_job_id")
    if not isinstance(worker_job_id, str) or not worker_job_id.strip() or len(worker_job_id.strip()) > 128:
        worker_job_id = None
    else:
        worker_job_id = worker_job_id.strip()
    manifests: Dict[str, str] = {}
    raw_manifests = raw.get("manifests")
    if isinstance(raw_manifests, dict):
        for did in desired:
            gid = raw_manifests.get(did)
            if gid is None and did.isdigit():
                gid = raw_manifests.get(int(did))
            # GID 0 is "unknown" and must never be pinned (AGENTS.md).
            if gid is not None and str(gid).strip() and str(gid).strip() != "0":
                manifests[did] = str(gid).strip()
    pin = raw.get("pin_build")
    intent: Dict[str, Any] = {
        "intent_id": intent_id,
        "worker_job_id": worker_job_id,
        "schema_version": _INTENT_SCHEMA,
        "appid": appid,
        "game_name": str(raw.get("game_name") or ""),
        "installdir": str(raw.get("installdir") or ""),
        "desired_depot_ids": desired,
        "manifests": manifests,
        "buildid": str(raw.get("buildid") or "").strip(),
        "branch": str(raw.get("branch") or "").strip(),
        "pin_build": pin if isinstance(pin, bool) else None,
        "is_rollback": bool(raw.get("is_rollback") or raw.get("_is_rollback")),
        "is_bundle_stale": bool(raw.get("is_bundle_stale")),
        "is_dlc_only": _intent_is_dlc_only(raw),
        "selected_dlcs": _clean_str_list(raw.get("selected_dlcs")),
        "selected_files": _clean_file_list(raw.get("selected_files")),
        "proxy_required": bool(raw.get("proxy_required")),
        "is_standalone": bool(raw.get("is_standalone")),
    }
    return {k: intent[k] for k in _INTENT_FIELDS}


def build_install_intent(
    game_data: Dict[str, Any],
    selected_depots: Iterable[Any],
    *,
    manifests: Optional[Dict[str, Any]] = None,
    proxy_required: bool = False,
    output_dir: Optional[str | Path] = None,
    intent_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the allowlisted full-installation intent for one job.

    ``selected_depots`` is the *desired* installation (for a fresh job the
    full selection; never a resume execution subset — callers pass the full
    list, or retain the previously persisted intent instead).

    ``output_dir`` (the concrete install directory this job will write to)
    is recorded as ``installdir`` so the worker's lexical path check binds
    the intent to this install; without it, ``game_data["installdir"]``
    (usually the Steam folder name) is kept. A fresh intent always carries
    a generated ``intent_id`` unless the caller supplies/retains one;
    ``worker_job_id`` is always ``None`` here (Rust binds its job id).
    """
    gd = game_data or {}
    desired = _clean_str_list(list(selected_depots))
    man_src: Dict[str, Any] = manifests if manifests is not None else (gd.get("manifests") or {})
    man: Dict[str, Any] = {}
    for did in desired:
        gid = man_src.get(did) if isinstance(man_src, dict) else None
        if gid is None and did.isdigit() and isinstance(man_src, dict):
            gid = man_src.get(int(did))
        if gid is not None and str(gid).strip() and str(gid).strip() != "0":
            man[did] = str(gid).strip()
    retained = gd.get("_omega_install_intent") if isinstance(gd.get("_omega_install_intent"), dict) else {}
    resolved_id = (
        _clean_intent_id(intent_id)
        or _clean_intent_id(gd.get("_omega_intent_id"))
        or _clean_intent_id(retained.get("intent_id"))
        or _new_intent_id()
    )
    installdir = (
        os.path.normpath(str(output_dir))
        if output_dir
        else str(gd.get("installdir") or "")
    )
    intent = sanitize_install_intent(
        {
            "intent_id": resolved_id,
            "worker_job_id": None,
            "schema_version": _INTENT_SCHEMA,
            "appid": str(gd.get("appid") or ""),
            "game_name": str(gd.get("game_name") or gd.get("name") or ""),
            "installdir": installdir,
            "desired_depot_ids": desired,
            "manifests": man,
            "buildid": str(gd.get("buildid") or "").strip(),
            "branch": str(gd.get("branch") or "").strip(),
            "pin_build": _intent_pin_value(gd),
            "is_rollback": bool(gd.get("_is_rollback") or gd.get("is_rollback")),
            "is_bundle_stale": bool(gd.get("is_bundle_stale")),
            "is_dlc_only": _intent_is_dlc_only(gd),
            # Authoritative DLC selection: key-presence (not truthiness) so
            # an explicit empty selection survives as empty. The dialog
            # stores mapped DLC appids under selected_dlc_appids.
            "selected_dlcs": (
                gd.get("selected_dlcs")
                if "selected_dlcs" in gd
                else gd.get("selected_dlc_appids")
                if "selected_dlc_appids" in gd
                else []
            ),
            "selected_files": gd.get("selected_files_list") or gd.get("selected_files") or [],
            "proxy_required": bool(
                proxy_required
                or gd.get("_omega_resume_proxy_required")
                or gd.get("_omega_proxy_required")
                or retained.get("proxy_required")
            ),
            "is_standalone": bool(gd.get("is_standalone")),
        }
    )
    if intent is None:  # pragma: no cover - construction above is valid by design
        raise ValueError("install intent requires an appid and at least one depot")
    return intent


def install_intent_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / ".omega" / _INTENT_FILENAME


def pending_finalization_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / ".omega" / _PENDING_FILENAME


@contextmanager
def _pinned_omega_fd(output_dir: str | Path, *, create: bool):
    """Yield a pinned fd for ``<output_dir>/.omega`` (never a pathname).

    The install root is opened first, then ``.omega`` is opened beneath
    that handle with ``O_NOFOLLOW`` — a symlinked ``.omega`` (or a swapped
    root path after open) can never redirect state IO outside the install,
    matching the Rust worker's directory-handle pinning. ``create=True``
    makes the directory (0700) when missing and tightens its mode.
    """
    root = Path(output_dir)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    root_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    dir_fd = None
    try:
        try:
            dir_fd = os.open(
                ".omega",
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            if not create:
                raise
            os.mkdir(".omega", 0o700, dir_fd=root_fd)
            dir_fd = os.open(
                ".omega",
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=root_fd,
            )
        if create:
            try:
                os.fchmod(dir_fd, 0o700)
            except OSError as err:
                logger.debug(f"[OmegaResume] Could not tighten .omega permissions: {err}")
        yield dir_fd
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
        os.close(root_fd)


# Process-wide lease registry, keyed by the pinned .omega directory
# identity (dev:ino), storing [fd, depth, owner_thread_id]. The registry
# mutex serializes lookup/flock-acquire/register/release: only the owner
# thread may re-enter (depth++); any other thread fails busy immediately
# instead of deadlocking against a finalization running elsewhere.
_LEASE_REGISTRY_LOCK = threading.Lock()
_LEASE_HELD: Dict[Tuple[int, int], List[Any]] = {}


@contextmanager
def _install_lease(dir_fd: int):
    """Hold Rust's ``install.lock`` flock; owner-thread reentrant only."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX fallback
        yield
        return
    st = os.fstat(dir_fd)
    key = (st.st_dev, st.st_ino)
    tid = threading.get_ident()
    with _LEASE_REGISTRY_LOCK:
        held = _LEASE_HELD.get(key)
        if held is not None:
            if held[2] != tid:
                raise RuntimeError(
                    "omega install lease is held by another thread; refusing nested acquire"
                )
            held[1] += 1
            lock_fd = None
        else:
            lock_fd = os.open(
                "install.lock",
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as err:
                os.close(lock_fd)
                raise RuntimeError(
                    "omega install lease is held by a running worker; refusing to write .omega state"
                ) from err
            _LEASE_HELD[key] = [lock_fd, 1, tid]
            held = _LEASE_HELD[key]
    try:
        yield
    finally:
        with _LEASE_REGISTRY_LOCK:
            current = _LEASE_HELD.get(key)
            if current is None or current[2] != tid:
                logger.debug("[OmegaResume] Install lease release from non-owner ignored")
            else:
                current[1] -= 1
                if current[1] <= 0:
                    _LEASE_HELD.pop(key, None)
                    try:
                        fcntl.flock(current[0], fcntl.LOCK_UN)
                    except OSError as err:
                        logger.debug(f"[OmegaResume] Install lease unlock failed: {err}")
                    os.close(current[0])


@contextmanager
def install_lease(output_dir: str | Path):
    """Public lease transaction for finalization ownership.

    Yields ``True`` when the lease was acquired, ``False`` when a worker
    holds it (or ``.omega`` is unavailable). The caller owns the entered
    context and must exit it; nested state writes re-enter reentrantly.
    """
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            with _install_lease(dir_fd):
                yield True
    except (OSError, RuntimeError) as err:
        logger.debug(f"[OmegaResume] Install lease unavailable for {output_dir}: {err}")
        yield False


def _atomic_write_json_at(dir_fd: int, name: str, payload: Dict[str, Any]) -> None:
    """0600 tmp+fsync+replace inside the pinned ``.omega`` handle.

    ``os.replace`` through the directory fd replaces a pre-existing
    symlink entry itself, never its target.
    """
    tmp_name = f".{name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=dir_fd,
    )
    renamed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        renamed = True
        try:
            _mode_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
            try:
                os.fchmod(_mode_fd, 0o600)
            finally:
                os.close(_mode_fd)
        except OSError as err:
            logger.debug(f"[OmegaResume] Could not tighten state file permissions {name}: {err}")
        # Directory fsync is part of the write's durability contract:
        # the rename only becomes durable once the directory entry is
        # synced. Propagate failures; the except below removes the tmp
        # file and, if the rename already happened, the nondurable
        # destination name best-effort, so no visible-but-unsynced
        # state file is left behind.
        os.fsync(dir_fd)
    except BaseException:
        if renamed:
            # The destination became visible but its directory entry was
            # never synced: remove it best-effort so no caller can
            # mistake a nondurable file for durable state.
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError as err:
                logger.debug(f"[OmegaResume] Nondurable state removal failed for {name}: {err}")
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError as err:
            logger.debug(f"[OmegaResume] Temp state cleanup failed for {tmp_name}: {err}")
        raise


def _read_json_at(dir_fd: int, name: str) -> Optional[Any]:
    """Read one JSON state file through the pinned handle (no following)."""
    try:
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    except OSError as err:
        logger.debug(f"[OmegaResume] No usable state file {name}: {err}")
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        logger.debug(f"[OmegaResume] No usable state file {name}: {err}")
        return None


def _read_pinned_json_at(output_dir: str | Path, name: str) -> Optional[Any]:
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            return _read_json_at(dir_fd, name)
    except OSError as err:
        logger.debug(f"[OmegaResume] No pinned .omega at {output_dir}: {err}")
        return None


def _unlink_at(dir_fd: int, name: str) -> bool:
    try:
        os.unlink(name, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return False
    except OSError as err:
        logger.debug(f"[OmegaResume] Could not remove state file {name}: {err}")
        return False


def _spec_binding_or_none(spec: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """(job_id, embedded intent_id) from a loaded spec dict."""
    if not spec:
        return None, None
    job_id = str(spec["job_id"]) if spec.get("job_id") is not None else None
    embedded = sanitize_install_intent(spec.get("install_intent"))
    return job_id, (embedded.get("intent_id") if embedded else None)


def write_install_intent(output_dir: str | Path, intent: Dict[str, Any]) -> Path:
    clean = sanitize_install_intent(intent)
    if clean is None:
        raise ValueError("refusing to persist an invalid install intent")
    with _pinned_omega_fd(output_dir, create=True) as dir_fd:
        with _install_lease(dir_fd):
            _atomic_write_json_at(dir_fd, _INTENT_FILENAME, clean)
    return install_intent_path(output_dir)


def load_install_intent(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    return sanitize_install_intent(_read_pinned_json_at(output_dir, _INTENT_FILENAME))


def _load_spec_at(dir_fd: int) -> Optional[Dict[str, Any]]:
    raw = _read_json_at(dir_fd, "job.json")
    if not isinstance(raw, dict) or raw.get("schema_version") != _JOB_SPEC_SCHEMA:
        return None
    return raw


def load_job_spec_file(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    """Load the Rust ``.omega/job.json`` spec dict, or ``None``.

    Accepts either an install directory or a direct ``job.json`` path.
    Returns the raw parsed document (callers sanitize the embedded intent
    themselves); schema mismatches and unreadable files yield ``None`` so
    dispatch binding checks fail closed instead of guessing.
    """
    path = Path(output_dir)
    if path.name == "job.json":
        try:
            fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        except OSError as err:
            logger.debug(f"[OmegaResume] No pinned .omega at {path.parent}: {err}")
            return None
        try:
            return _load_spec_at(fd)
        finally:
            os.close(fd)
    raw = _read_pinned_json_at(output_dir, "job.json")
    if not isinstance(raw, dict) or raw.get("schema_version") != _JOB_SPEC_SCHEMA:
        return None
    return raw


def intent_fingerprint(intent: Any) -> str:
    """Stable content fingerprint of an intent, excluding ``worker_job_id``.

    Rust rewrites ``worker_job_id`` when it binds the staged intent, so the
    fingerprint must identify the *caller's* intent content (including
    ``intent_id``), not the binding. Invalid intents fingerprint to ``""``
    (never equal to a stored fingerprint), keeping comparisons fail-closed.
    """
    clean = sanitize_install_intent(intent)
    if clean is None:
        return ""
    canonical = {k: v for k, v in clean.items() if k != "worker_job_id"}
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def intent_matches_spec(
    intent: Any,
    spec_depots: Optional[Iterable[Any]],
    app_id: Any,
) -> bool:
    """True when a sanitized intent covers exactly this saved spec's scope.

    Every requested depot must be inside the desired set and, where the
    intent records a manifest GID, it must equal the spec's GID (mirrors
    Rust ``InstallIntent::validate_against``). Extra desired depots are
    fine: a resume execution subset is narrower than the full intent.
    """
    clean = sanitize_install_intent(intent)
    if clean is None or clean["appid"] != str(app_id or ""):
        return False
    entries = [e for e in (spec_depots or []) if isinstance(e, dict) and e.get("depot_id") is not None]
    if not entries:
        return False
    desired = set(clean["desired_depot_ids"])
    for entry in entries:
        did = str(entry["depot_id"])
        if did not in desired:
            return False
        gid = clean["manifests"].get(did)
        spec_gid = entry.get("manifest_id")
        if gid is not None and spec_gid is not None and gid != str(spec_gid):
            return False
    return True


def pending_matches_spec(
    pending: Any,
    *,
    app_id: Any = "",
    output_dir: Any = "",
    spec_job_id: Optional[str] = None,
    spec_depots: Optional[Iterable[Any]] = None,
) -> bool:
    """True when a pending-finalization marker still belongs to this spec."""
    if not isinstance(pending, dict) or pending.get("schema_version") != _INTENT_SCHEMA:
        return False
    if app_id and str(pending.get("appid") or "") != str(app_id):
        return False
    if output_dir and os.path.normpath(str(pending.get("output_dir") or "")) != os.path.normpath(str(output_dir)):
        return False
    marker_job = pending.get("worker_job_id")
    if marker_job and spec_job_id and str(marker_job) != str(spec_job_id):
        return False
    entries = [e for e in (spec_depots or []) if isinstance(e, dict) and e.get("depot_id") is not None]
    intent = pending.get("install_intent")
    if entries and intent:
        if not intent_matches_spec(intent, entries, pending.get("appid") or app_id):
            return False
        stored_fp = pending.get("intent_fingerprint")
        if stored_fp and stored_fp != intent_fingerprint(intent):
            return False
    elif entries:
        # Legacy marker without an embedded intent: its desired/manifest
        # snapshot must still cover the spec scope it claims to finalize.
        desired = {str(d) for d in (pending.get("desired_depot_ids") or [])}
        manifests = pending.get("manifests") or {}
        for entry in entries:
            did = str(entry["depot_id"])
            if desired and did not in desired:
                return False
            gid = manifests.get(did)
            if gid is not None and entry.get("manifest_id") is not None and str(gid) != str(entry["manifest_id"]):
                return False
    return True


def stage_install_intent(
    intent: Dict[str, Any],
    output_dir: str | Path,
) -> Tuple[Dict[str, Any], Path]:
    """Stage an intent *outside* the install for the worker's ``-intent``.

    Production Python never writes ``.omega`` intent state before launch:
    the worker validates this 0600 staged file and persists/binds it under
    its install lease before mutating content. Returns
    ``(staged_intent, staged_path)``; the caller owns unlinking the staged
    file after the worker exits. An intent without an id (legacy retained
    record) is assigned one here — staging is the producer boundary Rust
    requires identity at.
    """
    clean = sanitize_install_intent(intent)
    if clean is None:
        raise ValueError("refusing to stage an invalid install intent")
    if not clean.get("intent_id"):
        clean["intent_id"] = _new_intent_id()
    tmp_root = Path(tempfile.gettempdir())
    install_root = Path(output_dir).resolve()
    staged_path: Optional[Path] = None
    fd: Optional[int] = None
    for _attempt in range(8):
        candidate = tmp_root / f"assella-omega-intent-{os.getpid()}-{secrets.token_hex(8)}.json"
        try:
            candidate.resolve().relative_to(install_root)
        except ValueError:
            logger.debug(f"[OmegaResume] Staged intent candidate {candidate} is outside the install")
        else:
            raise RuntimeError("staged intent path would fall inside the install directory")
        try:
            fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            staged_path = candidate
            break
        except FileExistsError as err:
            logger.debug(f"[OmegaResume] Staged intent candidate exists, retrying: {err}")
            continue
    if staged_path is None or fd is None:
        raise RuntimeError("could not create an exclusive staged intent file")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            staged_path.unlink()
        except OSError as err:
            logger.debug(f"[OmegaResume] Staged intent cleanup failed for {staged_path}: {err}")
        raise
    return clean, staged_path


def build_pending_finalization(
    game_data: Dict[str, Any],
    output_dir: str | Path,
    intent: Optional[Dict[str, Any]] = None,
    *,
    worker_job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Snapshot everything a finalization-only retry needs to re-run locally."""
    gd = game_data or {}
    clean_intent = sanitize_install_intent(intent) if intent else None
    if clean_intent is not None:
        base: Dict[str, Any] = dict(clean_intent)
    else:
        base = {
            "schema_version": _INTENT_SCHEMA,
            "appid": str(gd.get("appid") or ""),
            "game_name": str(gd.get("game_name") or ""),
            "installdir": str(gd.get("installdir") or ""),
            "desired_depot_ids": _clean_str_list(gd.get("selected_depots_list") or []),
            "manifests": {
                str(k): str(v)
                for k, v in (gd.get("manifests") or {}).items()
                if v is not None and str(v).strip()
            },
            "buildid": str(gd.get("buildid") or "").strip(),
            "branch": str(gd.get("branch") or "").strip(),
            "pin_build": _intent_pin_value(gd),
            "is_rollback": bool(gd.get("_is_rollback") or gd.get("is_rollback")),
            "is_bundle_stale": bool(gd.get("is_bundle_stale")),
            "is_dlc_only": _intent_is_dlc_only(gd),
            "selected_dlcs": _clean_str_list(gd.get("selected_dlcs") or []),
            "selected_files": _clean_file_list(gd.get("selected_files_list") or []),
            "proxy_required": bool(gd.get("_omega_resume_proxy_required")),
            "is_standalone": bool(gd.get("is_standalone")),
        }
    bound_worker = (
        str(worker_job_id).strip()
        if worker_job_id and str(worker_job_id).strip()
        else (
            str(clean_intent.get("worker_job_id")).strip()
            if clean_intent and clean_intent.get("worker_job_id")
            else None
        )
    )
    return {
        "schema_version": _INTENT_SCHEMA,
        "appid": base["appid"],
        "output_dir": os.path.normpath(str(output_dir)),
        "is_standalone": bool(base.get("is_standalone")),
        "has_intent": clean_intent is not None,
        "install_intent": clean_intent,
        # Attempt binding: only the owning attempt's finalizer may consume
        # this marker (see clear_finalization_state). Legacy markers carry
        # None and are consumed unconditionally.
        "worker_job_id": bound_worker,
        "intent_id": clean_intent.get("intent_id") if clean_intent else None,
        "intent_fingerprint": intent_fingerprint(clean_intent) if clean_intent else None,
        "desired_depot_ids": list(base.get("desired_depot_ids") or []),
        "manifests": dict(base.get("manifests") or {}),
        "saved_unix": int(time.time()),
    }


def write_pending_finalization(
    output_dir: str | Path,
    game_data: Dict[str, Any],
    intent: Optional[Dict[str, Any]] = None,
    *,
    worker_job_id: Optional[str] = None,
) -> Path:
    """Write the pending marker under the lease, bound to the saved spec.

    When a spec exists on disk, a marker for a different worker job (or a
    different embedded intent) is refused instead of overwriting the
    current attempt's marker. Spec-less writes (legacy/test fixtures) are
    allowed because there is no binding to violate.
    """
    payload = build_pending_finalization(game_data, output_dir, intent, worker_job_id=worker_job_id)
    with _pinned_omega_fd(output_dir, create=True) as dir_fd:
        with _install_lease(dir_fd):
            spec = _load_spec_at(dir_fd)
            if spec is not None:
                spec_job, spec_intent_id = _spec_binding_or_none(spec)
                bound_worker = payload.get("worker_job_id")
                if bound_worker and spec_job and str(bound_worker) != spec_job:
                    raise RuntimeError(
                        "refusing to write pending-finalization marker for a different attempt: "
                        f"marker job '{bound_worker}' != saved spec job '{spec_job}'"
                    )
                marker_intent_id = payload.get("intent_id")
                if marker_intent_id and spec_intent_id and str(marker_intent_id) != spec_intent_id:
                    raise RuntimeError(
                        "refusing to write pending-finalization marker for a different intent: "
                        f"marker intent '{marker_intent_id}' != saved spec intent '{spec_intent_id}'"
                    )
            _atomic_write_json_at(dir_fd, _PENDING_FILENAME, payload)
    return pending_finalization_path(output_dir)


def _load_pending_at(dir_fd: int) -> Optional[Dict[str, Any]]:
    raw = _read_json_at(dir_fd, _PENDING_FILENAME)
    if not isinstance(raw, dict) or raw.get("schema_version") != _INTENT_SCHEMA:
        return None
    if not str(raw.get("appid") or "").strip():
        return None
    raw["install_intent"] = sanitize_install_intent(raw.get("install_intent"))
    worker = raw.get("worker_job_id")
    raw["worker_job_id"] = str(worker).strip() if worker and str(worker).strip() else None
    return raw


def load_pending_finalization(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            return _load_pending_at(dir_fd)
    except OSError as err:
        logger.debug(f"[OmegaResume] No pinned .omega at {output_dir}: {err}")
        return None


_ACK_FILENAME = "finalization-done.json"


def _parse_finalization_ack(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    worker = raw.get("worker_job_id")
    if not worker:
        return None
    intent_id = raw.get("intent_id")
    return {
        "intent_id": str(intent_id) if intent_id else None,
        "worker_job_id": str(worker),
    }


def load_finalization_ack(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    """Load the finalization ack ``{intent_id, worker_job_id}`` (raw read).

    This is a plain pinned read: it does NOT prove the ack's directory
    entry durable. Suppression decisions must use
    ``load_durable_finalization_ack`` instead.
    """
    return _parse_finalization_ack(_read_pinned_json_at(output_dir, _ACK_FILENAME))


def finalization_ack_matches(
    ack: Optional[Dict[str, Any]],
    spec_job_id: Any,
    spec_intent_id: Any,
) -> bool:
    """Exact ack identity for one spec attempt (modern and legacy).

    Modern specs (embedded intent): worker **and** intent id must both
    match exactly. Legacy specs (no embedded intent): worker must
    match and the ack intent must be ``None`` (job‑only ack). No
    nullable‑intent exclusions: a legacy job‑only ack is a real
    already‑finalized signal, and a modern ack is never satisfied by
    a job‑only (or foreign‑intent) ack.
    """
    if not ack or not spec_job_id or not str(spec_job_id).strip():
        return False
    if str(ack.get("worker_job_id") or "") != str(spec_job_id):
        return False
    ack_intent = ack.get("intent_id")
    if spec_intent_id:
        return ack_intent is not None and str(ack_intent) == str(spec_intent_id)
    return ack_intent is None


def load_durable_finalization_ack(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    """Load the ack only after verifying its directory entry is durable.

    Required ack durability invariant: a visible ack file whose
    ``.omega`` directory entry was never synced (e.g. the writer's
    directory fsync failed with EIO and its rollback unlink failed
    too) must never suppress recovery. Readers that act on an ack --
    discovery suppression, dispatch refusal, finalizer already‑acked
    refusal -- must use this loader. The ack is read AND the directory
    is fsynced through the SAME pinned descriptor in one context:
    closing and reopening between read and sync would let a replaced
    ``.omega`` directory's sync validate a different directory's ack.
    On sync failure the ack is treated as absent, leaving the attempt
    discoverable for retry; once a later sync succeeds the same
    visible ack becomes trustworthy.
    """
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            ack = _parse_finalization_ack(_read_json_at(dir_fd, _ACK_FILENAME))
            if ack is None:
                return None
            os.fsync(dir_fd)
            return ack
    except OSError as err:
        logger.debug(
            "[OmegaResume] Finalization ack at %s is not directory-durable "
            "(%s); ignoring it for suppression",
            output_dir, err,
        )
        return None


def write_finalization_ack(output_dir: str | Path, intent_id: Optional[str], worker_job_id: str) -> bool:
    """Python-side ack write, identical in form to Rust ``ack-finalized``.

    Must be called under the install lease (reentrant): verifies inside
    the lease that the saved spec binds exactly this worker job (and
    intent, when the spec carries one — legacy specs ack by job id alone
    with ``intent_id=None``, never a synthesized intent) and that this
    job's journal segment proves every requested depot complete.
    Idempotent for the same pair; refuses conflicting acks. Returns True
    when the ack is durable.
    """
    if not worker_job_id:
        return False
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            with _install_lease(dir_fd):
                spec = _load_spec_at(dir_fd)
                if spec is None:
                    return False
                spec_job, spec_intent_id = _spec_binding_or_none(spec)
                if spec_intent_id is None:
                    if intent_id:
                        logger.debug("[OmegaResume] Ack refused: legacy spec carries no intent")
                        return False
                elif str(intent_id or "") != spec_intent_id:
                    logger.debug(
                        "[OmegaResume] Ack refused: spec binds intent '%s' job '%s', ack requests intent '%s' job '%s'",
                        spec_intent_id, spec_job, intent_id, worker_job_id,
                    )
                    return False
                if spec_job != str(worker_job_id):
                    logger.debug(
                        "[OmegaResume] Ack refused: spec job '%s' != ack job '%s'",
                        spec_job, worker_job_id,
                    )
                    return False
                if not journal_completes_saved_job(output_dir, spec):
                    logger.debug(
                        "[OmegaResume] Ack refused: journal does not prove all depots complete for job '%s'",
                        worker_job_id,
                    )
                    return False
                existing = _read_json_at(dir_fd, _ACK_FILENAME)
                if isinstance(existing, dict):
                    if existing.get("intent_id") == intent_id and existing.get("worker_job_id") == worker_job_id:
                        # An existing ack is only durable once the
                        # directory entry syncs -- never assume a prior
                        # (possibly nondurable) write persisted. Sync
                        # here and only then report success; on failure
                        # remove it best-effort so discovery cannot skip
                        # recovery on an ack that may vanish on crash.
                        try:
                            os.fsync(dir_fd)
                        except OSError as sync_err:
                            logger.debug(
                                "[OmegaResume] Existing ack directory sync failed: %s",
                                sync_err,
                            )
                            _unlink_at(dir_fd, _ACK_FILENAME)
                            return False
                        return True
                    logger.debug("[OmegaResume] Ack refused: conflicting existing ack")
                    return False
                _atomic_write_json_at(
                    dir_fd, _ACK_FILENAME,
                    {"intent_id": str(intent_id) if intent_id else None, "worker_job_id": str(worker_job_id)},
                )
                return True
    except (OSError, RuntimeError) as err:
        logger.debug(f"[OmegaResume] Ack write refused for {output_dir}: {err}")
        return False


def clear_pending_finalization(output_dir: str | Path) -> bool:
    """Remove the marker only (lease-held). Finalization ack/intent stay."""
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            with _install_lease(dir_fd):
                return _unlink_at(dir_fd, _PENDING_FILENAME)
    except (OSError, RuntimeError) as err:
        logger.debug(f"[OmegaResume] Pending-finalization clear refused: {err}")
        return False


def clear_finalization_state(
    output_dir: str | Path,
    *,
    expected_intent_fingerprint: Optional[str] = None,
    expected_worker_job_id: Optional[str] = None,
) -> bool:
    """Consume one attempt's marker+intent under ONE lease transaction.

    The durable ack (``finalization-done.json``) is intentionally kept:
    it is the single attempt-bound record that suppresses rediscovery of
    the embedded spec intent + completed journal after sidecars are gone.
    Binding checks (marker fingerprint/worker, loose intent fingerprint,
    saved spec job/intent) run *inside* the lease, so a newer attempt
    that replaced the spec while this ran is never consumed. Refuses
    (False) while another process holds the worker lease.
    """
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            with _install_lease(dir_fd):
                expect_any = expected_intent_fingerprint is not None or expected_worker_job_id is not None
                if expect_any:
                    spec = _load_spec_at(dir_fd)
                    spec_job, spec_intent_id = _spec_binding_or_none(spec)
                    if expected_worker_job_id is not None and spec_job is not None:
                        if str(expected_worker_job_id) != spec_job:
                            return False
                    pending = _load_pending_at(dir_fd)
                    if pending is None:
                        return False
                    marker_fp = pending.get("intent_fingerprint") or (
                        intent_fingerprint(pending.get("install_intent")) if pending.get("install_intent") else None
                    )
                    if expected_intent_fingerprint is not None and marker_fp != expected_intent_fingerprint:
                        return False
                    if expected_worker_job_id is not None and pending.get("worker_job_id") != expected_worker_job_id:
                        return False
                    if expected_intent_fingerprint is not None:
                        clean_intent = sanitize_install_intent(_read_json_at(dir_fd, _INTENT_FILENAME))
                        if clean_intent is not None and intent_fingerprint(clean_intent) != expected_intent_fingerprint:
                            return False
                        if spec_intent_id is not None:
                            spec_intent = sanitize_install_intent(spec.get("install_intent")) if spec else None
                            if spec_intent is not None and intent_fingerprint(spec_intent) != expected_intent_fingerprint:
                                return False
                removed = _unlink_at(dir_fd, _PENDING_FILENAME)
                removed = _unlink_at(dir_fd, _INTENT_FILENAME) or removed
                if removed:
                    unregister_recovery_dir(output_dir)
                return removed
    except (OSError, RuntimeError) as err:
        logger.debug(f"[OmegaResume] Finalization-state clear refused: {err}")
        return False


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
    """Incomplete depots for the saved spec (requested minus durable done).

    Mirrors ``omega_factor::find_incomplete_jobs``: when a spec is present
    the answer is every requested depot+manifest without an exact durable
    completion in this job's segment (prep-only failures included). Legacy
    journals without a spec fall back to open-start scanning.
    """
    spec = load_job_spec_file(output_dir)
    req = spec.get("request") if isinstance(spec, dict) else None
    if isinstance(req, dict) and isinstance(req.get("depots"), list) and req["depots"]:
        entries = [d for d in req["depots"] if isinstance(d, dict) and d.get("depot_id") is not None]
        spec_ids = list(dict.fromkeys(str(d["depot_id"]) for d in entries))
        spec_manifests = {
            str(d["depot_id"]): d["manifest_id"] for d in entries if d.get("manifest_id") is not None
        }
        state = _journal_state_for_job(output_dir, spec_ids, spec.get("job_id"), spec_manifests)
        if state["authoritative"]:
            by_id = {str(d["depot_id"]): d for d in entries}
            return [
                {
                    "depot_id": did,
                    "manifest_id": str(by_id[did].get("manifest_id") or ""),
                }
                for did in state["incomplete_ids"]
            ]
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
    spec_manifests: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Replay only the journal slice belonging to `job_id`.

    A journal file outlives individual jobs (append-only until a success
    compacts it), so the slice starts after the `job_started` record carrying
    this job's id and stops at the next `job_started` (a later job's records
    never count for this spec). Without a matching start record the journal
    is not authoritative for this spec.

    Incomplete = requested (in-spec) depots minus depots with a durable
    completion in this slice whose manifest matches the spec manifest.
    A depot that failed during manifest preparation (a `depot_failed` with
    no preceding `depot_started`) therefore stays incomplete alongside any
    still-open transfer depot — it must never silently drop out of the
    requested install just because a sibling is open. Out-of-spec records
    are ignored entirely. The all-completed case (crash after compaction,
    before the spec was re-saved as `completed`) yields `[]`.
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

    scoped: List[Dict[str, Any]] = []
    if authoritative:
        for rec in records[start_idx + 1 :]:  # type: ignore[operator]
            if rec.get("kind") == "job_started":
                break
            scoped.append(rec)

    spec_ints: List[int] = []
    for did_str in spec_depot_ids:
        try:
            spec_ints.append(int(did_str))
        except (TypeError, ValueError) as err:
            logger.debug(f"[OmegaResume] Ignoring malformed spec depot_id {did_str!r}: {err}")
    spec_set = set(spec_ints)

    expected_manifest: Dict[int, Optional[int]] = {}
    for did_int in spec_ints:
        raw_mid = None
        if isinstance(spec_manifests, dict):
            raw_mid = spec_manifests.get(str(did_int))
            if raw_mid is None:
                raw_mid = spec_manifests.get(did_int)  # type: ignore[attr-defined]
        try:
            expected_manifest[did_int] = int(raw_mid) if raw_mid is not None else None
        except (TypeError, ValueError):
            expected_manifest[did_int] = None

    def _record_manifest(rec: Dict[str, Any]) -> Optional[int]:
        mid = rec.get("manifest_id")
        if mid is None:
            return None
        try:
            return int(mid)
        except (TypeError, ValueError) as err:
            logger.debug(f"[OmegaResume] Ignoring malformed manifest_id in journal: {err}")
            return None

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
        if did_int not in spec_set:
            continue  # out-of-spec records never affect this job's scope
        rec_mid = _record_manifest(rec)
        expected_mid = expected_manifest.get(did_int)
        if kind == "depot_started":
            if rec_mid is not None and expected_mid is not None and rec_mid != expected_mid:
                continue  # start for a different manifest: not this request
            saw_started = True
            completed.discard(did_int)
            open_depots[did_int] = rec_mid if rec_mid is not None else (expected_mid or 0)
        elif kind == "depot_completed":
            # Durable completion must match the requested manifest; a
            # completion for some other GID proves nothing about this spec.
            if expected_mid is not None and rec_mid != expected_mid:
                continue
            open_depots.pop(did_int, None)
            completed.add(did_int)
        # depot_failed (incl. preparation failures with no start) leaves the
        # depot incomplete via requested-minus-completed below.

    if authoritative:
        incomplete = [str(d) for d in spec_ints if d not in completed]
    else:
        incomplete = [str(d) for d in spec_ints]

    return {
        "authoritative": authoritative,
        "saw_started": saw_started,
        "saw_finished_success": saw_finished_success,
        "open_ids": [str(d) for d in sorted(open_depots) if d in spec_set],
        "completed_ids": [str(d) for d in sorted(completed)],
        "incomplete_ids": incomplete,
    }


def journal_completes_saved_job(output_dir: str | Path, spec: Dict[str, Any]) -> bool:
    """True when this spec's own journal segment proves every depot done.

    Used by dispatch revalidation for finalization-only attempts whose
    marker never landed (crash between worker success and marker write):
    the spec-bound intent plus this journal evidence is sufficient, and
    an acknowledged attempt (see load_finalization_ack) never qualifies.
    """
    req = spec.get("request") if isinstance(spec, dict) else None
    if not isinstance(req, dict) or not isinstance(req.get("depots"), list):
        return False
    entries = [d for d in req["depots"] if isinstance(d, dict) and d.get("depot_id") is not None]
    if not entries:
        return False
    spec_ids = list(dict.fromkeys(str(d["depot_id"]) for d in entries))
    spec_manifests = {
        str(d["depot_id"]): d["manifest_id"]
        for d in entries
        if d.get("manifest_id") is not None
    }
    state = _journal_state_for_job(output_dir, spec_ids, spec.get("job_id"), spec_manifests)
    return bool(state["authoritative"] and not state["incomplete_ids"])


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
    if status not in _NON_TERMINAL_STATUSES and status != "completed":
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

    spec_manifests: Dict[str, Any] = {}
    for d in depots:
        if isinstance(d, dict) and d.get("depot_id") is not None and d.get("manifest_id") is not None:
            spec_manifests[str(d["depot_id"])] = d["manifest_id"]

    spec_job_id = str(raw["job_id"]) if raw.get("job_id") is not None else None
    spec_depot_entries = [d for d in depots if isinstance(d, dict) and d.get("depot_id") is not None]
    # The spec-bound intent (written by Rust under the lease, embedded
    # in job.json) is the ONLY intent identity discovery may offer as
    # recoverable. A loose install-intent.json next to a spec without
    # an embedded intent is not attributed at all -- not even on exact
    # worker match -- because the finalizer/ack chain binds identity
    # to the embedded spec intent; offering loose-only recovery would
    # advertise an action the finalizer must then refuse. Such legacy
    # loose-only state needs a rerun of the original job to persist
    # the embedded intent. (Legacy pending markers WITHOUT an embedded
    # intent remain offerable via the snapshot path below.)
    intent = sanitize_install_intent(raw.get("install_intent"))
    pending = load_pending_finalization(output_dir)
    pending_valid = pending_matches_spec(
        pending,
        app_id=app_id,
        output_dir=output_dir,
        spec_job_id=spec_job_id,
        spec_depots=spec_depot_entries,
    )
    if intent is None and pending is not None and pending.get("install_intent") is not None:
        # Marker-intent-only state has the same problem as loose-only:
        # no embedded identity for finalize/ack to bind to. Do not
        # offer it as pending-valid recovery.
        pending_valid = False

    # One durable attempt-bound ack suppresses rediscovery forever: a
    # successfully finalized attempt still carries its embedded intent +
    # completed journal in the spec, which would otherwise re-offer a
    # finalization-only retry on every startup.
    ack = load_durable_finalization_ack(output_dir)
    if finalization_ack_matches(
        ack,
        spec_job_id,
        intent.get("intent_id") if intent is not None else None,
    ):
        return None

    state = _journal_state_for_job(output_dir, spec_ids, raw.get("job_id"), spec_manifests)
    inc_ids = state["incomplete_ids"]
    # Finalization-only sources (content complete, ASSella state not):
    # 1. a valid pending-finalization marker for this spec+attempt, or
    # 2. journal reconciliation: this job's own segment shows every
    #    requested depot durably completed and an attributed intent is
    #    present (crash after depot completion / terminal-save failure,
    #    before the marker or completed spec landed).
    # An authoritative journal showing incomplete depots always wins over
    # a marker: never finalize-only while transfer work remains.
    journal_complete = bool(state["authoritative"] and not inc_ids)
    journal_incomplete = bool(state["authoritative"] and inc_ids)
    intent_ok = intent is not None and intent_matches_spec(intent, spec_depot_entries, app_id)
    finalization_only = bool(
        (pending_valid and status == "completed" and not journal_incomplete)
        or (intent_ok and journal_complete)
        or (pending_valid and journal_complete)
    )
    if status == "completed" and not finalization_only:
        return None
    if finalization_only:
        inc_ids = []
    elif status == "failed":
        # Resumable when this job's own journal segment is authoritative
        # and requested depots remain incomplete — including prep-only
        # failures (depot_failed with no depot_started) and never-started
        # requested depots. A failure before the segment was written
        # (upfront config error, no job_started) is not authoritative and
        # stays suppressed: nothing was ever attempted on disk.
        if not state["authoritative"] or not inc_ids:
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
    resume_matched_keys: Dict[str, str] = {}
    missing_key_depots: List[str] = []
    inc_set = set(inc_ids)

    for depot in depots:
        if not isinstance(depot, dict) or depot.get("depot_id") is None:
            continue
        did_str = str(depot["depot_id"])
        candidate_key = str(depot.get("key_hex") or stored_keys.get(did_str) or "").strip()
        expected_fp = fingerprints.get(did_str)
        matched = bool(
            candidate_key
            and (not expected_fp or key_fingerprint(candidate_key) == expected_fp)
        )
        if matched:
            resume_matched_keys[did_str] = candidate_key
        # `matched_keys`/`missing_key_depots` describe only the execution
        # subset (historical semantics); `resume_matched_keys` covers every
        # spec depot because Rust `resume` needs a key for each of them.
        if finalization_only:
            continue
        if inc_set and did_str not in inc_set:
            continue
        if matched:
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
        # Sticky requirement: last attempt's proxy_present, the spec's
        # proxy_required, or the intent's requirement (a downgraded spec
        # after an explicit-Direct attempt must not erase the original
        # job's transport requirement).
        proxy_present=bool(
            req.get("proxy_present", False)
            or req.get("proxy_required", False)
            or (intent or {}).get("proxy_required")
        ),
        filelist=filelist_path,
        filelist_available=filelist_available,
        job_id=str(raw["job_id"]) if raw.get("job_id") is not None else None,
        install_intent=intent,
        finalization_only=finalization_only,
        resume_matched_keys=resume_matched_keys,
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


_RECOVERY_DIRS_SETTING = "omega_recovery_dirs"


def registered_recovery_dirs() -> List[str]:
    """Custom output dirs registered pre-launch for restart discovery."""
    try:
        from utils.settings import get_settings

        raw = get_settings().value(_RECOVERY_DIRS_SETTING, "", type=str) or ""
        parsed = json.loads(raw) if raw else []
        if isinstance(parsed, list):
            return [str(d) for d in parsed if d]
    except Exception as err:
        logger.debug(f"[OmegaResume] Recovery-dir registry read skipped: {err}")
    return []


def register_recovery_dir(output_dir: str | Path) -> None:
    """Register a canonical custom output dir BEFORE worker launch.

    Discovery must find interrupted custom-folder jobs even when no DB
    row exists yet (registration is a finalize-time write), so the dir is
    recorded in settings at staging time and removed only by a matching
    ack-consume or discard.
    """
    try:
        from utils.settings import get_settings

        canonical = os.path.normpath(str(output_dir))
        dirs = registered_recovery_dirs()
        if canonical not in dirs:
            dirs.append(canonical)
            get_settings().setValue(_RECOVERY_DIRS_SETTING, json.dumps(dirs))
    except Exception as err:
        logger.debug(f"[OmegaResume] Recovery-dir registration skipped: {err}")


def unregister_recovery_dir(output_dir: str | Path) -> None:
    """Remove exactly this output dir from the recovery registry."""
    try:
        from utils.settings import get_settings

        canonical = os.path.normpath(str(output_dir))
        dirs = [d for d in registered_recovery_dirs() if os.path.normpath(d) != canonical]
        get_settings().setValue(_RECOVERY_DIRS_SETTING, json.dumps(dirs))
    except Exception as err:
        logger.debug(f"[OmegaResume] Recovery-dir unregistration skipped: {err}")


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
        # Pre-launch registered custom outputs: discovery must not depend
        # on the installed-games DB row existing yet.
        extras.extend(registered_recovery_dirs())
        try:
            from managers.db_manager import DatabaseManager

            for row in (DatabaseManager().get_standalone_games() or {}).values():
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

    finalization_only = bool(getattr(job, "finalization_only", False))
    # Full installation intent (desired depots/build/branch/pin/DLC/file
    # selection) is kept strictly separate from the execution subset below.
    # Legacy jobs saved before intent persistence have none: finalization
    # must then merge-preserve existing records instead of pruning to the
    # execution subset or guessing build/pin (see post_install).
    intent = sanitize_install_intent(getattr(job, "install_intent", None))
    if intent is None:
        # Directly-constructed jobs (tests/tools) may carry no attributed
        # intent: re-derive ONLY the spec-embedded intent, mirroring
        # discovery. Loose install-intent files and marker-embedded
        # intents are never adopted here -- they have no embedded
        # identity for the finalizer/ack chain to bind to (legacy
        # markers without an intent still forward their desired/manifest
        # snapshot below via pending_marker).
        spec_bound = load_job_spec_file(job.output_dir)
        if spec_bound is not None:
            intent = sanitize_install_intent(spec_bound.get("install_intent"))
    pending_marker: Optional[Dict[str, Any]] = None
    if finalization_only:
        pending_marker = load_pending_finalization(job.output_dir)

    inc_set = {str(d) for d in (job.incomplete_depot_ids or [])}
    if finalization_only:
        entries: List[Dict[str, Any]] = []
    else:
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

    spec_depots_payload: List[Dict[str, Any]] = []
    for entry in job.depots:
        if not isinstance(entry, dict) or entry.get("depot_id") is None:
            continue
        spec_depots_payload.append(
            {
                "depot_id": str(entry["depot_id"]),
                "manifest_id": str(entry["manifest_id"]) if entry.get("manifest_id") is not None else None,
                "manifest_path": str(entry.get("manifest_path") or ""),
            }
        )
    resume_keys = dict(getattr(job, "resume_matched_keys", None) or {})
    if not resume_keys:
        resume_keys = dict(job.matched_keys or {})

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
        # Original saved-job identity + transport requirement. The Rust
        # `resume` guard keys off the persisted spec; Python must never
        # silently downgrade a proxied job to a fresh direct download.
        "_omega_resume_output_dir": job.output_dir,
        "_omega_output_dir": job.output_dir,
        "_omega_resume_job_id": getattr(job, "job_id", None),
        "_omega_resume_proxy_required": bool(getattr(job, "proxy_present", False)),
        "_omega_proxy_gate_pending": bool(getattr(job, "proxy_present", False)),
        "_omega_finalization_only": finalization_only,
        "_omega_resume_spec_depots": spec_depots_payload,
        "_resume_keys": resume_keys,
    }
    if pending_marker is not None:
        # Legacy finalization-only jobs without an intent still carry the
        # marker's desired snapshot for the trusted-state merge in
        # post_install (never promoted to a fake full intent).
        game_data["_omega_marker_desired_depots"] = list(pending_marker.get("desired_depot_ids") or [])
        game_data["_omega_marker_manifests"] = dict(pending_marker.get("manifests") or {})
        if pending_marker.get("worker_job_id"):
            game_data.setdefault("_omega_worker_job_id", pending_marker["worker_job_id"])
    if intent is not None:
        game_data["_omega_install_intent"] = intent
        if intent.get("intent_id"):
            game_data["_omega_intent_id"] = intent["intent_id"]
        bound_worker = intent.get("worker_job_id") or getattr(job, "job_id", None)
        if bound_worker:
            game_data.setdefault("_omega_worker_job_id", bound_worker)
        # Mirror intent fields finalizers read directly, without guessing:
        # only values the original job actually persisted are forwarded.
        if intent.get("buildid"):
            game_data.setdefault("buildid", intent["buildid"])
        if intent.get("branch"):
            game_data.setdefault("branch", intent["branch"])
        if intent.get("pin_build") is not None:
            game_data.setdefault("pin_build", bool(intent["pin_build"]))
        if intent.get("is_rollback"):
            game_data.setdefault("_is_rollback", True)
        if intent.get("is_bundle_stale"):
            game_data.setdefault("is_bundle_stale", True)
        if intent.get("is_dlc_only"):
            game_data.setdefault("is_dlc_only", True)
        # Explicit (possibly empty) authoritative DLC selection is always
        # forwarded, under both keys sync consumers read.
        game_data.setdefault("selected_dlcs", list(intent.get("selected_dlcs") or []))
        game_data.setdefault("selected_dlc_appids", list(intent.get("selected_dlcs") or []))
    if job.is_standalone:
        game_data["is_standalone"] = True
        game_data["source"] = "Standalone"

    # Forward the original selective file list when it still exists.
    # _prepare_downloads turns `selected_files_list` back into a -filelist
    # for the worker; literal paths are normalized to '/' while `regex:`
    # entries are preserved verbatim without corrupting escapes.
    if getattr(job, "filelist_available", False) and getattr(job, "filelist", None):
        from utils.manifest_resolver import normalize_filelist_line

        try:
            lines = []
            for raw_line in Path(job.filelist).read_text(
                encoding="utf-8", errors="ignore"
            ).splitlines():
                norm_line = normalize_filelist_line(raw_line)
                if norm_line is not None:
                    lines.append(norm_line)
            if lines:
                game_data["selected_files_list"] = lines
        except (OSError, ValueError) as err:
            logger.debug(f"[OmegaResume] Could not read persisted filelist {job.filelist}: {err}")
    if "selected_files_list" not in game_data and intent and intent.get("selected_files"):
        # The intent snapshot survives temp-file cleanup; prefer it over
        # silently widening a selective install to the full depot.
        game_data["selected_files_list"] = list(intent["selected_files"])
    elif getattr(job, "filelist", None) and "selected_files_list" not in game_data:
        game_data["_resume_filelist_missing"] = True

    return game_data, selected_depots, job.dest_path


def dismiss_incomplete_omega_job(
    output_dir: str,
    *,
    expected_job_id: Optional[str] = None,
    expected_intent_fingerprint: Optional[str] = None,
) -> bool:
    """Discard one incomplete job under the install lease.

    Removes spec + filelist snapshot + intent + marker + ack, but only
    when the binding still matches the attempt the user was prompted
    about: a stale prompt for attempt A must never delete attempt B's
    fresh state. Refuses while a worker holds the lease.
    """
    removed = False
    try:
        with _pinned_omega_fd(output_dir, create=False) as dir_fd:
            with _install_lease(dir_fd):
                spec = _load_spec_at(dir_fd)
                if expected_job_id is not None:
                    spec_job, _ = _spec_binding_or_none(spec)
                    if spec is None or spec_job != str(expected_job_id):
                        logger.debug(
                            "[OmegaResume] Dismiss refused: saved job changed since prompt"
                        )
                        return False
                if expected_intent_fingerprint is not None:
                    embedded = sanitize_install_intent(spec.get("install_intent")) if spec else None
                    current_fp = intent_fingerprint(embedded) if embedded else ""
                    file_intent = sanitize_install_intent(_read_json_at(dir_fd, _INTENT_FILENAME))
                    if file_intent is not None:
                        current_fp = intent_fingerprint(file_intent)
                    if not current_fp or current_fp != expected_intent_fingerprint:
                        return False
                for name in ("job.json", "filelist.txt", _INTENT_FILENAME, _PENDING_FILENAME, _ACK_FILENAME):
                    if _unlink_at(dir_fd, name) and name == "job.json":
                        removed = True
                if removed:
                    unregister_recovery_dir(output_dir)
    except (OSError, RuntimeError) as err:
        logger.debug(f"[OmegaResume] Dismiss refused for {output_dir}: {err}")
        return False
    return removed
