#!/usr/bin/env python3
"""Behavioural checks for the update-check stages.

An update check is two stages: the manifest check for normal games, then the
AT0-M / DLC check for plugin games. Three rules keep the stages from stepping
on each other and from holding the cycle open:

  * a finished AT0-M scan is reused for two minutes, so a manual refresh right
    behind the scheduled check does not repeat the whole scan,
  * AT0-M completion belongs to the cycle that started it; an older scan
    finishing late must not end a newer cycle (that used to drain the queued
    work in the middle of the new manifest check),
  * when the SteamCMD API is unreachable, three connection failures pause the
    requests for a few minutes instead of paying the connect timeout per game.

No network is used: SteamCMD responses and the scan thread are faked.

Run standalone:
    QT_QPA_PLATFORM=offscreen python3 scripts/test_update_check_stage.py
"""

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

import core.steam_api as steam_api  # noqa: E402
import managers.at0m_update_checker as at0m_module  # noqa: E402
from managers.at0m_update_checker import At0mUpdateChecker  # noqa: E402
from managers.game_manager_mixins.updates import GameManagerUpdatesMixin  # noqa: E402


class _Signal:
    """Records emits, so a stage can be checked without a real Qt object."""

    def __init__(self):
        self.emits = 0

    def emit(self, *args):
        self.emits += 1


class _FakeThread:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def start(self):
        pass


class TestScanReuse(unittest.TestCase):
    """check_all_games_async reports whether it started a scan."""

    def _checker(self):
        class _Checker:
            _is_checking = False
            _cancel_requested = False
            _last_scan_finished = 0.0

        return _Checker()

    def test_starts_a_scan_when_none_runs_and_none_is_fresh(self):
        checker = self._checker()
        with mock.patch.object(at0m_module.threading, "Thread", _FakeThread):
            self.assertIs(At0mUpdateChecker.check_all_games_async(checker), True)
        self.assertTrue(checker._is_checking)

    def test_returns_false_while_a_scan_is_running(self):
        checker = self._checker()
        checker._is_checking = True
        with mock.patch.object(at0m_module.threading, "Thread", _FakeThread):
            self.assertIs(At0mUpdateChecker.check_all_games_async(checker), False)

    def test_returns_false_when_the_last_scan_is_still_fresh(self):
        checker = self._checker()
        checker._last_scan_finished = time.time()
        with mock.patch.object(at0m_module.threading, "Thread", _FakeThread):
            self.assertIs(At0mUpdateChecker.check_all_games_async(checker), False)
        self.assertFalse(checker._is_checking)

    def test_a_scan_older_than_the_interval_is_not_reused(self):
        checker = self._checker()
        checker._last_scan_finished = (
            time.time() - at0m_module.MIN_RESCAN_INTERVAL_SECONDS - 1
        )
        with mock.patch.object(at0m_module.threading, "Thread", _FakeThread):
            self.assertIs(At0mUpdateChecker.check_all_games_async(checker), True)


class TestStageEpochs(unittest.TestCase):
    """A stage finishes only its own update cycle."""

    def _orch(self):
        class _Orch:
            pass

        orch = _Orch()
        orch.games = []
        orch.manifest_check_task = None
        orch.manifest_check_runner = None
        orch.main_window = None
        orch.parent = lambda: None
        orch._pending_at0m_check = None
        orch._update_checks_finished_emitted = False
        orch.all_updates_checked = _Signal()
        orch.update_check_started = _Signal()
        orch.update_checks_finished = _Signal()
        orch.game_update_status_changed = _Signal()
        orch.update_check_progress = _Signal()
        for name in (
            "_start_at0m_update_check",
            "_on_at0m_stage_finished",
            "_run_pending_at0m_check",
        ):
            setattr(orch, name, types.MethodType(getattr(GameManagerUpdatesMixin, name), orch))
        return orch

    def test_a_new_cycle_gets_a_new_epoch(self):
        orch = self._orch()
        GameManagerUpdatesMixin.check_game_updates_async(orch)
        first = orch._update_cycle_epoch
        GameManagerUpdatesMixin.check_game_updates_async(orch)
        self.assertEqual(orch._update_cycle_epoch, first + 1)

    def test_a_stale_stage_completion_does_not_end_the_new_cycle(self):
        orch = self._orch()
        GameManagerUpdatesMixin.check_game_updates_async(orch)
        before = orch.update_checks_finished.emits
        stage = orch._at0m_stage_epoch
        # A newer cycle started while the AT0-M scan of the old one was running.
        orch._update_cycle_epoch = stage + 1
        orch._update_checks_finished_emitted = False
        GameManagerUpdatesMixin._on_at0m_stage_finished(orch)
        self.assertEqual(orch.update_checks_finished.emits, before)
        self.assertFalse(orch._update_checks_finished_emitted)

    def test_the_owning_stage_finishes_the_cycle_once(self):
        orch = self._orch()
        GameManagerUpdatesMixin.check_game_updates_async(orch)
        self.assertEqual(orch.update_checks_finished.emits, 1)
        self.assertTrue(orch._update_checks_finished_emitted)
        GameManagerUpdatesMixin._on_at0m_stage_finished(orch)
        self.assertEqual(orch.update_checks_finished.emits, 1)


