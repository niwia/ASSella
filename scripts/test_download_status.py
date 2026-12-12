#!/usr/bin/env python3
"""Download-status session: headless decisions + real TaskManager wiring.

The plain session (``core.download_status``) is driven with a recording
fake host; the production path is driven through the real
``TaskManager._start_download`` / ``_continue_start_download`` dispatch
with only the task runner and download task faked, and a real
``UIStateManager`` Qt adapter over fake widgets (no MainWindow).
"""

import dataclasses
import os
import sys
import tempfile
import threading
import unittest
from enum import Flag, auto
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core.download_status import (  # noqa: E402
    CANCELLING,
    COMPLETED,
    FAILED,
    IDLE,
    PAUSED,
    RUNNING,
    DownloadPrompt,
    DownloadStatusSession,
    DownloadStatusState,
)


class FakeHost:
    def __init__(self, answers=None):
        self.renders = []
        self.prompts = []
        self.errors = []
        self.answers = {"cancel": [], "delete_on_cancel": []}
        for kind, values in (answers or {}).items():
            self.answers[kind] = list(values)
        # Optional callable(prompt) run inside ask(), i.e. while the
        # modal would be open, before the answer is returned.
        self.hook = None

    def render(self, state):
        self.renders.append(state)

    def ask(self, prompt):
        self.prompts.append(prompt)
        queued = self.answers.get(prompt.kind) or []
        answer = queued.pop(0) if queued else prompt.default
        if self.hook is not None:
            self.hook(prompt)
        return answer

    def show_error(self, title, message):
        self.errors.append((title, message))


