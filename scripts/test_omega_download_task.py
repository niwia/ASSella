#!/usr/bin/env python3
"""Integration tests for OmegaDownloadTask against a fake omega_factor binary.

The fake worker speaks the real --machine NDJSON/stdin-control protocol:
scenarios are selected via FAKE_OMEGA_SCENARIO (success | fail | pause).
Input resolution (DownloadDepotsTask._prepare_downloads) is stubbed to
fabricated DDM-style argv, which is exactly the seam the omega task parses.
"""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.tasks.download_depots_task import DownloadDepotsTask
import core.tasks.omega_download_task as omega_mod
from core.tasks.omega_download_task import OmegaDownloadTask

FAKE_WORKER = r'''
import json, os, sys, time
outdir = os.environ["FAKE_OMEGA_DIR"]
scenario = os.environ.get("FAKE_OMEGA_SCENARIO", "success")
with open(os.path.join(outdir, "argv.json"), "w") as f:
    json.dump(sys.argv, f)
def emit(obj):
    print(json.dumps(obj), flush=True)
emit({"type":"job_started","job_id":"fake-1","depots":1})
emit({"type":"depot_started","depot_id":481,"manifest_id":999,"total_bytes":1000,
      "total_compressed_bytes":500,"total_files":1})
emit({"type":"file_plan","depot_id":481,"filename":"a.bin","fetch_chunks":1,
      "fetch_wire_bytes":500,"reused_bytes":0})
if scenario == "silent":
    emit({"type":"phase","depot_id":481,"filename":"big.pck","phase":"hashing"})
    time.sleep(3.2)
if scenario == "pause":
    open(os.path.join(outdir, "ready"), "w").close()
    cmds = open(os.path.join(outdir, "commands.log"), "w")
    for line in sys.stdin:
        cmds.write(line); cmds.flush()
        if '"resume"' in line:
            break
    cmds.close()
if scenario == "rotate_resume":
    hist_path = os.path.join(outdir, "invocations.json")
    hist = json.load(open(hist_path)) if os.path.exists(hist_path) else []
    hist.append(sys.argv[1:])
    with open(hist_path, "w") as f:
        json.dump(hist, f)
    if len(hist) == 1:
        emit({"type":"progress","depot_id":481,"completed_bytes":250,"total_bytes":1000,
              "wire_bytes_total":200,"verified_bytes":0,"reused_bytes":0,"planned_wire_bytes":500})
        emit({"type":"depot_failed","depot_id":481,"message":"socks5 proxy connection timed out"})
        emit({"type":"job_finished","job_id":"fake-1","success":False,
              "wire_bytes":200,"chunks_fetched":0,"retries":1})
        sys.exit(2)
emit({"type":"chunk_completed","depot_id":481,"bytes":1000,"wire_bytes_total":500})
emit({"type":"progress","depot_id":481,"completed_bytes":1000,"total_bytes":1000,
      "wire_bytes_total":500,"verified_bytes":0,"reused_bytes":0,"planned_wire_bytes":500})
if scenario == "fail":
    emit({"type":"depot_failed","depot_id":481,"message":"synthetic depot failure"})
    emit({"type":"job_finished","job_id":"fake-1","success":False,
          "wire_bytes":0,"chunks_fetched":0,"retries":0})
else:
    emit({"type":"depot_finished","depot_id":481,"files_completed":1,
          "files_skipped":0,"files_removed":0,"bytes_downloaded":1000})
    emit({"type":"job_finished","job_id":"fake-1","success":True,
          "wire_bytes":500,"chunks_fetched":1,"retries":0})
'''


