#!/usr/bin/env python3
"""Hermetic regression tests for Stage 1 selective filelist regex & escape safety."""

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_TEST_ROOT = tempfile.mkdtemp(prefix="omega-filelist-env-")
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


def _make_manifest_bytes(depot_id: int, manifest_id: int, marker: str = "Data/Example.TXT") -> bytes:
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


class TestFilelistCompatibility(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="omega-fl-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_regex_escapes_preserved_and_literals_normalized_in_prep(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        dest_lib = Path(self.tmp) / "lib"
        base_dir = Path(self.tmp) / "base"
        (base_dir / "manifests").mkdir(parents=True)
        (dest_lib / "depotcache").mkdir(parents=True)
        (base_dir / "manifests" / "481_999.manifest").write_bytes(_make_manifest_bytes(481, 999))

        task = DownloadDepotsTask()
        fake_settings = MagicMock()
        fake_settings.value.side_effect = lambda k, default=None, **kw: default
        gd = {
            "appid": "480",
            "game_name": "Spacewar",
            "installdir": "Spacewar",
            "manifests": {"481": "999"},
            "depots": {"481": {"key": "ab" * 32, "size": "100"}},
            "selected_files_list": [
                r"regex:^data/.*\.txt$",
                r"regex:^logs\\item_\d+\.log$",
                r"bin\win64\Game.exe",
            ],
        }
        with patch("core.tasks.download_depots_task.get_base_path", return_value=base_dir), \
             patch("core.tasks.download_depots_task.get_settings", return_value=fake_settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp):
            prepared = task._prepare_downloads(gd, ["481"], str(dest_lib), for_omega=True)

        fl_path = prepared.depots[0].filelist_path
        self.assertTrue(fl_path and Path(fl_path).is_file())
        lines = Path(fl_path).read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines,
            [
                r"regex:^data/.*\.txt$",
                r"regex:^logs\\item_\d+\.log$",
                "bin/win64/Game.exe",
            ],
        )

    def test_regex_escapes_survive_intent_and_resume_restoration(self):
        from core.omega_resume import build_install_intent, build_resume_game_data, scan_incomplete_omega_jobs

        game_dir = Path(self.tmp) / "SteamLib" / "steamapps" / "common" / "Game"
        omega_dir = game_dir / ".omega"
        omega_dir.mkdir(parents=True)
        mf = Path(self.tmp) / "481_999.manifest"
        mf.write_bytes(_make_manifest_bytes(481, 999))

        fl = omega_dir / "filelist.txt"
        fl.write_text(
            "# comment\n"
            r"regex:^data/.*\.txt$" + "\n"
            r"bin\Game.exe" + "\n",
            encoding="utf-8",
        )
        intent = build_install_intent(
            {"appid": "480", "game_name": "Game", "selected_files_list": [r"regex:^data/.*\.txt$", r"bin\Game.exe"]},
            ["481"],
            manifests={"481": "999"},
            output_dir=str(game_dir),
        )
        self.assertEqual(intent["selected_files"], [r"regex:^data/.*\.txt$", "bin/Game.exe"])

        spec = {
            "schema_version": 1,
            "job_id": "j-fl",
            "status": "running",
            "install_intent": intent,
            "request": {
                "app_id": 480,
                "output_dir": str(game_dir),
                "filelist": str(fl),
                "depots": [{"depot_id": 481, "manifest_id": 999, "manifest_path": str(mf)}],
            },
        }
        (omega_dir / "job.json").write_text(json.dumps(spec), encoding="utf-8")

        jobs = scan_incomplete_omega_jobs(steam_libraries=[str(Path(self.tmp) / "SteamLib")])
        self.assertEqual(len(jobs), 1)
        gd, _, _ = build_resume_game_data(jobs[0])
        self.assertEqual(gd["selected_files_list"], [r"regex:^data/.*\.txt$", "bin/Game.exe"])
        self.assertNotIn("_resume_filelist_missing", gd)

    def test_broken_or_missing_selective_filelist_fails_closed(self):
        from core.tasks.download_depots_task import DownloadDepotsTask
        from core.tasks.omega_download_task import OmegaDownloadTask

        dest_lib = Path(self.tmp) / "fail_lib"
        base_dir = Path(self.tmp) / "fail_base"
        (base_dir / "manifests").mkdir(parents=True)
        (dest_lib / "depotcache").mkdir(parents=True)
        (base_dir / "manifests" / "481_999.manifest").write_bytes(_make_manifest_bytes(481, 999))

        task = DownloadDepotsTask()
        fake_settings = MagicMock()
        fake_settings.value.side_effect = lambda k, default=None, **kw: default
        base_gd = {
            "appid": "480",
            "game_name": "Game",
            "installdir": "Game",
            "manifests": {"481": "999"},
            "depots": {"481": {"key": "ab" * 32, "size": "100"}},
        }

        for broken in (["regex:"], ["   ", "# comment only"]):
            gd = dict(base_gd, selected_files_list=broken)
            with patch("core.tasks.download_depots_task.get_base_path", return_value=base_dir), \
                 patch("core.tasks.download_depots_task.get_settings", return_value=fake_settings), \
                 patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
                 patch("tempfile.gettempdir", return_value=self.tmp):
                with self.assertRaises(RuntimeError):
                    task._prepare_downloads(gd, ["481"], str(dest_lib), for_omega=True)

        # Missing persisted filelist on resume fails closed in both tasks
        gd_missing = dict(base_gd, _resume_filelist_missing=True)
        with self.assertRaises(RuntimeError):
            task._prepare_downloads(gd_missing, ["481"], str(dest_lib), for_omega=True)

        otask = OmegaDownloadTask()
        errs = []
        otask.error.connect(errs.append)
        otask.run(dict(gd_missing), ["481"], str(dest_lib))
        self.assertTrue(errs)
        self.assertIn("refusing to download unfiltered", str(errs[0][1]))

    def test_intentional_empty_selection_preserves_filelist_flag(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        dest_lib = Path(self.tmp) / "empty_lib"
        base_dir = Path(self.tmp) / "empty_base"
        (base_dir / "manifests").mkdir(parents=True)
        (dest_lib / "depotcache").mkdir(parents=True)
        (base_dir / "manifests" / "481_999.manifest").write_bytes(_make_manifest_bytes(481, 999))

        task = DownloadDepotsTask()
        fake_settings = MagicMock()
        fake_settings.value.side_effect = lambda k, default=None, **kw: default
        gd = {
            "appid": "480",
            "game_name": "Game",
            "installdir": "Game",
            "manifests": {"481": "999"},
            "depots": {"481": {"key": "ab" * 32, "size": "100"}},
            "selected_files_list": [],
        }
        with patch("core.tasks.download_depots_task.get_base_path", return_value=base_dir), \
             patch("core.tasks.download_depots_task.get_settings", return_value=fake_settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp):
            prepared = task._prepare_downloads(gd, ["481"], str(dest_lib), for_omega=True)
        fl_path = prepared.depots[0].filelist_path
        self.assertTrue(fl_path and Path(fl_path).is_file())
        self.assertEqual(Path(fl_path).read_text(encoding="utf-8"), "")

    def test_bundled_worker_rejects_broadened_regex_and_accepts_exact_match(self):
        import subprocess
        from steam.core.manifest import DepotManifest
        from core.omega_resume import build_install_intent
        from core.download_engine import resolve_active_omega_binary

        binary = resolve_active_omega_binary()
        if not binary or not os.path.isfile(binary):
            self.fail(f"bundled omega_factor binary missing: {binary!r}")

        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        for fname in ("wanted.txt", "extra.bin"):
            m = dm.payload.mappings.add()
            m.filename = fname
            m.size = 0
            m.flags = 0

        work = Path(self.tmp) / "worker_regex_e2e"
        work.mkdir()
        mf_path = work / "481_999.manifest"
        mf_path.write_bytes(dm.serialize(compress=False))
        keys_path = work / "keys.txt"
        keys_path.write_text("481;" + ("42" * 32) + "\n", encoding="utf-8")
        out_dir = work / "game"
        out_dir.mkdir()

        intent = build_install_intent(
            {
                "appid": "480",
                "game_name": "Sample",
                "installdir": str(out_dir),
                "manifests": {"481": "999"},
                "buildid": "1",
                "branch": "public",
                "selected_files_list": [r"regex:^wanted\.txt$"],
            },
            ["481"],
            output_dir=out_dir,
        )
        intent_path = work / "staged_intent.json"
        intent_path.write_text(json.dumps(intent), encoding="utf-8")

        broad_fl = work / "broad.txt"
        broad_fl.write_text("regex:.*\n", encoding="utf-8")
        bad = subprocess.run(
            [
                binary,
                "-app", "480",
                "-depot", "481",
                "-manifest", "999",
                "-manifestfile", str(mf_path),
                "-depotkeys", str(keys_path),
                "-dir", str(out_dir),
                "-cdn-server", "http://127.0.0.1:1",
                "-intent", str(intent_path),
                "-filelist", str(broad_fl),
                "--machine", "--ignore-stdin-eof",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)
        self.assertIn("does not match", bad.stdout + bad.stderr)
        self.assertFalse((out_dir / "wanted.txt").exists())
        self.assertFalse((out_dir / "extra.bin").exists())

        exact_fl = work / "exact.txt"
        exact_fl.write_text("regex:^wanted\\.txt$\n", encoding="utf-8")
        good = subprocess.run(
            [
                binary,
                "-app", "480",
                "-depot", "481",
                "-manifest", "999",
                "-manifestfile", str(mf_path),
                "-depotkeys", str(keys_path),
                "-dir", str(out_dir),
                "-cdn-server", "http://127.0.0.1:1",
                "-intent", str(intent_path),
                "-filelist", str(exact_fl),
                "--machine", "--ignore-stdin-eof",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertTrue((out_dir / "wanted.txt").is_file())
        self.assertFalse((out_dir / "extra.bin").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
