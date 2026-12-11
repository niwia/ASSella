"""
Modular download-engine selection for ASSella.

Supports swapping between the native Rust ``omega_factor`` engine (default when
a binary is available) and the legacy ``.NET`` ``DepotDownloaderMod`` engine
via Settings -> Advanced -> Download Engine.

This module intentionally avoids importing PyQt6 at import time so Qt-free
helpers such as ``manifest_dump`` can inspect engine selection without loading
GUI modules.
"""

import inspect
import logging
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence

logger = logging.getLogger(__name__)

ENGINE_OMEGA = "omega_factor"
ENGINE_DDM = "depotdownloader"
DEFAULT_DOWNLOAD_ENGINE = ENGINE_OMEGA

DOWNLOAD_ENGINE_OPTIONS = (
    ("omega_factor (Default — Native Rust)", ENGINE_OMEGA),
    ("DepotDownloaderMod (Legacy .NET)", ENGINE_DDM),
)


# ELF e_machine values for the hosts we ship omega_factor builds for.
_ELF_MACHINE_BY_HOST = {"x86_64": 62, "amd64": 62, "aarch64": 183, "arm64": 183}


def _candidate_arch_ok(path) -> bool:
    """True unless `path` is an ELF binary built for a different host arch.

    The x86_64 source tarball ships `deps/omega_factor` (x86_64 ELF); on an
    aarch64 install the bare-name fallback would otherwise select it and die
    with `Exec format error` instead of falling back to DepotDownloaderMod.
    Non-ELF candidates (scripts/wrappers) and unreadable files are accepted
    and left for the OS loader to judge.
    """
    expected = _ELF_MACHINE_BY_HOST.get((platform.machine() or "").lower())
    if expected is None:
        return True
    try:
        with open(path, "rb") as fh:
            header = fh.read(20)
    except OSError:
        return True
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return True
    byte_order = "little" if header[5] == 1 else "big"
    e_machine = int.from_bytes(header[18:20], byte_order)
    if e_machine == expected:
        return True
    logger.warning(
        "[DownloadEngine] Skipping omega_factor at %s: ELF machine %s does not "
        "match host %s (wrong-arch binary, e.g. from the x86_64 source tarball)",
        path,
        e_machine,
        platform.machine(),
    )
    return False


def find_omega_binary() -> Optional[str]:
    """Locate the omega_factor worker binary (deps/ or PATH)."""
    from utils.helpers import resource_path

    machine = (platform.machine() or "").lower()
    suffix = "-aarch64" if machine in ("aarch64", "arm64") else ""
    names = [f"omega_factor{suffix}"] if suffix else []
    names.append("omega_factor")

    candidates = []
    for name in names:
        candidates.append(resource_path(os.path.join("deps", name)))
    # Module-relative fallback (resource_path keys off sys.argv[0]): src/core/ -> src/deps/.
    src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in names:
        candidates.append(os.path.join(src_dir, "deps", name))

    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            if not _candidate_arch_ok(cand):
                continue
            # resource_path() returns a Path; callers build argv lists and
            # join them with str flags, so normalize to str here (the
            # 21:49 crash in assella_20261210_214732.log was exactly this).
            return str(cand)
    found = shutil.which("omega_factor")
    if found and _candidate_arch_ok(found):
        return found
    return None


def normalize_download_engine(raw: Optional[str]) -> str:
    """Normalize persisted engine names to ENGINE_OMEGA or ENGINE_DDM."""
    val = str(raw or "").strip().lower()
    if val in (ENGINE_DDM, "ddm", "legacy", "depotdownloader_mod"):
        return ENGINE_DDM
    if val in (ENGINE_OMEGA, "omega", "rust", "default"):
        return ENGINE_OMEGA
    return DEFAULT_DOWNLOAD_ENGINE


