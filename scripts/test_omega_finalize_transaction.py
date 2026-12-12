#!/usr/bin/env python3
"""Regression tests for the omega finalization transaction (post_install).

Production seam under test: ``_on_download_complete`` -> FinalizeIOWorker
(background thread) -> queued ``_finalize_job_logic`` (Qt thread). The
required writes (DB upsert, AT0-M registration, journal-replay ack) must
run on the worker thread under one held lease; the Qt thread may only
publish the outcome afterwards.

Leaf phase-1 steps (manifest copy / ACF writer) are stubbed recorders;
the lease gate, intent promotion, DB upsert, registration caller, ack
consume and publication logic are production code against a real SQLite
DB in a private HOME.

Covered blockers:
  (A) ack refusal/exception must fail the job, retain recovery state and
      publish no success (completed counter / up-to-date status / rescan).
  (B) missing/busy/stale lease binding must fail closed BEFORE every
      side effect (phase-1 steps, DB, ack, shortcut, symlinks, steamless).
  (C) required finalization IO + ack must not run on the Qt thread.
"""

import atexit
import json
import os
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

# Private HOME before any src module reads paths (same pattern as the
# omega recovery e2e script). The root is owned by a TemporaryDirectory
# cleaned up at process exit (after the DB singleton is closed);
# per-test case dirs under it are registered with addCleanup in setUp
# so they are removed even when setUp itself fails part-way.
_TX_TMP = tempfile.TemporaryDirectory(prefix="omega-finalize-tx-")
_TX_ROOT = Path(_TX_TMP.name)