class TestSteamCmdBreaker(unittest.TestCase):
    """Repeated connection failures pause SteamCMD requests."""

    def setUp(self):
        self._reset()

    def tearDown(self):
        self._reset()

    @staticmethod
    def _reset():
        steam_api._STEAMCMD_FAILURE_STREAK = 0
        steam_api._STEAMCMD_DOWN_UNTIL = 0.0

    def _fail(self, appid: str):
        with mock.patch.object(steam_api.requests, "get",
                               side_effect=steam_api.requests.exceptions.ConnectionError("down")), \
                mock.patch.object(steam_api.time, "sleep"):
            return steam_api.fetch_steamcmd_info(appid)

    def test_repeated_connection_failures_open_the_breaker(self):
        # One fetch already spends two attempts (connect timeout twice), so the
        # second unreachable game is where the streak crosses the threshold.
        self.assertEqual(self._fail("1"), {})
        self.assertFalse(steam_api._steamcmd_breaker_open())
        self.assertEqual(self._fail("2"), {})
        self.assertTrue(steam_api._steamcmd_breaker_open())

    def test_an_open_breaker_skips_the_request(self):
        self._fail("1")
        self._fail("2")
        getter = mock.Mock()
        with mock.patch.object(steam_api.requests, "get", getter):
            self.assertEqual(steam_api.fetch_steamcmd_info("4"), {})
        getter.assert_not_called()

    def test_a_reachable_api_resets_the_streak(self):
        self._fail("1")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"status": "success", "data": {}}
        with mock.patch.object(steam_api.requests, "get", return_value=response):
            steam_api.fetch_steamcmd_info("3")
        self.assertFalse(steam_api._steamcmd_breaker_open())
        self.assertEqual(steam_api._STEAMCMD_FAILURE_STREAK, 0)
        self._fail("2")
        self.assertFalse(steam_api._steamcmd_breaker_open())

    def test_a_non_connection_error_does_not_open_the_breaker(self):
        with mock.patch.object(steam_api.requests, "get",
                               side_effect=ValueError("bad json")), \
                mock.patch.object(steam_api.time, "sleep"):
            steam_api.fetch_steamcmd_info("1")
        self.assertEqual(steam_api._STEAMCMD_FAILURE_STREAK, 0)
        self.assertFalse(steam_api._steamcmd_breaker_open())


class TestUnreachableSteamDoesNotPoisonTheCache(unittest.TestCase):
    """An outage must not look like "this AppID has no depots"."""

    class _Db:
        def get_at0m_update_status(self, appid):
            return None

        def get_app_info(self, appid):
            return {}

    class _Settings:
        def __init__(self):
            self.written = {}

        def value(self, key, default=0, type=None):
            return self.written.get(key, default)

        def setValue(self, key, value):
            self.written[key] = value

    def _check(self, paused: bool):
        checker = types.SimpleNamespace(db=self._Db())
        settings = self._Settings()
        with mock.patch("utils.settings.get_settings", return_value=settings), \
                mock.patch.object(steam_api, "fetch_steamcmd_info", return_value={}), \
                mock.patch.object(steam_api, "steamcmd_requests_paused", return_value=paused):
            status, details = At0mUpdateChecker.check_game(checker, "12345")
        return status, details, settings.written

    def test_a_paused_api_does_not_remember_the_miss(self):
        status, _, written = self._check(paused=True)
        self.assertEqual(status, "cannot_determine")
        self.assertEqual(written, {})

    def test_a_reachable_api_still_remembers_no_depots(self):
        status, _, written = self._check(paused=False)
        self.assertEqual(status, "cannot_determine")
        self.assertIn("at0m_no_depots/12345", written)


class TestPatchSizeEstimate(unittest.TestCase):
    """Single-check patch estimate: sum of files a new manifest changes."""

    @staticmethod
    def _manifest(files):
        from steam.core.manifest import ContentManifestPayload, DepotManifest

        man = DepotManifest()
        man.metadata.depot_id = 1
        man.metadata.gid_manifest = 1
        for name, size, sha in files:
            mapping = man.payload.mappings.add()
            mapping.filename = name + "\x00"
            mapping.size = size
            mapping.sha_content = sha
        return man.serialize()

    def test_counts_only_changed_and_new_files(self):
        from core.tasks.manifest_check_task import ManifestCheckTask

        old = self._manifest([
            ("a.txt", 10, b"a" * 20),
            ("b.txt", 20, b"b" * 20),
        ])
        new = self._manifest([
            ("a.txt", 10, b"a" * 20),       # unchanged
            ("b.txt", 30, b"c" * 20),       # changed content + size
            ("c.txt", 40, b"d" * 20),       # new file
        ])
        self.assertEqual(
            ManifestCheckTask.estimate_patch_size({"1": new}, {"1": old}),
            30 + 40,
        )

    def test_identical_manifests_estimate_zero(self):
        from core.tasks.manifest_check_task import ManifestCheckTask

        man = self._manifest([("a.txt", 10, b"a" * 20)])
        self.assertEqual(
            ManifestCheckTask.estimate_patch_size({"1": man}, {"1": man}), 0
        )

    def test_garbage_manifest_returns_none(self):
        from core.tasks.manifest_check_task import ManifestCheckTask

        good = self._manifest([("a.txt", 10, b"a" * 20)])
        self.assertIsNone(
            ManifestCheckTask.estimate_patch_size({"1": good}, {"1": b"not-a-manifest"})
        )
        self.assertIsNone(ManifestCheckTask.estimate_patch_size({"1": b"junk"}, {"1": good}))


if __name__ == "__main__":
    unittest.main()