def get_selected_download_engine(settings=None) -> str:
    """Return the user-configured download engine (`omega_factor` by default).

    Honours explicit ``download_engine`` first; otherwise falls back to legacy
    ``use_omega_factor`` if explicitly written; otherwise defaults to
    ``DEFAULT_DOWNLOAD_ENGINE`` (``omega_factor``).
    """
    try:
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()
        explicit = settings.value("download_engine", None)
        if explicit is not None and str(explicit).strip() != "":
            return normalize_download_engine(str(explicit))
        legacy = settings.value("use_omega_factor", None)
        if legacy is not None:
            if isinstance(legacy, str):
                use_omega = legacy.strip().lower() in ("true", "1", "yes")
            else:
                use_omega = bool(legacy)
            return ENGINE_OMEGA if use_omega else ENGINE_DDM
    except Exception as err:
        logger.debug(f"[DownloadEngine] Could not read download_engine setting: {err}")
    return DEFAULT_DOWNLOAD_ENGINE


def set_selected_download_engine(settings, engine: str) -> str:
    """Persist ``download_engine`` cleanly and keep ``use_omega_factor`` synced."""
    norm = normalize_download_engine(engine)
    settings.setValue("download_engine", norm)
    settings.setValue("use_omega_factor", norm == ENGINE_OMEGA)
    return norm


# ---------------------------------------------------------------------------
# Shared launch policy
#
# ONE place decides how a Python-side launch talks to whichever engine runs
# it, so fresh / resume / proxy-rotation / workshop / selective launches can
# never drift apart:
#
# * Omega (Rust worker): internal adaptive concurrency only
#   (``-auto-downloads`` with the worker's own defaults, NEVER a
#   ``-max-downloads`` value copied from ASSella settings, and never the
#   legacy external autotuner state), plus an explicit
#   ``-speed-limit <bytes/sec>`` startup cap snapshot (0 = unlimited, always
#   passed explicitly by Python launches so a stale saved spec can never
#   silently resurrect a cap the user removed for this job).
# * DDM (.NET worker): the fixed ``max_downloads`` setting, exactly, with no
#   autotune learning and no speed-cap argument (DDM has no such flag).
#
# Settings edits are NEXT-JOB only: a task snapshots the speed limit (and,
# for fresh jobs, the requested region) when the task run starts and reuses
# that snapshot for every in-process relaunch (proxy rotation) instead of
# re-reading settings mid-job.
# ---------------------------------------------------------------------------

_BYTES_PER_DECIMAL_MB = 1_000_000
_DOWNLOAD_SPEED_LIMIT_MAX_MBPS = 1000
_FIXED_MAX_DOWNLOADS_MIN = 1
_FIXED_MAX_DOWNLOADS_MAX = 30