def _close_db_singleton():
    """Close the DatabaseManager singleton (if imported) before the
    owned fixture root is destroyed; safe to call at exit."""
    import sys as _sys

    mod = _sys.modules.get("managers.db_manager")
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
    read-only DB/config files and dirs left by a failing test.
    Symlinks are never followed or chmodded."""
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


def _cleanup_tx_root():
    _close_db_singleton()
    _make_tree_writable(_TX_ROOT)
    try:
        _TX_TMP.cleanup()
    except Exception:
        pass


atexit.register(_cleanup_tx_root)

_HOME = Path(_TX_ROOT) / "home"
(_HOME / ".local" / "share").mkdir(parents=True)
(_HOME / ".config").mkdir(parents=True)
_RUNTIME = Path(_TX_ROOT) / "runtime"
_RUNTIME.mkdir(parents=True)
os.environ["HOME"] = str(_HOME)
os.environ["XDG_DATA_HOME"] = str(_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_HOME / ".config")
os.environ["XDG_RUNTIME_DIR"] = str(_RUNTIME)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt6.QtCore import QObject, QSettings  # noqa: E402
from managers.emulation.chmod import ChmodMixin  # noqa: E402
from managers.emulation.goldberg import GoldbergMixin  # noqa: E402
from managers.emulation.steamless import SteamlessMixin  # noqa: E402
from managers.finalize.post_install import PostInstallMixin  # noqa: E402


def _pack_journal_frame(record: dict) -> bytes:
    payload = json.dumps(record).encode("utf-8")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    return struct.pack("<II", len(payload), crc) + payload


class _Finalizer(PostInstallMixin, GoldbergMixin, ChmodMixin, SteamlessMixin, QObject):
    """Real PostInstallMixin on a QObject shell (production slot host)."""

    def __init__(self, game_data, dest_path, main_window, metadata=None):
        QObject.__init__(self)
        self.main_window = main_window
        self.game_data = game_data
        self.download_task = None
        self.is_processing = True
        self.is_cancelling = False
        self._current_active_step = None
        self._job_steps_completed = set()
        self.slssteam_mode_was_active = False
        self.library_mode_was_active = False
        self.current_dest_path = str(dest_path)
        self.current_job = None
        self.current_job_metadata = metadata or {"branch": "public", "buildid": "888"}
        self._finalize_error = None
        self._job_failed = False
        self._slscheevo_completed = True
        self._slscheevo_ran = False
        self._slscheevo_error = False
        self._waiting_for_achievements = False
        self.finished = False
        self._failed_at_finish = None
        self._completed_at_finish = None
        self._finalize_cancel_event = threading.Event()
        self._download_start_time = time.time()
        self._download_end_time = None
        self._is_handoff_job = False
        _settings = MagicMock()

        def _value(key, default=None, type=None):
            if default is not None:
                return default
            return False

        _settings.value.side_effect = _value
        self.settings = _settings

    def job_finished(self):
        self.finished = True
        self._failed_at_finish = bool(getattr(self, "_job_failed", False))
        try:
            self._completed_at_finish = self.main_window.job_queue.jobs_completed_count
        except Exception:
            self._completed_at_finish = None

    def _stop_speed_monitor(self):
        self.is_awaiting_speed_monitor_stop = False


class TestOmegaFinalizeTransaction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        from managers.db_manager import DatabaseManager

        DatabaseManager._instance = None
        cls.db_manager_cls = DatabaseManager
        cls.main_ident = threading.get_ident()

    @classmethod
    def tearDownClass(cls):
        try:
            inst = cls.db_manager_cls._instance
            if inst is not None and getattr(inst, "conn", None):
                inst.conn.close()
        except Exception:
            pass
        cls.db_manager_cls._instance = None

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(
            prefix="omega-tx-case-", dir=_TX_ROOT
        )
        self.tmp = Path(self._tmpdir.name)
        # Registered immediately: addCleanup runs even when a later
        # setUp step (or the test itself) fails, unlike tearDown.
        self.addCleanup(self._cleanup_case)
        self.lib = self.tmp / "lib"
        self.game_dir = self.lib / "steamapps" / "common" / "Game"
        self.game_dir.mkdir(parents=True)
        self.rec = {
            "steps": [],        # (name, ident) phase-1 leaf recorders
            "db": [],           # (ident, lease_held)
            "ack": [],          # (ident, lease_held)
            "register": [],     # (ident, lease_held, kwargs)
            "trusted": [],      # ident
            "symlink": [],      # ident
            "shortcut": 0,
            "steamless": 0,
        }
        self._orig_upsert = self.db_manager_cls.upsert_app_info
        self._orig_ack = None  # captured lazily in wrappers via module attr

    def _cleanup_case(self):
        _make_tree_writable(self.tmp)
        try:
            self._tmpdir.cleanup()
        except Exception:
            pass

    # ------------------------------------------------------------- fixtures

    def _intent(self):
        from core.omega_resume import build_install_intent

        return build_install_intent(
            {
                "appid": "480",
                "game_name": "Tx Game",
                "installdir": "Game",
                "buildid": "888",
                "branch": "public",
                "selected_dlcs": ["4810"],
            },
            ["481", "482"],
            manifests={"481": "111", "482": "222"},
        )

    def _bound_install(self, *, spec_job="j1", gd_worker="j1", gd_intent=None,
                       with_omega=True, spec_fingerprints=None, intent_updates=None):
        from core.omega_resume import (
            write_install_intent,
            write_pending_finalization,
        )

        intent = self._intent()
        if intent_updates:
            intent = dict(intent, **intent_updates)
        if with_omega:
            embedded = dict(intent, worker_job_id=spec_job)
            spec = {
                "schema_version": 1,
                "status": "completed",
                "saved_unix": 1700000000,
                "job_id": spec_job,
                "request": {
                    "app_id": 480,
                    "depots": [
                        {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
                        {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
                    ],
                    "output_dir": str(self.game_dir),
                    "verify": False,
                    "filelist": None,
                    "proxy_present": False,
                    "proxy_required": False,
                },
                "key_fingerprints": dict(spec_fingerprints or {}),
                "install_intent": embedded,
            }
            omega = self.game_dir / ".omega"
            omega.mkdir(parents=True, exist_ok=True)
            (omega / "job.json").write_text(json.dumps(spec), encoding="utf-8")
            frames = b"".join([
                _pack_journal_frame({"kind": "job_started", "job_id": spec_job}),
                _pack_journal_frame({"kind": "depot_completed", "job_id": spec_job, "depot_id": 481, "manifest_id": 111}),
                _pack_journal_frame({"kind": "depot_completed", "job_id": spec_job, "depot_id": 482, "manifest_id": 222}),
                _pack_journal_frame({"kind": "job_finished", "job_id": spec_job}),
            ])
            (omega / "journal.log").write_bytes(frames)
            write_install_intent(self.game_dir, intent)
            write_pending_finalization(
                self.game_dir, {"appid": "480"}, intent, worker_job_id=spec_job
            )
        gd = {
            "appid": "480",
            "game_name": "Tx Game",
            "installdir": "Game",
            "buildid": "888",
            "branch": "public",
            "from_omega_resume": True,
            "_omega_install_intent": gd_intent if gd_intent is not None else intent,
            "_omega_output_dir": str(self.game_dir),
            "_omega_resume_output_dir": str(self.game_dir),
            "_omega_resume_job_id": spec_job,
            "_omega_worker_job_id": gd_worker,
            "selected_depots_list": ["482"],
            "manifests": {"482": "222"},
            "depots": {
                "481": {"key": "ab" * 32, "size": "100"},
                "482": {"key": "ab" * 32, "size": "100"},
            },
            "selected_dlcs": ["4810"],
            "selected_dlc_appids": ["4810"],
        }
        return gd, intent

    def _make_dummy(self, gd, main_window, metadata=None, stub_platform=True):
        dummy = _Finalizer(gd, self.lib, main_window, metadata=metadata)
        rec = self.rec

        def _rec_step(name):
            def _run(*_a, **_k):
                rec["steps"].append((name, threading.get_ident()))
                return True

            return _run

        for name in (
            "_move_manifests_to_depotcache",
            "_seed_ddm_delta_cache",
            "_persist_wrapper_metadata",
            "_finalize_goldberg",
            "_finalize_eosproxy",
            "_finalize_greenluma",
            "_save_main_depot_info",
        ):
            setattr(dummy, name, _rec_step(name))
        if stub_platform:
            dummy._finalize_platform_specifics = _rec_step("_finalize_platform_specifics")
        else:
            # Real platform step, but chmod itself is only recorded.
            dummy._set_linux_binary_permissions = _rec_step("_set_linux_binary_permissions")
        dummy._create_acf_file = _rec_step("_create_acf_file")
        dummy._maybe_create_desktop_shortcut = lambda *_a, **_k: rec.__setitem__(
            "shortcut", rec["shortcut"] + 1
        )
        dummy._start_steamless_processing = lambda *_a, **_k: rec.__setitem__(
            "steamless", rec["steamless"] + 1
        )

        def _trusted(*_a, **_k):
            rec["trusted"].append(threading.get_ident())
            return PostInstallMixin._trusted_resume_state(dummy)

        dummy._trusted_resume_state = _trusted
        return dummy

    def _main_window(self):
        mw = MagicMock()
        mw.job_queue.jobs_completed_count = 0
        mw.job_queue_manager = None
        mw._details_dialog = None
        mw.simplified_terminal = None
        gm_existing = {"appid": "480", "update_status": "update_available"}
        mw.game_manager.get_game.return_value = gm_existing
        return mw, gm_existing

    # --------------------------------------------------------------- wrappers

    def _db_wrapper(self, dummy, fail=False):
        rec = self.rec
        orig = self._orig_upsert

        def _upsert(db_self, appid, data, prune_depots=None, strict=False):
            rec["db"].append(
                (threading.get_ident(), getattr(dummy, "_omega_finalize_lease_cm", None) is not None)
            )
            if fail:
                raise RuntimeError("db write failed (injected)")
            return orig(db_self, appid, data, prune_depots=prune_depots, strict=strict)

        return _upsert

    def _ack_wrapper(self, dummy, mode="real"):
        import core.omega_resume as resume_mod

        rec = self.rec
        orig = resume_mod.write_finalization_ack

        def _ack(output_dir, intent_id, worker_job_id):
            rec["ack"].append(
                (threading.get_ident(), getattr(dummy, "_omega_finalize_lease_cm", None) is not None)
            )
            if mode == "refuse":
                return False
            if mode == "raise":
                raise RuntimeError("ack fsync failed (injected)")
            return orig(output_dir, intent_id, worker_job_id)

        return _ack

    def _register_wrapper(self, dummy):
        rec = self.rec

        def _register(**kwargs):
            rec["register"].append(
                (threading.get_ident(), getattr(dummy, "_omega_finalize_lease_cm", None) is not None, kwargs)
            )
            return True

        return _register

    def _symlink_wrapper(self):
        rec = self.rec

        def _restore(_install_dir):
            rec["symlink"].append(threading.get_ident())
            return []

        return _restore

    # ------------------------------------------------------------------ drive

    def _pump_until(self, dummy, timeout=20.0):
        deadline = time.time() + timeout
        while not dummy.finished and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertTrue(dummy.finished, "production finalizer never finished")

    def _drive_production(self, dummy):
        dummy._on_download_complete()
        self._pump_until(dummy)

    def _assert_failed_no_publish(self, dummy, mw, gm_existing):
        self.assertTrue(dummy._failed_at_finish, "job must finish as failed")
        self.assertEqual(mw.job_queue.jobs_completed_count, 0)
        self.assertEqual(dummy._completed_at_finish, 0)
        self.assertEqual(gm_existing.get("update_status"), "update_available")
        mw.game_manager.scan_steam_libraries_async.assert_not_called()

    def _assert_zero_side_effects(self):
        self.assertEqual(self.rec["steps"], [])
        self.assertEqual(self.rec["db"], [])
        self.assertEqual(self.rec["ack"], [])
        self.assertEqual(self.rec["register"], [])
        self.assertEqual(self.rec["symlink"], [])
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)

    # ------------------------------------------------------------------ tests

    def test_production_completion_ack_refusal_fails_and_retains_recovery(self):
        from core.omega_resume import load_finalization_ack, load_install_intent, load_pending_finalization

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="refuse")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        # Registration ran before the ack attempt (required-write order),
        # proved on the worker thread under the held lease.
        self.assertEqual(len(self.rec["register"]), 1)
        self.assertEqual(len(self.rec["ack"]), 1)
        ack_ident, ack_lease = self.rec["ack"][0]
        self.assertNotEqual(ack_ident, self.main_ident)
        self.assertTrue(ack_lease)
        # Recovery retained: marker + intent stay, no durable ack.
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNotNone(load_install_intent(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))
        # No post-success side effects were published/performed.
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["symlink"], [])
        self.assertEqual(self.rec["steamless"], 0)

    def test_production_completion_ack_exception_fails_and_retains_recovery(self):
        from core.omega_resume import load_finalization_ack, load_pending_finalization

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="raise")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(len(self.rec["ack"]), 1)
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)

    def test_missing_omega_binding_zero_side_effects(self):
        gd, _intent = self._bound_install(with_omega=False)
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self._assert_zero_side_effects()
        self.assertIn("binding", str(dummy._finalize_error or ""))
        self.assertFalse((self.game_dir / ".omega").exists())

    def test_busy_lease_zero_side_effects(self):
        from core.omega_resume import install_lease, load_pending_finalization

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        lease_cm = install_lease(self.game_dir)
        self.assertTrue(lease_cm.__enter__(), "test lease must be held by main thread")
        try:
            with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
                 patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy)), \
                 patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
                 patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
                self._drive_production(dummy)
        finally:
            lease_cm.__exit__(None, None, None)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self._assert_zero_side_effects()
        self.assertIn("lease", str(dummy._finalize_error or ""))
        self.assertIsNotNone(load_pending_finalization(self.game_dir))

    def test_stale_worker_binding_zero_side_effects(self):
        from core.omega_resume import load_pending_finalization

        gd, _intent = self._bound_install(spec_job="j-old", gd_worker="j-new")
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy)), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self._assert_zero_side_effects()
        self.assertIn("binding", str(dummy._finalize_error or ""))
        self.assertIsNotNone(load_pending_finalization(self.game_dir))

    def test_stale_intent_binding_zero_side_effects(self):
        from core.omega_resume import build_install_intent, load_pending_finalization

        tampered = build_install_intent(
            {"appid": "480", "game_name": "Tx Game", "installdir": "Game",
             "buildid": "888", "branch": "public"},
            ["481"],
            manifests={"481": "111"},
        )
        gd, _intent = self._bound_install(gd_intent=tampered)
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy)), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self._assert_zero_side_effects()
        self.assertIn("binding", str(dummy._finalize_error or ""))
        self.assertIsNotNone(load_pending_finalization(self.game_dir))

    def test_required_db_failure_retains_marker_and_blocks_ack(self):
        from core.omega_resume import load_finalization_ack, load_pending_finalization

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy, fail=True)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy)), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(len(self.rec["db"]), 1)
        self.assertEqual(self.rec["register"], [])
        self.assertEqual(self.rec["ack"], [])
        self.assertEqual(self.rec["symlink"], [])
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))

    def test_success_required_io_on_single_background_thread(self):
        from core.omega_resume import (
            load_finalization_ack,
            load_install_intent,
            load_pending_finalization,
        )

        gd, intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(mw.job_queue.jobs_completed_count, 1)
        self.assertEqual(gm_existing.get("update_status"), "up_to_date")

        # Every required IO seam ran on ONE background thread, never Qt,
        # with the finalize lease held throughout.
        idents = {ident for _name, ident in self.rec["steps"]}
        db_idents = {ident for ident, _lease in self.rec["db"]}
        ack_idents = {ident for ident, _lease in self.rec["ack"]}
        reg_idents = {ident for ident, _lease, _kw in self.rec["register"]}
        self.assertEqual(len(self.rec["db"]), 1)
        self.assertEqual(len(self.rec["ack"]), 1)
        self.assertEqual(len(self.rec["register"]), 1)
        all_idents = idents | db_idents | ack_idents | reg_idents | set(self.rec["trusted"]) | set(self.rec["symlink"])
        self.assertNotIn(self.main_ident, all_idents)
        self.assertEqual(len(all_idents), 1, all_idents)
        self.assertTrue(self.rec["db"][0][1], "DB upsert must run under the lease")
        self.assertTrue(self.rec["ack"][0][1], "ack must run under the lease")
        self.assertTrue(self.rec["register"][0][1], "registration must run under the lease")
        # Registration caller passed the exact intent DLC selection.
        reg_kwargs = self.rec["register"][0][2]
        self.assertEqual([str(d) for d in reg_kwargs.get("dlc_appids") or []], ["4810"])
        self.assertFalse(reg_kwargs.get("is_dlc_only"))

        # Durable ack bound to the saved spec; sidecars consumed.
        ack = load_finalization_ack(self.game_dir)
        self.assertIsNotNone(ack)
        self.assertEqual(ack["worker_job_id"], "j1")
        self.assertEqual(ack["intent_id"], intent["intent_id"])
        self.assertIsNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_install_intent(self.game_dir))
        self.assertEqual(self.rec["shortcut"], 1)

        info = self.db_manager_cls().get_app_info("480", bypass_expiration=True) or {}
        self.assertTrue({"481", "482"} <= set((info.get("depots") or {}).keys()))

    def _qsettings_sync_failure_case(self, *, raise_on_sync, status):
        from core.omega_resume import (
            load_finalization_ack,
            load_install_intent,
            load_pending_finalization,
        )

        class _FakeSettings:
            """QSettings stand-in whose sync() cannot persist stamps."""

            def value(self, _key, default=None, type=None):
                return default if default is not None else ""

            def setValue(self, _key, _val):
                return None

            def sync(self):
                if raise_on_sync:
                    raise OSError("QSettings sync failed (injected AccessError)")

            def status(self):
                return status

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        fake = _FakeSettings()
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("utils.settings.get_settings", return_value=fake), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        # Required settings persistence failed -> transaction fails
        # BEFORE registration/ack: recovery retained UNACKED, nothing
        # published, no post-success side effects.
        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(len(self.rec["db"]), 1, "DB upsert ran before the sync check")
        self.assertNotEqual(self.rec["db"][0][0], self.main_ident)
        self.assertEqual(self.rec["register"], [])
        self.assertEqual(self.rec["ack"], [], "ack must not suppress recovery when stamps did not persist")
        self.assertEqual(self.rec["symlink"], [])
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNotNone(load_install_intent(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))

    def test_qsettings_sync_exception_retains_unacked_recovery(self):
        self._qsettings_sync_failure_case(raise_on_sync=True, status=QSettings.Status.NoError)

    def test_qsettings_access_status_retains_unacked_recovery(self):
        self._qsettings_sync_failure_case(raise_on_sync=False, status=QSettings.Status.AccessError)

    def test_direct_finalize_job_logic_ack_refusal_runs_off_calling_thread(self):
        from core.omega_resume import load_finalization_ack, load_pending_finalization

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="refuse")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            PostInstallMixin._finalize_job_logic(dummy)

        self.assertTrue(dummy.finished)
        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(len(self.rec["ack"]), 1)
        self.assertNotEqual(self.rec["ack"][0][0], self.main_ident)
        self.assertNotEqual(self.rec["db"][0][0], self.main_ident)
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))

    # ------------------------------------------------- latest scoped blockers

    def _omega_sidecar_bytes(self, root):
        omega = Path(root) / ".omega"
        return {
            p.name: p.read_bytes()
            for p in sorted(omega.iterdir())
            if p.is_file()
        }

    def test_normal_non_omega_completion_preserves_omega_sidecars(self):
        """Blocker 1: a normal (non-omega) finalizer over the same game
        dir must return immediately from consume and leave every omega
        sidecar byte-identical (no unbound marker/intent clearing)."""
        gd_bound, _intent = self._bound_install()
        before = self._omega_sidecar_bytes(self.game_dir)
        self.assertIn("pending-finalization.json", before)

        normal_gd = {
            "appid": "480",
            "game_name": "Tx Game",
            "installdir": "Game",
            "buildid": "888",
            "branch": "public",
            "manifests": {"481": "111", "482": "222"},
            "depots": {
                "481": {"key": "ab" * 32, "size": "100"},
                "482": {"key": "ab" * 32, "size": "100"},
            },
            "selected_depots_list": ["481", "482"],
            # Real Steam-library payload hints so candidate resolution
            # lands on the actual game dir holding the omega sidecars.
            "source": "Steam",
            "install_path": str(self.game_dir),
            "library_path": str(self.lib),
            "is_installed": True,
        }
        mw, _gm = self._main_window()
        dummy = self._make_dummy(normal_gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)
            # Direct consume is also a no-op for a normal payload.
            self.assertIs(PostInstallMixin._consume_omega_finalization_state(dummy), True)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(mw.job_queue.jobs_completed_count, 1)
        self.assertEqual(self.rec["ack"], [])
        self.assertEqual(self._omega_sidecar_bytes(self.game_dir), before)

    def test_omega_consume_touches_only_leased_destination(self):
        """Blocker 1 (omega side): ack+cleanup apply only to the exact
        leased destination under the current binding; a second omega
        dir elsewhere keeps byte-identical sidecars."""
        gd, _intent = self._bound_install()
        other = self.tmp / "othergame"
        (other / ".omega").mkdir(parents=True)
        (other / ".omega" / "pending-finalization.json").write_text(
            '{"schema_version": 1, "appid": "999"}\n', encoding="utf-8"
        )
        (other / ".omega" / "install-intent.json").write_text(
            '{"schema_version": 1, "appid": "999"}\n', encoding="utf-8"
        )
        before_other = self._omega_sidecar_bytes(other)

        gd["_omega_resume_output_dir"] = str(other)
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(len(self.rec["ack"]), 1)
        self.assertEqual(self._omega_sidecar_bytes(other), before_other)
        # Leased destination was acked + consumed.
        after = self._omega_sidecar_bytes(self.game_dir)
        self.assertNotIn("pending-finalization.json", after)
        self.assertIn("finalization-done.json", after)

    def _drive_enabled_config_case(self, *, dummy, mw, gm_existing, sync_patch):
        from core.omega_resume import load_finalization_ack, load_pending_finalization

        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("managers.finalize.post_install.is_slssteam_config_management_enabled", return_value=True), \
             sync_patch, \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(self.rec["db"], [])
        self.assertEqual(self.rec["ack"], [])
        self.assertEqual(self.rec["register"], [])
        self.assertEqual(self.rec["symlink"], [])
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))
        self.assertFalse(
            (self.lib / "steamapps" / "appmanifest_480.acf").exists(),
            "enabled DLC entitlement failure must not leave a base ACF success path",
        )

    def test_enabled_missing_sls_config_fails_before_ack(self):
        """Blocker 2: config management ENABLED but the SLS config file
        is missing must fail the required entitlement sync pre-ack."""
        gd, _intent = self._bound_install(intent_updates={"is_dlc_only": True})
        gd["source"] = "Steam"  # non-standalone: platform step must run
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        missing_cfg = self.tmp / "no-such-dir" / "config.yaml"
        sync_calls = []

        def _sync_spy(*a, **k):
            sync_calls.append((a, k))
            return True

        with patch("managers.finalize.post_install.get_user_config_path", return_value=missing_cfg):
            self._drive_enabled_config_case(
                dummy=dummy, mw=mw, gm_existing=gm_existing,
                sync_patch=patch("utils.dlc_helpers.sync_dlc_only_sls_config", _sync_spy),
            )
        self.assertEqual(sync_calls, [], "missing config must refuse before calling the writer")

    def test_enabled_sls_writer_oserror_fails_before_ack(self):
        """Blocker 2: an OSError from the actual config writer must
        propagate as a failed required sync, not be swallowed."""
        gd, _intent = self._bound_install(intent_updates={"is_dlc_only": True})
        gd["source"] = "Steam"  # non-standalone: platform step must run
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        cfg = self.tmp / "config.yaml"
        cfg.write_text("Plugins: yes\n", encoding="utf-8")

        def _raising_sync(*_a, **_k):
            raise OSError("config write failed (injected)")

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg):
            self._drive_enabled_config_case(
                dummy=dummy, mw=mw, gm_existing=gm_existing,
                sync_patch=patch("utils.dlc_helpers.sync_dlc_only_sls_config", _raising_sync),
            )

    def test_recovery_skips_automatic_steamless_despite_toggles(self):
        """Blocker 3: automatic Steamless is skipped for ALL omega
        recovery jobs, regardless of current settings toggles."""
        gd, _intent = self._bound_install()
        gd["_omega_finalization_only"] = True
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)

        def _steamless_on(key, default=None, type=None):
            if key in ("use_steamless", "use_steamless_aio"):
                return True
            return default if default is not None else False

        dummy.settings.value.side_effect = _steamless_on
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(mw.job_queue.jobs_completed_count, 1)
        self.assertEqual(self.rec["steamless"], 0)
        self.assertEqual(self.rec["shortcut"], 1)

    _SPARSE_KEYS = {"481": "aa" * 32, "482": "bb" * 32}

    def _sparse_bound_gd(self):
        import hashlib

        fps = {
            did: hashlib.sha1(key.encode("utf-8")).hexdigest()
            for did, key in self._SPARSE_KEYS.items()
        }
        gd, _intent = self._bound_install(
            spec_fingerprints=fps, intent_updates={"is_dlc_only": True}
        )
        gd["depots"] = {}
        gd.pop("depot_keys", None)
        gd["_resume_keys"] = dict(self._SPARSE_KEYS)
        gd["source"] = "Steam"  # non-standalone: platform step must run
        return gd

    def test_sparse_recovery_keys_supplied_to_sls_sync(self):
        """Blocker 4: with empty game_data depots, the producer supplies
        fingerprint-matched keys for the entire desired scope (from
        _resume_keys) before the exact-scope SLS sync."""
        gd = self._sparse_bound_gd()
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        cfg = self.tmp / "config.yaml"
        cfg.write_text("Plugins: yes\n", encoding="utf-8")
        seen = {}

        def _sync_spy(_path, _appid, _name, gd_arg=None, **kwargs):
            seen["kwargs"] = kwargs
            seen["depot_keys_snapshot"] = {
                str(k): (v.get("key") if isinstance(v, dict) else None)
                for k, v in (gd_arg.get("depots") or {}).items()
            }
            seen["gd_depot_keys"] = dict(gd_arg.get("depot_keys") or {})
            seen["gd_fingerprints"] = dict(gd_arg.get("_resume_key_fingerprints") or {})
            return True

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("managers.finalize.post_install.is_slssteam_config_management_enabled", return_value=True), \
             patch("utils.dlc_helpers.sync_dlc_only_sls_config", _sync_spy), \
             patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(seen.get("depot_keys_snapshot"), self._SPARSE_KEYS)
        self.assertEqual(seen.get("gd_depot_keys"), self._SPARSE_KEYS)
        self.assertEqual(sorted(str(d) for d in seen["kwargs"].get("desired_depot_ids") or []), ["481", "482"])
        # Explicit full-scope resume keys + spec fingerprints forwarded
        # under the lease; owned ids come only from trusted prior
        # records (none here), never the current selection.
        self.assertEqual(
            {str(k): v for k, v in (seen["kwargs"].get("resume_keys") or {}).items()},
            self._SPARSE_KEYS,
        )
        self.assertEqual(set(seen.get("gd_fingerprints") or {}), {"481", "482"})
        self.assertIsNone(seen["kwargs"].get("owned_dlc_ids"))
        self.assertEqual(len(self.rec["ack"]), 1)

    def test_sparse_dlc_only_recovery_real_sync_applies_keys(self):
        """Blocker 4 end-to-end: a DLC-only recovery with EMPTY depots
        finalizes through the REAL sync/purge writer -- keys come from
        fingerprint-matched _resume_keys (spec fingerprints forwarded
        under lease), the parent AppID never lands in AdditionalApps,
        and desired depots mount WITH their keys."""
        import hashlib

        fps = {
            did: hashlib.sha1(key.encode("utf-8")).hexdigest()
            for did, key in self._SPARSE_KEYS.items()
        }
        gd, _intent = self._bound_install(
            spec_fingerprints=fps, intent_updates={"is_dlc_only": True}
        )
        gd["depots"] = {}
        gd.pop("depot_keys", None)
        gd["_resume_keys"] = dict(self._SPARSE_KEYS)
        gd["source"] = "Steam"  # non-standalone: platform step must run
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        cfg = self.tmp / "config.yaml"
        cfg.write_text("Plugins: yes\nAdditionalApps:\n  - 480\n", encoding="utf-8")

        import utils.yaml.core as yaml_core

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("managers.finalize.post_install.is_slssteam_config_management_enabled", return_value=True), \
             patch.object(yaml_core, "_config_management_enabled", lambda: True), \
             patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish, "sparse DLC-only recovery must finalize")
        self.assertEqual(mw.job_queue.jobs_completed_count, 1)
        self.assertEqual(len(self.rec["ack"]), 1)
        from utils.yaml_config_manager import get_additional_apps, get_decryption_keys

        apps = {str(a) for a in get_additional_apps(cfg) or []}
        self.assertNotIn("480", apps, "parent must never be entitled in DLC-only mode")
        self.assertIn("4810", apps)
        keys = {str(k): v for k, v in (get_decryption_keys(cfg) or {}).items()}
        self.assertEqual(keys.get("481"), self._SPARSE_KEYS["481"])
        self.assertEqual(keys.get("482"), self._SPARSE_KEYS["482"])
        self.assertNotIn("480", keys)

    def test_sparse_recovery_unavailable_key_fails_before_sync(self):
        """Blocker 4: a desired depot with no fingerprint-matched key
        anywhere (payload, _resume_keys, local lookup, prior record)
        fails the required sync pre-ack; the writer is never called."""
        from managers.depot_key_manager import DepotKeyManager

        gd = self._sparse_bound_gd()
        gd["_resume_keys"] = {}
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        cfg = self.tmp / "config.yaml"
        cfg.write_text("Plugins: yes\n", encoding="utf-8")
        sync_calls = []

        def _sync_spy(*a, **k):
            sync_calls.append((a, k))
            return True

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("managers.finalize.post_install.is_slssteam_config_management_enabled", return_value=True), \
             patch("utils.dlc_helpers.sync_dlc_only_sls_config", _sync_spy), \
             patch.object(DepotKeyManager, "get_depot_keys", return_value={}), \
             patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(sync_calls, [])
        self.assertEqual(self.rec["db"], [])
        self.assertEqual(self.rec["ack"], [])

    def test_sparse_recovery_keys_supplied_to_at0m_registration(self):
        """Blocker 4 (tx side): AT0-M registration receives decryption
        keys for the entire desired scope, not just executed depots."""
        gd = self._sparse_bound_gd()
        mw, _gm = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        reg_kwargs = self.rec["register"][0][2]
        supplied = {str(k): v for k, v in (reg_kwargs.get("decryption_keys") or {}).items()}
        for did, key in self._SPARSE_KEYS.items():
            self.assertEqual(supplied.get(did), key)

    def test_sparse_recovery_unavailable_key_fails_registration_before_ack(self):
        from managers.depot_key_manager import DepotKeyManager
        from core.omega_resume import load_pending_finalization

        gd = self._sparse_bound_gd()
        gd["_resume_keys"] = {}
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(
            gd, mw, metadata={"branch": "public", "buildid": "888", "register_at0m": True}
        )
        with patch.object(DepotKeyManager, "get_depot_keys", return_value={}), \
             patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("utils.plugin_games.register_plugin_game", self._register_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(self.rec["register"], [])
        self.assertEqual(self.rec["ack"], [])
        self.assertIsNotNone(load_pending_finalization(self.game_dir))

    def _loose_intent_case(self, *, loose_worker, spec_job="j-new", embed=False):
        from core.omega_resume import build_install_intent, inspect_omega_job, write_install_intent

        root = self.tmp / f"attr-{loose_worker or 'none'}-{spec_job}-{'embed' if embed else 'loose'}"
        game_dir = root / "steamapps" / "common" / "AttrGame"
        omega = game_dir / ".omega"
        omega.mkdir(parents=True)
        spec = {
            "schema_version": 1,
            "status": "completed",
            "saved_unix": 1700000000,
            "job_id": spec_job,
            "request": {
                "app_id": 480,
                "depots": [
                    {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
                    {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
                ],
                "output_dir": str(game_dir),
                "verify": False,
                "filelist": None,
                "proxy_present": False,
                "proxy_required": False,
            },
            "key_fingerprints": {},
            # Plain current spec: NO embedded intent (validate-style run).
        }
        (omega / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        frames = b"".join([
            _pack_journal_frame({"kind": "job_started", "job_id": spec_job}),
            _pack_journal_frame({"kind": "depot_completed", "job_id": spec_job, "depot_id": 481, "manifest_id": 111}),
            _pack_journal_frame({"kind": "depot_completed", "job_id": spec_job, "depot_id": 482, "manifest_id": 222}),
            _pack_journal_frame({"kind": "job_finished", "job_id": spec_job}),
        ])
        (omega / "journal.log").write_bytes(frames)
        intent = build_install_intent(
            {"appid": "480", "game_name": "Attr Game", "installdir": "AttrGame",
             "buildid": "888", "branch": "public"},
            ["481", "482"],
            manifests={"481": "111", "482": "222"},
        )
        loose = dict(intent, worker_job_id=loose_worker)
        write_install_intent(game_dir, loose)
        if embed:
            spec["install_intent"] = dict(loose, worker_job_id=spec_job)
            (omega / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        # The old attempt's durable ack (different worker) is present.
        (omega / "finalization-done.json").write_text(
            json.dumps({"intent_id": loose["intent_id"], "worker_job_id": "j-old"}),
            encoding="utf-8",
        )
        return inspect_omega_job(
            str(game_dir),
            key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
        ), loose

    def test_loose_intent_wrong_worker_is_not_attributed(self):
        """Reviewer HIGH: loose-only intents are never offered as
        recoverable (embedded spec identity is required, matching what
        the finalizer/ack chain can bind). Wrong worker, missing
        worker, and even exact-worker loose-only specs all yield no
        offered recovery; the embedded-spec positive is offered."""
        # Wrong worker: same scope/GIDs, completed journal -- must be
        # ignored entirely (no intent, no finalization-only offer).
        job, _loose = self._loose_intent_case(loose_worker="j-old")
        self.assertIsNone(job, "wrong-worker loose intent must not be attributed to j-new")
        # No worker recorded on the loose intent: also not meaningful.
        job_none, _ = self._loose_intent_case(loose_worker=None)
        self.assertIsNone(job_none)
        # Exact-worker loose-only: still not offered (no embedded
        # identity for finalize/ack to bind to).
        job_loose, _ = self._loose_intent_case(loose_worker="j-new")
        self.assertIsNone(job_loose)
        # Embedded spec intent: offered finalization-only with it.
        job_ok, loose_ok = self._loose_intent_case(loose_worker="j-new", embed=True)
        self.assertIsNotNone(job_ok)
        self.assertTrue(job_ok.finalization_only)
        self.assertIsNotNone(job_ok.install_intent)
        self.assertEqual(job_ok.install_intent.get("intent_id"), loose_ok["intent_id"])

    def test_sls_sync_false_result_fails_required_caller(self):
        from managers.finalize.post_install import PostInstallMixin

        gd, _intent = self._bound_install(with_omega=False)
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw)
        cfg = self.tmp / "config.yaml"
        cfg.write_text("Plugins: yes\n", encoding="utf-8")
        captured = {}

        def _fake_sync(_path, _appid, _name, _gd=None, **kwargs):
            captured.update(kwargs)
            return False

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("utils.dlc_helpers.sync_dlc_only_sls_config", _fake_sync):
            with self.assertRaises(RuntimeError):
                PostInstallMixin._add_appids_to_slssteam_config(dummy, required=True)
        # Caller passes the persisted intent's exact scope explicitly,
        # offline; a False result must fail (asserted above).
        self.assertEqual([str(d) for d in captured.get("selected_dlcs") or []], ["4810"])
        self.assertEqual([str(d) for d in captured.get("desired_depot_ids") or []], ["481", "482"])
        self.assertFalse(captured.get("is_dlc_only"))
        self.assertFalse(captured.get("allow_network"))

        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("utils.dlc_helpers.sync_dlc_only_sls_config", return_value=True):
            PostInstallMixin._add_appids_to_slssteam_config(dummy, required=True)  # must not raise

        # Legacy recovery without the persisted intent scope is refused
        # before the helper is even consulted (when entitlement required).
        legacy_gd = dict(gd)
        legacy_gd.pop("_omega_install_intent", None)
        legacy = self._make_dummy(legacy_gd, mw)
        with patch("managers.finalize.post_install.get_user_config_path", return_value=cfg), \
             patch("utils.dlc_helpers.sync_dlc_only_sls_config", return_value=True) as sync_mock:
            with self.assertRaises(RuntimeError):
                PostInstallMixin._add_appids_to_slssteam_config(legacy, required=True)
            sync_mock.assert_not_called()

    def test_ordinary_acf_install_without_sls_config_completes(self):
        """Blocker 2 converse: a clean-settings ordinary Linux ACF
        install (dependent mode, no SLS config on the machine at all)
        completes through the real production finalizer and writes its
        ACF -- SLS entitlement is not required here. (The independent
        counterpart, where no unpinned ACF fallback may be written,
        is covered by the enabled-missing-config tests above and the
        ACF-independent cases in test_omega_resume.)"""
        normal_gd = {
            "appid": "480",
            "game_name": "Tx Game",
            "installdir": "Game",
            "buildid": "888",
            "branch": "public",
            "source": "Steam",
            "manifests": {"481": "111", "482": "222"},
            "depots": {
                "481": {"key": "ab" * 32, "size": "100"},
                "482": {"key": "ab" * 32, "size": "100"},
            },
            "selected_depots_list": ["481", "482"],
            "install_path": str(self.game_dir),
            "library_path": str(self.lib),
            "is_installed": True,
        }
        mw, _gm = self._main_window()
        dummy = self._make_dummy(normal_gd, mw, stub_platform=False)
        # Restore the real phase-1 leaves (recorded stubs replaced).
        dummy._move_manifests_to_depotcache = (
            lambda *a, **k: PostInstallMixin._move_manifests_to_depotcache(dummy)
        )
        dummy._seed_ddm_delta_cache = (
            lambda *a, **k: PostInstallMixin._seed_ddm_delta_cache(dummy)
        )
        dummy._create_acf_file = (
            lambda *a, **k: PostInstallMixin._create_acf_file(dummy, *a, **k)
        )
        dummy._save_main_depot_info = PostInstallMixin._save_main_depot_info
        missing_cfg = self.tmp / "no-config" / "config.yaml"
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("managers.finalize.post_install.get_user_config_path", return_value=missing_cfg), \
             patch("managers.finalize.post_install.is_slssteam_config_management_enabled", return_value=True), \
             patch("utils.slssteam_integration._experimental_mode_enabled", return_value=False), \
             patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self.assertFalse(dummy._failed_at_finish)
        self.assertEqual(mw.job_queue.jobs_completed_count, 1)
        self.assertEqual(len(self.rec["db"]), 1)
        self.assertEqual(self.rec["ack"], [], "non-omega job writes no omega ack")
        acf = self.lib / "steamapps" / "appmanifest_480.acf"
        self.assertTrue(acf.is_file(), "dependent-mode ordinary install writes its ACF")
        self.assertFalse(missing_cfg.exists())

    # ------------------------------------------------------- dir fsync (1)

    def _dir_fsync_bomb(self):
        import errno as _errno
        import stat as _stat

        real_fsync = os.fsync

        def _bomb(fd):
            try:
                is_dir = _stat.S_ISDIR(os.fstat(fd).st_mode)
            except OSError:
                is_dir = False
            if is_dir:
                raise OSError(_errno.EIO, "directory fsync EIO (injected)")
            return real_fsync(fd)

        return _bomb

    def test_ack_dir_fsync_eio_refuses_removes_and_retries(self):
        """Blocker 1: EIO on ONLY the directory fsync (file fsync +
        rename succeed) must refuse the ack, leave no visible
        nondurable ack, and a retry must re-sync successfully before
        returning True -- including the existing-ack path."""
        from core.omega_resume import (
            load_finalization_ack,
            load_install_intent,
            load_pending_finalization,
            write_finalization_ack,
        )

        _gd, intent = self._bound_install()
        bomb = self._dir_fsync_bomb()

        with patch("os.fsync", bomb):
            self.assertFalse(
                write_finalization_ack(self.game_dir, intent["intent_id"], "j1")
            )
        self.assertIsNone(load_finalization_ack(self.game_dir))
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNotNone(load_install_intent(self.game_dir))

        # Clean durable write.
        self.assertTrue(write_finalization_ack(self.game_dir, intent["intent_id"], "j1"))
        self.assertIsNotNone(load_finalization_ack(self.game_dir))

        # Existing-ack retry under dir EIO: not assumed durable --
        # refused and removed best-effort.
        with patch("os.fsync", bomb):
            self.assertFalse(
                write_finalization_ack(self.game_dir, intent["intent_id"], "j1")
            )
        self.assertIsNone(load_finalization_ack(self.game_dir))

        # Retry now syncs successfully and is durable.
        self.assertTrue(write_finalization_ack(self.game_dir, intent["intent_id"], "j1"))
        ack = load_finalization_ack(self.game_dir)
        self.assertIsNotNone(ack)
        self.assertEqual(ack["worker_job_id"], "j1")
        self.assertEqual(ack["intent_id"], intent["intent_id"])

    def _unlink_bomb(self):
        real_unlink = os.unlink

        def _bomb(path, *a, **k):
            if str(path) == "finalization-done.json":
                raise OSError("ack rollback unlink EIO (injected)")
            return real_unlink(path, *a, **k)

        return _bomb

    def test_ack_dir_fsync_and_unlink_eio_never_suppresses(self):
        """Blocker 2 combined EIO at the actual writer seam: dir fsync
        fails AND rollback unlink fails, so the writer returns False
        yet the ack file remains visible. Discovery and dispatch must
        NOT treat it as durable until a later directory sync succeeds."""
        from core.omega_resume import (
            build_resume_game_data,
            inspect_omega_job,
            load_durable_finalization_ack,
            load_finalization_ack,
            write_finalization_ack,
        )
        from core.tasks.omega_download_task import OmegaDownloadTask

        _gd, intent = self._bound_install()
        bomb_fsync = self._dir_fsync_bomb()
        bomb_unlink = self._unlink_bomb()
        with patch("os.fsync", bomb_fsync), patch("os.unlink", bomb_unlink):
            ack_ok = write_finalization_ack(self.game_dir, intent["intent_id"], "j1")
            self.assertFalse(ack_ok, "writer must refuse when dir sync fails")
            # Visible but nondurable: raw read sees it, durable read does not.
            self.assertIsNotNone(load_finalization_ack(self.game_dir))
            self.assertIsNone(load_durable_finalization_ack(self.game_dir))
            # Discovery still offers the attempt (not suppressed).
            job = inspect_omega_job(
                str(self.game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
            self.assertIsNotNone(job)
            self.assertTrue(job.finalization_only)
            # Dispatch validation likewise does not treat it as acked.
            gd2, _sel, _dest = build_resume_game_data(job)
            self.assertIsNone(OmegaDownloadTask()._validate_resume_binding(gd2))

        # Directory sync recovered: the same visible ack is now durable
        # and safely suppresses both discovery and dispatch.
        ack = load_durable_finalization_ack(self.game_dir)
        self.assertIsNotNone(ack)
        self.assertEqual(ack["worker_job_id"], "j1")
        self.assertIsNone(
            inspect_omega_job(
                str(self.game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        )
        gd2, _sel, _dest = build_resume_game_data(job)
        err = OmegaDownloadTask()._validate_resume_binding(gd2)
        self.assertIsNotNone(err)
        self.assertIn("already finalized", err)

    def test_production_completion_dir_fsync_and_unlink_eio(self):
        """Blocker 2 at the production seam: combined dir-fsync +
        rollback-unlink EIO during the queued finalizer's ack leaves
        the job failed/unpublished with marker retained, and discovery
        still offers recovery until directory sync recovers."""
        from core.omega_resume import (
            inspect_omega_job,
            load_finalization_ack,
            load_pending_finalization,
        )

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("os.fsync", self._dir_fsync_bomb()), \
             patch("os.unlink", self._unlink_bomb()), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)
            self._assert_failed_no_publish(dummy, mw, gm_existing)
            self.assertGreaterEqual(len(self.rec["ack"]), 1)
            self.assertIsNotNone(
                load_finalization_ack(self.game_dir),
                "ack file remains visible after failed rollback unlink",
            )
            self.assertIsNotNone(load_pending_finalization(self.game_dir))
            # Still discoverable while directory sync keeps failing.
            job = inspect_omega_job(
                str(self.game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
            self.assertIsNotNone(job)
            self.assertTrue(job.finalization_only)

        # Sync recovered: suppression is now safe and effective.
        self.assertIsNone(
            inspect_omega_job(
                str(self.game_dir),
                key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
            )
        )

    def _build_legacy_case(self, *, with_loose, tag=""):
        from core.omega_resume import (
            build_install_intent,
            build_resume_game_data,
            inspect_omega_job,
            write_install_intent,
            write_pending_finalization,
        )

        root = self.tmp / f"legacy-{with_loose}{tag}"
        lib = root / "lib"
        game_dir = lib / "steamapps" / "common" / "LegacyGame"
        omega = game_dir / ".omega"
        omega.mkdir(parents=True)
        (lib / "depotcache").mkdir(parents=True, exist_ok=True)
        spec = {
            "schema_version": 1,
            "status": "completed",
            "saved_unix": 1700000000,
            "job_id": "j-legacy",
            "request": {
                "app_id": 480,
                "depots": [
                    {"depot_id": 481, "manifest_id": 111, "manifest_path": "", "key_hex": ""},
                    {"depot_id": 482, "manifest_id": 222, "manifest_path": "", "key_hex": ""},
                ],
                "output_dir": str(game_dir),
                "verify": False,
                "filelist": None,
                "proxy_present": False,
                "proxy_required": False,
            },
            "key_fingerprints": {},
            # Legacy spec: NO embedded intent.
        }
        (omega / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        frames = b"".join([
            _pack_journal_frame({"kind": "job_started", "job_id": "j-legacy"}),
            _pack_journal_frame({"kind": "depot_completed", "job_id": "j-legacy", "depot_id": 481, "manifest_id": 111}),
            _pack_journal_frame({"kind": "depot_completed", "job_id": "j-legacy", "depot_id": 482, "manifest_id": 222}),
            _pack_journal_frame({"kind": "job_finished", "job_id": "j-legacy"}),
        ])
        (omega / "journal.log").write_bytes(frames)
        write_pending_finalization(
            game_dir,
            {
                "appid": "480",
                "game_name": "Legacy Game",
                "installdir": "LegacyGame",
                "selected_depots_list": ["481", "482"],
                "manifests": {"481": "111", "482": "222"},
            },
            None,
            worker_job_id="j-legacy",
        )
        if with_loose:
            stale = build_install_intent(
                {"appid": "480", "game_name": "Legacy Game", "installdir": "LegacyGame",
                 "buildid": "888", "branch": "public"},
                ["481", "482"],
                manifests={"481": "111", "482": "222"},
            )
            write_install_intent(game_dir, dict(stale, worker_job_id="j-old"))

        job = inspect_omega_job(
            str(game_dir),
            key_lookup=lambda _a: {"481": "ab" * 32, "482": "ab" * 32},
        )
        self.assertIsNotNone(job)
        self.assertTrue(job.finalization_only)
        self.assertIsNone(job.install_intent)
        gd, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, [])
        self.assertNotIn("_omega_install_intent", gd)
        # Legacy snapshot from the pending marker is preserved.
        self.assertEqual(gd.get("_omega_marker_desired_depots"), ["481", "482"])
        return lib, game_dir, gd

    def _legacy_finalization_case(self, *, with_loose):
        from core.tasks.omega_download_task import OmegaDownloadTask

        lib, game_dir, gd = self._build_legacy_case(with_loose=with_loose)

        # Production dispatch: validation + finalization-only shortcut
        # must not promote the stale loose intent into the payload.
        task = OmegaDownloadTask()
        events = {"completed": 0, "error": []}
        task.completed.connect(lambda: events.__setitem__("completed", events["completed"] + 1))
        task.error.connect(lambda e: events["error"].append(e))
        task.run(gd, [], str(lib))
        self.assertEqual(events["completed"], 1, events["error"])
        self.assertEqual(events["error"], [])
        self.assertNotIn("_omega_install_intent", gd)

        # Production finalizer: job-only (legacy) ack, same outcome
        # with or without the stale loose sidecar.
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)
        self.assertFalse(dummy._failed_at_finish)
        from core.omega_resume import load_finalization_ack, load_pending_finalization

        ack = load_finalization_ack(game_dir)
        self.assertIsNotNone(ack)
        self.assertIsNone(ack["intent_id"], "legacy specs ack by job id alone")
        self.assertEqual(ack["worker_job_id"], "j-legacy")
        self.assertIsNone(load_pending_finalization(game_dir))
        return ack

    def test_legacy_finalization_dispatch_ignores_stale_loose_intent(self):
        """Blocker 1: legacy pending (no intent) + same-scope OLD loose
        intent on disk. Discovery offers the legacy snapshot; dispatch
        must not promote the stale intent, and finalize/ack succeed
        job-only exactly as without the stale file."""
        ack_with = self._legacy_finalization_case(with_loose=True)
        ack_without = self._legacy_finalization_case(with_loose=False)
        self.assertEqual(ack_with, ack_without)

    def test_dispatch_rejects_payload_intent_without_embedded_spec(self):
        """Blocker 1 negative: a queued payload carrying a loose/marker
        intent against a legacy (unembedded) spec fails dispatch
        validation before any launch/finalization."""
        from core.omega_resume import build_install_intent
        from core.tasks.omega_download_task import OmegaDownloadTask

        # Validate a queued payload whose intent identity does not
        # match the embedded spec intent (same fail-closed surface as
        # unbound loose-intent dispatch against a legacy spec).
        gd = {
            "appid": "480",
            "from_omega_resume": True,
            "_omega_resume_output_dir": str(self.game_dir),
            "_omega_resume_job_id": "j1",
            "_omega_finalization_only": True,
            "_omega_install_intent": build_install_intent(
                {"appid": "480"}, ["481", "482"], manifests={"481": "111", "482": "222"}
            ),
        }
        # Bound fixture spec embeds an intent with a different id than
        # this fresh payload intent -> identity mismatch refusal (the
        # same fail-closed surface as unbound loose intent dispatch).
        self._bound_install()
        err = OmegaDownloadTask()._validate_resume_binding(gd)
        self.assertIsNotNone(err)
        self.assertIn("no longer matches", err)

    def test_legacy_job_only_ack_refused_at_dispatch(self):
        """Reviewer repro 1a: legacy (job-only) ack already on disk
        BEFORE dispatch must refuse the queued retry -- no completed
        signal, even though the modern embedded-intent check never
        applied to legacy acks."""
        from core.omega_resume import write_finalization_ack
        from core.tasks.omega_download_task import OmegaDownloadTask

        _lib, game_dir, gd = self._build_legacy_case(with_loose=False, tag="-ackfirst")
        self.assertTrue(write_finalization_ack(game_dir, None, "j-legacy"))

        task = OmegaDownloadTask()
        events = {"completed": 0, "error": []}
        task.completed.connect(lambda: events.__setitem__("completed", events["completed"] + 1))
        task.error.connect(lambda e: events["error"].append(e))
        task.run(gd, [], str(_lib))
        self.assertEqual(events["completed"], 0)
        self.assertEqual(len(events["error"]), 1)
        self.assertIn("already finalized", str(events["error"][0]))

    def test_legacy_ack_after_dispatch_refused_by_finalizer_zero_io(self):
        """Reviewer repro 1b: ack lands AFTER dispatch but BEFORE the
        queued finalizer runs (racing finalizer). The finalizer must
        repeat the already-acked check under its lease and refuse
        with zero writes -- no steps, no DB, no counter/status."""
        from core.omega_resume import (
            load_finalization_ack,
            load_pending_finalization,
            write_finalization_ack,
        )
        from core.tasks.omega_download_task import OmegaDownloadTask

        lib, game_dir, gd = self._build_legacy_case(with_loose=False, tag="-ackrace")
        task = OmegaDownloadTask()
        events = {"completed": 0, "error": []}
        task.completed.connect(lambda: events.__setitem__("completed", events["completed"] + 1))
        task.error.connect(lambda e: events["error"].append(e))
        task.run(gd, [], str(lib))
        self.assertEqual(events["completed"], 1, events["error"])

        # Racing finalizer acks first (job-only legacy ack).
        self.assertTrue(write_finalization_ack(game_dir, None, "j-legacy"))

        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self._assert_zero_side_effects()
        self.assertIn("already finalized", str(dummy._finalize_error or ""))
        ack = load_finalization_ack(game_dir)
        self.assertEqual(ack, {"intent_id": None, "worker_job_id": "j-legacy"})
        self.assertIsNotNone(load_pending_finalization(game_dir))

    def test_durable_ack_read_and_fsync_same_pinned_descriptor(self):
        """Reviewer repro 2: read and directory fsync must use ONE
        pinned descriptor. Replacing .omega between read and sync
        must not let the replacement directory's sync validate the
        ack read from the original directory (fsync inode proof)."""
        import stat as _stat

        from core.omega_resume import load_durable_finalization_ack, write_finalization_ack

        _gd, intent = self._bound_install()
        self.assertTrue(write_finalization_ack(self.game_dir, intent["intent_id"], "j1"))
        omega_dir = self.game_dir / ".omega"
        orig_ino = omega_dir.stat().st_ino
        real_fsync = os.fsync
        seen = {}

        def _swap_then_fsync(fd):
            try:
                is_dir = _stat.S_ISDIR(os.fstat(fd).st_mode)
            except OSError:
                is_dir = False
            if is_dir and "ino" not in seen:
                seen["ino"] = os.fstat(fd).st_ino
                # Attacker swap between read and sync: move the real
                # .omega aside, install a replacement with a foreign ack.
                moved = self.game_dir / ".omega-moved"
                omega_dir.rename(moved)
                omega_dir.mkdir()
                (omega_dir / "finalization-done.json").write_text(
                    json.dumps({"intent_id": "evil", "worker_job_id": "evil"}),
                    encoding="utf-8",
                )
            return real_fsync(fd)

        with patch("os.fsync", _swap_then_fsync):
            ack = load_durable_finalization_ack(self.game_dir)
        # The ack returned (and synced) is the ORIGINAL directory's,
        # proven by fsync inode identity -- never the replacement's.
        self.assertEqual(seen.get("ino"), orig_ino)
        self.assertIsNotNone(ack)
        self.assertEqual(ack["worker_job_id"], "j1")
        self.assertEqual(ack["intent_id"], intent["intent_id"])

    def test_production_completion_dir_fsync_eio_no_publish(self):
        """Blocker 1 at the production seam: dir-only EIO during the
        ack fails the queued finalizer -- no publication, marker and
        intent retained, no ack left visible."""
        from core.omega_resume import (
            load_finalization_ack,
            load_install_intent,
            load_pending_finalization,
        )

        gd, _intent = self._bound_install()
        mw, gm_existing = self._main_window()
        dummy = self._make_dummy(gd, mw)
        with patch.object(self.db_manager_cls, "upsert_app_info", self._db_wrapper(dummy)), \
             patch("core.omega_resume.write_finalization_ack", self._ack_wrapper(dummy, mode="real")), \
             patch("os.fsync", self._dir_fsync_bomb()), \
             patch("utils.manifest_resolver.restore_all_game_symlinks", self._symlink_wrapper()):
            self._drive_production(dummy)

        self._assert_failed_no_publish(dummy, mw, gm_existing)
        self.assertEqual(len(self.rec["db"]), 1)
        self.assertGreaterEqual(len(self.rec["ack"]), 1)
        self.assertIsNone(load_finalization_ack(self.game_dir))
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNotNone(load_install_intent(self.game_dir))
        self.assertEqual(self.rec["shortcut"], 0)
        self.assertEqual(self.rec["steamless"], 0)

    def test_unpinned_verify_with_manifest_overrides_never_writes_acf(self):
        """Standards S1: verify populates manifest_overrides without pinning;
        under ACF-independent mode an unpinned verify must not fall through
        to the fallback ACF writer."""
        from managers.finalize.post_install import PostInstallMixin

        gd, _intent = self._bound_install(
            with_omega=False,
            intent_updates={"pin_build": False},
        )
        gd["job_type"] = "verify"
        gd["pin_build"] = False
        gd["is_rollback"] = False
        gd["manifest_overrides"] = {"481": "111", "482": "222"}
        mw, _gm = self._main_window()
        dummy = self._make_dummy(gd, mw, stub_platform=False)
        with patch("utils.slssteam_integration._experimental_mode_enabled", return_value=True), \
             patch("utils.slssteam_integration.is_sls_filewatcher_dead", return_value=False), \
             patch("utils.slssteam_integration._is_slssteam_available", return_value=True), \
             patch("utils.slssteam_integration.install_via_sls") as sls_install, \
             patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False):
            ok = PostInstallMixin._create_acf_file(dummy, size_on_disk=200)
        self.assertTrue(ok)
        sls_install.assert_not_called()
        self.assertFalse(
            (self.lib / "steamapps" / "appmanifest_480.acf").exists(),
            "unpinned verify must never write an ACF under ACF-independent mode",
        )

    def test_required_dlc_registration_not_skipped_when_disabled_or_sls_mode(self):
        """Standards S2: required SLS/DLC entitlement registration must not be
        silently skipped when config_enabled=False, and dependent SLSsteam
        library_mode must require entitlement sync."""
        from managers.finalize.post_install import PostInstallMixin

        gd_dlc, _intent = self._bound_install(
            with_omega=False,
            intent_updates={"is_dlc_only": True},
        )
        mw, _gm = self._main_window()
        dummy_disabled = self._make_dummy(gd_dlc, mw, stub_platform=False)
        with patch("managers.finalize.post_install.sys.platform", "linux"), \
             patch.object(dummy_disabled, "_set_linux_binary_permissions"):
            with self.assertRaises(RuntimeError):
                PostInstallMixin._finalize_platform_specifics(
                    dummy_disabled, config_enabled=False
                )

        # Dependent SLSsteam mode (library_mode=True, experimental=False)
        # still requires SLS entitlement registration (including DLCs).
        gd_lib, _ = self._bound_install(
            with_omega=False,
            intent_updates={"is_dlc_only": False},
        )
        dummy_lib = self._make_dummy(gd_lib, mw, stub_platform=False)
        with patch("utils.slssteam_integration._experimental_mode_enabled", return_value=False), \
             patch("managers.finalize.post_install.is_slssteam_mode_enabled", return_value=True), \
             patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False):
            self.assertTrue(PostInstallMixin._sls_entitlement_required(dummy_lib))


if __name__ == "__main__":
    unittest.main(verbosity=2)
