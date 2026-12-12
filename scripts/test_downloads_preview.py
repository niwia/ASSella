#!/usr/bin/env python3
"""Offline tests for the downloads preview demo (``scripts/preview_downloads.py``).

The demo drives the real ``core.download_status.DownloadStatusSession``
against ``DownloadsPreview`` with the themed dialog faked out, so these
checks cover the session lifecycle, safe cancel (including the
delete-on-cancel choice, which the demo must never act on), keyboard
operation, both themes at a narrow width, and the deterministic
``--screenshot`` sample.  They assert session/host state and the demo's
own sample strings -- never widget-internal labels, pixel sizes, or
timing thresholds; show/update timings are reported, not asserted.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_downloads_preview.py
"""

import math
import os
import sys
import tempfile
import time
import unittest
from enum import Flag, auto
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (REPO_ROOT / "src", REPO_ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import preview_downloads as demo  # noqa: E402
from core.download_status import (  # noqa: E402
    CANCELLING,
    COMPLETED,
    IDLE,
    PAUSED,
    RUNNING,
    DownloadStatusState,
)
from ui.widgets.downloads_preview import DownloadsPreview  # noqa: E402


class FakeMessageBox:
    """Stand-in for ThemedMessageBox inside the preview host."""

    class StandardButton(Flag):
        Yes = auto()
        No = auto()
        Ok = auto()

    answers = []
    questions = []
    criticals = []

    @classmethod
    def reset(cls):
        cls.answers = []
        cls.questions = []
        cls.criticals = []

    @classmethod
    def question(cls, parent, title, text, buttons, default):
        cls.questions.append((title, text, default))
        return cls.answers.pop(0) if cls.answers else default

    @classmethod
    def critical(cls, parent, title, text):
        cls.criticals.append((title, text))
        return cls.StandardButton.Ok


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class DownloadsPreviewDemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        FakeMessageBox.reset()
        self._windows = []

    def tearDown(self):
        for window in self._windows:
            window.timer.stop()
            window.close()
            window.deleteLater()
        self._windows = []
        self.app.processEvents()

    def make_window(self, *, show=True, **kwargs):
        kwargs.setdefault("autostart", False)
        kwargs.setdefault("loop", False)
        kwargs.setdefault("message_box_class", FakeMessageBox)
        window = demo.DownloadsPreviewDemoWindow(**kwargs)
        self._windows.append(window)
        if show:
            window.show()
            self.app.processEvents()
        return window

    # -- sample -------------------------------------------------------------

    def test_sample_strings_match_the_balanced_user_sample(self):
        state = DownloadStatusState(phase=RUNNING, progress=demo.SAMPLE_PERCENT)
        self.assertEqual(
            demo.describe_active(state),
            ("Northbound", "Update · 4 min left", "5.04 GB of 8 GB"),
        )
        self.assertEqual(demo.SAMPLE_PERCENT, 63)
        self.assertEqual(demo.SAMPLE_SPEED_TEXT, "12.4 MB/s")
        self.assertEqual(
            demo.QUEUE_ROWS,
            [("Solar Drift", "Install"), ("Echo Valley", "Update")],
        )

    def test_initial_state_is_the_sample_without_running_timer(self):
        window = self.make_window()
        state = window.session.state
        self.assertEqual(state.phase, RUNNING)
        self.assertEqual(state.progress, 63)
        self.assertEqual(state.speed_text, "12.4 MB/s")
        self.assertTrue(state.controls_visible)
        self.assertFalse(window.timer.isActive())
        self.assertIsNotNone(window.preview.pause_button)
        self.assertIsNotNone(window.preview.cancel_button)
        self.assertEqual(window.host.active_calls[-1],
                         ("Northbound", "Update · 4 min left", "5.04 GB of 8 GB"))
        self.assertEqual(FakeMessageBox.questions, [])

    # -- lifecycle ------------------------------------------------------------

    def test_pause_resume_and_progress_via_signals(self):
        window = self.make_window()

        window.preview.pause_requested.emit()
        self.assertEqual(window.session.state.phase, PAUSED)
        self.assertEqual(window.session.state.pause_label, "Resume")
        self.assertFalse(window.tick_once(), "a paused demo must not advance")
        self.assertEqual(window.session.state.progress, 63)

        window.preview.pause_requested.emit()
        self.assertEqual(window.session.state.phase, RUNNING)
        self.assertEqual(window.session.state.speed_text, "12.4 MB/s")

        self.assertTrue(window.tick_once())
        self.assertEqual(window.session.state.progress, 64)
        self.assertEqual(window.session.state.speed_text, "12.4 MB/s")
        self.assertEqual(window.host.renders[-1].progress, 64)
        self.assertEqual(window.host.active_calls[-1][2], "5.12 GB of 8 GB")

    def test_tick_to_completion(self):
        window = self.make_window()
        for _ in range(60):
            if window.session.state.phase != RUNNING:
                break
            self.assertTrue(window.tick_once())
        self.assertEqual(window.session.state.phase, COMPLETED)
        self.assertEqual(window.session.state.progress, 100)
        self.assertFalse(window.timer.isActive())
        self.assertFalse(window.tick_once())

    def test_show_error_flows_through_host(self):
        window = self.make_window()
        window.session.fail("demo kaput")
        self.assertEqual(
            FakeMessageBox.criticals,
            [("Error", "An error occurred: demo kaput")],
        )
        self.assertEqual(window.host.errors,
                         [("Error", "An error occurred: demo kaput")])

    # -- safe cancel ------------------------------------------------------------

    def test_cancel_declined_changes_nothing(self):
        window = self.make_window()
        before = window.session.state
        FakeMessageBox.answers = [FakeMessageBox.StandardButton.No]

        window.preview.cancel_requested.emit()

        self.assertEqual(window.session.state, before)
        self.assertFalse(window.last_cancel_decision.confirmed)
        self.assertIsNone(window.last_cancel_decision.delete_on_cancel)
        self.assertEqual([q[0] for q in FakeMessageBox.questions], ["Cancel Job"])
        # The cancel prompt's safe default reaches the themed box as No.
        self.assertIs(FakeMessageBox.questions[0][2], FakeMessageBox.StandardButton.No)

    def _cancel_in_empty_dir(self, window, tmpdir):
        cwd = os.getcwd()
        os.chdir(tmpdir)
        try:
            window.preview.cancel_requested.emit()
            return sorted(os.listdir(tmpdir))
        finally:
            os.chdir(cwd)

    def test_cancel_confirm_keep_files_touches_nothing(self):
        FakeMessageBox.answers = [
            FakeMessageBox.StandardButton.Yes,
            FakeMessageBox.StandardButton.No,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make_window()
            remaining = self._cancel_in_empty_dir(window, tmp)

            self.assertEqual(remaining, [], "the demo must not create/delete files")
            self.assertTrue(window.last_cancel_decision.confirmed)
            self.assertIs(window.last_cancel_decision.delete_on_cancel, False)
            self.assertEqual(window.session.state.phase, CANCELLING)
            self.assertIs(window.session.state.delete_on_cancel, False)
            self.assertEqual([q[0] for q in FakeMessageBox.questions],
                             ["Cancel Job", "Cancel Download"])
            self.assertIn("touched nothing", window.note_label.text().lower())

            # Cancelling again while cancelling asks nothing more.
            window.preview.cancel_requested.emit()
            self.assertEqual(len(FakeMessageBox.questions), 2)

    def test_cancel_delete_choice_is_recorded_but_never_acted_on(self):
        FakeMessageBox.answers = [
            FakeMessageBox.StandardButton.Yes,
            FakeMessageBox.StandardButton.Yes,
        ]
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make_window()
            remaining = self._cancel_in_empty_dir(window, tmp)

            self.assertEqual(remaining, [], "demo cancel must never delete files")
            self.assertTrue(window.last_cancel_decision.confirmed)
            self.assertIs(window.last_cancel_decision.delete_on_cancel, True)
            self.assertEqual(window.session.state.phase, CANCELLING)
            self.assertIn("touched nothing", window.note_label.text().lower())

    # -- keyboard ---------------------------------------------------------------

    def test_keyboard_space_on_focused_pause_button_toggles(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        window = self.make_window()
        button = window.preview.pause_button
        button.setFocus()
        self.app.processEvents()
        self.assertTrue(button.isVisible())
        self.assertTrue(button.hasFocus(), "pause button should take keyboard focus")

        QTest.keyClick(button, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertEqual(window.session.state.phase, PAUSED)

        QTest.keyClick(button, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertEqual(window.session.state.phase, RUNNING)

    def test_keyboard_shortcuts_pause_and_cancel(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        window = self.make_window()
        QTest.keyClick(window, Qt.Key.Key_P)
        self.app.processEvents()
        self.assertEqual(window.session.state.phase, PAUSED)

        QTest.keyClick(window, Qt.Key.Key_P)
        self.app.processEvents()
        self.assertEqual(window.session.state.phase, RUNNING)

        FakeMessageBox.answers = [FakeMessageBox.StandardButton.No]
        QTest.keyClick(window, Qt.Key.Key_C)
        self.app.processEvents()
        self.assertEqual([q[0] for q in FakeMessageBox.questions], ["Cancel Job"])
        self.assertEqual(window.session.state.phase, RUNNING)

    # -- theme + narrow -----------------------------------------------------------

    def test_dark_and_light_themes(self):
        dark = self.make_window()
        self.assertEqual(dark.background_color, "#111318")
        self.assertEqual(dark.accent_color, "#a1c9fd")
        self.assertIn("#111318", dark.styleSheet().lower())

        light = self.make_window(light=True)
        self.assertEqual(light.background_color, demo.LIGHT_BACKGROUND)
        self.assertEqual(light.accent_color, demo.LIGHT_ACCENT)
        self.assertIn(demo.LIGHT_BACKGROUND, light.styleSheet().lower())

        for window in (dark, light):
            self.assertTrue(window.preview.isVisible())
            self.assertEqual(window.session.state.progress, 63)

    def test_narrow_width_shows_usable_controls(self):
        window = self.make_window(width=360)
        self.app.processEvents()
        print(f"  [downloads-preview] requested width 360, actual {window.width()}px")
        self.assertGreater(window.width(), 0)
        self.assertTrue(window.preview.isVisible())
        for button in (window.preview.pause_button, window.preview.cancel_button):
            self.assertIsNotNone(button)
            self.assertGreater(button.width(), 0)
            self.assertGreater(button.height(), 0)

    # -- screenshot / parser -------------------------------------------------------

    def test_screenshot_saves_deterministic_sample(self):
        window = self.make_window()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "downloads.png"
            saved = demo.save_screenshot(window, target)
            self.assertEqual(saved, target)
            self.assertTrue(target.is_file())
            self.assertGreater(target.stat().st_size, 0)
        # Saving the screenshot must not advance the simulation.
        self.assertEqual(window.session.state.progress, 63)
        self.assertFalse(window.timer.isActive())

    def test_parser_light_width_screenshot(self):
        args = demo.build_parser().parse_args(
            ["--light", "--width", "360", "--screenshot", "shot.png"]
        )
        self.assertTrue(args.light)
        self.assertEqual(args.width, 360)
        self.assertEqual(args.screenshot, "shot.png")

        defaults = demo.build_parser().parse_args([])
        self.assertFalse(defaults.light)
        self.assertIsNone(defaults.screenshot)

        with self.assertRaises(SystemExit):
            demo.build_parser().parse_args(["--width", "0"])

    # -- timing report ------------------------------------------------------------

    def test_show_and_update_timing_reported(self):
        window = self.make_window(show=False)

        started = time.perf_counter()
        window.show()
        self.app.processEvents()
        show_ms = (time.perf_counter() - started) * 1000

        renders_before = len(window.host.renders)
        started = time.perf_counter()
        ticked = window.tick_once()
        self.app.processEvents()
        update_ms = (time.perf_counter() - started) * 1000

        print(
            "  [downloads-preview timing] "
            f"show={show_ms:.1f}ms update={update_ms:.1f}ms "
            f"renders={len(window.host.renders) - renders_before} "
            f"last_render={window.host.last_render_ms:.2f}ms"
        )
        self.assertTrue(ticked)
        self.assertTrue(math.isfinite(show_ms) and show_ms >= 0)
        self.assertTrue(math.isfinite(update_ms) and update_ms >= 0)
        self.assertGreater(len(window.host.renders), renders_before)


class DownloadsPreviewIdleBannerTests(unittest.TestCase):
    """Idle facelift: panorama banner, opt-in actions, queue still live."""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._previews = []

    def tearDown(self):
        for preview in self._previews:
            preview.close()
            preview.deleteLater()
        self._previews = []
        self.app.processEvents()

    def make_preview(self, **kwargs):
        preview = DownloadsPreview(**kwargs)
        self._previews.append(preview)
        preview.show()
        self.app.processEvents()
        return preview

    def test_idle_banner_default_standalone_hides_actions(self):
        preview = self.make_preview()

        self.assertTrue(preview.idle_banner.isVisible())
        self.assertTrue(preview.empty_label.isVisible())
        self.assertEqual(preview.empty_label.text(), "Ready to download")
        self.assertIs(preview.ready_label, preview.empty_label)
        self.assertFalse(preview.active_card.isVisible())
        # Standalone previews do not opt in, so the sole CTA stays hidden;
        # the removed Add game action is gone entirely.
        self.assertEqual(preview.settings_button.text(), "Download settings")
        self.assertFalse(preview.settings_button.isVisible())
        self.assertFalse(hasattr(preview, "add_game_button"))
        self.assertFalse(hasattr(preview, "add_game_requested"))
        # The painted panorama renders without error at banner size.
        self.assertFalse(preview.idle_banner.grab().isNull())

    def test_idle_settings_opt_in_emits_and_hides_while_active(self):
        preview = self.make_preview()
        settings = []
        preview.settings_requested.connect(lambda: settings.append(True))

        preview.set_idle_actions_enabled(True)
        self.app.processEvents()
        self.assertTrue(preview.settings_button.isVisible())
        preview.settings_button.click()
        self.app.processEvents()
        self.assertEqual(settings, [True])

        preview.render(DownloadStatusState(phase=RUNNING, progress=42))
        self.app.processEvents()
        self.assertTrue(preview.active_card.isVisible())
        self.assertFalse(preview.idle_banner.isVisible())
        self.assertFalse(preview.empty_label.isVisible())
        self.assertFalse(preview.settings_button.isVisible())

        preview.render(DownloadStatusState(phase=IDLE))
        self.app.processEvents()
        self.assertTrue(preview.idle_banner.isVisible())
        self.assertTrue(preview.settings_button.isVisible())

        preview.set_idle_actions_enabled(False)
        self.app.processEvents()
        self.assertTrue(preview.idle_banner.isVisible())
        self.assertTrue(preview.empty_label.isVisible())
        self.assertFalse(preview.settings_button.isVisible())

    def test_idle_with_real_queue_rows_stays_functional(self):
        preview = self.make_preview()
        preview.set_idle_actions_enabled(True)
        preview.set_queue([("Solar Drift", "Install"), ("Echo Valley", "Update")])
        self.app.processEvents()

        self.assertTrue(preview.idle_banner.isVisible())
        self.assertTrue(preview.empty_label.isVisible())
        self.assertEqual(len(preview.queue_row_widgets), 2)
        self.assertTrue(all(row.isVisible() for row in preview.queue_row_widgets))
        self.assertEqual(
            preview.queue_row_widgets[0].accessibleName(), "Solar Drift, Install"
        )
        self.assertEqual(preview.queue_count_label.text(), "(2)")
        self.assertFalse(preview.queue_empty_label.isVisible())

    def test_banner_fits_800x410_shell_and_light_theme(self):
        preview = self.make_preview()
        # Approx. preview viewport inside an 800x410 window + ~40px header.
        preview.resize(768, 340)
        self.app.processEvents()
        self.assertEqual(preview.idle_banner.width(), preview.width() - 36)
        self.assertLessEqual(preview.idle_banner.height(), 175)
        self.assertTrue(preview.queue_empty_label.isVisible())
        self.assertLessEqual(
            preview.queue_empty_label.y() + preview.queue_empty_label.height(),
            preview.height(),
        )

        light = self.make_preview(background="#f5f7fa", accent="#2563eb")
        light.set_idle_actions_enabled(True)
        self.app.processEvents()
        self.assertTrue(light.idle_banner.isVisible())
        self.assertTrue(light.empty_label.isVisible())
        self.assertTrue(light.settings_button.isVisible())
        self.assertFalse(light.idle_banner.grab().isNull())

    def test_idle_star_twinkle_only_while_visible_and_respects_reduced_motion(self):
        from unittest.mock import patch

        with patch(
            "ui.widgets.downloads_preview.prefers_reduced_motion",
            return_value=False,
        ):
            preview = self.make_preview()
        banner = preview.idle_banner
        self.assertTrue(banner._star_timer.isActive())
        # Smooth cadence, driven by elapsed seconds.
        self.assertEqual(banner._star_timer.interval(), 60)
        before = banner._star_elapsed
        banner._tick_stars()
        self.assertAlmostEqual(banner._star_elapsed - before, 0.06, places=3)
        # The tick only repaints the star sky, never the whole panorama.
        region = banner._star_region()
        self.assertTrue(region.isValid())
        self.assertLess(
            region.width() * region.height(), banner.width() * banner.height()
        )
        # Drifting stars actually move the painted sky.
        banner._star_elapsed = 0.0
        first = banner.grab().toImage()
        banner._star_elapsed = 6.0
        second = banner.grab().toImage()
        self.assertNotEqual(first, second, "stars drift over time")

        banner.hide()
        self.app.processEvents()
        self.assertFalse(banner._star_timer.isActive())

        with patch(
            "ui.widgets.downloads_preview.prefers_reduced_motion",
            return_value=True,
        ):
            quiet = self.make_preview()
            self.assertFalse(quiet.idle_banner._star_timer.isActive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
