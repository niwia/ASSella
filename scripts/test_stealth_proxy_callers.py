#!/usr/bin/env python3
"""
Unit and integration test verifying that EVERY DepotDownloader caller
respects enable_stealth_proxy, passes -proxy <url>, fails closed, and cleans up.
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

# Hermetic home/config: the real-parser cases below exercise DepotKeyManager
# and QSettings, which must never touch the developer's real profile.
_TEST_HOME = tempfile.mkdtemp(prefix="stealth-callers-home-")
os.environ["HOME"] = _TEST_HOME
os.environ["XDG_DATA_HOME"] = os.path.join(_TEST_HOME, ".local", "share")
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TEST_HOME, ".config")
os.environ["XDG_CACHE_HOME"] = os.path.join(_TEST_HOME, ".cache")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from utils.kuroko import resolve_stealth_proxy_url, test_stealth_proxy_connection


class _FakeDump:
    """Minimal ManifestDump stand-in for _DumpThread (command/txt_path/keys_path)."""

    def __init__(self, txt_path="", keys_path=""):
        self.txt_path = txt_path
        self.keys_path = keys_path
        self.app_id = "730"
        self.depot_id = "731"
        self.manifest_id = "1"
        self.manifest_file = None

    def command(self, dotnet, dll):
        return [dotnet, dll, "-manifest-only"]


class TestStealthProxyCallers(unittest.TestCase):

    def test_01_dump_runner_injects_proxy_and_cleans_up(self):
        """dump_runner._DumpThread appends -proxy and stops Kuroko manager on completion."""
        import tempfile

        from ui.dialogs.depot_selection.dump_runner import _DumpThread

        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "listing.txt")
            with open(txt, "w", encoding="utf-8") as f:
                f.write("listing")

            mock_manager = MagicMock()
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.communicate.return_value = ("", "")
            results = []

            with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=("socks5h://127.0.0.1:11080", mock_manager)), \
                 patch("ui.dialogs.depot_selection.dump_runner.subprocess.Popen", return_value=mock_proc) as mock_popen, \
                 patch("utils.helpers.get_dotnet_path", return_value="/usr/bin/dotnet"), \
                 patch("utils.helpers.resource_path", return_value="/tmp/DepotDownloader.dll"), \
                 patch("utils.helpers.get_dotnet_env", return_value={}):
                thread = _DumpThread(dump=_FakeDump(txt, os.path.join(tmp, "k.keys")))
                thread.finished_signal.connect(lambda ok, err, d: results.append((ok, err)))
                thread.run()

                called_cmd = mock_popen.call_args[0][0]
                self.assertIn("-proxy", called_cmd)
                self.assertIn("socks5h://127.0.0.1:11080", called_cmd)
                mock_manager.stop.assert_called_once()
                self.assertTrue(results[0][0])

    def test_02_dump_runner_proceeds_direct_on_proxy_error(self):
        """dump_runner._DumpThread proceeds without -proxy if stealth setup fails (fail-open, unlike downloads)."""
        import tempfile

        from ui.dialogs.depot_selection.dump_runner import _DumpThread

        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "listing.txt")
            with open(txt, "w", encoding="utf-8") as f:
                f.write("listing")

            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.communicate.return_value = ("", "")
            results = []

            with patch("utils.kuroko.resolve_stealth_proxy_url", side_effect=RuntimeError("WARP failed to bind")), \
                 patch("ui.dialogs.depot_selection.dump_runner.subprocess.Popen", return_value=mock_proc) as mock_popen, \
                 patch("utils.helpers.get_dotnet_path", return_value="/usr/bin/dotnet"), \
                 patch("utils.helpers.resource_path", return_value="/tmp/DepotDownloader.dll"), \
                 patch("utils.helpers.get_dotnet_env", return_value={}):
                thread = _DumpThread(dump=_FakeDump(txt, os.path.join(tmp, "k.keys")))
                thread.finished_signal.connect(lambda ok, err, d: results.append((ok, err)))
                thread.run()

                mock_popen.assert_called_once()
                self.assertNotIn("-proxy", mock_popen.call_args[0][0])
                self.assertTrue(results[0][0])

    def test_03_fileselection_direct_download_injects_proxy_and_cleans_up(self):
        """fileselection.DirectDownloadThread appends -proxy and stops Kuroko manager."""
        from ui.dialogs.fileselection import DirectDownloadThread

        mock_manager = MagicMock()
        mock_proc = MagicMock()
        mock_proc.stdout.readline.side_effect = ["100%", ""]
        mock_proc.returncode = 0
        mock_proc.poll.return_value = 0

        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=("socks5h://127.0.0.1:11080", mock_manager)):
            with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
                thread = DirectDownloadThread(["dotnet", "DepotDownloader.dll"])
                thread.run()

                called_cmd = mock_popen.call_args[0][0]
                self.assertIn("-proxy", called_cmd)
                self.assertIn("socks5h://127.0.0.1:11080", called_cmd)
                mock_manager.stop.assert_called_once()

    @patch("core.tasks.download_workshop_task.get_dotnet_path", return_value="/usr/bin/dotnet")
    def test_04_download_workshop_task_injects_proxy_and_cleans_up(self, mock_dotnet):
        """download_workshop_task appends -proxy and cleans up proxy manager in finally."""
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        mock_manager = MagicMock()
        task = DownloadWorkshopTask()

        mock_proc = MagicMock()
        mock_proc.stdout = iter(["100%"])
        mock_proc.returncode = 0
        mock_proc.poll.return_value = 0

        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=("socks5h://127.0.0.1:11080", mock_manager)), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]):
            with patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=mock_proc) as mock_popen:
                with patch.object(task, "fetch_manifest", return_value={"appid": "123", "manifest_id": "456", "depot_key": "abc", "manifest_path": "/tmp/m.manifest"}):
                    with patch.object(task, "key_exists", return_value=True):
                        task.run({
                            "wids": ["9999"],
                            "api_key": "test_key",
                            "max_downloads": 4,
                            "steam_integration": False,
                            "dest_path": "/tmp/dest",
                        })

                        called_cmd = mock_popen.call_args[0][0]
                        self.assertIn("-proxy", called_cmd)
                        self.assertIn("socks5h://127.0.0.1:11080", called_cmd)
                        mock_manager.stop.assert_called_once()
                        self.assertIsNone(task._kuroko_manager)

    @patch("core.tasks.download_workshop_task.get_dotnet_path", return_value="/usr/bin/dotnet")
    def test_05_download_workshop_task_fails_closed(self, mock_dotnet):
        """download_workshop_task emits error signal and halts if proxy setup fails."""
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        task = DownloadWorkshopTask()
        error_results = []
        task.error.connect(lambda err: error_results.append(err))

        with patch("utils.kuroko.resolve_stealth_proxy_url", side_effect=RuntimeError("WireGuard file not found")), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]):
            with patch("core.tasks.download_workshop_task.subprocess.Popen") as mock_popen:
                task.run({
                    "wids": ["9999"],
                    "api_key": "test_key",
                    "max_downloads": 4,
                    "steam_integration": False,
                    "dest_path": "/tmp/dest",
                })

                mock_popen.assert_not_called()
                self.assertEqual(len(error_results), 1)
                self.assertIn("WireGuard file not found", str(error_results[0][1]))

    def test_06_dump_runner_cancel_terminates_and_emits_blank(self):
        """Cancelling the dump terminates DepotDownloader and emits a blank (no error) result."""
        import tempfile

        from ui.dialogs.depot_selection.dump_runner import _DumpThread

        with tempfile.TemporaryDirectory() as tmp:
            mock_proc = MagicMock()
            mock_proc.returncode = -15
            mock_proc.communicate.return_value = ("", "")
            results = []

            with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
                 patch("ui.dialogs.depot_selection.dump_runner.subprocess.Popen", return_value=mock_proc), \
                 patch("ui.dialogs.depot_selection.dump_runner.discard_keys_file"), \
                 patch("utils.helpers.get_dotnet_path", return_value="/usr/bin/dotnet"), \
                 patch("utils.helpers.resource_path", return_value="/tmp/DepotDownloader.dll"), \
                 patch("utils.helpers.get_dotnet_env", return_value={}):
                thread = _DumpThread(dump=_FakeDump(os.path.join(tmp, "listing.txt"), os.path.join(tmp, "k.keys")))
                thread._cancel_event.set()
                thread.finished_signal.connect(lambda ok, err, d: results.append((ok, err)))
                thread.run()

                mock_proc.terminate.assert_called_once()
                self.assertFalse(results[0][0])
                self.assertEqual(results[0][1], "")


_SECRET = "SECRET_PROXY_PASS_123"
_SECRET_URL = f"socks5h://proxyuser:{_SECRET}@127.0.0.1:1080"
_PROXY = "socks5h://127.0.0.1:1080"


class _FakeProxyManager:
    def __init__(self):
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1


class _SyncExecutor:
    def submit(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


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


class _RecorderFn:
    def __init__(self, result=None, exc=None, fn=None):
        self.result = result
        self.exc = exc
        self.fn = fn
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc
        if self.fn is not None:
            return self.fn(*args, **kwargs)
        return self.result


class TestSmartUpdateKeyRepairProxy(unittest.TestCase):
    """_repair_smart_keys acquires the same preparation lease, in its worker."""

    def _run_key_repair(self, *, acquire_result=None, acquire_exc=None,
                        download_result=(None, "boom"), keys=None,
                        require_proxy=None):
        from ui.dialogs.library.actions import LibraryActionsMixin

        import core.morrenus_api as morrenus_api

        host = object.__new__(LibraryActionsMixin)
        host.executor = _SyncExecutor()
        host._smart_key_retry_apps = set()
        failures = []
        retries = []
        host._smart_update_failed = (
            lambda name, dialog, message, app_id="": failures.append(message)
        )
        host._handle_smart_update = lambda *a, **kw: retries.append((a, kw))

        class FakeDKM:
            def get_depot_keys(self, appid):
                return dict(keys or {})

        events = []

        class FakeProcessZip:
            ran = []

            def run(self, path, **kwargs):
                FakeProcessZip.ran.append(path)
                events.append(("parse", kwargs))

        download = _RecorderFn(result=download_result)
        release_calls = []
        acquire_calls = []

        def fake_acquire(*args, **kwargs):
            acquire_calls.append((args, kwargs))
            if acquire_exc is not None:
                raise acquire_exc
            return acquire_result

        with patch("core.manifest_provider.get_active_provider_label", return_value="Hubcap"), \
             patch("core.tasks.smart_update_task.acquire_preparation_proxy", fake_acquire), \
             patch("core.tasks.smart_update_task.release_preparation_proxy",
                   lambda mgr: (release_calls.append(mgr), events.append(("release", mgr)))), \
             patch.object(morrenus_api, "download_manifest", download), \
             patch("core.tasks.process_zip_task.ProcessZipTask", FakeProcessZip), \
             patch("managers.depot_key_manager.DepotKeyManager", FakeDKM), \
             patch("utils.main_thread.post_to_main_thread", side_effect=lambda f, *a: f(*a)):
            LibraryActionsMixin._repair_smart_keys(
                host, "42", "Game", {"appid": "42"}, None, "public", [],
                require_proxy=require_proxy,
            )
        return {"failures": failures, "retries": retries, "download": download,
                "release_calls": release_calls, "process_zip": FakeProcessZip.ran,
                "events": events, "acquire_calls": acquire_calls}

    def test_07_key_repair_downloads_via_required_proxy_and_releases(self):
        mgr = _FakeProxyManager()
        out = self._run_key_repair(
            acquire_result=(_PROXY, mgr, True),
            download_result=("/tmp/bundle.zip", None),
            keys={"10": "k" * 64},
            require_proxy=True,
        )
        self.assertEqual(out["acquire_calls"], [((True,), {})],
                         "worker acquires with the dispatch-time job snapshot")
        self.assertEqual(len(out["download"].calls), 1)
        kwargs = out["download"].calls[0][1]
        self.assertEqual(kwargs.get("proxy_url"), _PROXY)
        self.assertIs(kwargs.get("require_proxy"), True)
        self.assertEqual(out["release_calls"], [mgr])
        self.assertEqual(out["process_zip"], ["/tmp/bundle.zip"])
        parse_events = [kw for kind, kw in out["events"] if kind == "parse"]
        self.assertEqual(len(parse_events), 1)
        self.assertEqual(parse_events[0].get("proxy_url"), _PROXY)
        self.assertIs(parse_events[0].get("require_proxy"), True)
        kinds = [kind for kind, _ in out["events"]]
        self.assertLess(kinds.index("parse"), kinds.index("release"),
                        "lease is held until the parser completes, released after")
        self.assertEqual(len(out["retries"]), 1, "usable keys retry Smart Update once")

    def test_08_key_repair_acquire_failure_never_downloads(self):
        out = self._run_key_repair(
            acquire_exc=RuntimeError(f"no tunnel via {_SECRET_URL}"),
        )
        self.assertEqual(out["download"].calls, [])
        self.assertEqual(out["release_calls"], [None])
        self.assertEqual(len(out["failures"]), 1)
        self.assertIn("was not attempted", out["failures"][0])
        self.assertNotIn(_SECRET, out["failures"][0])

    def test_09_key_repair_disabled_legacy_kwargs_and_redacted_error(self):
        out = self._run_key_repair(
            acquire_result=(None, None, False),
            download_result=(None, f"bundle dead via {_SECRET_URL}"),
            keys={},
        )
        kwargs = out["download"].calls[0][1]
        self.assertIsNone(kwargs.get("proxy_url"))
        self.assertIs(kwargs.get("require_proxy"), False)
        self.assertEqual(out["release_calls"], [None])
        self.assertEqual(len(out["failures"]), 1)
        self.assertNotIn(_SECRET, out["failures"][0])


class TestUpdateAllClassicFallbackProxy(unittest.TestCase):
    """Update All's classic bundle fallback uses the same preparation lease."""

    def _run_update_all(self, *, acquire_result=None, acquire_exc=None,
                        download_result=None, real_acquire=False,
                        flip_on_has_keys=False, process_result=None,
                        dialog_pinned=True, smart_keys=False,
                        smart_pics_result=None, remembered=False):
        import tempfile
        import threading
        import types
        from pathlib import Path

        import ui.main_window_mixins.update_all as ua_mod
        from core import morrenus_api
        from ui.main_window_mixins.update_all import MainWindowUpdateAllMixin

        tmp = Path(tempfile.mkdtemp(prefix="update-all-proxy-test-"))
        bundle = tmp / "42.zip"

        class FakeSettings:
            def __init__(self):
                self.enabled = True
                self.pins = []

            def value(self, key, default=None, type=None):  # noqa: A002
                if key == "enable_stealth_proxy":
                    return self.enabled
                return default

            def setValue(self, key, val):
                self.pins.append((key, val))

        settings_fake = FakeSettings()

        class FakeDKM:
            def has_depot_keys(self, appid):
                if flip_on_has_keys:
                    settings_fake.enabled = False
                return smart_keys

            def get_depot_keys(self, appid):
                return {"10": "a1b2c3d4e5f6a7b8" * 4, "11": "a1b2c3d4e5f6a7b8" * 4}

            def get_app_token(self, appid):
                return "tok"

        events = []

        class FakeProcessZip:
            def run(self, path, metadata=None, **kwargs):
                events.append(("parse", kwargs))
                if process_result is not None:
                    return dict(process_result)
                return {"appid": "42", "game_name": "Game", "depots": {}, "manifests": {}}

        dlg_constructions = []

        class FakeDlg:
            def __init__(self, *a, **kw):
                dlg_constructions.append((a, kw))
                self.depots = a[2] if len(a) > 2 else {}

            def exec(self):
                return 1

            def get_selected_depots(self):
                return ["10", "11"]

            def get_selected_dlc_data(self):
                return {}

            def get_selected_storage(self):
                return None

            def get_accepted_selection(self):
                return {"branch": "public_beta", "build_id": "202",
                        "targets": {"10": "888", "11": "999"},
                        "require_proxy": True, "pinned": dialog_pinned}

        class FakeQMetaObject:
            calls = []

            @staticmethod
            def invokeMethod(*args, **kwargs):
                FakeQMetaObject.calls.append(args)

        class SyncThread:
            def __init__(self, target=None, daemon=None):
                self._target = target

            def start(self):
                self._target()

        game = {"appid": "42", "game_name": "Game", "update_status": "update_available",
                "buildid": "101",
                "install_path": "/tmp/game", "library_path": "/tmp"}
        host = object.__new__(MainWindowUpdateAllMixin)
        host._update_all_running = False
        host._set_update_all_btn_preparing = lambda *a, **kw: None
        host._main_thread_callable = types.SimpleNamespace(emit=lambda fn: fn())
        host.settings = settings_fake
        host.game_manager = type("GM", (), {
            "manifest_check_task": None,
            "manifest_check_runner": None,
            "get_all_games": lambda self: [game],
        })()
        jobs = []
        host.job_queue = type("JQ", (), {"add_job": lambda self, p, m: jobs.append((p, m))})()

        download = _RecorderFn(
            result=(str(bundle), None) if download_result is None else download_result
        )
        release_calls = []
        acquire_calls = []
        resolve_seen = []

        def fake_acquire(*args, **kwargs):
            acquire_calls.append((args, kwargs))
            if acquire_exc is not None:
                raise acquire_exc
            return acquire_result

        def fake_resolve(*args, **kwargs):
            resolve_seen.append(settings_fake.enabled)
            if not settings_fake.enabled:
                return None, None
            return _PROXY, _FakeProxyManager()

        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(patch.object(ua_mod, "QMetaObject", FakeQMetaObject))
            stack.enter_context(patch.object(threading, "Thread", SyncThread))
            stack.enter_context(patch("utils.settings.get_settings", lambda: host.settings))
            stack.enter_context(patch("managers.depot_key_manager.DepotKeyManager", FakeDKM))
            stack.enter_context(patch("core.tasks.process_zip_task.ProcessZipTask", FakeProcessZip))
            stack.enter_context(patch(
                "ui.main_window_mixins.update_all.load_depot_selection",
                lambda *a, **kw: types.SimpleNamespace(
                    selected=["10", "11"] if remembered else [],
                    all_available=["10", "11"] if remembered else [])))
            stack.enter_context(patch(
                "ui.dialogs.depotselection.DepotSelectionDialog", FakeDlg))
            _smart_pics = None
            if smart_keys:
                import core.tasks.smart_update_task as _smart_mod_u

                _smart_pics = _RecorderFn(result=smart_pics_result)
                stack.enter_context(patch.object(
                    _smart_mod_u, "get_depot_info_from_api", _smart_pics))
                stack.enter_context(patch.object(_smart_mod_u, "DepotKeyManager", FakeDKM))
                stack.enter_context(patch.object(
                    _smart_mod_u.morrenus_api, "generate_single_manifest",
                    _RecorderFn(fn=lambda did, gid, **kw: (_make_manifest_bytes(int(did), int(gid)), None))))
                stack.enter_context(patch.object(
                    _smart_mod_u, "get_settings", lambda: settings_fake))
            if real_acquire:
                # Real helper: snapshot=True must fail closed once the
                # settings flip (pool-shaped resolver mirrors disabled).
                stack.enter_context(patch.object(
                    __import__("core.tasks.smart_update_task", fromlist=["x"]),
                    "get_settings", lambda: settings_fake))
                stack.enter_context(patch(
                    "utils.kuroko.resolve_stealth_proxy_url", fake_resolve))
                stack.enter_context(patch(
                    "utils.kuroko.ensure_stealth_started", lambda **kw: None))
            else:
                stack.enter_context(patch(
                    "core.tasks.smart_update_task.acquire_preparation_proxy", fake_acquire))
            stack.enter_context(patch(
                "core.tasks.smart_update_task.release_preparation_proxy",
                lambda mgr: (release_calls.append(mgr), events.append(("release", mgr)))))
            stack.enter_context(patch.object(
                morrenus_api, "get_selected_branch", lambda appid: "public"))
            stack.enter_context(patch.object(
                morrenus_api, "get_manifest_zip_path", lambda *a, **kw: bundle))
            stack.enter_context(patch.object(morrenus_api, "download_manifest", download))
            MainWindowUpdateAllMixin.run_update_all_flow(host)
        return {"download": download, "release_calls": release_calls, "jobs": jobs,
                "invoke_calls": FakeQMetaObject.calls, "events": events,
                "acquire_calls": acquire_calls, "resolve_seen": resolve_seen,
                "dlg_constructions": dlg_constructions, "settings": settings_fake,
                "smart_pics": _smart_pics}

    def test_10_classic_fallback_downloads_via_required_proxy_and_releases(self):
        mgr = _FakeProxyManager()
        out = self._run_update_all(acquire_result=(_PROXY, mgr, True))
        self.assertEqual(len(out["download"].calls), 1)
        kwargs = out["download"].calls[0][1]
        self.assertEqual(kwargs.get("proxy_url"), _PROXY)
        self.assertIs(kwargs.get("require_proxy"), True)
        self.assertEqual(out["release_calls"], [mgr])
        parse_events = [kw for kind, kw in out["events"] if kind == "parse"]
        self.assertEqual(len(parse_events), 1)
        self.assertEqual(parse_events[0].get("proxy_url"), _PROXY)
        self.assertIs(parse_events[0].get("require_proxy"), True)
        kinds = [kind for kind, _ in out["events"]]
        self.assertLess(kinds.index("parse"), kinds.index("release"),
                        "lease is held until the parser completes, released after")
        self.assertEqual(out["acquire_calls"], [((True,), {})],
                         "classic fallback acquires with the per-game job snapshot")
        self.assertEqual(len(out["jobs"]), 1)
        self.assertIs(out["jobs"][0][1].get("_require_proxy"), True,
                      "queued job metadata carries the bool policy flag (never a URL)")

    def test_11_classic_fallback_acquire_failure_never_downloads(self):
        out = self._run_update_all(
            acquire_exc=RuntimeError(f"no tunnel via {_SECRET_URL}"),
        )
        self.assertEqual(out["download"].calls, [])
        self.assertEqual(out["release_calls"], [None])
        self.assertEqual(out["jobs"], [])
        skip_notices = [c for c in out["invoke_calls"]
                        if len(c) > 1 and c[1] == "_show_update_all_skip_notice"]
        self.assertEqual(len(skip_notices), 1)

    def test_22_batch_snapshot_survives_settings_flip_before_fallback(self):
        # Real helper: per-game snapshot is True (settings on at capture);
        # has_depot_keys then flips settings off. The classic fallback
        # acquire(required=True) must fail closed — zero download/parse.
        out = self._run_update_all(real_acquire=True, flip_on_has_keys=True)
        self.assertEqual(out["download"].calls, [])
        self.assertEqual([k for k, _ in out["events"] if k == "parse"], [])
        self.assertEqual(out["jobs"], [])
        self.assertEqual(out["resolve_seen"], [False],
                         "resolver consulted once, after the flip, under required=True")
        self.assertTrue(out["release_calls"] and all(m is None for m in out["release_calls"]))

    _BETA_PROCESS = {
        "appid": "42", "game_name": "Game", "branch": "public", "buildid": "101",
        "manifests": {"10": "111", "11": "222"},
        "depots": {"10": {"desc": "x"}, "11": {"desc": "y"}},
    }

    def test_23_updateall_accepted_beta_map_branch_build_committed_to_queue(self):
        mgr = _FakeProxyManager()
        out = self._run_update_all(
            acquire_result=(_PROXY, mgr, True),
            process_result=dict(self._BETA_PROCESS),
            dialog_pinned=True,
        )
        self.assertEqual(len(out["dlg_constructions"]), 1)
        ctor_kw = out["dlg_constructions"][0][1]
        self.assertEqual(ctor_kw.get("branch"), "public")
        self.assertEqual(ctor_kw.get("current_build_id"), "101")
        self.assertEqual(ctor_kw.get("manifest_targets"),
                         {"branch": "public", "build_id": "101",
                          "targets": {"10": "111", "11": "222"},
                          "require_proxy": False, "pinned": False})
        self.assertIs(ctor_kw.get("require_proxy"), True)
        self.assertEqual(len(out["jobs"]), 1)
        metadata = out["jobs"][0][1]
        self.assertEqual(metadata.get("branch"), "public_beta")
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "888", "11": "999"})
        self.assertEqual(metadata.get("_live_gids"), {"10": "888", "11": "999"})
        self.assertIs(metadata.get("_require_proxy"), True)
        self.assertEqual(metadata.get("buildid"), "202")
        self.assertTrue(metadata.get("pin_build"))
        self.assertEqual(metadata.get("pinned_build_id"), "202")
        self.assertIn(("pin_build/42", True), out["settings"].pins)

    def test_24_updateall_accepted_beta_unpinned_still_carries_build202(self):
        out = self._run_update_all(
            acquire_result=(_PROXY, _FakeProxyManager(), True),
            process_result=dict(self._BETA_PROCESS),
            dialog_pinned=False,
        )
        self.assertEqual(len(out["jobs"]), 1)
        metadata = out["jobs"][0][1]
        self.assertEqual(metadata.get("branch"), "public_beta")
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "888", "11": "999"})
        self.assertEqual(metadata.get("buildid"), "202",
                         "accepted build propagates even unpinned (not old public 101)")
        self.assertIs(metadata.get("pin_build"), False,
                      "apply stamps explicit unpinned (stale pin ID removed)")
        self.assertNotIn("pinned_build_id", metadata)
        self.assertIn(("pin_build/42", False), out["settings"].pins)
        self.assertNotIn(("pin_build/42", True), out["settings"].pins)

    _SMART_PICS_202 = {
        "name": "Game", "installdir": "Game", "buildid": "202",
        "depots": {
            "10": {"manifests": {"public": {"gid": "888", "size": "10"}}},
            "11": {"manifests": {"public": {"gid": "999", "size": "10"}}},
        },
    }

    def test_25_updateall_remembered_smart202_freezes_exact_map_no_dialog(self):
        out = self._run_update_all(
            real_acquire=True, smart_keys=True, remembered=True,
            smart_pics_result=dict(self._SMART_PICS_202),
        )
        self.assertEqual(out["dlg_constructions"], [], "no modal on the remembered path")
        self.assertEqual(len(out["jobs"]), 1)
        metadata = out["jobs"][0][1]
        self.assertEqual(metadata.get("buildid"), "202",
                         "prepared SmartTask build wins over installed game build 101")
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "888", "11": "999"})
        self.assertEqual(metadata.get("_live_gids"), {"10": "888", "11": "999"})
        self.assertIs(metadata.get("_require_proxy"), True)
        self.assertEqual(metadata.get("selected_depots_list"), ["10", "11"])
        self.assertEqual(metadata.get("_accepted_selection", {}).get("build_id"), "202")
        self.assertEqual(metadata.get("_accepted_selection", {}).get("targets"),
                         {"10": "888", "11": "999"})
        self.assertIn(("pin_build/42", False), out["settings"].pins)

    def test_26_updateall_remembered_unknown_build_refuses_no_queue(self):
        _pics_unknown = dict(self._SMART_PICS_202, buildid="")
        out = self._run_update_all(
            real_acquire=True, smart_keys=True, remembered=True,
            smart_pics_result=_pics_unknown,
        )
        self.assertEqual(out["dlg_constructions"], [])
        self.assertEqual(out["jobs"], [], "unknown build: no queue even with no modal")
        self.assertNotIn(("pin_build/42", True), out["settings"].pins)
        self.assertNotIn(("pin_build/42", False), out["settings"].pins)


