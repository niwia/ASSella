#!/usr/bin/env python3
"""Unit tests for retry, failover, and cleanup control-flow in DownloadDepotsTask."""

import atexit
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

_RETRY_TEST_ROOT = tempfile.mkdtemp(prefix="ddt-retries-test-")
atexit.register(lambda: shutil.rmtree(_RETRY_TEST_ROOT, ignore_errors=True))
_RETRY_HOME = Path(_RETRY_TEST_ROOT) / "home"
(_RETRY_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_RETRY_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_RETRY_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_RETRY_HOME)
os.environ["XDG_DATA_HOME"] = str(_RETRY_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_RETRY_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_RETRY_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import core.tasks.download_depots_task as ddt
from core.tasks.download_depots_task import DownloadDepotsTask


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


class TestDownloadDepotsTaskRetries(unittest.TestCase):
    def setUp(self):
        self.task = DownloadDepotsTask()

    def tearDown(self):
        self.task._cleanup_stealth_proxy()
        self.task._cleanup_temp_files()

    def test_01_execute_depot_cmd_resets_flags(self):
        """_execute_depot_cmd must reset per-attempt failure flags before spawning."""
        self.task.last_percentage = 50
        self.task._is_validating = True
        self.task._lancache_error_detected = True
        self.task._current_depot_key_denied = True
        self.task._current_depot_error_reason = "Stale error"
        self.task._current_depot_zero_downloaded = True
        self.task._current_depot_network_error = "Stale net err"
        self.task._current_depot_downloaded_bytes = 1000
        self.task._current_depot_uncompressed_bytes = 2000
        self.task._current_depot_errors = 5
        self.task._dl_phase_start = 123.0
        self.task._dl_phase_end = 456.0

        mock_proc = MagicMock()
        mock_proc.stdout = None
        mock_proc.poll.return_value = 0
        mock_proc.wait.return_value = 0

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.task, "_read_process_output"):
                rc = self.task._execute_depot_cmd(["cmd"], 0, "12345")

        self.assertEqual(rc, 0)
        self.assertFalse(self.task._current_depot_key_denied)
        self.assertFalse(self.task._current_depot_zero_downloaded)
        self.assertEqual(self.task._current_depot_error_reason, "")
        self.assertEqual(self.task._current_depot_network_error, "")
        self.assertEqual(self.task._current_depot_downloaded_bytes, 0)
        self.assertEqual(self.task._current_depot_errors, 0)

    @patch("core.morrenus_api.generate_single_manifest", return_value=(b"dummy", None))
    @patch("utils.manifest_resolver.is_valid_manifest", return_value=True)
    def test_02_keys_path_created_with_0600_mode(self, mock_is_valid, mock_gen):
        """Per-attempt keys file must be exclusive (mkstemp) and owner-only (0o600)."""
        temp_dir = tempfile.gettempdir()
        keys_path = os.path.join(temp_dir, "mistwalker_keys.vdf")

        game_data = {
            "appid": "12345",
            "branch": "public",
            "manifests": {"12346": "99999"},
            "depots": {"12346": {"size": "1000", "key": "00" * 32}},
        }
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, "12346_99999.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"\x00" * 64)

        try:
            with patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"):
                commands, _skipped, _sizes = self.task._prepare_downloads(game_data, ["12346"], "/tmp")
            self.assertTrue(commands)
            # Keys path comes from the prepared command: per-attempt name,
            # never the old fixed shared mistwalker_keys.vdf.
            keys_path = commands[0][commands[0].index("-depotkeys") + 1]
            self.assertNotEqual(os.path.basename(keys_path), "mistwalker_keys.vdf")
            self.assertTrue(os.path.exists(keys_path))
            file_mode = stat.S_IMODE(os.stat(keys_path).st_mode)
            # mkstemp creates 0o600: owner read/write only
            self.assertEqual(file_mode & 0o777, 0o600)
        finally:
            if os.path.exists(keys_path):
                os.remove(keys_path)
            if os.path.exists(mf_path):
                os.remove(mf_path)

    def test_03_temp_file_lists_cleanup(self):
        """_cleanup_temp_files must clean all selective filelists in self.temp_file_lists."""
        temp_dir = tempfile.gettempdir()
        f1 = os.path.join(temp_dir, "selective_filelist_depot1.txt")
        f2 = os.path.join(temp_dir, "selective_filelist_depot2.txt")
        with open(f1, "w") as f:
            f.write("file1\n")
        with open(f2, "w") as f:
            f.write("file2\n")

        self.task.temp_file_lists = [f1, f2]
        self.task.temp_file_list = f2

        self.task._cleanup_temp_files()

        self.assertFalse(os.path.exists(f1))
        self.assertFalse(os.path.exists(f2))
        self.assertEqual(self.task.temp_file_lists, [])
        self.assertIsNone(self.task.temp_file_list)

    def test_04_stealth_failover_succeeds_skips_wudrm_and_runs_success_block(self):
        """When stealth connection drops and failover succeeds:
        - _execute_depot_cmd is re-called with new proxy
        - wudrm recovery is NOT executed
        - completed_so_far_for_this_job is updated with depot size
        """
        mock_settings = MagicMock()
        mock_settings.value.side_effect = lambda key, default=None, **kwargs: {
            "enable_stealth_proxy": True,
            "stealth_rotation_enabled": True,
            "stealth_proxy_mode": "warp",
        }.get(key, default)

        temp_dir = tempfile.gettempdir()
        depot_id = "100"
        manifest_id = "200"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(_make_manifest_bytes(int(depot_id), int(manifest_id)))

        dest_dir = tempfile.mkdtemp()
        self.task.download_dir = dest_dir

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
            "-proxy", "socks5://127.0.0.1:1000",
        ]

        attempt = 0
        def fake_exec(cmd_arg, flags, d_id):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                # First attempt fails with stealth network drop
                self.task._current_depot_network_error = "Connection reset by peer"
                return 1
            else:
                # Retry attempt succeeds
                self.task._current_depot_downloaded_bytes = 5000
                return 0

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)

        mock_kuroko_mgr = MagicMock()
        mock_kuroko_mgr.proxy_url = "socks5://127.0.0.1:2000"
        mock_kuroko_mgr.endpoint_id = "ep_1"
        mock_kuroko_mgr.is_running = True

        with patch.object(ddt, "get_settings", return_value=mock_settings):
            with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=("socks5://127.0.0.1:2000", mock_kuroko_mgr)):
                with patch("core.morrenus_api.generate_single_manifest") as mock_wudrm:
                    with patch("utils.helpers.ensure_dotnet_availability", return_value=True):
                        with patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [5000])):
                            self.task.run(
                                game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 5000}}},
                                selected_depots=[depot_id],
                                dest_path=dest_dir,
                            )

        # 1. _execute_depot_cmd called twice (initial + failover)
        self.assertEqual(self.task._execute_depot_cmd.call_count, 2)
        # 2. wudrm was NOT called because failover succeeded
        mock_wudrm.assert_not_called()
        # 3. Post-depot success block ran: completed_so_far_for_this_job tracked the 5000 bytes
        self.assertEqual(self.task.completed_so_far_for_this_job, 5000)
        # 4. Sidecar .sha was written
        sidecar_sha = os.path.join(dest_dir, ".DepotDownloader", f"{depot_id}_{manifest_id}.manifest.sha")
        self.assertTrue(os.path.exists(sidecar_sha))

        import shutil
        shutil.rmtree(dest_dir, ignore_errors=True)
        if os.path.exists(mf_path):
            os.remove(mf_path)

    def test_05_key_denied_aborts_without_wudrm_or_stealth(self):
        """When a depot fails due to key denial, it must abort immediately without trying wudrm or stealth failover."""
        mock_settings = MagicMock()
        mock_settings.value.side_effect = lambda key, default=None, **kwargs: {
            "enable_stealth_proxy": False,
        }.get(key, default)

        temp_dir = tempfile.gettempdir()
        depot_id = "101"
        manifest_id = "201"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"mock_bytes")

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
        ]

        def fake_exec(cmd_arg, flags, d_id):
            self.task._current_depot_key_denied = True
            self.task._current_depot_error_reason = "AccessDenied depot key"
            return 1

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        error_emitted = None
        def on_error(err):
            nonlocal error_emitted
            error_emitted = err
        self.task.error.connect(on_error)

        with patch.object(ddt, "get_settings", return_value=mock_settings):
            with patch("core.morrenus_api.generate_single_manifest") as mock_wudrm:
                with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)) as mock_failover:
                    with patch("utils.helpers.ensure_dotnet_availability", return_value=True):
                        with patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [1000])):
                            self.task.run(
                                game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 1000}}},
                                selected_depots=[depot_id],
                                dest_path="/tmp",
                            )

        self.assertEqual(self.task._execute_depot_cmd.call_count, 1)
        mock_wudrm.assert_not_called()
        # resolve_stealth_proxy_url is called once at task startup, but never for failover on key denial
        mock_failover.assert_called_once_with(mock_settings, failover_from=None)
        self.assertIsNotNone(error_emitted)
        self.assertIn("No valid decryption key", str(error_emitted[1]))

        if os.path.exists(mf_path):
            os.remove(mf_path)

    def test_06_execute_depot_cmd_handles_timeout_escalation(self):
        """_execute_depot_cmd must escalate from wait(5) -> terminate() -> kill() upon TimeoutExpired without raising."""
        import subprocess
        mock_proc = MagicMock()
        mock_proc.stdout = None

        # First wait(5) raises TimeoutExpired; second wait(2) raises TimeoutExpired; third wait(2) succeeds with -9
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd=["cmd"], timeout=5),
            subprocess.TimeoutExpired(cmd=["cmd"], timeout=2),
            -9,
        ]

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.task, "_read_process_output"):
                rc = self.task._execute_depot_cmd(["cmd"], 0, "12345")

        self.assertEqual(rc, -9)
        mock_proc.terminate.assert_called_once()
        mock_proc.kill.assert_called_once()

    def test_07_stop_during_recovery_exits_cleanly(self):
        """When task is cancelled while recovery is underway, it must exit cleanly without emitting error."""
        mock_settings = MagicMock()
        mock_settings.value.return_value = False

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", "100",
            "-manifest", "200",
            "-manifestfile", "/tmp/mf_dummy",
        ]

        def fake_exec(cmd_arg, flags, d_id):
            # First attempt fails and simulates user clicking Stop right after
            self.task.stop()
            return 1

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        completed_emitted = False
        error_emitted = False
        self.task.completed.connect(lambda: nonlocal_set("c"))
        self.task.error.connect(lambda err: nonlocal_set("e"))

        def nonlocal_set(which):
            nonlocal completed_emitted, error_emitted
            if which == "c":
                completed_emitted = True
            elif which == "e":
                error_emitted = True

        with patch.object(ddt, "get_settings", return_value=mock_settings):
            with patch("core.morrenus_api.generate_single_manifest") as mock_wudrm:
                with patch("utils.helpers.ensure_dotnet_availability", return_value=True):
                    with patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [1000])):
                        self.task.run(
                            game_data={"appid": "10", "branch": "public", "depots": {"100": {"size": 1000}}},
                            selected_depots=["100"],
                            dest_path="/tmp",
                        )

        self.assertTrue(completed_emitted)
        self.assertFalse(error_emitted)
        mock_wudrm.assert_not_called()

    def test_08_resume_retry_preserves_valid_manifest_and_completes(self):
        """A transient mid-download drop with a valid manifest resumes without deleting it or calling wudrm."""
        mock_settings = MagicMock()
        mock_settings.value.return_value = False

        temp_dir = tempfile.gettempdir()
        depot_id = "102"
        manifest_id = "202"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"valid_manifest_payload")

        dest_dir = tempfile.mkdtemp()
        self.task.download_dir = dest_dir
        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
        ]

        attempt = 0

        def fake_exec(cmd_arg, flags, d_id):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                self.task.last_percentage = 45
                self.task._current_depot_last_errors = ["Lost connection to Steam. Reconnecting"]
                return 1
            self.task.last_percentage = 100
            self.task._current_depot_downloaded_bytes = 2500
            return 0

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        self.task._dl_retry_delays = (0,)
        completed_emitted = False
        error_emitted = None
        self.task.completed.connect(lambda: nonlocal_set("c", None))
        self.task.error.connect(lambda err: nonlocal_set("e", err))

        def nonlocal_set(which, val):
            nonlocal completed_emitted, error_emitted
            if which == "c":
                completed_emitted = True
            elif which == "e":
                error_emitted = val

        try:
            with patch.object(ddt, "get_settings", return_value=mock_settings), \
                 patch("utils.manifest_resolver.is_valid_manifest", return_value=True), \
                 patch("core.morrenus_api.generate_single_manifest") as mock_wudrm, \
                 patch("utils.helpers.ensure_dotnet_availability", return_value=True), \
                 patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [2500])):
                self.task.run(
                    game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 2500}}},
                    selected_depots=[depot_id],
                    dest_path=dest_dir,
                )

            self.assertTrue(completed_emitted)
            self.assertIsNone(error_emitted)
            self.assertEqual(self.task._execute_depot_cmd.call_count, 2)
            mock_wudrm.assert_not_called()
            self.assertTrue(os.path.exists(os.path.join(dest_dir, ".DepotDownloader", f"{depot_id}_{manifest_id}.manifest")))
        finally:
            import shutil
            shutil.rmtree(dest_dir, ignore_errors=True)
            if os.path.exists(mf_path):
                os.remove(mf_path)

    def test_09_valid_manifest_failure_reports_process_reason_not_poisoned(self):
        """When retries fail on a valid manifest, error includes exit code and last output rather than false poisoned label."""
        mock_settings = MagicMock()
        mock_settings.value.return_value = False

        temp_dir = tempfile.gettempdir()
        depot_id = "103"
        manifest_id = "203"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"valid_manifest_payload")

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
        ]

        def fake_exec(cmd_arg, flags, d_id):
            self.task.last_percentage = 10
            self.task._current_depot_last_errors = ["Lost connection to Steam."]
            return 1

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        self.task._dl_retry_delays = (0,)
        error_emitted = None
        self.task.error.connect(lambda err: nonlocal_set(err))

        def nonlocal_set(err):
            nonlocal error_emitted
            error_emitted = err

        try:
            with patch.object(ddt, "get_settings", return_value=mock_settings), \
                 patch("utils.manifest_resolver.is_valid_manifest", return_value=True), \
                 patch("core.morrenus_api.generate_single_manifest") as mock_wudrm, \
                 patch("utils.helpers.ensure_dotnet_availability", return_value=True), \
                 patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [2500])):
                self.task.run(
                    game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 2500}}},
                    selected_depots=[depot_id],
                    dest_path="/tmp",
                )

            mock_wudrm.assert_not_called()
            self.assertIsNotNone(error_emitted)
            msg = str(error_emitted[1])
            self.assertIn("Download failed for depot 103", msg)
            self.assertIn("DepotDownloader exit code: 1", msg)
            self.assertIn("Lost connection to Steam.", msg)
            self.assertIn("passed validation", msg)
        finally:
            if os.path.exists(mf_path):
                os.remove(mf_path)

    def test_10_corrupt_manifest_triggers_recovery_and_detailed_error(self):
        """When a manifest actually fails validation, recovery runs and error reports both validation & recovery reason."""
        mock_settings = MagicMock()
        mock_settings.value.return_value = False

        temp_dir = tempfile.gettempdir()
        depot_id = "104"
        manifest_id = "204"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"corrupt")

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
        ]

        def fake_exec(cmd_arg, flags, d_id):
            self.task._current_depot_manifest_error = True
            self.task._current_depot_last_errors = ["Expecting protobuf payload"]
            return 2

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        error_emitted = None
        self.task.error.connect(lambda err: nonlocal_set(err))

        def nonlocal_set(err):
            nonlocal error_emitted
            error_emitted = err

        try:
            with patch.object(ddt, "get_settings", return_value=mock_settings), \
                 patch("utils.manifest_resolver.is_valid_manifest", return_value=False), \
                 patch("utils.manifest_resolver.validate_manifest_reason", return_value=(False, "manifest payload too small (7 bytes)")), \
                 patch("core.morrenus_api.generate_single_manifest", return_value=(None, "HTTP 503 Service Unavailable")) as mock_wudrm, \
                 patch("utils.helpers.ensure_dotnet_availability", return_value=True), \
                 patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [2500])):
                self.task.run(
                    game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 2500}}},
                    selected_depots=[depot_id],
                    dest_path="/tmp",
                )

            mock_wudrm.assert_called_once()
            self.assertIsNotNone(error_emitted)
            msg = str(error_emitted[1])
            self.assertIn("Poisoned/corrupted manifest for depot 104", msg)
            self.assertIn("DepotDownloader exit code: 2", msg)
            self.assertIn("Expecting protobuf payload", msg)
            self.assertIn("HTTP 503 Service Unavailable", msg)
        finally:
            if os.path.exists(mf_path):
                os.remove(mf_path)

    def test_11_chunk_flood_throttled_and_stop_resumes_paused_process(self):
        """Chunk-error floods must be summarized instead of emitting 1 Qt signal per line, and stop() resumes before terminate()."""
        signals = []
        self.task.progress.connect(signals.append)
        for idx in range(200):
            self.task._handle_downloader_output(
                f"Connection timeout downloading chunk {idx:040x}"
            )
        self.task._flush_chunk_summary()
        self.task._flush_log_buffer()
        self.assertEqual(len(signals), 1)
        self.assertIn("[chunk retry] 200 chunk errors", signals[0])

        mock_proc = MagicMock()
        mock_proc.pid = 999999
        mock_proc.poll.return_value = None
        self.task.process = mock_proc
        mock_ps_proc = MagicMock()
        mock_ps_proc.children.return_value = []
        with patch.object(ddt, "psutil") as mock_psutil, \
             patch("os.kill") as mock_kill:
            mock_psutil.Process.return_value = mock_ps_proc
            mock_psutil.Error = Exception
            self.task.stop()
        mock_ps_proc.resume.assert_called_once()
        mock_kill.assert_called_once()
        mock_proc.terminate.assert_called_once()

    def test_12_resume_retry_respects_max_total_attempts_ceiling(self):
        """Even if every attempt makes small progress, the resume loop stops at _max_total_resume_attempts."""
        mock_settings = MagicMock()
        mock_settings.value.return_value = False

        temp_dir = tempfile.gettempdir()
        depot_id = "105"
        manifest_id = "205"
        mf_dir = os.path.join(temp_dir, "mistwalker_manifests")
        os.makedirs(mf_dir, exist_ok=True)
        mf_path = os.path.join(mf_dir, f"{depot_id}_{manifest_id}.manifest")
        with open(mf_path, "wb") as f:
            f.write(b"valid_manifest_payload")

        cmd = [
            "dotnet", "DepotDownloaderMod.dll",
            "-app", "10",
            "-depot", depot_id,
            "-manifest", manifest_id,
            "-manifestfile", mf_path,
        ]

        step = 0

        def fake_exec(cmd_arg, flags, d_id):
            nonlocal step
            step += 1
            self.task.last_percentage = step * 5
            self.task._dl_last_pct = float(step * 5)
            self.task._current_depot_last_errors = ["Connection timeout downloading chunk"]
            return 1

        self.task._execute_depot_cmd = MagicMock(side_effect=fake_exec)
        self.task._dl_retry_delays = (0, 0)
        self.task._max_total_resume_attempts = 3
        error_emitted = None

        def _capture_error(err):
            nonlocal error_emitted
            error_emitted = err

        self.task.error.connect(_capture_error)

        try:
            with patch.object(ddt, "get_settings", return_value=mock_settings), \
                 patch("utils.manifest_resolver.is_valid_manifest", return_value=True), \
                 patch("core.morrenus_api.generate_single_manifest") as mock_wudrm, \
                 patch("utils.helpers.ensure_dotnet_availability", return_value=True), \
                 patch.object(self.task, "_prepare_downloads", return_value=([cmd], [], [2500])):
                self.task.run(
                    game_data={"appid": "10", "branch": "public", "depots": {depot_id: {"size": 2500}}},
                    selected_depots=[depot_id],
                    dest_path="/tmp",
                )

            # 1 initial + 3 resume attempts = 4 total executions
            self.assertEqual(self.task._execute_depot_cmd.call_count, 4)
            mock_wudrm.assert_not_called()
            self.assertIsNotNone(error_emitted)
            self.assertIn("Stalled after 3 resume attempts", str(error_emitted[1]))
        finally:
            if os.path.exists(mf_path):
                os.remove(mf_path)

    def test_13_validate_manifest_reason_handles_import_error(self):
        """Missing steam.core.manifest must fall back to Valve magic check instead of declaring valid manifests corrupt."""
        import builtins
        from utils.manifest_resolver import validate_manifest_reason

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "steam.core.manifest":
                raise ImportError("simulated missing steam module")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            ok_magic, msg_magic = validate_manifest_reason(b"\xd0\x17\xf6\x71" + b"\x00" * 32)
            zip_magic, msg_zip = validate_manifest_reason(b"PK\x03\x04" + b"\x00" * 32)
            bad_magic, msg_bad = validate_manifest_reason(b"<html>blocked</html>")

        self.assertTrue(ok_magic)
        self.assertIn("magic verified", msg_magic)
        # A Hubcap bundle ZIP is not a DepotManifest, even in the degraded fallback.
        self.assertFalse(zip_magic)
        self.assertIn("ZIP container", msg_zip)
        self.assertFalse(bad_magic)
        self.assertIn("validator unavailable", msg_bad)

    def test_14_zip_container_is_never_a_manifest(self):
        """ZIP downloads are containers: the .manifest member is what gets validated."""
        import io as _io
        import zipfile as _zipfile
        from utils.manifest_resolver import validate_manifest_reason

        member_bytes = b"\xd0\x17\xf6\x71\x00\x00\x00\x00\xab\x15\xc4\x32"
        buf = _io.BytesIO()
        with _zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("111_22.manifest", member_bytes)
        container = buf.getvalue()

        ok_zip, reason_zip = validate_manifest_reason(container)
        self.assertFalse(ok_zip, "a ZIP container must never validate as a manifest")
        # Rejected on the magic byte, before the lenient protobuf parser can
        # read zip headers as mappings (a real bundle parses into 100+ of them).
        self.assertIn("ZIP container", reason_zip)

        # Anything carrying the magic still reaches DepotManifest: the gate must
        # not reject manifests, only non-manifests.
        ok_magic, reason_magic = validate_manifest_reason(b"\xd0\x17\xf6\x71" + b"\x00" * 16)
        self.assertFalse(ok_magic)
        self.assertIn("parse error", reason_magic)

        ok_html, reason_html = validate_manifest_reason(b"<html>blocked</html>")
        self.assertFalse(ok_html)
        self.assertIn("lacks the Valve manifest magic", reason_html)

        # The download pipeline unwraps the container before validating, so the
        # member it extracts is unaffected by the check above.
        from core.at0m import unpack_and_process_manifest
        self.assertEqual(unpack_and_process_manifest(container), member_bytes)
        print("  [PASS] ZIP container rejected as manifest, member extraction unaffected")

    def test_15_manifest_gid_of_round_trip_and_mismatch(self):
        """Internal GID must round-trip so stale filename-GID cache copies can be rejected."""
        try:
            from steam.core.manifest import DepotManifest
        except ImportError:
            self.skipTest("steam-py unavailable")

        from utils.manifest_resolver import is_valid_manifest, manifest_gid_of

        known_gid = 8208615362065820089
        dm = DepotManifest()
        dm.metadata.depot_id = 3302471
        dm.metadata.gid_manifest = known_gid
        data = dm.serialize(compress=False)

        self.assertTrue(is_valid_manifest(data))
        self.assertEqual(manifest_gid_of(data), known_gid)
        # Zip-wrapped (compressed) serializations parse too, not bypass.
        self.assertEqual(manifest_gid_of(dm.serialize(compress=True)), known_gid)
        # Helper-level mismatch: internal GID differs from a requested GID.
        self.assertNotEqual(manifest_gid_of(data), 7035917902856693658)

        with tempfile.NamedTemporaryFile(suffix=".manifest", delete=False) as tf:
            tf.write(data)
            tf_path = tf.name
        try:
            self.assertEqual(manifest_gid_of(tf_path), known_gid)
            self.assertEqual(manifest_gid_of(Path(tf_path)), known_gid)
        finally:
            os.remove(tf_path)

        # Unavailable/bad input yields None, never raises (accept-as-before).
        self.assertIsNone(manifest_gid_of(b"not a manifest"))
        self.assertIsNone(manifest_gid_of(b""))
        self.assertIsNone(manifest_gid_of("/nonexistent/3302471_8208615362065820089.manifest"))

    def test_16_process_zip_manifest_dir_handoff_preferred(self):
        """ProcessZipTask extraction records _manifest_dir (per-run dir on
        disk with the bundle manifests, never the fixed shared dir), and
        _prepare_downloads prefers it over the legacy fixed-dir fallback."""
        import zipfile as _zipfile
        from core.tasks.process_zip_task import ProcessZipTask

        key = "a" * 64
        appid, depot_id, gid = "4242", "4243", "99999"
        fname = f"{depot_id}_{gid}.manifest"
        manifest_bytes = _make_manifest_bytes(int(depot_id), int(gid), marker="per-run.bin")
        stale_bytes = _make_manifest_bytes(int(depot_id), int(gid), marker="stale.bin")
        lua = (
            f'addappid({appid},0,"{key}") -- Test Game\n'
            f'addappid({depot_id},1,"{key}")\n'
            f'setManifestid({depot_id},"{gid}")\n'
        )

        fixed_path = os.path.join(tempfile.gettempdir(), "mistwalker_manifests", fname)
        per_run_dir = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                bundle = base / f"{appid}.zip"
                with _zipfile.ZipFile(bundle, "w") as archive:
                    archive.writestr(f"{appid}.lua", lua)
                    archive.writestr(fname, manifest_bytes)
                settings = MagicMock()
                settings.value.return_value = False
                with ExitStack() as stack:
                    stack.enter_context(patch(
                        "core.tasks.process_zip_task.get_base_path", return_value=base))
                    stack.enter_context(patch(
                        "core.tasks.process_zip_task.get_settings", return_value=settings))
                    stack.enter_context(patch(
                        "core.tasks.process_zip_task.parse_depots_ini", return_value={}))
                    stack.enter_context(patch(
                        "core.tasks.process_zip_task.DepotKeyManager", None))
                    stack.enter_context(patch.object(
                        ProcessZipTask, "_extract_app_token", return_value=None))
                    stack.enter_context(patch("managers.db_manager.DatabaseManager"))
                    stack.enter_context(patch(
                        "core.steam_api.get_depot_info_from_api", return_value={}))
                    # Fixed-dir reads/writes (if any) would land under tmp.
                    stack.enter_context(patch("tempfile.gettempdir", return_value=tmp))
                    game_data = ProcessZipTask().run(str(bundle), {})

                # Extraction handoff: per-run dir exists with the manifest;
                # nothing was written into the fixed shared dir.
                per_run_dir = game_data.get("_manifest_dir")
                self.assertTrue(per_run_dir, "ProcessZipTask must record _manifest_dir")
                self.assertTrue(os.path.basename(per_run_dir).startswith("mistwalker_manifests_"))
                self.assertNotEqual(os.path.basename(per_run_dir), "mistwalker_manifests")
                per_run_file = os.path.join(per_run_dir, fname)
                self.assertTrue(os.path.isfile(per_run_file))
                self.assertEqual(Path(per_run_file).read_bytes(), manifest_bytes)
                self.assertFalse((base / "mistwalker_manifests" / fname).exists())

                # Stale copy in the REAL fixed dir must lose to _manifest_dir.
                os.makedirs(os.path.dirname(fixed_path), exist_ok=True)
                Path(fixed_path).write_bytes(stale_bytes)

                with patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
                     patch("utils.manifest_resolver.is_valid_manifest", return_value=True), \
                     patch("core.morrenus_api.generate_single_manifest", return_value=(b"dummy", None)) as mock_gen:
                    commands, _skipped, _sizes = self.task._prepare_downloads(
                        game_data, [depot_id], "/tmp")
                self.assertTrue(commands)
                mock_gen.assert_not_called()
                mf_path = commands[0][commands[0].index("-manifestfile") + 1]
                self.assertEqual(Path(mf_path).read_bytes(), manifest_bytes)
        finally:
            if os.path.exists(fixed_path):
                os.remove(fixed_path)
            if per_run_dir and os.path.isdir(per_run_dir):
                shutil.rmtree(per_run_dir, ignore_errors=True)
            if getattr(self.task, "_prep_manifest_dir", None) and os.path.isdir(self.task._prep_manifest_dir):
                shutil.rmtree(self.task._prep_manifest_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