class DownloadStatusSessionTests(unittest.TestCase):
    def _session(self, answers=None):
        host = FakeHost(answers)
        return DownloadStatusSession(host), host

    def _hooked_session(self, answers, hook):
        host = FakeHost(answers)
        session = DownloadStatusSession(host)
        host.hook = lambda prompt: hook(prompt, session)
        return session, host

    def test_start_progress_speed_pause_resume(self):
        session, host = self._session()
        state = session.start("Game", job_label="Game.zip")
        self.assertEqual(state.phase, RUNNING)
        self.assertEqual(state.progress, 0)
        self.assertTrue(state.progress_visible)
        self.assertTrue(state.speed_visible)
        self.assertFalse(state.controls_visible)
        self.assertEqual(state.status_text, "Downloading: Game")

        session.show_controls()
        self.assertTrue(session.state.controls_visible)
        self.assertEqual(session.state.pause_label, "Pause")

        session.set_progress(42.9)
        self.assertEqual(session.state.progress, 42)
        session.set_progress(999)
        self.assertEqual(session.state.progress, 100)
        session.set_speed("3.5 MB/s")
        self.assertEqual(session.state.speed_text, "3.5 MB/s")

        toggled = []
        self.assertTrue(session.toggle_pause(toggled.append))
        self.assertEqual(toggled, [True])
        self.assertEqual(session.state.phase, PAUSED)
        self.assertEqual(session.state.pause_label, "Resume")
        self.assertEqual(session.state.status_text, "Paused: Game.zip")

        self.assertFalse(session.toggle_pause(toggled.append))
        self.assertEqual(toggled, [True, False])
        self.assertEqual(session.state.phase, RUNNING)
        self.assertEqual(session.state.status_text, "Downloading: Game.zip")
        self.assertEqual(host.renders[-1], session.state)

    def test_verify_verb_and_toggle_side_effect_failure_keeps_state(self):
        session, _ = self._session()
        session.start("Game", job_type="verify", job_label="Game")
        self.assertEqual(session.state.status_text, "Validating: Game")

        def boom(_paused):
            raise RuntimeError("task gone")

        with self.assertRaises(RuntimeError):
            session.toggle_pause(boom)
        self.assertEqual(session.state.phase, RUNNING)
        session.reset()
        self.assertIsNone(session.toggle_pause())

    def test_cancel_decline_changes_nothing(self):
        session, host = self._session({"cancel": ["no"]})
        session.start("Game", job_label="Game")
        session.set_progress(10)
        before = session.state
        decision = session.request_cancel("Game")
        self.assertFalse(decision.confirmed)
        self.assertIsNone(decision.delete_on_cancel)
        self.assertEqual(session.state, before)
        self.assertEqual([p.kind for p in host.prompts], ["cancel"])
        self.assertEqual(host.prompts[0].default, "no")

    def test_cancel_confirm_delete_yes(self):
        session, host = self._session(
            {"cancel": ["yes"], "delete_on_cancel": ["yes"]}
        )
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game")
        self.assertTrue(decision.confirmed)
        self.assertIs(decision.delete_on_cancel, True)
        self.assertEqual(session.state.phase, CANCELLING)
        self.assertIs(session.state.delete_on_cancel, True)
        self.assertEqual(
            [p.kind for p in host.prompts], ["cancel", "delete_on_cancel"]
        )
        self.assertEqual(host.prompts[1].default, "yes")
        self.assertEqual(
            host.prompts[1].message,
            "Delete partially downloaded files for this job?",
        )

    def test_cancel_confirm_keep_files(self):
        session, _ = self._session(
            {"cancel": ["yes"], "delete_on_cancel": ["no"]}
        )
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game")
        self.assertTrue(decision.confirmed)
        self.assertIs(decision.delete_on_cancel, False)

    def test_cancel_existing_install_never_asks_delete(self):
        session, host = self._session({"cancel": ["yes"]})
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game", existing_install=True)
        self.assertTrue(decision.confirmed)
        self.assertIs(decision.delete_on_cancel, False)
        self.assertEqual([p.kind for p in host.prompts], ["cancel"])

    def test_cancelling_default_keep_set_before_delete_prompt(self):
        seen = {}

        def hook(prompt, session):
            if prompt.kind == "delete_on_cancel":
                seen["phase"] = session.state.phase
                seen["delete_on_cancel"] = session.state.delete_on_cancel

        session, _ = self._hooked_session(
            {"cancel": ["yes"], "delete_on_cancel": ["yes"]}, hook
        )
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game")
        # Already cancelling (keeping files) while the delete modal is
        # open, so a completion delivered then cannot finalise as success.
        self.assertEqual(
            seen, {"phase": CANCELLING, "delete_on_cancel": False}
        )
        self.assertTrue(decision.confirmed)
        self.assertIs(decision.delete_on_cancel, True)
        self.assertIs(session.state.delete_on_cancel, True)

    def test_completion_during_cancel_prompt_aborts(self):
        def hook(prompt, session):
            if prompt.kind == "cancel":
                session.complete()

        session, host = self._hooked_session({"cancel": ["yes"]}, hook)
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game")
        self.assertFalse(decision.confirmed)
        self.assertIsNone(decision.delete_on_cancel)
        self.assertEqual(session.state.phase, COMPLETED)
        self.assertEqual([p.kind for p in host.prompts], ["cancel"])

    def test_reset_and_replace_during_delete_prompt_aborts(self):
        def hook(prompt, session):
            if prompt.kind == "delete_on_cancel":
                session.reset()
                session.start("Other", job_label="Other")

        session, host = self._hooked_session(
            {"cancel": ["yes"], "delete_on_cancel": ["yes"]}, hook
        )
        session.start("Game", job_label="Game")
        decision = session.request_cancel("Game")
        # The replacement job's session is untouched: still running,
        # no cancelling phase or delete choice applied to it.
        self.assertFalse(decision.confirmed)
        self.assertIsNone(decision.delete_on_cancel)
        self.assertEqual(session.state.phase, RUNNING)
        self.assertEqual(session.state.status_text, "Downloading: Other")
        self.assertIsNone(session.state.delete_on_cancel)
        self.assertEqual(
            [p.kind for p in host.prompts], ["cancel", "delete_on_cancel"]
        )

    def test_complete_fail_and_reset(self):
        session, host = self._session()
        session.start("Game", job_label="Game")
        session.set_progress(80)
        session.complete()
        self.assertEqual(session.state.phase, COMPLETED)
        self.assertEqual(session.state.progress, 100)
        session.reset()
        self.assertEqual(session.state, DownloadStatusState())
        self.assertEqual(session.state.phase, IDLE)

        session.start("Game", job_label="Game")
        session.fail(ValueError("kaput"))
        self.assertEqual(session.state.phase, FAILED)
        self.assertEqual(host.errors, [("Error", "An error occurred: kaput")])

        session.start("Game", job_label="Game")
        session.mark_cancelling()
        session.complete(cancelled=True)
        self.assertEqual(session.state.phase, CANCELLING)

    def test_state_is_immutable_snapshot(self):
        session, _ = self._session()
        state = session.start("Game", job_label="Game")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            state.progress = 5


