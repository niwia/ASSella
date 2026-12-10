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

logger = logging.getLogger(__name__)


def find_omega_binary() -> Optional[str]:
    """Locate the omega_factor worker binary (deps/ or PATH)."""
    machine = (platform.machine() or "").lower()
    suffix = "-aarch64" if machine in ("aarch64", "arm64") else ""
    names = [f"omega_factor{suffix}"] if suffix else []
    names.append("omega_factor")
    candidates = []
    for name in names:
        candidates.append(resource_path(os.path.join("deps", name)))
    # Module-relative fallback (resource_path keys off sys.argv[0], which
    # is wrong for embedded/test launches): src/core/tasks/ -> src/deps/.
    src_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for name in names:
        candidates.append(os.path.join(src_dir, "deps", name))
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("omega_factor")


def select_depot_download_task(settings=None):
    """Return OmegaDownloadTask when enabled and available, else DownloadDepotsTask."""
    from core.tasks.download_depots_task import DownloadDepotsTask

    try:
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()
        if settings.value("use_omega_factor", False, type=bool):
            if find_omega_binary():
                logger.info(
                    "[OmegaTask] Using omega_factor engine (use_omega_factor on)"
                )
                return OmegaDownloadTask()
            logger.warning(
                "[OmegaTask] use_omega_factor is on but no omega_factor binary found; "
                "falling back to DepotDownloaderMod"
            )
    except Exception as err:
        logger.warning(
            f"[OmegaTask] omega_factor selection failed ({err}); "
            "falling back to DepotDownloaderMod"
        )
    return DownloadDepotsTask()


def _flag_value(cmd, name):
    try:
        idx = cmd.index(name)
        return cmd[idx + 1] if idx + 1 < len(cmd) else None
    except ValueError as err:
        logger.debug("[OmegaTask] flag %s lookup failed cleanly: %s", name, err)
        return None


def _fmt_speed(bps: float) -> str:
    if bps < 1024:
        return f"{bps:.1f} B/s"
    if bps < 1024**2:
        return f"{bps / 1024:.1f} KB/s"
    return f"{bps / (1024**2):.1f} MB/s"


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
            try:
                proc.terminate()
            except OSError as err:
                logger.debug(f"[OmegaTask] Terminating worker on stop failed: {err}")

    def toggle_pause(self, pause: bool):
        if self.process is None or self.process.poll() is not None:
            self.progress.emit(
                "[omega] Cannot pause/resume: no download process running."
            )
            return
        if self._send_cmd({"cmd": "pause" if pause else "resume"}):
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
        self.progress.emit(f"[omega] Starting worker: {' '.join(argv[:2])} …")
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
        return self._read_events()

    # -- main entry ---------------------------------------------------------
    def run(self, game_data, selected_depots, dest_path):
        from core.tasks.download_depots_task import DownloadDepotsTask

        self.game_data = game_data
        self.dest_path = dest_path
        self._terminal_signal_emitted = False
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
                game_data, selected_depots, dest_path, proxy_url=proxy_url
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
        """Consume NDJSON events; return True iff JobFinished(success)."""
        proc = self.process
        assert proc is not None and proc.stdout is not None

        totals: dict = {}          # depot_id -> total_bytes (assembled)
        completed_by_depot: dict = {}  # depot_id -> latest completed_bytes
        finished_uncompressed: dict = {}  # depot_id -> bytes_downloaded
        compressed_totals: dict = {}  # depot_id -> total_compressed_bytes
        planned_wire: dict = {}    # depot_id -> latest planned_wire_bytes
        last_pct = -1
        wire_prev = 0
        wire_time = time.time()
        wire_ema = 0.0
        verified_prev = 0
        last_speed_emit = 0.0
        flood_count = 0
        flood_last = ""
        flood_last_emit = time.time()
        self._last_error_detail = ""

        def flush_flood(force=False):
            nonlocal flood_count, flood_last, flood_last_emit
            if flood_count and (force or time.time() - flood_last_emit >= 5.0):
                self.progress.emit(
                    f"[omega] {flood_count} chunk error(s). Last: {flood_last}"
                )
                flood_count = 0
                flood_last_emit = time.time()

        for raw in proc.stdout:
            if not self._is_running:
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

            if etype == "depot_started":
                did = ev.get("depot_id")
                totals[did] = ev.get("total_bytes", 0) or 0
                completed_by_depot.setdefault(did, 0)
                compressed_totals[did] = ev.get("total_compressed_bytes", 0) or 0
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
                    completed_by_depot[did] = max(completed_by_depot.get(did, 0), completed)
                planned_wire[did] = ev.get("planned_wire_bytes", 0) or 0
                agg_total = sum(totals.values()) or total
                agg_completed = sum(completed_by_depot.values()) if completed_by_depot else completed
                if agg_total > 0:
                    pct = max(0, min(100, int(agg_completed * 100 / agg_total)))
                    if pct > last_pct:
                        last_pct = pct
                        self.progress_percentage.emit(pct)
                # Speed from wire bytes only; verify work reported separately.
                now = time.time()
                wire = ev.get("wire_bytes_total", 0) or 0
                if wire > self.actual_download_bytes_for_this_job:
                    self.actual_download_bytes_for_this_job = wire
                verified = ev.get("verified_bytes", 0) or 0
                if now - last_speed_emit >= 0.5:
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
                    wire_prev = wire
                    verified_prev = verified
                    wire_time = now
                    last_speed_emit = now
            elif etype == "file_completed":
                self.progress.emit(f"Completed: {ev.get('filename', '')}")
            elif etype == "file_skipped":
                self.progress.emit(f"Skipped (up to date): {ev.get('filename', '')}")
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
                wire_total = ev.get("wire_bytes", 0) or 0
                if wire_total > self.actual_download_bytes_for_this_job:
                    self.actual_download_bytes_for_this_job = wire_total
                uncomp_total = sum(finished_uncompressed.values()) or sum(
                    completed_by_depot.values()
                )
                if uncomp_total > 0:
                    self.actual_uncompressed_bytes_for_this_job = uncomp_total
                return bool(ev.get("success"))
            # job_started / file_plan / chunk_completed: counters above only.

        flush_flood(force=True)
        return False
