"""
OmegaDownloadTask
=================
ASSella integration for the omega_factor download engine (Rust successor
to DepotDownloaderMod). Drop-in replacement for DownloadDepotsTask behind
the `use_omega_factor` QSettings toggle:

- Input resolution (depot keys, manifest files/GIDs, sizes, skipped
  depots, stealth proxy setup) is reused verbatim from
  DownloadDepotsTask._prepare_downloads / _setup_stealth_proxy, by parsing
  the DDM argv it builds. This keeps one source of truth for manifest/key
  recovery while the download execution itself moves to omega_factor.
- Execution spawns the static `omega_factor --machine` worker and speaks
  NDJSON events on stdout / JSON control commands on stdin.
- Pause/resume/cancel go through the control channel (no psutil SIGSTOP).
- Speed reporting uses *wire* bytes only (receive-time counted by the
  engine, including failed/duplicate transfers); local SHA-1 verify work
  is reported as its own phase instead of inflating download speed.
"""

import json
import logging
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from utils.helpers import resource_path

from core.download_engine import (
    find_omega_binary as _find_omega_binary,
    select_depot_download_task as _select_depot_download_task,
)

logger = logging.getLogger(__name__)


def find_omega_binary() -> Optional[str]:
    """Locate the omega_factor worker binary (deps/ or PATH)."""
    return _find_omega_binary()


def select_depot_download_task(settings=None):
    """Return OmegaDownloadTask when active and available, else DownloadDepotsTask."""
    return _select_depot_download_task(settings, binary_finder=find_omega_binary)


# Cached `--help` text per worker binary identity (path + mtime + size).
# The intent/resume protocol flags (-intent, -expected-job, -expected-intent,
# -remaining-only) only exist on workers built from the intent-capable
# source; an older bundled binary would reject them as unknown flags. The
# task probes capabilities once per binary before launching and fails
# closed with a rebuild message instead of silently dropping the flags.
_WORKER_HELP_CACHE: dict = {}
_WORKER_PROTOCOL_TOKENS = ("-intent", "-expected-job", "-expected-intent", "-remaining-only")


def _worker_help_text(binary) -> str:
    key = None
    try:
        st = os.stat(binary)
        key = (str(binary), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(binary), None, None)
    if key in _WORKER_HELP_CACHE:
        return _WORKER_HELP_CACHE[key]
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
        logger.debug(f"[OmegaTask] Worker capability probe failed for {binary}: {err}")
        text = ""
    _WORKER_HELP_CACHE[key] = text
    return text


def _worker_missing_capabilities(binary, argv) -> list:
    """Protocol tokens present in ``argv`` that this worker's help lacks."""
    required = [tok for tok in _WORKER_PROTOCOL_TOKENS if tok in argv]
    if not required:
        return []
    help_text = _worker_help_text(binary)
    return [tok for tok in required if tok not in help_text]


def _flag_value(cmd, name):
    # Membership test first: .index() raised (and DEBUG-logged) on every
    # absent flag, spamming ~6 lines per depot for optional flags.
    if name not in cmd:
        return None
    idx = cmd.index(name)
    return cmd[idx + 1] if idx + 1 < len(cmd) else None


def _fmt_speed(bps: float) -> str:
    if bps < 1024:
        return f"{bps:.1f} B/s"
    if bps < 1024**2:
        return f"{bps / 1024:.1f} KB/s"
    return f"{bps / (1024**2):.1f} MB/s"


def _format_heartbeat(ema_bps: float, phase_detail: str) -> str:
    """Speed-label text for event silence (hashing/planning/token stalls).

    Pure helper so the heartbeat format is unit-testable without threads.
    """
    phase = (phase_detail or "working").strip() or "working"
    phase = phase[0].upper() + phase[1:]
    if ema_bps and ema_bps > 1024:
        return f"Speed: {_fmt_speed(ema_bps)} | {phase}..."
    return f"{phase}..."