class FakeSettings:
    def __init__(self, values=None):
        self._v = dict(values or {})

    def value(self, key, default=None, type=None):
        v = self._v.get(key, default)
        if type is bool:
            return bool(v)
        return v


class FakeWidget:
    def __init__(self):
        self.visible = False
        self.text = ""
        self.value = None
        self.range = None
        self.tooltip = ""

    def setVisible(self, v):
        self.visible = bool(v)

    def setText(self, t):
        self.text = t

    def setValue(self, v):
        self.value = v

    def setRange(self, lo, hi):
        self.range = (lo, hi)

    def setToolTip(self, t):
        self.tooltip = t


class FakeBox:
    """Stands in for ThemedMessageBox inside ui_state_manager."""

    # Real Flag: the adapter combines buttons with ``Yes | No``.
    class StandardButton(Flag):
        Yes = auto()
        No = auto()
        Ok = auto()
    answers = []
    questions = []
    criticals = []
    # Optional callable(title) run inside question(), i.e. while the
    # modal would be open, before the queued answer is returned.
    hook = None

    @classmethod
    def question(cls, parent, title, text, buttons, default):
        cls.questions.append((title, text, default))
        if cls.hook is not None:
            cls.hook(title)
        return cls.answers.pop(0) if cls.answers else default

    @classmethod
    def critical(cls, parent, title, text):
        cls.criticals.append((title, text))
        return cls.StandardButton.Ok


