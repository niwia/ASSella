#!/usr/bin/env python3
"""Required-route (`_require_proxy`) enforcement at backend dispatch.

A job prepared under a required stealth route (boolean snapshot only -
never a persisted URL) must be refused by backends that cannot honour
it (Native Steam, DepotDownloaderMod) BEFORE any probe/prep/download
network leg, and a fresh Omega run must route, take an explicit user
Direct choice at the existing prompt, or fail closed - live settings
alone never downgrade it. Unflagged (legacy) jobs dispatch unchanged.

All entrypoints are the real dispatch methods / task runs with only
transports, probes, and process spawns faked: no live Steam, no
network, no .NET/compat/proxy-prep invocation on refusal paths.
"""

import atexit
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = tempfile.mkdtemp(prefix="required-proxy-dispatch-")
atexit.register(lambda: shutil.rmtree(_ROOT, ignore_errors=True))
_HOME = Path(_ROOT) / "home"
(_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_HOME / ".cache").mkdir(parents=True, exist_ok=True)
(_HOME / "runtime").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_HOME)
os.environ["XDG_DATA_HOME"] = str(_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_HOME / ".cache")
os.environ["XDG_RUNTIME_DIR"] = str(_HOME / "runtime")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core.tasks.prepared_download import PreparedDownload  # noqa: E402


class FakeSettings:
    def __init__(self, values=None):
        self._v = dict(values or {})

    def value(self, key, default=None, type=None):
        v = self._v.get(key, default)
        if type is bool:
            return bool(v)
        if type is float:
            try:
                return float(v)
            except (TypeError, ValueError):
                return float(default or 0)
        if type is int:
            try:
                return int(v)
            except (TypeError, ValueError):
                return int(default or 0)
        return v


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


_UNSET = object()


class _RunnerRecorder:
    """Fake TaskRunner class: records construction + run() args."""

    instances = []

    def __init__(self, *a, **kw):
        self.run_calls = []
        self.cleanup_complete = MagicMock()
        type(self).instances.append(self)

    def run(self, fn, *args, **kwargs):
        self.run_calls.append((fn, args, kwargs))
        return MagicMock()


