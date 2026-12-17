#!/usr/bin/env python3
"""Regression test suite for decomposed GameManager and its mixins."""

import os
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure src/ is on PYTHONPATH
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt6.QtCore import QCoreApplication

# Ensure QCoreApplication exists for QObject tests
_app = QCoreApplication.instance() or QCoreApplication([])

from managers.game_manager import GameManager, UPDATE_STATUS as GM_UPDATE_STATUS
from managers.game_manager_mixins import (
    GameManagerScanningMixin,
    GameManagerUpdatesMixin,
    GameManagerUninstallMixin,
    GameManagerConfigSyncMixin,
    UPDATE_STATUS as MIXIN_UPDATE_STATUS,
)
from core.tasks.process_zip_task import ProcessZipTask


class TestGameManagerMixins(unittest.TestCase):
    def setUp(self):
        self.gm = GameManager()

    def test_01_composition_and_mro(self):
        """GameManager inherits from QObject and all 4 domain mixins."""
        self.assertTrue(issubclass(GameManager, GameManagerScanningMixin))
        self.assertTrue(issubclass(GameManager, GameManagerUpdatesMixin))
        self.assertTrue(issubclass(GameManager, GameManagerUninstallMixin))
        self.assertTrue(issubclass(GameManager, GameManagerConfigSyncMixin))
        self.assertIsInstance(self.gm, GameManager)

    def test_02_update_status_constants(self):
        """UPDATE_STATUS constants match and are exported from both modules."""
        self.assertEqual(GM_UPDATE_STATUS, MIXIN_UPDATE_STATUS)
        self.assertEqual(GM_UPDATE_STATUS["UPDATE_AVAILABLE"], "update_available")
        self.assertEqual(GM_UPDATE_STATUS["UP_TO_DATE"], "up_to_date")
        self.assertEqual(GM_UPDATE_STATUS["CANNOT_DETERMINE"], "cannot_determine")
        self.assertEqual(GM_UPDATE_STATUS["CHECKING"], "checking")
        self.assertEqual(GM_UPDATE_STATUS["AT0M"], "at0m")

    def test_03_main_window_weakref_cycle_prevention(self):
        """MainWindow setter uses weakref to prevent circular reference memory leaks."""
        class MockMainWindow:
            pass

        mw = MockMainWindow()
        self.gm.main_window = mw
        self.assertIs(self.gm.main_window, mw)

        del mw
        self.assertIsNone(self.gm.main_window)

    def test_04_backward_compatible_module_exports(self):
        """Legacy helpers and symbols are cleanly re-exported from managers.game_manager."""
        import managers.game_manager as gm_mod

        self.assertTrue(hasattr(gm_mod, "get_steam_libraries"))
        self.assertTrue(hasattr(gm_mod, "get_library_index"))
        self.assertTrue(hasattr(gm_mod, "find_steam_install"))
        self.assertTrue(hasattr(gm_mod, "get_user_config_path"))
        self.assertTrue(hasattr(gm_mod, "load_selected_dlcs"))
        self.assertTrue(hasattr(gm_mod, "persist_selected_dlcs"))
        self.assertTrue(hasattr(gm_mod, "UPDATE_STATUS"))
        self.assertTrue(hasattr(gm_mod, "os"))

    def test_05_single_at0m_check_deduplication(self):
        """Duplicate simultaneous AT0-M checks for the same appid are discarded."""
        self.assertFalse(hasattr(self.gm, "_single_at0m_checks") and "12345" in self.gm._single_at0m_checks)

        # Mock game data
        game_data = {"appid": "12345", "is_atom": True, "source": "at0-m", "game_name": "Test AT0M Game"}
        self.gm.games = [game_data]
        self.gm._games_by_appid = {"12345": game_data}

        with patch("threading.Thread") as mock_thread_cls:
            mock_thread_inst = MagicMock()
            mock_thread_cls.return_value = mock_thread_inst

            # First check initiates and spawns thread
            self.gm.check_single_game_update("12345")
            self.assertEqual(mock_thread_cls.call_count, 1)
            self.assertIn("12345", self.gm._single_at0m_checks)

            # Second call while in-flight is discarded
            self.gm.check_single_game_update("12345")
            self.assertEqual(mock_thread_cls.call_count, 1)

            # Once check finishes, discarded from in-flight set
            self.gm._single_at0m_checks.discard("12345")
            self.assertNotIn("12345", self.gm._single_at0m_checks)

    def test_06_scrub_dlc_only_base_appid_validation(self):
        """Non-numeric or empty appids are safely ignored without config access."""
        with patch("utils.yaml_config_manager.get_user_config_path") as mock_get_cfg:
            self.gm._scrub_dlc_only_base_appid("")
            self.gm._scrub_dlc_only_base_appid("unknown")
            self.gm._scrub_dlc_only_base_appid("0")
            self.gm._scrub_dlc_only_base_appid(None)
            self.assertEqual(mock_get_cfg.call_count, 0)

    def test_07_cancel_scan_cleans_pending_and_threads(self):
        """cancel_scan clears pending calculations and resets active flag."""
        self.gm.is_scanning = True
        self.gm._pending_size_calculations = [("123", "/path/to/game")]
        self.gm.cancel_scan()
        self.assertFalse(self.gm.is_scanning)
        self.assertEqual(self.gm._pending_size_calculations, [])

    def test_08_single_check_unregister_accepts_worker_finished_payload(self):
        """worker.finished emits the task result; _unregister must accept it."""
        runner = MagicMock()
        worker = MagicMock()
        unregister = self.gm._register_single_check_runner(
            runner, worker=worker, timeout_ms=0
        )
        self.assertIn(runner, self.gm._single_check_runners)

        finished_slot = worker.finished.connect.call_args[0][0]
        finished_slot({"result": "payload"})  # must not raise TypeError
        self.assertNotIn(runner, self.gm._single_check_runners)

        # Idempotent: repeat signal deliveries and direct calls are no-ops.
        finished_slot("again")
        unregister()
        unregister(object())
        self.assertNotIn(runner, self.gm._single_check_runners)

    def _capture_status_emits(self):
        emitted = []
        self.gm.game_update_status_changed.connect(
            lambda appid, status: emitted.append((appid, status)))
        return emitted

    def _setup_game(self, appid="12345", status="up_to_date", **extra):
        game = {"appid": appid, "name": "Test Game", "update_status": status}
        game.update(extra)
        self.gm.games = [game]
        self.gm._games_by_appid = {appid: game}
        return game

    def _mock_settings_for_cache(self):
        self.gm.settings = MagicMock()
        self.gm.settings.value.return_value = ""

    def _start_single_check(self):
        """Drive check_single_game_update with mocked task/runner.

        Returns the slots connected on the mock task plus the mock cache
        instance; patches stay active until test cleanup.
        """
        captured = {}
        cache_patch = patch("managers.game_manager_mixins.updates.get_update_cache")
        cache_mock = cache_patch.start()
        self.addCleanup(cache_patch.stop)
        settings_patch = patch("managers.game_manager_mixins.updates.get_settings")
        mock_get_settings = settings_patch.start()
        self.addCleanup(settings_patch.stop)
        mock_get_settings.return_value.value.return_value = False
        task_patch = patch("core.tasks.manifest_check_task.ManifestCheckTask")
        task_cls = task_patch.start()
        self.addCleanup(task_patch.stop)
        runner_patch = patch("managers.game_manager_mixins.updates.TaskRunner")
        runner_patch.start()
        self.addCleanup(runner_patch.stop)
        task = task_cls.return_value
        task.game_update_checked.connect.side_effect = (
            lambda slot: captured.__setitem__("checked", slot))
        task.completed.connect.side_effect = (
            lambda slot: captured.__setitem__("done", slot))
        task.error.connect.side_effect = (
            lambda slot: captured.__setitem__("error", slot))
        self.gm.check_single_game_update("12345")
        return captured, cache_mock.return_value

    def test_09_checking_to_up_to_date_emits(self):
        """Leaving 'checking' into up_to_date emits even when prior matches."""
        game = self._setup_game(status="checking")
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache"):
            self.gm._on_game_update_checked("12345", "up_to_date")
        self.assertEqual(emitted, [("12345", "up_to_date")])
        self.assertEqual(game["update_status"], "up_to_date")
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_unpin_check_emits_even_if_shared_game_already_has_result(self):
        self._setup_game(status="update_available")
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache"):
            self.gm._on_game_update_checked("12345", "update_available")
        self.assertEqual(emitted, [("12345", "update_available")])

    def test_10_checking_to_update_available_emits(self):
        """checking -> update_available emits and clears the fresh-manifest flag."""
        game = self._setup_game(status="checking")
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache"):
            self.gm._on_game_update_checked("12345", "update_available", 12345)
        self.assertEqual(emitted, [("12345", "update_available")])
        self.assertEqual(game["update_status"], "update_available")
        self.assertEqual(game.get("update_size_estimate"), 12345)
        self.assertNotIn("12345", self.gm._pre_check_status)
        self.gm.settings.setValue.assert_called_once_with(
            "manifest_is_fresh/12345", False)
        self.gm.settings.remove.assert_called_once_with(
            "manifest_is_fresh_branch/12345")

    def test_11_cannot_determine_restores_pre_update_available(self):
        """cannot_determine after a pre-check of update_available restores it."""
        game = self._setup_game(
            status="checking", update_size_estimate=999)
        self.gm._pre_check_status = {"12345": "update_available"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache") as cache_mock:
            self.gm._on_game_update_checked("12345", "cannot_determine")
            cache_mock.return_value.set_status.assert_not_called()
        self.assertEqual(emitted, [("12345", "update_available")])
        self.assertEqual(game["update_status"], "update_available")
        self.assertNotIn("update_size_estimate", game)
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_12_done_without_result_restores_pre_update_available(self):
        """Single-task completion with no result restores update_available."""
        game = self._setup_game(status="update_available")
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        captured, cache = self._start_single_check()
        self.assertEqual(game["update_status"], "checking")
        self.assertEqual(self.gm._pre_check_status, {"12345": "update_available"})
        captured["done"]()
        self.assertEqual(game["update_status"], "update_available")
        self.assertEqual(emitted, [
            ("12345", "checking"), ("12345", "update_available")])
        self.assertEqual(cache.set_status.call_args[0][:2],
                         ("12345", "update_available"))
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_13_done_without_result_restores_cannot_determine(self):
        """Single-task completion with no result and no prior update restores cannot_determine."""
        game = self._setup_game(status="up_to_date", update_size_estimate=555)
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        captured, cache = self._start_single_check()
        captured["done"]()
        self.assertEqual(game["update_status"], "cannot_determine")
        self.assertNotIn("update_size_estimate", game)
        self.assertEqual(emitted, [
            ("12345", "checking"), ("12345", "cannot_determine")])
        self.assertEqual(cache.set_status.call_args[0][:2],
                         ("12345", "cannot_determine"))
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_14_done_after_result_does_not_restore(self):
        """A delivered result is final: completion afterwards changes nothing."""
        game = self._setup_game(status="up_to_date")
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        captured, _cache = self._start_single_check()
        captured["checked"]("12345", "up_to_date")
        captured["done"]()
        self.assertEqual(game["update_status"], "up_to_date")
        self.assertEqual(emitted, [
            ("12345", "checking"), ("12345", "up_to_date")])

    def test_15_error_without_result_restores_cannot_determine(self):
        """Single-task error with no result restores cannot_determine and emits."""
        game = self._setup_game(status="up_to_date")
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        captured, _cache = self._start_single_check()
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            error_info = sys.exc_info()
        captured["error"](error_info)
        self.assertEqual(game["update_status"], "cannot_determine")
        self.assertEqual(emitted, [
            ("12345", "checking"), ("12345", "cannot_determine")])
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_16_batch_append_stores_pre_and_result_clears_stale(self):
        """Batch-append stores the pre-check status; its result clears it."""
        game = self._setup_game(status="update_available")
        self.gm.manifest_check_task = MagicMock()
        self.gm.manifest_check_runner = MagicMock()
        self.gm._games_to_check = []
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_settings") as mock_gs:
            mock_gs.return_value.value.return_value = False
            self.gm.check_single_game_update("12345")
            self.assertEqual(game["update_status"], "checking")
            self.assertEqual(
                self.gm._pre_check_status, {"12345": "update_available"})
            self.assertEqual(self.gm._games_to_check, [game])
            with patch("managers.game_manager_mixins.updates.get_update_cache"):
                self.gm._on_game_update_checked("12345", "up_to_date")
            self.assertNotIn("12345", self.gm._pre_check_status)
            self.assertEqual(emitted, [
                ("12345", "checking"), ("12345", "up_to_date")])
            # A repeat batch append stores a fresh pre-check, no duplicate.
            self.gm.check_single_game_update("12345")
            self.assertEqual(self.gm._games_to_check, [game])
            self.assertEqual(
                self.gm._pre_check_status, {"12345": "up_to_date"})

    def test_17_at0m_result_pops_pre_check_status(self):
        """An AT0-M single-check result clears the stored pre-check status."""
        game = self._setup_game(
            status="checking", is_atom=True, source="at0-m")
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        with patch("utils.game_modes.is_accela_managed", return_value=False):
            self.gm._on_at0m_game_checked("12345", "at0m", {})
        self.assertNotIn("12345", self.gm._pre_check_status)
        self.assertEqual(emitted, [("12345", "at0m")])
        self.assertEqual(game["update_status"], "at0m")

    def _register_with_fake_timer(self, appid="12345"):
        """Register a single-check runner with a fake QTimer; return its timer.

        Fire the timeout via ``timer.timeout.slot()``. The QTimer patch
        stays active until test cleanup.
        """
        timers = []

        class _FakeSignal:
            def __init__(self):
                self.slot = None

            def connect(self, slot):
                self.slot = slot

        class _FakeTimer:
            def __init__(self, *args, **kwargs):
                self.timeout = _FakeSignal()
                self.interval = None
                timers.append(self)

            def setSingleShot(self, value):
                pass

            def start(self, ms):
                self.interval = ms

            def stop(self):
                pass

            def deleteLater(self):
                pass

        timer_patch = patch(
            "managers.game_manager_mixins.updates.QTimer", _FakeTimer)
        timer_patch.start()
        self.addCleanup(timer_patch.stop)
        runner = MagicMock()
        self.gm._register_single_check_runner(runner, appid=appid)
        return timers[-1], runner

    def test_18_timeout_restores_pre_update_available(self):
        """Timeout with no result restores update_available for that appid only."""
        game = self._setup_game(status="checking")
        other = {"appid": "67890", "name": "Other Game",
                 "update_status": "checking"}
        self.gm.games.append(other)
        self.gm._games_by_appid["67890"] = other
        self.gm._pre_check_status = {
            "12345": "update_available", "67890": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache") as cache_mock:
            timer, runner = self._register_with_fake_timer("12345")
            _other_timer, other_runner = self._register_with_fake_timer("67890")
            self.assertIn(runner, self.gm._single_check_runners)
            timer.timeout.slot()
            self.assertEqual(
                cache_mock.return_value.set_status.call_args[0][:2],
                ("12345", "update_available"))
        self.assertEqual(game["update_status"], "update_available")
        self.assertEqual(emitted, [("12345", "update_available")])
        self.assertNotIn("12345", self.gm._pre_check_status)
        self.assertNotIn(runner, self.gm._single_check_runners)
        # The other in-flight check is untouched.
        self.assertEqual(other["update_status"], "checking")
        self.assertIn(other_runner, self.gm._single_check_runners)
        self.assertEqual(self.gm._pre_check_status.get("67890"), "up_to_date")

    def test_19_timeout_without_result_restores_cannot_determine(self):
        """Timeout with no result and no prior update restores cannot_determine."""
        game = self._setup_game(
            status="checking", update_size_estimate=555)
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache") as cache_mock:
            timer, _runner = self._register_with_fake_timer("12345")
            timer.timeout.slot()
            self.assertEqual(
                cache_mock.return_value.set_status.call_args[0][:2],
                ("12345", "cannot_determine"))
        self.assertEqual(game["update_status"], "cannot_determine")
        self.assertNotIn("update_size_estimate", game)
        self.assertEqual(emitted, [("12345", "cannot_determine")])
        self.assertNotIn("12345", self.gm._pre_check_status)

    def test_20_timeout_after_result_is_noop(self):
        """A result delivered before the timeout makes the timeout a no-op."""
        game = self._setup_game(status="checking")
        self.gm._pre_check_status = {"12345": "up_to_date"}
        emitted = self._capture_status_emits()
        self._mock_settings_for_cache()
        with patch("managers.game_manager_mixins.updates.get_update_cache") as cache_mock:
            timer, runner = self._register_with_fake_timer("12345")
            self.gm._on_game_update_checked("12345", "up_to_date")
            cache_calls = cache_mock.return_value.set_status.call_count
            emitted_before = list(emitted)
            timer.timeout.slot()
            self.assertEqual(
                cache_mock.return_value.set_status.call_count, cache_calls)
        self.assertEqual(game["update_status"], "up_to_date")
        self.assertEqual(emitted, emitted_before)
        self.assertNotIn("12345", self.gm._pre_check_status)
        self.assertNotIn(runner, self.gm._single_check_runners)


class TestProcessZipBranchSelection(unittest.TestCase):
    """Offline branch precedence for ProcessZipTask (no network, no DB)."""

    _KEY = "a1b2c3d4e5f6a7b8" * 4
    _SECRET = "f" * 64
    _ZIP_GIDS = {"4242": "100", "10": "999", "11": "555"}
    _OTHER_GIDS = {"4242": "101", "10": "998", "11": "554"}

    def _run_bundle(self, *, branch_gids, metadata=None, selected="public",
                    branches=None, extra_api_depots=None):
        lua_lines = [f'addappid(4242, 1, "{self._KEY}") -- Test Game\n']
        lua_lines += [
            f'addappid({did}, 1, "{self._KEY}")\n' for did in ("10", "11")
        ]
        lua_lines += [
            f'setManifestid({did}, "{gid}")\n'
            for did, gid in self._ZIP_GIDS.items()
        ]
        api_depots = {}
        for did in ("4242", "10", "11"):
            manifests = {
                branch: {"gid": gids[did], "size": "10"}
                for branch, gids in branch_gids.items()
                if did in gids
            }
            depot = {
                "name": "Test Game" if did == "4242" else f"Depot {did} Content",
                "manifests": manifests,
            }
            if extra_api_depots and did in extra_api_depots:
                depot.update(extra_api_depots[did])
            api_depots[did] = depot
        api_data = {
            "name": "Test Game",
            "installdir": "Game",
            "buildid": "777",
            "depots": api_depots,
            "branches": branches or {},
        }

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "4242.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("4242.lua", "".join(lua_lines))
            settings = MagicMock()
            settings.value.return_value = False
            with ExitStack() as stack:
                stack.enter_context(patch(
                    "core.tasks.process_zip_task.get_base_path",
                    return_value=base))
                stack.enter_context(patch(
                    "core.tasks.process_zip_task.get_settings",
                    return_value=settings))
                stack.enter_context(patch(
                    "core.tasks.process_zip_task.parse_depots_ini",
                    return_value={}))
                stack.enter_context(patch(
                    "core.tasks.process_zip_task.DepotKeyManager", None))
                stack.enter_context(patch.object(
                    ProcessZipTask, "_extract_app_token", return_value=None))
                stack.enter_context(patch(
                    "tempfile.gettempdir", return_value=tmp))
                stack.enter_context(patch(
                    "core.steam_api.get_depot_info_from_api",
                    return_value=api_data))
                stack.enter_context(patch(
                    "core.steam_api.resolve_unresolved_depot_names",
                    return_value={}))
                stack.enter_context(patch(
                    "core.steam_api.find_branch_for_buildid",
                    return_value="public"))
                stack.enter_context(patch(
                    "core.morrenus_api.get_selected_branch",
                    return_value=selected))
                stack.enter_context(patch(
                    "core.morrenus_api.generate_single_manifest",
                    return_value=(b"manifest-bytes", None)))
                steamdb_cls = stack.enter_context(patch(
                    "core.steamdb_scraper.SteamDBBuildsCache"))
                steamdb_cls.return_value.get_builds.return_value = []
                db_cls = stack.enter_context(patch(
                    "managers.db_manager.DatabaseManager"))
                db_cls.return_value.get_depot_enrichments.return_value = {}
                with self.assertLogs(
                    "core.tasks.process_zip_task", level="DEBUG"
                ) as cm:
                    result = ProcessZipTask().run(
                        str(bundle), dict(metadata or {})
                    )
        return result, "\n".join(cm.output)

    def test_tied_gid_counts_and_ratios_prefer_public(self):
        result, _logs = self._run_bundle(branch_gids={
            "public": dict(self._ZIP_GIDS),
            "experimental": dict(self._ZIP_GIDS),
        })
        self.assertEqual(result["branch"], "public")

    def test_nonpublic_tie_breaks_lexically(self):
        result, _logs = self._run_bundle(branch_gids={
            "public": dict(self._OTHER_GIDS),
            "alpha": dict(self._ZIP_GIDS),
            "zeta": dict(self._ZIP_GIDS),
        })
        self.assertEqual(result["branch"], "alpha")

    def test_unique_zip_autodetect_preserved_without_explicit_request(self):
        result, _logs = self._run_bundle(branch_gids={
            "public": dict(self._OTHER_GIDS),
            "experimental": dict(self._ZIP_GIDS),
        })
        self.assertEqual(result["branch"], "experimental")

    def test_explicit_public_beats_autodetect_and_keeps_safeguards(self):
        result, _logs = self._run_bundle(
            branch_gids={
                "public": dict(self._OTHER_GIDS),
                "experimental": dict(self._ZIP_GIDS),
            },
            metadata={"branch": "public", "is_rollback": True, "pin_build": True},
        )
        self.assertEqual(result["branch"], "public")
        self.assertTrue(result["_is_rollback"])
        self.assertTrue(result["pin_build"])

    def test_explicit_nonpublic_branch_buildid_applied(self):
        result, logs = self._run_bundle(
            branch_gids={
                "public": dict(self._ZIP_GIDS),
                "experimental": dict(self._ZIP_GIDS),
            },
            metadata={"branch": "experimental"},
            branches={"experimental": {"buildid": "888"}},
        )
        self.assertEqual(result["branch"], "experimental")
        self.assertIn("Updated buildid to branch build: 888", logs)

    def test_explicit_public_branch_buildid_applied(self):
        result, logs = self._run_bundle(
            branch_gids={
                "public": dict(self._ZIP_GIDS),
                "experimental": dict(self._ZIP_GIDS),
            },
            metadata={"branch": "public"},
            branches={"public": {"buildid": "999"}},
        )
        self.assertEqual(result["branch"], "public")
        self.assertEqual(result["buildid"], "999")
        self.assertIn("Updated buildid to branch build: 999", logs)

    def test_selected_nonpublic_preserved_over_autodetect(self):
        result, _logs = self._run_bundle(
            branch_gids={
                "public": dict(self._OTHER_GIDS),
                "experimental": dict(self._ZIP_GIDS),
                "beta": dict(self._OTHER_GIDS),
            },
            selected="beta",
        )
        self.assertEqual(result["branch"], "beta")

    def test_api_details_keys_never_logged(self):
        result, logs = self._run_bundle(
            branch_gids={
                "public": dict(self._ZIP_GIDS),
                "experimental": dict(self._ZIP_GIDS),
            },
            extra_api_depots={
                "10": {"key": self._SECRET, "decryption_key": self._SECRET}
            },
        )
        self.assertEqual(result["branch"], "public")
        self.assertNotIn(self._SECRET, logs)
        self.assertIn("Received API details for 3 depot(s)", logs)


if __name__ == "__main__":
    unittest.main()