class _RunnerRecorder:
    instances = []

    def __init__(self, *a, **kw):
        self.run_calls = []
        self.cleanup_complete = MagicMock()
        type(self).instances.append(self)

    def run(self, fn, *args, **kwargs):
        self.run_calls.append((fn, args, kwargs))
        # The real TaskRunner executes fn on a worker; invoke it here so
        # FakeTask.run actually records its arguments.
        if not ({"on_finished", "on_error"} & set(kwargs)):
            fn(*args)
        return MagicMock()


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class ProductionWiringTests(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="download-status-")
        _RunnerRecorder.instances = []
        FakeBox.answers = []
        FakeBox.questions = []
        FakeBox.criticals = []
        FakeBox.hook = None
        self._make_fake_task()

    def _make_fake_task(self):
        from PyQt6.QtCore import QObject, pyqtSignal

        outer = self

        class FakeTask(QObject):
            progress = pyqtSignal(str)
            progress_percentage = pyqtSignal(int)
            speed_update = pyqtSignal(str)
            completed = pyqtSignal()
            error = pyqtSignal(object)

            def __init__(self):
                super().__init__()
                self.is_running_flag = True
                self.toggles = []
                self.stopped = False
                self.run_args = None
                outer.fake_task = self

            def run(self, game_data, selected, dest):
                self.run_args = (game_data, selected, dest)
                return None

            def toggle_pause(self, paused):
                self.toggles.append(bool(paused))

            def stop(self):
                self.stopped = True
                self.is_running_flag = False

        self._FakeTask = FakeTask

    def _tm(self):
        from managers.task_manager import TaskManager
        from managers.ui_state_manager import UIStateManager

        tm = TaskManager.__new__(TaskManager)
        tm.settings = FakeSettings(
            {"library_mode": False, "generate_achievements": False}
        )
        tm.game_data = {
            "appid": "480",
            "game_name": "Game",
            "job_type": "download",
            "download_backend": "assella",
            "depots": {"481": {}},
        }
        tm.current_job = "Game"
        tm.current_job_metadata = {}
        tm.is_processing = True
        tm.is_cancelling = False
        tm.is_download_paused = False
        tm._job_failed = False
        tm._error_reported_for_job = False
        tm._finalize_cancel_event = threading.Event()
        tm._is_handoff_job = False
        tm._job_steps_completed = set()
        tm._slscheevo_ran = False
        tm._slscheevo_error = False
        tm._steamless_ran = False
        tm._steamless_error = False
        tm._steamless_progress_log = []
        tm._last_installed_game = None
        tm.download_task = None
        tm.zip_task = None
        tm.workshop_task = None
        tm.achievement_task = None
        tm.steamless_task = None
        tm.speed_monitor_task = None
        tm.download_runner = None
        tm.workshop_runner = None
        tm.zip_task_runner = None
        tm.STATUS_OK = "#00FF00"
        tm.STATUS_IN_PROGRESS = "#FFA500"
        tm.STATUS_ERROR = "#FF0000"
        tm.STATUS_NOT_RUN = "accent"

        # Real QObject window + receiver: queued signal delivery to a bare
        # __new__ TaskManager (no C++ QObject init) is silently dropped.
        from PyQt6.QtCore import QObject

        class FakeWindow(QObject):
            pass

        mw = FakeWindow()
        mw.settings = tm.settings
        mw.accent_color = "#6c5ce7"
        mw.progress_bar = FakeWidget()
        mw.speed_label = FakeWidget()
        mw.drop_text_label = FakeWidget()
        mw.media_pause_button = FakeWidget()
        mw.media_cancel_button = FakeWidget()
        mw._sep_label = FakeWidget()
        mw.simplified_terminal = None
        mw.bottom_titlebar = None
        mw.job_queue = SimpleNamespace(
            check_if_safe_to_start_next_job=lambda: None
        )
        QObject.__init__(tm, mw)
        ui_state = UIStateManager.__new__(UIStateManager)
        ui_state.main_window = mw
        ui_state.settings = tm.settings
        ui_state.pause_button = None
        ui_state.cancel_button = None
        mw.ui_state = ui_state
        tm.main_window = mw
        tm._select_download_task_for_job = lambda: self._FakeTask()
        return tm

    def _start(self, tm):
        with patch(
            "managers.task_manager.is_slssteam_mode_enabled",
            return_value=False,
        ), patch("managers.task_manager.TaskRunner", _RunnerRecorder):
            from managers.task_manager import TaskManager

            TaskManager._start_download(tm, ["481"], self.tmp)
        self.app.processEvents()

    def _drain(self):
        self.app.processEvents()
        self.app.processEvents()

    def _replace_job_same_path(self, tm):
        """End the current job and start a new one at the same path."""
        from managers.task_manager import TaskManager

        game_data = dict(tm.game_data or {})
        TaskManager.job_finished(tm)
        tm.game_data = game_data
        tm.current_job = "Game"
        tm.is_processing = True
        self._start(tm)

    def test_start_progress_speed_pause_resume_cancel_keep_reset(self):
        tm = self._tm()
        self._start(tm)
        task = self.fake_task
        mw = tm.main_window
        session = tm._download_status_session()
        self.assertEqual(session.state.phase, RUNNING)
        self.assertEqual(mw.progress_bar.value, 0)
        self.assertTrue(mw.progress_bar.visible)
        self.assertTrue(mw.speed_label.visible)
        self.assertEqual(mw.drop_text_label.text, "Downloading: Game")
        self.assertTrue(mw.media_pause_button.visible)
        self.assertEqual(task.run_args[1:], (["481"], self.tmp))
        self.assertEqual(len(_RunnerRecorder.instances), 1)

        task.progress_percentage.emit(42)
        task.speed_update.emit("3.5 MB/s")
        self._drain()
        self.assertEqual(mw.progress_bar.value, 42)
        self.assertEqual(mw.speed_label.text, "3.5 MB/s")

        from managers.task_manager import TaskManager

        TaskManager.toggle_pause(tm)
        self.assertEqual(task.toggles, [True])
        self.assertTrue(session.state.paused)
        self.assertTrue(tm.is_download_paused)
        self.assertEqual(mw.media_pause_button.text, "Resume")
        self.assertEqual(mw.drop_text_label.text, "Paused: Game")

        TaskManager.toggle_pause(tm)
        self.assertEqual(task.toggles, [True, False])
        self.assertEqual(session.state.phase, RUNNING)
        self.assertEqual(mw.media_pause_button.text, "Pause")
        self.assertEqual(mw.drop_text_label.text, "Downloading: Game")

        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            # Decline: nothing stops, no second prompt.
            FakeBox.answers = [FakeBox.StandardButton.No]
            TaskManager.cancel_current_job(tm)
            self.assertFalse(task.stopped)
            self.assertFalse(tm.is_cancelling)
            self.assertEqual(len(FakeBox.questions), 1)
            self.assertEqual(FakeBox.questions[0][0], "Cancel Job")

            # Confirm + keep files.
            FakeBox.answers = [
                FakeBox.StandardButton.Yes,
                FakeBox.StandardButton.No,
            ]
            TaskManager.cancel_current_job(tm)
        self.assertTrue(task.stopped)
        self.assertTrue(tm.is_cancelling)
        self.assertIs(tm._delete_files_on_cancel, False)
        self.assertEqual(session.state.phase, CANCELLING)
        self.assertEqual(len(FakeBox.questions), 3)
        self.assertEqual(FakeBox.questions[2][0], "Cancel Download")

        task.completed.emit()
        self._drain()
        self.assertEqual(session.state, DownloadStatusState())
        self.assertFalse(mw.progress_bar.visible)
        self.assertFalse(mw.speed_label.visible)
        self.assertFalse(mw.media_pause_button.visible)
        self.assertFalse(tm.is_processing)

    def test_success_completion_reaches_finalize_at_100_then_reset(self):
        from managers.finalize import PostInstallMixin
        from managers.task_manager import TaskManager

        tm = self._tm()
        self._start(tm)
        seen = {}

        def fake_finalize(self_):
            seen["phase"] = self_._download_status_session().state.phase
            seen["progress"] = self_._download_status_session().state.progress
            TaskManager.job_finished(self_)

        self.fake_task.progress_percentage.emit(80)
        self._drain()
        with patch.object(PostInstallMixin, "_on_download_complete", fake_finalize):
            self.fake_task.completed.emit()
            self._drain()
        self.assertEqual(seen, {"phase": COMPLETED, "progress": 100})
        self.assertEqual(tm._download_status_session().state, DownloadStatusState())
        self.assertFalse(tm.main_window.progress_bar.visible)

    def test_cancel_decline_leaves_everything_unchanged(self):
        from managers.task_manager import TaskManager

        tm = self._tm()
        self._start(tm)
        task = self.fake_task
        session = tm._download_status_session()
        before = (
            tm.is_cancelling,
            tm._finalize_cancel_event.is_set(),
            tm.is_awaiting_download_stop,
            getattr(tm, "_delete_files_on_cancel", None),
            session.state,
        )
        FakeBox.answers = [FakeBox.StandardButton.No]
        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            TaskManager.cancel_current_job(tm)
        self.assertEqual(
            (
                tm.is_cancelling,
                tm._finalize_cancel_event.is_set(),
                tm.is_awaiting_download_stop,
                getattr(tm, "_delete_files_on_cancel", None),
                session.state,
            ),
            before,
        )
        self.assertFalse(task.stopped)
        self.assertEqual(
            [q[0] for q in FakeBox.questions], ["Cancel Job"]
        )

    def test_completion_during_delete_question_no_finalize_or_delete(self):
        from managers.task_manager import TaskManager
        from utils.steam_manifest import get_game_directory

        tm = self._tm()
        self._start(tm)
        task = self.fake_task
        session = tm._download_status_session()
        game_dir = get_game_directory(self.tmp, tm.game_data)
        os.makedirs(game_dir, exist_ok=True)
        sentinel = Path(game_dir) / "partial.bin"
        sentinel.write_bytes(b"partial")

        seen = {}

        def hook(title):
            if title != "Cancel Download":
                return
            # Everything must already read as cancelling (keep files)
            # before the delete question is answered.
            seen["is_cancelling"] = tm.is_cancelling
            seen["finalize_set"] = tm._finalize_cancel_event.is_set()
            seen["awaiting"] = tm.is_awaiting_download_stop
            seen["delete"] = getattr(tm, "_delete_files_on_cancel", None)
            seen["phase"] = session.state.phase
            seen["session_delete"] = session.state.delete_on_cancel
            task.completed.emit()
            self._drain()

        FakeBox.hook = hook
        FakeBox.answers = [
            FakeBox.StandardButton.Yes,
            FakeBox.StandardButton.Yes,
        ]
        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            TaskManager.cancel_current_job(tm)

        self.assertEqual(
            seen,
            {
                "is_cancelling": True,
                "finalize_set": True,
                "awaiting": True,
                "delete": False,
                "phase": CANCELLING,
                "session_delete": False,
            },
        )
        # The completion took the cancel branch (job finished + reset);
        # the success finalize path never ran, and the late "yes" to
        # the delete question neither stopped nor deleted anything.
        self.assertEqual(session.state, DownloadStatusState())
        self.assertFalse(tm.is_processing)
        self.assertNotEqual(
            tm.main_window.drop_text_label.text,
            "Finalizing installation...",
        )
        self.assertFalse(task.stopped)
        self.assertTrue(sentinel.exists())
        self.assertIsNone(getattr(tm, "_delete_files_on_cancel", None))
        self.assertEqual(
            [q[0] for q in FakeBox.questions],
            ["Cancel Job", "Cancel Download"],
        )

    def test_replacement_during_cancel_question_same_path_untouched(self):
        from managers.task_manager import TaskManager

        tm = self._tm()
        self._start(tm)
        task1 = self.fake_task
        session = tm._download_status_session()

        def hook(title):
            if title == "Cancel Job":
                self._replace_job_same_path(tm)

        FakeBox.hook = hook
        FakeBox.answers = [
            FakeBox.StandardButton.Yes,
            FakeBox.StandardButton.Yes,
        ]
        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            TaskManager.cancel_current_job(tm)

        task2 = self.fake_task
        self.assertIsNot(task2, task1)
        self.assertFalse(task1.stopped)
        self.assertFalse(task2.stopped)
        # No delete prompt for the ended job, replacement untouched.
        self.assertEqual(
            [q[0] for q in FakeBox.questions], ["Cancel Job"]
        )
        self.assertEqual(session.state.phase, RUNNING)
        self.assertIsNone(session.state.delete_on_cancel)
        self.assertFalse(tm.is_cancelling)
        self.assertFalse(tm._finalize_cancel_event.is_set())
        self.assertIsNone(getattr(tm, "_delete_files_on_cancel", None))
        self.assertIs(tm.download_task, task2)
        self.assertEqual(tm.current_job, "Game")

    def test_replacement_during_delete_question_same_path_untouched(self):
        from managers.task_manager import TaskManager

        tm = self._tm()
        self._start(tm)
        task1 = self.fake_task
        session = tm._download_status_session()
        seen = {}

        def hook(title):
            if title != "Cancel Download":
                return
            seen["is_cancelling"] = tm.is_cancelling
            seen["finalize_set"] = tm._finalize_cancel_event.is_set()
            seen["delete"] = getattr(tm, "_delete_files_on_cancel", None)
            seen["phase"] = session.state.phase
            self._replace_job_same_path(tm)

        FakeBox.hook = hook
        FakeBox.answers = [
            FakeBox.StandardButton.Yes,
            FakeBox.StandardButton.Yes,
        ]
        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            TaskManager.cancel_current_job(tm)

        task2 = self.fake_task
        self.assertEqual(
            seen,
            {
                "is_cancelling": True,
                "finalize_set": True,
                "delete": False,
                "phase": CANCELLING,
            },
        )
        self.assertIsNot(task2, task1)
        self.assertFalse(task1.stopped)
        self.assertFalse(task2.stopped)
        self.assertEqual(
            [q[0] for q in FakeBox.questions],
            ["Cancel Job", "Cancel Download"],
        )
        # Replacement (same job path) is still simply running: not
        # cancelling, not marked for deletion, never stopped.
        self.assertEqual(session.state.phase, RUNNING)
        self.assertIsNone(session.state.delete_on_cancel)
        self.assertFalse(tm.is_cancelling)
        self.assertFalse(tm._finalize_cancel_event.is_set())
        self.assertIsNone(getattr(tm, "_delete_files_on_cancel", None))
        self.assertIs(tm.download_task, task2)
        self.assertEqual(tm.current_job, "Game")

    def test_error_dialog_and_reset(self):
        from managers.task_manager import TaskManager

        tm = self._tm()
        self._start(tm)
        with patch("managers.ui_state_manager.ThemedMessageBox", FakeBox):
            TaskManager._handle_task_error(tm, (ValueError, "kaput", None))
        self.assertEqual(
            FakeBox.criticals, [("Error", "An error occurred: kaput")]
        )
        self.assertEqual(tm._download_status_session().state, DownloadStatusState())
        self.assertFalse(tm.is_processing)


if __name__ == "__main__":
    unittest.main()
