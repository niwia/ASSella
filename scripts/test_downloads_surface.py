#!/usr/bin/env python3
"""Offline tests for the inline Downloads surface in ``MainWindow``.

A bare ``MainWindow.__new__`` shell is given a fake task manager / game
manager / settings, then the real ``_setup_ui`` layout and the real
production methods (``UIStateManager.render_download_status``,
``JobQueueManager._update_queue_display`` / move / remove, and the main
window's own toggle/open/close/bar sync) are driven offscreen with
fake tasks and queue rows.  No network, no downloads, no modal dialogs.

Run it like any other script:

    QT_QPA_PLATFORM=offscreen python3 scripts/test_downloads_surface.py

Set ``DOWNLOADS_SURFACE_SCREENSHOT=/path.png`` to also capture a
representative screenshot of the open surface (opt-in only).  Set
``IDLE_SCREEN_DIR=/path/to/dir`` to capture the 800x410 idle surface in
dark and light themes plus the active footer (opt-in only).
"""

import os
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Isolate QSettings (read by a few real widgets built by _setup_ui).
os.environ.setdefault(
    "XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="downloads-surface-config-")
)
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from core.download_status import (  # noqa: E402
    COMPLETED,
    FAILED,
    IDLE,
    PAUSED,
    RUNNING,
    DownloadStatusState,
)
from ui.widgets.downloads_surface import DownloadsSurface, numeric_appid  # noqa: E402


class FakeSettings:
    def __init__(self, values=None):
        self._v = dict(values or {})

    def value(self, key, default=None, type=None):  # noqa: A002 - Qt signature
        result = self._v.get(key, default)
        if type is bool:
            return bool(result)
        return result

    def contains(self, key):
        return key in self._v

    def setValue(self, key, value):  # noqa: N802 - Qt signature
        self._v[key] = value


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def running_state(**overrides):
    values = dict(
        phase=RUNNING,
        progress=42,
        speed_text="3.5 MB/s",
        status_text="Downloading: Game Alpha",
        controls_visible=True,
        progress_visible=True,
        speed_visible=True,
        pause_label="Pause",
    )
    values.update(overrides)
    return DownloadStatusState(**values)


class DownloadsSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._windows = []
        self.tmp = tempfile.mkdtemp(prefix="downloads-surface-")
        self.window = self.make_window()

    def tearDown(self):
        for window in self._windows:
            window.close()
            window.deleteLater()
        self._windows = []
        self.app.processEvents()

    # -- bare real-layout window with fakes --------------------------------

    def make_window(self):
        from PyQt6.QtCore import QObject, QTimer, Qt
        from PyQt6.QtWidgets import QMainWindow

        from managers.job_queue_manager import JobQueueManager
        from managers.ui_state_manager import UIStateManager
        from ui.main_window import MainWindow

        outer = self

        class FakeTaskManager(QObject):
            def __init__(self, parent):
                super().__init__(parent)
                self.is_processing = False
                self.toggle_calls = 0
                self.cancel_calls = 0
                self.paused = False
                # Obscure numeric AppIDs: no cached artwork exists for them,
                # so the preview stays on its gradient fallback offline.
                self.game_data = {
                    "appid": "987654321",
                    "game_name": "Game Alpha",
                    "job_type": "download",
                }
                self.current_job_metadata = {
                    "appid": "987654321",
                    "game_name": "Game Alpha",
                }
                self.current_job = "Game Alpha.zip"

            def toggle_pause(self):
                self.toggle_calls += 1
                self.paused = not self.paused
                outer.window.ui_state.render_download_status(
                    outer._paused_state() if self.paused else running_state()
                )

            def cancel_current_job(self):
                self.cancel_calls += 1

            def cleanup(self):
                pass

        class FakeGameManager:
            def cleanup(self):
                pass

            def get_game(self, appid):
                return {"game_name": f"Game {appid}"} if str(appid) == "999" else None

        mw = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(mw)
        mw.settings = FakeSettings({"titlebar_position": "top"})
        mw.accent_color = "#a1c9fd"
        mw.background_color = "#111318"
        mw.task_manager = FakeTaskManager(mw)
        mw.ui_state = UIStateManager(mw)
        mw.job_queue = JobQueueManager(mw)
        mw.game_manager = None
        mw.downloads_bar = None
        mw.downloads_bar_wrapper = None
        mw.downloads_bar_name = None
        mw.downloads_bar_detail = None
        mw.downloads_bar_percent = None
        mw.downloads_bar_progress = None
        mw.downloads_bar_icon = None
        mw.downloads_surface = None
        mw._downloads_open = False
        mw._downloads_saved_visibility = None
        mw._downloads_last_state = None
        mw._downloads_active_info = ("", "", "", None)
        mw._downloads_queue_rows = []
        mw._downloads_queue_count = 0
        mw._downloads_escape_shortcut = None
        mw.main_container = None
        mw.main_layout = None
        mw.drop_zone_container = None
        mw.drop_zone_layout = None
        mw.status_pager = None
        mw.drop_text_label = None
        mw.active_hubcap_label = None
        mw.dashboard_widget = None
        mw.progress_container = None
        mw.progress_layout = None
        mw.progress_bar = None
        mw.speed_label = None
        mw.media_pause_button = None
        mw.media_cancel_button = None
        mw._sep_label = None
        mw.bottom_widget = None
        mw.bottom_layout = None
        mw.log_output = None
        mw.simplified_terminal = None
        mw.stacked_terminal_widget = None
        mw.resize_handles = {}
        mw.key_sequence = deque(maxlen=4)
        mw.sequence_timeout = QTimer(mw)
        mw.sequence_timeout.setSingleShot(True)
        mw.sequence_timeout.timeout.connect(mw.key_sequence.clear)

        mw._setup_ui()
        mw.game_manager = FakeGameManager()
        mw.resize(800, 520)
        mw.show()
        self.app.processEvents()
        self._windows.append(mw)
        return mw

    def _paused_state(self):
        return running_state(
            phase=PAUSED,
            speed_text="",
            speed_visible=False,
            status_text="Paused: Game Alpha",
            pause_label="Resume",
        )

    def _queue_jobs(self, *specs):
        """Install waiting jobs: (name, appid) pairs -> real queue display."""
        jobs = []
        for index, (name, appid) in enumerate(specs):
            jobs.append(
                {
                    "path": os.path.join(self.tmp, f"job{index}.zip"),
                    "metadata": {"game_name": name, "appid": appid},
                }
            )
        self.window.job_queue.job_queue = jobs
        self.window.job_queue._update_queue_display()
        self.app.processEvents()
        return jobs

    def _render_running(self):
        self.window.task_manager.is_processing = True
        state = running_state()
        self.window.ui_state.render_download_status(state)
        self.app.processEvents()
        return state

    def _bar_text(self):
        # Visible pill text only: name + percent (speed is tooltip-only).
        mw = self.window
        return f"{mw.downloads_bar_name.text()} {mw.downloads_bar_percent.text()}"

    # -- bottom bar idle / lazy ---------------------------------------------------

    def test_idle_bar_hidden_downloads_tab_entry_no_surface(self):
        mw = self.window
        self.assertIsNone(mw.downloads_surface)
        self.assertIsNone(mw.downloads_preview)
        # No idle noise: the bottom bar is hidden until work is active.
        self.assertFalse(mw.downloads_bar.isVisible())
        self.assertTrue(mw.downloads_bar.isHidden())
        # The always-available entry is the titlebar Downloads tab.
        self.assertEqual(mw.shell_downloads_button.text(), "Downloads")
        self.assertTrue(mw.shell_downloads_button.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        # Quotes/footer are gone entirely.
        self.assertIsNone(getattr(mw, "quote_label", None))
        self.assertIsNone(getattr(mw, "footer_widget", None))
        self.assertIsNone(getattr(mw, "downloads_button", None))

        mw.shell_downloads_button.setFocus()
        self.app.processEvents()
        self.assertTrue(mw.shell_downloads_button.hasFocus(), "Downloads tab is keyboard-focusable")

    def test_open_before_any_render_shows_idle_surface(self):
        from PyQt6.QtCore import Qt

        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        surface = mw.downloads_surface
        self.assertIsNotNone(surface)
        self.assertTrue(surface.isVisible())
        self.assertFalse(surface.is_window() if hasattr(surface, "is_window") else surface.isWindow())
        self.assertFalse(mw.main_container.isVisible())
        self.assertFalse(mw.bottom_widget.isVisible())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise
        self.assertTrue(mw.bottom_titlebar.isVisible())
        # No header/Back button; the surface itself is focusable for Escape.
        self.assertFalse(hasattr(surface, "back_button"))
        self.assertNotEqual(surface.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertTrue(surface.preview.empty_label.isVisible())
        self.assertTrue(surface.preview.settings_button.isVisible())
        mw.close_downloads_surface()
        self.app.processEvents()
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())

    def test_idle_sky_drift_lifecycle_on_surface(self):
        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        banner = mw.downloads_surface.preview.idle_banner
        self.assertTrue(banner._star_timer.isActive())
        self.assertEqual(banner._star_timer.interval(), 60)
        before = banner._star_elapsed
        banner._tick_stars()
        self.assertGreater(banner._star_elapsed, before)
        # A tick stays inside the star sky, never a full banner repaint.
        region = banner._star_region()
        self.assertLess(
            region.width() * region.height(), banner.width() * banner.height()
        )
        mw.close_downloads_surface()
        self.app.processEvents()
        self.assertFalse(banner._star_timer.isActive())

    # -- active bottom bar + existing widgets -------------------------------------

    def test_running_render_updates_progress_controls_and_bar(self):
        mw = self.window
        self._queue_jobs(("Next One", "987654322"), ("Next Two", "987654323"))
        # Queue-only: the bar appears showing just the name; the queued
        # count lives in the tooltip/accessible description, tab plain.
        self.assertTrue(mw.downloads_bar.isVisible())
        self.assertIsNone(mw.downloads_bar_detail)
        self.assertIsNone(mw.downloads_bar_progress)
        self.assertEqual(mw.downloads_bar_percent.text(), "")
        self.assertEqual(mw._downloads_bar_fill_percent, 0)
        self.assertIn("2 queued", mw.downloads_bar.toolTip())
        self.assertIn("2 queued", mw.downloads_bar.accessibleDescription())
        self.assertIn("Next One", mw.downloads_bar_name.text())
        self.assertEqual(mw.shell_downloads_button.text(), "Downloads")

        self._render_running()

        # Original widgets keep their behaviour, but the duplicate
        # progress section under Search is gone: its value still tracks,
        # it just is never shown.
        self.assertEqual(mw.progress_bar.value(), 42)
        self.assertFalse(mw.progress_bar.isVisible())
        self.assertEqual(mw.speed_label.full_text, "3.5 MB/s")
        # Icon-only Pause/Stop live inline in the bottom strip: no visible
        # text, glyph icon + word in tooltip/accessible name, real hit size.
        self.assertTrue(mw.downloads_bar.isAncestorOf(mw.media_pause_button))
        self.assertTrue(mw.downloads_bar.isAncestorOf(mw.media_cancel_button))
        for control, word in (
            (mw.media_pause_button, "Pause"),
            (mw.media_cancel_button, "Stop"),
        ):
            self.assertTrue(control.isVisible(), word)
            self.assertEqual(control.text(), "", f"{word} is icon-only")
            self.assertFalse(control.icon().isNull(), f"{word} has a glyph")
            self.assertEqual(control.toolTip(), word)
            self.assertEqual(control.accessibleName(), word)
            self.assertGreaterEqual(control.width(), 24, word)
            self.assertGreaterEqual(control.height(), 24, word)

        # Pill footer: name left, % immediately left of Pause, and the
        # whole pill fills to 42%. Speed/phase/queue are tooltip-only.
        self.assertEqual(mw.downloads_bar_name.text(), "Game Alpha")
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertIn("3.5 MB/s", mw.downloads_bar.toolTip())
        self.assertNotIn("3.5 MB/s", self._bar_text())
        self.assertIn("2 queued", mw.downloads_bar.toolTip())
        self.assertIn("2 queued", mw.downloads_bar.accessibleDescription())
        self.assertTrue(mw.downloads_bar.isVisible())
        self.assertEqual(mw._downloads_bar_fill_percent, 42)
        self.assertNotIn("qlineargradient", mw.downloads_bar.styleSheet().lower())
        # Rendering alone must not build the lazy surface.
        self.assertIsNone(mw.downloads_surface)
        # Inline controls are the hit target at their centres and act
        # without opening the surface.
        for control in (mw.media_pause_button, mw.media_cancel_button):
            self.assertIs(mw.childAt(control.mapTo(mw, control.rect().center())), control)
        mw.media_pause_button.click()
        self.app.processEvents()
        self.assertEqual(mw.task_manager.toggle_calls, 1)
        self.assertFalse(mw._downloads_open)
        # Paused: fill/percent freeze; word/tooltip carry the state and
        # the pause glyph becomes the Resume (play) affordance.
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertEqual(mw._downloads_bar_fill_percent, 42)
        self.assertNotIn("MB/s", mw.downloads_bar.toolTip())
        self.assertIn("Paused", mw.downloads_bar.toolTip())
        self.assertEqual(mw.media_pause_button.toolTip(), "Resume")
        self.assertEqual(mw.media_pause_button.accessibleName(), "Resume")
        self.assertEqual(mw.media_pause_button.text(), "")
        mw.media_cancel_button.click()
        self.app.processEvents()
        self.assertEqual(mw.task_manager.cancel_calls, 1)
        self.assertFalse(mw._downloads_open)

    def test_dashboard_stays_visible_during_download(self):
        mw = self.window
        self._render_running()
        mw.ui_state.update_queue_visibility(True, True)
        self.app.processEvents()
        self.assertTrue(mw.dashboard_widget.isVisible())
        self.assertTrue(mw.ui_state.queue_widget.isVisible())
        # Legacy hubcap label lives in the removed duplicate section.
        self.assertFalse(mw.active_hubcap_label.isVisible())
        self.assertTrue(mw.downloads_bar.isVisible())

    # -- open / Escape / reopen with the preview ------------------------------

    def test_open_shows_live_preview_and_escape_restores(self):
        from PyQt6.QtWidgets import QScrollArea

        mw = self.window
        self._queue_jobs(("Next One", "987654322"), ("Next Two", "987654323"))
        self._render_running()

        mw.downloads_bar.click()
        self.app.processEvents()

        surface = mw.downloads_surface
        self.assertIsInstance(surface, DownloadsSurface)
        self.assertIsInstance(surface.scroll_area, QScrollArea)
        self.assertIs(mw.downloads_preview, surface.preview)
        self.assertTrue(surface.isVisible())
        self.assertFalse(mw.main_container.isVisible())
        self.assertFalse(mw.bottom_widget.isVisible())
        # Active bar + titlebar stay reachable on the Downloads page.
        self.assertTrue(mw.downloads_bar.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        from PyQt6.QtCore import Qt

        self.assertNotEqual(surface.focusPolicy(), Qt.FocusPolicy.NoFocus)

        preview = surface.preview
        self.assertEqual(preview.title_label.text(), "Game Alpha")
        self.assertEqual(preview.percent_label.text(), "42%")
        self.assertEqual(preview.phase_label.text(), "Downloading")
        self.assertTrue(preview.pause_button.isVisible())
        self.assertTrue(preview.pause_button.isEnabled())
        self.assertTrue(preview.cancel_button.isEnabled())
        self.assertEqual(len(preview.queue_row_widgets), 2)
        self.assertEqual(
            surface._queue_rows,
            [("Next One", "Download", "987654322"), ("Next Two", "Download", "987654323")],
        )

        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        surface.setFocus()
        QTest.keyClick(surface, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(surface.isVisible())
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertTrue(mw.downloads_bar.hasFocus())
        self.assertEqual(mw._downloads_open, False)

    def test_pause_cancel_call_task_manager_once_per_click_after_reopen(self):
        mw = self.window
        self._queue_jobs(("Next One", "987654322"))
        self._render_running()

        for _round in range(3):
            if _round:
                mw.open_downloads_surface()
            else:
                mw.shell_downloads_button.click()
            self.app.processEvents()
            preview = mw.downloads_preview
            self.assertTrue(preview.pause_button.isEnabled())
            before = mw.task_manager.toggle_calls
            preview.pause_button.click()
            self.app.processEvents()
            self.assertEqual(mw.task_manager.toggle_calls, before + 1)
            # Fake toggle flips the session state; preview follows.
            self.assertEqual(preview.pause_button.text(), "Resume")
            self.assertIn("Paused", mw.downloads_bar.toolTip())
            self.assertNotIn("MB/s", mw.downloads_bar.toolTip())
            before_cancel = mw.task_manager.cancel_calls
            preview.cancel_button.click()
            self.app.processEvents()
            self.assertEqual(mw.task_manager.cancel_calls, before_cancel + 1)
            mw.close_downloads_surface()
            self.app.processEvents()
            # Reset the fake's paused flag for the next round.
            mw.task_manager.paused = False
            mw.ui_state.render_download_status(running_state())
            self.app.processEvents()

    def test_escape_closes_surface_and_restores(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        mw = self.window
        self._render_running()
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertTrue(mw._downloads_open)

        # Focus sits on the preview's Pause button; Escape must still
        # close via the window shortcut (not be swallowed by the button).
        mw.downloads_preview.pause_button.setFocus()
        self.app.processEvents()
        QTest.keyClick(mw.downloads_preview.pause_button, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertFalse(mw._downloads_open)
        self.assertFalse(mw.downloads_surface.isVisible())
        self.assertTrue(mw.main_container.isVisible())

    def test_reopen_after_render_while_closed_shows_current_state(self):
        mw = self.window
        self._render_running()
        mw.open_downloads_surface()
        mw.close_downloads_surface()
        # A later render arrives while the surface is closed.
        mw.ui_state.render_download_status(running_state(progress=77))
        self.app.processEvents()
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw.downloads_preview.percent_label.text(), "77%")
        self.assertTrue(mw.main_container.isHidden())

    # -- completion / idle ------------------------------------------------------

    def test_completion_then_idle_hides_bar(self):
        mw = self.window
        self._queue_jobs(("Next One", "987654322"))
        self._render_running()
        mw.open_downloads_surface()
        self.app.processEvents()

        mw.ui_state.render_download_status(
            running_state(
                phase=COMPLETED,
                progress=100,
                speed_text="",
                speed_visible=False,
                controls_visible=False,
                pause_label="Pause",
            )
        )
        self.app.processEvents()
        preview = mw.downloads_preview
        self.assertEqual(preview.percent_label.text(), "100%")
        self.assertEqual(preview.phase_label.text(), "Completed")
        self.assertFalse(preview.pause_button.isVisible())
        # Pill stays minimal (fill complete at 100%); the phase word is
        # tooltip/accessible-only.
        self.assertEqual(mw.downloads_bar_percent.text(), "100%")
        self.assertEqual(mw._downloads_bar_fill_percent, 100)
        self.assertIn("Completed", mw.downloads_bar.toolTip())

        mw.ui_state.render_download_status(DownloadStatusState())
        self.app.processEvents()
        # Idle with a queued job left: queue-only bar, no live status,
        # and the stale 100% progress line is cleared.
        self.assertTrue(mw.downloads_bar.isVisible())
        self.assertEqual(mw.downloads_bar_percent.text(), "")
        self.assertNotIn("Completed", mw.downloads_bar.toolTip())
        self.assertIn("1 queued", mw.downloads_bar.toolTip())
        self.assertEqual(mw._downloads_bar_fill_percent, 0)
        self.assertTrue(preview.empty_label.isVisible())

        mw.close_downloads_surface()
        mw.job_queue.job_queue = []
        mw.job_queue._update_queue_display()
        self.app.processEvents()
        self.assertFalse(mw.downloads_bar.isVisible())
        self.assertEqual(mw.shell_downloads_button.text(), "Downloads")

    def test_paused_bar_omits_speed_and_shows_paused(self):
        mw = self.window
        mw.ui_state.render_download_status(self._paused_state())
        self.app.processEvents()
        # Minimal pill: frozen percentage/fill only, no speed on screen;
        # "Paused" and the Resume affordance live in tooltip/accessible
        # + play glyph.
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertEqual(mw._downloads_bar_fill_percent, 42)
        self.assertIn("Paused", mw.downloads_bar.toolTip())
        self.assertIn("Game Alpha", mw.downloads_bar_name.text())
        self.assertNotIn("MB/s", self._bar_text())
        self.assertNotIn("MB/s", mw.downloads_bar.toolTip())
        self.assertEqual(mw.media_pause_button.text(), "")
        self.assertEqual(mw.media_pause_button.toolTip(), "Resume")
        self.assertEqual(mw.media_pause_button.accessibleName(), "Resume")
        self.assertFalse(mw.media_pause_button.icon().isNull())

    # -- queue reorder/remove preserved ----------------------------------------

    def test_queue_reorder_remove_syncs_preview_and_original_list(self):
        mw = self.window
        self._queue_jobs(
            ("Alpha", "987654331"), ("Bravo", "987654332"), ("Charlie", "987654333")
        )
        self._render_running()
        mw.open_downloads_surface()
        self.app.processEvents()

        queue_list = mw.ui_state.queue_list_widget
        self.assertEqual(
            [queue_list.item(i).text() for i in range(queue_list.count())],
            ["Alpha", "Bravo", "Charlie"],
        )

        queue_list.setCurrentRow(1)
        mw.job_queue.move_item_up()
        self.app.processEvents()
        self.assertEqual(
            [queue_list.item(i).text() for i in range(queue_list.count())],
            ["Bravo", "Alpha", "Charlie"],
        )
        self.assertEqual(
            [name for name, _action, _appid in mw.downloads_surface._queue_rows],
            ["Bravo", "Alpha", "Charlie"],
        )
        self.assertEqual(len(mw.downloads_preview.queue_row_widgets), 3)

        mw.job_queue.move_item_down()
        self.app.processEvents()
        self.assertEqual(
            [name for name, _a, _i in mw.downloads_surface._queue_rows],
            ["Alpha", "Bravo", "Charlie"],
        )

        queue_list.setCurrentRow(0)
        mw.job_queue.remove_item()
        self.app.processEvents()
        self.assertEqual(
            [queue_list.item(i).text() for i in range(queue_list.count())],
            ["Bravo", "Charlie"],
        )
        self.assertEqual(
            [name for name, _a, _i in mw.downloads_surface._queue_rows],
            ["Bravo", "Charlie"],
        )
        # Queued count and speed are tooltip-only now; the running
        # percentage stays visible on the pill.
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertIn("3.5 MB/s", mw.downloads_bar.toolTip())
        self.assertNotIn("3.5 MB/s", self._bar_text())
        self.assertIn("2 queued", mw.downloads_bar.toolTip())
        self.assertEqual(mw.shell_downloads_button.text(), "Downloads")

    def test_workshop_and_resume_queue_rows(self):
        mw = self.window
        mw.job_queue.job_queue = [
            {
                "id": "w1",
                "type": "workshop",
                "metadata": {"game_name": "Workshop: Mod"},
                "workshop_data": {
                    "display_name": "Workshop: Mod",
                    "wids": ["123"],
                },
            },
            {
                "id": "r1",
                "type": "resume_omega",
                "metadata": {"game_name": "Resumed Game (Resume)"},
                "resume_data": {
                    "game_data": {"appid": "987654777", "game_name": "Resumed Game"},
                    "selected_depots": [],
                    "dest_path": self.tmp,
                },
            },
        ]
        mw.job_queue._update_queue_display()
        self.app.processEvents()
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(
            mw.downloads_surface._queue_rows,
            [
                ("Workshop: Mod", "Workshop", None),
                ("Resumed Game (Resume)", "Resume", "987654777"),
            ],
        )

    # -- AppID hygiene ------------------------------------------------------------

    def test_numeric_appid_only(self):
        self.assertEqual(numeric_appid("480"), "480")
        self.assertEqual(numeric_appid(480), "480")
        self.assertEqual(numeric_appid(" 480 "), "480")
        for bad in ("0", 0, "Workshop", "N/A", "", None, True, 4.8, "48a"):
            self.assertIsNone(numeric_appid(bad), repr(bad))

        mw = self.window
        self._queue_jobs(("Real", "987654321"), ("Placeholder", "0"), ("Odd", "Workshop"))
        self.assertEqual(
            [row[2] for row in mw._downloads_queue_rows],
            ["987654321", None, None],
        )
        self._render_running()
        mw.open_downloads_surface()
        self.assertEqual(mw.downloads_surface._active[3], "987654321")
        self.assertIn("Game Alpha", mw.downloads_preview.title_label.text())

    # -- idle actions / footer styling ------------------------------------------------

    def test_idle_settings_forwarded_after_theme_rebuild(self):
        from unittest.mock import patch

        from PyQt6.QtCore import pyqtSignal
        from PyQt6.QtWidgets import QWidget

        class FakePreview(QWidget):
            pause_requested = pyqtSignal()
            cancel_requested = pyqtSignal()
            settings_requested = pyqtSignal()

            def __init__(self, parent=None, *, background="#111318", accent="#a1c9fd"):
                super().__init__(parent)
                self.idle_calls = []

            def set_idle_actions_enabled(self, enabled):
                self.idle_calls.append(bool(enabled))

            def render(self, state):
                pass

            def set_active(self, name, subtitle="", detail="", *, appid=None):
                pass

            def set_queue(self, rows):
                pass

        with patch("ui.widgets.downloads_preview.DownloadsPreview", FakePreview):
            surface = DownloadsSurface(background="#111318", accent="#a1c9fd")
            self._windows.append(surface)
            self.assertEqual(surface.preview.idle_calls, [True])

            forwarded = []
            surface.settings_requested.connect(lambda: forwarded.append("settings"))
            surface.preview.settings_requested.emit()
            self.assertEqual(forwarded, ["settings"])

            old_preview = surface.preview
            self.assertTrue(surface.apply_theme("#201510", "#ff8800"))
            self.assertIsNot(surface.preview, old_preview)
            self.assertEqual(surface.preview.idle_calls, [True])
            surface.preview.settings_requested.emit()
            self.assertEqual(forwarded, ["settings", "settings"])

    def test_idle_settings_action_opens_settings_exactly_once(self):
        from unittest.mock import Mock

        mw = self.window
        surface = mw._ensure_downloads_surface()
        mw.open_settings = Mock()

        self.assertFalse(hasattr(surface, "add_game_requested"))
        surface.settings_requested.emit()
        mw.open_settings.assert_called_once_with(initial_tab="Downloads")

        # Re-ensuring the same surface must not duplicate the connections.
        self.assertIs(mw._ensure_downloads_surface(), surface)
        surface.settings_requested.emit()
        self.assertEqual(mw.open_settings.call_count, 2)

    def test_active_footer_is_tinted_with_accent_tray_icon(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QColor

        from utils.color_utils import get_contrast_ratio

        mw = self.window
        self._render_running()
        icon = mw.downloads_bar_icon
        self.assertIsNotNone(icon)
        self.assertFalse(icon.pixmap().isNull())
        self.assertTrue(icon.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        # No cached artwork for the fake AppID: the tray glyph is the
        # fallback, and the wrapper stays transparent so the central
        # widget's cascading QSS cannot cover the pill fill.
        self.assertEqual(mw._downloads_artwork_shown, None)
        self.assertEqual(icon.accessibleName(), "Download")
        self.assertIn("transparent", mw.downloads_bar_wrapper.styleSheet().lower())
        # Flat square-cornered edge-to-edge bar (height 56 -> radius 0)
        # with one solid accent background and no border.
        self.assertIn("border-radius: 0px", mw.downloads_bar.styleSheet().lower())
        self.assertNotIn("border-radius: 28px", mw.downloads_bar.styleSheet().lower())
        self.assertNotIn("qlineargradient", mw.downloads_bar.styleSheet().lower())
        self.assertIn("border: none", mw.downloads_bar.styleSheet().lower())
        self.assertIn(
            f"background: {mw.accent_color.lower()}",
            mw.downloads_bar.styleSheet().lower(),
        )
        # Accent fallback: fill is the contrast-adjusted accent, ink
        # reaches at least 3:1 on both fill and track.
        self.assertNotEqual(mw._downloads_bar_fill_hex, mw._downloads_bar_track_hex)
        self.assertGreaterEqual(
            get_contrast_ratio(mw._downloads_bar_fill_hex, mw._downloads_bar_ink_hex), 2.99
        )
        self.assertGreaterEqual(
            get_contrast_ratio(mw._downloads_bar_track_hex, mw._downloads_bar_ink_hex), 2.99
        )
        self.assertIn("transparent", mw.downloads_bar_icon.styleSheet().lower())
        self.assertIn("transparent", mw.downloads_bar_percent.styleSheet().lower())
        self.assertIn("font-size: 15px", mw.downloads_bar_percent.styleSheet().lower())
        # Seasonal painters in AnimatedProgressBar remain (only default flattened).
        _apb_source = (
            Path(__file__).resolve().parents[1] / "src/ui/animated_progress_bar.py"
        ).read_text()
        for marker in ("_draw_ghost", "_draw_pacman", "_draw_witch", "fog_grad"):
            self.assertIn(marker, _apb_source)
        # Square 40px thumbnail slot.
        self.assertEqual(icon.width(), 40)
        self.assertEqual(icon.height(), 40)

    def test_pill_fill_updates_with_percent_and_failed_clears(self):
        mw = self.window
        self._render_running()
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertNotIn("qlineargradient", mw.downloads_bar.styleSheet().lower())
        sheet_at_42 = mw.downloads_bar.styleSheet()
        # Solid pill: re-rendering at another percent leaves the sheet untouched.
        self._render_running()
        self.app.processEvents()
        self.assertEqual(mw.downloads_bar.styleSheet(), sheet_at_42)

        mw.ui_state.render_download_status(running_state(progress=77))
        self.app.processEvents()
        self.assertEqual(mw.downloads_bar_percent.text(), "77%")
        self.assertEqual(mw._downloads_bar_fill_percent, 77)
        self.assertEqual(mw.downloads_bar.styleSheet(), sheet_at_42)

        # Failed: percent cleared, fill back to the plain track, the
        # phase word survives in the tooltip.
        mw.ui_state.render_download_status(
            running_state(phase=FAILED, progress=77, speed_text="")
        )
        self.app.processEvents()
        self.assertEqual(mw.downloads_bar_percent.text(), "")
        self.assertEqual(mw._downloads_bar_fill_percent, 0)
        self.assertIn("Failed", mw.downloads_bar.toolTip())
        self.assertNotIn("qlineargradient", mw.downloads_bar.styleSheet().lower())

        # The whole pill is still the click target for the surface.
        mw.ui_state.render_download_status(running_state())
        self.app.processEvents()
        mw.downloads_bar.click()
        self.app.processEvents()
        self.assertTrue(mw._downloads_open)
        self.assertTrue(mw.downloads_surface.isVisible())
        mw.close_downloads_surface()
        self.app.processEvents()

    def test_flat_bar_solid_accent_and_override_precedence(self):
        from PyQt6.QtGui import QColor, QImage

        mw = self.window
        self._render_running()
        sheet = mw.downloads_bar.styleSheet().lower()
        self.assertEqual(mw.downloads_bar.height(), 56)
        self.assertIn("border-radius: 0px", sheet)
        self.assertNotIn("border-radius: 28px", sheet)
        # Solid accent background at every percent (no gradient split).
        self.assertNotIn("qlineargradient", sheet)
        self.assertIn(f"background: {mw.accent_color.lower()}", sheet)

        # Unset overrides + dominant artwork -> dominant beats accent.
        image = QImage(48, 24, QImage.Format.Format_RGB32)
        image.fill(QColor("#c02828"))
        mw._downloads_artwork_cache["987654880"] = image
        mw._downloads_artwork_current = "987654880"
        mw._update_downloads_footer_style()
        self.app.processEvents()
        dominant_fill = QColor(mw._downloads_bar_fill_hex)
        self.assertGreater(dominant_fill.red(), dominant_fill.green())
        self.assertGreater(dominant_fill.red(), dominant_fill.blue())

        # Settings overrides win verbatim over the dominant colour.
        mw.settings.setValue("download_bar_fill", "#5b2a86")
        mw.settings.setValue("download_bar_track", "#241335")
        mw.settings.setValue("download_bar_text", "#f5f7fa")
        mw._update_downloads_footer_style()
        self.app.processEvents()
        self.assertEqual(mw._downloads_bar_fill_hex, "#5b2a86")
        self.assertEqual(mw._downloads_bar_track_hex, "#241335")
        self.assertEqual(mw._downloads_bar_ink_hex, "#f5f7fa")
        sheet = mw.downloads_bar.styleSheet().lower()
        self.assertIn("border-radius: 0px", sheet)
        # Pill background stays the solid accent; overrides drive ink/resolver hexes.
        self.assertNotIn("qlineargradient", sheet)
        self.assertIn(f"background: {mw.accent_color.lower()}", sheet)
        self.assertIn("#f5f7fa", mw.downloads_bar_name.styleSheet().lower())

        # Empty overrides are auto again: the dominant colour returns.
        for key in ("download_bar_fill", "download_bar_track", "download_bar_text"):
            mw.settings.setValue(key, "")
        mw._update_downloads_footer_style()
        self.app.processEvents()
        self.assertNotEqual(mw._downloads_bar_fill_hex, "#5b2a86")
        restored = QColor(mw._downloads_bar_fill_hex)
        self.assertGreater(restored.red(), restored.green())

        # No artwork and no overrides -> accent fallback.
        mw._downloads_artwork_cache.pop("987654880", None)
        mw._downloads_artwork_current = None
        mw._update_downloads_footer_style()
        self.app.processEvents()
        accent_fill = QColor(mw._downloads_bar_fill_hex)
        self.assertGreater(accent_fill.blue(), accent_fill.red())

    def test_footer_geometry_at_800x410(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QProgressBar, QWidget

        mw = self.window
        mw.resize(800, 410)
        self._render_running()
        mw.update_media_buttons_style()
        self.app.processEvents()
        bar = mw.downloads_bar
        self.assertTrue(bar.isVisible())
        # Flat bar: ~56px tall, edge-to-edge horizontally (side gaps 0),
        # bottom breathing room >=10px, square corners (radius 0).
        self.assertEqual(bar.height(), 56)
        self.assertIn("border-radius: 0px", bar.styleSheet().lower())
        self.assertEqual(bar.x(), 0)
        self.assertEqual(mw.width() - (bar.x() + bar.width()), 0)
        self.assertGreaterEqual(mw.height() - (bar.y() + bar.height()), 10)
        # No separate progress track or detail label anywhere in the pill.
        self.assertEqual(bar.findChildren(QProgressBar), [])
        names = [w.objectName() for w in bar.findChildren(QWidget)]
        self.assertNotIn("downloadsBarDetail", names)
        self.assertNotIn("downloadsBarProgress", names)
        self.assertIsNone(mw.downloads_bar_detail)
        self.assertIsNone(mw.downloads_bar_progress)
        # Thumbnail + name on the left.
        self.assertLess(mw.downloads_bar_icon.x(), mw.downloads_bar_name.x())
        self.assertEqual(mw.downloads_bar_icon.width(), 40)
        self.assertEqual(mw.downloads_bar_icon.height(), 40)
        # "%" immediately left of Pause (small gap, same row).
        percent = mw.downloads_bar_percent
        percent_global = percent.mapTo(mw, QPoint(0, 0))
        pause_global = mw.media_pause_button.mapTo(mw, QPoint(0, 0))
        self.assertGreater(pause_global.x(), percent_global.x())
        gap = pause_global.x() - (percent_global.x() + percent.width())
        self.assertGreaterEqual(gap, 0)
        self.assertLessEqual(gap, 12)
        self.assertLess(
            abs(percent.height() - mw.media_pause_button.height()), 40
        )
        # Pause/Stop are circular 36px buttons (radius = half size).
        for control in (mw.media_pause_button, mw.media_cancel_button):
            self.assertEqual(control.width(), control.height())
            self.assertGreaterEqual(control.width(), 34)
            self.assertLessEqual(control.width(), 36)
            self.assertIn("border-radius: 18px", control.styleSheet().lower())
            self.assertTrue(bar.isAncestorOf(control))
        # Controls inset on the right edge of the pill.
        self.assertGreaterEqual(
            bar.x() + bar.width() - (mw.media_cancel_button.x() + mw.media_cancel_button.width()),
            8,
        )

    def test_realistic_speed_kept_in_full_tooltip_not_on_pill(self):
        mw = self.window
        mw.task_manager.is_processing = True
        mw.ui_state.render_download_status(
            running_state(
                speed_text="Speed: 10.6 MB/s | ETA: 15s remaining | Auto"
            )
        )
        self.app.processEvents()
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        # Nothing but name + percent is painted on the pill.
        self.assertNotIn("10.6 MB/s", self._bar_text())
        self.assertIsNone(mw.downloads_bar_detail)
        # The full raw line (prefixes, region) survives in tooltips.
        self.assertIn(
            "Speed: 10.6 MB/s | ETA: 15s remaining | Auto",
            mw.downloads_bar.toolTip(),
        )
        self.assertIn(
            "Speed: 10.6 MB/s | ETA: 15s remaining | Auto",
            mw.downloads_bar.accessibleDescription(),
        )
        # Cap segment: kept in the full tooltip line, never on the pill.
        mw.ui_state.render_download_status(
            running_state(
                speed_text=(
                    "Speed: 10.6 MB/s (cap: 5.00 MB/s) | "
                    "ETA: 1m 30s remaining | maa2"
                )
            )
        )
        self.app.processEvents()
        self.assertIn("(cap: 5.00 MB/s)", mw.downloads_bar.toolTip())
        self.assertIn("maa2", mw.downloads_bar.toolTip())
        self.assertNotIn("cap:", self._bar_text())
        self.assertNotIn("maa2", self._bar_text())

    def test_header_footer_only_real_metrics_activity_under_bar(self):
        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        preview = mw.downloads_preview
        cases = (
            # speed + narration: header/footer keep the metric only, the
            # hashing path moves under the full-page progress bar.
            (
                "Speed: 10.6 MB/s (cap: 5.00 MB/s) | "
                "Hashing Replaced_Data/big.pak... | maa2",
                "10.6 MB/s",
                "Hashing Replaced_Data/big.pak...",
            ),
            # narration only (heartbeat silence): no fake speed anywhere.
            (
                "Hashing Replaced_Data/big.pak... (cap: 5 MB/s) | Auto",
                "",
                "Hashing Replaced_Data/big.pak...",
            ),
            # a zero sample is real; a Calculating ETA is not.
            ("Speed: 0.00 B/s | ETA: Calculating... | Auto", "0.00 B/s", ""),
            # validating placeholder: activity, not a metric.
            (
                "Validating local files... | ETA: Calculating... | Auto",
                "",
                "Validating local files...",
            ),
            # finished-file events ride the same raw line into the detail.
            ("Completed: finished.pak | Auto", "", "Completed: finished.pak"),
        )
        for raw, header, detail in cases:
            mw.task_manager.is_processing = True
            mw.ui_state.render_download_status(running_state(speed_text=raw))
            self.app.processEvents()
            if header:
                self.assertNotIn(header, self._bar_text(), raw)
            self.assertEqual(mw.downloads_bar_percent.text(), "42%", raw)
            self.assertEqual(preview.speed_label.full_text, header, raw)
            self.assertEqual(preview.speed_label.isVisible(), bool(header), raw)
            self.assertEqual(preview.speed_arrow_label.isVisible(), bool(header), raw)
            self.assertEqual(preview.detail_label.text(), detail, raw)
            self.assertEqual(preview.detail_label.isVisible(), bool(detail), raw)
            self.assertNotIn("Calculating", preview.speed_label.full_text)
            self.assertNotIn("cap:", preview.speed_label.full_text)
        # Detail sits under the main (full-page) progress bar, and the full
        # raw line still reaches the footer tooltip/accessible text.
        mw.ui_state.render_download_status(running_state(speed_text=cases[0][0]))
        self.app.processEvents()
        self.assertGreater(
            preview.detail_label.y(),
            preview.progress_bar.y() + preview.progress_bar.height(),
        )
        self.assertIn(cases[0][0], mw.downloads_bar.toolTip())
        self.assertIn(cases[0][0], mw.downloads_bar.accessibleDescription())

    def test_stats_header_network_peak_disk_and_wire_row(self):
        from utils.text_format import format_size

        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        preview = mw.downloads_preview
        stats = {
            "network_bps": 3_500_000,
            "peak_bps": 5_000_000,
            "disk_bps": 2_000_000,
            "eta_text": "5m 0s remaining",
            "wire_completed": 4000,
            "wire_planned": 10000,
            "completed_bytes": 4200,
            "total_bytes": 10000,
        }
        mw.task_manager.is_processing = True
        mw.ui_state.render_download_status(running_state(stats=stats))
        self.app.processEvents()
        self.assertEqual(preview.speed_label.full_text, f"{format_size(3_500_000)}/s")
        self.assertEqual(preview.peak_label.text(), f"{format_size(5_000_000)}/s")
        self.assertEqual(preview.disk_label.text(), f"{format_size(2_000_000)}/s")
        self.assertTrue(preview.wire_label.isVisible())
        self.assertEqual(
            preview.wire_label.text(),
            f"Downloading data {format_size(4000)} / {format_size(10000)}",
        )
        self.assertEqual(preview.wire_bar.value(), 400)
        self.assertIn("Updating files 42%", preview.detail_label.text())
        self.assertIn("Estimated 5m 0s remaining", preview.detail_label.text())

        # Legacy route (no structured stats): NETWORK shows the string
        # speed, PEAK/DISK are placeholders, wire row hides.
        mw.ui_state.render_download_status(running_state())
        self.app.processEvents()
        self.assertEqual(preview.speed_label.full_text, "3.5 MB/s")
        self.assertEqual(preview.peak_label.text(), "—")
        self.assertEqual(preview.disk_label.text(), "—")
        self.assertFalse(preview.wire_label.isVisible())
        self.assertFalse(preview.wire_bar.isVisible())

    def test_stealth_prefix_only_for_live_proxied_job(self):
        from types import SimpleNamespace

        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        preview = mw.downloads_preview
        raw = "Speed: 10.6 MB/s | ETA: 15s remaining | Auto"
        compact = "10.6 MB/s · 15s remaining"

        def render():
            mw.task_manager.is_processing = True
            mw.ui_state.render_download_status(running_state(speed_text=raw))
            self.app.processEvents()

        # Global toggle on + a bare proxy URL on the job: not proxied.
        # The pill never paints the speed; the marker is tooltip-only.
        mw.settings.setValue("enable_stealth_proxy", True)
        mw.task_manager.download_task = SimpleNamespace(
            proxy_url="socks5h://127.0.0.1:1080"
        )
        render()
        self.assertEqual(preview.speed_label.full_text, compact)
        self.assertNotIn("[Stealth]", mw.downloads_bar.toolTip())
        self.assertNotIn("10.6 MB/s", self._bar_text())

        # Live task holding the acquired proxy manager: proxied.
        mw.task_manager.download_task = SimpleNamespace(_kuroko_manager=object())
        render()
        self.assertEqual(preview.speed_label.full_text, f"[Stealth] {compact}")
        self.assertIn(f"[Stealth] {raw}", mw.downloads_bar.toolTip())

        # Resetting the live job drops the prefix (no stale stealth).
        mw.task_manager.download_task = None
        render()
        self.assertEqual(preview.speed_label.full_text, compact)
        self.assertNotIn("[Stealth]", mw.downloads_bar.toolTip())

        # Job metadata/intent alone is not evidence of an actual proxy.
        mw.task_manager.game_data["_require_proxy"] = True
        render()
        self.assertEqual(preview.speed_label.full_text, compact)
        self.assertNotIn("[Stealth]", mw.downloads_bar.toolTip())
        del mw.task_manager.game_data["_require_proxy"]

        # Omega: the live task's helper holds the acquired proxy fields.
        mw.task_manager.download_task = SimpleNamespace(
            _helper=SimpleNamespace(
                _proxy_info_tag="[via Stealth: WARP (socks5h://127.0.0.1:1080)]"
            )
        )
        render()
        self.assertEqual(preview.speed_label.full_text, f"[Stealth] {compact}")
        self.assertIn("[Stealth]", mw.downloads_bar.toolTip())

        # Workshop: same real fields on the workshop task itself.
        mw.task_manager.download_task = None
        mw.task_manager.workshop_task = SimpleNamespace(_kuroko_manager=object())
        render()
        self.assertEqual(preview.speed_label.full_text, f"[Stealth] {compact}")
        self.assertIn("[Stealth]", mw.downloads_bar.toolTip())

        # Clearing the live tasks drops the prefix again.
        mw.task_manager.workshop_task = None
        render()
        self.assertEqual(preview.speed_label.full_text, compact)
        self.assertNotIn("[Stealth]", mw.downloads_bar.toolTip())

    def test_paused_completed_idle_clear_stale_metrics(self):
        mw = self.window
        mw.open_downloads_surface()
        self.app.processEvents()
        preview = mw.downloads_preview

        mw.task_manager.is_processing = True
        mw.ui_state.render_download_status(
            running_state(
                speed_text="Speed: 10.6 MB/s | Hashing Replaced_Data/big.pak... | Auto"
            )
        )
        self.app.processEvents()
        self.assertTrue(preview.speed_label.isVisible())
        self.assertEqual(preview.detail_label.text(), "Hashing Replaced_Data/big.pak...")

        # Paused: header/footer metrics gone, Resume control preserved.
        mw.ui_state.render_download_status(
            running_state(
                phase=PAUSED,
                speed_text="Paused | waiting to resume... | Auto",
                speed_visible=True,
                pause_label="Resume",
            )
        )
        self.app.processEvents()
        self.assertFalse(preview.speed_label.isVisible())
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertNotIn("MB/s", mw.downloads_bar.toolTip())
        self.assertEqual(preview.pause_button.text(), "Resume")
        self.assertTrue(preview.pause_button.isVisible())
        self.assertIn("Paused", mw.downloads_bar.toolTip())

        # Completed: a stale speed line in the snapshot shows nowhere.
        mw.ui_state.render_download_status(
            running_state(
                phase=COMPLETED,
                progress=100,
                speed_text="Speed: 10.6 MB/s | ETA: 15s remaining | Auto",
                speed_visible=True,
                controls_visible=False,
            )
        )
        self.app.processEvents()
        self.assertFalse(preview.speed_label.isVisible())
        self.assertEqual(preview.speed_label.full_text, "")
        self.assertEqual(preview.detail_label.text(), "")
        self.assertEqual(mw.downloads_bar_percent.text(), "100%")
        self.assertNotIn("MB/s", mw.downloads_bar.toolTip())

        # Idle reset: bar/card hidden, no stale activity can resurface.
        mw.ui_state.render_download_status(DownloadStatusState())
        self.app.processEvents()
        self.assertFalse(mw.downloads_bar.isVisible())
        self.assertFalse(preview.speed_label.isVisible())
        self.assertEqual(preview.detail_label.text(), "")

        mw.ui_state.render_download_status(running_state(speed_text="3.5 MB/s"))
        self.app.processEvents()
        self.assertEqual(preview.speed_label.full_text, "3.5 MB/s")
        self.assertEqual(preview.detail_label.text(), "")
        self.assertIn("3.5 MB/s", mw.downloads_bar.toolTip())
        self.assertNotIn("3.5 MB/s", self._bar_text())

    def test_cached_thumbnail_no_stale_artwork_and_idle_reset(self):
        from pathlib import Path as _Path

        from PyQt6.QtGui import QColor, QImage

        import ui.widgets.downloads_preview as preview_module

        cache_dir = _Path(self.tmp)

        class FakeFetcher:
            # Cache-only stand-in: any instantiation/URL/write is a bug.
            @classmethod
            def get_from_session_cache(cls, appid):
                return None

            @classmethod
            def get_cache_path(cls, appid):
                return cache_dir / f"{appid}.jpg"

            def __init__(self, *args, **kwargs):
                raise AssertionError("footer artwork must never instantiate ImageFetcher")

            @classmethod
            def get_header_image_url(cls, appid):
                raise AssertionError("footer artwork must never build a URL")

            @classmethod
            def save_to_cache(cls, appid, data):
                raise AssertionError("footer artwork must never write the cache")

        class CapturedPool:
            def __init__(self):
                self.jobs = []

            def start(self, runnable):
                self.jobs.append(runnable)

        def write_image(appid, color):
            image = QImage(48, 24, QImage.Format.Format_RGB32)
            image.fill(QColor(color))
            path = cache_dir / f"{appid}.jpg"
            self.assertTrue(image.save(str(path), "JPEG"))
            return path

        def set_appid(appid):
            mw.task_manager.game_data["appid"] = appid
            mw.task_manager.current_job_metadata["appid"] = appid

        def run_jobs_for(appid):
            for job in list(pool.jobs):
                if job._appid == str(appid):
                    job.run()
            self.app.processEvents()

        def center_pixel():
            pixmap = mw.downloads_bar_icon.pixmap()
            image = pixmap.toImage()
            return image.pixelColor(image.width() // 2, image.height() // 2)

        mw = self.window
        pool = CapturedPool()
        mw._downloads_artwork_pool = pool
        saved_fetcher = preview_module.ImageFetcher
        preview_module.ImageFetcher = FakeFetcher
        self.addCleanup(setattr, preview_module, "ImageFetcher", saved_fetcher)

        write_image("987654701", "#c02828")
        write_image("987654702", "#2848c0")
        write_image("987654703", "#28a028")

        set_appid("987654701")
        self._render_running()
        # Rendering alone builds no lazy surface and starts one decode;
        # until it lands the tray glyph shows (never another game's art).
        self.assertIsNone(mw.downloads_surface)
        self.assertEqual(mw._downloads_artwork_current, "987654701")
        self.assertIsNone(mw._downloads_artwork_shown)
        self.assertEqual([j._appid for j in pool.jobs], ["987654701"])

        run_jobs_for("987654701")
        self.assertEqual(mw._downloads_artwork_shown, "987654701")
        pixel = center_pixel()
        self.assertGreater(pixel.red(), 150)
        self.assertLess(pixel.green(), 100)
        self.assertLess(pixel.blue(), 100)
        # Contain-fit, alpha-rounded thumbnail: the wide 48x24 source is
        # letterboxed whole (top-centre transparent -- a centre-crop
        # would be opaque there) and the corner is cut away.
        thumb = mw.downloads_bar_icon.pixmap().toImage()
        self.assertEqual(thumb.width(), thumb.height())
        self.assertEqual(thumb.pixelColor(thumb.width() // 2, 0).alpha(), 0)
        self.assertEqual(thumb.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(
            thumb.pixelColor(thumb.width() // 2, thumb.height() // 2).alpha(), 200
        )
        # Pill theme derivation follows the shown art's dominant colour
        # (red fill hex), while the pill background itself is solid accent.
        red_fill = QColor(mw._downloads_bar_fill_hex)
        self.assertGreater(red_fill.red(), red_fill.green())
        self.assertGreater(red_fill.red(), red_fill.blue())
        self.assertIn(
            f"background: {mw.accent_color.lower()}",
            mw.downloads_bar.styleSheet().lower(),
        )

        # Switch games mid-flight: B must never paint over C, and C's
        # thumbnail only appears once C's own decode lands.
        set_appid("987654702")
        self._render_running()
        self.assertIsNone(mw._downloads_artwork_shown)
        set_appid("987654703")
        self._render_running()
        run_jobs_for("987654702")  # stale completion: cached, not shown
        self.assertIsNone(mw._downloads_artwork_shown)
        self.assertEqual(mw.downloads_bar_icon.accessibleName(), "Download")
        run_jobs_for("987654703")
        self.assertEqual(mw._downloads_artwork_shown, "987654703")
        pixel = center_pixel()
        self.assertGreater(pixel.green(), 130)
        self.assertLess(pixel.red(), 120)
        # Game change refreshes the pill theme to the new dominant.
        green_fill = QColor(mw._downloads_bar_fill_hex)
        self.assertNotEqual(green_fill.name(), red_fill.name())
        self.assertGreater(green_fill.green(), green_fill.red())
        self.assertGreater(green_fill.green(), green_fill.blue())

        # Idle reset clears the thumbnail and hides the footer.
        mw.ui_state.render_download_status(DownloadStatusState())
        self.app.processEvents()
        self.assertFalse(mw.downloads_bar.isVisible())
        self.assertIsNone(mw._downloads_artwork_current)
        self.assertIsNone(mw._downloads_artwork_shown)
        self.assertEqual(mw.downloads_bar_icon.accessibleName(), "Download")

    # -- theme ----------------------------------------------------------------------

    def test_theme_change_rebuilds_preview_preserving_state(self):
        mw = self.window
        self._queue_jobs(("Next One", "987654322"))
        self._render_running()
        mw.open_downloads_surface()
        self.app.processEvents()
        old_preview = mw.downloads_preview

        mw.accent_color = "#ff8800"
        mw.background_color = "#201510"
        mw.ui_state._apply_accent_color()
        self.app.processEvents()

        new_preview = mw.downloads_preview
        self.assertIsNot(new_preview, old_preview)
        self.assertIn("#201510", new_preview.styleSheet().lower())
        self.assertEqual(new_preview.percent_label.text(), "42%")
        self.assertEqual(new_preview.title_label.text(), "Game Alpha")
        self.assertEqual(len(new_preview.queue_row_widgets), 1)
        self.assertIn(
            f"background: {mw.accent_color.lower()}",
            mw.downloads_bar.styleSheet().lower(),
        )
        self.assertIn("border-radius: 0px", mw.downloads_bar.styleSheet().lower())

        before = mw.task_manager.toggle_calls
        new_preview.pause_button.click()
        self.app.processEvents()
        self.assertEqual(mw.task_manager.toggle_calls, before + 1)

    # -- idle screens (opt-in) -------------------------------------------------------

    def test_idle_screens_opt_in(self):
        target = os.environ.get("IDLE_SCREEN_DIR")
        if not target:
            self.skipTest("IDLE_SCREEN_DIR not set")
        out = Path(target).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        mw = self.window
        mw.resize(800, 410)
        self.app.processEvents()

        def apply_theme(background, accent):
            mw.background_color = background
            mw.accent_color = accent
            # The real style calls behind a shell theme change, before any
            # page is opened: the central-widget background cascades, then
            # the title bar and Downloads surface re-derive from it.
            mw.ui_state._apply_background_color()
            mw.bottom_titlebar.update_style()
            mw._apply_downloads_theme()
            self.app.processEvents()

        for name, background, accent in (
            ("idle-dark", "#111318", "#a1c9fd"),
            ("idle-light", "#f3f5f9", "#2f6fb3"),
        ):
            apply_theme(background, accent)
            mw.open_downloads_surface()
            self.app.processEvents()
            self.assertTrue(mw.downloads_surface.isVisible())
            self.assertTrue(mw.downloads_surface.preview.empty_label.isVisible())
            # Idle: Download settings is the sole CTA (no Add game).
            self.assertTrue(mw.downloads_surface.preview.settings_button.isVisible())
            self.assertFalse(hasattr(mw.downloads_surface.preview, "add_game_button"))
            pixmap = mw.grab()
            self.assertFalse(pixmap.isNull())
            path = out / f"{name}-800x410.png"
            self.assertTrue(pixmap.save(str(path), "PNG"))
            self.assertGreater(path.stat().st_size, 0)
            mw.close_downloads_surface()
            self.app.processEvents()

        apply_theme("#111318", "#a1c9fd")
        self._queue_jobs(("Next One", "987654322"))
        mw.task_manager.is_processing = True
        mw.ui_state.render_download_status(
            running_state(
                speed_text="Speed: 10.6 MB/s | ETA: 15s remaining | Auto"
            )
        )
        self.app.processEvents()
        self.assertTrue(mw.downloads_bar.isVisible())
        bar = mw.downloads_bar
        self.assertGreaterEqual(bar.height(), 54)
        self.assertLessEqual(bar.height(), 60)
        self.assertGreaterEqual(bar.x(), 20)
        self.assertGreaterEqual(mw.width() - (bar.x() + bar.width()), 20)
        self.assertGreaterEqual(mw.height() - (bar.y() + bar.height()), 10)
        self.assertEqual(mw.downloads_bar_percent.text(), "42%")
        self.assertIn("10.6 MB/s", mw.downloads_bar.toolTip())
        self.assertNotIn("10.6 MB/s", self._bar_text())
        pixmap = mw.grab()
        self.assertFalse(pixmap.isNull())
        path = out / "active-footer-800x410.png"
        self.assertTrue(pixmap.save(str(path), "PNG"))
        self.assertGreater(path.stat().st_size, 0)

    # -- screenshot (opt-in) ---------------------------------------------------------

    def test_screenshot_opt_in(self):
        target = os.environ.get("DOWNLOADS_SURFACE_SCREENSHOT")
        if not target:
            self.skipTest("DOWNLOADS_SURFACE_SCREENSHOT not set")
        mw = self.window
        self._queue_jobs(("Next One", "987654322"), ("Next Two", "987654323"))
        self._render_running()
        mw.open_downloads_surface()
        self.app.processEvents()
        path = Path(target).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        pixmap = mw.grab()
        self.assertFalse(pixmap.isNull())
        self.assertTrue(pixmap.save(str(path), "PNG"))
        self.assertGreater(path.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
