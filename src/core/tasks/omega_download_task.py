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
import threading
import time
from collections import deque
from typing import Optional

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
        while self._is_running:
            try:
                return True, helper._setup_stealth_proxy(
                    settings, failover_from=failover_from
                )
            except Exception as e:
                logger.warning(f"[OmegaTask] Stealth proxy setup failed: {e}")
                if not self._is_running:
                    self._emit_completed()
                    return False, None
                from utils.kuroko import prompt_stealth_fallback

                user_action = prompt_stealth_fallback(str(e))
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
        helper = DownloadDepotsTask()
        self._helper = helper
        # Surface helper progress (manifest/key preparation narration).
        try:
            helper.progress.connect(self.progress.emit)
        except (TypeError, RuntimeError) as err:
            logger.debug(f"[OmegaTask] Helper progress signal connect skipped: {err}")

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

            ok, proxy_url = self._acquire_stealth_proxy(helper, settings)
            if not ok:
                return

            # Shared input resolution: keys file, manifest files/GIDs,
            # sizes, skipped depots — identical to the DDM path.
            commands, skipped_depots, depot_sizes = helper._prepare_downloads(
                game_data,
                selected_depots,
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
            argv = self._build_argv(binary, game_data, commands, proxy_url, settings)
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
                    argv = self._build_resume_argv(binary, keys_path, proxy_url)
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

    def _build_resume_argv(self, binary, keys_path, proxy_url):
        argv = [binary, "resume", "--machine", "-dir", self.download_dir]
        if keys_path:
            argv += ["-depotkeys", keys_path]
        if proxy_url:
            argv += ["-proxy", str(proxy_url)]
        return argv

    def _build_argv(self, binary, game_data, commands, proxy_url, settings):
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
        if proxy_url:
            argv += ["-proxy", str(proxy_url)]
        elif use_lancache:
            argv.append("-use-lancache")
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
                return bool(ev.get("success"))
            # job_started: informational only.

        flush_flood(force=True)
        flush_skipped(force=True)
        return False
