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
        "job_id": "j-test",
        "request": {
            "app_id": app_id,
            "depots": depots,
            "output_dir": str(out_dir),
            "max_concurrency": 8,
            "auto_concurrency": None,
            "verify": verify,
            "non_atomic": False,
            "filelist": None,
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
            _pack_journal_frame({"kind": "depot_started", "depot_id": 481, "manifest_id": 999})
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