class TestRequiredProxyDispatch(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="required-proxy-dispatch-case-")
        _RunnerRecorder.instances = []

    # -- TaskManager helpers -------------------------------------------------

    def _tm(self, game_data, metadata=None, settings=None):
        from managers.task_manager import TaskManager

        tm = TaskManager.__new__(TaskManager)
        tm.game_data = game_data
        tm.current_job_metadata = metadata or {}
        tm.settings = FakeSettings(settings or {})
        tm.is_processing = True
        tm.is_cancelling = False
        tm._job_failed = False
        # Bare __new__ instances raise RuntimeError on missing-attribute
        # getattr (QObject never init'd); seed the lifecycle attrs the
        # real dispatch/error paths read.
        tm._error_reported_for_job = False
        tm._finalize_cancel_event = threading.Event()
        tm._is_handoff_job = False
        tm.download_task = None
        tm.zip_task = None
        tm.steamless_task = None
        tm.achievement_task = None
        tm.STATUS_OK = "#00FF00"
        tm.STATUS_IN_PROGRESS = "#FFA500"
        tm.STATUS_ERROR = "#FF0000"
        tm.STATUS_NOT_RUN = "accent"
        tm.slssteam_mode_was_active = True
        tm.main_window = MagicMock()
        tm.main_window.progress_bar.setValue = lambda *a: None
        tm.main_window.speed_label.setText = lambda *a: None
        tm.finished_calls = []
        tm.job_finished = lambda: tm.finished_calls.append(1)
        return tm

    def test_flag_read_or_semantics_and_magicmock_safety(self):
        from managers.task_manager import TaskManager

        tm = self._tm({"_require_proxy": False}, {"_require_proxy": True})
        self.assertTrue(TaskManager._job_require_proxy(tm))
        tm = self._tm({"_require_proxy": True}, {"_require_proxy": False})
        self.assertTrue(TaskManager._job_require_proxy(tm))
        tm = self._tm({"_require_proxy": False}, {})
        self.assertFalse(TaskManager._job_require_proxy(tm))
        tm = self._tm({})
        self.assertFalse(TaskManager._job_require_proxy(tm))
        # Attribute doubles never count as a snapshot.
        tm = self._tm(MagicMock(), MagicMock())
        self.assertFalse(TaskManager._job_require_proxy(tm))
        # Omega resumes are exempt - the saved-spec gate inside
        # OmegaDownloadTask owns their policy.
        tm = self._tm(
            {"from_omega_resume": True, "_require_proxy": True},
            {"_require_proxy": True},
        )
        self.assertFalse(TaskManager._job_require_proxy(tm))

    def test_cdn_mask_dispatch_computation(self):
        # S-site dispatch shape: carrier OR cdn_requires_route(settings).
        # mask_cdn on (or absent -> default True) with master on requires
        # the route; mask_cdn off dispatches direct legacy.
        from utils.kuroko.categories import (
            Category,
            cdn_requires_route,
            is_category_masked,
        )

        on = FakeSettings({"enable_stealth_proxy": True, "stealth_mask_cdn": True})
        on_default = FakeSettings({"enable_stealth_proxy": True})
        off = FakeSettings({"enable_stealth_proxy": True, "stealth_mask_cdn": False})
        master_off = FakeSettings(
            {"enable_stealth_proxy": False, "stealth_mask_cdn": True}
        )
        self.assertTrue(cdn_requires_route(settings=on))
        self.assertTrue(cdn_requires_route(settings=on_default))
        self.assertFalse(cdn_requires_route(settings=off))
        self.assertFalse(cdn_requires_route(settings=master_off))
        self.assertTrue(
            bool({}.get("_require_proxy")) or cdn_requires_route(settings=on)
        )
        self.assertFalse(
            bool({}.get("_require_proxy")) or cdn_requires_route(settings=off)
        )
        # A stamped carrier is never weakened by the live mask setting.
        self.assertTrue(
            bool({"_require_proxy": True}.get("_require_proxy"))
            or cdn_requires_route(settings=off)
        )
        self.assertFalse(is_category_masked(Category.CDN, settings=off))

    def test_manifest_targets_precedence_and_shape_guards(self):
        from managers.task_manager import TaskManager

        # Shared contract: manifests < _live_gids < manifest_overrides,
        # canonical snapshot with exactly the five contract keys.
        tm = self._tm(
            {
                "branch": "beta",
                "manifests": {"481": "111", "482": "222"},
                "_live_gids": {"482": "999"},
            },
            metadata={"manifest_overrides": {"482": "555", "483": 777}},
        )
        self.assertEqual(
            TaskManager._depot_manifest_targets(tm),
            {
                "branch": "beta",
                "build_id": None,
                "targets": {"481": "111", "482": "555", "483": "777"},
                "require_proxy": False,
                "pinned": False,
            },
        )
        # Empty / non-dict carriers yield the canonical empty snapshot.
        empty = {
            "branch": "public",
            "build_id": None,
            "targets": {},
            "require_proxy": False,
            "pinned": False,
        }
        tm = self._tm({}, {})
        self.assertEqual(TaskManager._depot_manifest_targets(tm), empty)
        tm = self._tm(MagicMock(), MagicMock())
        self.assertEqual(TaskManager._depot_manifest_targets(tm), empty)
        tm = self._tm(
            {
                "manifests": MagicMock(),
                "_live_gids": [("481", "111")],
                "manifest_overrides": "nope",
            }
        )
        self.assertEqual(TaskManager._depot_manifest_targets(tm), empty)
        # Blank/None GIDs are dropped; int GIDs normalize to str.
        tm = self._tm(
            {"manifests": {"481": None, "482": "", "483": 333}}
        )
        self.assertEqual(
            TaskManager._depot_manifest_targets(tm),
            {**empty, "targets": {"483": "333"}},
        )

    def test_manifest_targets_cross_source_partial_union(self):
        # Partial carriers union through the SHARED builder (no local
        # merge logic): each depot arrives from a different carrier/
        # field, require ORs across carriers, branch from highest.
        from managers.task_manager import TaskManager

        tm = self._tm(
            {"branch": "beta", "manifests": {"481": "111"}, "buildid": "202"},
            metadata={
                "_live_gids": {"482": "999"},
                "manifest_overrides": {"483": "777"},
                "_require_proxy": True,
            },
        )
        snap = TaskManager._depot_manifest_targets(tm)
        self.assertEqual(
            snap["targets"], {"481": "111", "482": "999", "483": "777"}
        )
        self.assertEqual(snap["branch"], "beta")
        self.assertEqual(snap["build_id"], "202")
        self.assertIs(snap["require_proxy"], True)

    def test_depot_dialog_receives_metadata_only_targets(self):
        # Recording dialog stub (the real dialog's final-selection commit
        # is the UI primary's): keys-only parsed depot rows must still
        # transport metadata-only top GIDs, with approved overrides
        # winning over live/bundle GIDs, at the exact constructor kwarg.
        from types import SimpleNamespace

        from managers.task_manager import TaskManager

        recorded = []

        class _RecordingDialog:
            def __init__(self, *args, **kwargs):
                recorded.append(kwargs)

            def exec(self):
                return 0

        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "beta",
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "manifests": {"481": "111", "482": "222"},
                "_live_gids": {"482": "999"},
                "manifest_overrides": {"482": "555"},
                "_require_proxy": True,
                "branch": "beta",
            },
        )
        with patch(
            "ui.dialogs.depotselection.DepotSelectionDialog", _RecordingDialog
        ), patch(
            "managers.task_manager.load_depot_selection",
            return_value=SimpleNamespace(selected=[]),
        ), patch(
            "utils.dlc_helpers.is_dlc_only_context", return_value=False
        ):
            TaskManager._show_depot_selection_dialog(tm)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["branch"], "beta")
        self.assertEqual(recorded[0]["current_build_id"], "")
        self.assertEqual(
            recorded[0]["manifest_targets"],
            {
                "branch": "beta",
                "build_id": None,
                "targets": {"481": "111", "482": "555"},
                "require_proxy": True,
                "pinned": False,
            },
        )
        self.assertIs(recorded[0]["require_proxy"], True)

    def _dialog_stub(
        self, recorded, *, exec_result, branch=None, overrides=None,
        selected_build=None, pinned=False, accepted_raw=_UNSET,
    ):
        # Deliberately NO get_selected_branch/get_manifest_overrides/
        # get_selected_build/is_build_pinned getters: the required path
        # must consume ONLY get_accepted_selection(). The legacy
        # get_selected_depots getter deliberately DIVERGES from the
        # snapshot targets (["999"]) to prove required dispatch derives
        # its selection from the snapshot, never from that getter.
        class _StubDialog:
            def __init__(self, *args, **kwargs):
                recorded.append(kwargs)

            def exec(self):
                return exec_result

            def get_selected_depots(self):
                return ["999"]

            def get_selected_dlc_data(self):
                return {}

            def get_selected_files(self):
                return []

            def get_selected_storage(self):
                return None

            def should_remember_storage(self):
                return False

            def is_standalone_storage_selected(self):
                return False

            def get_accepted_selection(self):
                if accepted_raw is not _UNSET:
                    return accepted_raw
                from utils.download_selection import freeze_accepted_selection

                return freeze_accepted_selection(
                    branch=branch,
                    targets=overrides or {},
                    build_id=selected_build,
                    pinned=pinned,
                    require_proxy=True,
                )

        return _StubDialog

    def _show_dialog(self, tm, stub):
        from types import SimpleNamespace

        from managers.task_manager import TaskManager

        started = []
        tm._start_download_with_destination = (
            lambda sel, dest: started.append((list(sel), dest))
        )
        with patch("ui.dialogs.depotselection.DepotSelectionDialog", stub), \
             patch(
                 "managers.task_manager.load_depot_selection",
                 return_value=SimpleNamespace(selected=[]),
             ), \
             patch(
                 "managers.task_manager.save_depot_selection",
                 return_value=False,
             ), \
             patch(
                 "utils.dlc_helpers.is_dlc_only_context", return_value=False
             ), \
             patch(
                 "managers.task_manager.ThemedMessageBox"
             ) as themed_mock:
            self._themed_mock = themed_mock
            TaskManager._show_depot_selection_dialog(tm)
        return started

    def test_depot_dialog_accepted_beta_targets_applied_to_job(self):
        # Input: dialog opens on the job's public branch with the old
        # bundle targets. Output: the accepted beta branch + map replace
        # them on BOTH job dicts before _start_download_with_destination.
        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="beta",
            overrides={"481": "901", "482": "902"},
            selected_build="202",
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "manifests": {"481": "111", "482": "222"},
            },
        )
        started = self._show_dialog(tm, stub)
        # Input captured at construction: whole canonical snapshot, its
        # branch, and its (absent) build as current_build_id.
        self.assertEqual(recorded[0]["branch"], "public")
        self.assertEqual(recorded[0]["current_build_id"], "")
        self.assertEqual(
            recorded[0]["manifest_targets"],
            {
                "branch": "public",
                "build_id": None,
                "targets": {"481": "111", "482": "222"},
                "require_proxy": True,
                "pinned": False,
            },
        )
        # Actual dispatch values after exec. Selection derives from the
        # snapshot targets, NOT the divergent get_selected_depots().
        self.assertEqual(started, [(["481", "482"], None)])
        self.assertEqual(
            tm.game_data["_live_gids"], {"481": "901", "482": "902"}
        )
        self.assertEqual(tm.game_data["buildid"], "202")
        self.assertEqual(tm.game_data["branch"], "beta")
        self.assertEqual(
            tm.game_data["manifest_overrides"], {"481": "901", "482": "902"}
        )
        self.assertEqual(
            tm.game_data["manifests"], {"481": "901", "482": "902"}
        )
        self.assertEqual(tm.current_job_metadata["branch"], "beta")
        self.assertEqual(
            tm.current_job_metadata["manifest_overrides"],
            {"481": "901", "482": "902"},
        )
        self.assertEqual(
            tm.current_job_metadata["manifests"], {"481": "901", "482": "902"}
        )
        self.assertEqual(tm.finished_calls, [])

    def test_depot_dialog_accepted_pinned_beta_build_applied(self):
        # Build-stamping handoff: accepted beta content must dispatch
        # under the accepted pinned build 202, never the stale public
        # buildid 101 - captured at the actual _start_download call.
        from types import SimpleNamespace

        from managers.task_manager import TaskManager

        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="beta",
            overrides={"481": "901", "482": "902"},
            selected_build="202",
            pinned=True,
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
            },
        )
        dispatched = {}

        def _capture(sel, dest):
            dispatched["selected"] = list(sel)
            dispatched["game_data"] = dict(tm.game_data)
            dispatched["metadata"] = dict(tm.current_job_metadata)

        tm._start_download_with_destination = _capture
        with patch("ui.dialogs.depotselection.DepotSelectionDialog", stub), \
             patch(
                 "managers.task_manager.load_depot_selection",
                 return_value=SimpleNamespace(selected=[]),
             ), \
             patch(
                 "managers.task_manager.save_depot_selection",
                 return_value=False,
             ), \
             patch(
                 "utils.dlc_helpers.is_dlc_only_context", return_value=False
             ):
            TaskManager._show_depot_selection_dialog(tm)
        gd = dispatched["game_data"]
        md = dispatched["metadata"]
        self.assertEqual(dispatched["selected"], ["481", "482"])
        self.assertEqual(gd["branch"], "beta")
        self.assertEqual(gd["buildid"], "202")
        self.assertIs(gd["pin_build"], True)
        self.assertEqual(gd["pinned_build_id"], "202")
        self.assertIs(gd["is_rollback"], True)
        self.assertEqual(gd["manifests"], {"481": "901", "482": "902"})
        self.assertEqual(
            gd["manifest_overrides"], {"481": "901", "482": "902"}
        )
        self.assertEqual(md["branch"], "beta")
        self.assertEqual(md["buildid"], "202")
        self.assertIs(md["pin_build"], True)
        self.assertEqual(md["pinned_build_id"], "202")
        self.assertEqual(
            md["manifest_overrides"], {"481": "901", "482": "902"}
        )
        self.assertEqual(md["manifests"], {"481": "901", "482": "902"})

    def test_depot_dialog_accepted_unpinned_build_stamped_no_pin(self):
        # Build identity != pinning: a known accepted build always
        # stamps (beta content must not dispatch under stale public
        # 101); only pin/rollback flags stay conditional on pinned.
        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="beta",
            overrides={"481": "901", "482": "902"},
            selected_build="202",
            pinned=False,
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
            },
        )
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [(["481", "482"], None)])
        self.assertEqual(tm.game_data["branch"], "beta")
        # Known accepted build stamps even unpinned...
        self.assertEqual(tm.game_data["buildid"], "202")
        self.assertEqual(tm.current_job_metadata["buildid"], "202")
        # ...and an accepted explicit unpin stamps explicit False pin
        # flags (key-presence False wins downstream), with no stale
        # pinned id and no rollback flags invented.
        self.assertIs(tm.game_data["pin_build"], False)
        self.assertIs(tm.game_data["_pin_build"], False)
        self.assertNotIn("pinned_build_id", tm.game_data)
        self.assertNotIn("is_rollback", tm.game_data)
        self.assertIs(tm.current_job_metadata["pin_build"], False)
        self.assertIs(tm.current_job_metadata["_pin_build"], False)
        self.assertNotIn("pinned_build_id", tm.current_job_metadata)
        # Branch + accepted map still apply (previous contract).
        self.assertEqual(
            tm.game_data["manifest_overrides"], {"481": "901", "482": "902"}
        )

    def test_depot_dialog_accepted_public_latest_build_stamped(self):
        # Initial public 101 -> accepted public latest 303, unpinned:
        # build identity moves to 303 with no pin flags.
        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="public",
            overrides={"481": "911", "482": "912"},
            selected_build="303",
            pinned=False,
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
            },
        )
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [(["481", "482"], None)])
        self.assertEqual(tm.game_data["buildid"], "303")
        self.assertEqual(tm.current_job_metadata["buildid"], "303")
        # Accepted unpin stamps explicit False (no stale pin can revive).
        self.assertIs(tm.game_data["pin_build"], False)
        self.assertIs(tm.game_data["_pin_build"], False)
        self.assertNotIn("pinned_build_id", tm.game_data)
        self.assertNotIn("pinned_build_id", tm.current_job_metadata)
        self.assertEqual(
            tm.game_data["manifests"], {"481": "911", "482": "912"}
        )

    def test_depot_dialog_initial_pin202_accepted_unpinned303(self):
        # Transition: initial snapshot pin_build/_pin_build=True with
        # pinned_build_id=202 (recommended snapshot) - dialog accepts
        # UNPINNED public 303 content. Dispatch must carry buildid 303
        # with pin cleared on BOTH carriers (no stale 202 anywhere),
        # while independent rollback intent survives untouched.
        from types import SimpleNamespace

        from managers.task_manager import TaskManager

        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="public",
            overrides={"481": "911", "482": "912"},
            selected_build="303",
            pinned=False,
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "buildid": "202",
                "pin_build": True,
                "_pin_build": True,
                "pinned_build_id": "202",
                "is_rollback": True,
                "_is_rollback": True,
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "202",
                "pin_build": True,
                "_pin_build": True,
                "pinned_build_id": "202",
                "is_rollback": True,
                "manifests": {"481": "111", "482": "222"},
            },
        )
        dispatched = {}

        def _capture(sel, dest):
            dispatched["selected"] = list(sel)
            dispatched["game_data"] = dict(tm.game_data)
            dispatched["metadata"] = dict(tm.current_job_metadata)

        tm._start_download_with_destination = _capture
        with patch("ui.dialogs.depotselection.DepotSelectionDialog", stub), \
             patch(
                 "managers.task_manager.load_depot_selection",
                 return_value=SimpleNamespace(selected=[]),
             ), \
             patch(
                 "managers.task_manager.save_depot_selection",
                 return_value=False,
             ), \
             patch(
                 "utils.dlc_helpers.is_dlc_only_context", return_value=False
             ):
            TaskManager._show_depot_selection_dialog(tm)
        for carrier in (dispatched["game_data"], dispatched["metadata"]):
            self.assertEqual(carrier["buildid"], "303")
            self.assertIs(carrier["pin_build"], False)
            self.assertIs(carrier["_pin_build"], False)
            self.assertNotIn("pinned_build_id", carrier)
            self.assertEqual(
                carrier["manifests"], {"481": "911", "482": "912"}
            )
            self.assertEqual(
                carrier["manifest_overrides"], {"481": "911", "482": "912"}
            )
        # Downstream intent pin resolution honors the explicit False
        # (key-presence wins over any stale pinned id).
        from core.omega_resume import _intent_pin_value

        self.assertIs(_intent_pin_value(dispatched["game_data"]), False)
        self.assertIs(_intent_pin_value(dispatched["metadata"]), False)
        # Independent rollback intent is not pin policy: preserved.
        self.assertIs(dispatched["game_data"]["is_rollback"], True)
        self.assertIs(dispatched["game_data"]["_is_rollback"], True)
        self.assertIs(dispatched["metadata"]["is_rollback"], True)
        self.assertEqual(dispatched["selected"], ["481", "482"])

    def _flagged_public_tm(self):
        return self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
            },
        )

    def test_depot_dialog_unknown_build_refuses_required_job(self):
        # Raw snapshot claiming pinned with UNKNOWN build: freeze
        # refuses, the job fails closed BEFORE dispatch, and no stale
        # branch/build/map is applied to either carrier.
        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            accepted_raw={
                "branch": "beta",
                "targets": {"481": "901", "482": "902"},
                "build_id": None,
                "pinned": True,
                "require_proxy": True,
            },
        )
        tm = self._flagged_public_tm()
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [])
        self.assertEqual(tm.finished_calls, [1])
        self.assertTrue(tm._job_failed)
        msg = self._themed_mock.critical.call_args.args[2]
        self.assertIn("valid accepted selection snapshot", msg)
        for carrier in (tm.game_data, tm.current_job_metadata):
            self.assertEqual(carrier["branch"], "public")
            self.assertEqual(carrier["buildid"], "101")
            self.assertEqual(
                carrier["manifests"], {"481": "111", "482": "222"}
            )
            self.assertNotIn("manifest_overrides", carrier)

    def test_depot_dialog_missing_snapshot_refuses_required_job(self):
        # No snapshot at all on a required accept: fail closed, never
        # fall back to the separate selected-depots getter or stale IDs.
        recorded = []
        stub = self._dialog_stub(recorded, exec_result=1, accepted_raw=None)
        tm = self._flagged_public_tm()
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [])
        self.assertEqual(tm.finished_calls, [1])
        self.assertTrue(tm._job_failed)
        msg = self._themed_mock.critical.call_args.args[2]
        self.assertIn("valid accepted selection snapshot", msg)
        self.assertEqual(tm.game_data["buildid"], "101")
        self.assertNotIn("manifest_overrides", tm.game_data)

    def test_depot_dialog_config_only_empty_snapshot_no_download(self):
        # Valid frozen snapshot with EMPTY targets (entitlement-only):
        # no dispatch selection derives from it, job ends on the
        # existing empty-selected path without any error dialog.
        recorded = []
        stub = self._dialog_stub(recorded, exec_result=1, branch="beta")
        tm = self._flagged_public_tm()
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [])
        self.assertEqual(tm.finished_calls, [1])
        self._themed_mock.critical.assert_not_called()
        self.assertEqual(tm.game_data["branch"], "beta")
        self.assertEqual(tm.game_data["buildid"], "101")
        self.assertEqual(tm.game_data["manifest_overrides"], {})
        self.assertEqual(
            tm.game_data["manifests"], {"481": "111", "482": "222"}
        )

    def test_depot_dialog_cancel_keeps_job_state(self):
        recorded = []
        stub = self._dialog_stub(recorded, exec_result=0, branch="beta")
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "manifests": {"481": "111"},
                "depots": {"481": {"key": "ab" * 32}, "482": {"key": "cd" * 32}},
            },
            metadata={"_require_proxy": True, "branch": "public"},
        )
        started = self._show_dialog(tm, stub)
        self.assertEqual(started, [])
        self.assertEqual(tm.finished_calls, [1])
        self.assertEqual(tm.game_data["branch"], "public")
        self.assertEqual(tm.game_data["manifests"], {"481": "111"})
        self.assertNotIn("manifest_overrides", tm.game_data)
        self.assertNotIn("manifest_overrides", tm.current_job_metadata)

    def test_unflagged_dialog_output_not_applied_legacy(self):
        recorded = []
        stub = self._dialog_stub(
            recorded,
            exec_result=1,
            branch="beta",
            overrides={"481": "901", "482": "902"},
        )
        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "branch": "public",
                "manifests": {"481": "111", "482": "222"},
                "depots": {
                    "481": {"key": "ab" * 32},
                    "482": {"key": "cd" * 32},
                },
            },
            metadata={"branch": "public"},
        )
        started = self._show_dialog(tm, stub)
        # Legacy unflagged path: dispatch selection still comes from the
        # get_selected_depots() getter (stub-divergent ["999"]).
        self.assertEqual(started, [(["999"], None)])
        # Legacy unflagged behavior: accepted dialog output not applied.
        self.assertEqual(tm.game_data["branch"], "public")
        self.assertEqual(
            tm.game_data["manifests"], {"481": "111", "482": "222"}
        )
        self.assertNotIn("manifest_overrides", tm.game_data)
        self.assertNotIn("manifest_overrides", tm.current_job_metadata)

    def _accepted_metadata(self, *, pinned, build_id="202", targets=None):
        from utils.download_selection import (
            apply_accepted_selection,
            freeze_accepted_selection,
        )

        frozen = freeze_accepted_selection(
            branch="public",
            targets=targets or {"481": "888"},
            build_id=build_id,
            pinned=pinned,
            require_proxy=True,
        )
        return apply_accepted_selection(
            {
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111", "482": "222"},
            },
            frozen,
        )

    def _parser_payload(self, buildid="303"):
        return {
            "appid": "480",
            "game_name": "Game",
            "branch": "public",
            "buildid": buildid,
            "manifests": {"481": "888", "482": "999"},
            "_live_gids": {"481": "888", "482": "999"},
            "depots": {
                "481": {"key": "ab" * 32, "manifest_id": "888"},
                "482": {"key": "cd" * 32, "manifest_id": "999"},
            },
        }

    def _capture_start(self, tm):
        captured = {}

        def _capture(sel, dest):
            captured["selected"] = list(sel)
            captured["game_data"] = dict(tm.game_data)
            captured["metadata"] = dict(tm.current_job_metadata)

        tm._start_download_with_destination = _capture
        return captured

    def test_on_zip_processed_restores_accepted_unpinned202_over_parser303(self):
        # Parser reports NEW build 303, same A GID 888, plus foreign
        # B999. The frozen accepted record (unpinned 202, targets A)
        # must win on BOTH carriers; B stays only as parsed depot-row
        # enrichment data, never as an authoritative target under 202.
        from managers.task_manager import TaskManager

        tm = self._tm({}, metadata=self._accepted_metadata(pinned=False))
        captured = self._capture_start(tm)
        with patch(
            "managers.task_manager.save_depot_selection", return_value=False
        ):
            TaskManager._on_zip_processed(tm, self._parser_payload())
        self.assertEqual(captured["selected"], ["481"])
        for carrier in (captured["game_data"], captured["metadata"]):
            self.assertEqual(carrier["branch"], "public")
            self.assertEqual(carrier["buildid"], "202")
            self.assertEqual(carrier["manifests"], {"481": "888"})
            self.assertEqual(carrier["manifest_overrides"], {"481": "888"})
            self.assertEqual(carrier["_live_gids"], {"481": "888"})
            self.assertEqual(carrier["selected_depots_list"], ["481"])
            self.assertIs(carrier["pin_build"], False)
            self.assertIs(carrier["_pin_build"], False)
            self.assertNotIn("pinned_build_id", carrier)
            self.assertIs(carrier["_require_proxy"], True)
            self.assertEqual(
                carrier["_accepted_selection"]["build_id"], "202"
            )
            self.assertEqual(
                carrier["_accepted_selection"]["targets"], {"481": "888"}
            )
        # Parser enrichment rows survive as display/keys data.
        self.assertEqual(
            captured["game_data"]["depots"]["482"]["key"], "cd" * 32
        )
        self.assertEqual(tm.finished_calls, [])

    def test_on_zip_processed_restores_accepted_pinned202(self):
        from managers.task_manager import TaskManager

        tm = self._tm({}, metadata=self._accepted_metadata(pinned=True))
        captured = self._capture_start(tm)
        with patch(
            "managers.task_manager.save_depot_selection", return_value=False
        ):
            TaskManager._on_zip_processed(tm, self._parser_payload())
        self.assertEqual(captured["selected"], ["481"])
        for carrier in (captured["game_data"], captured["metadata"]):
            self.assertEqual(carrier["buildid"], "202")
            self.assertIs(carrier["pin_build"], True)
            self.assertEqual(carrier["pinned_build_id"], "202")
            self.assertIs(carrier["is_rollback"], True)
            self.assertEqual(carrier["manifests"], {"481": "888"})

    def test_on_zip_processed_no_record_legacy_adopts_parser303(self):
        from managers.task_manager import TaskManager

        tm = self._tm(
            {},
            metadata={
                "branch": "public",
                "buildid": "101",
                "manifests": {"481": "111"},
            },
        )
        shown = []
        tm._show_depot_selection_dialog = lambda: shown.append(1)
        TaskManager._on_zip_processed(tm, self._parser_payload())
        self.assertEqual(shown, [1])
        self.assertEqual(tm.game_data["buildid"], "303")
        self.assertEqual(
            tm.game_data["manifests"], {"481": "888", "482": "999"}
        )
        self.assertNotIn("_accepted_selection", tm.game_data)

    def test_on_zip_processed_invalid_record_fails_closed(self):
        from managers.task_manager import TaskManager

        tm = self._tm(
            {},
            metadata={
                "_require_proxy": True,
                "branch": "public",
                "buildid": "101",
                "_accepted_selection": {
                    "branch": "public",
                    "targets": {"481": "888"},
                    "build_id": None,
                    "pinned": True,
                    "require_proxy": True,
                },
            },
        )
        started = self._capture_start(tm)
        shown = []
        tm._show_depot_selection_dialog = lambda: shown.append(1)
        with patch("managers.task_manager.ThemedMessageBox") as dlg:
            TaskManager._on_zip_processed(tm, self._parser_payload())
        self.assertEqual(started, {})
        self.assertEqual(shown, [])
        self.assertEqual(tm.finished_calls, [1])
        self.assertTrue(tm._job_failed)
        self.assertIn(
            "invalid accepted depot selection",
            dlg.critical.call_args.args[2],
        )
        self.assertEqual(tm.game_data, {})

    def test_on_zip_processed_resume_ignores_old_ui_record(self):
        # Saved-resume precedence: an old UI _accepted_selection record
        # retained on queued metadata must NOT override the resume's
        # saved-spec execution scope (no re-expansion to full A/B).
        from managers.task_manager import TaskManager

        metadata = self._accepted_metadata(pinned=False)
        metadata["from_omega_resume"] = True
        tm = self._tm({}, metadata=metadata)
        captured = self._capture_start(tm)
        parser = self._parser_payload()
        parser["from_omega_resume"] = True
        with patch(
            "managers.task_manager.save_depot_selection", return_value=False
        ):
            TaskManager._on_zip_processed(tm, parser)
        # Legacy resume merge untouched by the UI record: parser build
        # adopted, both parsed manifests present, selection stays the
        # remaining scope ["481"] from queued metadata.
        self.assertEqual(captured["selected"], ["481"])
        self.assertEqual(captured["game_data"]["buildid"], "303")
        self.assertEqual(
            captured["game_data"]["manifests"],
            {"481": "888", "482": "999"},
        )

    def test_continue_native_refused_before_handoff(self):
        from managers.task_manager import TaskManager

        tm = self._tm(
            {"appid": "480", "game_name": "Game", "_require_proxy": True}
        )
        with patch("managers.task_manager.ThemedMessageBox") as dlg, \
             patch("core.steam_helpers.get_steam_libraries") as libs, \
             patch(
                 "core.native_steam.native_steam_handoff.perform_steam_handoff"
             ) as handoff, \
             patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            TaskManager._continue_start_download(
                tm,
                dest_path=self.tmp,
                selected_depots=["481"],
                appid_str="480",
                game_title="Game",
                accent_c="",
                use_native_steam=True,
                action_mode="immediate",
                is_mismatch=False,
                mismatch_details={},
            )
        libs.assert_not_called()
        handoff.assert_not_called()
        self.assertEqual(_RunnerRecorder.instances, [])
        self.assertTrue(tm._job_failed)
        self.assertEqual(tm.finished_calls, [1])
        msg = dlg.critical.call_args.args[2]
        self.assertIn("required stealth route", msg)
        self.assertIn("Native Steam", msg)
        print(f"  [PASS] native continuation refused: {msg}")

    def test_start_download_native_refused_before_compat_probe(self):
        from managers.task_manager import TaskManager

        tm = self._tm(
            {
                "appid": "480",
                "game_name": "Game",
                "download_backend": "native",
                "_require_proxy": True,
                "depots": {"481": {}},
            }
        )
        tm._job_steps_completed = set()
        tm.current_job = "Game"
        with patch("managers.task_manager.ThemedMessageBox") as dlg, \
             patch(
                 "managers.task_manager.is_slssteam_mode_enabled",
                 return_value=False,
             ), \
             patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            TaskManager._start_download(tm, ["481"], "")
        self.assertEqual(_RunnerRecorder.instances, [])
        self.assertTrue(tm._job_failed)
        self.assertEqual(tm.finished_calls, [1])
        self.assertIn("required stealth route", dlg.critical.call_args.args[2])

    def test_assella_missing_omega_fallback_ddm_refused(self):
        from managers.task_manager import TaskManager
        from core.tasks.download_depots_task import DownloadDepotsTask

        tm = self._tm(
            {"appid": "480", "game_name": "Game", "_require_proxy": True},
            settings={
                "download_engine": "omega_factor",
                "download_speed_limit_mbps": 0,
            },
        )
        with patch("managers.task_manager.ThemedMessageBox") as dlg, \
             patch(
                 "core.tasks.omega_download_task.find_omega_binary",
                 return_value=None,
             ), \
             patch.object(DownloadDepotsTask, "run") as ddm_run, \
             patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            TaskManager._continue_start_download(
                tm,
                dest_path=self.tmp,
                selected_depots=["481"],
                appid_str="480",
                game_title="Game",
                accent_c="",
                use_native_steam=False,
                action_mode="ask",
                is_mismatch=False,
                mismatch_details={},
            )
        # Actual resolved backend was DDM (Omega missing, uncapped) -
        # refused by instance type before any runner/.NET/prep.
        self.assertIsInstance(tm.download_task, DownloadDepotsTask)
        ddm_run.assert_not_called()
        self.assertEqual(_RunnerRecorder.instances, [])
        self.assertTrue(tm._job_failed)
        self.assertEqual(tm.finished_calls, [1])
        msg = dlg.critical.call_args.args[2]
        self.assertIn("required stealth route", msg)
        self.assertIn("DepotDownloaderMod", msg)
        print(f"  [PASS] DDM fallback refused: {msg}")

    def test_metadata_only_flag_stamped_into_omega_run(self):
        from managers.task_manager import TaskManager
        from core.tasks.omega_download_task import OmegaDownloadTask

        tm = self._tm(
            {"appid": "480", "game_name": "Game", "_require_proxy": False},
            metadata={"_require_proxy": True},
            settings={
                "download_engine": "omega_factor",
                "download_speed_limit_mbps": 0,
            },
        )
        with patch(
            "core.tasks.omega_download_task.find_omega_binary",
            return_value="/bin/omega_factor",
        ), patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            TaskManager._continue_start_download(
                tm,
                dest_path=self.tmp,
                selected_depots=["481"],
                appid_str="480",
                game_title="Game",
                accent_c="",
                use_native_steam=False,
                action_mode="ask",
                is_mismatch=False,
                mismatch_details={},
            )
        self.assertIsInstance(tm.download_task, OmegaDownloadTask)
        self.assertEqual(len(_RunnerRecorder.instances), 1)
        run_calls = _RunnerRecorder.instances[0].run_calls
        self.assertEqual(len(run_calls), 1)
        _fn, args, _kw = run_calls[0]
        # The exact dict handed to OmegaDownloadTask.run carries True,
        # even though game_data itself said False and only metadata did.
        self.assertIs(args[0]["_require_proxy"], True)
        self.assertIs(tm.game_data["_require_proxy"], True)
        self.assertEqual(tm.finished_calls, [])

    def test_unflagged_assella_ddm_dispatch_unchanged(self):
        from managers.task_manager import TaskManager
        from core.tasks.download_depots_task import DownloadDepotsTask

        tm = self._tm(
            {"appid": "480", "game_name": "Game"},
            settings={
                "download_engine": "omega_factor",
                "download_speed_limit_mbps": 0,
            },
        )
        with patch(
            "core.tasks.omega_download_task.find_omega_binary",
            return_value=None,
        ), patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            TaskManager._continue_start_download(
                tm,
                dest_path=self.tmp,
                selected_depots=["481"],
                appid_str="480",
                game_title="Game",
                accent_c="",
                use_native_steam=False,
                action_mode="ask",
                is_mismatch=False,
                mismatch_details={},
            )
        self.assertIsInstance(tm.download_task, DownloadDepotsTask)
        self.assertEqual(len(_RunnerRecorder.instances), 1)
        self.assertEqual(tm.finished_calls, [])
        self.assertFalse(tm._job_failed)


