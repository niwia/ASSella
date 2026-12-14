#!/usr/bin/env python3
"""Hermetic regression tests for Stage 1 worker & job download diagnostics."""

import atexit
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock, patch

_TEST_ROOT = tempfile.mkdtemp(prefix="omega-diag-env-")
atexit.register(lambda: shutil.rmtree(_TEST_ROOT, ignore_errors=True))
_TEST_HOME = Path(_TEST_ROOT) / "home"
(_TEST_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_TEST_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_TEST_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_TEST_HOME)
os.environ["XDG_DATA_HOME"] = str(_TEST_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_TEST_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_TEST_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _write_fake_worker(script_path: Path, body: str) -> None:
    script_path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    os.chmod(script_path, os.stat(script_path).st_mode | stat.S_IEXEC)


def _make_manifest_bytes(depot_id: int, manifest_id: int) -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)

    mapping = _varint((1 << 3) | 2) + _varint(len(b"bin/game.exe")) + b"bin/game.exe" + _varint((2 << 3) | 0) + b"\x00"
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = _varint((1 << 3) | 0) + _varint(int(depot_id)) + _varint((2 << 3) | 0) + _varint(int(manifest_id))
    return (
        b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload
        + b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class TestOmegaDiagnostics(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        self.repo_root = Path(__file__).resolve().parent.parent
        self.tmp = tempfile.mkdtemp(prefix="omega-diag-")
        orig_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(lambda: os.chdir(orig_cwd))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_quoted_secrets_are_removed_from_warnings_and_summaries(self):
        from core.tasks.omega_download_task import emit_nonfatal_omega_warnings, format_omega_summary

        for field in ('token="syntheticSecret"', "password='a syntheticSecret'", '{"access_token":"syntheticSecret"}'):
            with self.assertLogs("omega.test", level="WARNING") as logs:
                emit_nonfatal_omega_warnings([f"warning: {field}"], logging.getLogger("omega.test"))
            self.assertNotIn("syntheticSecret", logs.output[0])
            self.assertNotIn("syntheticSecret", format_omega_summary({"requested_route": field}))

    def test_success_summary_and_nonfatal_warning_redaction(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        secret_key = "a1b2c3d4e5f60718" * 4
        secret_proxy = "socks5h://alice:s3cretpass@10.9.8.7:1080"
        worker = Path(self.tmp) / "fake_worker_ok.py"
        _write_fake_worker(
            worker,
            f"""
import json, sys
print("omega_factor: pruning deferred: legacy depots [99] key={secret_key} proxy={secret_proxy} url=https://cdn.example/x?__token__=tok123", file=sys.stderr, flush=True)
print("warning: token=syntheticSecret Authorization: Basic c3ludGhldGljOnBhc3M= Authorization: Bearer tokBearer123 cookie=sess_xyz", file=sys.stderr, flush=True)
events = [
    {{"type": "job_started", "job_id": "j-ok", "depots": 2, "speed_limit_bps": 1048576, "requested_cell_id": 141, "server_source": "directory"}},
    {{"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 600, "total_files": 2}},
    {{"type": "progress", "depot_id": 481, "completed_bytes": 1000, "total_bytes": 1000, "wire_bytes_total": 500, "verified_bytes": 100, "reused_bytes": 400, "planned_wire_bytes": 500, "speed_limit_bps": 1048576, "current_concurrency": 4}},
    {{"type": "depot_finished", "depot_id": 481, "files_completed": 2, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 500}},
    {{"type": "depot_started", "depot_id": 482, "manifest_id": 888, "total_bytes": 500, "total_compressed_bytes": 300, "total_files": 1}},
    {{"type": "progress", "depot_id": 482, "completed_bytes": 500, "total_bytes": 500, "wire_bytes_total": 750, "verified_bytes": 0, "reused_bytes": 0, "planned_wire_bytes": 250, "speed_limit_bps": 1048576, "current_concurrency": 4}},
    {{"type": "depot_finished", "depot_id": 482, "files_completed": 0, "files_skipped": 1, "files_removed": 0, "bytes_downloaded": 250}},
    {{"type": "job_finished", "job_id": "j-ok", "success": True, "wire_bytes": 750, "chunks_fetched": 3, "retries": 1}},
]
for ev in events:
    print(json.dumps(ev), flush=True)
""",
        )

        task = OmegaDownloadTask()
        task.game_data = {"appid": "480"}
        task._current_worker_job_id = "j-ok"
        task._speed_limit_bps = 1048576
        stderr_tail = deque(maxlen=50)

        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm:
            ok = task._run_worker([sys.executable, str(worker)], stderr_tail)

        self.assertTrue(ok)
        joined = "\n".join(cm.output)
        self.assertIn("[OmegaSummary]", joined)
        self.assertIn("engine=omega_factor", joined)
        self.assertIn("appid=480", joined)
        self.assertIn("worker_outcome=success", joined)
        self.assertIn("depots=2/2", joined)
        self.assertIn("files_completed=2", joined)
        self.assertIn("files_skipped=1", joined)
        self.assertIn("wire_bytes=750", joined)
        self.assertIn("chunks_fetched=3", joined)
        self.assertIn("retries=1", joined)
        self.assertIn("speed_limit=1048576B/s", joined)
        self.assertIn("requested_route=directory", joined)
        self.assertIn("requested_region=cell_141", joined)
        self.assertIn("reused_bytes=400", joined)
        self.assertIn("verified_bytes=100", joined)
        self.assertIn("[OmegaWarning]", joined)
        self.assertIn("pruning deferred", joined)
        self.assertNotIn(secret_key, joined)
        self.assertNotIn("s3cretpass", joined)
        self.assertNotIn("tok123", joined)
        self.assertNotIn("syntheticSecret", joined)
        self.assertNotIn("c3ludGhldGljOnBhc3M=", joined)
        self.assertNotIn("tokBearer123", joined)
        self.assertNotIn("sess_xyz", joined)

        # Worker-supplied strings in summary stats must strip newlines and redact secrets.
        from core.tasks.omega_download_task import format_omega_summary

        sanitized = format_omega_summary({
            "engine": "omega_factor\nFAKE_ENGINE",
            "appid": "480\npassword=leakpw",
            "requested_route": "directory\ntoken=leakTok",
            "requested_region": "cell_1\rAuthorization: Basic leakBasic",
        })
        self.assertNotIn("\n", sanitized)
        self.assertNotIn("\r", sanitized)
        for leaked in ("leakpw", "leakTok", "leakBasic"):
            self.assertNotIn(leaked, sanitized)

    def test_failed_and_abnormal_exit_and_local_verify_summaries(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        # 1. Local-only verification (0 wire bytes, positive verified bytes)
        worker_verify = Path(self.tmp) / "fake_verify.py"
        _write_fake_worker(
            worker_verify,
            """
import json
for ev in [
    {"type": "job_started", "job_id": "j-ver", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "lancache"},
    {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 50000, "total_compressed_bytes": 0, "total_files": 5},
    {"type": "progress", "depot_id": 481, "completed_bytes": 50000, "total_bytes": 50000, "wire_bytes_total": 0, "verified_bytes": 50000, "reused_bytes": 0},
    {"type": "depot_finished", "depot_id": 481, "files_completed": 0, "files_skipped": 5, "files_removed": 0, "bytes_downloaded": 0},
    {"type": "job_finished", "job_id": "j-ver", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
]:
    print(json.dumps(ev), flush=True)
""",
        )
        t_ver = OmegaDownloadTask()
        t_ver.game_data = {"appid": "480"}
        t_ver._current_worker_job_id = "j-ver"
        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_ver:
            self.assertTrue(t_ver._run_worker([sys.executable, str(worker_verify)], deque(maxlen=50)))
        out_ver = "\n".join(cm_ver.output)
        self.assertIn("wire_bytes=0", out_ver)
        self.assertNotIn("local_verify", out_ver)
        self.assertIn("verified_bytes=50000", out_ver)
        self.assertIn("requested_route=lancache", out_ver)
        self.assertIn("requested_region=N/A", out_ver)

        # 2. Failed worker (clean job_finished success=False) + token/auth redaction
        worker_fail = Path(self.tmp) / "fake_fail.py"
        _write_fake_worker(
            worker_fail,
            """
import json, sys
print("stderr_detail token=syntheticSecret Authorization: Basic syntheticBasic", file=sys.stderr, flush=True)
for ev in [
    {"type": "job_started", "job_id": "j-fail", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "directory"},
    {"type": "depot_failed", "depot_id": 481, "message": "403 forbidden Authorization: Bearer syntheticBearer __token__=qsSecret"},
    {"type": "job_finished", "job_id": "j-fail", "success": False, "wire_bytes": 120, "chunks_fetched": 1, "retries": 2},
]:
    print(json.dumps(ev), flush=True)
""",
        )
        t_fail = OmegaDownloadTask()
        t_fail.game_data = {"appid": "480"}
        t_fail._current_worker_job_id = "j-fail"
        prog_msgs = []
        t_fail.progress.connect(prog_msgs.append)
        stderr_fail = deque(maxlen=50)
        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_fail:
            self.assertFalse(t_fail._run_worker([sys.executable, str(worker_fail)], stderr_fail))
        out_fail = "\n".join(cm_fail.output)
        self.assertIn("worker_outcome=failed", out_fail)
        self.assertIn("depots=0/1", out_fail)
        self.assertIn("wire_bytes=120", out_fail)
        self.assertIn("retries=2", out_fail)
        all_fail_text = out_fail + "\n" + "\n".join(prog_msgs) + "\n" + t_fail._last_error_detail
        for secret in ("syntheticSecret", "syntheticBasic", "syntheticBearer", "qsSecret"):
            self.assertNotIn(secret, all_fail_text)

        # 3. Abnormal exit without job_finished
        worker_crash = Path(self.tmp) / "fake_crash.py"
        _write_fake_worker(
            worker_crash,
            """
import json, sys
print(json.dumps({"type": "job_started", "job_id": "j-crash", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "directory"}), flush=True)
sys.exit(9)
""",
        )
        t_crash = OmegaDownloadTask()
        t_crash.game_data = {"appid": "480"}
        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_crash:
            self.assertFalse(t_crash._run_worker([sys.executable, str(worker_crash)], deque(maxlen=50)))
        out_crash = "\n".join(cm_crash.output)
        self.assertIn("worker_outcome=failed", out_crash)
        self.assertIn("chunks_fetched=unavailable", out_crash)
        self.assertIn("retries=unavailable", out_crash)

    def test_multiple_attempts_accumulate_without_double_counting(self):
        import core.tasks.omega_download_task as omega_mod
        from core.tasks.download_depots_task import DownloadDepotsTask
        from core.tasks.omega_download_task import OmegaDownloadTask
        from core.tasks.prepared_download import PreparedDepot, PreparedDownload

        worker_rot = Path(self.tmp) / "fake_rot.py"
        counter_file = Path(self.tmp) / "rot_count.txt"
        _write_fake_worker(
            worker_rot,
            f"""
import json, os, sys
from pathlib import Path
cf = Path({str(counter_file)!r})
n = int(cf.read_text()) + 1 if cf.exists() else 1
cf.write_text(str(n))
if n == 1:
    for ev in [
        {{"type": "job_started", "job_id": "j-r1", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "directory"}},
        {{"type": "progress", "depot_id": 481, "completed_bytes": 600, "total_bytes": 1000, "wire_bytes_total": 600}},
        {{"type": "depot_failed", "depot_id": 481, "message": "socks5 connection reset"}},
        {{"type": "job_finished", "job_id": "j-r1", "success": False, "wire_bytes": 600, "chunks_fetched": 2, "retries": 1}},
    ]:
        print(json.dumps(ev), flush=True)
    sys.exit(2)
else:
    for ev in [
        {{"type": "job_started", "job_id": "j-r2", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "directory"}},
        {{"type": "progress", "depot_id": 481, "completed_bytes": 1000, "total_bytes": 1000, "wire_bytes_total": 400}},
        {{"type": "depot_finished", "depot_id": 481, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 400}},
        {{"type": "job_finished", "job_id": "j-r2", "success": True, "wire_bytes": 400, "chunks_fetched": 1, "retries": 0}},
    ]:
        print(json.dumps(ev), flush=True)
""",
        )

        lib = Path(self.tmp) / "rot_lib"
        game_dir = lib / "steamapps" / "common" / "Spacewar"
        game_dir.mkdir(parents=True)
        mf = Path(self.tmp) / "481_999.manifest"
        mf.write_bytes(_make_manifest_bytes(481, 999))
        keys = Path(self.tmp) / "keys.txt"
        keys.write_text("481;" + ("ab" * 32) + "\n")

        prep = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_id="999",
                    manifest_file_path=str(mf),
                    depot_keys_path=str(keys),
                    download_dir=str(game_dir),
                    size=1000,
                ),
            ),
            app_id="480",
            download_dir=str(game_dir),
        )
        fake_settings = MagicMock()
        fake_settings.value.side_effect = lambda k, default=None, **kw: (
            True if k == "enable_stealth_proxy" else default
        )

        task = OmegaDownloadTask()
        completed = []
        task.completed.connect(lambda: completed.append(1))
        proxies = ["socks5h://u1:p1@127.0.0.1:1080", "socks5h://u2:p2@127.0.0.1:1081"]

        def fake_acquire(self_t, helper, settings, failover_from=None):
            return True, proxies.pop(0)

        with patch.object(omega_mod, "find_omega_binary", return_value=str(worker_rot)), \
             patch.object(omega_mod, "_worker_missing_capabilities", return_value=[]), \
             patch.object(omega_mod, "get_download_speed_limit_bps", return_value=0), \
             patch.object(DownloadDepotsTask, "_prepare_downloads", return_value=prep), \
             patch.object(DownloadDepotsTask, "_cleanup_temp_files", return_value=None), \
             patch.object(DownloadDepotsTask, "_cleanup_stealth_proxy", return_value=None), \
             patch.object(OmegaDownloadTask, "_acquire_stealth_proxy", fake_acquire), \
             patch("utils.settings.get_settings", return_value=fake_settings), \
             patch("utils.helpers.get_base_path", return_value=Path(self.tmp) / "base_rot"):
            with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_rot:
                task.run(
                    {"appid": "480", "game_name": "Spacewar", "installdir": "Spacewar", "manifests": {"481": "999"}},
                    ["481"],
                    str(lib),
                )

        self.assertEqual(completed, [1])
        self.assertEqual(task.download_dir, str(game_dir))
        self.assertTrue((game_dir / ".omega" / "pending-finalization.json").is_file())
        self.assertFalse((self.repo_root / ".omega").exists())
        self.assertEqual(task.actual_download_bytes_for_this_job, 1000)
        joined = "\n".join(cm_rot.output)
        self.assertIn("attempt=1 worker_outcome=failed", joined)
        self.assertIn("attempt=2 worker_outcome=success", joined)
        self.assertIn("cumulative_wire_bytes=1000", joined)
        self.assertIn("cumulative_chunks=3", joined)
        self.assertIn("cumulative_retries=1", joined)
        self.assertIn("finalization=pending", joined)
        self.assertNotIn("p1", joined)
        self.assertNotIn("p2", joined)

    def test_workshop_summary_reports_effective_speed_limit_and_redacts_errors(self):
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        task = DownloadWorkshopTask()
        logs, errors, completed = [], [], []
        task.progress.connect(logs.append)
        task.error.connect(errors.append)
        task.completed.connect(lambda: completed.append(1))

        lines = [
            json.dumps({
                "type": "job_started",
                "job_id": "ws-1",
                "depots": 1,
                "speed_limit_bps": 500_000,
                "requested_cell_id": 141,
                "server_source": "directory",
            }) + "\n",
            json.dumps({
                "type": "depot_failed",
                "depot_id": 480,
                "message": "token=syntheticWsSecret Authorization: Basic syntheticWsBasic",
            }) + "\n",
            json.dumps({
                "type": "job_finished",
                "job_id": "ws-1",
                "success": False,
                "wire_bytes": 0,
                "chunks_fetched": 0,
                "retries": 1,
            }) + "\n",
        ]
        proc = MagicMock()
        proc.stdout = iter(lines)
        proc.returncode = 1
        proc.poll.return_value = 1
        proc.stdin = MagicMock()

        fs = MagicMock()
        fs.value.side_effect = lambda k, default=None, **kw: {
            "download_engine": "omega_factor",
            "download_speed_limit_mbps": 0.5,
            "download_cell_id": 141,
        }.get(k, default)

        out_dir = Path(self.tmp) / "ws_out"
        out_dir.mkdir()
        mf_path = Path(self.tmp) / "480_999.manifest"
        mf_path.write_bytes(_make_manifest_bytes(480, 999))

        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs), \
             patch("core.download_engine.resolve_active_omega_binary", return_value="/bin/omega_factor"), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("utils.kuroko.prompt_stealth_fallback", return_value="cancel"), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=proc), \
             patch.object(
                 task,
                 "fetch_manifest",
                 return_value={
                     "appid": "480",
                     "manifest_id": "999",
                     "depot_key": "ab" * 32,
                     "manifest_path": str(mf_path),
                 },
             ), \
             patch.object(task, "key_exists", return_value=True):
            with self.assertLogs("core.tasks.download_workshop_task", level="INFO") as cm_ws:
                task.run({
                    "wids": ["111"],
                    "api_key": "k",
                    "max_downloads": 4,
                    "cellid": 141,
                    "steam_integration": False,
                    "dest_path": str(out_dir),
                })

        ws_out = "\n".join(cm_ws.output)
        self.assertIn("[OmegaSummary]", ws_out)
        self.assertIn("speed_limit=500000B/s", ws_out)
        self.assertNotIn("speed_limit=unlimited", ws_out)
        self.assertNotIn("verified_bytes", ws_out)
        all_ws_text = ws_out + "\n" + "\n".join(logs)
        self.assertNotIn("syntheticWsSecret", all_ws_text)
        self.assertNotIn("syntheticWsBasic", all_ws_text)

    def test_stage2_lancache_fallback_telemetry_and_local_only_effective_route(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        # 1. Lancache requested -> broken cache falls back to directory cell 141 + auth recovery
        worker_fb = Path(self.tmp) / "fake_fb.py"
        _write_fake_worker(
            worker_fb,
            """
import json
events = [
    {"type": "job_started", "job_id": "j-fb", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "lancache"},
    {"type": "route_resolved", "requested_route": "lancache", "effective_route": "directory", "requested_cell_id": 141, "lancache_detected": True, "fallback_occurred": True, "fallback_reason": "http_unavailable", "auth_needed": False, "auth_recovery_count": 0},
    {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 1},
    {"type": "progress", "depot_id": 481, "completed_bytes": 1000, "total_bytes": 1000, "wire_bytes_total": 500},
    {"type": "depot_finished", "depot_id": 481, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 500},
    {"type": "job_finished", "job_id": "j-fb", "success": True, "wire_bytes": 500, "chunks_fetched": 1, "retries": 2, "requested_route": "lancache", "effective_route": "directory", "requested_cell_id": 141, "lancache_detected": True, "fallback_occurred": True, "fallback_reason": "http_unavailable", "auth_needed": True, "auth_recovery_count": 1},
]
for ev in events:
    print(json.dumps(ev), flush=True)
""",
        )
        t_fb = OmegaDownloadTask()
        t_fb.game_data = {"appid": "480"}
        t_fb._current_worker_job_id = "j-fb"
        logs_fb, speeds_fb = [], []
        t_fb.progress.connect(logs_fb.append)
        t_fb.speed_update.connect(speeds_fb.append)
        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_fb:
            self.assertTrue(t_fb._run_worker([sys.executable, str(worker_fb)], deque(maxlen=50)))
        out_fb = "\n".join(cm_fb.output)
        self.assertIn("requested_route=lancache", out_fb)
        self.assertIn("requested_region=N/A", out_fb)
        self.assertIn("effective_route=directory", out_fb)
        self.assertIn("effective_region=cell_141", out_fb)
        self.assertIn("lancache_detected=true", out_fb)
        self.assertIn("fallback=true", out_fb)
        self.assertIn("fallback_reason=http_unavailable", out_fb)
        self.assertIn("auth_needed=true", out_fb)
        self.assertIn("auth_recoveries=1", out_fb)
        self.assertEqual(t_fb._launch_cell_id, 141)
        self.assertFalse(t_fb._launch_region_not_applicable)
        self.assertTrue(any("Switched content route lancache -> directory" in m for m in logs_fb))

        # 2. Local-only verify from newer worker: effective_route explicitly None -> never invented
        worker_loc = Path(self.tmp) / "fake_loc_s2.py"
        _write_fake_worker(
            worker_loc,
            """
import json
events = [
    {"type": "job_started", "job_id": "j-loc2", "depots": 1, "speed_limit_bps": 0, "requested_cell_id": 0, "server_source": "lancache"},
    {"type": "job_finished", "job_id": "j-loc2", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0, "requested_route": "lancache", "effective_route": None, "requested_cell_id": 0, "lancache_detected": None, "fallback_occurred": False, "fallback_reason": None, "auth_needed": False, "auth_recovery_count": 0},
]
for ev in events:
    print(json.dumps(ev), flush=True)
""",
        )
        t_loc = OmegaDownloadTask()
        t_loc.game_data = {"appid": "480"}
        t_loc._current_worker_job_id = "j-loc2"
        with self.assertLogs("core.tasks.omega_download_task", level="INFO") as cm_loc:
            self.assertTrue(t_loc._run_worker([sys.executable, str(worker_loc)], deque(maxlen=50)))
        out_loc = "\n".join(cm_loc.output)
        self.assertIn("requested_route=lancache", out_loc)
        self.assertIn("effective_route=none", out_loc)
        self.assertIn("fallback=false", out_loc)
        self.assertNotIn("lancache_detected=", out_loc)
        self.assertIn("auth_needed=false", out_loc)

        # 3. Workshop Stage 2 telemetry propagation
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        ws_task = DownloadWorkshopTask()
        lines_ws = [
            json.dumps({
                "type": "job_started",
                "job_id": "ws-2",
                "depots": 1,
                "speed_limit_bps": 0,
                "requested_cell_id": 0,
                "server_source": "lancache",
            }) + "\n",
            json.dumps({
                "type": "route_resolved",
                "requested_route": "lancache",
                "effective_route": "directory",
                "requested_cell_id": 141,
                "lancache_detected": False,
                "fallback_occurred": True,
                "fallback_reason": "no_cache",
                "auth_needed": False,
                "auth_recovery_count": 0,
            }) + "\n",
            json.dumps({
                "type": "job_finished",
                "job_id": "ws-2",
                "success": True,
                "wire_bytes": 123,
                "chunks_fetched": 1,
                "retries": 0,
                "requested_route": "lancache",
                "effective_route": "directory",
                "requested_cell_id": 141,
                "lancache_detected": False,
                "fallback_occurred": True,
                "fallback_reason": "no_cache",
                "auth_needed": True,
                "auth_recovery_count": 1,
            }) + "\n",
        ]
        proc_ws = MagicMock()
        proc_ws.stdout = iter(lines_ws)
        proc_ws.returncode = 0
        proc_ws.poll.return_value = 0
        proc_ws.stdin = MagicMock()
        fs_ws = MagicMock()
        fs_ws.value.side_effect = lambda k, default=None, **kw: {
            "download_engine": "omega_factor",
            "download_cell_id": 141,
        }.get(k, default)
        out_dir_ws = Path(self.tmp) / "ws_out_s2"
        out_dir_ws.mkdir()
        mf_ws = Path(self.tmp) / "480_999_s2.manifest"
        mf_ws.write_bytes(_make_manifest_bytes(480, 999))

        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs_ws), \
             patch("core.download_engine.resolve_active_omega_binary", return_value="/bin/omega_factor"), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("utils.kuroko.prompt_stealth_fallback", return_value="cancel"), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=proc_ws), \
             patch.object(
                 ws_task,
                 "fetch_manifest",
                 return_value={
                     "appid": "480",
                     "manifest_id": "999",
                     "depot_key": "ab" * 32,
                     "manifest_path": str(mf_ws),
                 },
             ), \
             patch.object(ws_task, "key_exists", return_value=True):
            with self.assertLogs("core.tasks.download_workshop_task", level="INFO") as cm_ws2:
                ws_task.run({
                    "wids": ["111"],
                    "api_key": "k",
                    "max_downloads": 4,
                    "cellid": 141,
                    "steam_integration": False,
                    "dest_path": str(out_dir_ws),
                })

        ws2_out = "\n".join(cm_ws2.output)
        self.assertIn("effective_route=directory", ws2_out)
        self.assertIn("effective_region=cell_141", ws2_out)
        self.assertIn("lancache_detected=false", ws2_out)
        self.assertIn("fallback=true", ws2_out)
        self.assertIn("fallback_reason=no_cache", ws2_out)
        self.assertIn("auth_needed=true", ws2_out)
        self.assertIn("auth_recoveries=1", ws2_out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