class TestOmegaDownloadTask(unittest.TestCase):
    def setUp(self):
        # Worker-thread signal emission needs an event loop to deliver
        # queued connections to the test's slot lambdas.
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="omega-task-test-")
        self.fake_dir = os.path.join(self.tmp, "fake")
        os.makedirs(self.fake_dir)
        self.fake_bin = os.path.join(self.tmp, "omega_factor_fake")
        Path(self.fake_bin).write_text("#!/usr/bin/env python3\n" + FAKE_WORKER)
        os.chmod(self.fake_bin, os.stat(self.fake_bin).st_mode | stat.S_IEXEC)
        self.manifest_file = os.path.join(self.tmp, "481_999.manifest")
        Path(self.manifest_file).write_bytes(b"fake-manifest")
        self.keys_file = os.path.join(self.tmp, "keys.txt")
        Path(self.keys_file).write_text("481;" + "ab" * 32 + "\n")
        self.out_dir = os.path.join(self.tmp, "game")
        os.makedirs(self.out_dir)
        self._patchers = []

    def tearDown(self):
        for p in self._patchers:
            p.stop()

    def _start(self, scenario):
        os.environ["FAKE_OMEGA_DIR"] = self.fake_dir
        os.environ["FAKE_OMEGA_SCENARIO"] = scenario

        def fake_prepare(_self, game_data, selected, dest_path, proxy_url=None, require_dotnet=True):
            _self.download_dir = self.out_dir
            _self.temp_file_list = None
            _self.temp_file_lists = []
            cmd = [
                "dotnet", "DepotDownloader.dll",
                "-app", "480", "-depot", "481", "-manifest", "999",
                "-manifestfile", self.manifest_file,
                "-depotkeys", self.keys_file,
                "-max-downloads", "8",
                "-dir", self.out_dir,
            ]
            return [cmd], [], [1000]

        for patcher in (
            patch.object(DownloadDepotsTask, "_prepare_downloads", fake_prepare),
            patch.object(DownloadDepotsTask, "_setup_stealth_proxy", return_value=None),
            patch.object(DownloadDepotsTask, "_cleanup_stealth_proxy", return_value=None),
            patch.object(DownloadDepotsTask, "_cleanup_temp_files", return_value=None),
            patch.object(
                DownloadDepotsTask, "_copy_manifests_to_steam_depotcache", return_value=None
            ),
            patch.object(omega_mod, "find_omega_binary", return_value=self.fake_bin),
        ):
            patcher.start()
            self._patchers.append(patcher)

        task = OmegaDownloadTask()
        self.events = {"progress": [], "pct": [], "speed": [], "completed": 0, "error": []}
        task.progress.connect(lambda m: self.events["progress"].append(m))
        task.progress_percentage.connect(lambda v: self.events["pct"].append(v))
        task.speed_update.connect(lambda s: self.events["speed"].append(s))
        task.completed.connect(lambda: self.events.__setitem__("completed", self.events["completed"] + 1))
        task.error.connect(lambda e: self.events["error"].append(e))
        self.game_data = {"appid": "480", "game_name": "Fake"}
        return task

    def test_find_omega_binary_returns_str(self):
        # Regression (assella_20261210_214732.log): resource_path() returns a
        # Path; argv joins in the worker spawn path crashed with TypeError
        # on the first real launch, while tests using str fakes passed.
        from core import download_engine

        fake = Path(self.tmp) / "omega_factor"
        fake.write_text("#!/bin/sh\n")
        os.chmod(fake, 0o755)
        with patch("utils.helpers.resource_path", return_value=fake):
            found = download_engine.find_omega_binary()
        self.assertIsInstance(found, str)
        self.assertEqual(found, str(fake))

    def test_find_omega_binary_skips_wrong_arch_elf(self):
        # The x86_64 source tarball ships deps/omega_factor; on aarch64 the
        # bare-name fallback must not select that x86_64 ELF (Exec format
        # error) — it should fall through to the DDM fallback instead.
        from core import download_engine

        def fake_elf(name, e_machine):
            p = Path(self.tmp) / name
            header = bytearray(20)
            header[:4] = b"\x7fELF"
            header[5] = 1  # little-endian
            header[18:20] = e_machine.to_bytes(2, "little")
            p.write_bytes(bytes(header))
            os.chmod(p, 0o755)
            return p

        x86_elf = fake_elf("omega_factor", 62)
        with patch("utils.helpers.resource_path", return_value=x86_elf), \
             patch("core.download_engine.platform.machine", return_value="aarch64"), \
             patch("core.download_engine.shutil.which", return_value=None):
            # Module-relative fallback finds the real x86_64 dev binary too;
            # the arch guard must skip it as well.
            self.assertIsNone(download_engine.find_omega_binary())
        with patch("utils.helpers.resource_path", return_value=x86_elf), \
             patch("core.download_engine.platform.machine", return_value="x86_64"):
            self.assertEqual(download_engine.find_omega_binary(), str(x86_elf))

    def test_flag_value_absent_flag_is_quiet(self):
        self.assertIsNone(omega_mod._flag_value(["-app", "480"], "-cellid"))
        self.assertIsNone(omega_mod._flag_value(["-app", "480", "-cellid"], "-cellid"))
        self.assertEqual(
            omega_mod._flag_value(["-cellid", "141"], "-cellid"), "141"
        )

    def test_success_path_emits_signals(self):
        task = self._start("success")
        task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        self.assertEqual(self.events["error"], [])
        self.assertIn(100, self.events["pct"])
        self.assertTrue(
            any("/s" in s for s in self.events["speed"]),
            f"expected a wire-speed update, got {self.events['speed']}",
        )
        argv = json.loads(Path(self.fake_dir, "argv.json").read_text())
        self.assertIn("--machine", argv)
        self.assertIn("481", argv)
        self.assertIn(self.manifest_file, argv)

    def test_partial_skipped_depots_fail_job_despite_successful_download(self):
        # Audit bug: one selected depot fails manifest prep while another
        # downloads fine. DDM errors after the valid depots so ASSella never
        # finalizes a partial install; omega must do the same instead of
        # emitting completed().
        task = self._start("success")

        def fake_prepare_partial(_self, game_data, selected, dest_path, proxy_url=None, require_dotnet=True):
            _self.download_dir = self.out_dir
            _self.temp_file_list = None
            _self.temp_file_lists = []
            cmd = [
                "dotnet", "DepotDownloader.dll",
                "-app", "480", "-depot", "481", "-manifest", "999",
                "-manifestfile", self.manifest_file,
                "-depotkeys", self.keys_file,
                "-max-downloads", "8",
                "-dir", self.out_dir,
            ]
            return [cmd], ["482"], [1000]

        with patch.object(DownloadDepotsTask, "_prepare_downloads", fake_prepare_partial):
            task.run(self.game_data, ["481", "482"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, RuntimeError)
        self.assertIn("Download incomplete", msg)
        self.assertIn("482", msg)

    def test_stop_sends_cooperative_cancel_without_immediate_terminate(self):
        from unittest.mock import MagicMock

        class _FakeStdin:
            def __init__(self):
                self.data = bytearray()
                self.closed = False

            def write(self, b):
                self.data += b

            def flush(self):
                pass

            def close(self):
                self.closed = True

        task = OmegaDownloadTask()
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdin = _FakeStdin()
        task.process = proc
        task.stop()
        self.assertFalse(task._is_running)
        self.assertIn(b'"cmd": "cancel"', bytes(proc.stdin.data))
        self.assertTrue(proc.stdin.closed)
        proc.terminate.assert_not_called()

    def test_stale_cancel_grace_timer_does_not_kill_subsequent_job(self):
        from unittest.mock import MagicMock
        from managers.task_manager import TaskManager

        tm = TaskManager.__new__(TaskManager)
        proc1 = MagicMock()
        proc1.pid = 11111
        proc1.poll.return_value = 0  # Already exited cleanly before grace fires

        proc2 = MagicMock()
        proc2.pid = 22222
        proc2.poll.return_value = None

        tm.download_task = MagicMock()
        tm.download_task.process = proc2

        with patch("managers.task_manager.psutil.Process") as ps_cls:
            tm._kill_download_process(target_proc=proc1)
        ps_cls.assert_not_called()

    def test_auto_tune_learns_from_wire_throughput(self):
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        task.actual_download_bytes_for_this_job = 10_000_000
        task._first_wire_at = 1000.0
        task._last_wire_at = 1002.0
        task._auto_used_n = 6
        settings = MagicMock()
        with patch("utils.auto_tune.is_auto_enabled", return_value=True), \
             patch("utils.auto_tune.should_learn", return_value=True), \
             patch("utils.auto_tune.get_cap", return_value=8), \
             patch("utils.auto_tune.format_speed", return_value="4.8 MB/s"), \
             patch("utils.auto_tune.record_result", return_value=8) as rec:
            task._learn_auto_tune(settings, retries=2)
        rec.assert_called_once()
        args, kwargs = rec.call_args
        self.assertEqual(args[0], settings)
        self.assertEqual(args[1], "auto_tune_best")
        self.assertEqual(args[2], 6)
        self.assertEqual(args[3], 5_000_000.0)
        self.assertEqual(args[4], 8)
        self.assertEqual(args[5], 2)
        self.assertEqual(kwargs.get("dest_path"), self.out_dir)

    def test_failure_path_emits_error(self):
        task = self._start("fail")
        task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, RuntimeError)
        self.assertIn("synthetic depot failure", msg)

    def test_pause_resume_via_stdin_commands(self):
        task = self._start("pause")
        thread = threading.Thread(
            target=lambda: task.run(self.game_data, ["481"], self.tmp), daemon=True
        )
        thread.start()
        ready = Path(self.fake_dir, "ready")
        deadline = time.time() + 10
        while not ready.exists() and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.05)
        self.assertTrue(ready.exists(), "fake worker never became ready")
        task.toggle_pause(True)
        cmds_path = Path(self.fake_dir, "commands.log")
        deadline = time.time() + 10
        seen = ""
        while time.time() < deadline:
            self.app.processEvents()
            if cmds_path.exists():
                seen = cmds_path.read_text()
                if "pause" in seen:
                    break
            time.sleep(0.05)
        self.assertIn('"pause"', seen)
        task.toggle_pause(False)
        thread.join(timeout=10)
        self.app.processEvents()
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.events["completed"], 1)

    def test_multi_depot_progress_is_monotonic_and_tracks_byte_metrics(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)

        lines = [
            {"type": "depot_started", "depot_id": 1, "manifest_id": 10, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 1},
            {"type": "depot_started", "depot_id": 2, "manifest_id": 20, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 1},
            {"type": "progress", "depot_id": 1, "completed_bytes": 600, "total_bytes": 1000, "wire_bytes_total": 300, "verified_bytes": 0, "reused_bytes": 0, "planned_wire_bytes": 500},
            {"type": "progress", "depot_id": 2, "completed_bytes": 100, "total_bytes": 1000, "wire_bytes_total": 350, "verified_bytes": 0, "reused_bytes": 0, "planned_wire_bytes": 500},
            {"type": "progress", "depot_id": 1, "completed_bytes": 900, "total_bytes": 1000, "wire_bytes_total": 500, "verified_bytes": 0, "reused_bytes": 0, "planned_wire_bytes": 500},
            {"type": "progress", "depot_id": 2, "completed_bytes": 200, "total_bytes": 1000, "wire_bytes_total": 550, "verified_bytes": 0, "reused_bytes": 0, "planned_wire_bytes": 500},
            {"type": "depot_finished", "depot_id": 1, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 1000},
            {"type": "depot_finished", "depot_id": 2, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 1000},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 980, "chunks_fetched": 2, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        self.assertTrue(task._read_events())
        # Aggregate percentages: 600/2000=30, 700/2000=35, 1000/2000=50, 1100/2000=55.
        self.assertEqual(pcts, [30, 35, 50, 55])
        self.assertEqual(task.actual_download_bytes_for_this_job, 980)
        self.assertEqual(task.actual_uncompressed_bytes_for_this_job, 2000)

    def test_chunk_completed_drives_progress_without_progress_events(self):
        # Regression for the frozen bar on single-file depots: percentage
        # must advance from chunk_completed/file_plan alone (old workers
        # emit Progress only per finished file), mid-file.
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)
        lines = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 1},
            {"type": "file_plan", "depot_id": 481, "filename": "big.pck", "fetch_chunks": 4, "fetch_wire_bytes": 500, "reused_bytes": 0},
        ]
        for i in range(1, 5):
            lines.append({"type": "chunk_completed", "depot_id": 481, "bytes": 250, "wire_bytes_total": 125 * i})
        lines += [
            {"type": "depot_finished", "depot_id": 481, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 1000},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 500, "chunks_fetched": 4, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        self.assertTrue(task._read_events())
        self.assertEqual(pcts, [25, 50, 75, 100])
        self.assertEqual(task.actual_download_bytes_for_this_job, 500)

    def test_file_skipped_is_batched_into_summary(self):
        # Verify sweeps emit thousands of file_skipped events; each used to
        # become a progress log line + queued Qt signal (GUI stalls).
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        messages = []
        task.progress.connect(messages.append)
        lines = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 0, "total_files": 300},
        ]
        lines += [
            {"type": "file_skipped", "depot_id": 481, "filename": f"f{i}.bin"}
            for i in range(300)
        ]
        lines += [
            {"type": "depot_finished", "depot_id": 481, "files_completed": 0, "files_skipped": 300, "files_removed": 0, "bytes_downloaded": 0},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        self.assertTrue(task._read_events())
        summaries = [m for m in messages if "file(s) skipped" in m]
        self.assertEqual(len(summaries), 1, messages)
        self.assertIn("300 file(s) skipped", summaries[0])
        self.assertIn("f299.bin", summaries[0])
        self.assertFalse(any(m.startswith("Skipped (up to date):") for m in messages))

    def test_phase_event_and_heartbeat_text(self):
        import io
        from unittest.mock import MagicMock

        self.assertEqual(
            omega_mod._format_heartbeat(0.0, "hashing HallsOfTorment.pck"),
            "Hashing HallsOfTorment.pck...",
        )
        fast = omega_mod._format_heartbeat(3 * 1024 * 1024, "downloading depot 481")
        self.assertIn("Speed: 3.0 MB/s", fast)
        self.assertIn("Downloading depot 481", fast)

        task = OmegaDownloadTask()
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            b'{"type":"phase","depot_id":481,"filename":"big.pck","phase":"planning"}\n'
            b'{"type":"job_finished","job_id":"j","success":true,"wire_bytes":0,"chunks_fetched":0,"retries":0}\n'
        )
        self.assertTrue(task._read_events())
        self.assertEqual(task._phase_detail, "planning big.pck")

    def test_heartbeat_emits_phase_during_silent_worker(self):
        # Worker emits a phase event then goes silent for >2s; the
        # heartbeat thread (not a QTimer - _read_events blocks a non-Qt
        # thread on stdout) must repaint the speed label with the phase.
        task = self._start("silent")
        thread = threading.Thread(
            target=lambda: task.run(self.game_data, ["481"], self.tmp), daemon=True
        )
        thread.start()
        deadline = time.time() + 12
        while time.time() < deadline:
            self.app.processEvents()
            if any("Hashing big.pck" in s for s in self.events["speed"]):
                break
            time.sleep(0.05)
        self.assertTrue(
            any("Hashing big.pck" in s for s in self.events["speed"]),
            f"heartbeat never fired during silence: {self.events['speed']}",
        )
        thread.join(timeout=10)
        self.app.processEvents()
        self.assertEqual(self.events["completed"], 1)

    def test_build_argv_aligns_partial_manifests_and_cellid(self):
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        settings = MagicMock()
        settings.value.return_value = False
        cmds = [
            ["dotnet", "DDM.dll", "-app", "480", "-depot", "481", "-manifestfile", "a.manifest", "-cellid", "42"],
            ["dotnet", "DDM.dll", "-app", "480", "-depot", "482", "-manifest", "777", "-manifestfile", "b.manifest"],
        ]
        argv = task._build_argv("omega_factor", {"appid": "480"}, cmds, None, settings)
        manifests = [argv[i + 1] for i, v in enumerate(argv) if v == "-manifest"]
        self.assertEqual(manifests, ["0", "777"])
        self.assertEqual(argv[argv.index("-cellid") + 1], "42")

    def test_stealth_rotation_spawns_resume_with_new_proxy(self):
        task = self._start("rotate_resume")
        proxies = ["socks5h://127.0.0.1:1081", "socks5h://127.0.0.1:1082"]
        with patch.object(
            DownloadDepotsTask,
            "_setup_stealth_proxy",
            side_effect=lambda *a, **kw: proxies.pop(0),
        ):
            task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        self.assertEqual(self.events["error"], [])
        hist = json.loads(Path(self.fake_dir, "invocations.json").read_text())
        self.assertEqual(len(hist), 2)
        self.assertNotEqual(hist[0][0], "resume")
        self.assertIn("socks5h://127.0.0.1:1081", hist[0])
        self.assertEqual(hist[1][0], "resume")
        self.assertIn("socks5h://127.0.0.1:1082", hist[1])
        self.assertIn("-depotkeys", hist[1])
        self.assertEqual(task.actual_download_bytes_for_this_job, 700)

    def test_select_depot_download_task_uses_setting_and_binary(self):
        from PyQt6.QtCore import QSettings
        from core.download_engine import (
            ENGINE_DDM,
            ENGINE_OMEGA,
            get_selected_download_engine,
            set_selected_download_engine,
        )

        s = QSettings(os.path.join(self.tmp, "sel.ini"), QSettings.Format.IniFormat)
        # Default (unconfigured) selects omega_factor when binary is available.
        self.assertEqual(get_selected_download_engine(s), ENGINE_OMEGA)
        with patch.object(omega_mod, "find_omega_binary", return_value=self.fake_bin):
            self.assertIsInstance(omega_mod.select_depot_download_task(s), OmegaDownloadTask)
        with patch.object(omega_mod, "find_omega_binary", return_value=None):
            self.assertIsInstance(omega_mod.select_depot_download_task(s), DownloadDepotsTask)

        set_selected_download_engine(s, ENGINE_DDM)
        self.assertEqual(get_selected_download_engine(s), ENGINE_DDM)
        with patch.object(omega_mod, "find_omega_binary", return_value=self.fake_bin):
            self.assertIsInstance(omega_mod.select_depot_download_task(s), DownloadDepotsTask)

        # Legacy use_omega_factor=False override still works when download_engine unset.
        s2 = QSettings(os.path.join(self.tmp, "sel2.ini"), QSettings.Format.IniFormat)
        s2.setValue("use_omega_factor", False)
        self.assertIsInstance(omega_mod.select_depot_download_task(s2), DownloadDepotsTask)
        s2.setValue("use_omega_factor", True)
        with patch.object(omega_mod, "find_omega_binary", return_value=self.fake_bin):
            self.assertIsInstance(omega_mod.select_depot_download_task(s2), OmegaDownloadTask)

    def test_download_cell_id_helper_and_ddm_command_flag(self):
        from PyQt6.QtCore import QSettings
        from utils.settings import get_download_cell_id

        s = QSettings(os.path.join(self.tmp, "cell.ini"), QSettings.Format.IniFormat)
        self.assertEqual(get_download_cell_id(s), 0)
        s.setValue("workshop_cell_id", "141")
        self.assertEqual(get_download_cell_id(s), 141)
        s.setValue("download_cell_id", 31)
        self.assertEqual(get_download_cell_id(s), 31)

        # Verify DownloadDepotsTask._prepare_downloads includes -cellid when > 0.
        ddm = DownloadDepotsTask()
        gdata = {
            "appid": "480",
            "game_name": "Spacewar",
            "manifests": {"481": "999"},
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
        }
        tmp_man_dir = os.path.join(self.tmp, "mistwalker_manifests")
        os.makedirs(tmp_man_dir, exist_ok=True)
        Path(tmp_man_dir, "481_999.manifest").write_bytes(b"valid-enough-bytes")
        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"), \
             patch("utils.manifest_resolver.is_valid_manifest", return_value=True):
            cmds, skipped, _ = ddm._prepare_downloads(gdata, ["481"], self.out_dir)
        self.assertEqual(skipped, [])
        self.assertEqual(cmds[0][cmds[0].index("-cellid") + 1], "31")

    def test_downloads_tab_region_selector_roundtrip(self):
        from PyQt6.QtCore import QSettings
        from ui.dialogs.settings import SettingsDialog

        s = QSettings(os.path.join(self.tmp, "ui.ini"), QSettings.Format.IniFormat)
        s.setValue("download_cell_id", 141)

        with patch("utils.settings.get_settings", return_value=s), \
             patch("ui.dialog_titlebar.get_settings", return_value=s), \
             patch("ui.dialogs.settings.get_settings", return_value=s):
            dlg = SettingsDialog(initial_tab="Downloads")
        self.assertEqual(dlg.download_region_combo.currentData(), 141)
        self.assertTrue(dlg.download_cell_id_input.isHidden())

        # Select Custom and save through SettingsDialog._save_download_settings.
        cidx = dlg.download_region_combo.findData("custom")
        dlg.download_region_combo.setCurrentIndex(cidx)
        self.assertFalse(dlg.download_cell_id_input.isHidden())
        dlg.download_cell_id_input.setText("77")
        dlg._save_download_settings()
        dlg.close()
        self.assertEqual(s.value("download_cell_id", 0, type=int), 77)

    def test_advanced_tab_download_engine_selector_roundtrip(self):
        from PyQt6.QtCore import QSettings
        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA, get_selected_download_engine
        from ui.dialogs.settings import SettingsDialog

        s = QSettings(os.path.join(self.tmp, "adv.ini"), QSettings.Format.IniFormat)
        with patch("utils.settings.get_settings", return_value=s), \
             patch("ui.dialog_titlebar.get_settings", return_value=s), \
             patch("ui.dialogs.settings.get_settings", return_value=s), \
             patch("core.download_engine.find_omega_binary", return_value=self.fake_bin):
            dlg = SettingsDialog(initial_tab="Advanced")
        self.assertEqual(dlg.download_engine_combo.currentData(), ENGINE_OMEGA)
        ddm_idx = dlg.download_engine_combo.findData(ENGINE_DDM)
        dlg.download_engine_combo.setCurrentIndex(ddm_idx)
        dlg._save_download_settings()
        dlg.close()
        self.assertEqual(get_selected_download_engine(s), ENGINE_DDM)
        self.assertFalse(s.value("use_omega_factor", True, type=bool))

    def test_dump_runner_and_fileselection_and_workshop_and_uninstall_omega_paths(self):
        from unittest.mock import MagicMock
        from ui.dialogs.depot_selection.dump_runner import _DumpThread
        from ui.dialogs.depot_selection.manifest_dump import ManifestDump
        from ui.dialogs.fileselection import DirectDownloadThread
        from core.tasks.download_workshop_task import DownloadWorkshopTask
        from managers.game_manager_mixins.uninstall import GameManagerUninstallMixin

        # 1. DumpRunner uses `omega_factor list` when active & local manifest exists.
        txt = os.path.join(self.tmp, "manifest_481_999.txt")
        Path(txt).write_text("Size Chunks File SHA Flags Name\n")
        dump = ManifestDump(
            app_id="480",
            depot_id="481",
            manifest_id="999",
            manifest_file=self.manifest_file,
            keys_path=self.keys_file,
            temp_dir=self.tmp,
            txt_path=txt,
        )
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = ("", "")
        with patch("core.download_engine.resolve_active_omega_binary", return_value=self.fake_bin), \
             patch("ui.dialogs.depot_selection.dump_runner.subprocess.Popen", return_value=mock_proc) as popen_mock:
            t = _DumpThread(dump=dump)
            res = []
            t.finished_signal.connect(lambda ok, err, _d: res.append((ok, err)))
            t.run()
        self.assertEqual(popen_mock.call_args[0][0][:2], [self.fake_bin, "list"])
        self.assertEqual(res, [(True, "")])

        # 2. DirectDownloadThread handles --machine NDJSON progress & success.
        ndjson_lines = [
            json.dumps({"type": "depot_started", "depot_id": 481, "total_bytes": 1000}),
            json.dumps({"type": "progress", "depot_id": 481, "completed_bytes": 500, "total_bytes": 1000}),
            json.dumps({"type": "job_finished", "job_id": "j", "success": True}),
            "",
        ]
        mproc = MagicMock()
        mproc.stdout.readline.side_effect = ndjson_lines
        mproc.stdin = MagicMock()
        mproc.returncode = 0
        mproc.poll.return_value = 0
        dt = DirectDownloadThread([self.fake_bin, "--machine", "--ignore-stdin-eof"])
        pcts = []
        done = []
        dt.progress_signal.connect(lambda _m, p: pcts.append(p))
        dt.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("subprocess.Popen", return_value=mproc):
            dt.run()
        self.assertIn(50.0, pcts)
        self.assertEqual(done, [(True, "")])

        # 3. DownloadWorkshopTask uses omega_factor -ugc when active.
        from PyQt6.QtCore import QSettings

        s_ws = QSettings(os.path.join(self.tmp, "ws.ini"), QSettings.Format.IniFormat)
        wt = DownloadWorkshopTask()
        wproc = MagicMock()
        wproc.stdout = iter([
            json.dumps({"type": "progress", "depot_id": 480, "completed_bytes": 50, "total_bytes": 100}) + "\n",
            json.dumps({"type": "job_finished", "job_id": "w1", "success": True}) + "\n",
        ])
        wproc.returncode = 0
        wproc.poll.return_value = 0
        wpcts = []
        wt.progress_percentage.connect(wpcts.append)
        with patch("core.tasks.download_workshop_task.get_settings", return_value=s_ws), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("core.download_engine.resolve_active_omega_binary", return_value=self.fake_bin), \
             patch("core.tasks.download_workshop_task.get_dotnet_path", return_value=None), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=wproc) as wpopen, \
             patch.object(wt, "fetch_manifest", return_value={"appid": "480", "manifest_id": "999", "depot_key": "ab" * 32, "manifest_path": self.manifest_file}), \
             patch.object(wt, "key_exists", return_value=True):
            wt.run({"wids": ["111"], "api_key": "k", "max_downloads": 4, "steam_integration": False, "dest_path": self.out_dir})
        wcmd = wpopen.call_args[0][0]
        self.assertEqual(wcmd[0], self.fake_bin)
        self.assertIn("-ugc", wcmd)
        self.assertIn(50, wpcts)

        # 4. UninstallMixin._delete_single_dlc_depot uses omega_factor list on local manifest.
        inst_dir = Path(self.tmp) / "game_dlc"
        dd_dir = inst_dir / ".DepotDownloader"
        dd_dir.mkdir(parents=True)
        (dd_dir / "482_123.manifest").write_bytes(b"mf")
        target_dlc_file = inst_dir / "dlc_asset.pak"
        target_dlc_file.write_bytes(b"delete-me")

        class _DummyUninstaller(GameManagerUninstallMixin):
            pass

        def _fake_omega_list(argv, **_kwargs):
            out_idx = argv.index("-dir") + 1
            Path(argv[out_idx], "manifest_482_123.txt").write_text(
                "Size Chunks File SHA Flags Name\n9 1 " + "0" * 40 + " 0 dlc_asset.pak\n"
            )
            r = MagicMock()
            r.returncode = 0
            return r

        with patch("core.download_engine.resolve_active_omega_binary", return_value=self.fake_bin), \
             patch("managers.depot_key_manager.DepotKeyManager") as dkm_cls, \
             patch("managers.game_manager_mixins.uninstall.subprocess.run", side_effect=_fake_omega_list) as srun:
            dkm_cls.return_value.get_depot_keys.return_value = {"482": "ab" * 32}
            _DummyUninstaller()._delete_single_dlc_depot(str(inst_dir), "480", "482", "123")
        self.assertFalse(target_dlc_file.exists())
        self.assertEqual(srun.call_args[0][0][:2], [self.fake_bin, "list"])

    def test_progress_and_chunk_completed_do_not_double_count(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        speeds = []
        task.progress_percentage.connect(pcts.append)
        task.speed_update.connect(speeds.append)

        # Out-of-order mix: FilePlan (2M reused, 4M planned), Progress (4M completed,
        # 4M planned), then ChunkCompleted (1M -> max stays 4M, then +2M -> 5M).
        lines = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10_000_000, "total_compressed_bytes": 0, "total_files": 1},
            {"type": "file_plan", "depot_id": 481, "filename": "big.pck", "fetch_chunks": 2, "fetch_wire_bytes": 4_000_000, "reused_bytes": 2_000_000},
            {"type": "progress", "depot_id": 481, "completed_bytes": 4_000_000, "total_bytes": 10_000_000, "planned_wire_bytes": 4_000_000, "wire_bytes_total": 0},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 1_000_000, "wire_bytes_total": 1_000_000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 2_000_000, "wire_bytes_total": 2_000_000},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 2_000_000, "chunks_fetched": 2, "retries": 0},
        ]
        # Advance mocked clock by 1.0s per time.time() call so sample_speed emits on the last chunk.
        tick = {"t": 1000.0}

        def fake_time():
            tick["t"] += 0.3
            return tick["t"]

        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        with patch("core.tasks.omega_download_task.time.time", side_effect=fake_time):
            self.assertTrue(task._read_events())
        self.assertEqual(pcts, [20, 40, 50])
        self.assertTrue(any("ETA: 1s remaining" in s for s in speeds), speeds)

    def test_concurrent_phase_preserved_across_small_sibling_events(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        phase_on_small_complete = []

        def on_progress(msg):
            if msg == "Completed: tiny.txt":
                phase_on_small_complete.append(task._phase_detail)

        task.progress.connect(on_progress)
        lines = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 3},
            {"type": "phase", "depot_id": 481, "filename": "big.pck", "phase": "hashing"},
            {"type": "file_plan", "depot_id": 481, "filename": "tiny.txt", "fetch_chunks": 1, "fetch_wire_bytes": 10, "reused_bytes": 0},
            {"type": "file_completed", "depot_id": 481, "filename": "tiny.txt"},
            {"type": "file_skipped", "depot_id": 481, "filename": "readme.txt"},
            {"type": "file_plan", "depot_id": 481, "filename": "big.pck", "fetch_chunks": 1, "fetch_wire_bytes": 490, "reused_bytes": 0},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 500, "chunks_fetched": 2, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        self.assertTrue(task._read_events())
        self.assertEqual(phase_on_small_complete, ["hashing big.pck"])
        self.assertEqual(task._phase_detail, "downloading big.pck")

    def test_phase_clears_to_depot_text_after_owning_file_skips(self):
        # A large file that hashes clean is skipped (no file_plan): its
        # hashing phase must not linger as the heartbeat text afterwards.
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        lines = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 0, "total_files": 1},
            {"type": "phase", "depot_id": 481, "filename": "big.pck", "phase": "hashing"},
            {"type": "file_skipped", "depot_id": 481, "filename": "big.pck"},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode())
        self.assertTrue(task._read_events())
        self.assertEqual(task._phase_detail, "downloading depot 481")

    def test_pause_sets_state_and_heartbeat_respects_paused(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdin = io.BytesIO()
        task.process = proc

        speeds = []
        msgs = []
        task.speed_update.connect(speeds.append)
        task.progress.connect(msgs.append)

        task.toggle_pause(True)
        self.assertTrue(task._is_paused)
        self.assertEqual(speeds[-1], "Paused | waiting to resume...")
        self.assertIn("Download paused (omega).", msgs)
        self.assertIn(b'"cmd": "pause"', proc.stdin.getvalue())

        task._last_event_at = time.time() - 5.0
        task._phase_detail = "downloading depot 481"
        stop = threading.Event()
        hb = threading.Thread(target=task._heartbeat_loop, args=(stop,), daemon=True)
        hb.start()
        # Pause dedup: toggle_pause already emitted the label once; the
        # heartbeat must not re-emit the identical text every tick.
        deadline = time.time() + 1.5
        while time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.05)
        stop.set()
        hb.join(timeout=2.0)
        self.app.processEvents()
        self.assertEqual(speeds, ["Paused | waiting to resume..."], speeds)

        task.toggle_pause(False)
        self.assertFalse(task._is_paused)
        self.assertIn(b'"cmd": "resume"', proc.stdin.getvalue())

    def test_monotonic_progress_preserved_across_resume_retries(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)

        attempt1 = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 1000, "total_files": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 600, "total_bytes": 1000, "wire_bytes_total": 600},
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 600, "chunks_fetched": 1, "retries": 0},
        ]
        attempt2 = [
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 1000, "total_files": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 200, "total_bytes": 1000, "wire_bytes_total": 200},
            {"type": "progress", "depot_id": 481, "completed_bytes": 800, "total_bytes": 1000, "wire_bytes_total": 800},
            {"type": "progress", "depot_id": 481, "completed_bytes": 1000, "total_bytes": 1000, "wire_bytes_total": 1000},
            {"type": "job_finished", "job_id": "j2", "success": True, "wire_bytes": 1000, "chunks_fetched": 2, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in attempt1) + "\n").encode())
        self.assertFalse(task._read_events())

        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in attempt2) + "\n").encode())
        self.assertTrue(task._read_events())
        self.assertEqual(pcts, [60, 80, 100])


if __name__ == "__main__":
    unittest.main(verbosity=2)
