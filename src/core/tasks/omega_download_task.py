"""
OmegaDownloadTask
=================
ASSella integration for the omega_factor download engine (Rust successor
to DepotDownloaderMod). Drop-in replacement for DownloadDepotsTask behind
the `use_omega_factor` QSettings toggle:

- Input resolution (depot keys, manifest files/GIDs, sizes, skipped
  depots, stealth proxy setup) is reused verbatim from
  DownloadDepotsTask._prepare_downloads / _setup_stealth_proxy via the
  structured ``PreparedDownload`` records it captures. This keeps one
  source of truth for manifest/key recovery while the download execution
  itself moves to omega_factor; the Omega backend never reverse-parses
  DDM argv (DDM commands are rendered only at the DDM edge).
- Execution spawns the static `omega_factor --machine` worker and speaks
  NDJSON events on stdout / JSON control commands on stdin.
- Pause/resume/cancel go through the control channel (no psutil SIGSTOP).
- Speed reporting uses *wire* bytes only (receive-time counted by the
  engine, including failed/duplicate transfers); local SHA-1 verify work
  is reported as its own phase instead of inflating download speed.
"""

import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from utils.helpers import resource_path

from core.download_engine import (
    OmegaLaunchPolicy,
    find_omega_binary as _find_omega_binary,
    format_speed_label as _format_speed_label,
    format_wire_speed as _format_wire_speed,
    get_download_speed_limit_bps,
    omega_worker_help_text as _shared_worker_help_text,
    omega_worker_missing_capabilities as _shared_worker_missing_capabilities,
    redact_proxy_text as _redact_proxy_text,
    region_suffix as _region_suffix,
    select_depot_download_task as _select_depot_download_task,
    shutdown_process as _shutdown_process_shared,
    speed_cap_suffix as _cap_suffix,
)
from core.tasks.prepared_download import PreparedDownload

logger = logging.getLogger(__name__)


class OmegaJobConflictError(RuntimeError):
    """A fresh launch collided with a bound, unfinished Omega attempt.

    Carried (with the inspected ``IncompleteOmegaJob``) through the existing
    terminal ``error`` signal so TaskManager can finish this attempt as
    failed and offer the original attempt's recovery flow after cleanup.
    """

    def __init__(self, message, omega_job=None):
        super().__init__(message)
        self.omega_job = omega_job


def find_omega_binary() -> Optional[str]:
    """Locate the omega_factor worker binary (deps/ or PATH)."""
    return _find_omega_binary()


def select_depot_download_task(settings=None):
    """Return OmegaDownloadTask when active and available, else DownloadDepotsTask."""
    return _select_depot_download_task(settings, binary_finder=find_omega_binary)


# Cached `--help` text per worker binary identity (path + mtime + size) —
# the probe itself lives in core.download_engine (shared with the workshop
# and selective launches). The intent/resume protocol flags (-intent,
# -expected-job, -expected-intent, -remaining-only) only exist on workers
# built from the intent-capable source, and -speed-limit only on
# speed-capable workers; an older bundled binary would reject them as
# unknown flags (and, for the cap, would silently run unlimited). The task
# probes capabilities once per binary before launching and fails closed
# with a rebuild message instead of silently dropping the flags.
_WORKER_PROTOCOL_TOKENS = (
    "-intent",
    "-expected-job",
    "-expected-intent",
    "-remaining-only",
    "-speed-limit",
    # Per-attempt explicit-Direct consent: probed whenever present in
    # argv so a stale worker fails the capability gate instead of
    # silently dropping (or rejecting) the consent flag.
    "--allow-direct-resume",
)


def _worker_help_text(binary) -> str:
    return _shared_worker_help_text(binary)


def _worker_missing_capabilities(binary, argv) -> list:
    """Protocol tokens present in ``argv`` that this worker's help lacks."""
    return _shared_worker_missing_capabilities(
        binary, argv, required_tokens=_WORKER_PROTOCOL_TOKENS
    )


def _flag_value(cmd, name):
    # Membership test first: .index() raised (and DEBUG-logged) on every
    # absent flag, spamming ~6 lines per depot for optional flags.
    if name not in cmd:
        return None
    idx = cmd.index(name)
    return cmd[idx + 1] if idx + 1 < len(cmd) else None


def _require_prepared(prepared) -> PreparedDownload:
    """Structured prepared inputs for the Omega fresh path (no argv parsing).

    Production prep returns ``PreparedDownload`` records; anything else
    (e.g. legacy DDM argv lists) is rejected loudly instead of being
    reverse-parsed as a fallback.
    """
    if not isinstance(prepared, PreparedDownload):
        raise TypeError(
            "Omega fresh execution requires structured PreparedDownload "
            f"records from _prepare_downloads, got {type(prepared).__name__}; "
            "DDM argv reverse-parsing is not supported"
        )
    return prepared


def _fmt_speed(bps: float) -> str:
    return _format_wire_speed(bps)


def _format_heartbeat(
    ema_bps: float,
    phase_detail: str,
    speed_limit_bps: int = 0,
    cell_id: int = 0,
    region_not_applicable: bool = False,
) -> str:
    """Speed-label text for event silence (hashing/planning/token stalls).

    Pure helper so the heartbeat format is unit-testable without threads.
    The configured cap (when > 0, regardless of the observed speed) and
    the requested region ride along exactly as in the live speed label, so
    silence never drops them — the region is always present (explicit
    code / ``cell N`` / ``Auto`` / ``N/A`` for a non-Directory route).
    """
    phase = (phase_detail or "working").strip() or "working"
    phase = phase[0].upper() + phase[1:]
    if ema_bps and ema_bps > 1024:
        return _format_speed_label(
            _fmt_speed(ema_bps),
            phase_text=f"{phase}...",
            speed_limit_bps=speed_limit_bps,
            cell_id=cell_id,
            region_not_applicable=region_not_applicable,
        )
    return _format_speed_label(
        phase_text=f"{phase}...",
        speed_limit_bps=speed_limit_bps,
        cell_id=cell_id,
        region_not_applicable=region_not_applicable,
    )


