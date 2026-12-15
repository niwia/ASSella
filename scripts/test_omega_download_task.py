#!/usr/bin/env python3
"""Integration tests for OmegaDownloadTask against a fake omega_factor binary.

The fake worker speaks the real --machine NDJSON/stdin-control protocol:
scenarios are selected via FAKE_OMEGA_SCENARIO (success | fail | pause).
Input resolution (DownloadDepotsTask._prepare_downloads) is stubbed to
fabricated structured PreparedDownload records, exactly the seam the
omega task consumes.
"""

import atexit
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

# Owned by a TemporaryDirectory cleaned up at process exit (after the
# DB singleton, if any test path created one, is closed). Per-test case
# dirs under it are registered with addCleanup in setUp so they are
# removed even when setUp itself fails part-way (tearDown would not run).
_OMEGA_TASK_TMP = tempfile.TemporaryDirectory(prefix="omega-task-env-")
_OMEGA_TASK_TEST_ROOT = _OMEGA_TASK_TMP.name


def _close_db_singleton():
    """Close the DatabaseManager singleton (if imported) before the
    owned fixture root is destroyed; safe to call at exit."""
    mod = sys.modules.get("managers.db_manager")
    cls = getattr(mod, "DatabaseManager", None) if mod is not None else None
    inst = getattr(cls, "_instance", None) if cls is not None else None
    if inst is None:
        return
    conn = getattr(inst, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    try:
        cls._instance = None
    except Exception:
        pass


def _make_tree_writable(root):
    """Chmod the owned fixture tree writable so cleanup can unlink
    read-only files and dirs left by a failing test. Symlinks are
    never followed or chmodded."""
    root = Path(root)
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                os.chmod(path, 0o700 if path.is_dir() else 0o600)
            except OSError:
                pass
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def _cleanup_omega_task_root():
    _close_db_singleton()
    _make_tree_writable(_OMEGA_TASK_TEST_ROOT)
    try:
        _OMEGA_TASK_TMP.cleanup()
    except Exception:
        pass


atexit.register(_cleanup_omega_task_root)

_OMEGA_TASK_HOME = Path(_OMEGA_TASK_TEST_ROOT) / "home"
(_OMEGA_TASK_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_OMEGA_TASK_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_OMEGA_TASK_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_OMEGA_TASK_HOME)
os.environ["XDG_DATA_HOME"] = str(_OMEGA_TASK_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_OMEGA_TASK_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_OMEGA_TASK_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.tasks.download_depots_task import DownloadDepotsTask
import core.tasks.omega_download_task as omega_mod
from core.tasks.omega_download_task import OmegaDownloadTask
from core.tasks.prepared_download import PreparedDepot, PreparedDownload

FAKE_WORKER = r'''
import json, os, sys, time
if "--help" in sys.argv or "-h" in sys.argv:
    print("omega_factor -intent <file> -expected-intent <id> -expected-job <id> -remaining-only -speed-limit <bytes/sec> ack-finalized -validate --allow-direct-resume")
    sys.exit(0)
outdir = os.environ["FAKE_OMEGA_DIR"]
scenario = os.environ.get("FAKE_OMEGA_SCENARIO", "success")
with open(os.path.join(outdir, "argv.json"), "w") as f:
    json.dump(sys.argv, f)
# Faithful worker seam: the real worker durably binds spec job_id (+intent
# worker_job_id) under its lease BEFORE emitting job_started. Emulate that
# persistence so marker/spec binding checks see the same state.
try:
    _dir = sys.argv[sys.argv.index("-dir") + 1] if "-dir" in sys.argv else None
    _spec_path = os.path.join(_dir, ".omega", "job.json") if _dir else None
    if _spec_path and os.path.exists(_spec_path):
        _spec = json.load(open(_spec_path))
        _spec["job_id"] = "fake-1"
        if isinstance(_spec.get("install_intent"), dict):
            _spec["install_intent"]["worker_job_id"] = "fake-1"
        json.dump(_spec, open(_spec_path, "w"))
except Exception:
    pass
def emit(obj):
    print(json.dumps(obj), flush=True)
emit({"type":"job_started","job_id":"fake-1","depots":1,"speed_limit_bps":123000000,"current_concurrency":4,"requested_cell_id":31})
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
              "wire_bytes_total":200,"verified_bytes":0,"reused_bytes":0,"planned_wire_bytes":500,
              "speed_limit_bps":99000000,"current_concurrency":7})
        emit({"type":"depot_failed","depot_id":481,"message":"socks5 proxy connection timed out"})
        emit({"type":"job_finished","job_id":"fake-1","success":False,
              "wire_bytes":200,"chunks_fetched":0,"retries":1})
        sys.exit(2)
if scenario == "secret_echo":
    emit({"type":"chunk_failed","depot_id":481,
          "message":"connect via socks5h://alice:s3cret@127.0.0.1:1080 refused"})
    emit({"type":"depot_failed","depot_id":481,
          "message":"tunnel via socks5h://alice:s3cret@127.0.0.1:1080 died"})
    emit({"type":"job_finished","job_id":"fake-1","success":False,
          "wire_bytes":0,"chunks_fetched":0,"retries":0})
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


def _make_manifest_bytes(depot_id: int, manifest_id: int, marker: str = "bin/game.exe") -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)
    mapping = _varint((1 << 3) | 2) + _varint(len(marker.encode())) + marker.encode() + _varint((2 << 3) | 0) + b"\x00"
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = _varint((1 << 3) | 0) + _varint(int(depot_id)) + _varint((2 << 3) | 0) + _varint(int(manifest_id))
    return (
        b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload
        + b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class TestOmegaDownloadTask(unittest.TestCase):
    def setUp(self):
        # Worker-thread signal emission needs an event loop to deliver
        # queued connections to the test's slot lambdas.
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self._patchers = []
        self._tmpdir = tempfile.TemporaryDirectory(
            prefix="omega-task-test-", dir=_OMEGA_TASK_TEST_ROOT
        )
        self.tmp = self._tmpdir.name
        # Registered immediately (patchers stopped first, LIFO): these
        # run even when a later setUp step (or the test itself) fails,
        # unlike tearDown.
        self.addCleanup(self._cleanup_case)
        self.addCleanup(self._stop_patchers)
        self.fake_dir = os.path.join(self.tmp, "fake")
        os.makedirs(self.fake_dir)
        self.fake_bin = os.path.join(self.tmp, "omega_factor_fake")
        Path(self.fake_bin).write_text("#!/usr/bin/env python3\n" + FAKE_WORKER)
        os.chmod(self.fake_bin, os.stat(self.fake_bin).st_mode | stat.S_IEXEC)
        self.manifest_file = os.path.join(self.tmp, "481_999.manifest")
        Path(self.manifest_file).write_bytes(_make_manifest_bytes(481, 999))
        self.keys_file = os.path.join(self.tmp, "keys.txt")
        Path(self.keys_file).write_text("481;" + "ab" * 32 + "\n")
        self.out_dir = os.path.join(self.tmp, "game")
        os.makedirs(self.out_dir)

    def _stop_patchers(self):
        patchers, self._patchers = self._patchers, []
        for p in patchers:
            p.stop()

    def _cleanup_case(self):
        _make_tree_writable(self.tmp)
        try:
            self._tmpdir.cleanup()
        except Exception:
            pass

    def _start(self, scenario):
        os.environ["FAKE_OMEGA_DIR"] = self.fake_dir
        os.environ["FAKE_OMEGA_SCENARIO"] = scenario

        def fake_prepare(_self, game_data, selected, dest_path, proxy_url=None, require_dotnet=True, **_kw):
            _self.download_dir = self.out_dir
            _self.temp_file_list = None
            _self.temp_file_lists = []
            return PreparedDownload(
                depots=(
                    PreparedDepot(
                        depot_id="481",
                        manifest_id="999",
                        manifest_file_path=self.manifest_file,
                        depot_keys_path=self.keys_file,
                        download_dir=self.out_dir,
                        size=1000,
                        max_downloads=8,
                    ),
                ),
                app_id="480",
                download_dir=self.out_dir,
            )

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
        #
        # Isolate EVERY candidate source (resource_path results, the
        # module-relative src/deps fallback via download_engine.__file__,
        # and PATH): on a real aarch64 host - CI now installs the genuine
        # ARM worker artifact into src/deps - an un-isolated module-relative
        # fallback would select that real ARM ELF and make assertIsNone
        # host-dependent. Candidates are fake ELF headers only; the finder
        # reads header bytes and never executes them.
        from core import download_engine

        def fake_elf(dirpath, name, e_machine):
            dirpath = Path(dirpath)
            dirpath.mkdir(parents=True, exist_ok=True)
            p = dirpath / name
            header = bytearray(20)
            header[:4] = b"\x7fELF"
            header[5] = 1  # little-endian
            header[18:20] = e_machine.to_bytes(2, "little")
            p.write_bytes(bytes(header))
            os.chmod(p, 0o755)
            return p

        x86_elf = fake_elf(self.tmp, "omega_factor", 62)
        arm_elf = fake_elf(self.tmp, "omega_factor-arm", 183)
        # Isolated module-relative deps dir: src_dir is derived from
        # download_engine.__file__, so <iso>/core/download_engine.py makes
        # the fallback candidates <iso>/deps/omega_factor{-aarch64,} only.
        iso_deps = Path(self.tmp) / "iso" / "deps"
        fake_module = Path(self.tmp) / "iso" / "core" / "download_engine.py"

        def isolate(resource_candidate):
            return (
                patch("utils.helpers.resource_path", return_value=resource_candidate),
                patch.object(download_engine, "__file__", str(fake_module)),
                patch("core.download_engine.shutil.which", return_value=None),
            )

        # Simulated aarch64 host, x86_64 ELF at every candidate: rejected.
        fake_elf(iso_deps, "omega_factor-aarch64", 62)
        fake_elf(iso_deps, "omega_factor", 62)
        rp, mf, which = isolate(x86_elf)
        with rp, mf, which, \
             patch("core.download_engine.platform.machine", return_value="aarch64"):
            self.assertIsNone(download_engine.find_omega_binary())

        # Simulated aarch64 host with a genuine ARM ELF: accepted (presence
        # simulated by header only - nothing is executed).
        fake_elf(iso_deps, "omega_factor-aarch64", 183)
        fake_elf(iso_deps, "omega_factor", 183)
        rp, mf, which = isolate(arm_elf)
        with rp, mf, which, \
             patch("core.download_engine.platform.machine", return_value="aarch64"):
            self.assertEqual(download_engine.find_omega_binary(), str(arm_elf))

        # Simulated x86_64 host with an x86_64 ELF: accepted.
        rp, mf, which = isolate(x86_elf)
        with rp, mf, which, \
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

    def test_success_path_emits_plan_preview_line(self):
        from core.omega_query import OmegaQueryResult

        task = self._start("success")
        plan = OmegaQueryResult(
            ok=True,
            data={
                "fetch_wire_bytes": 2048,
                "total_bytes": 4096,
                "reused_bytes": 0,
                "skipped_bytes": 0,
                "staging_peak_bytes": 4096,
                "would_remove": [],
                "pruning_deferred": False,
                "unknown_legacy": [],
            },
            returncode=0,
        )
        with patch("core.omega_query.omega_plan", return_value=plan):
            task.run(self.game_data, ["481"], self.tmp)
        self.assertTrue(
            any(line.startswith("Plan:") for line in self.events["progress"]),
            f"expected a Plan: preview line, got {self.events['progress']}",
        )
        self.assertIsNotNone(task.last_plan_preview)
        self.assertEqual(self.events["completed"], 1)
        self.assertTrue(Path(self.fake_dir, "argv.json").exists())

    def test_partial_skipped_depots_fail_before_launch(self):
        # Audit bug: one selected depot fails manifest prep while another
        # downloads fine. Omega must fail before launching the worker so a
        # partial install is never produced or finalized.
        task = self._start("success")

        def fake_prepare_partial(_self, game_data, selected, dest_path, proxy_url=None, require_dotnet=True, **_kw):
            _self.download_dir = self.out_dir
            _self.temp_file_list = None
            _self.temp_file_lists = []
            return PreparedDownload(
                depots=(
                    PreparedDepot(
                        depot_id="481",
                        manifest_id="999",
                        manifest_file_path=self.manifest_file,
                        depot_keys_path=self.keys_file,
                        download_dir=self.out_dir,
                        size=1000,
                        max_downloads=8,
                    ),
                ),
                skipped_depots=("482",),
                app_id="480",
                download_dir=self.out_dir,
            )

        with patch.object(DownloadDepotsTask, "_prepare_downloads", fake_prepare_partial):
            task.run(self.game_data, ["481", "482"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, RuntimeError)
        self.assertIn("Download incomplete", msg)
        self.assertIn("482", msg)
        # Fail-before-launch: the fake worker was never invoked.
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())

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

    def test_omega_never_trains_legacy_autotune(self):
        # Legacy external autotune is removed entirely: Omega carries no
        # learning hook and its argv never contains a settings-derived
        # -max-downloads (internal worker AIMD only, via -auto-downloads).
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        self.assertFalse(hasattr(task, "_learn_auto_tune"))
        self.assertFalse(hasattr(task, "_auto_used_n"))
        # The dead utils.auto_tune module itself was retired with the
        # feature (no production references remained anywhere in src/).
        import importlib.util

        self.assertIsNone(importlib.util.find_spec("utils.auto_tune"))
        argv = task._build_argv(
            "omega_factor",
            {"appid": "480"},
            PreparedDownload(
                depots=(
                    PreparedDepot(
                        depot_id="481",
                        manifest_id="999",
                        manifest_file_path=self.manifest_file,
                        depot_keys_path=self.keys_file,
                        download_dir=self.out_dir,
                        max_downloads=13,
                    ),
                ),
                app_id="480",
                download_dir=self.out_dir,
            ),
            None,
            settings=None,
        )
        self.assertIn("-auto-downloads", argv)
        self.assertNotIn("-max-downloads", argv)
        # settings=None -> explicit unlimited snapshot, still always passed.
        self.assertEqual(argv[argv.index("-speed-limit") + 1], "0")

    def test_failure_path_emits_error(self):
        task = self._start("fail")
        task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, RuntimeError)
        self.assertIn("synthetic depot failure", msg)

    def test_worker_secret_echo_redacted_from_all_signals(self):
        # Real fake-worker subprocess echoes a credential-bearing proxy URL
        # in chunk/depot failure messages: no progress/error/speed signal
        # may ever carry the secret (host endpoint may remain visible).
        task = self._start("secret_echo")
        task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        joined = "\n".join(
            self.events["progress"]
            + self.events["speed"]
            + [str(e[1]) for e in self.events["error"]]
        )
        self.assertNotIn("s3cret", joined)
        self.assertNotIn("alice", joined)
        self.assertIn("127.0.0.1:1080", joined)

    def test_prep_required_proxy_refusal_never_spawns_child(self):
        # Actual run() with REAL prep: a proxy is required for this job,
        # the manifest exists nowhere locally, and the (old-signature)
        # providers cannot route per-client — prep must fail closed to
        # local-only, the job errors, and no worker child is spawned.
        task = OmegaDownloadTask()
        events = {"progress": [], "error": [], "completed": 0}
        task.progress.connect(events["progress"].append)
        task.error.connect(events["error"].append)
        task.completed.connect(
            lambda: events.__setitem__("completed", events["completed"] + 1)
        )

        class _FakeSettings:
            def value(self, key, default=None, type=None):
                if type is bool:
                    return bool(default)
                return default

        gen_calls, dl_calls = [], []

        def fake_gen_old(depot_id, manifest_id, depot_key=None):
            gen_calls.append(depot_id)
            return (b"valid-bytes", None)

        def fake_dl_old(app_id, branch="public", force_update=True):
            dl_calls.append(app_id)
            return (None, "should-not-be-called")

        game_data = {
            "appid": "480",
            "game_name": "Fake",
            "manifests": {"481": "999"},
            "depots": {"481": {"key": "ab" * 32, "size": "1000"}},
        }
        from utils.helpers import get_base_path as _gbp
        _cached_481 = _gbp() / "manifests" / "481_999.manifest"
        if _cached_481.exists():
            _cached_481.unlink()
        fake_dir = Path(self.tmp) / "refusal-fake"
        fake_dir.mkdir()
        os.environ["FAKE_OMEGA_DIR"] = str(fake_dir)
        with patch.object(
            DownloadDepotsTask, "_setup_stealth_proxy",
            return_value="socks5h://alice:s3cret@127.0.0.1:1080",
        ), patch.object(DownloadDepotsTask, "_cleanup_stealth_proxy", return_value=None), \
             patch.object(DownloadDepotsTask, "_cleanup_temp_files", return_value=None), \
             patch.object(DownloadDepotsTask, "_copy_manifests_to_steam_depotcache", return_value=None), \
             patch.object(omega_mod, "find_omega_binary", return_value=self.fake_bin), \
             patch("utils.settings.get_settings", return_value=_FakeSettings()), \
             patch("core.tasks.download_depots_task.get_settings", return_value=_FakeSettings()), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("core.morrenus_api.generate_single_manifest", fake_gen_old), \
             patch("core.morrenus_api.download_manifest", fake_dl_old):
            task.run(game_data, ["481"], self.tmp)
        self.assertEqual(events["completed"], 0)
        self.assertEqual(len(events["error"]), 1)
        self.assertIn("Unable to obtain valid manifests", events["error"][0][1])
        self.assertEqual(gen_calls, [])
        self.assertEqual(dl_calls, [])
        self.assertFalse((fake_dir / "argv.json").exists(), "no child may spawn")

    def test_fresh_launch_refuses_bound_unfinished_attempt_without_staging(self):
        # Cancelled attempt left a bound spec; a fresh verify must refuse
        # BEFORE staging a new intent or spawning the worker, carrying the
        # inspected job on the typed conflict error.
        from core.omega_resume import build_install_intent, key_fingerprint

        intent = build_install_intent(
            {
                "appid": "480",
                "game_name": "Fake",
                "installdir": "game",
                "buildid": "888",
                "branch": "public",
            },
            ["481"],
            manifests={"481": "999"},
        )
        intent = dict(intent, worker_job_id="j-bound")
        spec_path = Path(self.out_dir) / ".omega" / "job.json"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec = {
            "schema_version": 1,
            "status": "running",
            "saved_unix": 1700000000,
            "job_id": "j-bound",
            "install_intent": intent,
            "request": {
                "app_id": 480,
                "depots": [
                    {
                        "depot_id": 481,
                        "manifest_id": 999,
                        "manifest_path": self.manifest_file,
                        "key_hex": "ab" * 32,
                    }
                ],
                "output_dir": self.out_dir,
                "verify": True,
                "filelist": None,
                "servers": {"kind": "directory"},
                "proxy_present": False,
            },
            "key_fingerprints": {"481": key_fingerprint("ab" * 32)},
        }
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        original_spec = spec_path.read_text(encoding="utf-8")
        keep_file = Path(self.out_dir) / "game.pak"
        keep_file.write_bytes(b"keep")

        task = self._start("success")
        task.run(self.game_data, ["481"], self.tmp)

        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, payload, _ = self.events["error"][0]
        self.assertIs(kind, omega_mod.OmegaJobConflictError)
        self.assertIsInstance(payload, omega_mod.OmegaJobConflictError)
        self.assertEqual(payload.omega_job.app_id, "480")
        self.assertEqual(payload.omega_job.job_id, "j-bound")
        self.assertIn("unfinished attempt", str(payload))
        # No spawn, no staging, saved attempt + installed files untouched.
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())
        self.assertIsNone(task._staged_intent_path)
        self.assertEqual(spec_path.read_text(encoding="utf-8"), original_spec)
        self.assertTrue(keep_file.exists())

    def test_omega_conflict_finishes_failed_and_offers_recovery_after_cleanup(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from managers.task_manager import TaskManager

        job = SimpleNamespace(app_id="480", job_id="j-bound")
        calls = []
        tm = TaskManager.__new__(TaskManager)
        tm.is_processing = True
        tm.is_cancelling = False
        tm._error_reported_for_job = False
        tm._job_failed = False
        tm._pending_omega_conflict_job = None
        tm.download_runner = MagicMock()
        tm.is_awaiting_download_stop = True
        tm.download_task = MagicMock()
        tm.download_task._omega_conflict_job = job
        tm.game_data = {"appid": "480"}
        session = MagicMock()
        tm._download_status_session = lambda: session

        def _fake_finished():
            calls.append("finished")
            tm.is_processing = False

        tm.job_finished = _fake_finished
        mw = MagicMock()
        tm.main_window = mw

        def _offer(jobs, omega_conflict=False):
            calls.append(("offer", list(jobs), omega_conflict))

        mw._on_incomplete_omega_jobs_found.side_effect = _offer
        mw.job_queue.check_if_safe_to_start_next_job.side_effect = (
            lambda: calls.append("check")
        )

        err = omega_mod.OmegaJobConflictError("conflict", job)
        tm._handle_task_error((omega_mod.OmegaJobConflictError, err, None))

        self.assertTrue(tm._job_failed)
        session.fail.assert_called_once_with(err)
        # Cleanup still pending (runner active): no prompt, no dispatch yet.
        self.assertEqual(calls, ["finished"])
        self.assertIs(tm._pending_omega_conflict_job, job)

        tm._on_download_task_stopped()

        self.assertIsNone(tm._pending_omega_conflict_job)
        self.assertEqual(calls[1], ("offer", [job], True))
        self.assertGreater(calls.index("check"), 1)

    def _conflict_offer_tm(self, calls):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from managers.task_manager import TaskManager

        job = SimpleNamespace(app_id="480", job_id="j-bound")
        tm = TaskManager.__new__(TaskManager)
        tm.is_processing = False
        tm.is_cancelling = False
        tm._pending_omega_conflict_job = job
        tm._omega_conflict_offer_in_flight = False
        tm._omega_conflict_retry_scheduled = False
        tm.download_runner = None
        tm.is_awaiting_download_stop = False
        tm.download_task = MagicMock()
        tm.game_data = {"appid": "480"}
        mw = MagicMock()
        tm.main_window = mw
        mw.job_queue.check_if_safe_to_start_next_job.side_effect = (
            lambda: calls.append("check")
        )
        return tm, mw, job

    def test_omega_conflict_offer_raise_keeps_stash_holds_dispatch_and_retries(self):
        from unittest.mock import MagicMock, patch

        calls = []
        tm, mw, job = self._conflict_offer_tm(calls)
        mw._on_incomplete_omega_jobs_found.side_effect = RuntimeError("boom")
        tm.download_runner = MagicMock()
        tm.is_awaiting_download_stop = True
        scheduled = []
        with patch(
            "managers.task_manager.QTimer.singleShot",
            lambda ms, cb: scheduled.append((ms, cb)),
        ):
            tm._on_download_task_stopped()
        # Stash retained, stopped-tail dispatch held, one retry scheduled.
        self.assertIs(tm._pending_omega_conflict_job, job)
        self.assertEqual(calls, [])
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 5000)

        mw._on_incomplete_omega_jobs_found.side_effect = (
            lambda jobs, omega_conflict=False: calls.append(
                ("offer", list(jobs), omega_conflict)
            )
        )
        scheduled[0][1]()
        self.assertIsNone(tm._pending_omega_conflict_job)
        self.assertEqual(calls[0], ("offer", [job], True))
        self.assertIn("check", calls)

    def test_omega_conflict_offer_false_then_true_dispatches_only_after_success(self):
        from unittest.mock import patch

        calls = []
        tm, mw, job = self._conflict_offer_tm(calls)
        results = [False, False, True]

        def _offer(jobs, omega_conflict=False):
            calls.append(("offer", list(jobs), omega_conflict))
            return results.pop(0)

        mw._on_incomplete_omega_jobs_found.side_effect = _offer
        scheduled = []
        with patch(
            "managers.task_manager.QTimer.singleShot",
            lambda ms, cb: scheduled.append((ms, cb)),
        ):
            self.assertFalse(tm._offer_pending_omega_conflict())
            self.assertIs(tm._pending_omega_conflict_job, job)
            self.assertNotIn("check", calls)
            # Second failure: retry stays coalesced to a single timer.
            self.assertFalse(tm._offer_pending_omega_conflict())
            self.assertEqual(len(scheduled), 1)
            self.assertNotIn("check", calls)
            scheduled[0][1]()
        self.assertIsNone(tm._pending_omega_conflict_job)
        self.assertEqual(sum(1 for c in calls if c != "check"), 3)
        self.assertIn("check", calls)

    def test_omega_conflict_missing_offer_clears_stash_and_dispatches(self):
        calls = []
        tm, mw, job = self._conflict_offer_tm(calls)
        mw._on_incomplete_omega_jobs_found = None
        self.assertFalse(tm._offer_pending_omega_conflict())
        self.assertIsNone(tm._pending_omega_conflict_job)
        self.assertEqual(calls, ["check"])

    def test_fresh_launch_refuses_other_appid_attempt_in_same_folder(self):
        from core.omega_resume import build_install_intent, key_fingerprint

        intent = build_install_intent(
            {
                "appid": "570",
                "game_name": "OtherGame",
                "installdir": "game",
                "buildid": "888",
                "branch": "public",
            },
            ["481"],
            manifests={"481": "999"},
        )
        intent = dict(intent, worker_job_id="j-other")
        spec_path = Path(self.out_dir) / ".omega" / "job.json"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec = {
            "schema_version": 1,
            "status": "running",
            "saved_unix": 1700000000,
            "job_id": "j-other",
            "install_intent": intent,
            "request": {
                "app_id": 570,
                "depots": [
                    {
                        "depot_id": 481,
                        "manifest_id": 999,
                        "manifest_path": self.manifest_file,
                        "key_hex": "ab" * 32,
                    }
                ],
                "output_dir": self.out_dir,
                "verify": True,
                "filelist": None,
                "servers": {"kind": "directory"},
                "proxy_present": False,
            },
            "key_fingerprints": {"481": key_fingerprint("ab" * 32)},
        }
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        original_spec = spec_path.read_text(encoding="utf-8")

        task = self._start("success")
        task.run(self.game_data, ["481"], self.tmp)

        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, payload, _ = self.events["error"][0]
        self.assertIs(kind, RuntimeError)
        self.assertIsNot(kind, omega_mod.OmegaJobConflictError)
        self.assertIn("another", str(payload))
        self.assertIn("570", str(payload))
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())
        self.assertIsNone(task._staged_intent_path)
        self.assertEqual(spec_path.read_text(encoding="utf-8"), original_spec)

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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
        self.assertEqual(pcts, [25, 50, 75, 99, 100])
        self.assertEqual(task.actual_download_bytes_for_this_job, 500)

    def _pct_harness(self, lines):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        task._read_events()  # success=False endings return False by design
        return task, pcts

    def test_intact_verify_gradual_hash_pct(self):
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 10000, "total_files": 1},
        ]
        for verified in (2000, 5000, 8000):
            lines.append(
                {"type": "progress", "depot_id": 481, "completed_bytes": 0,
                 "total_bytes": 10000, "wire_bytes_total": 0,
                 "verified_bytes": verified, "hashing_bytes": verified,
                 "reused_bytes": 0, "planned_wire_bytes": 0}
            )
        lines.append(
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0}
        )
        _task, pcts = self._pct_harness(lines)
        self.assertEqual(pcts, [20, 50, 80])
        self.assertNotIn(100, pcts)

    def test_corrupt_handover_no_snap_back(self):
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 1},
            {"type": "phase", "depot_id": 481, "filename": "big.bin", "phase": "hashing"},
            {"type": "progress", "depot_id": 481, "completed_bytes": 0,
             "total_bytes": 10000, "wire_bytes_total": 0,
             "verified_bytes": 9000, "hashing_bytes": 9000,
             "reused_bytes": 0, "planned_wire_bytes": 4000},
            {"type": "file_plan", "depot_id": 481, "filename": "big.bin", "fetch_chunks": 2, "fetch_wire_bytes": 4000, "reused_bytes": 6000},
            {"type": "progress", "depot_id": 481, "completed_bytes": 6000,
             "total_bytes": 10000, "wire_bytes_total": 0,
             "verified_bytes": 10000, "hashing_bytes": 0,
             "reused_bytes": 6000, "planned_wire_bytes": 4000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 2000, "wire_bytes_total": 1000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 2000, "wire_bytes_total": 2000},
            {"type": "depot_finished", "depot_id": 481, "files_completed": 1, "files_skipped": 0, "files_removed": 0, "bytes_downloaded": 4000},
            {"type": "job_finished", "job_id": "j1", "success": True, "wire_bytes": 2000, "chunks_fetched": 2, "retries": 0},
        ]
        _task, pcts = self._pct_harness(lines)
        self.assertEqual(pcts, sorted(pcts), "pct sequence must be monotonic")
        self.assertEqual(pcts[0], 90)
        self.assertEqual(pcts[-1], 100)
        self.assertEqual(pcts.count(100), 1)

    def test_multi_depot_hash_ticks_before_any_completed(self):
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 2},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 1, "total_bytes": 5000, "total_compressed_bytes": 5000, "total_files": 1},
            {"type": "depot_started", "depot_id": 482, "manifest_id": 2, "total_bytes": 5000, "total_compressed_bytes": 5000, "total_files": 1},
        ]
        for did, verified in ((481, 2500), (482, 2500), (481, 5000)):
            lines.append(
                {"type": "progress", "depot_id": did, "completed_bytes": 0,
                 "total_bytes": 5000, "wire_bytes_total": 0,
                 "verified_bytes": verified, "hashing_bytes": verified,
                 "reused_bytes": 0, "planned_wire_bytes": 0}
            )
        lines.append(
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0}
        )
        _task, pcts = self._pct_harness(lines)
        self.assertEqual(pcts[:3], [25, 50, 75])
        self.assertTrue(all(p < 100 for p in pcts))

    def test_fresh_job_completed_tracks_not_cumulative_verified(self):
        # Reviewer repro regression: cumulative verified (probe+commit
        # lumps) must NOT saturate the bar; with hashing=0 (no probe in
        # flight) pct tracks completed only.
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 10000, "total_files": 10},
        ]
        for i in range(1, 11):
            lines.append(
                {"type": "progress", "depot_id": 481, "completed_bytes": i * 1000,
                 "total_bytes": 10000, "wire_bytes_total": i * 1000,
                 "verified_bytes": i * 1000, "hashing_bytes": 0,
                 "reused_bytes": 0, "planned_wire_bytes": 10000}
            )
        lines.append(
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 10000, "chunks_fetched": 10, "retries": 0}
        )
        _task, pcts = self._pct_harness(lines)
        self.assertEqual(pcts, [10, 20, 30, 40, 50, 60, 70, 80, 90, 99])
        self.assertEqual(pcts[4], 50)

    def test_inflight_hashing_drop_holds_monotonic(self):
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 0,
             "total_bytes": 10000, "wire_bytes_total": 0,
             "verified_bytes": 5000, "hashing_bytes": 5000,
             "reused_bytes": 0, "planned_wire_bytes": 4000},
            # Probe-end snapshot: in-flight hashing drops to 0 before
            # FilePlan credit lands; bar must hold (no emit below 50).
            {"type": "progress", "depot_id": 481, "completed_bytes": 0,
             "total_bytes": 10000, "wire_bytes_total": 0,
             "verified_bytes": 10000, "hashing_bytes": 0,
             "reused_bytes": 0, "planned_wire_bytes": 4000},
            {"type": "file_plan", "depot_id": 481, "filename": "big.bin", "fetch_chunks": 2, "fetch_wire_bytes": 4000, "reused_bytes": 6000},
            {"type": "progress", "depot_id": 481, "completed_bytes": 6000,
             "total_bytes": 10000, "wire_bytes_total": 0,
             "verified_bytes": 10000, "hashing_bytes": 0,
             "reused_bytes": 6000, "planned_wire_bytes": 4000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 2000, "wire_bytes_total": 2000},
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 2000, "chunks_fetched": 1, "retries": 0},
        ]
        _task, pcts = self._pct_harness(lines)
        self.assertEqual(pcts, sorted(pcts))
        self.assertEqual(pcts[0], 50)
        self.assertTrue(all(p >= 50 for p in pcts), pcts)
        self.assertIn(80, pcts)

    def _stats_run(self, lines):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        stats = []
        task.stats_update.connect(stats.append)
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        clock = {"v": 1000.0}

        def step_time():
            clock["v"] += 0.6
            return clock["v"]

        with patch("core.tasks.omega_download_task.time.time", side_effect=step_time):
            task._read_events()
        return stats

    def test_stats_update_network_peak_disk(self):
        def _progress(wire, verified, completed):
            return {
                "type": "progress", "depot_id": 481, "completed_bytes": completed,
                "total_bytes": 10000, "wire_bytes_total": wire,
                "verified_bytes": verified, "hashing_bytes": verified,
                "reused_bytes": 0, "planned_wire_bytes": 4000,
            }

        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 2},
            _progress(0, 2000, 0),
            _progress(200000, 2000, 0),
            _progress(200000, 2000, 3000),
            {"type": "chunk_completed", "depot_id": 481, "bytes": 1000, "wire_bytes_total": 200000},
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 200000, "chunks_fetched": 1, "retries": 0},
        ]
        stats = self._stats_run(lines)
        self.assertGreaterEqual(len(stats), 2)
        # Hashing-only first sample: disk rate from verified delta, no wire.
        self.assertGreater(stats[0]["disk_bps"], 0)
        self.assertEqual(stats[0]["network_bps"], 0)
        # Peak tracks the max network EMA and never drops below it.
        peak = max(s["peak_bps"] for s in stats)
        self.assertGreater(peak, 0)
        self.assertEqual(peak, max(s["peak_bps"] for s in stats))
        self.assertTrue(all(s["peak_bps"] >= s["network_bps"] for s in stats))
        self.assertTrue(any(s["network_bps"] > 0 for s in stats))
        # Completed-delta disk activity after the completed tick.
        self.assertEqual(stats[-1]["completed_bytes"], 3000)
        self.assertEqual(stats[-1]["total_bytes"], 10000)
        self.assertEqual(stats[-1]["wire_planned"], 4000)
        for key in ("network_bps", "peak_bps", "disk_bps", "eta_text",
                    "wire_completed", "wire_planned", "completed_bytes", "total_bytes"):
            self.assertIn(key, stats[-1])

    def test_stats_peak_resets_per_run(self):
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 0,
             "total_bytes": 10000, "wire_bytes_total": 200000,
             "verified_bytes": 0, "hashing_bytes": 0,
             "reused_bytes": 0, "planned_wire_bytes": 4000},
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 200000, "chunks_fetched": 0, "retries": 0},
        ]
        first = self._stats_run(lines)
        second = self._stats_run(lines)
        self.assertGreater(first[0]["peak_bps"], 0)
        self.assertEqual(second[0]["peak_bps"], first[0]["peak_bps"])

    def test_stats_wire_ema_decays_on_zero_delta_and_passive_gated(self):
        def _progress(wire):
            return {
                "type": "progress", "depot_id": 481, "completed_bytes": 0,
                "total_bytes": 10000, "wire_bytes_total": wire,
                "verified_bytes": 0, "hashing_bytes": 0,
                "reused_bytes": 0, "planned_wire_bytes": 4000,
            }

        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 1},
            _progress(600000),
            _progress(600000),
            _progress(600000),
            _progress(600000),
            _progress(600000),
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 600000, "chunks_fetched": 0, "retries": 0},
        ]
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        stats = []
        task.stats_update.connect(stats.append)
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        clock = {"v": 1000.0}

        def step_time():
            clock["v"] += 0.6
            return clock["v"]

        with patch("core.tasks.omega_download_task.time.time", side_effect=step_time):
            task._read_events()
        self.assertGreaterEqual(len(stats), 2)
        first_net = stats[0]["network_bps"]
        self.assertGreater(first_net, 0)
        # Four zero-delta samples decay the EMA well below peak.
        self.assertLess(stats[-1]["network_bps"], 0.25 * stats[-1]["peak_bps"])
        self.assertGreater(stats[-1]["peak_bps"], 0)
        # Passive observation only ever saw the one fresh-wire sample.
        self.assertLessEqual(task._passive_obs_samples, 1)

    def test_stats_disk_first_sample_not_diluted_by_long_gap(self):
        def _progress(verified):
            return {
                "type": "progress", "depot_id": 481, "completed_bytes": 0,
                "total_bytes": 10000, "wire_bytes_total": 0,
                "verified_bytes": verified, "hashing_bytes": verified,
                "reused_bytes": 0, "planned_wire_bytes": 4000,
            }

        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 10000, "total_compressed_bytes": 4000, "total_files": 1},
            _progress(0),
            _progress(100000),
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
        ]
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        stats = []
        task.stats_update.connect(stats.append)
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        clock = {"v": 1000.0}

        def slow_time():
            clock["v"] += 2.0
            return clock["v"]

        with patch("core.tasks.omega_download_task.time.time", side_effect=slow_time):
            task._read_events()
        self.assertTrue(stats)
        # First positive delta seeded at nominal 0.5s => 200000 bps;
        # actual-dt seeding over the 2s sample gap would give 50000.
        self.assertGreaterEqual(stats[-1]["disk_bps"], 150000)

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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
            "Hashing HallsOfTorment.pck... | Auto",
        )
        fast = omega_mod._format_heartbeat(3 * 1024 * 1024, "downloading depot 481")
        self.assertIn("Speed: 3.0 MB/s", fast)
        self.assertIn("Downloading depot 481", fast)

        task = OmegaDownloadTask()
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            b'{"type":"job_started","job_id":"j","depots":1}\n'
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
        cmds = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_file_path="a.manifest",
                    cell_id=42,
                ),
                PreparedDepot(
                    depot_id="482",
                    manifest_id="777",
                    manifest_file_path="b.manifest",
                ),
            ),
            app_id="480",
            download_dir=self.out_dir,
        )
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

    def test_proxy_rotation_reuses_run_start_speed_snapshot(self):
        # Next-job semantics: the cap is frozen at run start; a settings
        # edit mid-job (here: 7 -> 99 MB/s during rotation setup) must not
        # change the in-process rotation resume.
        task = self._start("rotate_resume")

        class _FakeSettings:
            def __init__(self):
                self.speed_mbps = 7

            def value(self, key, default=None, type=None):
                if key == "download_speed_limit_mbps":
                    return self.speed_mbps
                if type is bool:
                    return bool(default)
                return default

        fake_settings = _FakeSettings()
        proxies = ["socks5h://127.0.0.1:1081", "socks5h://127.0.0.1:1082"]

        def setup_proxy(*_a, **_kw):
            url = proxies.pop(0)
            if not proxies:
                fake_settings.speed_mbps = 99
            return url

        with patch("utils.settings.get_settings", return_value=fake_settings), \
             patch.object(DownloadDepotsTask, "_setup_stealth_proxy", side_effect=setup_proxy):
            task.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        hist = json.loads(Path(self.fake_dir, "invocations.json").read_text())
        self.assertEqual(len(hist), 2)
        for invocation in hist:
            self.assertEqual(
                invocation[invocation.index("-speed-limit") + 1], "7000000", invocation
            )
            self.assertNotIn("-max-downloads", invocation)
        self.assertIn("-auto-downloads", hist[0])
        # Configured snapshot is immutable for the run even though the
        # workers reported effective caps of 123/99 MB/s for display.
        self.assertEqual(task._configured_speed_limit_bps, 7_000_000)
        self.assertEqual(task._speed_limit_bps, 123_000_000)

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
        from steam.core.manifest import DepotManifest

        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        tmp_man_dir = os.path.join(self.tmp, "mistwalker_manifests")
        os.makedirs(tmp_man_dir, exist_ok=True)
        Path(tmp_man_dir, "481_999.manifest").write_bytes(dm.serialize(compress=False))
        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"):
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
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("core.tasks.download_workshop_task.get_dotnet_path", return_value=None), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=wproc) as wpopen, \
             patch.object(wt, "fetch_manifest", return_value={"appid": "480", "manifest_id": "999", "depot_key": "ab" * 32, "manifest_path": self.manifest_file}), \
             patch.object(wt, "key_exists", return_value=True):
            wt.run({"wids": ["111"], "api_key": "k", "max_downloads": 4, "steam_integration": False, "dest_path": self.out_dir})
        wcmd = wpopen.call_args[0][0]
        self.assertEqual(wcmd[0], self.fake_bin)
        self.assertIn("-ugc", wcmd)
        self.assertIn("-auto-downloads", wcmd)
        self.assertIn("-speed-limit", wcmd)
        self.assertNotIn("-max-downloads", wcmd)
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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
            {"type": "job_started", "job_id": "j1", "depots": 1},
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
        self.assertEqual(speeds[-1], "Paused | waiting to resume... | Auto")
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
        self.assertEqual(speeds, ["Paused | waiting to resume... | Auto"], speeds)

        task.toggle_pause(False)
        self.assertFalse(task._is_paused)
        self.assertIn(b'"cmd": "resume"', proc.stdin.getvalue())

    # -- required-proxy resume gate -------------------------------------------

    def _write_spec_fixture(self, job_id="j-spec", proxy_present=True, intent=None):
        """Write a saved Rust spec matching _resume_game_data on disk."""
        manifest482 = Path(self.tmp) / "482_888.manifest"
        manifest482.write_bytes(_make_manifest_bytes(482, 888))
        omega_dir = Path(self.out_dir) / ".omega"
        omega_dir.mkdir(parents=True, exist_ok=True)
        spec = {
            "schema_version": 1,
            "status": "running",
            "saved_unix": 1700000000,
            "job_id": job_id,
            "request": {
                "app_id": 480,
                "depots": [
                    {"depot_id": 481, "manifest_id": 999,
                     "manifest_path": self.manifest_file, "key_hex": ""},
                    {"depot_id": 482, "manifest_id": 888,
                     "manifest_path": str(manifest482), "key_hex": ""},
                ],
                "output_dir": self.out_dir,
                "verify": False,
                "filelist": None,
                "proxy_present": proxy_present,
                "proxy_required": proxy_present,
            },
            "key_fingerprints": {},
            "install_intent": intent,
        }
        (omega_dir / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        return manifest482

    def _resume_game_data(self, proxy_required=True, keys_complete=True):
        from core.omega_resume import build_install_intent

        intent = build_install_intent(
            {"appid": "480", "game_name": "Fake", "buildid": "555"},
            ["481", "482"],
            manifests={"481": "999", "482": "888"},
            proxy_required=proxy_required,
            output_dir=self.out_dir,
        )
        manifest482 = self._write_spec_fixture(intent=intent, proxy_present=proxy_required)
        return {
            "appid": "480",
            "game_name": "Fake",
            "from_omega_resume": True,
            "_omega_resume_output_dir": self.out_dir,
            "_omega_resume_job_id": "j-spec",
            "_omega_intent_id": intent["intent_id"],
            "_omega_resume_proxy_required": proxy_required,
            "_omega_proxy_gate_pending": proxy_required,
            "_omega_install_intent": intent,
            "_resume_keys": {"481": "ab" * 32, "482": "ab" * 32} if keys_complete else {},
            "_omega_resume_spec_depots": [
                {"depot_id": "481", "manifest_id": "999", "manifest_path": self.manifest_file},
                {"depot_id": "482", "manifest_id": "888", "manifest_path": str(manifest482)},
            ]
            if keys_complete
            else [],
        }

    def test_build_resume_argv_direct_flag_only_on_explicit_consent(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        direct = task._build_resume_argv("/bin/omega", "keys.txt", None, allow_direct_resume=True)
        self.assertIn("--allow-direct-resume", direct)
        self.assertNotIn("-proxy", direct)
        proxied = task._build_resume_argv(
            "/bin/omega", "keys.txt", "socks5h://127.0.0.1:1080", allow_direct_resume=True
        )
        self.assertIn("socks5h://127.0.0.1:1080", proxied)
        self.assertNotIn("--allow-direct-resume", proxied)
        plain = task._build_resume_argv("/bin/omega", "keys.txt", None)
        self.assertNotIn("--allow-direct-resume", plain)
        self.assertTrue(all("false" not in a.lower() for a in direct))

    def test_required_proxy_resume_explicit_direct_uses_rust_resume(self):
        task = self._start("success")
        prep_calls = []

        def counting_prepare(_self, *a, **kw):
            prep_calls.append((a, kw))
            raise AssertionError("prep must not run when the saved spec is complete")

        prompt_kwargs = {}

        def fake_prompt(msg, **kw):
            prompt_kwargs.update(kw)
            return "direct"

        from core.omega_resume import write_install_intent

        game_data = self._resume_game_data()
        write_install_intent(self.out_dir, game_data["_omega_install_intent"])
        with patch.object(DownloadDepotsTask, "_prepare_downloads", counting_prepare), \
             patch.object(DownloadDepotsTask, "_setup_stealth_proxy", return_value=None), \
             patch("utils.kuroko.prompt_stealth_fallback", side_effect=fake_prompt):
            task.run(game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        self.assertEqual(self.events["error"], [])
        self.assertEqual(prep_calls, [])
        self.assertEqual(prompt_kwargs.get("on_timeout"), "cancel")
        argv = json.loads(Path(self.fake_dir, "argv.json").read_text())
        self.assertEqual(argv[1], "resume")
        self.assertIn("--allow-direct-resume", argv)
        self.assertNotIn("-proxy", argv)
        self.assertIn("-depotkeys", argv)
        # Exact attempt binding + recovery-only scope for Rust.
        self.assertIn("-expected-job", argv)
        self.assertEqual(argv[argv.index("-expected-job") + 1], "j-spec")
        self.assertIn("-expected-intent", argv)
        self.assertIn("-remaining-only", argv)
        # Intent retained full desired set in payload/spec; marker written.
        self.assertEqual(
            game_data["_omega_install_intent"]["desired_depot_ids"], ["481", "482"]
        )
        self.assertTrue((Path(self.out_dir) / ".omega" / "pending-finalization.json").exists())

    def test_required_proxy_resume_cancel_fails_closed_before_prep(self):
        task = self._start("success")
        prep_calls = []

        def counting_prepare(_self, *a, **kw):
            prep_calls.append((a, kw))
            raise AssertionError("prep must not run without a transport decision")

        with patch.object(DownloadDepotsTask, "_prepare_downloads", counting_prepare), \
             patch.object(DownloadDepotsTask, "_setup_stealth_proxy", return_value=None), \
             patch("utils.kuroko.prompt_stealth_fallback", return_value="cancel") as prompt_mock:
            task.run(self._resume_game_data(), ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, InterruptedError)
        self.assertIn("required a proxy", msg)
        self.assertEqual(prep_calls, [])
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())
        self.assertEqual(prompt_mock.call_args.kwargs.get("on_timeout"), "cancel")

    def test_required_proxy_resume_replacement_proxy_stays_proxied(self):
        task = self._start("success")
        with patch.object(
            DownloadDepotsTask, "_setup_stealth_proxy",
            return_value="socks5h://127.0.0.1:1082",
        ), patch("utils.kuroko.prompt_stealth_fallback") as prompt_mock:
            task.run(self._resume_game_data(), ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        prompt_mock.assert_not_called()
        argv = json.loads(Path(self.fake_dir, "argv.json").read_text())
        self.assertEqual(argv[1], "resume")
        self.assertIn("socks5h://127.0.0.1:1082", argv)
        self.assertNotIn("--allow-direct-resume", argv)

    def test_required_proxy_resume_missing_inputs_fail_closed_no_fresh_fallback(self):
        # ONE PATH: saved attempts never fall back to a fresh prep
        # download — even with explicit Direct consent, missing exact
        # keys/manifests fail closed before prep/network/spawn.
        task = self._start("success")
        prep_calls = []

        def counting_prepare(_self, *a, **kw):
            prep_calls.append((a, kw))
            raise AssertionError("prep must not run for a saved attempt with missing inputs")

        with patch.object(DownloadDepotsTask, "_prepare_downloads", counting_prepare), \
             patch.object(DownloadDepotsTask, "_setup_stealth_proxy", return_value=None), \
             patch("utils.kuroko.prompt_stealth_fallback", return_value="direct"):
            task.run(self._resume_game_data(keys_complete=False), ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        self.assertIn("missing locally", self.events["error"][0][1])
        self.assertIn("Refusing to create a fresh download", self.events["error"][0][1])
        self.assertEqual(prep_calls, [])
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())

    def test_required_proxy_replacement_local_miss_fails_before_prep(self):
        # Round-1 correction: with a replacement proxy selected, prep's
        # Hubcap/PICS recovery would go direct (it cannot use the proxy),
        # so a local miss must fail closed before any prep/network/spawn.
        task = self._start("success")
        prep_calls = []

        def counting_prepare(_self, *a, **kw):
            prep_calls.append((a, kw))
            raise AssertionError("prep must not run on local miss with replacement proxy")

        with patch.object(DownloadDepotsTask, "_prepare_downloads", counting_prepare), \
             patch.object(
                 DownloadDepotsTask, "_setup_stealth_proxy",
                 return_value="socks5h://127.0.0.1:1082",
             ), \
             patch("utils.kuroko.prompt_stealth_fallback") as prompt_mock:
            task.run(self._resume_game_data(keys_complete=False), ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        kind, msg, _ = self.events["error"][0]
        self.assertIs(kind, InterruptedError)
        self.assertIn("missing locally", msg)
        self.assertIn("Refusing to create a fresh download", msg)
        prompt_mock.assert_not_called()
        self.assertEqual(prep_calls, [])
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())

    def test_stop_during_required_proxy_prompt_wins(self):
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        helper = MagicMock()
        helper._setup_stealth_proxy.return_value = None
        helper._kuroko_manager = None

        def stop_then_direct(_msg, **_kw):
            task._is_running = False
            return "direct"

        with patch("utils.kuroko.prompt_stealth_fallback", side_effect=stop_then_direct):
            ok, url, direct = task._resolve_required_proxy_recovery(helper, MagicMock())
        self.assertFalse(ok)
        self.assertIsNone(url)
        self.assertFalse(direct)
        self.assertFalse(task._stealth_direct_explicit)

    def test_dispatch_binding_mismatch_aborts_before_prompt(self):
        task = self._start("success")
        game_data = self._resume_game_data()
        # A newer attempt replaced the spec while resume sat in the queue.
        spec_path = Path(self.out_dir) / ".omega" / "job.json"
        spec = json.loads(spec_path.read_text())
        spec["job_id"] = "j-newer"
        spec_path.write_text(json.dumps(spec))
        with patch("utils.kuroko.prompt_stealth_fallback") as prompt_mock:
            task.run(game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        self.assertIn("job id mismatch", self.events["error"][0][1])
        prompt_mock.assert_not_called()
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())

    def test_dispatch_same_content_different_intent_id_refused(self):
        # A competing attempt with identical content but a different
        # intent_id must never dispatch against this saved spec.
        task = self._start("success")
        game_data = self._resume_game_data()
        game_data["_omega_intent_id"] = "intent-competing"
        game_data["_omega_install_intent"] = dict(game_data["_omega_install_intent"])
        game_data["_omega_install_intent"]["intent_id"] = "intent-competing"
        with patch("utils.kuroko.prompt_stealth_fallback") as prompt_mock:
            task.run(game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        self.assertIn("intent id no longer matches", self.events["error"][0][1])
        prompt_mock.assert_not_called()
        self.assertFalse(Path(self.fake_dir, "argv.json").exists())

    def test_event_intent_mismatch_is_recorded(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.game_data = {"_omega_intent_id": "intent-mine"}
        lines = [
            {"type": "job_started", "job_id": "j-new", "depots": 1, "intent_id": "intent-other"},
            {"type": "job_finished", "job_id": "j-new", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        self.assertTrue(task._read_events())
        self.assertTrue(task._intent_mismatch)
        self.assertEqual(task._omega_worker_job_id, "j-new")

    def test_resume_keys_file_is_exclusive_per_invocation(self):
        task = OmegaDownloadTask()
        first = task._write_resume_keys_file({"481": "ab" * 32})
        second = task._write_resume_keys_file({"481": "ab" * 32})
        try:
            self.assertNotEqual(first, second)
            self.assertTrue(Path(first).exists())
            self.assertTrue(Path(second).exists())
            self.assertEqual(oct(Path(first).stat().st_mode & 0o777), "0o600")
        finally:
            for path in (first, second):
                Path(path).unlink(missing_ok=True)

    def test_pool_prompt_timeout_legacy_direct_omega_cancel(self):
        import utils.main_thread as mt
        from utils.kuroko import pool

        with patch.object(mt, "post_to_main_thread", lambda fn: None):
            # Legacy default: unanswered prompt proceeds direct (unchanged).
            self.assertEqual(pool.prompt_stealth_fallback("down", timeout=0.2), "direct")
            # Omega fail-closed: silence is not consent.
            self.assertEqual(
                pool.prompt_stealth_fallback("down", timeout=0.2, on_timeout="cancel"),
                "cancel",
            )

    def test_acquire_stealth_direct_choice_sets_explicit_flag(self):
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        helper = patch.object(DownloadDepotsTask, "_setup_stealth_proxy", side_effect=RuntimeError("down"))
        with helper, patch(
            "utils.kuroko.prompt_stealth_fallback", return_value="direct"
        ) as prompt_mock:
            ok, url = task._acquire_stealth_proxy(DownloadDepotsTask.__new__(DownloadDepotsTask), MagicMock())
        self.assertTrue(ok)
        self.assertIsNone(url)
        self.assertTrue(task._stealth_direct_explicit)
        self.assertEqual(prompt_mock.call_args.kwargs.get("on_timeout"), "cancel")

    def test_fresh_job_persists_intent_and_marker_without_secrets(self):
        task = self._start("success")
        game_data = {
            "appid": "480",
            "game_name": "Fake",
            "app_token": "SECRET-TOKEN",
            "depots": {"481": {"key": "ab" * 32}},
        }
        with patch.object(
            DownloadDepotsTask, "_setup_stealth_proxy",
            return_value="socks5h://user:pass@127.0.0.1:1080",
        ):
            task.run(game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 1)
        # Python stages outside the install; it never writes .omega state
        # pre-worker (the fake worker does not persist it like Rust does).
        self.assertFalse((Path(self.out_dir) / ".omega" / "install-intent.json").exists())
        argv = json.loads(Path(self.fake_dir, "argv.json").read_text())
        self.assertIn("-intent", argv)
        staged_path = Path(argv[argv.index("-intent") + 1])
        self.assertFalse(str(staged_path).startswith(os.path.abspath(self.out_dir)))
        self.assertFalse(staged_path.exists())  # cleaned up after the run
        intent = game_data["_omega_install_intent"]
        blob = json.dumps(intent)
        self.assertNotIn("SECRET-TOKEN", blob)
        self.assertNotIn("ab" * 32, blob)
        self.assertNotIn("pass", blob)
        self.assertEqual(intent["schema_version"], 1)
        self.assertTrue(intent["intent_id"])
        self.assertEqual(intent["desired_depot_ids"], ["481"])
        self.assertEqual(intent["manifests"], {"481": "999"})
        self.assertTrue(intent["proxy_required"])
        self.assertTrue((Path(self.out_dir) / ".omega" / "pending-finalization.json").exists())

    def test_finalization_only_completes_without_binary(self):
        from core.omega_resume import build_install_intent, write_pending_finalization

        task = OmegaDownloadTask()
        completed = []
        errors = []
        task.completed.connect(lambda: completed.append(1))
        task.error.connect(lambda e: errors.append(e))
        # Disk fixture: saved spec + bound marker for depot 481.
        intent = build_install_intent(
            {"appid": "480", "game_name": "Fake"}, ["481"], manifests={"481": "999"},
            output_dir=self.out_dir,
        )
        omega_dir = Path(self.out_dir) / ".omega"
        omega_dir.mkdir(parents=True, exist_ok=True)
        (omega_dir / "job.json").write_text(json.dumps({
            "schema_version": 1, "status": "completed", "saved_unix": 1700000000,
            "job_id": "j1",
            "request": {"app_id": 480, "depots": [
                {"depot_id": 481, "manifest_id": 999,
                 "manifest_path": self.manifest_file, "key_hex": ""}],
                "output_dir": self.out_dir, "verify": False,
                "filelist": None, "proxy_present": False, "proxy_required": False},
            "key_fingerprints": {},
            "install_intent": intent,
        }), encoding="utf-8")
        write_pending_finalization(
            self.out_dir, {"appid": "480", "game_name": "Fake"}, intent, worker_job_id="j1"
        )
        game_data = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_finalization_only": True,
            "_omega_resume_output_dir": self.out_dir,
            "_omega_resume_job_id": "j1",
            "_omega_intent_id": intent["intent_id"],
            "_omega_install_intent": intent,
        }
        with patch.object(omega_mod, "find_omega_binary", return_value=None):
            task.run(game_data, [], self.tmp)
        self.assertEqual(completed, [1])
        self.assertEqual(errors, [])

    def test_bundled_worker_intent_protocol_smoke(self):
        """Real bundled worker: staged intent binds, stale resume refused, ack works.

        Hermetic: the manifest file is deliberately missing so the job fails
        during depot preparation (no network), after the worker has durably
        bound spec+journal+intent under its lease. Skipped when no native
        bundled binary is available on this host.
        """
        import subprocess

        from core.omega_resume import build_install_intent, stage_install_intent

        candidates = [
            omega_mod.find_omega_binary(),
            str(Path(__file__).resolve().parents[1] / "src" / "core" / "omega_factor" / "target" / "release" / "omega_factor"),
            str(Path(__file__).resolve().parents[1] / "src" / "deps" / "omega_factor"),
        ]
        binary = next(
            (c for c in candidates if c and Path(c).exists() and os.access(c, os.X_OK)),
            None,
        )
        if not binary:
            self.skipTest("no executable bundled omega_factor on this host")
        try:
            help_proc = subprocess.run(
                [binary, "--help"], capture_output=True, text=True, timeout=15
            )
        except OSError as err:
            self.skipTest(f"bundled omega_factor not runnable here: {err}")
        help_text = help_proc.stdout + help_proc.stderr
        if "ack-finalized" not in help_text or "-remaining-only" not in help_text:
            self.skipTest("bundled omega_factor predates the intent protocol")

        out_dir = Path(self.out_dir)
        intent = build_install_intent(
            {"appid": "480", "game_name": "Fake"}, ["481"],
            manifests={"481": "999"}, output_dir=str(out_dir),
        )
        staged_intent, staged_path = stage_install_intent(intent, out_dir)
        try:
            self.assertEqual(oct(Path(staged_path).stat().st_mode & 0o777), "0o600")
            self.assertFalse(
                str(staged_path).startswith(os.path.abspath(str(out_dir)))
            )
            keys_path = Path(self.tmp) / "smoke_keys.txt"
            keys_path.write_text("481;" + "ab" * 32 + "\n", encoding="utf-8")
            missing_manifest = Path(self.tmp) / "481_999.manifest"
            proc = subprocess.run(
                [binary, "--machine", "--ignore-stdin-eof", "-app", "480",
                 "-depot", "481", "-manifest", "999",
                 "-manifestfile", str(missing_manifest),
                 "-depotkeys", str(keys_path), "-dir", str(out_dir),
                 "-intent", str(staged_path)],
                capture_output=True, text=True, timeout=60,
            )
        finally:
            Path(staged_path).unlink(missing_ok=True)
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        started = [e for e in events if e.get("type") == "job_started"]
        self.assertTrue(started, proc.stdout + proc.stderr)
        self.assertEqual(started[0].get("intent_id"), intent["intent_id"])
        spec = json.loads((out_dir / ".omega" / "job.json").read_text())
        self.assertEqual(spec["install_intent"]["intent_id"], intent["intent_id"])
        self.assertEqual(spec["install_intent"]["worker_job_id"], spec["job_id"])
        self.assertTrue((out_dir / ".omega" / "install-intent.json").exists())
        bound_job = spec["job_id"]

        # Stale dispatch refused under the lease before touching content.
        stale = subprocess.run(
            [binary, "resume", "--machine", "--ignore-stdin-eof", "-dir", str(out_dir),
             "-depotkeys", str(keys_path),
             "-expected-intent", intent["intent_id"], "-expected-job", "bogus-job",
             "-remaining-only"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("stale", (stale.stdout + stale.stderr).lower())

        # Ack requires durable completions for the bound job (the
        # missing-manifest fixture bound the spec but completed nothing):
        # journal the completions a successful job would have recorded.
        import struct as _struct
        import zlib as _zlib

        def _frame(rec):
            payload = json.dumps(rec).encode()
            return _struct.pack("<II", len(payload), _zlib.crc32(payload) & 0xFFFFFFFF) + payload

        with open(out_dir / ".omega" / "journal.log", "ab") as fh:
            fh.write(_frame({"kind": "depot_started", "job_id": bound_job, "depot_id": 481, "manifest_id": 999}))
            fh.write(_frame({"kind": "depot_completed", "job_id": bound_job, "depot_id": 481, "manifest_id": 999}))
            fh.write(_frame({"kind": "job_finished", "job_id": bound_job}))

        # Ack: exact pair idempotent; wrong pair refused.
        ack = subprocess.run(
            [binary, "ack-finalized", "-dir", str(out_dir),
             "-intent", intent["intent_id"], "-job", bound_job],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(ack.returncode, 0, ack.stdout + ack.stderr)
        ack2 = subprocess.run(
            [binary, "ack-finalized", "-dir", str(out_dir),
             "-intent", intent["intent_id"], "-job", bound_job],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(ack2.returncode, 0, ack2.stdout + ack2.stderr)
        done = json.loads((out_dir / ".omega" / "finalization-done.json").read_text())
        self.assertEqual(done["intent_id"], intent["intent_id"])
        self.assertEqual(done["worker_job_id"], bound_job)
        bad_ack = subprocess.run(
            [binary, "ack-finalized", "-dir", str(out_dir),
             "-intent", intent["intent_id"], "-job", "bogus-job"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(bad_ack.returncode, 0)

    def test_monotonic_progress_preserved_across_resume_retries(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)

        attempt1 = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1000, "total_compressed_bytes": 1000, "total_files": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 600, "total_bytes": 1000, "wire_bytes_total": 600},
            {"type": "job_finished", "job_id": "j1", "success": False, "wire_bytes": 600, "chunks_fetched": 1, "retries": 0},
        ]
        attempt2 = [
            {"type": "job_started", "job_id": "j2", "depots": 1},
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
        self.assertEqual(pcts, [60, 80, 99, 100])

    def test_aggregate_percentage_handles_multi_depot_staggered_start_and_zero_byte(self):
        import io
        from unittest.mock import MagicMock

        # 1. With JobPlan: Depot A completes 100 while Depot B (900) starts later -> 10% -> 55% (never 100%).
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts = []
        task.progress_percentage.connect(pcts.append)
        events = [
            {"type": "job_started", "job_id": "j-stagger", "depots": 2},
            {"type": "job_plan", "depots": 2, "total_bytes": 1000, "total_compressed_bytes": 500, "total_files": 2},
            {"type": "depot_started", "depot_id": 1, "manifest_id": 10, "total_bytes": 100, "total_compressed_bytes": 50, "total_files": 1},
            {"type": "progress", "depot_id": 1, "completed_bytes": 100, "total_bytes": 100, "wire_bytes_total": 50, "planned_wire_bytes": 50, "completed_wire_bytes": 50, "planned_files": 1},
            {"type": "depot_started", "depot_id": 2, "manifest_id": 20, "total_bytes": 900, "total_compressed_bytes": 450, "total_files": 1},
            {"type": "progress", "depot_id": 2, "completed_bytes": 450, "total_bytes": 900, "wire_bytes_total": 275, "planned_wire_bytes": 450, "completed_wire_bytes": 225, "planned_files": 1},
            {"type": "job_finished", "job_id": "j-stagger", "success": True, "wire_bytes": 500, "chunks_fetched": 2, "retries": 0},
        ]
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in events) + "\n").encode())
        self.assertTrue(task._read_events())
        self.assertEqual(pcts, [10, 55])

        # 2. Without JobPlan (older worker): hold determinate % until all requested depots start.
        task_old = OmegaDownloadTask()
        task_old.download_dir = self.out_dir
        pcts_old = []
        task_old.progress_percentage.connect(pcts_old.append)
        old_events = [
            {"type": "job_started", "job_id": "j-old", "depots": 2},
            {"type": "depot_started", "depot_id": 1, "manifest_id": 10, "total_bytes": 100, "total_compressed_bytes": 50, "total_files": 1},
            {"type": "progress", "depot_id": 1, "completed_bytes": 100, "total_bytes": 100, "wire_bytes_total": 50},
            {"type": "depot_started", "depot_id": 2, "manifest_id": 20, "total_bytes": 900, "total_compressed_bytes": 450, "total_files": 1},
            {"type": "progress", "depot_id": 2, "completed_bytes": 450, "total_bytes": 900, "wire_bytes_total": 275},
            {"type": "job_finished", "job_id": "j-old", "success": True, "wire_bytes": 500, "chunks_fetched": 2, "retries": 0},
        ]
        task_old.process = MagicMock()
        task_old.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in old_events) + "\n").encode())
        self.assertTrue(task_old._read_events())
        self.assertEqual(pcts_old, [55])

        # All bytes assembled, but verification/commit failed.
        events[-2]["completed_bytes"] = 900
        events[-1]["success"] = False
        task.process.stdout = io.BytesIO("\n".join(map(json.dumps, events)).encode())
        self.assertFalse(task._read_events())
        self.assertEqual(pcts[-1], 99)

        # 3. Zero-byte job never invents 100% from 0/0.
        task_zero = OmegaDownloadTask()
        task_zero.download_dir = self.out_dir
        pcts_zero = []
        task_zero.progress_percentage.connect(pcts_zero.append)
        zero_events = [
            {"type": "job_started", "job_id": "j-z", "depots": 1},
            {"type": "job_plan", "depots": 1, "total_bytes": 0, "total_compressed_bytes": 0, "total_files": 1},
            {"type": "depot_started", "depot_id": 1, "manifest_id": 10, "total_bytes": 0, "total_compressed_bytes": 0, "total_files": 1},
            {"type": "progress", "depot_id": 1, "completed_bytes": 0, "total_bytes": 0, "wire_bytes_total": 0, "planned_files": 1},
            {"type": "job_finished", "job_id": "j-z", "success": True, "wire_bytes": 0, "chunks_fetched": 0, "retries": 0},
        ]
        task_zero.process = MagicMock()
        task_zero.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in zero_events) + "\n").encode())
        self.assertTrue(task_zero._read_events())
        self.assertEqual(pcts_zero, [])

    def test_incremental_eta_uses_remaining_useful_wire_and_waits_for_planning(self):
        import io
        from unittest.mock import MagicMock

        # 1. Partial planning (only 1 of 2 files planned): ETA must say Calculating...
        task_part = OmegaDownloadTask()
        task_part.download_dir = self.out_dir
        speeds_part = []
        task_part.speed_update.connect(speeds_part.append)
        part_events = [
            {"type": "job_started", "job_id": "j-p", "depots": 1},
            {"type": "job_plan", "depots": 1, "total_bytes": 1_000_000_000, "total_compressed_bytes": 1_000_000_000, "total_files": 2},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1_000_000_000, "total_compressed_bytes": 1_000_000_000, "total_files": 2},
            {"type": "file_skipped", "depot_id": 481, "filename": "excluded_by_filter.bin"},
            {"type": "file_plan", "depot_id": 481, "filename": "a.bin", "fetch_chunks": 1, "fetch_wire_bytes": 50_000_000, "reused_bytes": 450_000_000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 20_000_000, "wire_bytes_total": 20_000_000, "useful_wire_bytes": 20_000_000},
            {"type": "job_finished", "job_id": "j-p", "success": True, "wire_bytes": 20_000_000, "chunks_fetched": 1, "retries": 0},
        ]
        t_clock = {"v": 1000.0}

        def step_time():
            t_clock["v"] += 0.6
            return t_clock["v"]

        task_part.process = MagicMock()
        task_part.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in part_events) + "\n").encode())
        with patch("core.tasks.omega_download_task.time.time", side_effect=step_time):
            self.assertTrue(task_part._read_events())
        self.assertTrue(speeds_part)
        self.assertTrue(all("Calculating..." in s for s in speeds_part), speeds_part)

        # 2. Complete planning with 900M reused, 100M planned download, 40M wire received
        #    (20M useful + 20M retries/dups) over 1.0s -> rate=40MB/s, remaining=80M -> ETA: 2s.
        task_inc = OmegaDownloadTask()
        task_inc.download_dir = self.out_dir
        speeds_inc = []
        task_inc.speed_update.connect(speeds_inc.append)
        inc_events = [
            {"type": "job_started", "job_id": "j-i", "depots": 1},
            {"type": "job_plan", "depots": 1, "total_bytes": 1_000_000_000, "total_compressed_bytes": 1_000_000_000, "total_files": 2},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1_000_000_000, "total_compressed_bytes": 1_000_000_000, "total_files": 2},
            {"type": "file_skipped", "depot_id": 481, "filename": "unchanged.bin"},
            {"type": "file_plan", "depot_id": 481, "filename": "delta.bin", "fetch_chunks": 2, "fetch_wire_bytes": 100_000_000, "reused_bytes": 900_000_000},
            {"type": "progress", "depot_id": 481, "completed_bytes": 920_000_000, "total_bytes": 1_000_000_000, "wire_bytes_total": 40_000_000, "verified_bytes": 500_000_000, "reused_bytes": 900_000_000, "planned_wire_bytes": 100_000_000, "completed_wire_bytes": 20_000_000, "planned_files": 2},
            {"type": "job_finished", "job_id": "j-i", "success": True, "wire_bytes": 120_000_000, "chunks_fetched": 2, "retries": 1, "verified_bytes": 500_000_000},
        ]
        # Deterministic sample_speed dt = 2.0s: 40M wire in 2.0s -> 19.1 MiB/s;
        # remaining useful 80M (not 960M compressed, not 60M retry-polluted) -> 4s.
        seq = iter([1000.0] * 11)
        task_inc.process = MagicMock()
        task_inc.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in inc_events) + "\n").encode())
        with patch("core.tasks.omega_download_task.time.time", side_effect=lambda: next(seq, 1002.0)):
            self.assertTrue(task_inc._read_events())
        self.assertTrue(any("Speed: 19.1 MB/s | ETA: 4s remaining" in s for s in speeds_inc), speeds_inc)
        self.assertEqual(task_inc.actual_download_bytes_for_this_job, 120_000_000)

    def test_wire_progress_updates_speed_and_bytes_without_inflating_pct(self):
        import io
        from unittest.mock import MagicMock

        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        pcts, speeds = [], []
        task.progress_percentage.connect(pcts.append)
        task.speed_update.connect(speeds.append)

        # In-flight wire snapshots (incl. stale out-of-order 100k) drive speed & wire bytes
        # before ChunkCompleted, without advancing assembled % or double-counting later.
        events = [
            {"type": "job_started", "job_id": "j-wire", "depots": 1},
            {"type": "job_plan", "depots": 1, "total_bytes": 1_000_000, "total_compressed_bytes": 500_000, "total_files": 1},
            {"type": "depot_started", "depot_id": 481, "manifest_id": 999, "total_bytes": 1_000_000, "total_compressed_bytes": 500_000, "total_files": 1},
            {"type": "file_plan", "depot_id": 481, "filename": "big.bin", "fetch_chunks": 1, "fetch_wire_bytes": 500_000, "reused_bytes": 0},
            {"type": "wire_progress", "wire_bytes_total": 250_000},
            {"type": "wire_progress", "wire_bytes_total": 100_000},
            {"type": "chunk_completed", "depot_id": 481, "bytes": 1_000_000, "wire_bytes_total": 500_000, "useful_wire_bytes": 500_000},
            {"type": "job_finished", "job_id": "j-wire", "success": True, "wire_bytes": 500_000, "chunks_fetched": 1, "retries": 0},
        ]
        # Before chunk_completed arrives, pcts stays [] while speeds and wire bytes are already populated.
        seen_during_wire = {}
        t_clock = {"v": 1000.0}

        def step():
            t_clock["v"] += 0.6
            return t_clock["v"]

        original_emit_speed = task._emit_speed

        def capture_speed(msg):
            if task.actual_download_bytes_for_this_job == 250_000 and "pct_at_wire" not in seen_during_wire:
                seen_during_wire["pct_at_wire"] = list(pcts)
                seen_during_wire["msg"] = msg
            original_emit_speed(msg)

        task._emit_speed = capture_speed
        task.process = MagicMock()
        task.process.stdout = io.BytesIO(("\n".join(json.dumps(x) for x in events) + "\n").encode())
        with patch("core.tasks.omega_download_task.time.time", side_effect=step):
            self.assertTrue(task._read_events())
        self.assertEqual(seen_during_wire.get("pct_at_wire"), [])
        self.assertIn("ETA:", seen_during_wire.get("msg", ""))
        self.assertEqual(len(speeds), 2, "stale wire samples must not reset the speed clock")
        self.assertEqual(pcts, [99, 100])
        self.assertEqual(task.actual_download_bytes_for_this_job, 500_000)

    def test_verify_bypasses_full_install_space_precheck_while_fresh_keeps_it(self):
        import types

        fake_usage = types.SimpleNamespace(total=200_000_000, used=195_000_000, free=5_000_000)

        def make_prep(validate_flag: bool):
            def _prep(*_args, **_kwargs):
                return PreparedDownload(
                    depots=(
                        PreparedDepot(
                            depot_id="481",
                            manifest_id="999",
                            manifest_file_path=self.manifest_file,
                            depot_keys_path=self.keys_file,
                            download_dir=self.out_dir,
                            size=100_000_000,
                            validate=validate_flag,
                            max_downloads=8,
                        ),
                    ),
                    app_id="480",
                    download_dir=self.out_dir,
                )

            return _prep

        argv_file = Path(self.fake_dir, "argv.json")
        # 1. Fresh install (validate=False) rejects inadequate space before spawning worker.
        task_fresh = self._start("success")
        argv_file.unlink(missing_ok=True)
        with patch.object(DownloadDepotsTask, "_prepare_downloads", make_prep(False)), \
             patch("core.tasks.omega_download_task.shutil.disk_usage", return_value=fake_usage):
            task_fresh.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["completed"], 0)
        self.assertEqual(len(self.events["error"]), 1)
        self.assertIn("Not enough disk space", str(self.events["error"][0][1]))
        self.assertFalse(argv_file.exists())

        # 2. Verify (validate=True) skips full-install precheck and runs worker with -validate.
        task_verify = self._start("success")
        with patch.object(DownloadDepotsTask, "_prepare_downloads", make_prep(True)), \
             patch("core.tasks.omega_download_task.shutil.disk_usage", return_value=fake_usage):
            task_verify.run(self.game_data, ["481"], self.tmp)
        self.assertEqual(self.events["error"], [])
        self.assertEqual(self.events["completed"], 1)
        self.assertIn("-validate", json.loads(argv_file.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
