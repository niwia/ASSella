#!/usr/bin/env python3
"""Hermetic tests for omega_factor startup resume, eventemitter compat, and multi-arch tarball packaging."""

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

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core.omega_resume import (  # noqa: E402
    build_resume_game_data,
    dismiss_incomplete_omega_job,
    find_incomplete_journal_depots,
    inspect_omega_job,
    key_fingerprint,
    scan_incomplete_omega_jobs,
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
        manifest.write_bytes(b"manifest-payload-bytes")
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

        resume_dir = Path(self.tmp) / "resume_src"
        resume_dir.mkdir()
        saved_mf = resume_dir / "481_999.manifest"
        saved_mf.write_bytes(b"valid-manifest-bytes")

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
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"), \
             patch("utils.manifest_resolver.is_valid_manifest", return_value=True):
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(out_dir))
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertTrue(Path(mf_flag).is_file())
        self.assertEqual(Path(mf_flag).read_bytes(), b"valid-manifest-bytes")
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
            MainWindow._on_incomplete_omega_jobs_found(mw, [job])
        self.assertFalse(spec_path.exists())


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
        self.assertFalse(spec_path.exists())

    def test_prepare_downloads_recovers_from_local_ddm_and_manifests_without_network(self):
        from PyQt6.QtCore import QSettings
        from core.tasks.download_depots_task import DownloadDepotsTask

        dest_lib = Path(self.tmp) / "SteamLib"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        local_mf = ddm_dir / "481_999.manifest"
        local_mf.write_bytes(b"cached-ddm-manifest-bytes")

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
             patch("tempfile.gettempdir", return_value=str(temp_root)), \
             patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
             patch("utils.game_modes.resolve_install_layout", return_value=(False, str(game_dir))), \
             patch("utils.manifest_resolver.sanitize_manifest_file"), \
             patch("utils.manifest_resolver.is_valid_manifest", return_value=True), \
             patch("core.morrenus_api.generate_single_manifest") as gen_mock:
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(dest_lib))
        gen_mock.assert_not_called()
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertEqual(Path(mf_flag).read_bytes(), b"cached-ddm-manifest-bytes")

    def test_prepare_downloads_sanitizes_before_validating_local_manifest(self):
        from PyQt6.QtCore import QSettings
        from core.tasks.download_depots_task import DownloadDepotsTask

        dest_lib = Path(self.tmp) / "SteamLibSan"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        local_mf = ddm_dir / "481_999.manifest"
        local_mf.write_bytes(b"wrapped-manifest-bytes")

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

        def fake_sanitize(path):
            call_order.append("sanitize")
            Path(path).write_bytes(b"clean-manifest-bytes")

        def fake_validate(path):
            call_order.append("validate")
            return Path(path).read_bytes() == b"clean-manifest-bytes"

        with patch("core.tasks.download_depots_task.get_settings", return_value=s), \
             patch("tempfile.gettempdir", return_value=str(temp_root)), \
             patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
             patch("utils.game_modes.resolve_install_layout", return_value=(False, str(game_dir))), \
             patch("utils.manifest_resolver.sanitize_manifest_file", side_effect=fake_sanitize), \
             patch("utils.manifest_resolver.is_valid_manifest", side_effect=fake_validate), \
             patch("core.morrenus_api.generate_single_manifest") as gen_mock:
            cmds, skipped, _ = ddm._prepare_downloads(game_data, ["481"], str(dest_lib))
        self.assertEqual(call_order[:2], ["sanitize", "validate"])
        gen_mock.assert_not_called()
        self.assertEqual(skipped, [])
        mf_flag = cmds[0][cmds[0].index("-manifestfile") + 1]
        self.assertEqual(Path(mf_flag).read_bytes(), b"clean-manifest-bytes")

    def test_cli_move_manifests_falls_back_to_game_ddm_dir(self):
        import logging
        from managers.cli_manager import CLITaskManager

        dest_lib = Path(self.tmp) / "SteamLib"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        ddm_dir = game_dir / ".DepotDownloader"
        ddm_dir.mkdir(parents=True)
        (ddm_dir / "481_999.manifest").write_bytes(b"manifest-from-omega")

        tm = CLITaskManager(MagicMock(), logging.getLogger("test"))
        tm.game_data = {"appid": "480", "installdir": "Spacewar", "manifests": {"481": "999"}}
        tm.current_dest_path = str(dest_lib)
        temp_empty = Path(self.tmp) / "no_temp"
        with patch("tempfile.gettempdir", return_value=str(temp_empty)):
            tm._move_manifests_to_depotcache()
        copied = dest_lib / "depotcache" / "481_999.manifest"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), b"manifest-from-omega")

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

    def test_scanning_marker_probe_detects_omega_dir(self):
        from managers.game_manager_mixins.scanning import GameManagerScanningMixin

        gdir = Path(self.tmp) / "OmegaGame"
        (gdir / ".omega").mkdir(parents=True)
        found = GameManagerScanningMixin._get_accela_marker_path(str(gdir))
        self.assertEqual(found, str(gdir / ".omega"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