class TestProcessZipRequiredRoute(unittest.TestCase):
    """REAL ProcessZipTask boundary: every remote leg routed or zero calls."""

    _KEY = "a1b2c3d4e5f6a7b8" * 4
    _NO_ACQUIRE = object()

    def _run_parser(self, *, appid, lua_depots, manifests, filename, metadata,
                    run_kwargs, pics_result, gen_result=(b"m", None),
                    resolve_result=None, acquire_result=_NO_ACQUIRE,
                    pics_exc=None, gen_exc=None, findb_exc=None,
                    ensure_exc=None, resolve_appid_exc=None):
        import zipfile
        from contextlib import ExitStack
        from pathlib import Path

        import core.morrenus_api as morrenus_api
        from core.tasks.process_zip_task import ProcessZipTask

        tmp = Path(tempfile.mkdtemp(prefix="pzip-proxy-"))
        zpath = tmp / filename
        members = {}
        if lua_depots is not None:
            lines = [f'addappid({appid}, 1, "{self._KEY}") -- Test Game\n']
            lines += [f'addappid({did}, 1, "{self._KEY}")\n' for did in lua_depots]
            members[f"{appid}.lua"] = "".join(lines)
        for did, gid in (manifests or {}).items():
            members[f"{did}_{gid}.manifest"] = _make_manifest_bytes(int(did), int(gid))
        with zipfile.ZipFile(zpath, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)

        pics = _RecorderFn(result=pics_result, exc=pics_exc)
        gen = _RecorderFn(result=gen_result, exc=gen_exc)
        resolve = _RecorderFn(result=resolve_result or {})
        findb = _RecorderFn(result="public", exc=findb_exc)
        ensure = _RecorderFn(result=({}, None, {}), exc=ensure_exc)
        resolve_appid = _RecorderFn(
            result=(str(appid), "Test Game"), exc=resolve_appid_exc)
        release_calls = []
        acquire_calls = []

        result, exc = None, None
        with ExitStack() as stack:
            # Isolate the standalone-manifest temp workspace per case: a
            # recovered manifest from an earlier case must not satisfy
            # this case's missing-manifest fetch leg.
            stack.enter_context(patch.object(tempfile, "gettempdir", lambda: str(tmp)))
            # The parser also discovers standalone manifests under
            # get_base_path()/manifests (shared across cases in one
            # process); pin it to this case's temp dir too.
            stack.enter_context(patch(
                "core.tasks.process_zip_task.get_base_path", lambda: tmp))
            stack.enter_context(patch("core.steam_api.get_depot_info_from_api", pics))
            stack.enter_context(patch("core.steam_api.resolve_unresolved_depot_names", resolve))
            stack.enter_context(patch("core.steam_api.find_branch_for_buildid", findb))
            stack.enter_context(patch.object(morrenus_api, "generate_single_manifest", gen))
            stack.enter_context(patch("utils.manifest_resolver.ensure_depot_keys_for_app", ensure))
            stack.enter_context(patch("utils.manifest_resolver.resolve_appid_from_depot", resolve_appid))
            if acquire_result is not self._NO_ACQUIRE:
                stack.enter_context(patch(
                    "core.tasks.smart_update_task.acquire_preparation_proxy",
                    lambda *a, **kw: (acquire_calls.append((a, kw)), acquire_result)[1],
                ))
                stack.enter_context(patch(
                    "core.tasks.smart_update_task.release_preparation_proxy",
                    lambda mgr: release_calls.append(mgr),
                ))
            try:
                result = ProcessZipTask().run(str(zpath), metadata, **run_kwargs)
            except Exception as e:  # noqa: BLE001 - asserted by callers
                exc = e

        from managers.depot_key_manager import DepotKeyManager

        dkm_keys = DepotKeyManager().get_depot_keys(str(appid)) or {}
        return {"result": result, "exc": exc, "pics": pics, "gen": gen,
                "resolve": resolve, "findb": findb, "ensure": ensure,
                "resolve_appid": resolve_appid, "release_calls": release_calls,
                "acquire_calls": acquire_calls, "dkm_keys": dkm_keys}

    def _assert_routed(self, recorder, url=_PROXY):
        self.assertTrue(recorder.calls, "expected at least one routed call")
        for _args, kwargs in recorder.calls:
            self.assertEqual(kwargs.get("proxy_url"), url)
            self.assertIs(kwargs.get("require_proxy"), True)

    def _pics_ab(self):
        return {
            "name": "Test Game", "installdir": "Game", "buildid": "777",
            "depots": {
                "10": {"name": "Main Depot",
                       "manifests": {"public": {"gid": "999", "size": "10"}}},
                "11": {"name": "Extra Depot",
                       "manifests": {"public": {"gid": "555", "size": "10"}}},
            },
        }

    def test_12_missing_manifest_leg_via_required_route(self):
        out = self._run_parser(
            appid=4242, lua_depots=[10], manifests={10: "999"},
            filename="4242.zip", metadata={"appid": "4242"},
            run_kwargs={"proxy_url": _PROXY, "require_proxy": True},
            pics_result=self._pics_ab(), gen_result=(_make_manifest_bytes(11, 555), None),
        )
        self.assertIsNone(out["exc"], out["exc"])
        self._assert_routed(out["pics"])
        self._assert_routed(out["gen"])
        self.assertEqual(out["result"]["manifests"].get("11"), "555")
        self.assertEqual(out["dkm_keys"].get("10"), self._KEY,
                         "lua keys are persisted by the local parse")

    def test_13_placeholder_and_branch_legs_via_required_route(self):
        pics = {
            "name": "Test Game", "installdir": "Game", "buildid": "777",
            "depots": {
                "10": {"name": "Main Depot",
                       "manifests": {"public": {"gid": "888", "size": "10"}}},
                "12": {},
            },
        }
        out = self._run_parser(
            appid=4343, lua_depots=[10, 12], manifests={10: "999"},
            filename="4343.zip", metadata={"appid": "4343"},
            run_kwargs={"proxy_url": _PROXY, "require_proxy": True},
            pics_result=pics,
            resolve_result={"12": {"name": "Bonus Content", "dlcappid": "43",
                                   "is_dlc": True, "oslist": "windows"}},
        )
        self.assertIsNone(out["exc"], out["exc"])
        self._assert_routed(out["pics"])
        self._assert_routed(out["resolve"])
        self._assert_routed(out["findb"])
        self.assertEqual(out["result"]["depots"]["12"]["dlcappid"], "43")
        self.assertTrue(out["result"]["depots"]["12"].get("is_dlc"))

    def test_14_require_without_url_fails_closed_no_mutation(self):
        out = self._run_parser(
            appid=4444, lua_depots=[10], manifests={10: "999"},
            filename="4444.zip", metadata={"appid": "4444"},
            run_kwargs={"proxy_url": None, "require_proxy": True},
            pics_result=self._pics_ab(),
        )
        self.assertIsInstance(out["exc"], RuntimeError)
        for recorder in (out["pics"], out["gen"], out["resolve"], out["findb"],
                         out["ensure"], out["resolve_appid"]):
            self.assertEqual(recorder.calls, [])
        self.assertEqual(out["dkm_keys"], {}, "no keys persisted on fail-closed abort")

    def test_15_metadata_snapshot_reacquires_and_persists_no_url(self):
        mgr = _FakeProxyManager()
        out = self._run_parser(
            appid=4545, lua_depots=[10], manifests={10: "999"},
            filename="4545.zip",
            metadata={"appid": "4545", "_require_proxy": True},
            run_kwargs={},
            pics_result=self._pics_ab(), gen_result=(_make_manifest_bytes(11, 555), None),
            acquire_result=(_SECRET_URL, mgr, True),
        )
        self.assertIsNone(out["exc"], out["exc"])
        self.assertEqual(out["acquire_calls"], [((True,), {})],
                         "metadata-required parser reacquires with required=True")
        self._assert_routed(out["pics"], url=_SECRET_URL)
        self._assert_routed(out["gen"], url=_SECRET_URL)
        self.assertEqual(out["release_calls"], [mgr])
        self.assertIs(out["result"].get("_require_proxy"), True,
                      "successful required parse stamps the bool for any queued reparse")
        self.assertNotIn(_SECRET, str(out["result"]))
        self.assertNotIn(_SECRET_URL, str(out["result"]),
                         "credentialed URL never enters parsed game_data")

    def test_16_metadata_snapshot_disabled_now_fails_closed(self):
        out = self._run_parser(
            appid=4646, lua_depots=[10], manifests={10: "999"},
            filename="4646.zip",
            metadata={"appid": "4646", "_require_proxy": True},
            run_kwargs={},
            pics_result=self._pics_ab(),
            acquire_result=(None, None, False),
        )
        self.assertIsInstance(out["exc"], RuntimeError)
        for recorder in (out["pics"], out["gen"], out["resolve"], out["findb"]):
            self.assertEqual(recorder.calls, [])
        self.assertEqual(out["release_calls"], [None])
        self.assertEqual(out["dkm_keys"], {})

    def test_17_manifest_only_resolution_legs_via_required_route(self):
        out = self._run_parser(
            appid=4747, lua_depots=None, manifests={10: "999"},
            filename="bundle.zip", metadata={},
            run_kwargs={"proxy_url": _PROXY, "require_proxy": True},
            pics_result={"depots": {}},
        )
        self.assertIsNone(out["exc"], out["exc"])
        self._assert_routed(out["resolve_appid"])
        self.assertEqual(out["resolve_appid"].calls[0][0][0], "10")
        self._assert_routed(out["ensure"])
        self.assertEqual(out["ensure"].calls[0][0], ("4747", "10"))
        self.assertEqual(out["pics"].calls, [])

    def test_18_outer_raise_sanitized_no_traceback_leak(self):
        import traceback

        boom = RuntimeError(f"PICS exploded via {_SECRET_URL}")
        with self.assertLogs("core.tasks.process_zip_task", level="DEBUG") as cm:
            out = self._run_parser(
                appid=4848, lua_depots=[10], manifests={10: "999"},
                filename="4848.zip", metadata={"appid": "4848"},
                run_kwargs={"proxy_url": _SECRET_URL, "require_proxy": True},
                pics_result=None, pics_exc=boom,
            )
        exc = out["exc"]
        self.assertIsInstance(exc, RuntimeError)
        self.assertNotIn(_SECRET, str(exc))
        self.assertNotIn(_SECRET, "\n".join(cm.output))
        rendered_tb = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__))
        self.assertNotIn(_SECRET, rendered_tb,
                         "terminal traceback must not carry the credentialed route")
        self.assertTrue(exc.__suppress_context__,
                        "sanitized raise suppresses the original exception chain")

    def test_19_helper_catch_logs_redacted(self):
        # resolve_appid_from_depot raises a credentialed error: the parser
        # catch logs it redacted and parsing continues locally.
        with self.assertLogs("core.tasks.process_zip_task", level="DEBUG") as cm:
            out = self._run_parser(
                appid=4949, lua_depots=None, manifests={10: "999"},
                filename="bundle.zip", metadata={},
                run_kwargs={"proxy_url": _SECRET_URL, "require_proxy": True},
                pics_result={"depots": {}},
                resolve_appid_exc=RuntimeError(f"store lookup via {_SECRET_URL}"),
            )
        self.assertIsNone(out["exc"], out["exc"])
        logs = "\n".join(cm.output)
        self.assertIn("Depot resolution failed", logs)
        self.assertNotIn(_SECRET, logs)

        # ensure_depot_keys_for_app raises: same boundary, redacted log.
        with self.assertLogs("core.tasks.process_zip_task", level="DEBUG") as cm:
            out = self._run_parser(
                appid=4949, lua_depots=None, manifests={10: "999"},
                filename="bundle.zip", metadata={"appid": "4949"},
                run_kwargs={"proxy_url": _SECRET_URL, "require_proxy": True},
                pics_result={"depots": {}},
                ensure_exc=RuntimeError(f"key fetch via {_SECRET_URL}"),
            )
        self.assertIsNone(out["exc"], out["exc"])
        logs = "\n".join(cm.output)
        self.assertIn("Failed to ensure depot keys", logs)
        self.assertNotIn(_SECRET, logs)

    def test_20_branch_and_generator_catch_logs_redacted(self):
        pics = {
            "name": "Test Game", "installdir": "Game", "buildid": "777",
            "depots": {
                "10": {"name": "Main Depot",
                       "manifests": {"public": {"gid": "888", "size": "10"}}},
                "11": {"name": "Extra Depot",
                       "manifests": {"public": {"gid": "555", "size": "10"}}},
                "12": {},
            },
        }
        with self.assertLogs("core.tasks.process_zip_task", level="DEBUG") as cm:
            out = self._run_parser(
                appid=5050, lua_depots=[10, 12], manifests={10: "999"},
                filename="5050.zip", metadata={"appid": "5050"},
                run_kwargs={"proxy_url": _SECRET_URL, "require_proxy": True},
                pics_result=pics,
                findb_exc=RuntimeError(f"branch lookup via {_SECRET_URL}"),
                gen_exc=RuntimeError(f"cdn fetch via {_SECRET_URL}"),
            )
        self.assertIsNone(out["exc"], out["exc"])
        logs = "\n".join(cm.output)
        self.assertIn("PICS branch match failed", logs)
        self.assertIn("at0-m fallback failed", logs)
        self.assertNotIn(_SECRET, logs)

    def test_21_helper_pics_tier_log_redacted(self):
        from utils.manifest_resolver import resolve_appid_from_depot

        class _Resp:
            def json(self):
                return {}

        with patch("requests.get", return_value=_Resp()), \
             patch("core.steam_api.get_depot_info_from_api",
                   side_effect=RuntimeError(f"pics tier boom via {_SECRET_URL}")):
            with self.assertLogs("utils.manifest_resolver", level="DEBUG") as cm:
                result = resolve_appid_from_depot(
                    "9999", proxy_url=_SECRET_URL, require_proxy=True)
        self.assertEqual(result, (None, None))
        self.assertNotIn(_SECRET, "\n".join(cm.output))

    def test_22_explicit_url_plus_metadata_flag_effective_require_normalized(self):
        # Explicit proxy_url with require_proxy=False must NOT override a
        # metadata True: effective require becomes True and the URL is
        # normalized (socks5 -> socks5h) before any leg runs.
        out = self._run_parser(
            appid=5151, lua_depots=[10], manifests={10: "999"},
            filename="5151.zip",
            metadata={"appid": "5151", "_require_proxy": True},
            run_kwargs={"proxy_url": "socks5://127.0.0.1:1080",
                        "require_proxy": False},
            pics_result=self._pics_ab(), gen_result=(_make_manifest_bytes(11, 555), None),
        )
        self.assertIsNone(out["exc"], out["exc"])
        self._assert_routed(out["pics"])  # _PROXY is the socks5h form
        self._assert_routed(out["gen"])
        self.assertIs(out["result"].get("_require_proxy"), True)

    def test_23_malformed_route_refused_before_parse_or_mutation(self):
        out = self._run_parser(
            appid=5252, lua_depots=[10], manifests={10: "999"},
            filename="5252.zip", metadata={"appid": "5252"},
            run_kwargs={"proxy_url": f"ftp://user:{_SECRET}@127.0.0.1:21",
                        "require_proxy": False},
            pics_result=self._pics_ab(),
        )
        self.assertIsInstance(out["exc"], RuntimeError)
        self.assertNotIn(_SECRET, str(out["exc"]))
        for recorder in (out["pics"], out["gen"], out["resolve"], out["findb"],
                         out["ensure"], out["resolve_appid"]):
            self.assertEqual(recorder.calls, [])
        self.assertEqual(out["dkm_keys"], {},
                         "malformed route aborts before lua parse/key persistence")

    def test_24_helper_store_route_normalized_and_invalid_skips_network(self):
        from utils.manifest_resolver import resolve_appid_from_depot

        captured = {}

        class _Resp:
            def json(self):
                return {}

        def fake_get(url, **kwargs):
            captured.update(kwargs)
            return _Resp()

        pics = _RecorderFn(result={})
        with patch("requests.get", fake_get), \
             patch("core.steam_api.get_depot_info_from_api", pics):
            result = resolve_appid_from_depot(
                "9999", proxy_url="socks5://127.0.0.1:1080", require_proxy=False)
        self.assertEqual(result, (None, None))
        self.assertEqual(captured.get("proxies"),
                         {"http": _PROXY, "https": _PROXY},
                         "Store tier proxies use the normalized socks5h route (remote DNS)")

        get_calls = []
        with patch("requests.get", lambda *a, **kw: get_calls.append((a, kw))), \
             patch("core.steam_api.get_depot_info_from_api", pics):
            pics.calls.clear()
            result = resolve_appid_from_depot(
                "9999", proxy_url=f"ftp://user:{_SECRET}@127.0.0.1:21",
                require_proxy=False)
        self.assertEqual(result, (None, None))
        self.assertEqual(get_calls, [], "invalid route: zero Store requests")
        self.assertEqual(pics.calls, [], "invalid route: zero PICS calls (local tiers only)")


if __name__ == "__main__":
    unittest.main()