class TestOmegaFreshRequiredGate(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-fresh-required-")
        self.fake_bin = Path(self.tmp) / "omega_factor"
        self.fake_bin.write_text("#!/bin/sh\n")
        os.chmod(self.fake_bin, 0o755)

    def _run_fresh(self, *, flagged, setup_return, prompt_answer):
        from core.tasks.omega_download_task import OmegaDownloadTask
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = OmegaDownloadTask()
        errors, completed = [], []
        task.error.connect(errors.append)
        task.completed.connect(lambda: completed.append(1))
        prep_calls = []

        def fake_prep(_self, *args, **kwargs):
            prep_calls.append(kwargs)
            return PreparedDownload()

        game_data = {"appid": "480", "game_name": "Game"}
        if flagged:
            game_data["_require_proxy"] = True
        fs = FakeSettings({"download_speed_limit_mbps": 0})
        with patch(
            "core.tasks.omega_download_task.find_omega_binary",
            return_value=str(self.fake_bin),
        ), patch.object(
            DownloadDepotsTask, "_setup_stealth_proxy", return_value=setup_return
        ), patch.object(
            DownloadDepotsTask, "_prepare_downloads", fake_prep
        ), patch(
            "utils.kuroko.prompt_stealth_fallback",
            return_value=prompt_answer,
        ) as prompt_mock, patch(
            "utils.settings.get_settings", return_value=fs
        ):
            task.run(game_data, ["481"], self.tmp)
        return {
            "errors": errors,
            "completed": completed,
            "prep_calls": prep_calls,
            "prompt": prompt_mock,
        }

    def test_flagged_settings_off_cancel_no_prep_no_worker(self):
        r = self._run_fresh(flagged=True, setup_return=None, prompt_answer="cancel")
        self.assertEqual(r["prep_calls"], [])
        self.assertEqual(r["completed"], [])
        self.assertEqual(len(r["errors"]), 1)
        self.assertIs(r["errors"][0][0], InterruptedError)
        self.assertIn("required a proxy", r["errors"][0][1])
        self.assertEqual(r["prompt"].call_args.kwargs.get("on_timeout"), "cancel")

    def test_flagged_settings_off_explicit_direct_consents(self):
        r = self._run_fresh(flagged=True, setup_return=None, prompt_answer="direct")
        self.assertEqual(r["errors"], [])
        self.assertEqual(len(r["prep_calls"]), 1)
        self.assertIsNone(r["prep_calls"][0]["proxy_url"])
        self.assertIs(r["prep_calls"][0]["require_proxy"], False)
        # Prep returned no commands: consented run ends without a worker.
        self.assertEqual(r["completed"], [1])

    def test_flagged_route_acquired_prep_required(self):
        url = "socks5h://127.0.0.1:1080"
        r = self._run_fresh(flagged=True, setup_return=url, prompt_answer="cancel")
        r["prompt"].assert_not_called()
        self.assertEqual(r["errors"], [])
        self.assertEqual(len(r["prep_calls"]), 1)
        self.assertEqual(r["prep_calls"][0]["proxy_url"], url)
        self.assertIs(r["prep_calls"][0]["require_proxy"], True)

    def test_unflagged_legacy_direct_unchanged(self):
        r = self._run_fresh(flagged=False, setup_return=None, prompt_answer="cancel")
        r["prompt"].assert_not_called()
        self.assertEqual(r["errors"], [])
        self.assertEqual(len(r["prep_calls"]), 1)
        self.assertIsNone(r["prep_calls"][0]["proxy_url"])
        self.assertIs(r["prep_calls"][0]["require_proxy"], False)
        self.assertEqual(r["completed"], [1])

    def test_staged_intent_sticky_true_on_consented_direct(self):
        # Sticky = initial job require OR proxy present: consented direct
        # (proxy_url=None) with the sticky snapshot stages True; legacy
        # unflagged staging stays False.
        import json

        from core.tasks.omega_download_task import OmegaDownloadTask

        task = OmegaDownloadTask()
        out_dir = Path(self.tmp) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        task.download_dir = str(out_dir)
        gd = {"appid": "480", "manifests": {"481": "999"}}
        intent, staged = task._stage_intent_before_launch(
            gd, ["481"], PreparedDownload(), None, is_resume=False, proxy_required_sticky=True
        )
        self.assertTrue(intent["proxy_required"])
        on_disk = json.loads(Path(staged).read_text())
        self.assertTrue(on_disk["proxy_required"])

        gd2 = {"appid": "480", "manifests": {"481": "999"}}
        intent2, _staged2 = task._stage_intent_before_launch(
            gd2, ["481"], PreparedDownload(), None, is_resume=False
        )
        self.assertFalse(intent2["proxy_required"])

    def test_build_argv_direct_flag_per_attempt_only(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        task = OmegaDownloadTask()
        task.download_dir = self.tmp
        fs = FakeSettings({"download_speed_limit_mbps": 0})
        gd = {"appid": "480"}
        consented = task._build_argv(
            "/bin/omega_factor", gd, PreparedDownload(), None, fs, allow_direct_resume=True
        )
        self.assertIn("--allow-direct-resume", consented)
        legacy = task._build_argv(
            "/bin/omega_factor", gd, PreparedDownload(), None, fs, allow_direct_resume=False
        )
        self.assertNotIn("--allow-direct-resume", legacy)
        proxied = task._build_argv(
            "/bin/omega_factor", gd, PreparedDownload(), "socks5h://127.0.0.1:1080", fs,
            allow_direct_resume=True,
        )
        self.assertIn("-proxy", proxied)
        self.assertNotIn("--allow-direct-resume", proxied)

    def test_capability_probe_flags_stale_worker_missing_direct_token(self):
        from core.tasks.omega_download_task import _worker_missing_capabilities

        def _script(name, help_line):
            p = Path(self.tmp) / name
            p.write_text(f"#!/bin/sh\necho '{help_line}'\n")
            os.chmod(p, 0o755)
            return str(p)

        all_tokens = (
            "omega_factor -intent -expected-job -expected-intent "
            "-remaining-only -speed-limit --allow-direct-resume"
        )
        stale_tokens = (
            "omega_factor -intent -expected-job -expected-intent "
            "-remaining-only -speed-limit"
        )
        good = _script("omega_good", all_tokens)
        stale = _script("omega_stale", stale_tokens)
        self.assertEqual(
            _worker_missing_capabilities(good, ["--allow-direct-resume"]), []
        )
        self.assertEqual(
            _worker_missing_capabilities(stale, ["--allow-direct-resume"]),
            ["--allow-direct-resume"],
        )
        # Token absent from argv: stale worker is not flagged for it.
        self.assertEqual(_worker_missing_capabilities(stale, ["-intent"]), [])


class TestDDMRequiredGate(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="ddm-required-gate-")

    def _run_ddm(self, game_data):
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = DownloadDepotsTask()
        errors, completed = [], []
        task.error.connect(errors.append)
        task.completed.connect(lambda: completed.append(1))
        calls = {"dotnet": [], "setup": [], "prep": []}

        def fake_dotnet():
            calls["dotnet"].append(1)
            return True

        def fake_setup(*a, **kw):
            calls["setup"].append(kw)
            return None

        def fake_prep(*a, **kw):
            calls["prep"].append(kw)
            return [], [], [0]

        with patch(
            "core.tasks.download_depots_task.ensure_dotnet_availability",
            side_effect=fake_dotnet,
        ), patch.object(
            DownloadDepotsTask, "_setup_stealth_proxy", fake_setup
        ), patch.object(
            DownloadDepotsTask, "_prepare_downloads", fake_prep
        ):
            task.run(game_data, ["481"], self.tmp)
        return {"errors": errors, "completed": completed, "calls": calls}

    def test_flagged_ddm_refuses_before_dotnet_setup_prep(self):
        r = self._run_ddm({"appid": "480", "_require_proxy": True})
        self.assertEqual(r["calls"], {"dotnet": [], "setup": [], "prep": []})
        self.assertEqual(r["completed"], [])
        self.assertEqual(len(r["errors"]), 1)
        self.assertIs(r["errors"][0][0], RuntimeError)
        self.assertIn("required stealth route", r["errors"][0][1])
        self.assertIn("DepotDownloaderMod", r["errors"][0][1])

    def test_unflagged_ddm_gate_skipped_dotnet_reached(self):
        r = self._run_ddm({"appid": "480"})
        self.assertEqual(len(r["calls"]["dotnet"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
