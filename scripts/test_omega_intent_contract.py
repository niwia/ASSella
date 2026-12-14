#!/usr/bin/env python3
"""Producer/consumer contract tests for the omega intent/resume seam.

These guard the exact failure class that broke the GUI launch: Python
callers importing producer symbols that omega_resume did not define,
passing kwargs it did not accept, emitting argv spellings the Rust worker
does not parse, or staging an intent whose JSON field set does not match
the Rust ``InstallIntent`` struct (``deny_unknown_fields``). Hermetic:
temp dirs only, no GUI beyond an offscreen QApplication, no network, no
live Steam, and the bundled worker is only probed with ``--help``.
"""

import atexit
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_INTENT_TEST_ROOT = tempfile.mkdtemp(prefix="omega-intent-env-")
atexit.register(lambda: shutil.rmtree(_INTENT_TEST_ROOT, ignore_errors=True))
_INTENT_HOME = Path(_INTENT_TEST_ROOT) / "home"
(_INTENT_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_INTENT_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_INTENT_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_INTENT_HOME)
os.environ["XDG_DATA_HOME"] = str(_INTENT_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_INTENT_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_INTENT_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Must mirror omega_factor::jobspec::InstallIntent field-for-field.
RUST_INTENT_FIELDS = {
    "intent_id",
    "worker_job_id",
    "schema_version",
    "appid",
    "game_name",
    "installdir",
    "desired_depot_ids",
    "manifests",
    "buildid",
    "branch",
    "pin_build",
    "is_rollback",
    "is_bundle_stale",
    "is_dlc_only",
    "selected_dlcs",
    "selected_files",
    "proxy_required",
    "is_standalone",
}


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


class TestIntentProducerContract(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="omega-intent-contract-")
        self.out_dir = Path(self.tmp) / "game"
        self.out_dir.mkdir(parents=True)

    def _intent(self):
        from core.omega_resume import build_install_intent

        return build_install_intent(
            {"appid": "480", "game_name": "Fake", "buildid": "555"},
            ["481", "482"],
            manifests={"481": "999", "482": "888"},
            proxy_required=True,
            output_dir=str(self.out_dir),
        )

    def test_producer_symbols_and_staged_schema_match_rust(self):
        from core.omega_resume import (
            build_install_intent,
            clear_finalization_state,
            intent_fingerprint,
            intent_matches_spec,
            load_job_spec_file,
            pending_matches_spec,
            sanitize_install_intent,
            stage_install_intent,
        )

        intent = self._intent()
        self.assertEqual(set(intent), RUST_INTENT_FIELDS)
        self.assertTrue(intent["intent_id"])
        self.assertIsNone(intent["worker_job_id"])
        self.assertEqual(intent["installdir"], os.path.normpath(str(self.out_dir)))

        staged, staged_path = stage_install_intent(intent, self.out_dir)
        try:
            self.assertEqual(set(staged), RUST_INTENT_FIELDS)
            self.assertEqual(staged["intent_id"], intent["intent_id"])
            self.assertFalse(
                str(staged_path).startswith(os.path.abspath(str(self.out_dir)) + os.sep),
                "staged intent must live outside the install",
            )
            self.assertEqual(oct(Path(staged_path).stat().st_mode & 0o777), "0o600")
            on_disk = json.loads(Path(staged_path).read_text(encoding="utf-8"))
            self.assertEqual(set(on_disk), RUST_INTENT_FIELDS)
            self.assertNotIn("key", json.dumps(on_disk).lower().replace("depotkeys", ""))
        finally:
            Path(staged_path).unlink(missing_ok=True)

        # Fingerprint ignores the worker binding Rust rewrites on bind.
        rebound = dict(intent, worker_job_id="job-bound-by-rust")
        self.assertEqual(intent_fingerprint(intent), intent_fingerprint(rebound))
        self.assertNotEqual(intent_fingerprint(intent), "")

        spec_depots = [
            {"depot_id": 481, "manifest_id": 999},
            {"depot_id": 482, "manifest_id": 888},
        ]
        self.assertTrue(intent_matches_spec(intent, spec_depots, "480"))
        self.assertFalse(intent_matches_spec(intent, [{"depot_id": 483, "manifest_id": 1}], "480"))
        self.assertFalse(intent_matches_spec(intent, spec_depots, "999"))

        # load_job_spec_file: valid spec round-trips, bad schema -> None.
        self.assertIsNone(load_job_spec_file(self.out_dir))
        omega_dir = self.out_dir / ".omega"
        omega_dir.mkdir(parents=True, exist_ok=True)
        (omega_dir / "job.json").write_text(
            json.dumps({"schema_version": 1, "job_id": "j1", "status": "running"}),
            encoding="utf-8",
        )
        loaded = load_job_spec_file(self.out_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["job_id"], "j1")
        (omega_dir / "job.json").write_text(
            json.dumps({"schema_version": 99, "job_id": "j1"}), encoding="utf-8"
        )
        self.assertIsNone(load_job_spec_file(self.out_dir))

        # Pending marker binds to the spec attempt only.
        from core.omega_resume import write_pending_finalization

        write_pending_finalization(
            self.out_dir, {"appid": "480"}, intent, worker_job_id="j1"
        )
        from core.omega_resume import load_pending_finalization

        marker = load_pending_finalization(self.out_dir)
        self.assertTrue(
            pending_matches_spec(
                marker,
                app_id="480",
                output_dir=str(self.out_dir),
                spec_job_id="j1",
                spec_depots=spec_depots,
            )
        )
        self.assertFalse(
            pending_matches_spec(
                marker,
                app_id="480",
                output_dir=str(self.out_dir),
                spec_job_id="other-job",
                spec_depots=spec_depots,
            )
        )
        # Another attempt cannot consume this marker.
        self.assertFalse(
            clear_finalization_state(
                self.out_dir,
                expected_intent_fingerprint=intent_fingerprint(intent),
                expected_worker_job_id="other-job",
            )
        )
        self.assertIsNotNone(load_pending_finalization(self.out_dir))
        self.assertTrue(
            clear_finalization_state(
                self.out_dir,
                expected_intent_fingerprint=intent_fingerprint(intent),
                expected_worker_job_id="j1",
            )
        )

    def test_argv_spellings_match_worker_cli(self):
        from core.tasks.omega_download_task import OmegaDownloadTask
        from core.tasks.prepared_download import PreparedDepot, PreparedDownload

        task = OmegaDownloadTask()
        task.download_dir = str(self.out_dir)
        argv = task._build_argv(
            "/bin/omega",
            {"appid": "480"},
            PreparedDownload(
                depots=(
                    PreparedDepot(
                        depot_id="481",
                        manifest_id="999",
                        manifest_file_path="481_999.manifest",
                        depot_keys_path="k.txt",
                        download_dir=str(self.out_dir),
                    ),
                ),
                app_id="480",
                download_dir=str(self.out_dir),
            ),
            None,
            settings=None,
            intent_path="/tmp/staged-intent.json",
        )
        self.assertIn("-intent", argv)
        self.assertEqual(argv[argv.index("-intent") + 1], "/tmp/staged-intent.json")
        self.assertNotIn("--install-intent", argv)

        resume = task._build_resume_argv(
            "/bin/omega",
            "keys.txt",
            None,
            allow_direct_resume=True,
            expected_job_id="j-prev",
            expected_intent_id="intent-1",
            recover_incomplete=True,
        )
        self.assertEqual(resume[1], "resume")
        self.assertIn("-expected-job", resume)
        self.assertEqual(resume[resume.index("-expected-job") + 1], "j-prev")
        self.assertIn("-expected-intent", resume)
        self.assertEqual(resume[resume.index("-expected-intent") + 1], "intent-1")
        self.assertIn("-remaining-only", resume)
        self.assertIn("--allow-direct-resume", resume)
        self.assertNotIn("--expected-job-id", resume)
        self.assertNotIn("--recover-incomplete", resume)
        self.assertTrue(all("=" not in a for a in resume[1:]))

    def test_old_worker_rejected_before_launch(self):
        from core.tasks.download_depots_task import DownloadDepotsTask
        import core.tasks.omega_download_task as omega_mod
        from core.tasks.omega_download_task import OmegaDownloadTask

        fake_dir = Path(self.tmp) / "fake-old"
        fake_dir.mkdir()
        old_bin = Path(self.tmp) / "omega_factor_old"
        old_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if '--help' in sys.argv or '-h' in sys.argv:\n"
            "    print('omega_factor -app <id> -depot <id> --machine')\n"
            "    sys.exit(0)\n"
            "with open(os.path.join(os.environ['FAKE_OMEGA_DIR'], 'argv.json'), 'w') as f:\n"
            "    json.dump(sys.argv, f)\n"
            "print(json.dumps({'type':'job_started','job_id':'j1','depots':1}))\n"
            "print(json.dumps({'type':'job_finished','job_id':'j1','success':True,'wire_bytes':0,'chunks_fetched':0,'retries':0}))\n",
            encoding="utf-8",
        )
        old_bin.chmod(old_bin.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_OMEGA_DIR"] = str(fake_dir)

        manifest_file = Path(self.tmp) / "481_999.manifest"
        manifest_file.write_bytes(b"fake")

        def fake_prepare(_self, game_data, selected, dest_path, proxy_url=None, require_dotnet=True, **_kw):
            from core.tasks.prepared_download import PreparedDepot, PreparedDownload

            _self.download_dir = str(self.out_dir)
            _self.temp_file_list = None
            _self.temp_file_lists = []
            return PreparedDownload(
                depots=(
                    PreparedDepot(
                        depot_id="481",
                        manifest_id="999",
                        manifest_file_path=str(manifest_file),
                        download_dir=str(self.out_dir),
                        size=1000,
                    ),
                ),
                app_id="480",
                download_dir=str(self.out_dir),
            )

        task = OmegaDownloadTask()
        completed = []
        errors = []
        task.completed.connect(lambda: completed.append(1))
        task.error.connect(lambda e: errors.append(e))
        with patch.object(DownloadDepotsTask, "_prepare_downloads", fake_prepare), \
             patch.object(DownloadDepotsTask, "_setup_stealth_proxy", return_value=None), \
             patch.object(DownloadDepotsTask, "_cleanup_stealth_proxy", return_value=None), \
             patch.object(DownloadDepotsTask, "_cleanup_temp_files", return_value=None), \
             patch.object(omega_mod, "find_omega_binary", return_value=str(old_bin)):
            task.run({"appid": "480", "game_name": "Fake"}, ["481"], self.tmp)
        self.assertEqual(completed, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("predates the install-intent/resume protocol", errors[0][1])
        self.assertFalse((fake_dir / "argv.json").exists(), "old worker must never be launched")

    def test_bundled_worker_capabilities_if_present(self):
        import core.tasks.omega_download_task as omega_mod

        binary = omega_mod.find_omega_binary()
        if not binary or not Path(binary).exists():
            self.skipTest("no bundled omega_factor on this host")
        missing = omega_mod._worker_missing_capabilities(
            binary, ["-intent", "x", "-expected-job", "j", "-expected-intent", "i", "-remaining-only"]
        )
        self.assertEqual(missing, [], f"bundled worker {binary} lacks protocol flags: {missing}")


def _pack_frame(record):
    import struct as _struct
    import zlib as _zlib

    payload = json.dumps(record).encode()
    return _struct.pack("<II", len(payload), _zlib.crc32(payload) & 0xFFFFFFFF) + payload


def _write_spec_with_intent(game_dir: Path, intent, *, job_id="j1", status="completed"):
    omega_dir = game_dir / ".omega"
    omega_dir.mkdir(parents=True, exist_ok=True)
    spec = {
        "schema_version": 1,
        "status": status,
        "saved_unix": 1700000000,
        "job_id": job_id,
        "request": {
            "app_id": 480,
            "depots": [
                {"depot_id": 481, "manifest_id": 999, "manifest_path": "", "key_hex": ""},
                {"depot_id": 482, "manifest_id": 888, "manifest_path": "", "key_hex": ""},
            ],
            "output_dir": str(game_dir),
            "verify": False,
            "filelist": None,
            "proxy_present": False,
            "proxy_required": False,
        },
        "key_fingerprints": {},
        "install_intent": intent,
    }
    (omega_dir / "job.json").write_text(json.dumps(spec), encoding="utf-8")
    journal = omega_dir / "journal.log"
    frames = b"".join([
        _pack_frame({"kind": "job_started", "job_id": job_id}),
        _pack_frame({"kind": "depot_started", "job_id": job_id, "depot_id": 481, "manifest_id": 999}),
        _pack_frame({"kind": "depot_completed", "job_id": job_id, "depot_id": 481, "manifest_id": 999}),
        _pack_frame({"kind": "depot_started", "job_id": job_id, "depot_id": 482, "manifest_id": 888}),
        _pack_frame({"kind": "depot_completed", "job_id": job_id, "depot_id": 482, "manifest_id": 888}),
        _pack_frame({"kind": "job_finished", "job_id": job_id}),
    ])
    journal.write_bytes(frames)
    return spec


class TestRecoverySeamRegressions(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="omega-seam-test-")
        self.out_dir = Path(self.tmp) / "game"
        self.out_dir.mkdir(parents=True)

    def _intent(self, **kw):
        from core.omega_resume import build_install_intent

        return build_install_intent(
            {"appid": "480", "game_name": "Fake"},
            ["481", "482"],
            manifests={"481": "999", "482": "888"},
            output_dir=str(self.out_dir),
            **kw,
        )

    def test_ack_suppresses_and_journal_proves_without_marker(self):
        from core.omega_resume import (
            inspect_omega_job,
            write_finalization_ack,
        )
        from core.tasks.omega_download_task import OmegaDownloadTask

        intent = self._intent()
        _write_spec_with_intent(self.out_dir, intent)
        lookup = lambda _a: {"481": "ab" * 32, "482": "cd" * 32}  # noqa: E731
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(str(self.out_dir), key_lookup=lookup)
        # No marker file at all: journal+embedded intent still proves
        # finalization-only (crash between worker success and marker).
        self.assertIsNotNone(job)
        self.assertTrue(job.finalization_only)

        task = OmegaDownloadTask()
        gd = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_finalization_only": True,
            "_omega_resume_output_dir": str(self.out_dir),
            "_omega_resume_job_id": "j1",
            "_omega_intent_id": intent["intent_id"],
            "_omega_install_intent": intent,
        }
        self.assertIsNone(task._validate_resume_binding(gd))

        # Durable ack suppresses discovery and dispatch for this attempt.
        self.assertTrue(write_finalization_ack(self.out_dir, intent["intent_id"], "j1"))
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            self.assertIsNone(inspect_omega_job(str(self.out_dir), key_lookup=lookup))
        err = task._validate_resume_binding(gd)
        self.assertIsNotNone(err)
        self.assertIn("already finalized", err)

    def test_prep_only_failed_job_is_discovered(self):
        from core.omega_resume import inspect_omega_job

        intent = self._intent()
        _write_spec_with_intent(self.out_dir, intent, status="failed")
        # Rewrite journal: 481 completed, 482 failed in prep (never started).
        journal = self.out_dir / ".omega" / "journal.log"
        journal.write_bytes(b"".join([
            _pack_frame({"kind": "job_started", "job_id": "j1"}),
            _pack_frame({"kind": "depot_completed", "job_id": "j1", "depot_id": 481, "manifest_id": 999}),
            _pack_frame({"kind": "depot_failed", "job_id": "j1", "depot_id": 482}),
            _pack_frame({"kind": "job_failed", "job_id": "j1"}),
        ]))
        with patch("managers.db_manager.DatabaseManager") as db_cls:
            db_cls.return_value.get_game_info.return_value = None
            job = inspect_omega_job(
                str(self.out_dir), key_lookup=lambda _a: {"481": "ab" * 32, "482": "cd" * 32}
            )
        self.assertIsNotNone(job, "prep-only failed job must be resumable")
        self.assertEqual(job.incomplete_depot_ids, ["482"])

    def test_discard_bound_to_prompted_attempt(self):
        from core.omega_resume import dismiss_incomplete_omega_job, intent_fingerprint

        intent = self._intent()
        _write_spec_with_intent(self.out_dir, intent, status="running")
        # Stale prompt for attempt B must not delete attempt A's state.
        self.assertFalse(
            dismiss_incomplete_omega_job(str(self.out_dir), expected_job_id="j-other")
        )
        self.assertTrue((self.out_dir / ".omega" / "job.json").exists())
        self.assertFalse(
            dismiss_incomplete_omega_job(
                str(self.out_dir),
                expected_job_id="j1",
                expected_intent_fingerprint="0" * 64,
            )
        )
        self.assertTrue((self.out_dir / ".omega" / "job.json").exists())
        self.assertTrue(
            dismiss_incomplete_omega_job(
                str(self.out_dir),
                expected_job_id="j1",
                expected_intent_fingerprint=intent_fingerprint(intent),
            )
        )
        self.assertFalse((self.out_dir / ".omega" / "job.json").exists())

    def test_marker_write_refuses_foreign_attempt(self):
        from core.omega_resume import write_pending_finalization

        intent = self._intent()
        _write_spec_with_intent(self.out_dir, intent)
        with self.assertRaises(RuntimeError):
            write_pending_finalization(
                self.out_dir, {"appid": "480"}, intent, worker_job_id="other-job"
            )

    def test_saved_manifest_overrides_and_no_legacy_synthesis(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        task = OmegaDownloadTask()
        task.download_dir = str(self.out_dir)
        task.dest_path = str(Path(self.tmp) / "lib")
        depotcache = Path(self.tmp) / "lib" / "depotcache"
        depotcache.mkdir(parents=True)
        (depotcache / "481_999.manifest").write_bytes(_make_manifest_bytes(481, 999))
        (depotcache / "482_888.manifest").write_bytes(_make_manifest_bytes(482, 888))
        dead_tmp = Path(self.tmp) / "mistwalker_manifests"
        entries = [
            {"depot_id": "481", "manifest_id": "999", "manifest_path": str(dead_tmp / "481_999.manifest")},
            {"depot_id": "482", "manifest_id": "888", "manifest_path": str(dead_tmp / "482_888.manifest")},
        ]
        overrides, missing = task._resolve_saved_manifest_overrides(entries)
        self.assertEqual(missing, [])
        self.assertEqual(
            overrides,
            {"481": str(depotcache / "481_999.manifest"), "482": str(depotcache / "482_888.manifest")},
        )
        # Resolution is read-only: saved dead paths are NOT recreated.
        for e in entries:
            self.assertFalse(Path(e["manifest_path"]).exists())
        # A different GID is never substituted.
        overrides2, missing2 = task._resolve_saved_manifest_overrides(
            [{"depot_id": "481", "manifest_id": "777", "manifest_path": str(dead_tmp / "481_777.manifest")}]
        )
        self.assertEqual(overrides2, {})
        self.assertEqual(missing2, ["481"])

        # No legacy intent synthesis: a resume with no bound intent stages
        # nothing (bound Rust resume carries the legacy spec only).
        gd = {
            "appid": "480",
            "game_name": "Fake",
            "_omega_resume_proxy_required": True,
            "_omega_resume_spec_depots": entries,
        }
        staged, staged_path = task._stage_intent_before_launch(
            gd, ["482"], [], None, is_resume=True
        )
        self.assertIsNone(staged)
        self.assertIsNone(staged_path)
        self.assertNotIn("_omega_install_intent", gd)

    def test_achievements_gate_and_sls_registration_failure(self):
        from managers.finalize.post_install import PostInstallMixin

        class _Dummy(PostInstallMixin):
            pass

        dummy = _Dummy.__new__(_Dummy)
        dummy.game_data = {"appid": "480"}
        self.assertTrue(dummy._achievements_allowed_for_job())
        dummy.game_data = {"appid": "480", "from_omega_resume": True}
        self.assertFalse(dummy._achievements_allowed_for_job())
        dummy.game_data = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_resume_proxy_required": True,
        }
        self.assertFalse(dummy._achievements_allowed_for_job())
        self.assertTrue(dummy._omega_proxy_gate_pending())

        import utils.slssteam_integration as sls

        with patch.object(sls, "_experimental_mode_enabled", return_value=True),              patch.object(sls, "_write_appid_to_config", return_value=False),              patch.object(sls, "_is_slssteam_available", return_value=False),              patch("utils.yaml_config_manager.get_user_config_path", return_value=Path(self.tmp) / "nope.yaml"):
            self.assertFalse(sls.install_via_sls("480", "Fake", str(self.tmp), None, None, 0))

    def test_saved_dlc_only_intent_wins_in_sync(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        cfg = Path(self.tmp) / "config.yaml"
        cfg.write_text("Plugins: yes\nAdditionalApps:\n  - 999999\n", encoding="utf-8")
        gd = {
            "appid": "480",
            "is_dlc_only": True,
            "_omega_install_intent": {"is_dlc_only": True, "selected_dlcs": ["1001"]},
            "depots": {},
        }
        # is_dlc_only_mode (current setting) would say False; the saved
        # intent must win and the base AppID must never be added.
        with patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False),              patch("utils.dlc_helpers.get_all_dlcs_for_app", return_value=[]):
            sync_dlc_only_sls_config(cfg, "480", "Fake", gd, allow_network=False)
        text = cfg.read_text(encoding="utf-8")
        self.assertNotIn("- 480", text)

    def test_filelist_write_failure_is_fatal(self):
        import core.tasks.download_depots_task as ddm_mod
        from core.tasks.download_depots_task import DownloadDepotsTask

        real_mkstemp = tempfile.mkstemp

        def _flaky_mkstemp(*a, **kw):
            if str(kw.get("prefix", "")).startswith("selective_filelist"):
                raise OSError("read-only temp dir")
            return real_mkstemp(*a, **kw)

        task = DownloadDepotsTask()
        gd = {
            "appid": "480",
            "branch": "public",
            "manifests": {"481": "999"},
            "depots": {"481": {"size": "100", "key": "ab" * 32}},
            "selected_files_list": ["bin/game.exe"],
        }
        from steam.core.manifest import DepotManifest

        dm = DepotManifest()
        dm.metadata.depot_id = 481
        dm.metadata.gid_manifest = 999
        good_mf = dm.serialize(compress=False)
        dest = Path(self.tmp) / "lib"
        (dest / "depotcache").mkdir(parents=True)
        (dest / "depotcache" / "481_999.manifest").write_bytes(good_mf)
        with patch.object(ddm_mod.tempfile, "mkstemp", side_effect=_flaky_mkstemp), \
             patch("core.morrenus_api.generate_single_manifest", return_value=(good_mf, None)):
            with self.assertRaises(RuntimeError) as ctx:
                task._prepare_downloads(gd, ["481"], str(dest), require_dotnet=False)
        self.assertIn("refusing to download unfiltered", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