def _fmt_eta(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s remaining"
    if s < 3600:
        return f"{s // 60}m {s % 60}s remaining"
    return f"{s // 3600}h {(s % 3600) // 60}m remaining"


_HEX64_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_TOKEN_PARAM_RE = re.compile(r"(__token__=)[^&\s\"']+")
_AUTH_HEADER_RE = re.compile(
    r"(?i)((?:proxy-)?authorization\s*:\s*(?:[a-z][a-z0-9_-]*\s+)?)([^\s,;\"'\r\n]+)"
)
_SECRET_KV_RE = re.compile(
    r"(?i)(\b(?:__token__|access_token|refresh_token|id_token|api_key|apikey|depot_key|depotkey|password|passwd|secret|token|auth_token|cookie|session_id|set-cookie|x-api-key)[\"']?\s*[=:]\s*)"
    r'''(?:"(?:\\.|[^"\\\r\n])*"?|'(?:\\.|[^'\\\r\n])*'?|[^\s&;"'\r\n]+)'''
)


def redact_diagnostic_text(text: Any) -> str:
    """Redact proxy URLs, 64-hex depot keys, auth headers, and secret tokens."""
    raw = _redact_proxy_text(str(text or ""))
    raw = _HEX64_RE.sub("<key-redacted>", raw)
    raw = _TOKEN_PARAM_RE.sub(r"\1<redacted>", raw)
    raw = _AUTH_HEADER_RE.sub(r"\1<redacted>", raw)
    raw = _SECRET_KV_RE.sub(r"\1<redacted>", raw)
    return raw


def _sanitize_summary_field(value: Any, default: str = "unavailable") -> str:
    """Single-line, credential-free field formatter for worker-supplied strings."""
    if value is None:
        return default
    cleaned = redact_diagnostic_text(value).replace("\r", " ").replace("\n", " ").strip()
    return cleaned or default


def format_omega_summary(stats: Dict[str, Any]) -> str:
    """Format one concise, credential-free ``[OmegaSummary]`` log line."""
    engine = _sanitize_summary_field(stats.get("engine"), "omega_factor")
    appid = _sanitize_summary_field(stats.get("appid"), "unknown")
    attempt = stats.get("attempt", 1)
    outcome = _sanitize_summary_field(stats.get("outcome"), "failed")

    dep_done = stats.get("depots_completed")
    dep_req = stats.get("depots_requested")
    depots_str = (
        f"{dep_done}/{dep_req}"
        if dep_done is not None and dep_req is not None
        else (f"{dep_done}/?" if dep_done is not None else "unavailable")
    )

    files_completed = stats.get("files_completed")
    files_skipped = stats.get("files_skipped")
    files_comp_str = str(files_completed) if files_completed is not None else "unavailable"
    files_skip_str = str(files_skipped) if files_skipped is not None else "unavailable"

    wire_bytes = stats.get("wire_bytes")
    stats_complete = bool(stats.get("stats_complete", False))
    reused_bytes = stats.get("reused_bytes")

    if wire_bytes is None:
        wire_str = "unavailable"
    else:
        wire_str = str(wire_bytes) if stats_complete else f"{wire_bytes} (partial)"

    chunks_fetched = stats.get("chunks_fetched")
    chunks_str = str(chunks_fetched) if chunks_fetched is not None else "unavailable"
    retries = stats.get("retries")
    retries_str = str(retries) if retries is not None else "unavailable"

    elapsed_s = stats.get("elapsed_s")
    elapsed_str = f"{float(elapsed_s):.3f}s" if elapsed_s is not None else "unavailable"

    bps = stats.get("speed_limit_bps")
    if bps is None:
        limit_str = "unavailable"
    elif int(bps) <= 0:
        limit_str = "unlimited"
    else:
        limit_str = f"{int(bps)}B/s"

    route = _sanitize_summary_field(stats.get("requested_route"), "unavailable")
    region = _sanitize_summary_field(stats.get("requested_region"), "unavailable")
    eff_route_raw = stats.get("effective_route")
    eff_route_known = bool(stats.get("effective_route_known")) or (eff_route_raw is not None)
    eff_region_raw = stats.get("effective_region")

    parts = [
        f"[OmegaSummary] engine={engine}",
        f"appid={appid}",
        f"attempt={attempt}",
        f"worker_outcome={outcome}",
        f"depots={depots_str}",
        f"files_completed={files_comp_str}",
        f"files_skipped={files_skip_str}",
        f"wire_bytes={wire_str}",
        f"chunks_fetched={chunks_str}",
        f"retries={retries_str}",
        f"elapsed={elapsed_str}",
        f"speed_limit={limit_str}",
        f"requested_route={route}",
        f"requested_region={region}",
    ]
    if eff_route_known:
        if eff_route_raw is None:
            parts.append("effective_route=none")
        else:
            parts.append(f"effective_route={_sanitize_summary_field(eff_route_raw, 'unavailable')}")
        if eff_region_raw is not None:
            parts.append(f"effective_region={_sanitize_summary_field(eff_region_raw, 'unavailable')}")
    if stats.get("lancache_detected") is not None:
        parts.append(f"lancache_detected={'true' if stats['lancache_detected'] else 'false'}")
    if stats.get("fallback_occurred") is not None:
        parts.append(f"fallback={'true' if stats['fallback_occurred'] else 'false'}")
    if stats.get("fallback_reason"):
        parts.append(f"fallback_reason={_sanitize_summary_field(stats['fallback_reason'], 'unknown')}")
    if stats.get("auth_needed") is not None:
        parts.append(f"auth_needed={'true' if stats['auth_needed'] else 'false'}")
    if stats.get("auth_recovery_count") is not None:
        try:
            parts.append(f"auth_recoveries={max(0, int(stats['auth_recovery_count']))}")
        except (TypeError, ValueError) as rec_err:
            logger.debug(f"[OmegaSummary] Ignoring invalid auth_recovery_count telemetry: {rec_err}")
    if reused_bytes is not None:
        parts.append(f"reused_bytes={reused_bytes}")
    verified_bytes = stats.get("verified_bytes")
    if verified_bytes is not None:
        parts.append(f"verified_bytes={int(verified_bytes)}")
    return " ".join(parts)


def emit_nonfatal_omega_warnings(stderr_lines: Any, target_logger: logging.Logger) -> None:
    """Surface bounded, redacted nonfatal worker warnings even on success."""
    seen = []
    for raw_line in list(stderr_lines or []):
        line = str(raw_line or "").replace("\r", " ").replace("\n", " ").strip()
        if not line:
            continue
        low = line.lower()
        if "pruning deferred" in low or low.startswith("warning:") or " warning:" in low:
            cleaned = redact_diagnostic_text(line)
            if cleaned not in seen:
                seen.append(cleaned)
            if len(seen) >= 5:
                break
    for w in seen:
        target_logger.warning(f"[OmegaWarning] {w}")


_MAX_STEALTH_ROTATIONS = 2


def _should_rotate_stealth(detail: str, stderr_tail: deque) -> bool:
    """True when worker failure looks like a proxy/network transport drop."""
    text = f"{detail}\n" + "\n".join(stderr_tail)
    low = text.lower()
    if any(
        fatal in low
        for fatal in (
            "wrong key",
            "decrypt",
            "invalid key",
            "no depot key",
            "fingerprint",
            "enospc",
            "insufficient disk space",
            "permission denied",
            "no space left",
        )
    ):
        return False
    return any(
        hint in low
        for hint in (
            "proxy",
            "socks",
            "tunnel",
            "timed out",
            "timeout",
            "connection reset",
            "connection refused",
            "broken pipe",
            "unexpected eof",
            "all servers",
            "hyper",
        )
    )


class OmegaDownloadTask(QObject):
    """Qt-signal-compatible replacement for DownloadDepotsTask."""

    progress = pyqtSignal(str)
    progress_percentage = pyqtSignal(int)
    speed_update = pyqtSignal(str)
    stats_update = pyqtSignal(dict)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)

    def __init__(self):
        super().__init__()
        self._is_running = True
        self.last_plan_preview = None
        self._terminal_signal_emitted = False
        self.process: Optional[subprocess.Popen] = None
        self._stdin_lock = threading.Lock()
        self._helper = None
        self.game_data = None
        self.dest_path = ""
        self.download_dir = ""
        self.total_download_size_for_this_job = 0
        self.actual_download_bytes_for_this_job = 0
        self.actual_uncompressed_bytes_for_this_job = 0
        # Heartbeat state (written by _read_events on the worker thread,
        # read by the heartbeat thread; plain scalars are atomic enough
        # under the GIL for this display-only purpose).
        self._is_paused = False
        self._paused_label_emitted = False
        self._last_event_at = 0.0
        self._phase_detail = ""
        self._wire_ema_bps = 0.0
        self._highest_pct_emitted = -1
        self._first_wire_at = 0.0
        self._last_wire_at = 0.0
        self._last_retries = 0
        # Launch-policy snapshot for this run (set at run start; reused
        # verbatim across proxy rotations — never re-read from settings).
        # ``_configured_speed_limit_bps`` is IMMUTABLE for the run and is
        # the only value ever passed on launches; ``_speed_limit_bps`` is
        # the EFFECTIVE cap (worker telemetry may move it for display).
        self._configured_speed_limit_bps = 0
        self._speed_limit_bps = 0
        self._launch_cell_id = 0
        self._launch_region_not_applicable = False
        self._launch_policy = OmegaLaunchPolicy()
        self._owned_pgid = None
        # Passive slider-range observation (bounded scalars only, never a
        # sample list): best sustained wire-EMA seen while uncapped and
        # actively receiving fresh bytes. Reset per run, and persisted
        # (background, on this worker thread) ONLY after a successful job.
        self._passive_obs_candidate_bps = 0.0
        self._passive_obs_samples = 0
        self._passive_obs_active_s = 0.0
        self._passive_obs_prev_wire = 0
        self._passive_obs_prev_t = 0.0
        self._passive_obs_window_wire0 = 0
        self._passive_obs_window_t0 = 0.0
        self._passive_obs_best_bps = 0.0
        self._passive_obs_best_samples = 0
        self._passive_obs_best_active_s = 0.0
        # True only after the user explicitly picks "direct" in a stealth
        # fallback prompt during this run. A startup Resume click, a missing
        # proxy URL, stealth being disabled, or a prompt timeout never set
        # this (timeout fails closed for Omega).
        self._stealth_direct_explicit = False
        self._resume_keys_path = None
        self._omega_worker_job_id = None
        self._current_worker_job_id = None
        self._worker_job_mismatch = False
        self._staged_intent_path = None
        self._intent_mismatch = False
        self._omega_conflict_job = None

    @property
    def is_running_flag(self) -> bool:
        return self._is_running

    def _emit_completed(self):
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.completed.emit()

    def _emit_error(self, payload):
        if self._terminal_signal_emitted:
            return
        self._terminal_signal_emitted = True
        self.error.emit(payload)

    def _emit_progress(self, text):
        # Worker-controlled text (messages, filenames, stderr tails) and
        # helper narration cross the status boundary redacted — a raw
        # proxy credential echoed by the worker can never reach the UI.
        self.progress.emit(_redact_proxy_text(text))

    def _emit_speed(self, text):
        self.speed_update.emit(_redact_proxy_text(text))

    def _set_launch_snapshot(
        self, speed_limit_bps, cell_id=0, region_not_applicable: bool = False
    ):
        """Freeze this run's CONFIGURED launch policy (cap + region).

        Called once at run start (fresh or startup resume) and by the argv
        builders with the explicit launch value; proxy rotations reuse
        ``_configured_speed_limit_bps`` verbatim. Also seeds the effective
        (display) values — later worker telemetry moves only those.
        """
        policy = OmegaLaunchPolicy(
            speed_limit_bps=speed_limit_bps,
            cell_id=cell_id,
            region_not_applicable=region_not_applicable,
        )
        self._launch_policy = policy
        self._configured_speed_limit_bps = policy.speed_limit_bps
        self._speed_limit_bps = policy.speed_limit_bps
        self._launch_cell_id = policy.cell_id
        self._launch_region_not_applicable = policy.region_not_applicable
        return policy

    def _set_effective_telemetry(
        self, speed_limit_bps=None, cell_id=None, region_not_applicable=None
    ):
        """Update display-only effective cap/region from worker telemetry."""
        if speed_limit_bps is not None:
            self._speed_limit_bps = max(0, int(speed_limit_bps))
        if cell_id is not None:
            self._launch_cell_id = max(0, int(cell_id))
        if region_not_applicable is not None:
            self._launch_region_not_applicable = bool(region_not_applicable)

    def _label_suffix(self) -> str:
        """Effective-cap + requested-region suffix for speed labels."""
        return _cap_suffix(getattr(self, "_speed_limit_bps", 0)) + _region_suffix(
            getattr(self, "_launch_cell_id", 0),
            region_not_applicable=getattr(
                self, "_launch_region_not_applicable", False
            ),
        )

    def _paused_label(self) -> str:
        return f"Paused | waiting to resume...{self._label_suffix()}"

    # -- passive speed-range observation (ordinary Omega route only) -------
    # No benchmark traffic and no legacy concurrency tuner: while a normal
    # uncapped Omega download is actively receiving fresh wire bytes, one
    # uninterrupted window is observed passively into bounded scalars.
    # The candidate is that SAME window's fresh-wire delta divided by its
    # elapsed active time — never a peak single EMA sample, so a brief
    # spike followed by seconds of slow transfer cannot be persisted as
    # the sustained rate. Once a window qualifies (>=3 samples over >=5s)
    # its average is copied into the separate BEST-qualified scalar,
    # which survives later pause/stall/verify interruptions of the
    # active window — but ANY positive-cap sample clears it (safest:
    # capped learning is never retained), and persistence additionally
    # requires the launch-configured cap to be 0. The best candidate is
    # persisted ONLY after a fully successful job (see run()), on this
    # worker thread, via the settings-owned
    # ``record_download_speed_observation_bps(settings, speed_bps)``
    # helper — which updates only the learned slider range and must never
    # touch the manual speed-limit preference or this run's configured cap.
    _PASSIVE_OBS_MIN_SAMPLES = 3
    _PASSIVE_OBS_MIN_ACTIVE_S = 5.0
    _PASSIVE_OBS_MAX_GAP_S = 2.0

    def _reset_passive_observation(self):
        self._passive_obs_candidate_bps = 0.0
        self._passive_obs_samples = 0
        self._passive_obs_active_s = 0.0
        self._passive_obs_prev_wire = 0
        self._passive_obs_prev_t = 0.0
        self._passive_obs_window_wire0 = 0
        self._passive_obs_window_t0 = 0.0
        self._passive_obs_best_bps = 0.0
        self._passive_obs_best_samples = 0
        self._passive_obs_best_active_s = 0.0

    def _invalidate_passive_window(self, wire, now, *, clear_best=False):
        """Reset the ACTIVE window (capped/paused/stalled/invalid sample).

        The best-qualified scalar is retained through pause/stall/verify
        interruptions; only a positive-cap sample passes ``clear_best``
        (capped learning must never survive into a persist).
        """
        self._passive_obs_candidate_bps = 0.0
        self._passive_obs_samples = 0
        self._passive_obs_active_s = 0.0
        self._passive_obs_prev_wire = wire
        self._passive_obs_prev_t = now
        self._passive_obs_window_wire0 = wire
        self._passive_obs_window_t0 = 0.0
        if clear_best:
            self._passive_obs_best_bps = 0.0
            self._passive_obs_best_samples = 0
            self._passive_obs_best_active_s = 0.0

    def _note_passive_observation(self, ema_bps, wire_total):
        """Observe one sample in the current uninterrupted window.

        Bounded scalars only (no sample list). A window continues only
        while every sample is eligible: EFFECTIVE cap exactly 0 (any
        positive cap telemetry excludes the sample and invalidates the
        window), not paused, fresh wire bytes arriving (reuse/verify/
        preparing progress never counts), and gaps between samples at
        most ``_PASSIVE_OBS_MAX_GAP_S`` — any interruption (capped,
        paused, stalled/no-fresh-bytes, long gap, malformed sample)
        resets the window, and the next eligible sample starts a new
        one. The candidate is derived per sample as
        ``(wire - window_start_wire) / (now - window_start_t)`` so it is
        the sustained average of this one window, not a peak EMA.
        Qualifying windows copy their average into the best-qualified
        scalar (see the section comment); interruptions reset only the
        active window, except a positive cap which also clears best.
        """
        now = time.time()
        try:
            wire = int(wire_total or 0)
            ema = float(ema_bps or 0.0)
        except (TypeError, ValueError, OverflowError) as err:
            # Best-effort display-side observer: a malformed numeric sample
            # must never fail the download, but it is reported (types
            # only — no payload echo) rather than silently swallowed.
            logger.debug(
                "[OmegaTask] Ignoring invalid passive speed sample "
                "(ema type=%s, wire type=%s): %s",
                type(ema_bps).__name__,
                type(wire_total).__name__,
                type(err).__name__,
            )
            self._invalidate_passive_window(0, now)
            return
        if not math.isfinite(ema):
            self._invalidate_passive_window(wire, now)
            return
        if int(getattr(self, "_speed_limit_bps", 0) or 0) > 0:
            # Capped (exact effective-cap flag): exclude, reset the
            # active window AND clear any best-qualified candidate —
            # capped learning is never allowed to persist.
            self._invalidate_passive_window(wire, now, clear_best=True)
            return
        if getattr(self, "_is_paused", False):
            # Paused: reset — pre-pause samples can never be averaged
            # across the pause interval into a later window.
            self._invalidate_passive_window(wire, now)
            return
        if ema <= 0 or wire <= 0 or wire <= int(getattr(self, "_passive_obs_prev_wire", 0) or 0):
            # No fresh wire progress (preparing/verifying/stall): reset.
            self._invalidate_passive_window(wire, now)
            return
        prev_t = float(getattr(self, "_passive_obs_prev_t", 0.0) or 0.0)
        gap = (now - prev_t) if prev_t > 0 else 0.0
        window_t0 = float(getattr(self, "_passive_obs_window_t0", 0.0) or 0.0)
        if (
            window_t0 <= 0
            or int(getattr(self, "_passive_obs_samples", 0) or 0) <= 0
            or (prev_t > 0 and gap > self._PASSIVE_OBS_MAX_GAP_S)
        ):
            # Start a NEW uninterrupted window at this sample (first
            # eligible sample, or after any interruption/long gap).
            self._passive_obs_window_wire0 = wire
            self._passive_obs_window_t0 = now
            self._passive_obs_samples = 1
            self._passive_obs_active_s = 0.0
            self._passive_obs_candidate_bps = 0.0
        else:
            elapsed = max(0.0, now - window_t0)
            self._passive_obs_active_s = elapsed
            self._passive_obs_samples = (
                int(getattr(self, "_passive_obs_samples", 0) or 0) + 1
            )
            if elapsed > 0:
                fresh = wire - int(
                    getattr(self, "_passive_obs_window_wire0", wire) or 0
                )
                self._passive_obs_candidate_bps = (
                    float(fresh) / elapsed if fresh > 0 else 0.0
                )
            # Promote a qualifying active window into the retained best
            # scalar (bounded: keep only the highest qualified average).
            if (
                self._passive_obs_candidate_bps > 0
                and int(getattr(self, "_passive_obs_samples", 0) or 0)
                >= self._PASSIVE_OBS_MIN_SAMPLES
                and elapsed >= self._PASSIVE_OBS_MIN_ACTIVE_S
                and self._passive_obs_candidate_bps
                > float(getattr(self, "_passive_obs_best_bps", 0.0) or 0.0)
            ):
                self._passive_obs_best_bps = self._passive_obs_candidate_bps
                self._passive_obs_best_samples = int(self._passive_obs_samples)
                self._passive_obs_best_active_s = elapsed
        self._passive_obs_prev_wire = wire
        self._passive_obs_prev_t = now

    def _passive_best_bps(self):
        """Best qualified sustained bps to persist, or 0.0.

        Requires the launch-configured cap to be exactly 0 (a capped
        launch never learns, even if effective telemetry later drops to
        0) and prefers the retained best-qualified window over the
        still-running active window.
        """
        if int(getattr(self, "_configured_speed_limit_bps", 0) or 0) > 0:
            return 0.0
        best = float(getattr(self, "_passive_obs_best_bps", 0.0) or 0.0)
        if (
            math.isfinite(best)
            and best > 0
            and int(getattr(self, "_passive_obs_best_samples", 0) or 0)
            >= self._PASSIVE_OBS_MIN_SAMPLES
            and float(getattr(self, "_passive_obs_best_active_s", 0.0) or 0.0)
            >= self._PASSIVE_OBS_MIN_ACTIVE_S
        ):
            return best
        try:
            cand = float(getattr(self, "_passive_obs_candidate_bps", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if (
            math.isfinite(cand)
            and cand > 0
            and int(getattr(self, "_passive_obs_samples", 0) or 0)
            >= self._PASSIVE_OBS_MIN_SAMPLES
            and float(getattr(self, "_passive_obs_active_s", 0.0) or 0.0)
            >= self._PASSIVE_OBS_MIN_ACTIVE_S
        ):
            return cand
        return 0.0

    def _passive_observation_valid(self) -> bool:
        """True when a bounded candidate meets the sustained bar."""
        return self._passive_best_bps() > 0

    def _persist_passive_speed_observation(self, settings) -> bool:
        """Persist a valid candidate via the settings-owned helper.

        Called only on the successful-completion path of ``run()`` (never
        on cancel/error/mismatch returns) and only from that worker
        thread. Best-effort: a missing/failing helper (older settings
        module, validation refusal) is logged at debug and never fails
        the completed job. This never changes the manual speed-limit
        preference or the configured cap snapshot.
        """
        cand_float = self._passive_best_bps()
        if cand_float <= 0:
            return False
        cand_bps = int(round(cand_float))
        if cand_bps <= 0:
            return False
        try:
            from utils.settings import record_download_speed_observation_bps
        except Exception as err:
            logger.debug(
                f"[OmegaTask] Passive speed observation helper unavailable ({err}); not persisting"
            )
            return False
        try:
            record_download_speed_observation_bps(settings, cand_bps)
        except Exception as err:
            logger.debug(
                f"[OmegaTask] Passive speed observation not persisted: {err}"
            )
            return False
        return True

    @staticmethod
    def _saved_spec_region(output_dir):
        """(cell_id, region_not_applicable) from the SAVED job spec.

        The current settings region must never relabel a resumed job: its
        content route is bound to the saved spec. Handles the Rust serde
        forms (``{"Directory": {"cell_id": N}}`` -> ``(N, False)``;
        ``{"Lancache": ...}`` / ``{"Explicit": [...]}`` -> ``(0, True)``
        so the label honestly reads ``N/A`` instead of pretending any
        selected cell was used) and flatter test forms. A missing or
        unrecognised spec/route yields ``(0, True)`` (unknown -> ``N/A``).
        """
        try:
            from core.omega_resume import load_job_spec_file

            spec = load_job_spec_file(str(output_dir or ""))
        except Exception as err:
            logger.debug(f"[OmegaTask] Saved-spec region read skipped for {output_dir}: {err}")
            return 0, True
        if not isinstance(spec, dict):
            return 0, True
        request = spec.get("request") if isinstance(spec.get("request"), dict) else {}
        servers = request.get("servers") if isinstance(request, dict) else None

        def _find_cell(value, depth=0):
            if depth > 4:
                return None
            if isinstance(value, dict):
                if isinstance(value.get("cell_id"), (int, float)) and not isinstance(
                    value.get("cell_id"), bool
                ):
                    return int(value["cell_id"])
                for sub in value.values():
                    found = _find_cell(sub, depth + 1)
                    if found is not None:
                        return found
            elif isinstance(value, (list, tuple)):
                for sub in value:
                    found = _find_cell(sub, depth + 1)
                    if found is not None:
                        return found
            return None

        if isinstance(servers, dict):
            if "Lancache" in servers or "Explicit" in servers:
                return 0, True
            kind = str(servers.get("kind") or servers.get("type") or "").strip().lower()
            if kind in ("lancache", "explicit"):
                return 0, True
            found = _find_cell(servers)
            if found is not None:
                return max(0, int(found)), False
            return 0, True
        if isinstance(servers, (list, tuple)):
            # A bare server list is an explicit-server route.
            return (0, True) if servers else (0, True)
        if isinstance(request, dict):
            found = _find_cell({"cell_id": request.get("cell_id", request.get("cellid"))})
            if found is not None:
                return max(0, int(found)), False
        return 0, True

    @staticmethod
    def _saved_spec_cell_id(output_dir) -> int:
        """Requested cell id from the SAVED job spec (resume label source).

        Kept for existing callers/tests; prefer ``_saved_spec_region``
        for the full (cell, not-applicable) route state.
        """
        cell_id, _not_applicable = OmegaDownloadTask._saved_spec_region(output_dir)
        return cell_id

    # -- control ------------------------------------------------------------
    def _send_cmd(self, obj: dict) -> bool:
        proc = self.process
        if proc is None or proc.stdin is None:
            return False
        try:
            with self._stdin_lock:
                proc.stdin.write((json.dumps(obj) + "\n").encode())
                proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def stop(self):
        logger.debug("[OmegaTask] stop signal received.")
        self._is_running = False
        self._send_cmd({"cmd": "cancel"})
        proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError as err:
                logger.debug(f"[OmegaTask] Closing worker stdin on stop failed: {err}")
            # Cooperative first: do NOT SIGTERM here. The worker thread's
            # _shutdown_process() escalates terminate -> wait -> kill once
            # stdout closes, and TaskManager arms a grace timer as backstop.
            # An immediate terminate() races the cancel command and loses
            # the journal/status flush (DDM needed the kill; omega doesn't).

    def toggle_pause(self, pause: bool):
        if self.process is None or self.process.poll() is not None:
            self._emit_progress(
                "[omega] Cannot pause/resume: no download process running."
            )
            return
        if self._send_cmd({"cmd": "pause" if pause else "resume"}):
            self._is_paused = bool(pause)
            if pause:
                # A paused interval ends any passive-observation window:
                # pre-pause samples must never average across the pause.
                self._invalidate_passive_window(
                    int(getattr(self, "actual_download_bytes_for_this_job", 0) or 0),
                    time.time(),
                )
                self._emit_speed(self._paused_label())
                # Heartbeat must not re-emit the identical paused label
                # every tick; it checks/sets this flag instead.
                self._paused_label_emitted = True
            else:
                self._paused_label_emitted = False
            self._emit_progress(
                "Download paused (omega)." if pause else "Download resumed (omega)."
            )
        else:
            self._emit_progress("[omega] Failed to send pause/resume command.")

    def _acquire_stealth_proxy(self, helper, settings, failover_from=None):
        """Acquire a stealth proxy with fail-closed retry/direct/cancel prompting.

        Returns `(ok, proxy_url)`. Emits terminal signal on cancel/stop.
        """
        self._stealth_direct_explicit = False
        while self._is_running:
            try:
                proxy_url = helper._setup_stealth_proxy(
                    settings, failover_from=failover_from
                )
                if not self._is_running:
                    # Stopped while the tunnel was being established: the
                    # answer must not launch work behind the stop signal.
                    self._emit_completed()
                    return False, None
                return True, proxy_url
            except Exception as e:
                logger.warning(f"[OmegaTask] Stealth proxy setup failed: {_redact_proxy_text(e)}")
                if not self._is_running:
                    self._emit_completed()
                    return False, None
                from utils.kuroko import prompt_stealth_fallback

                # Omega fails closed: an unanswered prompt (timeout) is NOT
                # consent to go direct. The legacy DDM task keeps its
                # timeout-proceeds-direct behavior by not passing on_timeout.
                user_action = prompt_stealth_fallback(_redact_proxy_text(str(e)), on_timeout="cancel")
                if not self._is_running:
                    # Stop pressed while the modal was up: honor it over the
                    # prompt answer (including an explicit Direct click).
                    self._stealth_direct_explicit = False
                    self._emit_completed()
                    return False, None
                if user_action == "retry":
                    self._emit_progress(
                        "Retrying stealth connection (reconnecting/rotating)..."
                    )
                    failover_from = (
                        getattr(
                            getattr(helper, "_kuroko_manager", None),
                            "endpoint_id",
                            None,
                        )
                        or "active"
                    )
                    helper._cleanup_stealth_proxy()
                    continue
                if user_action == "direct":
                    self._stealth_direct_explicit = True
                    self._emit_progress(
                        "[Warning] Stealth connection failed. Continuing with direct (non-stealth) connection per user request."
                    )
                    return True, None
                self._is_running = False
                self._emit_progress(
                    "Download cancelled due to stealth connection failure."
                )
                self._emit_error(
                    (
                        InterruptedError,
                        "Download cancelled due to stealth connection failure.",
                        None,
                    )
                )
                return False, None
        self._emit_completed()
        return False, None

    def _resolve_required_proxy_recovery(self, helper, settings):
        """Gate for resuming a job whose saved spec used a proxy.

        Returns ``(ok, proxy_url, explicit_direct)``. A replacement proxy
        keeps the job proxied; explicit Direct is recorded locally (never
        persisted into the install intent) for ``--allow-direct-resume``;
        cancel/timeout fails closed *before* any preparation or launch.
        A missing URL or stealth being disabled is not consent.
        """
        self._stealth_direct_explicit = False
        failover_from = None
        while self._is_running:
            url = None
            err_text = ""
            try:
                url = helper._setup_stealth_proxy(settings, failover_from=failover_from)
            except Exception as e:
                logger.warning(f"[OmegaTask] Replacement stealth proxy setup failed: {_redact_proxy_text(e)}")
                err_text = str(e)
            if url and self._is_running:
                return True, url, False
            if not self._is_running:
                self._emit_completed()
                return False, None, False
            from utils.kuroko import prompt_stealth_fallback

            msg = err_text or (
                "The interrupted download used a stealth proxy, but no "
                "replacement proxy is currently available (stealth may be "
                "disabled in settings)."
            )
            user_action = prompt_stealth_fallback(_redact_proxy_text(msg), on_timeout="cancel")
            if not self._is_running:
                # Stop pressed while the modal was up: wins over any answer.
                self._stealth_direct_explicit = False
                self._emit_completed()
                return False, None, False
            if user_action == "direct":
                self._stealth_direct_explicit = True
                self._emit_progress(
                    "[Warning] Resuming the previously proxied job directly, "
                    "per your explicit choice."
                )
                return True, None, True
            if user_action == "retry":
                self._emit_progress("Retrying stealth connection (reconnecting/rotating)...")
                failover_from = (
                    getattr(
                        getattr(helper, "_kuroko_manager", None),
                        "endpoint_id",
                        None,
                    )
                    or "active"
                )
                helper._cleanup_stealth_proxy()
                continue
            # Cancel, closed dialog, or unanswered prompt (timeout): the
            # saved job's proxy requirement stands; do not fall through.
            self._is_running = False
            cancel_msg = (
                "Omega resume cancelled: the interrupted job required a proxy "
                "and no explicit direct-download consent was given."
            )
            self._emit_progress(f"ERROR: {cancel_msg}")
            self._emit_error((InterruptedError, cancel_msg, None))
            return False, None, False
        self._emit_completed()
        return False, None, False

    def _run_worker(self, argv, stderr_tail: deque) -> bool:
        """Spawn one omega_factor worker invocation and consume its NDJSON events."""
        self._emit_progress(f"[omega] Starting worker: {' '.join(map(str, argv[:2]))} …")
        attempt_start_mono = time.monotonic()
        self._last_worker_stats = None
        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        # Owned POSIX session/group for bounded group reaping (a worker
        # descendant can never outlive shutdown holding our pipes).
        _session_kw = {"start_new_session": True} if os.name == "posix" else {}
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creation_flags,
            **_session_kw,
        )
        self._owned_pgid = self.process.pid if os.name == "posix" else None
        stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(stderr_tail,), daemon=True
        )
        stderr_thread.start()
        # Heartbeat on its own thread: _read_events blocks on stdout in this
        # (non-Qt) worker thread, so a QTimer created here would never fire.
        # The heartbeat thread only *reads* shared scalars and emits the
        # speed_update signal (queued to the GUI thread by Qt).
        self._last_event_at = time.time()
        self._phase_detail = ""
        self._wire_ema_bps = 0.0
        hb_stop = threading.Event()
        hb_thread = threading.Thread(
            target=self._heartbeat_loop, args=(hb_stop,), daemon=True
        )
        hb_thread.start()
        worker_ok = False
        try:
            worker_ok = bool(self._read_events())
            return worker_ok
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)
            self._shutdown_process()
            stderr_thread.join(timeout=1.0)
            emit_nonfatal_omega_warnings(stderr_tail, logger)
            elapsed_s = max(0.0, time.monotonic() - attempt_start_mono)
            stats = dict(self._last_worker_stats or {})
            stats.setdefault("engine", "omega_factor")
            stats.setdefault("appid", str((getattr(self, "game_data", None) or {}).get("appid") or "unknown"))
            stats.setdefault("attempt", getattr(self, "_worker_attempt_count", 1))
            if not self._is_running:
                stats["outcome"] = "cancelled"
            elif worker_ok:
                stats["outcome"] = "success"
            else:
                stats["outcome"] = "failed"
            stats["elapsed_s"] = elapsed_s
            stats.setdefault("speed_limit_bps", getattr(self, "_speed_limit_bps", 0))
            if not stats.get("requested_route"):
                stats["requested_route"] = (
                    "unavailable"
                    if getattr(self, "_launch_region_not_applicable", False)
                    else "directory"
                )
            if not stats.get("requested_region"):
                if getattr(self, "_launch_region_not_applicable", False):
                    stats["requested_region"] = "N/A"
                else:
                    c_id = int(getattr(self, "_launch_cell_id", 0) or 0)
                    stats["requested_region"] = "auto" if c_id <= 0 else f"cell_{c_id}"
            self._last_worker_stats = stats
            logger.info(format_omega_summary(stats))

    def _heartbeat_loop(self, stop: threading.Event):
        """Repaint the speed label during event silence (>=2s).

        Between NDJSON events the worker can be hashing/planning a large
        file or waiting on a token/connection; without this the last speed
        text freezes indefinitely. Wire deltas maintain a decayed EMA so a
        stalled transfer visibly decays instead of displaying a stale rate.
        """
        prev_wire = self.actual_download_bytes_for_this_job
        prev_t = time.time()
        while not stop.wait(0.5):
            if not self._is_running or self._terminal_signal_emitted:
                break
            now = time.time()
            wire = self.actual_download_bytes_for_this_job
            ema = self._wire_ema_bps
            if self._is_paused:
                if self._paused_label_emitted:
                    prev_wire = wire
                    prev_t = now
                    continue
                text = self._paused_label()
            else:
                self._paused_label_emitted = False
                if wire > prev_wire and now > prev_t:
                    inst = (wire - prev_wire) / max(now - prev_t, 0.001)
                    ema = inst if ema == 0 else ema * 0.65 + inst * 0.35
                elif wire == prev_wire and ema > 0:
                    ema *= 0.5
                self._wire_ema_bps = ema
                if now - self._last_event_at < 2.0:
                    prev_wire = wire
                    prev_t = now
                    continue
                text = _format_heartbeat(
                    ema,
                    self._phase_detail,
                    speed_limit_bps=getattr(self, "_speed_limit_bps", 0),
                    cell_id=getattr(self, "_launch_cell_id", 0),
                    region_not_applicable=getattr(
                        self, "_launch_region_not_applicable", False
                    ),
                )
            prev_wire = wire
            prev_t = now
            if now - self._last_event_at >= 2.0 or self._is_paused:
                try:
                    self._emit_speed(text)
                    if self._is_paused:
                        self._paused_label_emitted = True
                except (RuntimeError, TypeError) as err:
                    logger.debug(f"[OmegaTask] Heartbeat update stopped: {err}")
                    break

    # -- main entry ---------------------------------------------------------
    def run(self, game_data, selected_depots, dest_path):
        from core.tasks.download_depots_task import DownloadDepotsTask

        self.game_data = game_data
        self.dest_path = dest_path
        self._terminal_signal_emitted = False
        self._is_paused = False
        self._paused_label_emitted = False
        self._highest_pct_emitted = -1
        self._first_wire_at = 0.0
        self._last_wire_at = 0.0
        self._last_retries = 0
        # Launch-policy snapshot for this run (set at run start; reused
        # verbatim across proxy rotations — never re-read from settings).
        # ``_configured_speed_limit_bps`` is IMMUTABLE for the run and is
        # the only value ever passed on launches; ``_speed_limit_bps`` is
        # the EFFECTIVE cap (worker telemetry may move it for display).
        self._configured_speed_limit_bps = 0
        self._speed_limit_bps = 0
        self._launch_cell_id = 0
        self._launch_region_not_applicable = False
        self._launch_policy = OmegaLaunchPolicy()
        self._owned_pgid = None
        self._reset_passive_observation()
        self._stealth_direct_explicit = False
        self._resume_keys_path = None
        self._omega_worker_job_id = None
        self._current_worker_job_id = None
        self._worker_job_mismatch = False
        self._staged_intent_path = None
        self._intent_mismatch = False
        self._omega_conflict_job = None
        helper = DownloadDepotsTask()
        self._helper = helper
        # Surface helper progress (manifest/key preparation narration).
        try:
            helper.progress.connect(self._emit_progress)
        except (TypeError, RuntimeError) as err:
            logger.debug(f"[OmegaTask] Helper progress signal connect skipped: {err}")

        # Dispatch binding revalidation: the queued payload must still
        # describe the spec/intent/marker on disk (fail closed before any
        # prompt, prep, binary check, or launch).
        if game_data.get("from_omega_resume"):
            binding_err = self._validate_resume_binding(game_data)
            if binding_err:
                msg = f"Omega resume aborted: {binding_err}."
                logger.error(f"[OmegaTask] {msg}")
                self._emit_progress(f"ERROR: {msg}")
                self._emit_error((RuntimeError, msg, None))
                return

        if game_data.get("_resume_filelist_missing"):
            msg = "Omega resume aborted: saved selective filelist is missing or invalid; refusing to download unfiltered."
            logger.error(f"[OmegaTask] {msg}")
            self._emit_progress(f"ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return

        # Finalization-only retry: the worker already completed every depot
        # and a durable pending-finalization marker survived a crash. No
        # transfer, no proxy decision and not even the binary are needed —
        # hand straight to TaskManager's local finalization writes.
        if game_data.get("from_omega_resume") and game_data.get("_omega_finalization_only"):
            resume_dir = str(game_data.get("_omega_resume_output_dir") or "")
            self.download_dir = resume_dir
            if resume_dir:
                game_data["_omega_output_dir"] = resume_dir
                # Embedded-spec-only identity: game_data already mirrors
                # the spec-bound intent via build_resume_game_data (or
                # carries none for legacy snapshot jobs). Never promote
                # a loose install-intent file or marker-embedded intent
                # here -- discovery deliberately does not offer those,
                # and the finalizer binds only to the embedded intent.
                # Legacy pending markers still contribute their desired/
                # manifest snapshot via build_resume_game_data fields.
                bound_worker = game_data.get("_omega_resume_job_id")
                if bound_worker:
                    game_data.setdefault("_omega_worker_job_id", bound_worker)
            self._emit_progress("Content already complete; finalizing installation locally.")
            self._emit_completed()
            return

        binary = find_omega_binary()
        if not binary:
            msg = (
                "omega_factor binary not found (expected deps/omega_factor "
                "or on PATH; build with scripts/build-omega.sh). "
                "Disable 'Use omega_factor engine' or install the binary."
            )
            logger.error(f"[OmegaTask] {msg}")
            self._emit_progress(f"ERROR: {msg}")
            self._emit_error((RuntimeError, msg, None))
            return

        stderr_tail: deque = deque(maxlen=50)
        try:
            from utils.settings import get_settings

            settings = get_settings()

            # Transport decision first. For a resume of a previously proxied
            # job this gate runs before *any* preparation/network fallback:
            # replacement proxy, explicit Direct, or fail closed. A missing
            # URL / disabled stealth / startup Resume click is never consent.
            is_omega_resume = bool(
                game_data.get("from_omega_resume")
                and game_data.get("_omega_resume_output_dir")
            )
            resume_proxy_required = bool(
                is_omega_resume and game_data.get("_omega_resume_proxy_required")
            )
            # Launch-policy snapshot at task-run start (next-job semantics):
            # the configured speed cap is frozen HERE for fresh launches and
            # for this explicitly user-invoked startup resume, passed
            # explicitly (including 0) to the worker, and reused verbatim
            # for every in-process proxy rotation below. The requested
            # region for a resume comes from the SAVED spec, never from the
            # current setting; for a fresh job _build_argv() fills it from
            # the -cellid the request actually carries.
            _snapshot_bps = get_download_speed_limit_bps(settings)
            _resume_dir_for_label = (
                str(game_data.get("_omega_resume_output_dir") or "") if is_omega_resume else ""
            )
            if is_omega_resume:
                _snapshot_cell, _snapshot_region_na = self._saved_spec_region(
                    _resume_dir_for_label
                )
            else:
                _snapshot_cell, _snapshot_region_na = 0, False
            self._set_launch_snapshot(
                _snapshot_bps, _snapshot_cell, region_not_applicable=_snapshot_region_na
            )
            explicit_direct = False
            # Initial-job required-route snapshot (fresh jobs only; the
            # resume branch above keys off the saved spec). This bool -
            # OR a proxy actually acquired for this attempt - is what
            # gets staged into the install intent below, so an explicit
            # Direct consent stays per-attempt and a later resume of an
            # interrupted job must route or re-consent.
            job_required = bool(game_data.get("_require_proxy"))
            if resume_proxy_required:
                ok, proxy_url, explicit_direct = self._resolve_required_proxy_recovery(
                    helper, settings
                )
                if not ok:
                    return
            elif job_required:
                # Fresh job prepared under a required route (boolean
                # snapshot only; stamped by TaskManager dispatch): the
                # SAME recovery gate as a proxied resume - acquire a
                # route, accept only an explicit Direct choice at the
                # existing prompt, or fail closed - all BEFORE any
                # preparation or worker launch. Live settings are never
                # treated as consent: stealth now disabled still reaches
                # the prompt (setup itself makes no network call when
                # disabled), and a replacement URL keeps the job proxied.
                ok, proxy_url, explicit_direct = self._resolve_required_proxy_recovery(
                    helper, settings
                )
                if not ok:
                    return
            else:
                ok, proxy_url = self._acquire_stealth_proxy(helper, settings)
                explicit_direct = bool(self._stealth_direct_explicit)
                if not ok:
                    return
            game_data["_omega_proxy_gate_pending"] = False

            skipped_depots: list = []
            intent = None
            resume_dir = str(game_data.get("_omega_resume_output_dir") or "") if is_omega_resume else ""
            spec_depots = game_data.get("_omega_resume_spec_depots") or []
            resume_keys = game_data.get("_resume_keys") or {}
            spec_entries = [e for e in spec_depots if isinstance(e, dict) and e.get("depot_id") is not None]
            # ONE PATH for saved attempts: exact local inputs (keys +
            # manifests resolvable read-only from durable caches, passed
            # to Rust as --resume-manifest overrides) -> bound Rust resume
            # with expected job/intent. There is NO prep fresh-download
            # fallback for a saved attempt, under any consent.
            manifest_overrides: dict = {}
            missing_manifest_depots: list = []
            missing_key_depots: list = []
            if is_omega_resume and spec_entries:
                manifest_overrides, missing_manifest_depots = (
                    self._resolve_saved_manifest_overrides(spec_entries)
                )
                missing_key_depots = [
                    str(e["depot_id"]) for e in spec_entries
                    if str(e["depot_id"]) not in resume_keys
                ]
            rust_resume_ready = bool(
                is_omega_resume
                and spec_entries
                and not missing_manifest_depots
                and not missing_key_depots
            )
            if rust_resume_ready:
                # Rust loads the original saved spec (all depots/GIDs/
                # filelist/verify + sticky proxy) and its guard enforces
                # the transport decision above. Expected IDs bind this
                # dispatch to the exact predecessor attempt.
                self.download_dir = resume_dir
                try:
                    from core.omega_resume import register_recovery_dir

                    register_recovery_dir(resume_dir)
                except Exception as reg_err:
                    logger.debug(f"[OmegaTask] Recovery-dir registration skipped: {reg_err}")
                self._snapshot_manifests_durable(
                    spec_entries=spec_entries, overrides=manifest_overrides
                )
                intent = self._retain_existing_intent(game_data)
                keys_path = self._write_resume_keys_file(resume_keys)
                argv = self._build_resume_argv(
                    binary,
                    keys_path,
                    proxy_url,
                    allow_direct_resume=bool(explicit_direct and resume_proxy_required),
                    resume_dir=resume_dir,
                    expected_job_id=game_data.get("_omega_resume_job_id"),
                    expected_intent_id=(
                        (intent or {}).get("intent_id") or game_data.get("_omega_intent_id")
                    ),
                    recover_incomplete=True,
                    manifest_overrides=manifest_overrides,
                    speed_limit_bps=self._configured_speed_limit_bps,
                )
                self.total_download_size_for_this_job = 0
                self.actual_download_bytes_for_this_job = 0
                self.actual_uncompressed_bytes_for_this_job = 0
            elif is_omega_resume:
                # Safely refuse: a saved attempt with missing exact inputs
                # is never converted into a fresh download (that would
                # lose GID/fingerprint/filter/sticky-privacy binding).
                if not spec_entries:
                    err_msg = (
                        "Omega resume cancelled: saved job inputs are missing locally "
                        "(saved spec depots unavailable). Refusing to create a fresh "
                        "download for a saved attempt. Restore the exact saved job "
                        "locally or start a new download."
                    )
                else:
                    err_msg = (
                        "Omega resume cancelled: saved job inputs are missing locally "
                        f"(keys: {', '.join(missing_key_depots) or 'complete'}; "
                        f"manifests: {', '.join(missing_manifest_depots) or 'complete'}). "
                        "Refusing to create a fresh download for a saved attempt; "
                        "restore the exact keys/manifests locally or start a new download."
                    )
                logger.error(f"[OmegaTask] {err_msg}")
                self._emit_progress(f"ERROR: {err_msg}")
                self._emit_error((InterruptedError, err_msg, None))
                return
            else:
                # Fresh job: shared input resolution via prep. The
                # structured records drive every consumer below
                # (execution argv, durable snapshots, intent, keys);
                # DDM argv is never rendered or reverse-parsed here.
                prepared = _require_prepared(
                    helper._prepare_downloads(
                        game_data,
                        list(selected_depots),
                        dest_path,
                        proxy_url=proxy_url,
                        require_dotnet=False,
                        for_omega=True,
                        # Request-scoped transport for prep's own network
                        # fallbacks: required exactly when this run acquired a
                        # proxy (explicit-direct/disabled stays unrequired).
                        require_proxy=bool(proxy_url),
                    )
                )
                skipped_depots = list(prepared.skipped_depots)
                depot_sizes = prepared.depot_sizes
                self.download_dir = (
                    helper.download_dir or getattr(prepared, "download_dir", "") or ""
                )

                if not prepared.depots:
                    if skipped_depots:
                        err_msg = (
                            f"Download aborted: Unable to obtain valid manifests for depot(s): {', '.join(skipped_depots)}. "
                            "Please verify the depot ID or manifest ID, or choose another build."
                        )
                        logger.error(f"[OmegaTask] {err_msg}")
                        self._emit_progress(f"ERROR: {err_msg}")
                        self._emit_error((RuntimeError, err_msg, None))
                    else:
                        self._emit_progress("No valid download commands to execute. Task finished.")
                        self._emit_completed()
                    return

                if skipped_depots:
                    err_msg = (
                        f"Download incomplete: {len(skipped_depots)} depot(s) were skipped due to "
                        f"missing or invalid manifests: {', '.join(skipped_depots)}"
                    )
                    logger.error(f"[OmegaTask] {err_msg}")
                    self._emit_progress(f"ERROR: {err_msg}")
                    self._emit_error((RuntimeError, err_msg, None))
                    return

                # Read-only plan preview (best-effort): helper progress is
                # already forwarded to this task's channel (:1161-1165);
                # liveness polls THIS task's flag via the override, since
                # the helper instance's own _is_running never tracks stop().
                self.last_plan_preview = helper._emit_plan_preview(
                    prepared,
                    app_id=game_data.get("appid"),
                    is_running=lambda: self._is_running,
                )
                if not self._is_running:
                    self._emit_completed()
                    return

                # Fresh-launch collision guard: a cancelled/interrupted
                # bound attempt in this resolved dir must be resumed or
                # explicitly discarded, never silently superseded by a
                # newly staged intent (Rust rejects that mismatch under
                # the lease; refuse here, before staging/launch, with a
                # typed conflict TaskManager routes to recovery).
                conflict_job, conflict_unsafe_msg = (
                    self._detect_fresh_bound_incomplete_job(game_data)
                )
                if conflict_job is not None:
                    self._omega_conflict_job = conflict_job
                    game_data["_omega_conflict_job"] = conflict_job
                    game_data["_omega_output_dir"] = self.download_dir
                    conflict_msg = (
                        "Omega download refused: an unfinished attempt for "
                        f"AppID {conflict_job.app_id} (job {conflict_job.job_id}) "
                        f"already exists at {self.download_dir} and is bound to a "
                        "different install intent. Resume the original attempt "
                        "or choose Start Over to discard its markers (no game "
                        "files are deleted, and you must retry the download "
                        "yourself afterwards); this fresh attempt was not started."
                    )
                    logger.error(f"[OmegaTask] {conflict_msg}")
                    self._emit_progress(f"ERROR: {conflict_msg}")
                    self._emit_error(
                        (
                            OmegaJobConflictError,
                            OmegaJobConflictError(conflict_msg, conflict_job),
                            None,
                        )
                    )
                    return
                if conflict_unsafe_msg:
                    logger.error(f"[OmegaTask] {conflict_unsafe_msg}")
                    self._emit_progress(f"ERROR: {conflict_unsafe_msg}")
                    self._emit_error((RuntimeError, conflict_unsafe_msg, None))
                    return

                # Disk-space pre-check (same policy as DownloadDepotsTask.run)
                # applies to fresh/non-verify downloads; verification jobs
                # inspect existing files on disk first and check per-file
                # staging space only if damaged/missing files need repair.
                total_size = sum(depot_sizes)
                self.total_download_size_for_this_job = total_size
                self.actual_download_bytes_for_this_job = 0
                self.actual_uncompressed_bytes_for_this_job = 0
                is_verify = bool(prepared.depots) and any(d.validate for d in prepared.depots)
                if total_size > 0 and not is_verify:
                    try:
                        needed = int(total_size * 1.2)
                        free = shutil.disk_usage(self.download_dir).free
                        if free < needed:
                            err_msg = (
                                f"Not enough disk space: need ~{needed / 1e9:.1f} GB, "
                                f"only {free / 1e9:.1f} GB free at {self.download_dir}. "
                                "Free space or choose another download location."
                            )
                            logger.error(f"[OmegaTask] {err_msg}")
                            self._emit_progress(f"ERROR: {err_msg}")
                            self._emit_error((RuntimeError, err_msg, None))
                            return
                    except Exception as disk_err:
                        logger.debug(f"[OmegaTask] Disk-space pre-check skipped: {disk_err}")

                keys_path = self._extract_keys_path(prepared)
                if not self._is_running:
                    self._emit_completed()
                    return
                # Publish VALIDATED manifests to the ONE durable cache
                # BEFORE prep cleanup deletes the per-attempt workspace.
                self._snapshot_manifests_durable(prepared=prepared)
                # Stage the full installation intent outside the install
                # BEFORE the first worker launch; Rust validates + persists
                # + binds it under its lease before mutating content.
                intent, staged_intent_path = self._stage_intent_before_launch(
                    game_data, selected_depots, prepared, proxy_url,
                    is_resume=False,
                    # Initial required snapshot stays sticky in the staged
                    # intent even when this attempt runs direct on the
                    # user's explicit consent below.
                    proxy_required_sticky=job_required,
                )
                argv = self._build_argv(
                    binary, game_data, prepared, proxy_url, settings,
                    intent_path=staged_intent_path,
                    # Per-attempt consent ONLY: real explicit Direct from
                    # the required-route gate for this fresh attempt. The
                    # capability gate below probes this token, so a stale
                    # worker fails closed instead of dropping it. Legacy
                    # unflagged direct launches keep their exact argv.
                    allow_direct_resume=bool(job_required and explicit_direct),
                    speed_limit_bps=self._configured_speed_limit_bps,
                )
            # Capability gate: never hand protocol flags to a worker that
            # predates them (it would reject the launch as unknown flags
            # after prep already ran). Fail closed before spawning.
            missing_caps = _worker_missing_capabilities(binary, argv)
            if missing_caps:
                _cap_parts = []
                _protocol_missing = [t for t in missing_caps if t != "-speed-limit"]
                if _protocol_missing:
                    _cap_parts.append(
                        f"omega_factor worker at {binary} predates the install-intent/resume "
                        f"protocol (missing {', '.join(_protocol_missing)} in --help); refusing to "
                        "launch with flags it would reject."
                    )
                if "-speed-limit" in missing_caps:
                    _cap_parts.append(
                        f"omega_factor worker at {binary} lacks -speed-limit in --help; refusing "
                        "to launch because that worker would silently ignore the configured "
                        "speed cap and run unlimited."
                    )
                err_msg = (
                    " ".join(_cap_parts)
                    + " Rebuild the bundled worker with scripts/build-omega.sh "
                    "(CARGO_NET_OFFLINE=true bash scripts/build-omega.sh)."
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self._emit_progress(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            rotations = 0
            self._worker_attempt_count = 0
            cumulative_wire_bytes = 0
            cumulative_chunks = 0
            cumulative_retries = 0
            chunks_known = True
            retries_known = True
            while True:
                stderr_tail.clear()
                self._worker_attempt_count += 1
                finished_ok = self._run_worker(argv, stderr_tail)
                w_stats = getattr(self, "_last_worker_stats", None) or {}
                if w_stats.get("wire_bytes") is not None:
                    attempt_wire = int(w_stats["wire_bytes"])
                else:
                    attempt_wire = int(self.actual_download_bytes_for_this_job or 0)
                cumulative_wire_bytes += attempt_wire
                if w_stats.get("chunks_fetched") is not None:
                    cumulative_chunks += int(w_stats["chunks_fetched"])
                else:
                    chunks_known = False
                if w_stats.get("retries") is not None:
                    cumulative_retries += int(w_stats["retries"])
                else:
                    retries_known = False
                self.actual_download_bytes_for_this_job = cumulative_wire_bytes
                if finished_ok:
                    break
                if not self._is_running:
                    if self._worker_attempt_count > 1:
                        logger.info(
                            f"[OmegaSummary] job_totals appid={game_data.get('appid', 'unknown')} "
                            f"attempts={self._worker_attempt_count} worker_outcome=cancelled "
                            f"cumulative_wire_bytes={cumulative_wire_bytes} "
                            f"cumulative_chunks={cumulative_chunks if chunks_known else 'unavailable'} "
                            f"cumulative_retries={cumulative_retries if retries_known else 'unavailable'} "
                            f"finalization=not_run"
                        )
                    self._emit_completed()
                    return

                detail = getattr(self, "_last_error_detail", "")
                can_rotate = (
                    proxy_url is not None
                    and rotations < _MAX_STEALTH_ROTATIONS
                    and _should_rotate_stealth(detail, stderr_tail)
                )
                if can_rotate:
                    rotations += 1
                    prev_ep = (
                        getattr(
                            getattr(helper, "_kuroko_manager", None),
                            "endpoint_id",
                            None,
                        )
                        or "active"
                    )
                    self._emit_progress(
                        f"[omega] Stealth transport failure ({rotations}/{_MAX_STEALTH_ROTATIONS}); "
                        "rotating endpoint and resuming…"
                    )
                    self._shutdown_process()
                    helper._cleanup_stealth_proxy()
                    ok, proxy_url = self._acquire_stealth_proxy(
                        helper, settings, failover_from=prev_ep
                    )
                    if not ok:
                        return
                    self.actual_download_bytes_for_this_job = 0
                    argv = self._build_resume_argv(
                        binary,
                        keys_path,
                        proxy_url,
                        allow_direct_resume=bool(self._stealth_direct_explicit),
                        resume_dir=self.download_dir,
                        expected_job_id=getattr(self, "_omega_worker_job_id", None),
                        expected_intent_id=(
                            (game_data.get("_omega_install_intent") or {}).get("intent_id")
                            or game_data.get("_omega_intent_id")
                        ),
                        recover_incomplete=True,
                        # SAME run-start snapshot — never re-read settings
                        # mid-job (a settings edit applies to the next job).
                        speed_limit_bps=self._configured_speed_limit_bps,
                    )
                    # Rotation introduces resume-only tokens the initial
                    # (fresh) gate never checked; gate them before spawning.
                    _rot_missing = _worker_missing_capabilities(binary, argv)
                    if _rot_missing:
                        err_msg = (
                            f"omega_factor worker at {binary} lacks required launch "
                            f"flag(s) {', '.join(_rot_missing)} in --help; refusing to "
                            "rotate/resume with flags it would reject or silently "
                            "ignore. Rebuild the bundled worker with "
                            "scripts/build-omega.sh (CARGO_NET_OFFLINE=true bash "
                            "scripts/build-omega.sh)."
                        )
                        logger.error(f"[OmegaTask] {err_msg}")
                        self._emit_progress(f"ERROR: {err_msg}")
                        self._emit_error((RuntimeError, err_msg, None))
                        return
                    continue

                parts = []
                if detail:
                    parts.append(detail)
                tail = "\n".join(list(stderr_tail)[-5:]).strip()
                if tail:
                    parts.append(f"Worker output:\n{tail}")
                full_detail = redact_diagnostic_text(
                    "\n".join(parts)
                    or "omega_factor exited without completing the job"
                )
                self._emit_progress(f"ERROR: {full_detail}")
                self._emit_error((RuntimeError, full_detail, None))
                return

            if getattr(self, "_worker_job_mismatch", False):
                err_msg = (
                    "omega_factor reported completion for a different worker job than the "
                    f"current execution ({getattr(self, '_last_error_detail', '')}); refusing to finalize"
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self._emit_progress(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            if getattr(self, "_intent_mismatch", False):
                err_msg = (
                    "omega_factor bound a different install intent than this job staged "
                    f"({getattr(self, '_last_error_detail', '')}); refusing to finalize"
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self._emit_progress(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            if skipped_depots:
                # Never finalise a partial install (DDM parity): TaskManager
                # writes the ACF / marks up_to_date only on completed(), so
                # a depot that failed manifest prep must fail the job here
                # even though the valid depots downloaded fine.
                err_msg = (
                    f"Download incomplete: {len(skipped_depots)} depot(s) were skipped due to "
                    f"missing or invalid manifests: {', '.join(skipped_depots)}"
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self._emit_progress(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            if getattr(self, "_worker_attempt_count", 1) > 1:
                safe_appid = _sanitize_summary_field(game_data.get("appid"), "unknown")
                logger.info(
                    f"[OmegaSummary] job_totals appid={safe_appid} "
                    f"attempts={self._worker_attempt_count} worker_outcome=success "
                    f"cumulative_wire_bytes={cumulative_wire_bytes} "
                    f"cumulative_chunks={cumulative_chunks if chunks_known else 'unavailable'} "
                    f"cumulative_retries={cumulative_retries if retries_known else 'unavailable'} "
                    f"finalization=pending"
                )

            # Passive speed-range observation: persist only now that the
            # job is a verified success (all mismatch/skipped returns
            # above have passed; cancel/error never reach here). Runs on
            # this worker thread (background); best-effort and scalar —
            # the settings-owned helper updates only the learned range,
            # never the manual cap or this run's snapshot.
            self._persist_passive_speed_observation(settings)

            # Durable pending-finalization marker: written after the worker
            # completed, before completed() triggers ASSella finalization.
            # If the app crashes before/during those writes, startup offers a
            # finalization-only retry (no re-transfer). Cleared by
            # post_install only after the required writes succeed.
            try:
                from core.omega_resume import write_pending_finalization

                if self._omega_worker_job_id:
                    game_data["_omega_worker_job_id"] = self._omega_worker_job_id
                write_pending_finalization(
                    self.download_dir,
                    game_data,
                    intent if intent is not None else game_data.get("_omega_install_intent"),
                    worker_job_id=self._omega_worker_job_id,
                )
            except Exception as marker_err:
                logger.warning(
                    f"[OmegaTask] Could not write pending-finalization marker: {marker_err}"
                )

            # No external autotune learning: Omega concurrency is the
            # worker's internal AIMD only (see _build_argv), and the legacy
            # autotuner state is never read or trained by this engine.

            # Match DownloadDepotsTask success side-effects ASSella relies on.
            try:
                helper.game_data = game_data
                helper.dest_path = dest_path
                helper._copy_manifests_to_steam_depotcache()
            except Exception as e:
                logger.debug(f"[OmegaTask] depotcache copy skipped: {e}")
            self._emit_completed()

        except FileNotFoundError as e:
            msg = f"ERROR: omega_factor worker failed to start: {e}"
            self._emit_progress(msg)
            self._emit_error((type(e), str(e), None))
        except Exception as e:
            logger.exception("[OmegaTask] download task failed")
            self._emit_progress(f"An unexpected error occurred during download: {_redact_proxy_text(e)}")
            self._emit_error((type(e), str(e), None))
        finally:
            self._shutdown_process()
            if getattr(self, "_staged_intent_path", None):
                try:
                    os.unlink(self._staged_intent_path)
                except OSError as staged_err:
                    logger.debug(f"[OmegaTask] Staged intent cleanup skipped: {staged_err}")
                self._staged_intent_path = None
            if getattr(self, "_resume_keys_path", None):
                try:
                    os.unlink(self._resume_keys_path)
                except OSError as keys_err:
                    logger.debug(f"[OmegaTask] Resume keys cleanup skipped: {keys_err}")
                self._resume_keys_path = None
            if getattr(self, "_union_filelist_path", None):
                try:
                    os.unlink(self._union_filelist_path)
                except OSError as union_err:
                    logger.debug(f"[OmegaTask] Union filelist cleanup skipped: {union_err}")
                self._union_filelist_path = None
            try:
                helper._cleanup_stealth_proxy()
            except Exception as err:
                logger.debug(f"[OmegaTask] Stealth proxy cleanup skipped: {err}")
            try:
                helper._cleanup_temp_files()
            except Exception as err:
                logger.debug(f"[OmegaTask] Temp file cleanup skipped: {err}")
            if not self._terminal_signal_emitted:
                if self._is_running:
                    logger.error("[OmegaTask] Task ended without reporting a result; emitting error.")
                    self._emit_error(
                        (RuntimeError, "Download task ended without reporting a result", None)
                    )
                else:
                    self._emit_completed()

    def _detect_fresh_bound_incomplete_job(self, game_data):
        """Detect a bound, resumable unfinished attempt at the resolved dir.

        Returns ``(job, None)`` for a typed conflict, ``(None, message)``
        when a resumable attempt exists but cannot safely be superseded —
        a different AppID in this folder, or a same-AppID attempt whose
        bound identity cannot be verified (fail closed, no recovery
        offer) — and ``(None, None)`` when a fresh launch may proceed
        (no spec, same-AppID completed spec, or a legacy unbound spec
        the Rust guard would not reject). Runs on the worker thread with
        the prep-resolved ``download_dir``; the absent-spec case returns
        before any scan.
        """
        output_dir = str(self.download_dir or "")
        if not output_dir or not os.path.isfile(
            os.path.join(output_dir, ".omega", "job.json")
        ):
            return None, None
        fresh_appid = str((game_data or {}).get("appid") or "").strip()
        try:
            from core.omega_resume import inspect_omega_job, intent_matches_spec

            job = inspect_omega_job(output_dir)
        except Exception as err:
            logger.warning(
                f"[OmegaTask] Existing Omega job check failed at {output_dir}: {err}"
            )
            return None, (
                "Omega download refused: an earlier Omega attempt exists at "
                f"{output_dir} but its saved job could not be verified ({err}). "
                "Refusing to overwrite it with a fresh attempt; restart ASSella "
                "and resume or discard the interrupted download from the "
                "incomplete-download prompt before retrying."
            )
        if job is None:
            return None, None
        if str(getattr(job, "app_id", "") or "") != fresh_appid:
            # Another game's interrupted attempt in this folder: never
            # overwrite it with this job's fresh attempt.
            return None, (
                "Omega download refused: an unfinished attempt for another "
                f"game (AppID {job.app_id}) exists at {output_dir}, but this "
                f"job is for AppID {fresh_appid or '<unknown>'}. Refusing to "
                "overwrite that game's interrupted attempt; choose the "
                "correct destination folder for this job, or restart ASSella "
                "and use Resume or Start Over on the incomplete-download "
                "prompt for that attempt before retrying here."
            )
        if str(getattr(job, "status", "") or "").lower() == "completed":
            return None, None
        if not getattr(job, "incomplete_depot_ids", None) and not getattr(
            job, "finalization_only", False
        ):
            return None, None
        intent = getattr(job, "install_intent", None)
        if not isinstance(intent, dict):
            # Legacy attempt with no bound intent: Rust's fresh guard keys
            # off the bound intent, so it would not reject this launch.
            return None, None
        try:
            # A present worker binding must match the spec job; an absent
            # one is tolerated (build_resume_game_data falls back to the
            # spec job id and dispatch revalidation still binds by
            # intent id + fingerprint before any launch).
            bound = bool(
                getattr(job, "job_id", None)
                and intent.get("intent_id")
                and (
                    not intent.get("worker_job_id")
                    or str(intent.get("worker_job_id")) == str(job.job_id)
                )
                and intent_matches_spec(
                    intent, getattr(job, "depots", None), str(job.app_id)
                )
            )
        except Exception as err:
            logger.warning(
                f"[OmegaTask] Bound Omega identity check failed at {output_dir}: {err}"
            )
            bound = False
        if not bound:
            return None, (
                "Omega download refused: an unfinished attempt for AppID "
                f"{job.app_id} exists at {output_dir} but its bound install "
                "intent/job identity could not be verified against the saved "
                "job. Refusing to overwrite it with a fresh attempt; restart "
                "ASSella and use Resume or Start Over on the "
                "incomplete-download prompt for that attempt before retrying."
            )
        return job, None

    def _validate_resume_binding(self, game_data) -> Optional[str]:
        """Revalidate the queued resume against disk state at dispatch time.

        Fail-closed (returns an error string) when the saved spec job, the
        install intent, or the pending-finalization marker no longer belong
        to the attempt the payload was built from — e.g. a newer attempt
        replaced the spec while this resume sat in the queue. The
        authoritative intent_id/job_id check under the Rust lease lands
        with the worker seam; this Python check uses the job id and
        content identity already carried in the payload.
        """
        from core.omega_resume import (
            finalization_ack_matches,
            intent_fingerprint,
            intent_matches_spec,
            journal_completes_saved_job,
            load_durable_finalization_ack,
            load_job_spec_file,
            load_pending_finalization,
            pending_matches_spec,
            sanitize_install_intent,
        )

        output_dir = str(game_data.get("_omega_resume_output_dir") or "")
        if not output_dir:
            return "resume output directory is missing"
        spec = load_job_spec_file(output_dir)
        if spec is None:
            return "saved job spec is missing or unreadable"
        req = spec.get("request")
        if not isinstance(req, dict) or not isinstance(req.get("depots"), list):
            return "saved job spec is malformed"
        spec_job_id = str(spec["job_id"]) if spec.get("job_id") is not None else None
        payload_job = game_data.get("_omega_resume_job_id")
        if payload_job and spec_job_id and str(payload_job) != spec_job_id:
            return "saved job changed since resume was queued (job id mismatch)"
        spec_depots = [d for d in req["depots"] if isinstance(d, dict)]
        # Embedded-spec-only identity (mirrors discovery): the payload
        # intent (from build_resume_game_data's embedded mirror) is the
        # only intent that may dispatch. Loose install-intent files and
        # marker-embedded intents are never consulted here -- a payload
        # intent with no embedded spec intent is unbound and refused.
        spec_intent = sanitize_install_intent(spec.get("install_intent"))
        _payload_raw = game_data.get("_omega_install_intent")
        payload_intent = sanitize_install_intent(_payload_raw) if _payload_raw else None
        if payload_intent is not None and spec_intent is None:
            return (
                "install intent is not bound in the saved job spec "
                "(loose/marker intent is not recoverable identity)"
            )
        _appid_str = str(req.get("app_id") or game_data.get("appid") or "")
        for _cand in (spec_intent, payload_intent):
            if _cand is not None and not intent_matches_spec(_cand, spec_depots, _appid_str):
                return "install intent no longer matches the saved job"
        # Identity binding: a competing attempt with identical content but
        # a different intent_id must never dispatch against this spec.
        payload_intent_id = game_data.get("_omega_intent_id") or (
            payload_intent.get("intent_id") if payload_intent else None
        )
        spec_intent_id = spec_intent.get("intent_id") if spec_intent else None
        if payload_intent_id and spec_intent is None:
            return (
                "install intent is not bound in the saved job spec "
                "(loose/marker intent is not recoverable identity)"
            )
        if (
            payload_intent_id
            and spec_intent_id
            and str(payload_intent_id) != str(spec_intent_id)
        ):
            return "install intent id no longer matches the saved job (intent id mismatch)"
        if spec_intent is not None and payload_intent is not None:
            if intent_fingerprint(payload_intent) != intent_fingerprint(spec_intent):
                return "install intent no longer matches the saved job (intent content mismatch)"
        # An already-acknowledged attempt must never dispatch again.
        # Only a directory-durable ack counts: a visible but unsynced
        # ack (writer dir-fsync + rollback unlink both EIO) must leave
        # the attempt dispatchable for retry.
        ack = load_durable_finalization_ack(output_dir)
        if finalization_ack_matches(ack, spec_job_id, spec_intent_id):
            return "this attempt was already finalized (finalization ack on disk)"
        if game_data.get("_omega_finalization_only"):
            pending = load_pending_finalization(output_dir)
            if pending is None:
                # Journal-proven completion is sufficient without a marker
                # (crash between worker success and marker write): the
                # embedded spec-bound intent must match and this job's own
                # journal segment must prove every requested depot complete.
                bound = spec_intent
                if not (
                    bound
                    and intent_matches_spec(
                        bound, spec_depots, str(req.get("app_id") or game_data.get("appid") or "")
                    )
                    and journal_completes_saved_job(output_dir, spec)
                ):
                    return "pending-finalization marker is missing and journal does not prove completion"
            if pending is not None:
                if not pending_matches_spec(
                    pending,
                    app_id=str(req.get("app_id") or game_data.get("appid") or ""),
                    output_dir=output_dir,
                    spec_job_id=spec_job_id,
                    spec_depots=spec_depots,
                ):
                    return "pending-finalization marker no longer matches the saved job"
                p_intent = pending.get("install_intent")
                if p_intent and pending.get("intent_fingerprint"):
                    if pending["intent_fingerprint"] != intent_fingerprint(p_intent):
                        return "pending-finalization marker intent binding is stale"
        return None

    def _write_resume_keys_file(self, keys_map) -> str:
        """Write a per-invocation exclusive depotkeys file for Rust `resume`.

        Never the shared prep path: concurrent/leftover processes must not
        truncate each other's key file between write and worker spawn.
        """
        import secrets

        tmp_dir = tempfile.gettempdir()
        keys_path = None
        fd = None
        for _attempt in range(8):
            candidate = os.path.join(
                tmp_dir,
                f"mistwalker_keys_resume_{os.getpid()}_{secrets.token_hex(8)}.vdf",
            )
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
                keys_path = candidate
                break
            except FileExistsError as exists_err:
                logger.debug(f"[OmegaTask] Resume keys candidate exists, retrying: {exists_err}")
                continue
        if keys_path is None or fd is None:
            raise RuntimeError("could not create an exclusive resume keys file")
        self._resume_keys_path = keys_path
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError as fchmod_err:
                logger.debug(f"[OmegaTask] fchmod error: {fchmod_err}")
        with open(fd, "w", encoding="utf-8") as f:
            for did in sorted(
                keys_map,
                key=lambda d: (0, int(d)) if str(d).isdigit() else (1, str(d)),
            ):
                f.write(f"{did};{keys_map[did]}\n")
        return keys_path

    def _durable_manifest_dirs(self):
        """Directories that durably cache ``<depot>_<gid>.manifest`` files."""
        dirs = []

        def _add(path):
            if path and path not in dirs:
                dirs.append(str(path))

        for base in (self.download_dir, self.dest_path):
            if not base:
                continue
            parts = Path(base).parts
            # <library>/steamapps/common/<folder> -> <library>/depotcache
            if len(parts) >= 4 and parts[-3] == "steamapps" and parts[-2] == "common":
                _add(Path(base).parent.parent.parent / "depotcache")
            _add(Path(base) / "depotcache")
            _add(Path(base) / ".DepotDownloader")
        try:
            from utils.helpers import get_base_path

            _add(get_base_path() / "manifests")
        except Exception as err:
            logger.debug(f"[OmegaTask] Base manifests dir unavailable: {err}")
        try:
            from core.steam_helpers import find_steam_install

            steam_root = find_steam_install()
            if steam_root:
                _add(Path(steam_root) / "depotcache")
        except Exception as err:
            logger.debug(f"[OmegaTask] Steam depotcache lookup skipped: {err}")
        _add((getattr(self, "game_data", None) or {}).get("_manifest_dir"))
        _add(Path(tempfile.gettempdir()) / "mistwalker_manifests")
        return dirs

    def _resolve_saved_manifest_overrides(self, spec_entries):
        """Resolve exact saved manifests read-only from durable caches.

        Returns ``(overrides, missing)``: overrides maps depot id -> an
        existing local cache file to pass to Rust via ``--resume-manifest``
        (saved paths are never recreated or written). A depot whose saved
        path still exists needs no override. Wrong-GID files are never
        substituted (exact depot_GID filename only).
        """
        from utils.manifest_resolver import validate_manifest_identity

        overrides: Dict[str, str] = {}
        missing: list = []
        for entry in spec_entries or []:
            did = str(entry.get("depot_id") or "")
            gid = str(entry.get("manifest_id") or "").strip()
            target = str(entry.get("manifest_path") or "")
            if target and os.path.isfile(target) and os.path.getsize(target) > 0:
                target_check = validate_manifest_identity(
                    target,
                    expected_depot_id=did or None,
                    expected_manifest_id=gid or None,
                    allow_zip=True,
                    require_identity=False,
                )
                if target_check.valid:
                    continue
                logger.warning(
                    f"[OmegaTask] Existing saved manifest {target} rejected ({target_check.reason}); searching durable caches for depot {did} ({gid})"
                )
            if not did or not gid or gid == "0":
                missing.append(did)
                continue
            fname = f"{did}_{gid}.manifest"
            found = None
            for cand_dir in self._durable_manifest_dirs():
                cand = os.path.join(cand_dir, fname)
                if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                    cand_check = validate_manifest_identity(
                        cand,
                        expected_depot_id=did,
                        expected_manifest_id=gid,
                        allow_zip=True,
                        require_identity=True,
                    )
                    if cand_check.valid:
                        found = cand
                        break
                    logger.warning(
                        f"[OmegaTask] Ignoring invalid cached resume manifest {cand} for depot {did} ({gid}): {cand_check.reason}"
                    )
            if found:
                overrides[did] = found
            else:
                missing.append(did)
        return overrides, missing

    def _snapshot_manifests_durable(self, prepared=None, spec_entries=None, overrides=None) -> None:
        """Publish VALIDATED manifests to the ONE durable cache atomically.

        Destination is only ``<base>/manifests/<depot>_<gid>.manifest``
        (tmp-in-dir + replace). Prep's per-attempt workspace is the
        source; the shared legacy temp dir is read-only input, never a
        publish target here. Fresh pairs come from the structured
        ``PreparedDownload`` records (never DDM argv parsing).
        """
        pairs = []
        if prepared is not None:
            for depot_rec in _require_prepared(prepared).depots:
                mf = depot_rec.manifest_file_path
                depot = depot_rec.depot_id
                gid = depot_rec.manifest_id
                if mf and depot and gid and str(gid) != "0":
                    pairs.append((str(depot), str(gid), str(mf)))
        overrides = overrides or {}
        for entry in spec_entries or []:
            did = str(entry.get("depot_id") or "")
            src = overrides.get(did) or entry.get("manifest_path")
            if src and did and entry.get("manifest_id") is not None:
                pairs.append((did, str(entry["manifest_id"]), str(src)))
        if not pairs:
            return
        try:
            from utils.helpers import get_base_path
            from utils.manifest_resolver import copy_validated_manifest

            dest_dir = get_base_path() / "manifests"
            dest_dir.mkdir(parents=True, exist_ok=True)
        except Exception as err:
            logger.debug(f"[OmegaTask] Durable manifest cache unavailable: {err}")
            return
        for depot, gid, mf in pairs:
            dest = dest_dir / f"{depot}_{gid}.manifest"
            try:
                if not (os.path.isfile(mf) and os.path.getsize(mf) > 0):
                    continue
                if os.path.abspath(dest) == os.path.abspath(mf):
                    continue
                ok, reason, _ = copy_validated_manifest(
                    mf,
                    dest,
                    expected_depot_id=depot,
                    expected_manifest_id=gid,
                    allow_zip=True,
                    require_identity=False,
                    sanitize=False,
                    write_sha=False,
                )
                if not ok:
                    logger.warning(
                        f"[OmegaTask] Refusing durable manifest snapshot for depot {depot} ({gid}) from {mf}: {reason}"
                    )
                    continue
            except OSError as err:
                logger.debug(f"[OmegaTask] Manifest snapshot to {dest} failed: {err}")

    def _spec_bound_intent(self, game_data):
        """Intent bound into the saved spec on disk (ONLY source).

        Mirrors discovery's embedded-only rule: loose intent files and
        marker-embedded intents are never consulted, and the payload
        intent is never used as a fallback. Returns ``None`` for
        legacy specs saved before embedded intent support.
        """
        from core.omega_resume import load_job_spec_file, sanitize_install_intent

        spec = load_job_spec_file(self.download_dir)
        if spec:
            return sanitize_install_intent(spec.get("install_intent"))
        return None

    def _retain_existing_intent(self, game_data):
        """Mirror the spec-bound intent into game_data (Rust resume path).

        Returns the intent or ``None`` for legacy jobs saved before intent
        support. Legacy subsets must not be promoted to a fake "full"
        intent from the spec/execution selection: finalization then
        merge-preserves existing records instead of pruning (see
        post_install / assella_metadata). When the spec binds no intent,
        any payload intent keys are cleared so a loose/marker intent can
        never ride along into launch staging or expected-id binding.
        """
        game_data["_omega_output_dir"] = self.download_dir
        existing = self._spec_bound_intent(game_data)
        if existing is not None:
            game_data["_omega_install_intent"] = existing
            if existing.get("intent_id"):
                game_data["_omega_intent_id"] = existing["intent_id"]
        else:
            game_data.pop("_omega_install_intent", None)
            game_data.pop("_omega_intent_id", None)
        return existing

    def _stage_intent_before_launch(
        self, game_data, selected_depots, prepared, proxy_url, *, is_resume,
        proxy_required_sticky: bool = False,
    ):
        """Stage the full intent outside the install for Rust `--install-intent`.

        Production Python never writes `.omega` intent state pre-worker:
        the worker validates the staged file and persists/binds it under
        its install lease before content work. Returns
        ``(intent_or_None, staged_path_or_None)``; caller passes the staged
        path via argv and unlinks it in `finally`.

        Fresh jobs stage a newly generated intent (full desired selection).
        Resume prep-fallback stages the *retained* spec-bound intent (same
        intent_id) only when one exists; legacy resumes stage nothing.
        """
        from core.omega_resume import build_install_intent, stage_install_intent

        game_data["_omega_output_dir"] = self.download_dir
        if is_resume:
            # Retained spec-bound intent only. Legacy saved attempts have
            # none and stage nothing on the bound resume path (there is
            # no fresh fallback to stage into anymore).
            retained = self._retain_existing_intent(game_data)
            if retained is None:
                return None, None
            staged_intent, staged_path = stage_install_intent(retained, self.download_dir)
            game_data["_omega_install_intent"] = staged_intent
            self._staged_intent_path = str(staged_path)
            return staged_intent, str(staged_path)
        # Structured records only: prepared GIDs win over the game_data
        # mirror below, exactly as the legacy argv extraction did.
        cmd_manifests: Dict[str, str] = (
            _require_prepared(prepared).manifests_by_depot
            if prepared is not None
            else {}
        )
        merged: Dict[str, str] = {
            str(k): str(v) for k, v in (game_data.get("manifests") or {}).items() if v
        }
        merged.update(cmd_manifests)
        intent = build_install_intent(
            game_data,
            selected_depots,
            manifests=merged,
            # Sticky requirement = the job's initial required snapshot OR
            # a proxy actually present for this attempt. An explicit
            # Direct consent (proxy_url=None) therefore still stages
            # proxy_required=True for a required job; consent travels
            # only as the per-attempt --allow-direct-resume argv flag.
            proxy_required=bool(proxy_url) or bool(proxy_required_sticky),
            output_dir=self.download_dir,
        )
        staged_intent, staged_path = stage_install_intent(intent, self.download_dir)
        game_data["_omega_install_intent"] = staged_intent
        game_data["_omega_intent_id"] = staged_intent.get("intent_id")
        self._staged_intent_path = str(staged_path)
        try:
            from core.omega_resume import register_recovery_dir

            register_recovery_dir(self.download_dir)
        except Exception as reg_err:
            logger.debug(f"[OmegaTask] Recovery-dir registration skipped: {reg_err}")
        return staged_intent, str(staged_path)

    @staticmethod
    def _extract_keys_path(prepared):
        """Shared prep keys file from the structured records (first depot's)."""
        return _require_prepared(prepared).keys_path

    def _build_resume_argv(
        self, binary, keys_path, proxy_url, allow_direct_resume=False, resume_dir=None,
        expected_job_id=None, expected_intent_id=None, recover_incomplete=False,
        manifest_overrides=None, speed_limit_bps=None,
    ):
        # ``speed_limit_bps=None`` omits the flag entirely (the worker then
        # preserves the saved spec's cap); an explicit value — including 0 —
        # overrides it for this attempt. Python startup resumes and proxy
        # rotations always pass the run-start snapshot explicitly.
        argv = [binary, "resume", "--machine", "-dir", resume_dir or self.download_dir]
        if keys_path:
            argv += ["-depotkeys", keys_path]
        if proxy_url:
            argv += ["-proxy", str(proxy_url)]
        elif allow_direct_resume:
            # Explicit user consent recorded for *this* recovery only; the
            # saved spec's sticky proxy requirement stays intact in Rust.
            argv += ["--allow-direct-resume"]
        if expected_job_id:
            argv += ["-expected-job", str(expected_job_id)]
        if expected_intent_id:
            argv += ["-expected-intent", str(expected_intent_id)]
        if recover_incomplete:
            argv.append("-remaining-only")
        for did in sorted((manifest_overrides or {}), key=lambda d: (0, int(d)) if str(d).isdigit() else (1, str(d))):
            argv += ["--resume-manifest", f"{did}={manifest_overrides[did]}"]
        if speed_limit_bps is not None:
            _bps = max(0, int(speed_limit_bps))
            argv += ["-speed-limit", str(_bps)]
            # Keep the task snapshot in sync with what this attempt runs.
            self._set_launch_snapshot(
                _bps,
                getattr(self, "_launch_cell_id", 0),
                region_not_applicable=getattr(
                    self, "_launch_region_not_applicable", False
                ),
            )
        return argv

    def _union_filelist_paths(self, prepared):
        """Single job-wide ``-filelist`` for the multi-depot worker invocation.

        Identical per-depot paths pass through untouched. Distinct paths
        are unioned (dedup, first-seen order) into one temp file tracked
        on ``self._union_filelist_path`` for run() cleanup. Unreadable
        per-depot files are logged and skipped (their entries are lost —
        better than failing the launch); a union write failure falls
        back to the first per-depot path.
        """
        paths = [d.filelist_path for d in prepared.depots if d.filelist_path]
        if not paths:
            return None
        if len(set(paths)) == 1:
            return paths[0]
        lines = []
        seen = set()
        for path in paths:
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logger.warning(
                    f"[OmegaTask] Could not read per-depot filelist {path}: {e}; skipping its entries"
                )
                continue
            for line in text.splitlines():
                line = line.strip()
                if line and line not in seen:
                    seen.add(line)
                    lines.append(line)
        previous = getattr(self, "_union_filelist_path", None)
        if previous:
            try:
                os.unlink(previous)
            except OSError as e:
                logger.debug(f"[OmegaTask] Previous union filelist cleanup skipped: {e}")
            self._union_filelist_path = None
        union_path = None
        try:
            fd, union_path = tempfile.mkstemp(
                prefix="omega_union_filelist_", suffix=".txt"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(line + "\n")
        except OSError as e:
            if union_path:
                try:
                    os.unlink(union_path)
                except OSError as unlink_err:
                    logger.debug(f"[OmegaTask] Union filelist cleanup skipped: {unlink_err}")
            logger.warning(
                f"[OmegaTask] Could not write union filelist: {e}; falling back to first per-depot filelist"
            )
            return paths[0]
        self._union_filelist_path = union_path
        logger.info(
            f"[OmegaTask] Unioned {len(paths)} per-depot filelists into {union_path} ({len(lines)} entries)"
        )
        return union_path

    def _build_argv(
        self, binary, game_data, prepared, proxy_url, settings, intent_path=None,
        allow_direct_resume=False, speed_limit_bps=None,
    ):
        # Omega launch policy (shared helper): internal worker AIMD defaults
        # via -auto-downloads and NEVER a settings/prep -max-downloads. Any
        # max_downloads captured on the prepared records is deliberately
        # not read, passed, or trained on. ``speed_limit_bps``
        # is the run-start snapshot (run() passes it explicitly); when a
        # direct caller omits it, settings are consulted once here — with
        # settings=None that means the unlimited explicit 0.
        if speed_limit_bps is None:
            speed_limit_bps = (
                get_download_speed_limit_bps(settings) if settings is not None else 0
            )
        prepared = _require_prepared(prepared)
        appid = str(game_data.get("appid", ""))
        argv = [binary, "--machine", "-app", appid]
        # Structured records drive the worker argv directly; the
        # first-truthy aggregation below mirrors the legacy scan order
        # (shared keys/filelist, first requested cell, any validate /
        # lancache).
        keys_path = prepared.keys_path
        filelist = self._union_filelist_paths(prepared)
        cellid = next((d.cell_id for d in prepared.depots if d.cell_id), 0)
        validate = any(d.validate for d in prepared.depots)
        use_lancache = any(d.use_lancache for d in prepared.depots)
        any_manifest = any(d.manifest_id is not None for d in prepared.depots)
        for depot_rec in prepared.depots:
            if depot_rec.depot_id is not None:
                argv += ["-depot", str(depot_rec.depot_id)]
            if any_manifest:
                # Preserve strict positional alignment with -depot (`0` = auto-infer GID).
                argv += [
                    "-manifest",
                    str(depot_rec.manifest_id)
                    if depot_rec.manifest_id is not None
                    else "0",
                ]
            if depot_rec.manifest_file_path is not None:
                argv += ["-manifestfile", str(depot_rec.manifest_file_path)]
        if keys_path:
            argv += ["-depotkeys", keys_path]
        argv += ["-dir", self.download_dir]
        if cellid:
            argv += ["-cellid", str(cellid)]
        # Internal adaptive defaults (worker start 16, AIMD range 2..16)
        # and the explicit startup speed-cap snapshot (including 0). The
        # requested region for labels is the -cellid this request carries;
        # a job_started event may later refine it to the effective route.
        # Mirror the worker's route precedence (main.rs): explicit CDN
        # servers win; -use-lancache is only a LAN-cache route without a
        # proxy (with a proxy it falls back to Directory). Non-Directory
        # routes requested no cell, so their labels read N/A — never a
        # pretended selected region.
        argv.append("-auto-downloads")
        _cdn_servers = list(
            game_data.get("cdn_servers") or game_data.get("_omega_cdn_servers") or []
        )
        _region_not_applicable = bool(_cdn_servers) or (
            use_lancache and not proxy_url
        )
        _policy = OmegaLaunchPolicy(
            speed_limit_bps=speed_limit_bps,
            cell_id=int(cellid) if cellid and str(cellid).isdigit() else 0,
            region_not_applicable=_region_not_applicable,
        )
        argv += _policy.speed_limit_args()
        self._set_launch_snapshot(
            _policy.speed_limit_bps,
            _policy.cell_id,
            region_not_applicable=_region_not_applicable,
        )
        if validate:
            argv.append("-validate")
        if filelist:
            argv += ["-filelist", filelist]
        for _cdn in _cdn_servers:
            argv += ["-cdn-server", str(_cdn)]
        if proxy_url:
            argv += ["-proxy", str(proxy_url)]
        elif allow_direct_resume:
            # Explicit per-attempt consent for a sticky-proxy intent on a
            # fresh (prep-fallback) launch; Rust keeps proxy_required
            # sticky in the new spec regardless.
            argv += ["--allow-direct-resume"]
        elif use_lancache:
            argv.append("-use-lancache")
        if intent_path:
            argv += ["-intent", str(intent_path)]
        return argv

    def _drain_stderr(self, tail: deque):
        proc = self.process
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                tail.append(raw.decode("utf-8", errors="replace").rstrip())
        except (OSError, ValueError) as err:
            logger.debug(f"[OmegaTask] stderr reader stopped: {err}")

    def _shutdown_process(self):
        # Shared bounded reaping: stdin close -> terminate -> wait ->
        # kill -> wait (the kill is waited on too) -> stream closes.
        proc = self.process
        if proc is None:
            return
        try:
            _shutdown_process_shared(
                proc,
                wait_first_timeout=2.0,
                owned_pgid=getattr(self, "_owned_pgid", None),
            )
        finally:
            self._owned_pgid = None
            self.process = None

    def _read_events(self) -> bool:
        """Consume NDJSON events; return True iff JobFinished(success).

        Percentage/speed are driven by progress *and* chunk_completed /
        file_plan events: historically only progress was handled, but the
        engine emits progress per finished file (plus throttled mid-file
        since the Rust tier), so chunk accumulation keeps the bar moving
        within large single-file depots on any worker version.
        """
        proc = self.process
        assert proc is not None and proc.stdout is not None

        totals: dict = {}              # depot_id -> total_bytes (assembled)
        completed_by_depot: dict = {}  # depot_id -> effective completed_bytes
        engine_completed: dict = {}    # depot_id -> latest authoritative Progress bytes
        fallback_completed: dict = {}  # depot_id -> raw reused+chunk bytes (never overwritten)
        verified_by_depot: dict = {}   # depot_id -> latest verified_bytes
        hashing_by_depot: dict = {}    # depot_id -> latest in-flight hashing_bytes (assign, never max)
        reused_by_depot: dict = {}     # depot_id -> latest reused_bytes
        finished_uncompressed: dict = {}  # depot_id -> bytes_downloaded
        engine_planned: dict = {}      # depot_id -> authoritative Progress planned_wire_bytes
        fallback_planned: dict = {}    # depot_id -> summed FilePlan fetch_wire_bytes
        planned_wire: dict = {}        # depot_id -> max(engine_planned, fallback_planned)
        engine_completed_wire: dict = {}    # depot_id -> useful planned wire completed
        fallback_completed_wire: dict = {}  # depot_id -> useful chunk wire sum
        seen_useful_wire = False
        depot_total_files: dict = {}        # depot_id -> total_files from depot_started
        engine_planned_files: dict = {}     # depot_id -> exact Progress planned_files
        legacy_plans: dict = {}            # depot_id -> FilePlan count (older workers)
        job_planned_total_bytes: Optional[int] = None
        job_planned_files: Optional[int] = None
        active_phases: dict = {}       # (depot_id, filename) -> active large-file phase
        depots_requested: Optional[int] = None
        completed_depots: set = set()
        failed_depots: set = set()
        depot_files_completed: dict = {}
        depot_files_skipped: dict = {}
        seen_files_completed = 0
        seen_files_skipped = 0
        seen_chunks_completed = 0
        max_wire_seen = 0
        job_finished_seen = False
        job_wire_bytes: Optional[int] = None
        job_chunks_fetched: Optional[int] = None
        job_retries: Optional[int] = None
        job_verified_bytes: Optional[int] = None
        requested_route_seen: Optional[str] = None
        requested_region_seen: Optional[str] = None
        effective_route_known = False
        effective_route_seen: Optional[str] = None
        effective_region_seen: Optional[str] = None
        lancache_detected_seen: Optional[bool] = None
        fallback_occurred_seen: Optional[bool] = None
        fallback_reason_seen: Optional[str] = None
        auth_needed_seen: Optional[bool] = None
        auth_recovery_count_seen: Optional[int] = None
        last_pct = self._highest_pct_emitted
        wire_prev = 0
        wire_time = time.time()
        wire_ema = 0.0
        verified_prev = 0
        disk_ema = 0.0
        disk_prev_completed = 0
        disk_started = False
        peak_wire_ema = 0.0
        last_speed_emit = 0.0
        flood_count = 0
        flood_last = ""
        flood_last_emit = time.time()
        skipped_count = 0
        skipped_last = ""
        skipped_last_emit = time.time()
        self._last_error_detail = ""
        self._last_event_at = time.time()
        self._phase_detail = ""

        def refresh_phase_detail(fallback_text=None):
            if active_phases:
                (p_did, p_file), p_name = next(reversed(active_phases.items()))
                self._phase_detail = f"{p_name} {p_file}".strip()
            elif fallback_text is not None:
                self._phase_detail = fallback_text

        def sync_depot_completed(did):
            val = max(engine_completed.get(did, 0), fallback_completed.get(did, 0))
            tot = totals.get(did, 0)
            if tot > 0:
                val = min(val, tot)
            completed_by_depot[did] = max(completed_by_depot.get(did, 0), val)

        def flush_flood(force=False):
            nonlocal flood_count, flood_last, flood_last_emit
            if flood_count and (force or time.time() - flood_last_emit >= 5.0):
                self._emit_progress(
                    f"[omega] {flood_count} chunk error(s). Last: {flood_last}"
                )
                flood_count = 0
                flood_last_emit = time.time()

        def flush_skipped(force=False):
            # Verify sweeps can skip thousands of tiny files; one summary
            # every few seconds (and at depot/job end) instead of a log
            # line + Qt queued signal per file.
            nonlocal skipped_count, skipped_last, skipped_last_emit
            if skipped_count and (force or time.time() - skipped_last_emit >= 5.0):
                self._emit_progress(
                    f"[omega] {skipped_count} file(s) skipped (up to date). "
                    f"Last: {skipped_last}"
                )
                skipped_count = 0
                skipped_last_emit = time.time()

        def emit_pct(fallback_total=0, *, worker_success=False):
            nonlocal last_pct
            if job_planned_total_bytes is not None:
                agg_total = job_planned_total_bytes
            else:
                # Without an upfront JobPlan, do not emit determinate whole-job
                # percentages until every requested depot has announced its total.
                if depots_requested is not None and depots_requested > 0 and len(totals) < depots_requested:
                    return
                agg_total = sum(totals.values()) or fallback_total
            # Hash credit = in-flight probe bytes only (hashing_bytes):
            # verified_bytes is cumulative (probe + commit lumps, up to
            # 2x) and would saturate the bar from completed files' work.
            # In-flight hashing excludes completed files, capped by the
            # remaining uncompleted-minus-reuse work — reuse landing via
            # FilePlan hands over to completed without double-counting,
            # and pct>last_pct + the 99 cap keep the bar monotonic and
            # never falsely complete. Residual: one giant partially-
            # corrupt file can saturate the credit during its probe
            # before FilePlan reveals the reuse fraction (in-flight can
            # reach file size while reuse is still unknown); the guard
            # then holds the bar until completed catches up.
            completed_sum = sum(completed_by_depot.values())
            hashing_sum = sum(hashing_by_depot.values())
            reused_sum = sum(reused_by_depot.values())
            hash_credit = max(
                0,
                min(
                    hashing_sum,
                    agg_total - completed_sum - reused_sum,
                ),
            )
            effective = completed_sum + hash_credit
            # 0% would only restate the bar's initial state (TaskManager
            # resets it at job start); emit from the first real byte on.
            if agg_total > 0 and effective > 0:
                pct = max(
                    0,
                    # Assembly can still fail verification or commit.
                    min(100 if worker_success else 99, effective * 100 // agg_total),
                )
                if pct > last_pct:
                    last_pct = pct
                    self._highest_pct_emitted = pct
                    self.progress_percentage.emit(pct)

        def note_worker_launch_fields(ev):
            # Worker telemetry is authoritative for labels when present:
            # job_started/progress carry the EFFECTIVE speed_limit_bps
            # (including live stdin set_speed_limit changes, and an
            # explicit 0) and job_started carries requested_cell_id plus
            # server_source for the effective route. Directory routes name
            # their requested cell (0 = Auto); explicit/LAN-cache routes
            # requested no cell and read N/A — a selected cell is never
            # pretended to be in use there. Absent fields (older workers
            # without server_source) keep the startup snapshot route
            # captured at run start; a positive requested_cell_id still
            # implies a Directory route and clears N/A.
            if not isinstance(ev, dict):
                return
            changed_bps = None
            changed_cell = None
            changed_na = None
            if "speed_limit_bps" in ev:
                try:
                    changed_bps = max(0, int(ev.get("speed_limit_bps") or 0))
                except (TypeError, ValueError) as field_err:
                    logger.debug(f"[OmegaTask] Ignoring invalid speed_limit_bps telemetry: {field_err}")
            if ev.get("type") in ("job_started", "route_resolved"):
                route = str(
                    ev.get("effective_route")
                    if ev.get("type") == "route_resolved"
                    else (ev.get("server_source") or "")
                ).strip().lower()
                if route in ("explicit", "lancache"):
                    changed_na = True
                    changed_cell = 0
                elif route == "directory":
                    changed_na = False
                elif route:
                    # Unknown route string from a newer worker: never
                    # guess a region for it.
                    changed_na = True
                    changed_cell = 0
                if "requested_cell_id" in ev:
                    try:
                        parsed_cell = max(0, int(ev.get("requested_cell_id") or 0))
                    except (TypeError, ValueError) as field_err:
                        logger.debug(f"[OmegaTask] Ignoring invalid requested_cell_id telemetry: {field_err}")
                        parsed_cell = None
                    if parsed_cell is not None and changed_na is not True:
                        changed_cell = parsed_cell
                        if parsed_cell > 0:
                            changed_na = False
                    elif parsed_cell is not None and changed_na is True:
                        # Keep N/A: the requested cell was not used.
                        changed_cell = 0
            if (
                changed_bps is not None
                or changed_cell is not None
                or changed_na is not None
            ):
                # Display-only: the immutable configured snapshot (used for
                # every launch, incl. rotations) is never touched here.
                self._set_effective_telemetry(changed_bps, changed_cell, changed_na)

        def planning_complete() -> bool:
            if job_planned_total_bytes is not None:
                # FileSkipped includes filtered-out paths absent from JobPlan.
                return bool(job_planned_files) and sum(engine_planned_files.values()) >= job_planned_files
            if depots_requested is not None and depots_requested > 0 and len(totals) < depots_requested:
                return False
            return bool(totals) and all(
                d in depot_total_files and legacy_plans.get(d, 0) >= depot_total_files[d]
                for d in totals
            )

        def estimate_remaining_wire(wire: int) -> Optional[int]:
            if not planning_complete():
                return None
            total_planned_wire = sum(planned_wire.values())
            if seen_useful_wire:
                done_wire = 0
                for d in set(engine_completed_wire) | set(fallback_completed_wire) | set(planned_wire):
                    dw = max(engine_completed_wire.get(d, 0), fallback_completed_wire.get(d, 0))
                    if d in planned_wire:
                        dw = min(dw, planned_wire[d])
                    done_wire += dw
                return max(total_planned_wire - done_wire, 0)
            return max(total_planned_wire - wire, 0)

        def sample_speed(wire, verified, completed_sum=0):
            # Speed from wire bytes only; verify work reported separately.
            # Disk rate (completed+verified deltas) feeds only stats_update.
            nonlocal wire_prev, wire_time, wire_ema, verified_prev, last_speed_emit
            nonlocal disk_ema, disk_prev_completed, disk_started, peak_wire_ema
            now = time.time()
            if wire > self.actual_download_bytes_for_this_job:
                self.actual_download_bytes_for_this_job = wire
            if wire > 0:
                if not self._first_wire_at:
                    self._first_wire_at = now
                self._last_wire_at = now
            if now - last_speed_emit < 0.5:
                return
            if wire > wire_prev and now > wire_time:
                inst = (wire - wire_prev) / max(now - wire_time, 0.001)
                wire_ema = inst if wire_ema == 0 else wire_ema * 0.65 + inst * 0.35
            elif now > wire_time:
                # Zero-delta interval: decay toward 0 at the EMA's own
                # half-life (x0.65 per nominal 0.5s sample, dt clamped to
                # [0, 5s]) so a stalled transfer's rate falls instead of
                # freezing at the last positive sample.
                _dt = min(max(now - wire_time, 0.0), 5.0)
                wire_ema *= 0.65 ** (_dt / 0.5)
            if wire_ema > peak_wire_ema:
                peak_wire_ema = wire_ema
            if now > wire_time:
                disk_delta = (
                    max(0, completed_sum - disk_prev_completed)
                    + max(0, verified - verified_prev)
                )
                if disk_delta > 0:
                    if disk_started:
                        disk_inst = disk_delta / max(now - wire_time, 0.001)
                        disk_ema = disk_ema * 0.65 + disk_inst * 0.35
                    else:
                        # First positive disk delta: seed at the nominal
                        # sample interval so a long run-start gap before
                        # the first sample does not dilute the rate.
                        disk_ema = disk_delta / 0.5
                        disk_started = True
                elif disk_started:
                    _dt = min(max(now - wire_time, 0.0), 5.0)
                    disk_ema *= 0.65 ** (_dt / 0.5)
            # Passive speed-range observation: only the existing wire EMA
            # over fresh wire bytes feeds it (never reuse-derived bytes);
            # eligibility (uncapped/paused/fresh) is decided inside.
            # Zero-wire-delta samples are gated out entirely so decayed
            # values can never widen the passive range downward.
            if wire_ema > 0 and wire > wire_prev:
                self._note_passive_observation(wire_ema, wire)
            rem_wire = estimate_remaining_wire(wire)
            if wire_ema > 1024:
                eta = _fmt_eta(rem_wire / wire_ema) if rem_wire is not None else "Calculating..."
                self._emit_speed(
                    _format_speed_label(
                        _fmt_speed(wire_ema),
                        eta_text=eta,
                        speed_limit_bps=getattr(self, "_speed_limit_bps", 0),
                        cell_id=getattr(self, "_launch_cell_id", 0),
                        region_not_applicable=getattr(
                            self, "_launch_region_not_applicable", False
                        ),
                    )
                )
            elif verified > verified_prev:
                self._emit_speed(
                    f"Validating local files... | ETA: Calculating...{self._label_suffix()}"
                )
            if wire_ema > 1024 or disk_ema > 0 or peak_wire_ema > 0:
                if seen_useful_wire:
                    _wire_completed = 0
                    for _d in set(engine_completed_wire) | set(fallback_completed_wire) | set(planned_wire):
                        _dw = max(engine_completed_wire.get(_d, 0), fallback_completed_wire.get(_d, 0))
                        if _d in planned_wire:
                            _dw = min(_dw, planned_wire[_d])
                        _wire_completed += _dw
                else:
                    _wire_completed = wire
                self.stats_update.emit({
                    "network_bps": int(wire_ema),
                    "peak_bps": int(peak_wire_ema),
                    "disk_bps": int(disk_ema),
                    "eta_text": (
                        _fmt_eta(rem_wire / wire_ema)
                        if wire_ema > 1024 and rem_wire is not None
                        else "Calculating..."
                    ),
                    "wire_completed": int(_wire_completed),
                    "wire_planned": int(sum(planned_wire.values())),
                    "completed_bytes": int(completed_sum),
                    "total_bytes": int(
                        job_planned_total_bytes
                        if job_planned_total_bytes is not None
                        else sum(totals.values())
                    ),
                })
            disk_prev_completed = completed_sum
            self._wire_ema_bps = wire_ema
            wire_prev = wire
            verified_prev = verified
            wire_time = now
            last_speed_emit = now

        def publish_stats():
            self._last_worker_stats = {
                "engine": "omega_factor",
                "appid": str((getattr(self, "game_data", None) or {}).get("appid") or "unknown"),
                "attempt": getattr(self, "_worker_attempt_count", 1),
                "depots_requested": depots_requested,
                "depots_completed": len(completed_depots),
                "depots_failed": len(failed_depots),
                "files_completed": (
                    sum(depot_files_completed.values())
                    if depot_files_completed
                    else seen_files_completed
                ),
                "files_skipped": (
                    sum(depot_files_skipped.values())
                    if depot_files_skipped
                    else seen_files_skipped
                ),
                "wire_bytes": job_wire_bytes if job_finished_seen else max_wire_seen,
                "stats_complete": job_finished_seen,
                "chunks_fetched": (
                    job_chunks_fetched
                    if job_finished_seen
                    else (seen_chunks_completed if seen_chunks_completed > 0 else None)
                ),
                "retries": job_retries if job_finished_seen else None,
                "speed_limit_bps": getattr(self, "_speed_limit_bps", 0),
                "requested_route": requested_route_seen,
                "requested_region": requested_region_seen,
                "effective_route_known": effective_route_known,
                "effective_route": effective_route_seen,
                "effective_region": effective_region_seen,
                "lancache_detected": lancache_detected_seen,
                "fallback_occurred": fallback_occurred_seen,
                "fallback_reason": fallback_reason_seen,
                "auth_needed": auth_needed_seen,
                "auth_recovery_count": auth_recovery_count_seen,
                "reused_bytes": sum(reused_by_depot.values()) if reused_by_depot else None,
                "verified_bytes": (
                    job_verified_bytes
                    if job_verified_bytes is not None
                    else (sum(verified_by_depot.values()) if verified_by_depot else None)
                ),
            }

        for raw in proc.stdout:
            if not self._is_running:
                flush_flood(force=True)
                flush_skipped(force=True)
                publish_stats()
                return False
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except (json.JSONDecodeError, ValueError) as err:
                logger.debug(f"[OmegaTask] Ignoring non-JSON worker line: {err}")
                continue
            etype = ev.get("type", "")
            self._last_event_at = time.time()
            note_worker_launch_fields(ev)

            if etype == "job_plan":
                if ev.get("total_bytes") is not None:
                    job_planned_total_bytes = max(0, int(ev.get("total_bytes") or 0))
                if ev.get("total_files") is not None:
                    job_planned_files = max(0, int(ev.get("total_files") or 0))
            elif etype == "depot_started":
                did = ev.get("depot_id")
                totals[did] = ev.get("total_bytes", 0) or 0
                completed_by_depot.setdefault(did, 0)
                if ev.get("total_files") is not None:
                    depot_total_files[did] = max(0, int(ev.get("total_files") or 0))
                refresh_phase_detail(f"downloading depot {did}")
                self._emit_progress(
                    f"--- Starting download for depot {did} "
                    f"[Size: {totals[did]} bytes] ---"
                )
            elif etype == "progress":
                did = ev.get("depot_id")
                completed = ev.get("completed_bytes", 0) or 0
                total = ev.get("total_bytes", 0) or totals.get(did, 0)
                ev_wire = ev.get("wire_bytes_total", 0) or 0
                if ev_wire > max_wire_seen:
                    max_wire_seen = int(ev_wire)
                if did is not None:
                    if total > 0 and not totals.get(did):
                        totals[did] = total
                    engine_completed[did] = max(engine_completed.get(did, 0), completed)
                    sync_depot_completed(did)
                    if "verified_bytes" in ev:
                        verified_by_depot[did] = max(
                            verified_by_depot.get(did, 0),
                            int(ev.get("verified_bytes", 0) or 0),
                        )
                    if "hashing_bytes" in ev:
                        # Assign latest, never max: in-flight hashing
                        # legitimately falls to 0 when a probe ends.
                        # Missing field (older worker) leaves 0/absent.
                        hashing_by_depot[did] = int(ev.get("hashing_bytes", 0) or 0)
                    if "reused_bytes" in ev:
                        reused_by_depot[did] = max(
                            reused_by_depot.get(did, 0),
                            int(ev.get("reused_bytes", 0) or 0),
                        )
                    ev_planned = ev.get("planned_wire_bytes", 0) or 0
                    if ev_planned:
                        engine_planned[did] = max(engine_planned.get(did, 0), ev_planned)
                        planned_wire[did] = max(engine_planned[did], fallback_planned.get(did, 0))
                    if "completed_wire_bytes" in ev:
                        seen_useful_wire = True
                        cw_useful = int(ev.get("completed_wire_bytes", 0) or 0)
                        engine_completed_wire[did] = max(engine_completed_wire.get(did, 0), cw_useful)
                    if "planned_files" in ev:
                        engine_planned_files[did] = max(
                            engine_planned_files.get(did, 0),
                            int(ev.get("planned_files", 0) or 0),
                        )
                emit_pct(fallback_total=total)
                sample_speed(
                    max_wire_seen,
                    sum(verified_by_depot.values()),
                    sum(completed_by_depot.values()),
                )
            elif etype == "wire_progress":
                wb = int(ev.get("wire_bytes_total", 0) or 0)
                if wb > max_wire_seen:
                    max_wire_seen = wb
                    sample_speed(wb, sum(verified_by_depot.values()), sum(completed_by_depot.values()))
            elif etype == "phase":
                # Track per-file large local stages so small sibling files finishing
                # do not wipe out an ongoing large-file hashing/planning status.
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                pname = str(ev.get("phase", "") or "").strip()
                active_phases[(did, fname)] = pname
                refresh_phase_detail()
            elif etype == "file_plan":
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                active_phases.pop((did, fname), None)
                if did is not None:
                    if job_planned_total_bytes is None:
                        legacy_plans[did] = legacy_plans.get(did, 0) + 1
                    reused = ev.get("reused_bytes", 0) or 0
                    fallback_completed[did] = fallback_completed.get(did, 0) + reused
                    sync_depot_completed(did)
                    fallback_planned[did] = fallback_planned.get(did, 0) + (
                        ev.get("fetch_wire_bytes", 0) or 0
                    )
                    planned_wire[did] = max(
                        engine_planned.get(did, 0), fallback_planned[did]
                    )
                refresh_phase_detail(f"downloading {fname}" if fname else None)
                emit_pct()
            elif etype == "chunk_completed":
                seen_chunks_completed += 1
                cw = ev.get("wire_bytes_total", 0) or 0
                if cw > max_wire_seen:
                    max_wire_seen = int(cw)
                did = ev.get("depot_id")
                if did is not None:
                    fallback_completed[did] = fallback_completed.get(did, 0) + (
                        ev.get("bytes", 0) or 0
                    )
                    sync_depot_completed(did)
                    if "useful_wire_bytes" in ev:
                        seen_useful_wire = True
                        fallback_completed_wire[did] = fallback_completed_wire.get(did, 0) + int(
                            ev.get("useful_wire_bytes", 0) or 0
                        )
                emit_pct()
                sample_speed(
                    max_wire_seen or self.actual_download_bytes_for_this_job,
                    sum(verified_by_depot.values()),
                    sum(completed_by_depot.values()),
                )
            elif etype == "file_completed":
                seen_files_completed += 1
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                active_phases.pop((did, fname), None)
                refresh_phase_detail(f"downloading depot {did}" if did is not None else None)
                flush_skipped()
                self._emit_progress(f"Completed: {fname}")
            elif etype == "file_skipped":
                seen_files_skipped += 1
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                active_phases.pop((did, fname), None)
                refresh_phase_detail(f"downloading depot {did}" if did is not None else None)
                skipped_count += 1
                skipped_last = fname
                flush_skipped()
            elif etype == "file_removed":
                self._emit_progress(f"Removed stale file: {ev.get('filename', '')}")
            elif etype == "chunk_failed":
                flood_count += 1
                flood_last = redact_diagnostic_text(ev.get("message", ""))
                self._last_error_detail = flood_last
                flush_flood()
            elif etype == "depot_failed":
                did = ev.get("depot_id")
                if did is not None:
                    failed_depots.add(did)
                self._last_error_detail = redact_diagnostic_text(ev.get("message", ""))
                self._emit_progress(
                    f"ERROR: depot {ev.get('depot_id')} failed: {self._last_error_detail}"
                )
            elif etype == "depot_finished":
                flush_skipped(force=True)
                did = ev.get("depot_id")
                b_dl = ev.get("bytes_downloaded", 0) or 0
                if did is not None:
                    completed_depots.add(did)
                    finished_uncompressed[did] = b_dl
                    depot_files_completed[did] = int(ev.get("files_completed", 0) or 0)
                    depot_files_skipped[did] = int(ev.get("files_skipped", 0) or 0)
                self._emit_progress(
                    f"Depot {did} done "
                    f"({ev.get('files_completed', 0)} files)"
                )
            elif etype == "route_resolved":
                eff_r = ev.get("effective_route")
                if eff_r is not None:
                    eff_str = str(eff_r).strip().lower()
                    effective_route_known = True
                    effective_route_seen = eff_str or None
                    if eff_str == "directory":
                        rcell = int(ev.get("requested_cell_id", 0) or 0)
                        effective_region_seen = "auto" if rcell <= 0 else f"cell_{rcell}"
                    elif eff_str:
                        effective_region_seen = "N/A"
                if ev.get("lancache_detected") is not None:
                    lancache_detected_seen = bool(ev.get("lancache_detected"))
                if ev.get("fallback_occurred") is not None:
                    fallback_occurred_seen = bool(ev.get("fallback_occurred"))
                if ev.get("fallback_reason"):
                    fallback_reason_seen = str(ev.get("fallback_reason"))
                if ev.get("auth_needed") is not None:
                    auth_needed_seen = bool(ev.get("auth_needed"))
                if ev.get("auth_recovery_count") is not None:
                    auth_recovery_count_seen = int(ev.get("auth_recovery_count") or 0)
                if fallback_occurred_seen and effective_route_seen:
                    req_r = str(ev.get("requested_route") or requested_route_seen or "lancache")
                    reason_tag = f" ({fallback_reason_seen})" if fallback_reason_seen else ""
                    self.progress.emit(f"[Omega] Switched content route {req_r} -> {effective_route_seen}{reason_tag}")
                publish_stats()
            elif etype == "job_finished":
                flush_flood(force=True)
                flush_skipped(force=True)
                job_finished_seen = True
                job_retries = int(ev.get("retries", 0) or 0)
                job_chunks_fetched = int(ev.get("chunks_fetched", 0) or 0)
                job_wire_bytes = int(ev.get("wire_bytes", 0) or 0)
                if "verified_bytes" in ev and ev.get("verified_bytes") is not None:
                    job_verified_bytes = max(0, int(ev.get("verified_bytes") or 0))
                if "requested_route" in ev and ev.get("requested_route"):
                    requested_route_seen = str(ev["requested_route"]).strip().lower()
                if "effective_route" in ev:
                    effective_route_known = True
                    raw_eff = ev.get("effective_route")
                    if raw_eff is None:
                        effective_route_seen = None
                        effective_region_seen = None
                    else:
                        effective_route_seen = str(raw_eff).strip().lower() or None
                        if effective_route_seen == "directory":
                            rcell = int(ev.get("requested_cell_id", 0) or 0)
                            effective_region_seen = "auto" if rcell <= 0 else f"cell_{rcell}"
                        elif effective_route_seen:
                            effective_region_seen = "N/A"
                if "lancache_detected" in ev and ev.get("lancache_detected") is not None:
                    lancache_detected_seen = bool(ev.get("lancache_detected"))
                if "fallback_occurred" in ev and ev.get("fallback_occurred") is not None:
                    fallback_occurred_seen = bool(ev.get("fallback_occurred"))
                if ev.get("fallback_reason"):
                    fallback_reason_seen = str(ev.get("fallback_reason"))
                if "auth_needed" in ev and ev.get("auth_needed") is not None:
                    auth_needed_seen = bool(ev.get("auth_needed"))
                if "auth_recovery_count" in ev and ev.get("auth_recovery_count") is not None:
                    auth_recovery_count_seen = int(ev.get("auth_recovery_count") or 0)
                self._last_retries = job_retries
                wire_total = job_wire_bytes
                if wire_total > self.actual_download_bytes_for_this_job:
                    self.actual_download_bytes_for_this_job = wire_total
                uncomp_total = sum(finished_uncompressed.values()) or sum(
                    completed_by_depot.values()
                )
                if uncomp_total > 0:
                    self.actual_uncompressed_bytes_for_this_job = uncomp_total
                # Success only counts for the CURRENT worker job: a
                # job_finished naming any other job is a mismatch, never
                # this execution's success.
                finished_job = str(ev.get("job_id") or "")
                current_job = (
                    getattr(self, "_current_worker_job_id", None)
                    or getattr(self, "_omega_worker_job_id", None)
                )
                if not finished_job or not current_job or finished_job != str(current_job):
                    self._worker_job_mismatch = True
                    self._last_error_detail = (
                        f"worker job_finished for '{finished_job or '<missing>'}' does not match "
                        f"current worker job '{current_job}'"
                    )
                    publish_stats()
                    return False
                publish_stats()
                if ev.get("success"):
                    emit_pct(worker_success=True)
                return bool(ev.get("success"))
            elif etype == "job_started":
                if "depots" in ev and ev.get("depots") is not None:
                    try:
                        depots_requested = int(ev["depots"])
                    except (TypeError, ValueError) as dep_err:
                        logger.debug(f"[OmegaTask] Ignoring invalid depots telemetry: {dep_err}")
                route_val = str(ev.get("server_source") or "").strip().lower()
                if route_val:
                    requested_route_seen = route_val
                    if route_val in ("explicit", "lancache"):
                        requested_region_seen = "N/A"
                    elif route_val == "directory":
                        rcell = int(ev.get("requested_cell_id", 0) or 0)
                        requested_region_seen = "auto" if rcell <= 0 else f"cell_{rcell}"
                # Bind this execution's Rust job id for the pending marker.
                if ev.get("job_id"):
                    self._omega_worker_job_id = str(ev["job_id"])
                    self._current_worker_job_id = str(ev["job_id"])
                event_intent = ev.get("intent_id")
                if event_intent:
                    expected_intent = (
                        (self.game_data or {}).get("_omega_intent_id")
                        or ((self.game_data or {}).get("_omega_install_intent") or {}).get("intent_id")
                    )
                    if expected_intent and str(event_intent) != str(expected_intent):
                        self._intent_mismatch = True
                        self._last_error_detail = (
                            f"worker bound intent '{event_intent}' but this job staged "
                            f"intent '{expected_intent}'"
                        )

        flush_flood(force=True)
        flush_skipped(force=True)
        publish_stats()
        return False