def _fmt_eta(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s remaining"
    if s < 3600:
        return f"{s // 60}m {s % 60}s remaining"
    return f"{s // 3600}h {(s % 3600) // 60}m remaining"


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
    completed = pyqtSignal()
    error = pyqtSignal(tuple)

    def __init__(self):
        super().__init__()
        self._is_running = True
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
        self._auto_used_n = 0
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
            self.progress.emit(
                "[omega] Cannot pause/resume: no download process running."
            )
            return
        if self._send_cmd({"cmd": "pause" if pause else "resume"}):
            self._is_paused = bool(pause)
            if pause:
                self.speed_update.emit("Paused | waiting to resume...")
                # Heartbeat must not re-emit the identical paused label
                # every tick; it checks/sets this flag instead.
                self._paused_label_emitted = True
            else:
                self._paused_label_emitted = False
            self.progress.emit(
                "Download paused (omega)." if pause else "Download resumed (omega)."
            )
        else:
            self.progress.emit("[omega] Failed to send pause/resume command.")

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
                logger.warning(f"[OmegaTask] Stealth proxy setup failed: {e}")
                if not self._is_running:
                    self._emit_completed()
                    return False, None
                from utils.kuroko import prompt_stealth_fallback

                # Omega fails closed: an unanswered prompt (timeout) is NOT
                # consent to go direct. The legacy DDM task keeps its
                # timeout-proceeds-direct behavior by not passing on_timeout.
                user_action = prompt_stealth_fallback(str(e), on_timeout="cancel")
                if not self._is_running:
                    # Stop pressed while the modal was up: honor it over the
                    # prompt answer (including an explicit Direct click).
                    self._stealth_direct_explicit = False
                    self._emit_completed()
                    return False, None
                if user_action == "retry":
                    self.progress.emit(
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
                    self.progress.emit(
                        "[Warning] Stealth connection failed. Continuing with direct (non-stealth) connection per user request."
                    )
                    return True, None
                self._is_running = False
                self.progress.emit(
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
                logger.warning(f"[OmegaTask] Replacement stealth proxy setup failed: {e}")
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
            user_action = prompt_stealth_fallback(msg, on_timeout="cancel")
            if not self._is_running:
                # Stop pressed while the modal was up: wins over any answer.
                self._stealth_direct_explicit = False
                self._emit_completed()
                return False, None, False
            if user_action == "direct":
                self._stealth_direct_explicit = True
                self.progress.emit(
                    "[Warning] Resuming the previously proxied job directly, "
                    "per your explicit choice."
                )
                return True, None, True
            if user_action == "retry":
                self.progress.emit("Retrying stealth connection (reconnecting/rotating)...")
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
            self.progress.emit(f"ERROR: {cancel_msg}")
            self._emit_error((InterruptedError, cancel_msg, None))
            return False, None, False
        self._emit_completed()
        return False, None, False

    def _run_worker(self, argv, stderr_tail: deque) -> bool:
        """Spawn one omega_factor worker invocation and consume its NDJSON events."""
        self.progress.emit(f"[omega] Starting worker: {' '.join(map(str, argv[:2]))} …")
        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creation_flags,
        )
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
        try:
            return self._read_events()
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)
            self._shutdown_process()
            stderr_thread.join(timeout=1.0)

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
                text = "Paused | waiting to resume..."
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
                text = _format_heartbeat(ema, self._phase_detail)
            prev_wire = wire
            prev_t = now
            if now - self._last_event_at >= 2.0 or self._is_paused:
                try:
                    self.speed_update.emit(text)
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
        self._auto_used_n = 0
        self._stealth_direct_explicit = False
        self._resume_keys_path = None
        self._omega_worker_job_id = None
        self._current_worker_job_id = None
        self._worker_job_mismatch = False
        self._staged_intent_path = None
        self._intent_mismatch = False
        helper = DownloadDepotsTask()
        self._helper = helper
        # Surface helper progress (manifest/key preparation narration).
        try:
            helper.progress.connect(self.progress.emit)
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
                self.progress.emit(f"ERROR: {msg}")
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
            self.progress.emit("Content already complete; finalizing installation locally.")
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
            self.progress.emit(f"ERROR: {msg}")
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
            explicit_direct = False
            if resume_proxy_required:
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
                self.progress.emit(f"ERROR: {err_msg}")
                self._emit_error((InterruptedError, err_msg, None))
                return
            else:
                # Fresh job: shared input resolution via prep.
                commands, skipped_depots, depot_sizes = helper._prepare_downloads(
                    game_data,
                    list(selected_depots),
                    dest_path,
                    proxy_url=proxy_url,
                    require_dotnet=False,
                )
                self.download_dir = helper.download_dir

                if not commands:
                    if skipped_depots:
                        err_msg = (
                            f"Download aborted: Unable to obtain valid manifests for depot(s): {', '.join(skipped_depots)}. "
                            "Please verify the depot ID or manifest ID, or choose another build."
                        )
                        logger.error(f"[OmegaTask] {err_msg}")
                        self.progress.emit(f"ERROR: {err_msg}")
                        self._emit_error((RuntimeError, err_msg, None))
                    else:
                        self.progress.emit("No valid download commands to execute. Task finished.")
                        self._emit_completed()
                    return

                if skipped_depots:
                    err_msg = (
                        f"Download incomplete: {len(skipped_depots)} depot(s) were skipped due to "
                        f"missing or invalid manifests: {', '.join(skipped_depots)}"
                    )
                    logger.error(f"[OmegaTask] {err_msg}")
                    self.progress.emit(f"ERROR: {err_msg}")
                    self._emit_error((RuntimeError, err_msg, None))
                    return

                # Disk-space pre-check (same policy as DownloadDepotsTask.run).
                total_size = sum(depot_sizes)
                self.total_download_size_for_this_job = total_size
                self.actual_download_bytes_for_this_job = 0
                self.actual_uncompressed_bytes_for_this_job = 0
                if total_size > 0:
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
                            self.progress.emit(f"ERROR: {err_msg}")
                            self._emit_error((RuntimeError, err_msg, None))
                            return
                    except Exception as disk_err:
                        logger.debug(f"[OmegaTask] Disk-space pre-check skipped: {disk_err}")

                keys_path = self._extract_keys_path(commands)
                # Publish VALIDATED manifests to the ONE durable cache
                # BEFORE prep cleanup deletes the per-attempt workspace.
                self._snapshot_manifests_durable(commands=commands)
                # Stage the full installation intent outside the install
                # BEFORE the first worker launch; Rust validates + persists
                # + binds it under its lease before mutating content.
                intent, staged_intent_path = self._stage_intent_before_launch(
                    game_data, selected_depots, commands, proxy_url,
                    is_resume=False,
                )
                argv = self._build_argv(
                    binary, game_data, commands, proxy_url, settings,
                    intent_path=staged_intent_path,
                )
            # Capability gate: never hand protocol flags to a worker that
            # predates them (it would reject the launch as unknown flags
            # after prep already ran). Fail closed before spawning.
            missing_caps = _worker_missing_capabilities(binary, argv)
            if missing_caps:
                err_msg = (
                    f"omega_factor worker at {binary} predates the install-intent/resume "
                    f"protocol (missing {', '.join(missing_caps)} in --help); refusing to "
                    "launch with flags it would reject. Rebuild the bundled worker with "
                    "scripts/build-omega.sh (CARGO_NET_OFFLINE=true bash scripts/build-omega.sh)."
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self.progress.emit(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            rotations = 0
            cumulative_wire_bytes = 0
            while True:
                stderr_tail.clear()
                finished_ok = self._run_worker(argv, stderr_tail)
                cumulative_wire_bytes += self.actual_download_bytes_for_this_job
                self.actual_download_bytes_for_this_job = cumulative_wire_bytes
                if finished_ok:
                    break
                if not self._is_running:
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
                    self.progress.emit(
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
                    )
                    continue

                parts = []
                if detail:
                    parts.append(detail)
                tail = "\n".join(list(stderr_tail)[-5:]).strip()
                if tail:
                    parts.append(f"Worker output:\n{tail}")
                full_detail = (
                    "\n".join(parts)
                    or "omega_factor exited without completing the job"
                )
                self.progress.emit(f"ERROR: {full_detail}")
                self._emit_error((RuntimeError, full_detail, None))
                return

            if getattr(self, "_worker_job_mismatch", False):
                err_msg = (
                    "omega_factor reported completion for a different worker job than the "
                    f"current execution ({getattr(self, '_last_error_detail', '')}); refusing to finalize"
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self.progress.emit(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

            if getattr(self, "_intent_mismatch", False):
                err_msg = (
                    "omega_factor bound a different install intent than this job staged "
                    f"({getattr(self, '_last_error_detail', '')}); refusing to finalize"
                )
                logger.error(f"[OmegaTask] {err_msg}")
                self.progress.emit(f"ERROR: {err_msg}")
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
                self.progress.emit(f"ERROR: {err_msg}")
                self._emit_error((RuntimeError, err_msg, None))
                return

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

            self._learn_auto_tune(settings, retries=getattr(self, "_last_retries", 0))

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
            self.progress.emit(msg)
            self._emit_error((type(e), str(e), None))
        except Exception as e:
            logger.exception("[OmegaTask] download task failed")
            self.progress.emit(f"An unexpected error occurred during download: {e}")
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
        overrides: Dict[str, str] = {}
        missing: list = []
        for entry in spec_entries or []:
            did = str(entry.get("depot_id") or "")
            gid = str(entry.get("manifest_id") or "").strip()
            target = str(entry.get("manifest_path") or "")
            if target and os.path.isfile(target) and os.path.getsize(target) > 0:
                continue
            if not did or not gid or gid == "0":
                missing.append(did)
                continue
            fname = f"{did}_{gid}.manifest"
            found = None
            for cand_dir in self._durable_manifest_dirs():
                cand = os.path.join(cand_dir, fname)
                if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                    found = cand
                    break
            if found:
                overrides[did] = found
            else:
                missing.append(did)
        return overrides, missing

    def _snapshot_manifests_durable(self, commands=None, spec_entries=None, overrides=None) -> None:
        """Publish VALIDATED manifests to the ONE durable cache atomically.

        Destination is only ``<base>/manifests/<depot>_<gid>.manifest``
        (tmp-in-dir + replace). Prep's per-attempt workspace is the
        source; the shared legacy temp dir is read-only input, never a
        publish target here.
        """
        pairs = []
        for cmd in commands or []:
            mf = _flag_value(cmd, "-manifestfile")
            depot = _flag_value(cmd, "-depot")
            gid = _flag_value(cmd, "-manifest")
            if mf and depot:
                if not gid or str(gid) == "0":
                    bits = Path(str(mf)).stem.split("_")
                    gid = bits[1] if len(bits) == 2 and bits[1].isdigit() else gid
                if gid and str(gid) != "0":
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
            from utils.manifest_resolver import is_valid_manifest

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
                if not is_valid_manifest(mf):
                    logger.debug(f"[OmegaTask] Skipping snapshot of invalid manifest {mf}")
                    continue
                tmp = dest_dir / f".{dest.name}.tmp.{os.getpid()}"
                shutil.copyfile(mf, tmp)
                os.replace(tmp, dest)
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

    def _stage_intent_before_launch(self, game_data, selected_depots, commands, proxy_url, *, is_resume):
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
        cmd_manifests: Dict[str, str] = {}
        for cmd in commands or []:
            depot = _flag_value(cmd, "-depot")
            gid = _flag_value(cmd, "-manifest")
            if depot and gid and str(gid) not in ("0", ""):
                cmd_manifests[str(depot)] = str(gid)
        merged: Dict[str, str] = {
            str(k): str(v) for k, v in (game_data.get("manifests") or {}).items() if v
        }
        merged.update(cmd_manifests)
        intent = build_install_intent(
            game_data,
            selected_depots,
            manifests=merged,
            proxy_required=bool(proxy_url),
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
    def _extract_keys_path(commands):
        for cmd in commands:
            val = _flag_value(cmd, "-depotkeys")
            if val:
                return val
        return None

    def _learn_auto_tune(self, settings, retries=0):
        """Feed real wire throughput into ASSella's shared auto-tune table.

        Mirrors DownloadDepotsTask: only download-phase wire bytes count
        (first->last wire movement, excluding hashing/planning/validate
        time), and small samples hold N instead of training.
        """
        try:
            from utils import auto_tune as _auto_tune

            if not _auto_tune.is_auto_enabled(settings, "auto_max_downloads"):
                return
            wire = self.actual_download_bytes_for_this_job
            start = getattr(self, "_first_wire_at", 0.0) or 0.0
            end = getattr(self, "_last_wire_at", 0.0) or 0.0
            secs = max(end - start, 0.0)
            if not wire or not _auto_tune.should_learn(wire, secs):
                return
            cap = _auto_tune.get_cap(settings, "max_downloads", 8)
            used_n = getattr(self, "_auto_used_n", 0) or cap
            speed_bps = wire / secs
            next_n = _auto_tune.record_result(
                settings,
                "auto_tune_best",
                used_n,
                float(speed_bps),
                cap,
                int(retries or 0),
                dest_path=self.download_dir,
            )
            self.progress.emit(
                f"Auto-tune: @ {_auto_tune.format_speed(speed_bps)} "
                f"with {used_n} chunks → next: {next_n} (cap {cap})."
            )
        except Exception as err:
            logger.debug(f"[OmegaTask] Auto-tune learn skipped: {err}")

    def _build_resume_argv(
        self, binary, keys_path, proxy_url, allow_direct_resume=False, resume_dir=None,
        expected_job_id=None, expected_intent_id=None, recover_incomplete=False,
        manifest_overrides=None,
    ):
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
        return argv

    def _build_argv(self, binary, game_data, commands, proxy_url, settings, intent_path=None, allow_direct_resume=False):
        appid = str(game_data.get("appid", ""))
        argv = [binary, "--machine", "-app", appid]
        depot_triples = []
        keys_path = None
        max_downloads = None
        filelist = None
        cellid = None
        validate = False
        use_lancache = False
        for cmd in commands:
            depot = _flag_value(cmd, "-depot")
            manifest = _flag_value(cmd, "-manifest")
            manifestfile = _flag_value(cmd, "-manifestfile")
            if depot is not None or manifestfile is not None or manifest is not None:
                depot_triples.append((depot, manifest, manifestfile))
            keys_path = keys_path or _flag_value(cmd, "-depotkeys")
            max_downloads = max_downloads or _flag_value(cmd, "-max-downloads")
            filelist = filelist or _flag_value(cmd, "-filelist")
            cellid = cellid or _flag_value(cmd, "-cellid")
            if "-validate" in cmd:
                validate = True
            if "-use-lancache" in cmd:
                use_lancache = True
        any_manifest = any(m is not None for _, m, _ in depot_triples)
        for depot, manifest, manifestfile in depot_triples:
            if depot is not None:
                argv += ["-depot", depot]
            if any_manifest:
                # Preserve strict positional alignment with -depot (`0` = auto-infer GID).
                argv += ["-manifest", manifest if manifest is not None else "0"]
            if manifestfile is not None:
                argv += ["-manifestfile", manifestfile]
        if keys_path:
            argv += ["-depotkeys", keys_path]
        argv += ["-dir", self.download_dir]
        if cellid:
            argv += ["-cellid", str(cellid)]
        if max_downloads:
            argv += ["-max-downloads", max_downloads]
            try:
                self._auto_used_n = int(max_downloads)
            except (TypeError, ValueError):
                self._auto_used_n = 0
        try:
            from utils import auto_tune as _auto_tune

            if _auto_tune.is_auto_enabled(settings, "auto_max_downloads"):
                argv.append("-auto-downloads")
        except Exception as err:
            logger.debug(f"[OmegaTask] auto_max_downloads check skipped: {err}")
        if validate:
            argv.append("-validate")
        if filelist:
            argv += ["-filelist", filelist]
        for _cdn in (game_data.get("cdn_servers") or game_data.get("_omega_cdn_servers") or []):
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
        proc = self.process
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError as err:
            logger.debug(f"[OmegaTask] Closing worker stdin failed: {err}")
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError) as err:
                logger.debug(f"[OmegaTask] Graceful worker terminate failed ({err}); killing")
                try:
                    proc.kill()
                except OSError as kill_err:
                    logger.debug(f"[OmegaTask] Worker kill failed: {kill_err}")
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError as err:
                logger.debug(f"[OmegaTask] Closing worker stream failed: {err}")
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
        finished_uncompressed: dict = {}  # depot_id -> bytes_downloaded
        compressed_totals: dict = {}   # depot_id -> total_compressed_bytes
        engine_planned: dict = {}      # depot_id -> authoritative Progress planned_wire_bytes
        fallback_planned: dict = {}    # depot_id -> summed FilePlan fetch_wire_bytes
        planned_wire: dict = {}        # depot_id -> max(engine_planned, fallback_planned)
        active_phases: dict = {}       # (depot_id, filename) -> active large-file phase
        last_pct = self._highest_pct_emitted
        wire_prev = 0
        wire_time = time.time()
        wire_ema = 0.0
        verified_prev = 0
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
                self.progress.emit(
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
                self.progress.emit(
                    f"[omega] {skipped_count} file(s) skipped (up to date). "
                    f"Last: {skipped_last}"
                )
                skipped_count = 0
                skipped_last_emit = time.time()

        def emit_pct(fallback_total=0):
            nonlocal last_pct
            agg_total = sum(totals.values()) or fallback_total
            # 0% would only restate the bar's initial state (TaskManager
            # resets it at job start); emit from the first real byte on.
            if agg_total > 0 and sum(completed_by_depot.values()) > 0:
                pct = max(
                    0,
                    min(100, int(sum(completed_by_depot.values()) * 100 / agg_total)),
                )
                if pct > last_pct:
                    last_pct = pct
                    self._highest_pct_emitted = pct
                    self.progress_percentage.emit(pct)

        def sample_speed(wire, verified):
            # Speed from wire bytes only; verify work reported separately.
            nonlocal wire_prev, wire_time, wire_ema, verified_prev, last_speed_emit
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
            denom = max(
                sum(compressed_totals.values()),
                sum(planned_wire.values()),
            )
            if wire_ema > 1024 and denom > 0:
                eta = _fmt_eta(max(denom - wire, 0) / wire_ema)
                self.speed_update.emit(
                    f"Speed: {_fmt_speed(wire_ema)} | ETA: {eta}"
                )
            elif verified > verified_prev:
                self.speed_update.emit(
                    "Validating local files... | ETA: Calculating..."
                )
            self._wire_ema_bps = wire_ema
            wire_prev = wire
            verified_prev = verified
            wire_time = now
            last_speed_emit = now

        for raw in proc.stdout:
            if not self._is_running:
                flush_flood(force=True)
                flush_skipped(force=True)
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

            if etype == "depot_started":
                did = ev.get("depot_id")
                totals[did] = ev.get("total_bytes", 0) or 0
                completed_by_depot.setdefault(did, 0)
                compressed_totals[did] = ev.get("total_compressed_bytes", 0) or 0
                refresh_phase_detail(f"downloading depot {did}")
                self.progress.emit(
                    f"--- Starting download for depot {did} "
                    f"[Size: {totals[did]} bytes] ---"
                )
            elif etype == "progress":
                did = ev.get("depot_id")
                completed = ev.get("completed_bytes", 0) or 0
                total = ev.get("total_bytes", 0) or totals.get(did, 0)
                if did is not None:
                    if total > 0 and not totals.get(did):
                        totals[did] = total
                    engine_completed[did] = max(engine_completed.get(did, 0), completed)
                    sync_depot_completed(did)
                    verified_by_depot[did] = ev.get("verified_bytes", 0) or 0
                    ev_planned = ev.get("planned_wire_bytes", 0) or 0
                    if ev_planned:
                        engine_planned[did] = max(engine_planned.get(did, 0), ev_planned)
                        planned_wire[did] = max(engine_planned[did], fallback_planned.get(did, 0))
                emit_pct(fallback_total=total)
                sample_speed(
                    ev.get("wire_bytes_total", 0) or 0,
                    sum(verified_by_depot.values()),
                )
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
                did = ev.get("depot_id")
                if did is not None:
                    fallback_completed[did] = fallback_completed.get(did, 0) + (
                        ev.get("bytes", 0) or 0
                    )
                    sync_depot_completed(did)
                emit_pct()
                sample_speed(
                    ev.get("wire_bytes_total", 0)
                    or self.actual_download_bytes_for_this_job,
                    sum(verified_by_depot.values()),
                )
            elif etype == "file_completed":
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                active_phases.pop((did, fname), None)
                refresh_phase_detail(f"downloading depot {did}" if did is not None else None)
                flush_skipped()
                self.progress.emit(f"Completed: {fname}")
            elif etype == "file_skipped":
                did = ev.get("depot_id")
                fname = str(ev.get("filename", "") or "")
                active_phases.pop((did, fname), None)
                refresh_phase_detail(f"downloading depot {did}" if did is not None else None)
                skipped_count += 1
                skipped_last = fname
                flush_skipped()
            elif etype == "file_removed":
                self.progress.emit(f"Removed stale file: {ev.get('filename', '')}")
            elif etype == "chunk_failed":
                flood_count += 1
                flood_last = str(ev.get("message", ""))
                self._last_error_detail = flood_last
                flush_flood()
            elif etype == "depot_failed":
                self._last_error_detail = str(ev.get("message", ""))
                self.progress.emit(
                    f"ERROR: depot {ev.get('depot_id')} failed: {self._last_error_detail}"
                )
            elif etype == "depot_finished":
                flush_skipped(force=True)
                did = ev.get("depot_id")
                b_dl = ev.get("bytes_downloaded", 0) or 0
                if did is not None:
                    finished_uncompressed[did] = b_dl
                self.progress.emit(
                    f"Depot {did} done "
                    f"({ev.get('files_completed', 0)} files)"
                )
            elif etype == "job_finished":
                flush_flood(force=True)
                flush_skipped(force=True)
                self._last_retries = ev.get("retries", 0) or 0
                wire_total = ev.get("wire_bytes", 0) or 0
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
                    return False
                return bool(ev.get("success"))
            elif etype == "job_started":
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
        return False
