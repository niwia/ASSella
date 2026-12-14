#!/usr/bin/env python3
"""Hermetic tests for omega_factor startup resume, eventemitter compat, and multi-arch tarball packaging."""

import atexit
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

_OMEGA_RESUME_TEST_ROOT = tempfile.mkdtemp(prefix="omega-resume-env-")
atexit.register(lambda: shutil.rmtree(_OMEGA_RESUME_TEST_ROOT, ignore_errors=True))
_OMEGA_RESUME_HOME = Path(_OMEGA_RESUME_TEST_ROOT) / "home"
(_OMEGA_RESUME_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_OMEGA_RESUME_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_OMEGA_RESUME_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_OMEGA_RESUME_HOME)
os.environ["XDG_DATA_HOME"] = str(_OMEGA_RESUME_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_OMEGA_RESUME_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_OMEGA_RESUME_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core.omega_resume import (  # noqa: E402
    _journal_state_for_job,
    build_install_intent,
    build_resume_game_data,
    clear_finalization_state,
    dismiss_incomplete_omega_job,
    find_incomplete_journal_depots,
    inspect_omega_job,
    key_fingerprint,
    load_install_intent,
    load_pending_finalization,
    scan_incomplete_omega_jobs,
    write_install_intent,
    write_pending_finalization,
)


def sanitize_intent_for_test() -> dict:
    """Full intent for app 480 desiring depots 481+482 (483 deselected)."""
    return build_install_intent(
        {
            "appid": "480",
            "game_name": "Spacewar",
            "installdir": "Spacewar",
            "buildid": "888",
            "branch": "public",
        },
        ["481", "482"],
        manifests={"481": "111", "482": "222"},
    )


def _pack_journal_frame(record: dict) -> bytes:
    payload = json.dumps(record).encode("utf-8")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    return struct.pack("<II", len(payload), crc) + payload


def _write_job_spec(
    out_dir: Path,
    *,
    app_id: int = 480,
    status: str = "running",
    depots=None,
    verify: bool = False,
    saved_unix: int = 1700000000,
    key_for_fp: str = "",
    job_id: str = "j-test",
    filelist=None,
) -> Path:
    omega_dir = out_dir / ".omega"
    omega_dir.mkdir(parents=True, exist_ok=True)
    if depots is None:
        depots = [
            {
                "depot_id": 481,
                "manifest_id": 999,
                "manifest_path": str(out_dir / "481_999.manifest"),
                "key_hex": "",
            }
        ]
    fps = {}
    if key_for_fp:
        for d in depots:
            fps[str(d["depot_id"])] = key_fingerprint(key_for_fp)
    spec = {
        "schema_version": 1,
        "status": status,
        "saved_unix": saved_unix,
        "job_id": job_id,
        "request": {
            "app_id": app_id,
            "depots": depots,
            "output_dir": str(out_dir),
            "max_concurrency": 8,
            "auto_concurrency": None,
            "verify": verify,
            "non_atomic": False,
            "filelist": filelist,
            "servers": {"kind": "directory"},
            "proxy_present": False,
        },
        "key_fingerprints": fps,
    }
    p = omega_dir / "job.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


def _embed_spec_intent(out_dir: Path, intent) -> None:
    """Embed intent in the spec (the only identity discovery offers)."""
    spec_path = Path(out_dir) / ".omega" / "job.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["install_intent"] = intent
    spec_path.write_text(json.dumps(spec), encoding="utf-8")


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


class TestOmegaResume(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="omega-resume-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_finds_running_and_skips_completed_and_upfront_failures(self):
        lib = Path(self.tmp) / "SteamLib"
        common = lib / "steamapps" / "common"

        running_dir = common / "GameRunning"
        _write_job_spec(running_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        (running_dir / ".omega" / "journal.log").write_bytes(
            _pack_journal_frame({"kind": "journal_header", "schema_version": 1})
            + _pack_journal_frame({"kind": "job_started", "job_id": "j-test", "bytes": 1})
            + _pack_journal_frame({"kind": "depot_started", "depot_id": 481, "manifest_id": 999})
            + b"\x10\x00\x00\x00corrupt-tail"  # torn crash tail ignored cleanly
        )

        done_dir = common / "GameCompleted"
        _write_job_spec(done_dir, app_id=730, status="completed", key_for_fp="ab" * 32)

        failed_early_dir = common / "GameFailedEarly"
        _write_job_spec(failed_early_dir, app_id=570, status="failed", key_for_fp="ab" * 32)
        (failed_early_dir / ".omega" / "journal.log").write_bytes(
            _pack_journal_frame({"kind": "depot_failed", "depot_id": 481, "message": "wrong key"})
        )

        failed_mid_dir = common / "GameFailedMid"
        _write_job_spec(failed_mid_dir, app_id=620, status="failed", saved_unix=1700000100, key_for_fp="cd" * 32)
        (failed_mid_dir / ".omega" / "journal.log").write_bytes(
            _pack_journal_frame({"kind": "job_started", "job_id": "j-test", "bytes": 1})
            + _pack_journal_frame({"kind": "depot_started", "depot_id": 481, "manifest_id": 999})
            + _pack_journal_frame({"kind": "depot_failed", "depot_id": 481, "message": "network"})
        )

        # Standalone folder discovered via extra_dirs
        standalone_dir = Path(self.tmp) / "StandaloneGame"
        _write_job_spec(standalone_dir, app_id=888, status="running", saved_unix=1700000200, key_for_fp="ef" * 32)

        def fake_keys(appid):
            return {"481": "ab" * 32} if appid == "480" else {}

        with patch("utils.steam_acf.parse_acf_file", return_value={}), \
             patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            db_cls.return_value.get_all_standalone_games.return_value = []
            jobs = scan_incomplete_omega_jobs(
                steam_libraries=[str(lib)],
                games=[{"appid": "480", "game_name": "Spacewar"}],
                extra_dirs=[str(standalone_dir)],
                key_lookup=fake_keys,
            )

        appids = [j.app_id for j in jobs]
        self.assertEqual(appids, ["888", "620", "480"])
        by_app = {j.app_id: j for j in jobs}
        self.assertFalse(by_app["480"].is_standalone)
        self.assertEqual(by_app["480"].dest_path, str(lib))
        self.assertEqual(by_app["480"].game_name, "Spacewar")
        self.assertEqual(by_app["480"].matched_keys, {"481": "ab" * 32})
        self.assertEqual(by_app["480"].missing_key_depots, [])

        self.assertTrue(by_app["888"].is_standalone)
        self.assertEqual(by_app["888"].dest_path, str(standalone_dir))
        self.assertEqual(by_app["888"].missing_key_depots, ["481"])

    def test_key_fingerprint_mismatch_marks_depot_missing(self):
        game_dir = Path(self.tmp) / "GameBadKey"
        _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="11" * 32)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _app: {"481": "22" * 32},
            )
        self.assertIsNotNone(job)
        self.assertEqual(job.matched_keys, {})
        self.assertEqual(job.missing_key_depots, ["481"])

    def test_build_resume_game_data_and_dismiss(self):
        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "MyGame"
        manifest = Path(self.tmp) / "481_999.manifest"
        manifest.write_bytes(_make_manifest_bytes(481, 999))
        _write_job_spec(
            game_dir,
            app_id=480,
            status="running",
            verify=True,
            key_for_fp="ab" * 32,
            depots=[
                {
                    "depot_id": 481,
                    "manifest_id": 999,
                    "manifest_path": str(manifest),
                    "key_hex": "",
                }
            ],
        )
        # Seed a dummy downloaded file that dismiss must keep intact.
        data_file = game_dir / "game.pak"
        data_file.write_bytes(b"keep")

        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _app: {"481": "ab" * 32},
            )
        game_data, selected, dest_path = build_resume_game_data(job)
        self.assertEqual(selected, ["481"])
        self.assertEqual(dest_path, str(Path(self.tmp) / "SteamLib"))
        self.assertEqual(game_data["download_backend"], "assella")
        self.assertEqual(game_data["job_type"], "verify")
        self.assertEqual(game_data["manifests"], {"481": "999"})
        self.assertEqual(game_data["depots"]["481"]["key"], "ab" * 32)
        self.assertEqual(game_data["_resume_manifest_paths"]["481"], str(manifest))

        self.assertTrue(dismiss_incomplete_omega_job(str(game_dir)))
        self.assertTrue(data_file.exists())
        self.assertFalse((game_dir / ".omega" / "job.json").exists())

    def test_journal_replay_clears_completed_depots(self):
        game_dir = Path(self.tmp) / "MultiDepot"
        omega_dir = game_dir / ".omega"
        omega_dir.mkdir(parents=True)
        (omega_dir / "journal.log").write_bytes(
            _pack_journal_frame({"kind": "depot_started", "depot_id": 481, "manifest_id": 100})
            + _pack_journal_frame({"kind": "depot_started", "depot_id": 482, "manifest_id": 200})
            + _pack_journal_frame({"kind": "depot_completed", "depot_id": 481, "manifest_id": 100, "bytes": 10})
        )
        self.assertEqual(
            find_incomplete_journal_depots(game_dir),
            [{"depot_id": "482", "manifest_id": "200"}],
        )

    def _write_scoped_journal(self, game_dir: Path, frames):
        journal = game_dir / ".omega" / "journal.log"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(b"".join(_pack_journal_frame(f) for f in frames))

    def test_running_all_completed_in_journal_is_not_incomplete(self):
        # Crash landed after journal compaction (all depots completed +
        # job_finished) but before job.json was re-saved as "completed":
        # status is still "running", yet there is nothing to resume.
        game_dir = Path(self.tmp) / "GameDoneButRunning"
        _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test", "bytes": 1},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 999},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 999, "bytes": 10},
            {"kind": "job_finished", "job_id": "j-test"},
        ])
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir), key_lookup=lambda _a: {"481": "ab" * 32}
            )
        self.assertIsNone(job)

    def test_resume_selects_only_incomplete_depots_and_forwards_filelist(self):
        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "MultiGame"
        filelist = Path(self.tmp) / "sel.txt"
        filelist.write_text("# comment\r\nfoo\\bar.txt\r\n\r\n  baz.txt  \n", encoding="utf-8")
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(
            game_dir, app_id=480, status="running", depots=depots,
            key_for_fp="ab" * 32, filelist=str(filelist),
        )
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test", "bytes": 2},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111, "bytes": 1},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
        ])
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job)
        self.assertEqual(job.incomplete_depot_ids, ["482"])
        self.assertEqual(job.matched_keys, {"482": "ab" * 32})
        self.assertTrue(job.filelist_available)
        game_data, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, ["482"])
        self.assertEqual(set(game_data["manifests"]), {"482"})
        self.assertEqual(game_data["selected_files_list"], ["foo/bar.txt", "baz.txt"])
        self.assertNotIn("_resume_filelist_missing", game_data)

    def test_failed_sibling_completed_and_prepare_failed_still_resumable(self):
        # One depot completed inside the job, the other failed before its
        # depot_started (prepare): with nothing left open the old logic
        # skipped the job; the incomplete set must still surface it.
        game_dir = Path(self.tmp) / "MixedFail"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(
            game_dir, app_id=480, status="failed", depots=depots, key_for_fp="ab" * 32
        )
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test", "bytes": 2},
            {"kind": "depot_failed", "depot_id": 482, "message": "cannot read manifest"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111, "bytes": 1},
            {"kind": "job_failed", "job_id": "j-test"},
        ])
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job)
        self.assertEqual(job.incomplete_depot_ids, ["482"])

    def test_prepare_downloads_restores_resume_manifest_path(self):
        from PyQt6.QtCore import QSettings
        from core.tasks.download_depots_task import DownloadDepotsTask

        from steam.core.manifest import DepotManifest

        resume_dir = Path(self.tmp) / "resume_src"
        resume_dir.mkdir()
        saved_mf = resume_dir / "481_999.manifest"
        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        valid_bytes = dm.serialize(compress=False)
        saved_mf.write_bytes(valid_bytes)

        game_data = {
            "appid": "480",
            "game_name": "Spacewar",
            "manifests": {"481": "999"},
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
            "_resume_manifest_paths": {"481": str(saved_mf)},
            "selected_files_list": ["foo/bar.txt", "baz.txt"],
        }
        s = QSettings(os.path.join(self.tmp, "resume.ini"), QSettings.Format.IniFormat)
        ddm = DownloadDepotsTask()
        out_dir = Path(self.tmp) / "out"
        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"):
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(out_dir))
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertTrue(Path(mf_flag).is_file())
        self.assertEqual(Path(mf_flag).read_bytes(), valid_bytes)
        # Selective filelist forwarded from the resume payload reaches argv.
        self.assertIn("-filelist", cmds[0])
        fl_flag = cmds[0][cmds[0].index("-filelist") + 1]
        self.assertEqual(
            Path(fl_flag).read_text(encoding="utf-8").splitlines(),
            ["foo/bar.txt", "baz.txt"],
        )

    def test_job_queue_dispatches_resume_omega_job(self):
        from PyQt6.QtCore import QObject
        from PyQt6.QtWidgets import QApplication
        from managers.job_queue_manager import JobQueueManager

        app = QApplication.instance() or QApplication([])

        class _DummyMW(QObject):
            def __init__(self):
                super().__init__()
                self.task_manager = MagicMock()
                self.task_manager.is_processing = False
                self.log_output = None

            def isVisible(self):
                return False

        mw = _DummyMW()
        jq = JobQueueManager(mw)
        gdata = {"appid": "480", "game_name": "Spacewar", "download_backend": "assella"}
        jq.add_resume_job(gdata, ["481"], self.tmp)
        mw.task_manager.start_omega_resume.assert_called_once_with(
            gdata, ["481"], self.tmp
        )

    def test_eventemitter_compat_and_steam_client_import(self):
        from utils.eventemitter_compat import ensure_eventemitter
        from core import steam_api

        self.assertTrue(ensure_eventemitter())
        self.assertIsNotNone(steam_api.SteamClient)
        client = steam_api.SteamClient()
        hits = []
        client.on("custom_evt", lambda val: hits.append(val))
        client.emit("custom_evt", 7)
        import gevent

        gevent.sleep(0.02)
        self.assertEqual(hits, [7])

        # wait_event must be visible to count_listeners while pending:
        # steam-py's CMClient only parses a message body when a listener
        # exists for that event, so an invisible waiter breaks login live
        # (ChannelEncryptResult body stayed None -> AttributeError).
        waited = []
        waiter = gevent.spawn(lambda: waited.append(client.wait_event("wait_evt", timeout=5)))
        gevent.sleep(0.05)
        self.assertEqual(client.count_listeners("wait_evt"), 1)
        client.emit("wait_evt", 42)
        waiter.join(timeout=5)
        self.assertEqual(waited, [(42,)])
        self.assertEqual(client.count_listeners("wait_evt"), 0)

        # Timeout cleans the pending listener up again.
        self.assertIsNone(client.wait_event("never", timeout=0.1))
        self.assertEqual(client.count_listeners("never"), 0)

    def test_raw_pics_fallback_parses_response_and_reexecutes(self):
        # Arch's python-steam proto lacks supports_package_tokens, so the
        # stock get_product_info raises AttributeError before sending.
        # _raw_pics_get_product_info must round-trip via send_job/wait_event,
        # and _execute_pics_product_info must retry through it.
        import vdf as vdf_mod
        from core import steam_api

        if not steam_api.SteamClient:
            self.skipTest("steam[client] unavailable in this environment")

        class _FakeApp:
            appid = 480
            buffer = vdf_mod.dumps(
                {"appinfo": {"common": {"name": "Spacewar"}}}
            ).encode("utf-8") + b"\x00"
            missing_token = False
            change_number = 7
            sha = b"\x01\x02"
            size = 99

        class _FakeBody:
            apps = [_FakeApp()]
            packages = []
            response_pending = False

        class _FakeMsg:
            body = _FakeBody()

        class _FakeClient:
            def send_job(self, message):
                return "job_1"

            def wait_event(self, job_id, timeout=None, raises=False):
                return (_FakeMsg(),)

        data = steam_api._raw_pics_get_product_info(_FakeClient(), [480])
        self.assertEqual(data["apps"][480]["common"]["name"], "Spacewar")
        self.assertEqual(data["apps"][480]["_change_number"], 7)

        class _FakeWorker:
            client = object()
            calls = []

            def execute(self, func_name, **kwargs):
                self.calls.append(func_name)
                if func_name == "get_product_info":
                    raise AttributeError(
                        'Protocol message CMsgClientPICSProductInfoRequest has '
                        'no "supports_package_tokens" field.'
                    )
                return {"apps": {480: {"common": {"name": "Spacewar"}}}}

        worker = _FakeWorker()
        result = steam_api._execute_pics_product_info(worker, [480], timeout=5)
        self.assertEqual(worker.calls, ["get_product_info", "_assella_raw_pics"])
        self.assertEqual(result["apps"][480]["common"]["name"], "Spacewar")

    def test_build_appimage_workflow_bundles_both_omega_arches_in_tarball(self):
        import yaml

        wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "build-appimage.yml").read_text())
        jobs = wf["jobs"]
        self.assertIn("package_source", jobs)
        self.assertEqual(jobs["package_source"]["needs"], ["meta", "build"])
        self.assertIn("package_source", jobs["publish"]["needs"])
        pkg_steps = "\n".join(str(s) for s in jobs["package_source"]["steps"])
        self.assertIn("omega-bin-*", pkg_steps)
        self.assertIn("omega_factor-aarch64", pkg_steps)

    def test_main_window_prompt_resume_and_discard(self):
        from core.omega_resume import IncompleteOmegaJob
        from ui.main_window import MainWindow

        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "PromptGame"
        spec_path = _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        job = IncompleteOmegaJob(
            app_id="480",
            game_name="Spacewar",
            output_dir=str(game_dir),
            dest_path=str(Path(self.tmp) / "SteamLib"),
            install_dir_name="PromptGame",
            is_standalone=False,
            status="running",
            saved_unix=1700000000,
            verify=False,
            depots=[{"depot_id": 481, "manifest_id": 999, "manifest_path": "", "key_hex": ""}],
            incomplete_depot_ids=["481"],
            key_fingerprints={"481": key_fingerprint("ab" * 32)},
            matched_keys={"481": "ab" * 32},
            missing_key_depots=[],
            proxy_present=False,
        )

        mw = MagicMock()
        mw.isVisible.return_value = True
        mw.task_manager.is_processing = False
        mw.job_queue = MagicMock()

        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", return_value="resume"):
            MainWindow._on_incomplete_omega_jobs_found(mw, [job])
        mw.job_queue.add_resume_job.assert_called_once()
        self.assertTrue(spec_path.exists())

        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", return_value="discard"):
            import threading
            from core.omega_resume import dismiss_incomplete_omega_job as _real_dismiss

            calling_tid = threading.get_ident()
            worker_tids = []

            def _tracked_dismiss(*a, **k):
                worker_tids.append(threading.get_ident())
                return _real_dismiss(*a, **k)

            with patch("core.omega_resume.dismiss_incomplete_omega_job", side_effect=_tracked_dismiss):
                MainWindow._on_incomplete_omega_jobs_found(mw, [job])
                mw._omega_discard_thread.join(timeout=5.0)
        self.assertEqual(len(worker_tids), 1)
        self.assertNotEqual(worker_tids[0], calling_tid, "discard I/O must run off GUI thread")
        self.assertFalse(spec_path.exists())

    def test_main_window_conflict_resume_start_over_and_refusal(self):
        import copy

        from core.omega_resume import IncompleteOmegaJob
        from ui.main_window import MainWindow

        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "ConflictGame"
        spec_path = _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        intent = dict(sanitize_intent_for_test(), worker_job_id="j-test")
        # sanitize_intent describes depots 481+482; align to this spec's depot.
        intent = dict(
            intent,
            desired_depot_ids=["481"],
            manifests={"481": "999"},
        )
        _embed_spec_intent(game_dir, intent)
        keep_file = game_dir / "game.pak"
        keep_file.write_bytes(b"keep")
        job = IncompleteOmegaJob(
            app_id="480",
            game_name="Spacewar",
            output_dir=str(game_dir),
            dest_path=str(Path(self.tmp) / "SteamLib"),
            install_dir_name="ConflictGame",
            is_standalone=False,
            status="running",
            saved_unix=1700000000,
            verify=False,
            depots=[{"depot_id": 481, "manifest_id": 999, "manifest_path": "", "key_hex": ""}],
            incomplete_depot_ids=["481"],
            key_fingerprints={"481": key_fingerprint("ab" * 32)},
            matched_keys={"481": "ab" * 32},
            missing_key_depots=[],
            proxy_present=False,
            job_id="j-test",
            install_intent=intent,
        )
        mw = MagicMock()
        mw.isVisible.return_value = True
        mw.task_manager.is_processing = False
        mw.job_queue = MagicMock()

        # Resume reuses the queue path with the original attempt's data.
        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", return_value="resume"):
            MainWindow._on_incomplete_omega_jobs_found(mw, [job], omega_conflict=True)
        mw.job_queue.add_resume_job.assert_called_once()
        _gd, _sel, _dest = mw.job_queue.add_resume_job.call_args[0]
        self.assertEqual(_gd.get("_omega_resume_job_id"), "j-test")
        self.assertTrue(spec_path.exists())
        mw.job_queue.add_resume_job.reset_mock()

        # Start Over: exact job+fingerprint dismiss, no game-file deletion,
        # and the retry-yourself notice is surfaced on the main thread.
        seen = {}

        def _choices(*args, **kwargs):
            seen["args"] = args
            return "start_over"

        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", side_effect=_choices):
            MainWindow._on_incomplete_omega_jobs_found(mw, [job], omega_conflict=True)
            mw._omega_discard_thread.join(timeout=5.0)
        self.assertIn(("Start Over", "start_over"), seen["args"][3])
        self.assertFalse(spec_path.exists())
        self.assertTrue(keep_file.exists())
        mw._main_thread_callable.emit.assert_called_once()
        surface = mw._main_thread_callable.emit.call_args[0][0]
        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.information") as info:
            surface()
        info.assert_called_once()
        self.assertIn("retry your", str(info.call_args).lower())
        mw._main_thread_callable.emit.reset_mock()

        # Refusal: a stale fingerprint must leave the spec in place and
        # surface nothing-was-discarded instead of silently succeeding.
        spec_path = _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        _embed_spec_intent(game_dir, intent)
        stale_job = copy.copy(job)
        stale_job.install_intent = dict(intent, buildid="999999")
        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", return_value="start_over"):
            MainWindow._on_incomplete_omega_jobs_found(mw, [stale_job], omega_conflict=True)
            mw._omega_discard_thread.join(timeout=5.0)
        self.assertTrue(spec_path.exists())
        self.assertTrue(keep_file.exists())
        mw._main_thread_callable.emit.assert_called_once()
        surface = mw._main_thread_callable.emit.call_args[0][0]
        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.warning") as warn:
            surface()
        warn.assert_called_once()
        self.assertIn("refused", str(warn.call_args).lower())

    def test_plugin_marker_cleanup_removes_omega_dir(self):
        from utils.plugin_games import _remove_accela_markers

        game_dir = Path(self.tmp) / "OwnedGame"
        (game_dir / ".omega").mkdir(parents=True)
        (game_dir / ".omega" / "job.json").write_text('{"status": "running"}')
        (game_dir / ".DepotDownloader").mkdir()
        (game_dir / "game.exe").write_bytes(b"keep-me")
        removed = _remove_accela_markers(str(game_dir))
        self.assertFalse((game_dir / ".omega").exists())
        self.assertFalse((game_dir / ".DepotDownloader").exists())
        self.assertTrue((game_dir / "game.exe").exists())
        self.assertTrue(any(str(p).endswith(".omega") for p in removed), removed)

    def test_startup_prompt_defers_while_processing_then_retries(self):
        from PyQt6.QtWidgets import QApplication
        from core.omega_resume import IncompleteOmegaJob
        from ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "BusyGame"
        spec_path = _write_job_spec(game_dir, app_id=480, status="running", key_for_fp="ab" * 32)
        job = IncompleteOmegaJob(
            app_id="480", game_name="Spacewar", output_dir=str(game_dir),
            dest_path=str(Path(self.tmp) / "SteamLib"), install_dir_name="BusyGame",
            is_standalone=False, status="running", saved_unix=1700000000,
            verify=False,
            depots=[{"depot_id": 481, "manifest_id": 999, "manifest_path": "", "key_hex": ""}],
            incomplete_depot_ids=["481"],
            key_fingerprints={"481": key_fingerprint("ab" * 32)},
            matched_keys={"481": "ab" * 32}, missing_key_depots=[], proxy_present=False,
        )
        mw = MagicMock()
        mw.isVisible.return_value = True
        mw.task_manager.is_processing = True
        mw.job_queue = MagicMock()

        with patch("ui.main_window.QTimer.singleShot") as shot, \
             patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices") as choices:
            MainWindow._on_incomplete_omega_jobs_found(mw, [job])
            choices.assert_not_called()
            self.assertEqual(mw._pending_omega_jobs, [job])
            shot.assert_called_once()
            # Still busy -> re-arms; idle -> prompt actually shows.
            MainWindow._retry_pending_omega_prompt(mw)
            self.assertEqual(shot.call_count, 2)
            mw.task_manager.is_processing = False
            # mw is a MagicMock "self": bind the real handler explicitly so
            # the retry's self._on... call dispatches to the class method.
            mw._on_incomplete_omega_jobs_found = (
                lambda jobs: MainWindow._on_incomplete_omega_jobs_found(mw, jobs)
            )
            with patch("ui.dialogs.themed_message_box.ThemedMessageBox.choices", return_value="discard") as choices2:
                MainWindow._retry_pending_omega_prompt(mw)
            choices2.assert_called_once()
        mw._omega_discard_thread.join(timeout=5.0)
        self.assertFalse(spec_path.exists())

    def test_prepare_downloads_recovers_from_local_ddm_and_manifests_without_network(self):
        from PyQt6.QtCore import QSettings
        from core.tasks.download_depots_task import DownloadDepotsTask
        from steam.core.manifest import DepotManifest

        dest_lib = Path(self.tmp) / "SteamLib"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        local_mf = ddm_dir / "481_999.manifest"
        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        valid_ddm_bytes = dm.serialize(compress=False)
        local_mf.write_bytes(valid_ddm_bytes)

        game_data = {
            "appid": "480",
            "game_name": "Spacewar",
            "installdir": "Spacewar",
            "manifests": {"481": "999"},
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
        }
        s = QSettings(os.path.join(self.tmp, "ddm_cache.ini"), QSettings.Format.IniFormat)
        temp_root = Path(self.tmp) / "tmp_work"
        temp_root.mkdir()
        ddm = DownloadDepotsTask()
        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=str(temp_root)), \
             patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
             patch("utils.game_modes.resolve_install_layout", return_value=(False, str(game_dir))), \
             patch("utils.manifest_resolver.sanitize_manifest_file"), \
             patch("core.morrenus_api.generate_single_manifest") as gen_mock:
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(dest_lib))
        gen_mock.assert_not_called()
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertEqual(Path(mf_flag).read_bytes(), valid_ddm_bytes)

    def test_prepare_downloads_sanitizes_before_validating_local_manifest(self):
        from PyQt6.QtCore import QSettings
        from core.tasks.download_depots_task import DownloadDepotsTask
        from steam.core.manifest import DepotManifest
        import utils.manifest_resolver as resolver

        dest_lib = Path(self.tmp) / "SteamLibSan"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        local_mf = ddm_dir / "481_999.manifest"
        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        mapping = dm.payload.mappings.add()
        mapping.filename = "bin/game\x00.exe"
        mapping.size = 0
        mapping.flags = 0x20
        local_mf.write_bytes(dm.serialize(compress=False))

        dm_clean = DepotManifest()
        dm_clean.metadata.depot_id = 481
        dm_clean.metadata.gid_manifest = 999
        clean_mapping = dm_clean.payload.mappings.add()
        clean_mapping.filename = "bin/game.exe"
        clean_mapping.size = 0
        clean_mapping.flags = 0x20
        expected_clean_bytes = dm_clean.serialize(compress=False)

        game_data = {
            "appid": "480",
            "game_name": "Spacewar",
            "installdir": "Spacewar",
            "manifests": {"481": "999"},
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
        }
        s = QSettings(os.path.join(self.tmp, "ddm_san.ini"), QSettings.Format.IniFormat)
        temp_root = Path(self.tmp) / "tmp_work_san"
        temp_root.mkdir()
        ddm = DownloadDepotsTask()
        call_order = []
        real_sanitize = resolver.sanitize_manifest_file
        real_validate = resolver.validate_manifest_identity

        def tracked_sanitize(path):
            call_order.append("sanitize")
            return real_sanitize(path)

        def tracked_validate(path, **kwargs):
            call_order.append("validate")
            return real_validate(path, **kwargs)

        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=str(temp_root)), \
             patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
             patch("utils.game_modes.resolve_install_layout", return_value=(False, str(game_dir))), \
             patch("utils.manifest_resolver.sanitize_manifest_file", side_effect=tracked_sanitize), \
             patch("utils.manifest_resolver.validate_manifest_identity", side_effect=tracked_validate), \
             patch("core.morrenus_api.generate_single_manifest") as gen_mock:
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(dest_lib))
        self.assertEqual(call_order[:2], ["sanitize", "validate"])
        gen_mock.assert_not_called()
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertEqual(Path(mf_flag).read_bytes(), expected_clean_bytes)

    def test_cli_move_manifests_falls_back_to_game_ddm_dir(self):
        import logging
        from managers.cli_manager import CLITaskManager

        dest_lib = Path(self.tmp) / "SteamLib"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        expected_bytes = _make_manifest_bytes(481, 999)
        (ddm_dir / "481_999.manifest").write_bytes(expected_bytes)

        tm = CLITaskManager(MagicMock(), logging.getLogger("test"))
        tm.game_data = {"appid": "480", "installdir": "Spacewar", "manifests": {"481": "999"}}
        tm.current_dest_path = str(dest_lib)
        temp_empty = Path(self.tmp) / "no_temp"
        with patch("tempfile.gettempdir", return_value=str(temp_empty)):
            tm._move_manifests_to_depotcache()
        copied = dest_lib / "depotcache" / "481_999.manifest"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), expected_bytes)

    def test_steam_worker_connect_and_login_skips_redundant_wait_when_already_logged_on(self):
        from core.steam_api import _SteamClientWorker

        worker = _SteamClientWorker()
        fake_client = MagicMock()
        fake_client.connect.return_value = True
        fake_client.connected = True
        fake_client.logged_on = True
        with patch.object(worker, "_setup_client", lambda: setattr(worker, "client", fake_client)):
            ok = worker._connect_and_login(max_retries=1, timeout=8)
        self.assertTrue(ok)
        fake_client.anonymous_login.assert_called_once()
        fake_client.wait_event.assert_not_called()

    # -- journal scope: requested minus durable matching completions --------

    def test_journal_scope_includes_prepare_failed_and_open_depots(self):
        # Audit #2: B failed during manifest preparation (depot_failed, no
        # depot_started) while A completed and C is still open. The old
        # logic returned only the open depot (C), silently dropping B.
        game_dir = Path(self.tmp) / "ScopeGame"
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j1"},
            {"kind": "depot_failed", "depot_id": 482, "message": "cannot read manifest"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_started", "depot_id": 483, "manifest_id": 333},
            {"kind": "depot_started", "depot_id": 9999, "manifest_id": 1},
        ])
        state = _journal_state_for_job(
            game_dir, ["481", "482", "483"], "j1",
            {"481": "111", "482": "222", "483": "333"},
        )
        self.assertEqual(state["incomplete_ids"], ["482", "483"])
        self.assertEqual(state["completed_ids"], ["481"])
        self.assertNotIn("9999", state["open_ids"])  # out-of-spec ignored

    def test_journal_scope_wrong_manifest_completion_does_not_count(self):
        game_dir = Path(self.tmp) / "ScopeManifest"
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j1"},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 999},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
        ])
        state = _journal_state_for_job(
            game_dir, ["481", "482"], "j1", {"481": "111", "482": "222"}
        )
        # Completion for GID 999 proves nothing about requested GID 111.
        self.assertEqual(state["incomplete_ids"], ["481", "482"])

    def test_journal_scope_stops_at_next_job_and_handles_successive_crashes(self):
        game_dir = Path(self.tmp) / "ScopeSuccessive"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        manifests = {"481": "111", "482": "222"}
        # Crash 1 (j1): A completed, B started and crashed.
        # Crash 2 (j2, the saved spec now): B started again and crashed.
        # The j2 slice alone governs: A (completed only under j1) is
        # re-checked, B is open — nothing completed is silently lost, and
        # j1's records do not leak into j2's scope.
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j1"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
            {"kind": "job_started", "job_id": "j2"},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
        ])
        state_j2 = _journal_state_for_job(game_dir, ["481", "482"], "j2", manifests)
        self.assertEqual(state_j2["incomplete_ids"], ["481", "482"])
        # Records after a later job_started must not count for the earlier job.
        state_j1 = _journal_state_for_job(game_dir, ["481", "482"], "j1", manifests)
        self.assertEqual(state_j1["incomplete_ids"], ["482"])

        # End-to-end through inspect/build with the j2 spec.
        _write_job_spec(game_dir, app_id=480, status="running", depots=depots,
                        key_for_fp="ab" * 32, job_id="j2")
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job)
        self.assertEqual(job.job_id, "j2")
        self.assertEqual(job.incomplete_depot_ids, ["481", "482"])
        # Rust resume needs keys for every spec depot, not only the subset.
        self.assertEqual(set(job.resume_matched_keys), {"481", "482"})

    # -- installation intent -------------------------------------------------

    def test_install_intent_allowlist_drops_secrets(self):
        game_data = {
            "appid": "480",
            "game_name": "Spacewar",
            "installdir": "Spacewar",
            "buildid": "888",
            "branch": "beta",
            "pin_build": False,
            "selected_dlcs": ["1001"],
            "selected_files_list": ["bin\\game.exe"],
            "app_token": "SECRET-TOKEN",
            "depots": {"481": {"key": "cd" * 32}},
            "proxy_url": "socks5h://user:pass@127.0.0.1:1080",
            "_omega_direct_consent": True,
        }
        intent = build_install_intent(
            game_data, ["481", "482"], manifests={"481": "111"},
            proxy_required=True,
        )
        blob = json.dumps(intent)
        self.assertNotIn("SECRET-TOKEN", blob)
        self.assertNotIn("cd" * 32, blob)
        self.assertNotIn("pass", blob)
        self.assertNotIn("consent", blob)
        self.assertEqual(intent["desired_depot_ids"], ["481", "482"])
        self.assertEqual(intent["manifests"], {"481": "111"})
        self.assertEqual(intent["pin_build"], False)  # explicit unpin kept
        self.assertTrue(intent["proxy_required"])
        self.assertEqual(intent["selected_files"], ["bin/game.exe"])

        out_dir = Path(self.tmp) / "IntentGame"
        write_install_intent(out_dir, intent)
        loaded = load_install_intent(out_dir)
        self.assertEqual(loaded, intent)

    def test_resume_payload_separates_execution_from_intent(self):
        game_dir = Path(self.tmp) / "IntentResume"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(game_dir, app_id=480, status="running", depots=depots,
                        key_for_fp="ab" * 32)
        intent = build_install_intent(
            {"appid": "480", "buildid": "888", "branch": "beta", "pin_build": True},
            ["481", "482"], manifests={"481": "111", "482": "222"},
        )
        # A Rust-bound loose intent file carries its worker binding; the
        # spec above is job "j-test", so attribute it exactly. Modern
        # specs also embed the intent in job.json -- that embedded copy
        # is the identity discovery/finalize/ack chain binds to.
        intent = dict(intent, worker_job_id="j-test")
        write_install_intent(game_dir, intent)
        _embed_spec_intent(game_dir, intent)
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
        ])
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        game_data, selected, _dest = build_resume_game_data(job)
        # Execution remains the incomplete subset only...
        self.assertEqual(selected, ["482"])
        self.assertEqual(game_data["manifests"], {"482": "222"})
        # ...while finalization intent keeps the full desired installation.
        full = game_data["_omega_install_intent"]
        self.assertEqual(full["desired_depot_ids"], ["481", "482"])
        self.assertEqual(full["manifests"], {"481": "111", "482": "222"})
        self.assertEqual(game_data["buildid"], "888")
        self.assertEqual(game_data["branch"], "beta")
        self.assertEqual(game_data["pin_build"], True)
        self.assertEqual(game_data["_omega_resume_output_dir"], str(game_dir))

        # Negative attribution: with NO embedded spec intent, a
        # same-scope loose intent -- wrong worker, missing worker, or
        # even exact worker -- must NOT be adopted or offered as
        # recoverable intent (loose-only format is not recoverable;
        # embedded identity is required).
        _spec_path = game_dir / ".omega" / "job.json"
        _plain_spec = json.loads(_spec_path.read_text(encoding="utf-8"))
        _plain_spec.pop("install_intent", None)
        _spec_path.write_text(json.dumps(_plain_spec), encoding="utf-8")
        for bad_worker in ("other-job", None, "j-test"):
            write_install_intent(
                game_dir, dict(intent, worker_job_id=bad_worker)
            )
            with patch("managers.db_manager.DatabaseManager") as db_cls:
                db_cls.return_value.get_game_info.return_value = None
                bad_job = inspect_omega_job(
                    str(game_dir),
                    key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
                )
            self.assertIsNotNone(bad_job)
            self.assertIsNone(bad_job.install_intent)
            bad_gd, _sel, _d = build_resume_game_data(bad_job)
            self.assertNotIn("_omega_install_intent", bad_gd)

    # -- .depot tracking + metadata preservation -----------------------------

    def _seed_depot_file(self, base: Path, appid="480"):
        depots_dir = base / "depots"
        depots_dir.mkdir(parents=True, exist_ok=True)
        depot_file = depots_dir / f"{appid}.depot"
        depot_file.write_text("481: 111\n482: 222\n483: 333\n", encoding="utf-8")
        return depot_file

    def test_depot_tracking_intent_preserves_completed_prunes_only_deselected(self):
        from managers.finalize.post_install import PostInstallMixin

        base = Path(self.tmp) / "base_intent"
        depot_file = self._seed_depot_file(base)
        # A(481) completed before the crash, B(482) is being retried now,
        # C(483) is truly deselected in the full intent → only C is removed.
        game_data = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_install_intent": sanitize_intent_for_test(),
        }
        with patch("managers.finalize.post_install.get_base_path", return_value=base):
            PostInstallMixin._save_main_depot_info(game_data, ["482"], {"482": "222"})
        lines = depot_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            {line.split(":")[0].strip() for line in lines}, {"481", "482"}
        )

    def test_depot_tracking_legacy_resume_never_prunes(self):
        from managers.finalize.post_install import PostInstallMixin

        base = Path(self.tmp) / "base_legacy"
        depot_file = self._seed_depot_file(base)
        # No intent (legacy subset job): existing entries are preserved even
        # though only 482 is executing now.
        game_data = {"appid": "480", "from_omega_resume": True}
        with patch("managers.finalize.post_install.get_base_path", return_value=base):
            PostInstallMixin._save_main_depot_info(game_data, ["482"], {"482": "222"})
        lines = depot_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            {line.split(":")[0].strip() for line in lines}, {"481", "482", "483"}
        )

    def test_depot_tracking_persistence_failure_propagates(self):
        from managers.finalize.post_install import PostInstallMixin

        base_file = Path(self.tmp) / "base_is_a_file"
        base_file.write_text("not a dir", encoding="utf-8")
        game_data = {"appid": "480"}
        with patch("managers.finalize.post_install.get_base_path", return_value=base_file):
            with self.assertRaises(OSError):
                PostInstallMixin._save_main_depot_info(game_data, ["481"], {"481": "111"})

    def test_metadata_selection_preserved_for_intent_and_legacy(self):
        from utils.assella_metadata import write_accela_metadata

        lib = Path(self.tmp) / "MetaLib"
        meta_dir = lib / "steamapps" / "common" / "MetaGame" / ".DepotDownloader"
        meta_dir.mkdir(parents=True)
        meta_path = meta_dir / "metadata.json"
        meta_path.write_text(
            json.dumps({
                "appid": "480", "buildid": "777",
                "selected_depots_list": ["481", "482", "483"],
            }),
            encoding="utf-8",
        )
        # Legacy resume subset must not shrink metadata or blank the buildid.
        write_accela_metadata(
            str(lib),
            {
                "appid": "480", "installdir": "MetaGame", "buildid": "",
                "selected_depots_list": ["482"], "from_omega_resume": True,
            },
            1234,
        )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["selected_depots_list"], ["481", "482", "483"])
        self.assertEqual(meta["buildid"], "777")

        # Intent case: metadata follows the full desired selection.
        write_accela_metadata(
            str(lib),
            {
                "appid": "480", "installdir": "MetaGame", "buildid": "",
                "selected_depots_list": ["482"],
                "_omega_install_intent": sanitize_intent_for_test(),
            },
            1234,
        )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["selected_depots_list"], ["481", "482"])

    # -- pending finalization -------------------------------------------------

    def test_finalization_only_from_marker_and_journal_reconciliation(self):
        game_dir = Path(self.tmp) / "FinalizeGame"
        _write_job_spec(game_dir, app_id=480, status="completed", key_for_fp="ab" * 32)
        intent = dict(sanitize_intent_for_test(), worker_job_id="j-test")
        write_install_intent(game_dir, intent)
        write_pending_finalization(
            game_dir, {"appid": "480", "game_name": "Spacewar"}, intent
        )
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
            {"kind": "depot_completed", "depot_id": 482, "manifest_id": 222},
            {"kind": "job_finished", "job_id": "j-test"},
        ])
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(game_dir, app_id=480, status="completed", depots=depots,
                        key_for_fp="ab" * 32)
        _embed_spec_intent(game_dir, intent)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job)
        self.assertTrue(job.finalization_only)
        self.assertEqual(job.incomplete_depot_ids, [])
        game_data, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, [])
        self.assertTrue(game_data["_omega_finalization_only"])
        self.assertEqual(
            game_data["_omega_install_intent"]["desired_depot_ids"], ["481", "482"]
        )

        # Journal reconciliation without the marker: spec already "completed"
        # but the app died before the marker could be written — durable
        # journal completions + intent still mean finalize-only.
        (game_dir / ".omega" / "pending-finalization.json").unlink()
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job_completed_no_marker = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job_completed_no_marker)
        self.assertTrue(job_completed_no_marker.finalization_only)

        # Same with a stale "running" spec (terminal-save failure).
        _write_job_spec(game_dir, app_id=480, status="running", depots=depots,
                        key_for_fp="ab" * 32)
        _embed_spec_intent(game_dir, intent)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job2 = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNotNone(job2)
        self.assertTrue(job2.finalization_only)
        # Once finalization state is consumed, discovery must not re-offer.
        # Production order is durable ack first, then sidecar cleanup;
        # the ack is what suppresses rediscovery of the embedded intent.
        from core.omega_resume import write_finalization_ack

        self.assertTrue(write_finalization_ack(game_dir, intent["intent_id"], "j-test"))
        clear_finalization_state(game_dir)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job3 = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNone(job3)

    def test_finalize_completion_clears_marker_only_after_writes(self):
        from managers.finalize.post_install import PostInstallMixin

        game_dir = Path(self.tmp) / "MarkerGame"
        game_dir.mkdir(parents=True)
        intent = sanitize_intent_for_test()
        write_install_intent(game_dir, intent)
        write_pending_finalization(game_dir, {"appid": "480"}, intent)
        base = Path(self.tmp) / "base_marker"

        class _Dummy:
            pass

        dummy = _Dummy()
        dummy.game_data = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_install_intent": intent,
            "_omega_output_dir": str(game_dir),
            "selected_depots_list": ["482"],
            "manifests": {"482": "222"},
        }
        dummy.current_dest_path = str(game_dir)
        seen = {}

        def fake_create(_size):
            seen["selected"] = list(dummy.game_data["selected_depots_list"])
            seen["manifests"] = dict(dummy.game_data["manifests"])
            return True

        dummy._move_manifests_to_depotcache = lambda: None
        dummy._seed_ddm_delta_cache = lambda: None
        dummy._create_acf_file = fake_create
        dummy._save_main_depot_info = PostInstallMixin._save_main_depot_info
        dummy._consume_omega_finalization_state = (
            lambda: PostInstallMixin._consume_omega_finalization_state(dummy)
        )
        dummy._omega_output_candidates = (
            lambda: PostInstallMixin._omega_output_candidates(dummy)
        )

        with patch("managers.finalize.post_install.get_base_path", return_value=base), \
             patch("managers.finalize.post_install.get_game_directory", return_value=str(game_dir)):
            PostInstallMixin._finalize_acf_and_manifests(dummy, 0)
        # Finalizer saw the full intent, not the execution subset.
        self.assertEqual(seen["selected"], ["481", "482"])
        self.assertEqual(seen["manifests"], {"481": "111", "482": "222"})
        # Round-2: _finalize_acf_and_manifests no longer consumes recovery
        # state — late DB/registration failures must stay retryable. The
        # consume boundary is _finalize_job_logic success.
        self.assertIsNotNone(load_pending_finalization(game_dir))
        self.assertIsNotNone(load_install_intent(game_dir))
        with patch("managers.finalize.post_install.get_game_directory", return_value=str(game_dir)):
            dummy._consume_omega_finalization_state()
        self.assertIsNone(load_pending_finalization(game_dir))
        self.assertIsNone(load_install_intent(game_dir))

        # Failure path: marker/intent survive for a finalization-only retry.
        write_install_intent(game_dir, intent)
        write_pending_finalization(game_dir, {"appid": "480"}, intent)
        dummy._create_acf_file = lambda _size: False
        with patch("managers.finalize.post_install.get_base_path", return_value=base), \
             patch("managers.finalize.post_install.get_game_directory", return_value=str(game_dir)):
            with self.assertRaises(RuntimeError):
                PostInstallMixin._finalize_acf_and_manifests(dummy, 0)
        self.assertIsNotNone(load_pending_finalization(game_dir))
        self.assertIsNotNone(load_install_intent(game_dir))

    # -- TaskManager seams -----------------------------------------------------

    def test_start_omega_resume_forces_omega_and_seeds_intent_metadata(self):
        from managers.task_manager import TaskManager
        from core.tasks.omega_download_task import OmegaDownloadTask

        tm = TaskManager.__new__(TaskManager)
        captured = {}
        tm._start_download = lambda sel, dest: captured.update(sel=list(sel), dest=dest)
        intent = build_install_intent(
            {"appid": "480", "branch": "beta", "buildid": "888", "pin_build": False},
            ["481", "482"], manifests={"481": "111", "482": "222"},
        )
        game_data = {
            "appid": "480", "game_name": "Spacewar",
            "_omega_install_intent": intent, "from_omega_resume": True,
        }
        tm.start_omega_resume(game_data, ["482"], self.tmp)
        self.assertEqual(captured["sel"], ["482"])
        self.assertEqual(tm.current_job_metadata["branch"], "beta")
        self.assertEqual(tm.current_job_metadata["buildid"], "888")
        # Explicit unpin is preserved as an explicit decision, not dropped.
        self.assertIs(tm.current_job_metadata["pin_build"], False)
        self.assertEqual(tm.game_data["selected_depots_list"], ["482"])

        # Regardless of the current engine preference, resumes use Omega.
        tm.game_data = {"from_omega_resume": True}
        tm.settings = MagicMock()
        self.assertIsInstance(tm._select_download_task_for_job(), OmegaDownloadTask)
        tm.game_data = {}
        with patch(
            "core.tasks.omega_download_task.select_depot_download_task",
            return_value="sentinel-task",
        ) as select_mock:
            self.assertEqual(tm._select_download_task_for_job(), "sentinel-task")
            select_mock.assert_called_once()

    def test_omega_proxy_gate_pending_helper(self):
        from managers.task_manager import TaskManager

        tm = TaskManager.__new__(TaskManager)
        # Durable fields only: a worker-cleared transient flag must not
        # ungate achievement generation.
        tm.game_data = {
            "from_omega_resume": True,
            "_omega_proxy_gate_pending": False,
            "_omega_resume_proxy_required": True,
        }
        self.assertTrue(tm._omega_proxy_gate_pending())
        tm.game_data = {
            "from_omega_resume": True,
            "_omega_finalization_only": True,
            "_omega_resume_proxy_required": True,
        }
        self.assertTrue(tm._omega_proxy_gate_pending())
        tm.game_data = {
            "from_omega_resume": True,
            "_omega_install_intent": {"proxy_required": True},
        }
        self.assertTrue(tm._omega_proxy_gate_pending())
        tm.game_data = {"from_omega_resume": True, "_omega_proxy_gate_pending": True}
        self.assertFalse(tm._omega_proxy_gate_pending())
        tm.game_data = {}
        self.assertFalse(tm._omega_proxy_gate_pending())

    # -- round-2: pinned sidecar IO + lease ------------------------------------

    def test_intent_write_pinned_perms_symlink_and_lease(self):
        import fcntl as _fcntl

        intent = sanitize_intent_for_test()
        game_dir = Path(self.tmp) / "PinnedGame"
        game_dir.mkdir(parents=True)
        write_install_intent(game_dir, intent)
        omega_dir = game_dir / ".omega"
        self.assertEqual(oct(omega_dir.stat().st_mode & 0o777), "0o700")
        intent_file = omega_dir / "install-intent.json"
        self.assertEqual(oct(intent_file.stat().st_mode & 0o777), "0o600")

        # Symlinked .omega must never redirect the write outside the install.
        ext_dir = Path(self.tmp) / "External"
        ext_dir.mkdir()
        victim = ext_dir / "victim.txt"
        victim.write_text("keep-me", encoding="utf-8")
        evil_game = Path(self.tmp) / "EvilGame"
        evil_game.mkdir()
        (evil_game / ".omega").symlink_to(ext_dir, target_is_directory=True)
        with self.assertRaises((OSError, RuntimeError)):
            write_install_intent(evil_game, intent)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
        self.assertFalse((ext_dir / "install-intent.json").exists())

        # Symlinked intent file: replace replaces the link, not the target.
        link_path = omega_dir / "install-intent.json"
        link_path.unlink()
        link_path.symlink_to(victim)
        write_install_intent(game_dir, intent)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
        self.assertFalse(link_path.is_symlink())
        self.assertEqual(load_install_intent(game_dir)["appid"], "480")

        # Lease held by a (simulated) worker: intent overwrite refused.
        lock_fd = os.open(omega_dir / "install.lock", os.O_RDWR | os.O_CREAT, 0o600)
        _fcntl.flock(lock_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            with self.assertRaises(RuntimeError):
                write_install_intent(game_dir, intent)
        finally:
            _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
            os.close(lock_fd)
        write_install_intent(game_dir, intent)  # succeeds after release

    def test_stale_intent_for_other_attempt_not_attributed_to_spec(self):
        # B's intent died before B's worker replaced A's completed spec:
        # A's journal completions must not finalize B's desired set.
        game_dir = Path(self.tmp) / "StaleIntentGame"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
            {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(game_dir, app_id=480, status="completed", depots=depots,
                        key_for_fp="ab" * 32)
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_started", "depot_id": 482, "manifest_id": 222},
            {"kind": "depot_completed", "depot_id": 482, "manifest_id": 222},
            {"kind": "job_finished", "job_id": "j-test"},
        ])
        stale_intent = build_install_intent(
            {"appid": "480", "buildid": "999"}, ["483"], manifests={"483": "333"}
        )
        write_install_intent(game_dir, stale_intent)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        self.assertIsNone(job)

    def test_marker_for_other_worker_job_ignored(self):
        game_dir = Path(self.tmp) / "MarkerMismatch"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
        ]
        _write_job_spec(game_dir, app_id=480, status="completed", depots=depots,
                        key_for_fp="ab" * 32)
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
            {"kind": "depot_completed", "depot_id": 481, "manifest_id": 111},
            {"kind": "job_finished", "job_id": "j-test"},
        ])
        intent = build_install_intent(
            {"appid": "480"}, ["481"], manifests={"481": "111"}
        )
        intent = dict(intent, worker_job_id="j-test")
        write_install_intent(game_dir, intent)
        _embed_spec_intent(game_dir, intent)
        # Foreign marker seeded directly on disk (the production writer now
        # refuses this mismatch under the lease): discovery must ignore it.
        from core.omega_resume import build_pending_finalization as _bpf

        _foreign = _bpf({"appid": "480"}, game_dir, intent, worker_job_id="other-job")
        (game_dir / ".omega" / "pending-finalization.json").write_text(
            json.dumps(_foreign), encoding="utf-8"
        )
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir), key_lookup=lambda _a: {"481": "ab" * 32}
            )
        # Intent matches spec and journal is complete -> journal source
        # still yields finalization-only, but the foreign marker must not
        # be the reason: clearing only the intent disables discovery.
        self.assertIsNotNone(job)
        self.assertTrue(job.finalization_only)
        # Production consume order: durable ack (suppresses rediscovery
        # of the embedded intent forever), then sidecar cleanup.
        from core.omega_resume import write_finalization_ack

        self.assertTrue(write_finalization_ack(game_dir, intent["intent_id"], "j-test"))
        clear_finalization_state(game_dir)
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job2 = inspect_omega_job(
                str(game_dir), key_lookup=lambda _a: {"481": "ab" * 32}
            )
        self.assertIsNone(job2)

    def test_clear_finalization_only_own_attempt(self):
        from core.omega_resume import intent_fingerprint

        game_dir = Path(self.tmp) / "OwnAttemptGame"
        game_dir.mkdir(parents=True)
        intent_a = sanitize_intent_for_test()
        intent_b = build_install_intent(
            {"appid": "480", "buildid": "777"}, ["481", "482"],
            manifests={"481": "111", "482": "222"},
        )
        write_install_intent(game_dir, intent_a)
        write_pending_finalization(game_dir, {"appid": "480"}, intent_a, worker_job_id="j-a")
        # Clearing for attempt B must leave attempt A's state untouched.
        clear_finalization_state(
            game_dir,
            expected_intent_fingerprint=intent_fingerprint(intent_b),
            expected_worker_job_id="j-b",
        )
        self.assertIsNotNone(load_install_intent(game_dir))
        self.assertIsNotNone(load_pending_finalization(game_dir))
        # Clearing for the owning attempt consumes both.
        clear_finalization_state(
            game_dir,
            expected_intent_fingerprint=intent_fingerprint(intent_a),
            expected_worker_job_id="j-a",
        )
        self.assertIsNone(load_install_intent(game_dir))
        self.assertIsNone(load_pending_finalization(game_dir))

    def test_proxy_requirement_retained_from_intent_after_downgrade(self):
        # Latest spec was downgraded by an explicit-Direct resume, but the
        # retained intent still records the original proxy requirement.
        game_dir = Path(self.tmp) / "StickyProxyGame"
        depots = [
            {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
        ]
        spec_path = _write_job_spec(game_dir, app_id=480, status="running", depots=depots,
                                    key_for_fp="ab" * 32)
        spec = json.loads(spec_path.read_text())
        self.assertFalse(spec["request"]["proxy_present"])  # downgraded spec
        intent = build_install_intent(
            {"appid": "480"}, ["481"], manifests={"481": "111"}, proxy_required=True
        )
        intent = dict(intent, worker_job_id="j-test")
        write_install_intent(game_dir, intent)
        _embed_spec_intent(game_dir, intent)
        self._write_scoped_journal(game_dir, [
            {"kind": "job_started", "job_id": "j-test"},
            {"kind": "depot_started", "depot_id": 481, "manifest_id": 111},
        ])
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(game_dir), key_lookup=lambda _a: {"481": "ab" * 32}
            )
        self.assertIsNotNone(job)
        self.assertTrue(job.proxy_present)
        game_data, _selected, _dest = build_resume_game_data(job)
        self.assertTrue(game_data["_omega_resume_proxy_required"])

    def test_depot_file_atomic_failure_preserves_existing(self):
        from managers.finalize.post_install import PostInstallMixin

        base = Path(self.tmp) / "base_atomic"
        depot_file = self._seed_depot_file(base)
        before = depot_file.read_text(encoding="utf-8")
        game_data = {"appid": "480"}
        with patch("managers.finalize.post_install.get_base_path", return_value=base), \
             patch.object(os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                PostInstallMixin._save_main_depot_info(game_data, ["481"], {"481": "111"})
        self.assertEqual(depot_file.read_text(encoding="utf-8"), before)
        leftovers = [p.name for p in (base / "depots").iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])

    def test_db_merge_real_database_boundary_and_trusted_seed(self):
        from managers.db_manager import DatabaseManager
        from managers.finalize.post_install import PostInstallMixin

        orig_instance = DatabaseManager._instance
        tmp_db = Path(self.tmp) / "boundary.db"
        try:
            from managers.db_manager import _create_empty_db

            _create_empty_db(tmp_db)
            DatabaseManager._instance = None
            with patch("managers.db_manager._setup_database_path", return_value=tmp_db):
                db = DatabaseManager()
                db.upsert_app_info("480", {
                    "name": "Spacewar",
                    "depots": {
                        "481": {"size": "1000", "manifests": {"public": {"gid": "111"}}},
                        "482": {"size": "2000", "manifests": {"public": {"gid": "222"}}},
                        "483": {"size": "3000"},
                    },
                })
                intent = build_install_intent(
                    {"appid": "480"}, ["481", "482"],
                    manifests={"481": "111", "482": "222"},
                )
                merged, prune = PostInstallMixin._merge_resume_depots_for_db(
                    db, "480", {"482": {"key": "ab" * 32}}, intent, trusted_depots={},
                )
                db.upsert_app_info("480", {"depots": merged}, prune_depots=prune or None)
                info = db.get_app_info("480", bypass_expiration=True)
                depots = info["depots"]
                self.assertEqual(set(depots), {"481", "482"})  # 483 pruned
                self.assertEqual(depots["482"]["size"], "2000")  # preserved
                self.assertEqual(depots["482"]["key"], "ab" * 32)  # execution overlay
                self.assertEqual(depots["481"]["size"], "1000")

                # Absent DB row: trusted seed preserves completed sibling A.
                trusted = {"481": {"manifest_gid": "111", "size": "1000"}}
                merged2, prune2 = PostInstallMixin._merge_resume_depots_for_db(
                    db, "999", {"482": {"key": "cd" * 32}}, intent, trusted_depots=trusted,
                )
                # intent appid differs; use matching intent for 999 merge check
                intent999 = build_install_intent(
                    {"appid": "999"}, ["481", "482"],
                    manifests={"481": "111", "482": "222"},
                )
                merged2, prune2 = PostInstallMixin._merge_resume_depots_for_db(
                    db, "999", {"482": {"key": "cd" * 32}}, intent999, trusted_depots=trusted,
                )
                db.upsert_app_info("999", {"name": "Other", "depots": merged2},
                                   prune_depots=prune2 or None)
                info2 = db.get_app_info("999", bypass_expiration=True)
                self.assertEqual(info2["depots"]["481"]["manifest_gid"], "111")
                self.assertEqual(info2["depots"]["482"]["key"], "cd" * 32)
        finally:
            try:
                if DatabaseManager._instance and DatabaseManager._instance.conn:
                    DatabaseManager._instance.conn.close()
            except Exception:
                pass
            DatabaseManager._instance = orig_instance

    def test_metadata_write_failure_propagates_create_acf(self):
        from managers.finalize.post_install import PostInstallMixin

        class _Dummy(PostInstallMixin):
            pass

        dummy = _Dummy.__new__(_Dummy)
        dummy.game_data = {"appid": "480", "installdir": "Game", "selected_depots_list": []}
        dummy.current_dest_path = self.tmp
        dummy.current_job = None
        dummy.current_job_metadata = {}
        dummy.main_window = MagicMock()
        dummy.download_task = None
        with patch("utils.assella_metadata.write_accela_metadata", return_value=None):
            result = PostInstallMixin._create_acf_file(dummy, 0)
        self.assertIs(result, False)

    def test_legacy_finalize_merges_trusted_state(self):
        from managers.finalize.post_install import PostInstallMixin

        lib = Path(self.tmp) / "LegacyLib"
        game_dir = lib / "steamapps" / "common" / "Game"
        (game_dir / ".DepotDownloader").mkdir(parents=True)
        (lib / "steamapps").mkdir(parents=True, exist_ok=True)
        (lib / "steamapps" / "appmanifest_480.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"480"\n\t"buildid"\t\t"777"\n'
            '\t"InstalledDepots"\n\t{\n\t\t"481"\n\t\t{\n\t\t\t"manifest"\t\t"111"\n'
            '\t\t\t"size"\t\t"1000"\n\t\t}\n\t}\n}\n',
            encoding="utf-8",
        )
        (game_dir / ".DepotDownloader" / "metadata.json").write_text(
            json.dumps({"appid": "480", "buildid": "777",
                        "selected_depots_list": ["481", "483"]}),
            encoding="utf-8",
        )
        base = Path(self.tmp) / "base_legacy_trusted"
        self._seed_depot_file(base)
        intentless = {
            "appid": "480",
            "installdir": "Game",
            "buildid": "",
            "from_omega_resume": True,
            "selected_depots_list": ["482"],
            "manifests": {"482": "222"},
            "depots": {"482": {"key": "ab" * 32}},
            "_omega_marker_desired_depots": ["482"],
            "_omega_marker_manifests": {},
        }

        class _Dummy(PostInstallMixin):
            pass

        dummy = _Dummy.__new__(_Dummy)
        dummy.game_data = dict(intentless)
        dummy.current_dest_path = str(lib)
        dummy.current_job_metadata = {}
        seen = {}

        def fake_create(_size):
            seen["selected"] = list(dummy.game_data["selected_depots_list"])
            seen["manifests"] = dict(dummy.game_data["manifests"])
            seen["buildid"] = dummy.game_data.get("buildid")
            seen["sizes"] = {
                d: (i or {}).get("size") for d, i in (dummy.game_data.get("depots") or {}).items()
            }
            return True

        dummy._move_manifests_to_depotcache = lambda: None
        dummy._seed_ddm_delta_cache = lambda: None
        dummy._create_acf_file = fake_create
        dummy._save_main_depot_info = PostInstallMixin._save_main_depot_info
        with patch("managers.finalize.post_install.get_base_path", return_value=base), \
             patch("managers.finalize.post_install.get_game_directory", return_value=str(game_dir)):
            PostInstallMixin._finalize_acf_and_manifests(dummy, 0)
        self.assertIn("481", seen["selected"])
        self.assertIn("482", seen["selected"])
        self.assertIn("483", seen["selected"])
        self.assertEqual(seen["manifests"].get("481"), "111")
        self.assertEqual(seen["manifests"].get("482"), "222")
        self.assertEqual(seen["buildid"], "777")
        self.assertEqual(seen["sizes"].get("481"), "1000")

    def test_saved_dlc_and_pin_choices_win_over_current_settings(self):
        from managers.finalize.post_install import PostInstallMixin

        class _Dummy(PostInstallMixin):
            pass

        # DLC-only saved True while current setting says False: fallback ACF skipped.
        dummy = _Dummy.__new__(_Dummy)
        dummy.game_data = {
            "appid": "480", "installdir": "Game", "selected_depots_list": ["481"],
            "is_dlc_only": True,
        }
        dummy.current_dest_path = self.tmp
        dummy.current_job = None
        dummy.current_job_metadata = {}
        dummy.main_window = MagicMock()
        dummy.download_task = None
        with patch("utils.assella_metadata.write_accela_metadata", return_value="meta"), \
             patch("utils.slssteam_integration._experimental_mode_enabled", return_value=False), \
             patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False), \
             patch("managers.finalize.post_install.write_acf_file") as write_mock:
            self.assertTrue(PostInstallMixin._create_acf_file(dummy, 0))
            write_mock.assert_not_called()

        # Explicit unpin saved while configured pin setting is True:
        # ACF-independent mode delegates to SLS (not pinned fallback).
        dummy2 = _Dummy.__new__(_Dummy)
        dummy2.game_data = {
            "appid": "480", "installdir": "Game", "selected_depots_list": ["481"],
            "job_type": "download",
            "_omega_install_intent": {"pin_build": False, "is_dlc_only": False},
        }
        dummy2.current_dest_path = self.tmp
        dummy2.current_job = None
        dummy2.current_job_metadata = {}
        dummy2.main_window = MagicMock()
        dummy2.download_task = None
        _settings = MagicMock()
        _settings.value.side_effect = (
            lambda key, default=None, type=None: True if key.startswith("pin_build/") else default
        )
        with patch("utils.assella_metadata.write_accela_metadata", return_value="meta"), \
             patch("utils.slssteam_integration._experimental_mode_enabled", return_value=True), \
             patch("utils.slssteam_integration._is_slssteam_available", return_value=True), \
             patch("utils.slssteam_integration.is_sls_filewatcher_dead", return_value=False), \
             patch("utils.slssteam_integration.install_via_sls", return_value=True) as sls_mock, \
             patch("utils.settings.get_settings", return_value=_settings), \
             patch("managers.finalize.post_install.write_acf_file") as write_mock2:
            self.assertTrue(PostInstallMixin._create_acf_file(dummy2, 0))
            sls_mock.assert_called_once()
            write_mock2.assert_not_called()

    def test_finalize_job_logic_late_failure_retains_marker(self):
        from managers.finalize.post_install import PostInstallMixin

        game_dir = Path(self.tmp) / "LateFailGame"
        game_dir.mkdir(parents=True)
        intent = sanitize_intent_for_test()
        write_install_intent(game_dir, intent)

        class _DummyTask(PostInstallMixin):
            def __init__(self, game_data):
                self.main_window = MagicMock()
                self.main_window.job_queue.jobs_completed_count = 0
                self.main_window._details_dialog = None
                self.game_data = game_data
                self.download_task = None
                self.is_processing = True
                self.is_cancelling = False
                self._current_active_step = None
                self._job_steps_completed = set()
                self.slssteam_mode_was_active = False
                self.library_mode_was_active = False
                self.current_dest_path = str(game_dir)
                self.current_job = None
                self.current_job_metadata = {}
                self._finalize_error = None
                self._slscheevo_completed = True
                self._waiting_for_achievements = False
                self.finished = False
                _settings = MagicMock()
                _settings.value.side_effect = (
                    lambda key, default=None, type=None: default if default is not None else False
                )
                self.settings = _settings

            def job_finished(self):
                self.finished = True

        def make_dummy():
            # Production-shaped binding: saved spec binds intent+worker j1.
            _embedded = dict(intent, worker_job_id="j1")
            _spec = {
                "schema_version": 1, "status": "completed", "saved_unix": 1700000000,
                "job_id": "j1",
                "request": {
                    "app_id": 480,
                    "depots": [
                        {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
                        {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
                    ],
                    "output_dir": str(game_dir), "verify": False, "filelist": None,
                    "proxy_present": False, "proxy_required": False,
                },
                "key_fingerprints": {},
                "install_intent": _embedded,
            }
            (game_dir / ".omega").mkdir(parents=True, exist_ok=True)
            (game_dir / ".omega" / "job.json").write_text(json.dumps(_spec), encoding="utf-8")
            # Journal completions for both depots (ack verifies them).
            _frames = b"".join([
                _pack_journal_frame({"kind": "job_started", "job_id": "j1"}),
                _pack_journal_frame({"kind": "depot_completed", "job_id": "j1", "depot_id": 481, "manifest_id": 111}),
                _pack_journal_frame({"kind": "depot_completed", "job_id": "j1", "depot_id": 482, "manifest_id": 222}),
                _pack_journal_frame({"kind": "job_finished", "job_id": "j1"}),
            ])
            (game_dir / ".omega" / "journal.log").write_bytes(_frames)
            write_pending_finalization(game_dir, {"appid": "480"}, intent, worker_job_id="j1")
            gd = {
                "appid": "480", "game_name": "Spacewar", "installdir": "Game",
                "buildid": "888", "branch": "public",
                "from_omega_resume": True,
                "_omega_install_intent": intent,
                "_omega_output_dir": str(game_dir),
                "_omega_resume_job_id": "j1",
                "_omega_worker_job_id": "j1",
                "selected_depots_list": ["481", "482"],
                "manifests": {"481": "111", "482": "222"},
                "depots": {"482": {"key": "ab" * 32}},
            }
            dummy = _DummyTask(gd)
            dummy._apply_install_update_status = lambda appid, stale: "up_to_date"
            return dummy

        _settings_rescan = MagicMock()
        _settings_rescan.value.side_effect = (
            lambda key, default=None, type=None: False
            if key == "rescan_library_after_download"
            else (default if default is not None else "")
        )
        _settings_rescan.setValue = MagicMock()

        # Late DB failure after ACF/tracking succeeded: marker retained.
        dummy = make_dummy()
        failing_db = MagicMock()
        failing_db.upsert_app_info.side_effect = RuntimeError("db write failed")
        failing_db.get_app_info.return_value = {"depots": {}}
        with patch("managers.db_manager.DatabaseManager", return_value=failing_db), \
             patch("utils.settings.get_settings", return_value=_settings_rescan), \
             patch.object(PostInstallMixin, "_apply_install_buildid_and_pin", lambda *a, **k: None):
            PostInstallMixin._finalize_job_logic(dummy)
        self.assertTrue(dummy.finished)
        self.assertIsNotNone(load_pending_finalization(game_dir))
        self.assertIsNotNone(load_install_intent(game_dir))

        # Full success: marker+intent consumed at the boundary.
        dummy = make_dummy()
        ok_db = MagicMock()
        ok_db.get_app_info.return_value = {"depots": {}}
        with patch("managers.db_manager.DatabaseManager", return_value=ok_db), \
             patch("utils.settings.get_settings", return_value=_settings_rescan), \
             patch.object(PostInstallMixin, "_apply_install_buildid_and_pin", lambda *a, **k: None):
            PostInstallMixin._finalize_job_logic(dummy)
        self.assertTrue(dummy.finished)
        self.assertIsNone(load_pending_finalization(game_dir))
        self.assertIsNone(load_install_intent(game_dir))

    def test_scanning_marker_probe_detects_omega_dir(self):
        from managers.game_manager_mixins.scanning import GameManagerScanningMixin

        gdir = Path(self.tmp) / "OmegaGame"
        (gdir / ".omega").mkdir(parents=True)
        found = GameManagerScanningMixin._get_accela_marker_path(str(gdir))
        self.assertEqual(found, str(gdir / ".omega"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