def _finite_float_or_none(value):
    """Finite float for ``value``, or ``None`` when not safely usable.

    Mirrors the primary ``utils.settings`` sanitiser: booleans, ``None``,
    empty/non-numeric text, and non-finite values (``nan``/``inf`` in any
    form, including ``float("1e999")``) are rejected rather than clamped
    into a misleading cap (``min(1000, nan)`` would otherwise yield 1000).
    Finite numeric input keeps its fractional value.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError, OverflowError) as err:
            logger.debug(
                "[DownloadEngine] Invalid numeric speed value (type=str): %s",
                type(err).__name__,
            )
            return None
    else:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as err:
            logger.debug(
                "[DownloadEngine] Invalid numeric speed value (type=%s): %s",
                type(value).__name__,
                type(err).__name__,
            )
            return None
    return number if math.isfinite(number) else None


def get_download_speed_limit_bps(settings=None) -> int:
    """Bytes/sec startup cap for Omega launches (0 = unlimited).

    Delegates to ``utils.settings.get_download_speed_limit_bps`` (the key
    owner: ``download_speed_limit_mbps``, decimal MB/s) when present and
    falls back to parsing that key directly so this module stays usable
    with bare settings doubles. A delegated helper that raises or returns
    an unusable (non-finite/boolean) value never propagates and never
    silently drops a valid stored cap: the direct fallback parse retains
    fractional positive caps (rounded to the nearest byte/sec) and clamps
    to [0, 1000] MB/s, while NaN/inf/bool/invalid stored values read as
    0 (unlimited), exactly like the primary settings path.
    """
    try:
        from utils.settings import get_download_speed_limit_bps as _settings_impl

        delegated = _finite_float_or_none(_settings_impl(settings))
        if delegated is not None:
            return max(0, int(round(delegated)))
        logger.debug(
            "[DownloadEngine] Settings speed-limit helper returned an unusable value; parsing key directly"
        )
    except Exception as err:
        logger.debug(f"[DownloadEngine] Settings speed-limit helper unavailable ({err}); parsing key directly")
    if settings is None:
        try:
            from utils.settings import get_settings

            settings = get_settings()
        except Exception as err:
            logger.debug(f"[DownloadEngine] Could not load settings for speed limit: {err}")
            return 0
    try:
        raw = settings.value("download_speed_limit_mbps", 0)
    except Exception as err:
        logger.debug(f"[DownloadEngine] Could not read download_speed_limit_mbps ({err}); treating as unlimited")
        return 0
    mbps = _finite_float_or_none(raw)
    if mbps is None:
        logger.debug(f"[DownloadEngine] Invalid download_speed_limit_mbps {raw!r}; treating as unlimited")
        return 0
    mbps = max(0.0, min(float(_DOWNLOAD_SPEED_LIMIT_MAX_MBPS), mbps))
    return int(round(mbps * _BYTES_PER_DECIMAL_MB))


def get_fixed_max_downloads(settings=None, default: int = 8) -> int:
    """DDM's fixed chunk concurrency: the ``max_downloads`` setting, clamped.

    No legacy autotune: the stale ``auto_max_downloads`` toggle and learned
    tables are ignored entirely.
    """
    fallback = max(_FIXED_MAX_DOWNLOADS_MIN, min(_FIXED_MAX_DOWNLOADS_MAX, int(default)))
    if settings is None:
        try:
            from utils.settings import get_settings

            settings = get_settings()
        except Exception as err:
            logger.debug(f"[DownloadEngine] Could not load settings for max_downloads: {err}")
            return fallback
    try:
        try:
            raw = settings.value("max_downloads", fallback, type=int)
        except TypeError:
            raw = settings.value("max_downloads", fallback)
        return max(_FIXED_MAX_DOWNLOADS_MIN, min(_FIXED_MAX_DOWNLOADS_MAX, int(raw)))
    except (TypeError, ValueError, AttributeError):
        return fallback


def format_speed_limit_mbps(speed_limit_bps) -> str:
    """Decimal MB/s text for a bytes/sec cap (``5000000`` -> ``"5"``)."""
    number = _finite_float_or_none(speed_limit_bps)
    bps = 0 if number is None else max(0, int(round(number)))
    mbps = bps / _BYTES_PER_DECIMAL_MB
    if float(mbps).is_integer():
        return str(int(mbps))
    return f"{mbps:.6f}".rstrip("0").rstrip(".")


def speed_cap_suffix(speed_limit_bps) -> str:
    """``" (cap: 5 MB/s)"`` for a configured cap, else ``""`` (unlimited)."""
    number = _finite_float_or_none(speed_limit_bps)
    bps = 0 if number is None else max(0, int(round(number)))
    if bps <= 0:
        return ""
    return f" (cap: {format_speed_limit_mbps(bps)} MB/s)"


def region_tag(cell_id) -> str:
    """Short requested-region tag, ALWAYS present (never ``""``/``None``).

    Explicit preset cells display their short code (``141`` -> ``"maa2"``)
    and explicit custom cells fall back to the numeric ``"cell N"`` form.
    Cell 0 (Directory auto/geolocation request) displays ``"Auto"`` — an
    honest statement that no region was requested, never a claim that a
    geographic lock was achieved. Unparseable/unknown input displays
    ``"N/A"``. Callers whose worker route requested no cell at all
    (explicit server list / LAN cache) use ``region_not_applicable``
    instead of this function so those routes read ``"N/A"`` rather than
    falsely naming a selected cell (or ``"Auto"``).
    """
    if isinstance(cell_id, bool):
        logger.debug(f"[DownloadEngine] Invalid download region cell_id {cell_id!r}")
        return "N/A"
    try:
        cid = int(cell_id)
    except (TypeError, ValueError, OverflowError) as err:
        logger.debug(f"[DownloadEngine] Invalid download region cell_id {cell_id!r}: {err}")
        return "N/A"
    if cid <= 0:
        return "Auto"
    try:
        from utils.settings import format_download_region

        tag = format_download_region(cid)
        if tag and str(tag) != "Auto":
            return str(tag)
    except Exception as err:
        logger.debug(f"[DownloadEngine] Region formatter unavailable ({err}); using preset table")
    try:
        from utils.settings import STEAM_DOWNLOAD_REGIONS

        for label, preset_id in STEAM_DOWNLOAD_REGIONS:
            if int(preset_id) == cid and "(" in label:
                code = label.rsplit("(", 1)[1].rstrip(")").strip().lower()
                if code:
                    return code
    except Exception as err:
        logger.debug(f"[DownloadEngine] Region preset table unavailable: {err}")
    return f"cell {cid}"


def region_suffix(cell_id, *, region_not_applicable: bool = False) -> str:
    """``" | maa2"`` / ``" | Auto"`` / ``" | cell 77"`` / ``" | N/A"``.

    Always non-empty: the region segment is appended after the ETA (or
    phase) text by every label format, so the user can always see which
    region the request asked for — or that it asked for none.
    ``region_not_applicable=True`` is for worker routes that requested no
    cell at all (explicit servers / LAN cache / unknown route): it wins
    over any cell id so a selected cell is never pretended to be in use.
    """
    if region_not_applicable:
        return " | N/A"
    return f" | {region_tag(cell_id)}"


def format_wire_speed(speed_bps) -> str:
    """Shared wire-speed text (binary units, one decimal — Omega style)."""
    try:
        bps = float(speed_bps or 0)
    except (TypeError, ValueError) as err:
        logger.debug(f"[DownloadEngine] Invalid wire speed {speed_bps!r}: {err}")
        bps = 0.0
    if bps < 1024:
        return f"{bps:.1f} B/s"
    if bps < 1024**2:
        return f"{bps / 1024:.1f} KB/s"
    return f"{bps / (1024**2):.1f} MB/s"


def format_eta(seconds) -> str:
    """Shared ETA text (``90`` -> ``"1m 30s remaining"``)."""
    try:
        s = int(max(0.0, float(seconds or 0)))
    except (TypeError, ValueError) as err:
        logger.debug(f"[DownloadEngine] Invalid ETA seconds {seconds!r}: {err}")
        s = 0
    if s < 60:
        return f"{s}s remaining"
    if s < 3600:
        return f"{s // 60}m {s % 60}s remaining"
    return f"{s // 3600}h {(s % 3600) // 60}m remaining"


def format_speed_label(
    speed_text=None,
    eta_text=None,
    phase_text=None,
    *,
    speed_limit_bps=0,
    cell_id=0,
    region_not_applicable: bool = False,
) -> str:
    """The one speed/status label format shared by every download route.

    ``Speed: X (cap: Y MB/s) | ETA: … | maa2`` when a speed is known, the
    phase text (caller supplies any trailing ``...``) otherwise. The cap
    segment appears whenever a cap is configured (> 0); the region segment
    is ALWAYS appended after the ETA/phase text — an explicit code
    (``maa2``), the numeric fallback (``cell 77``), ``Auto`` for a
    Directory cell-0 request, or ``N/A`` when the route requested no cell
    (``region_not_applicable``) — the same suffixes in live, heartbeat,
    phase, and paused labels, never dropped in silence.
    """
    cap = speed_cap_suffix(speed_limit_bps)
    region = region_suffix(cell_id, region_not_applicable=region_not_applicable)
    if speed_text:
        if eta_text:
            return f"Speed: {speed_text}{cap} | ETA: {eta_text}{region}"
        if phase_text:
            return f"Speed: {speed_text}{cap} | {phase_text}{region}"
        return f"Speed: {speed_text}{cap}{region}"
    if phase_text:
        return f"{phase_text}{cap}{region}"
    return ""


_PROXY_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s@]*@)")


def _fallback_redact_proxy_text(text: str) -> str:
    def _repl(match):
        userinfo = match.group(2)[:-1]
        if ":" in userinfo:
            userinfo = userinfo.split(":", 1)[0] + ":***"
        return f"{match.group(1)}{userinfo}@"

    return _PROXY_USERINFO_RE.sub(_repl, text)


def redact_proxy_url(url) -> str:
    """Proxy URL safe for status/logs: credentials masked, host kept.

    Delegates to the provider-owned ``utils.kuroko.redact.redact_proxy_url``
    when available; falls back to masking only the password segment so no
    caller can ever emit a raw credential meanwhile.
    """
    if not url:
        return ""
    try:
        from utils.kuroko.redact import redact_proxy_url as _provider_impl

        return str(_provider_impl(str(url)))
    except Exception as err:
        logger.debug(f"[DownloadEngine] Provider proxy redactor unavailable ({err}); using fallback")
    return _fallback_redact_proxy_text(str(url))


def redact_proxy_text(text):
    """Free text (errors, command logs) with any proxy credentials masked."""
    if text is None:
        return text
    rendered = str(text)
    try:
        from utils.kuroko.redact import redact_proxy_text as _provider_impl

        return str(_provider_impl(rendered))
    except Exception as err:
        logger.debug(f"[DownloadEngine] Provider proxy text redactor unavailable ({err}); using fallback")
    return _fallback_redact_proxy_text(rendered)


def proxy_provider_kwargs(func, proxy_url=None, require_proxy: bool = False):
    """Kwargs for a network-provider call under request-scoped proxying.

    Returns ``{}`` when no proxy is required (provider defaults apply —
    the unchanged DDM path), the explicit ``proxy_url``/``require_proxy``
    kwargs when the provider accepts them, or ``None`` when a proxy is
    required but the provider cannot route per-client (callers must then
    fail closed to local-cache-only instead of invoking the provider
    direct).
    """
    if not require_proxy:
        return {}
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError) as err:
        logger.debug(f"[DownloadEngine] Cannot inspect provider {func!r} for proxy support: {err}")
        return None
    if "proxy_url" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return {"proxy_url": proxy_url, "require_proxy": True}
    logger.debug(f"[DownloadEngine] Provider {func!r} cannot route via request proxy; failing closed")
    return None


def _valid_owned_pgid(proc, owned_pgid):
    """Validated owned process-group id, or None (never the caller's group)."""
    if owned_pgid is None or os.name != "posix":
        return None
    if isinstance(owned_pgid, bool) or not isinstance(owned_pgid, int):
        logger.debug(f"[DownloadEngine] Ignoring invalid owned_pgid {owned_pgid!r}")
        return None
    if owned_pgid <= 1:
        logger.warning(f"[DownloadEngine] Refusing process-group signal for pgid {owned_pgid}")
        return None
    try:
        if owned_pgid == os.getpgrp():
            logger.error("[DownloadEngine] Refusing to signal the caller's own process group")
            return None
    except OSError as err:
        logger.debug(f"[DownloadEngine] getpgrp failed: {err}")
    proc_pid = getattr(proc, "pid", None)
    if proc_pid is not None and owned_pgid != proc_pid:
        logger.warning(
            f"[DownloadEngine] Owned pgid {owned_pgid} != worker pid {proc_pid}; ignoring group"
        )
        return None
    return owned_pgid


def _group_alive(pgid) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as err:
        logger.debug(f"[DownloadEngine] killpg probe failed for pgid {pgid}: {err}")
        return False


def process_group_alive(pgid) -> bool:
    """True if any member of an owned POSIX process group still exists."""
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return False
    if os.name != "posix":
        return False
    return _group_alive(pgid)


def _wait_group_dead(pgid, timeout) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout or 0))
    while True:
        if not _group_alive(pgid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def _signal_group(pgid, sig) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        logger.debug(f"[DownloadEngine] Process group {pgid} already gone")
    except OSError as err:
        logger.warning(f"[DownloadEngine] killpg({pgid}, {sig}) failed: {err}")


def shutdown_process(
    proc,
    *,
    grace_timeout: float = 3.0,
    kill_timeout: float = 3.0,
    terminate_tree=None,
    kill_tree=None,
    close_stdin: bool = True,
    wait_first_timeout: float = 0.0,
    owned_pgid=None,
) -> None:
    """Bounded reaping for worker children across routes.

    Hook signature is uniform: ``terminate_tree(proc)`` / ``kill_tree(proc)``.
    A hook ``TypeError`` (signature mismatch) is NEVER swallowed silently:
    the first such error is saved, direct/group fallback signals complete
    the bounded terminate/kill/reap and stream closes, and only then is
    the saved error re-raised — loud, but never instead of cleanup.

    ``owned_pgid`` is the process-group id captured at spawn
    (``start_new_session=True``, POSIX): escalation signals the whole
    owned group (``killpg``) independently of parent exit, so a TERM-
    ignoring descendant holding inherited stdout cannot strand readers.
    Validation refuses the caller's own group and any pgid that is not
    the spawned worker's pid. Without an owned group, legacy tree hooks /
    direct signals apply (cross-platform fallback).

    Normal completion passes ``wait_first_timeout > 0``: a child that has
    closed stdout but not yet exited exits naturally with no signal.
    Cancel/exception paths leave it 0 (terminate-first). All waits are
    bounded; streams are always closed.
    """
    if proc is None:
        return
    saved_hook_exc = None
    try:
        if close_stdin:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except Exception as err:
                    logger.debug(f"[DownloadEngine] Closing worker stdin skipped: {err}")
        try:
            parent_running = proc.poll() is None
        except Exception as err:
            logger.debug(f"[DownloadEngine] Worker poll failed during shutdown: {err}")
            parent_running = False
        pgid = _valid_owned_pgid(proc, owned_pgid)
        if parent_running and wait_first_timeout and float(wait_first_timeout) > 0:
            try:
                proc.wait(timeout=float(wait_first_timeout))
                parent_running = False
            except subprocess.TimeoutExpired:
                parent_running = True
            except Exception as err:
                logger.debug(f"[DownloadEngine] Worker natural-exit wait failed: {err}")
                try:
                    parent_running = proc.poll() is None
                except Exception:
                    parent_running = False
        group_alive = bool(pgid) and _group_alive(pgid)
        if parent_running or group_alive:
            # ---- TERM phase ----
            try:
                if pgid:
                    _signal_group(pgid, signal.SIGTERM)
                elif terminate_tree is not None:
                    terminate_tree(proc)
                else:
                    proc.terminate()
            except TypeError as hook_err:
                logger.error(
                    f"[DownloadEngine] terminate_tree hook signature mismatch: {hook_err}"
                )
                saved_hook_exc = hook_err
                try:
                    if pgid:
                        _signal_group(pgid, signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception as term_err:
                    logger.debug(f"[DownloadEngine] Fallback terminate failed: {term_err}")
            except Exception as err:
                logger.debug(f"[DownloadEngine] Worker terminate failed: {err}")
            # Grace wait (parent + group share one bounded deadline).
            _deadline = time.monotonic() + max(0.0, float(grace_timeout or 0))
            try:
                if proc.poll() is None:
                    proc.wait(timeout=max(0.0, _deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                logger.debug("[DownloadEngine] Worker still running after terminate grace; escalating")
            except Exception as err:
                logger.debug(f"[DownloadEngine] Worker wait after terminate failed: {err}")
            if pgid:
                _wait_group_dead(pgid, max(0.0, _deadline - time.monotonic()))
            try:
                still_running = proc.poll() is None
            except Exception:
                still_running = False
            if still_running or (pgid and _group_alive(pgid)):
                # ---- KILL phase ----
                try:
                    if pgid:
                        _signal_group(pgid, signal.SIGKILL)
                    elif kill_tree is not None:
                        kill_tree(proc)
                    else:
                        proc.kill()
                except TypeError as hook_err:
                    logger.error(
                        f"[DownloadEngine] kill_tree hook signature mismatch: {hook_err}"
                    )
                    if saved_hook_exc is None:
                        saved_hook_exc = hook_err
                    try:
                        if pgid:
                            _signal_group(pgid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except Exception as kill_err:
                        logger.debug(f"[DownloadEngine] Fallback kill failed: {kill_err}")
                except Exception as kill_err:
                    logger.debug(f"[DownloadEngine] Worker kill failed: {kill_err}")
                _deadline = time.monotonic() + max(0.0, float(kill_timeout or 0))
                try:
                    if proc.poll() is None:
                        proc.wait(timeout=max(0.0, _deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    logger.warning("[DownloadEngine] Worker survived kill wait; abandoning the wait")
                except Exception as wait_err:
                    logger.debug(f"[DownloadEngine] Worker wait after kill failed: {wait_err}")
                if pgid and not _wait_group_dead(
                    pgid, max(0.0, _deadline - time.monotonic())
                ):
                    logger.warning("[DownloadEngine] Owned process group survived kill wait")
    finally:
        for stream_name in ("stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as err:
                    logger.debug(f"[DownloadEngine] Closing worker {stream_name} skipped: {err}")
    if saved_hook_exc is not None:
        raise saved_hook_exc


@dataclass(frozen=True)
class OmegaLaunchPolicy:
    """Snapshot of the Omega launch settings for one job run.

    ``speed_limit_bps`` is read from settings ONCE at task-run start
    (next-job semantics) and reused verbatim for the fresh launch, a
    startup resume, and every in-process proxy rotation. ``cell_id`` is
    the region the request actually asked for (fresh: the configured
    region at prep time; resume: the saved spec's region, never the
    current setting) and is used only for labelling — the worker receives
    it through its own route-specific argument.
    ``region_not_applicable`` marks worker routes that requested no cell
    at all (explicit server list / LAN cache / unknown route): the label
    then reads ``N/A`` instead of naming any selected cell.
    """

    speed_limit_bps: int = 0
    cell_id: int = 0
    region_not_applicable: bool = False

    def __post_init__(self):
        number = _finite_float_or_none(self.speed_limit_bps)
        bps = 0 if number is None else max(0, int(round(number)))
        if isinstance(self.cell_id, bool):
            cid = 0
        else:
            try:
                cid = max(0, int(self.cell_id or 0))
            except (TypeError, ValueError, OverflowError):
                cid = 0
        object.__setattr__(self, "speed_limit_bps", bps)
        object.__setattr__(self, "cell_id", cid)
        object.__setattr__(self, "region_not_applicable", bool(self.region_not_applicable))

    @classmethod
    def snapshot(
        cls, settings=None, cell_id=None, region_not_applicable: bool = False
    ) -> "OmegaLaunchPolicy":
        """Capture the current settings speed cap (and region unless given)."""
        bps = get_download_speed_limit_bps(settings)
        if cell_id is None:
            try:
                from utils.settings import get_download_cell_id

                cell_id = get_download_cell_id(settings) if settings is not None else 0
            except Exception as err:
                logger.debug(f"[DownloadEngine] Could not snapshot download region: {err}")
                cell_id = 0
        return cls(
            speed_limit_bps=bps,
            cell_id=cell_id,
            region_not_applicable=region_not_applicable,
        )

    def speed_limit_args(self) -> list:
        """Explicit startup cap, always passed (including explicit 0)."""
        return ["-speed-limit", str(int(self.speed_limit_bps))]

    def auto_downloads_args(self) -> list:
        """Internal worker AIMD defaults; carries no settings-derived cap."""
        return ["-auto-downloads"]

    def cellid_args(self) -> list:
        return ["-cellid", str(int(self.cell_id))] if int(self.cell_id) > 0 else []

    def cap_suffix(self) -> str:
        return speed_cap_suffix(self.speed_limit_bps)

    def region_suffix(self) -> str:
        return region_suffix(
            self.cell_id, region_not_applicable=self.region_not_applicable
        )

    def label_suffix(self) -> str:
        """Cap + region suffix shared by speed/phase/pause labels."""
        return self.cap_suffix() + self.region_suffix()


# Worker ``--help`` capability probe (cached per binary identity). Python
# launches always pass ``-speed-limit`` explicitly; a worker predating that
# flag would reject it as unknown, so launches fail closed here with a
# rebuild message instead of silently running unlimited.
OMEGA_LAUNCH_TOKENS = (
    "-intent",
    "-expected-job",
    "-expected-intent",
    "-remaining-only",
    "-speed-limit",
)

_OMEGA_WORKER_HELP_CACHE: dict = {}


def omega_worker_help_text(binary) -> str:
    key = None
    try:
        st = os.stat(binary)
        key = (str(binary), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(binary), None, None)
    if key in _OMEGA_WORKER_HELP_CACHE:
        return _OMEGA_WORKER_HELP_CACHE[key]
    try:
        proc = subprocess.run(
            [str(binary), "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        text = (proc.stdout or "") + (proc.stderr or "")
    except Exception as err:
        logger.debug(f"[DownloadEngine] Worker capability probe failed for {binary}: {err}")
        text = ""
    _OMEGA_WORKER_HELP_CACHE[key] = text
    return text


def omega_worker_missing_capabilities(binary, argv, required_tokens: Optional[Sequence[str]] = None) -> list:
    """Launch tokens present in ``argv`` that this worker's help lacks."""
    tokens = tuple(required_tokens) if required_tokens is not None else OMEGA_LAUNCH_TOKENS
    required = [tok for tok in tokens if tok in argv]
    if not required:
        return []
    help_text = omega_worker_help_text(binary)
    return [tok for tok in required if tok not in help_text]


def omega_worker_capability_error(binary, missing) -> str:
    """Actionable fail-closed message for a worker missing launch flags."""
    listing = ", ".join(missing) or "<none>"
    msg = (
        f"omega_factor worker at {binary} lacks required launch flag(s) {listing} "
        "in --help; refusing to launch. Rebuild the bundled worker with "
        "scripts/build-omega.sh (CARGO_NET_OFFLINE=true bash scripts/build-omega.sh)."
    )
    if "-speed-limit" in (missing or []):
        msg += (
            " A worker without -speed-limit would silently ignore the configured "
            "speed cap (unlimited), so it must not be used for this launch."
        )
    return msg


def capped_omega_fallback_error(settings=None, omega_available: bool = False) -> Optional[str]:
    """Actionable error when a capped Omega selection has no worker.

    Omega is the only engine with speed-limit support. When the user has
    Omega selected AND configured a cap (> 0) but the worker binary is
    missing, silently falling back to DepotDownloaderMod would run
    unlimited against the configured limit — so download selectors/callers
    must fail with this message instead. Returns ``None`` when the worker
    is available, when DDM was explicitly selected, or when no cap is
    configured (the historical silent fallback is preserved for cap 0).
    """
    if omega_available:
        return None
    if get_selected_download_engine(settings) != ENGINE_OMEGA:
        return None
    cap_bps = get_download_speed_limit_bps(settings)
    if cap_bps <= 0:
        return None
    return (
        f"omega_factor is selected and a download speed limit of "
        f"{format_speed_limit_mbps(cap_bps)} MB/s is configured, but the "
        "omega_factor worker binary was not found. Install or rebuild the "
        "worker (scripts/build-omega.sh), or explicitly choose "
        "DepotDownloaderMod in Settings. DepotDownloaderMod has no "
        "speed-limit support, so falling back to it would silently run "
        "unlimited; refusing to do so while a cap is configured."
    )


def resolve_active_omega_binary(settings=None, binary_finder=None) -> Optional[str]:
    """Return executable path to omega_factor iff omega is selected and present."""
    if get_selected_download_engine(settings) != ENGINE_OMEGA:
        return None
    finder = binary_finder or find_omega_binary
    return finder()


def select_depot_download_task(settings=None, binary_finder=None):
    """Return OmegaDownloadTask when omega is active and available, else DownloadDepotsTask.

    Missing-binary fallback to DDM is preserved ONLY when no speed cap is
    configured. With a cap > 0 the fallback would silently run unlimited,
    so this raises ``RuntimeError`` with an actionable remedy (install or
    rebuild the worker, or explicitly choose DDM) instead.
    """
    from core.tasks.download_depots_task import DownloadDepotsTask

    engine = get_selected_download_engine(settings)
    if engine == ENGINE_OMEGA:
        finder = binary_finder or find_omega_binary
        try:
            binary = finder()
        except Exception as err:
            logger.warning(
                f"[DownloadEngine] omega_factor binary lookup failed ({err}); "
                "treating the worker as unavailable"
            )
            binary = None
        if binary:
            from core.tasks.omega_download_task import OmegaDownloadTask

            logger.info("[DownloadEngine] Using omega_factor engine (default)")
            return OmegaDownloadTask()
        fallback_err = capped_omega_fallback_error(settings, omega_available=False)
        if fallback_err:
            logger.error(f"[DownloadEngine] {fallback_err}")
            raise RuntimeError(fallback_err)
        logger.warning(
            "[DownloadEngine] omega_factor is selected but binary was not found; "
            "falling back to DepotDownloaderMod (no speed limit configured)"
        )
    return DownloadDepotsTask()
