#!/usr/bin/env python3
"""Offline tests for inline Home/Library/Settings shell navigation.

A bare ``MainWindow.__new__`` shell (same pattern as
``test_balanced_screens.py``) hosts the real ``_setup_ui``; the real
navigation methods (``show_home`` / ``open_settings`` /
``open_game_library`` / the Downloads show-hide seam) are then driven
offscreen.  No network (the post-Settings refresh hooks are stubbed on
the test window), no modal dialogs, no real downloads.

Covers: real (non-modal) tab switches with lazy single embedded pages,
Health as its own top-level shell page (same lazy dialog, sidebar
hidden, previous Settings page restored), embedded pages never forcing
the shell's size, Settings persistence on leaving + reopening, Downloads
Escape returning to the previous page, Escape-to-Home, Library deep-link
forwarding, shutdown saving Settings, and standalone dialogs staying
standalone.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_shell_navigation.py

Set ``SHELL_SCREEN_DIR=/path`` to also capture dark-theme screenshots
at a compact 800x410 (populated home, a realistic activity log, settings,
health, library, downloads and the active-progress home) into that
directory.
"""

import os
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault(
    "XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="shell-nav-config-")
)
os.environ.setdefault(
    "XDG_DATA_HOME", tempfile.mkdtemp(prefix="shell-nav-data-")
)
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")
# The status pager would otherwise spawn its broadcast fetch thread.
os.environ.setdefault("ASSELLA_BROADCAST_URL", "/nonexistent/broadcast.json")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

DARK_BG = "#111318"
DARK_ACCENT = "#a1c9fd"
_EXIT_WITH_SECONDARY_CHILD = "ASSELLA_TEST_EXIT_WITH_SECONDARY_CHILD"


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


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

    def allKeys(self):  # noqa: N802 - Qt signature
        return list(self._v)

    def setValue(self, key, value):  # noqa: N802 - Qt signature
        self._v[key] = value

    def sync(self):
        pass

    def remove(self, key):
        self._v.pop(key, None)


class ShellNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        # Hermetic real QSettings for the dialogs that read get_settings().
        from utils.settings import get_settings

        cls._real_settings = get_settings()
        # The font probe never runs in the bare harness; don't wait on it.
        import utils.font_safety

        utils.font_safety.wait_for_probe = lambda *a, **k: None
        for key, value in (
            ("background_color", DARK_BG),
            ("accent_color", DARK_ACCENT),
            ("titlebar_position", "top"),
            ("check_updates_on_boot", False),
            ("experimental_acf_independent", False),
            ("enable_remote_web_ui", False),
            ("canary_welcome_seen", True),
            ("update_check_interval_minutes", 0),
            ("has_prompted_experimental", True),
        ):
            cls._real_settings.setValue(key, value)
        cls._real_settings.sync()
        cls._windows = []

    def setUp(self):
        self._real_settings.setValue("check_updates_on_boot", False)
        self._real_settings.sync()

    def tearDown(self):
        for window in self._windows:
            window.hide()
            window.deleteLater()
        self._windows = []
        self.app.processEvents()

    # -- bare real-layout main window (adapted from test_balanced_screens) --

    def make_window(self, background=DARK_BG, game_manager=None):
        from PyQt6.QtCore import QObject, QTimer
        from PyQt6.QtWidgets import QMainWindow

        from managers.job_queue_manager import JobQueueManager
        from managers.ui_state_manager import UIStateManager
        from ui.main_window import MainWindow

        class FakeTaskManager(QObject):
            def __init__(self, parent):
                super().__init__(parent)
                self.is_processing = False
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
                pass

            def cancel_current_job(self):
                pass

            def cleanup(self):
                pass

        mw = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(mw)
        mw.settings = FakeSettings(
            {
                "titlebar_position": "top",
                "background_color": background,
                "accent_color": DARK_ACCENT,
                "update_check_interval_minutes": 0,
            }
        )
        mw.accent_color = DARK_ACCENT
        mw.background_color = background
        mw.task_manager = FakeTaskManager(mw)
        mw.ui_state = UIStateManager(mw)
        mw.job_queue = JobQueueManager(mw)
        mw.game_manager = game_manager
        if game_manager is not None:
            # _do_update_stats would otherwise drive the real status
            # refresh against the bare harness.
            mw.refresh_system_status = lambda: None
        mw.update_check_timer = QTimer(mw)
        mw.update_check_timer.setSingleShot(True)
        mw.stats_task_runner = None
        for attr, value in dict(
            downloads_bar=None,
            downloads_bar_name=None,
            downloads_bar_detail=None,
            downloads_bar_progress=None,
            downloads_surface=None,
            _downloads_open=False,
            _downloads_saved_visibility=None,
            _downloads_last_state=None,
            _downloads_active_info=("", "", "", None),
            _downloads_queue_rows=[],
            _downloads_queue_count=0,
            _downloads_escape_shortcut=None,
            main_container=None,
            main_layout=None,
            drop_zone_container=None,
            drop_zone_layout=None,
            status_pager=None,
            drop_text_label=None,
            active_hubcap_label=None,
            dashboard_widget=None,
            progress_container=None,
            progress_layout=None,
            progress_bar=None,
            speed_label=None,
            media_pause_button=None,
            media_cancel_button=None,
            _sep_label=None,
            bottom_widget=None,
            bottom_layout=None,
            log_output=None,
            simplified_terminal=None,
            stacked_terminal_widget=None,
            resize_handles={},
            key_sequence=deque(maxlen=4),
        ).items():
            setattr(mw, attr, value)
        # The shell chrome (header/footer styling) is owned by the system
        # status mixin; stub it only until that method lands so this file
        # also runs against the pre-chrome tree.  Post-integration the real
        # methods are used (``hasattr`` on the class sees the mixin).
        if not hasattr(MainWindow, "_install_shell_chrome"):
            mw._install_shell_chrome = lambda: None
        if not hasattr(MainWindow, "_sync_shell_chrome"):
            mw._sync_shell_chrome = lambda: None
        # Keep the harness offline: Settings-leave refresh would otherwise
        # spawn network checks/stats fetches.
        mw._check_network_connections_async = lambda *a, **k: None
        mw.refresh_hubcap_stats = lambda *a, **k: None
        mw.sequence_timeout = QTimer(mw)
        mw.sequence_timeout.setSingleShot(True)
        mw.sequence_timeout.timeout.connect(mw.key_sequence.clear)

        mw._setup_ui()
        mw.resize(1000, 640)
        mw.show()
        self.app.processEvents()
        self._windows.append(mw)
        return mw

    # -- helpers ---------------------------------------------------------------

    def _current_settings_tab(self, dialog):
        return dialog.tab_widget.tabText(dialog.tab_widget.currentIndex())

    def _embedded_dialogs(self, mw, cls):
        return mw.findChildren(cls)

    def _press_escape(self, widget):
        """Deliver a genuine Escape key event (replaces old Back clicks)."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        QTest.keyClick(widget, Qt.Key.Key_Escape)

    # -- real tab switch ---------------------------------------------------------

    def test_home_settings_library_real_tab_switch(self):
        from ui.dialogs.gamelibrary import GameLibraryDialog
        from ui.dialogs.settings import SettingsDialog

        mw = self.make_window()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertIsNone(mw._settings_dialog)
        self.assertIsNone(mw._library_dialog)
        self.assertIsNone(mw.downloads_surface)

        # Settings: lazy, embedded (not a window), deep-linked tab.
        mw.open_settings(initial_tab="Downloads")
        self.app.processEvents()
        settings = mw._settings_dialog
        self.assertIsNotNone(settings)
        self.assertEqual(mw._shell_page, "settings")
        self.assertTrue(settings.isVisible())
        self.assertFalse(settings.isWindow())
        self.assertFalse(settings.title_bar.isVisible())
        self.assertIs(settings.main_window, mw)
        self.assertFalse(mw.main_container.isVisible())
        self.assertFalse(mw.bottom_widget.isVisible())
        # Footer + titlebar stay available on every page.
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise
        self.assertEqual(self._current_settings_tab(settings), "Downloads")
        self.assertEqual(self._embedded_dialogs(mw, SettingsDialog), [settings])
        self.assertIsNone(mw.downloads_surface)

        # Re-opening Settings switches tab on the same instance.
        mw.open_settings(initial_tab="ASSella")
        self.app.processEvents()
        self.assertIs(mw._settings_dialog, settings)
        self.assertEqual(self._current_settings_tab(settings), "ASSella")
        self.assertEqual(self._embedded_dialogs(mw, SettingsDialog), [settings])

        # Library: lazy, embedded, same window; Settings page hidden.
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        self.assertIsNotNone(library)
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(library.isVisible())
        self.assertFalse(library.isWindow())
        self.assertFalse(library.title_bar.isVisible())
        self.assertIs(library.main_window, mw)
        self.assertFalse(settings.isVisible())
        self.assertFalse(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise
        self.assertEqual(self._embedded_dialogs(mw, GameLibraryDialog), [library])

        mw.open_game_library()
        self.app.processEvents()
        self.assertIs(mw._library_dialog, library)
        self.assertEqual(self._embedded_dialogs(mw, GameLibraryDialog), [library])

        # Home again: embedded pages hidden (retained), home sections back.
        mw.show_home()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertFalse(settings.isVisible())
        self.assertFalse(library.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise

    # -- stage 2 shared page registry ---------------------------------------------------

    def test_shell_registry_temp_page_dispatch_sync_and_fallbacks(self):
        """A patched-in registry page gets a tab, mirrors, dispatch and sync.

        The temporary page must not leak into the real registry
        (``patch.dict`` restores it) and no production page is added here.
        """
        from types import SimpleNamespace
        from unittest import mock

        from ui.shell_pages import SHELL_PAGES, ShellPage

        calls = []

        def _temp_handler(window):
            calls.append(window)
            window._shell_page = "temp"

        # Legacy Health fallback lives in the registry handler: a window
        # without ``open_health`` deep-links via ``open_settings`` instead.
        seen = []
        legacy = SimpleNamespace(
            open_settings=lambda initial_tab=None: seen.append(
                ("settings", initial_tab)
            )
        )
        SHELL_PAGES["health"].handler(legacy)
        modern = SimpleNamespace(
            open_health=lambda: seen.append("health"),
            open_settings=lambda initial_tab=None: seen.append(
                ("settings", initial_tab)
            ),
        )
        SHELL_PAGES["health"].handler(modern)
        self.assertEqual(seen, [("settings", "Health"), "health"])

        with mock.patch.dict(
            SHELL_PAGES,
            {"temp": ShellPage("Temp", _temp_handler, tooltip="Temp tip")},
        ):
            mw = self.make_window()
            bar = mw.bottom_titlebar
            self.assertIn(
                "Temp", [btn.text() for btn in bar.shell_tab_buttons]
            )
            temp_btn = next(
                btn for btn in bar.shell_tab_buttons if btn.text() == "Temp"
            )
            # Mirrored refs, like the five built-in pages.
            self.assertIs(bar.shell_temp_button, temp_btn)
            self.assertIs(mw.shell_temp_button, temp_btn)
            self.assertEqual(temp_btn.toolTip(), "Temp tip")
            temp_sheet = temp_btn.styleSheet()
            self.assertEqual(temp_sheet, mw.shell_home_button.styleSheet())
            self.assertIn(":checked", temp_sheet)

            temp_btn.click()
            self.app.processEvents()
            self.assertEqual(calls, [mw])
            self.assertEqual(mw._shell_current_page(), "temp")
            mw._sync_shell_chrome()
            self.app.processEvents()
            self.assertTrue(temp_btn.isChecked())
            self.assertFalse(mw.shell_home_button.isChecked())

            # Unknown pages fall back to Home in validation and sync.
            mw._shell_page = "nope"
            self.assertEqual(mw._shell_current_page(), "home")
            mw._sync_shell_chrome()
            self.app.processEvents()
            self.assertTrue(mw.shell_home_button.isChecked())
            self.assertFalse(temp_btn.isChecked())

            # An open Downloads surface outranks the registry page.
            mw._shell_page = "temp"
            mw._downloads_open = True
            mw._sync_shell_chrome()
            self.app.processEvents()
            self.assertTrue(mw.shell_downloads_button.isChecked())
            self.assertFalse(temp_btn.isChecked())
            mw._downloads_open = False
            mw._sync_shell_chrome()
            self.app.processEvents()
            self.assertTrue(temp_btn.isChecked())

    # -- single top titlebar ---------------------------------------------------------

    def test_single_top_titlebar_tabs_no_wordmark_or_duplicate_steam(self):
        mw = self.make_window()
        bar = mw.bottom_titlebar
        # One bar, on top by default, hosting the four tabs in order.
        self.assertEqual(mw.layout.indexOf(bar), 0)
        # Taller ~42px bar: labels, underline and focus ring never clip.
        self.assertGreaterEqual(bar.height(), 40)
        self.assertEqual(
            [btn.text() for btn in bar.shell_tab_buttons],
            ["Home", "Health", "Library", "Settings", "Downloads"],
        )
        # Larger readable labels (~13px), tall enough for the underline.
        for btn in bar.shell_tab_buttons:
            self.assertGreaterEqual(btn.height(), 28, btn.text())
        # Full labels fit at the compact 800px width (no clipping from
        # inherited icon-button sizing): every tab is at least as wide
        # as its text plus padding and wider than its own size hint need.
        mw.resize(800, 410)
        self.app.processEvents()
        for btn in bar.shell_tab_buttons:
            needed = btn.fontMetrics().horizontalAdvance(btn.text()) + 20
            self.assertGreaterEqual(btn.width(), needed, btn.text())
            self.assertGreaterEqual(btn.width(), btn.minimumWidth(), btn.text())
        # Tabs are centred on the full titlebar (not the leftover space
        # between unequal side sections) and overlap neither side.
        tabs = bar._tabs_widget
        self.assertLessEqual(
            abs(tabs.geometry().center().x() - bar.width() // 2), 4,
            f"tabs centred: {tabs.geometry()} vs bar width {bar.width()}",
        )
        for side in (bar._left_widget, bar._right_widget):
            self.assertTrue(
                tabs.geometry().intersects(side.geometry()) is False
                or tabs.geometry().left() >= side.geometry().right()
                or side.geometry().left() >= tabs.geometry().right(),
                f"tabs {tabs.geometry()} overlap side {side.geometry()}",
            )
        # Flat selection: checked = accent label + painted fine underline,
        # never a filled/box background; focus is visibly ringed.
        from PyQt6.QtWidgets import QPushButton

        for btn in bar.shell_tab_buttons:
            self.assertIsNot(
                type(btn).paintEvent, QPushButton.paintEvent,
                "tab paints its own underline/focus ring",
            )
        home_sheet = mw.shell_home_button.styleSheet()
        checked_block = home_sheet.split("QPushButton:checked")[1].split("}")[0]
        self.assertIn("transparent", checked_block)
        self.assertNotIn("background-color: rgba", checked_block)
        self.assertIn(DARK_ACCENT, checked_block.lower(), "accent selected label")
        self.assertIn("font-size: 13px", home_sheet)
        self.assertIn(":focus", home_sheet)
        mw.shell_home_button.setFocus()
        self.app.processEvents()
        self.assertTrue(mw.shell_home_button.hasFocus())
        # Programmatic/mouse focus must not draw the keyboard-only ring
        # (that would box the selected tab); only Tab/Backtab arrival does.
        self.assertFalse(
            getattr(mw.shell_home_button, "_keyboard_focus", True),
            "non-keyboard focus stays ring-free",
        )
        # The empty title label is pinned out of the tab area entirely.
        self.assertEqual(bar.title_label.geometry().width(), 0)
        self.assertFalse(bar.title_label.geometry().intersects(tabs.geometry()))
        # No ASSElla wordmark, no separate header, no duplicated Steam label.
        self.assertIsNone(getattr(mw, "shell_header", None))
        self.assertIsNone(getattr(mw, "shell_brand_label", None))
        self.assertIsNone(getattr(mw, "shell_steam_status", None))
        self.assertIsNone(getattr(mw, "quote_label", None))
        self.assertIsNone(getattr(mw, "footer_widget", None))
        self.assertIsNone(getattr(mw, "downloads_button", None))
        # Icon, important links and window controls survive in the same bar.
        self.assertFalse(bar.logo_label.pixmap().isNull())
        self.assertTrue(bar.discord_button.isVisible())
        self.assertTrue(bar.github_button.isVisible())
        self.assertIsNotNone(bar.minimize_button)
        self.assertIsNotNone(bar.maximize_button)
        self.assertIsNotNone(bar.close_button)
        # Selected state follows navigation.
        self.assertTrue(mw.shell_home_button.isChecked())
        mw.open_settings()
        self.app.processEvents()
        self.assertTrue(mw.shell_settings_button.isChecked())
        self.assertFalse(mw.shell_home_button.isChecked())
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertTrue(mw.shell_downloads_button.isChecked())
        mw.close_downloads_surface()
        self.app.processEvents()
        self.assertTrue(mw.shell_settings_button.isChecked())
        # Home status: ONE flat strip (name:value items, live values in
        # colour + tooltip), no expand toggle/details, no Library/SteamDB.
        from PyQt6.QtWidgets import QWidget

        mw.show_home()
        self.app.processEvents()
        self.assertTrue(mw.dashboard_widget.isVisible())
        # ~36px balanced status row (generous side space, centred items).
        self.assertGreaterEqual(mw.dashboard_widget.height(), 34)
        self.assertLessEqual(mw.dashboard_widget.height(), 40)
        self.assertIsNone(mw.findChild(QWidget, "shell_system_status_toggle"))
        self.assertIsNone(mw.findChild(QWidget, "shell_system_status_details"))
        self.assertIsNone(getattr(mw, "shell_system_status_toggle", None))
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QLabel, QWidget

        strip = mw.findChild(QWidget, "shell_status_strip")
        self.assertIsNotNone(strip)
        self.assertTrue(strip.isVisible())
        strip_labels = strip.findChildren(QLabel)
        strip_texts = [lbl.text() for lbl in strip_labels]
        # Each name has a tiny painted semantic dot beside it (a plain
        # widget, so it never pollutes the name labels above).
        dots = getattr(mw, "shell_status_dots", {})
        self.assertEqual(
            list(dots),
            ["health", "stealth", "api", "sls", "steam", "provider", "assella"],
        )
        for dot in dots.values():
            self.assertEqual((dot.width(), dot.height()), (6, 6))
        # Coloured names only; full values live in tooltip/accessible.
        # The API item is the exception: its numeric quota stays visible.
        self.assertEqual(
            [t.split(":")[0] for t in strip_texts],
            ["Health", "Stealth", "API", "SLS", "Steam", "Hubcap", "ASSella"],
            strip_texts,
        )
        for _lbl, _text in zip(strip_labels, strip_texts):
            if _lbl is mw.shell_status_labels["api"]:
                self.assertTrue(_text.startswith("API:"), _text)
            else:
                self.assertNotIn(":", _text, _text)
                self.assertIn(":", _lbl.toolTip(), _text)
        for forbidden in ("Library", "SteamDB"):
            self.assertFalse(
                any(forbidden in t for t in strip_texts), strip_texts
            )
        for value in (
            mw.health_status_value,
            mw.stealth_status_value,
            mw.library_size_value,
            mw.steamdb_status_value,
            mw.steam_conn_value,
        ):
            self.assertFalse(strip.isAncestorOf(value), value.text())
        # Every item sits fully inside the strip/dashboard at 800x410.
        for lbl in strip_labels:
            self.assertGreaterEqual(lbl.x(), 0, lbl.text())
            self.assertLessEqual(
                lbl.geometry().right(), mw.dashboard_widget.width(), lbl.text()
            )
            self.assertLessEqual(
                lbl.geometry().bottom(), mw.dashboard_widget.height(), lbl.text()
            )
        # Items carry the value colour + value-in-tooltip, and the
        # important ones stay clickable (Health -> top-level health page).
        for name_widget, label in (
            (mw.shell_health_name, "Health"),
            (mw.shell_stealth_name, "Stealth"),
        ):
            self.assertEqual(name_widget.text(), label)
            self.assertIn("color:", name_widget.styleSheet())
            self.assertIn("Checking", name_widget.toolTip())
            self.assertEqual(
                name_widget.cursor().shape(), Qt.CursorShape.PointingHandCursor
            )
        QTest.mouseClick(
            mw.shell_health_name,
            Qt.MouseButton.LeftButton,
            pos=mw.shell_health_name.rect().center(),
        )
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "health")
        mw.show_home()
        self.app.processEvents()
        self.assertTrue(mw.dashboard_widget.isVisible())

        # Explicit bottom stays coherent: same single bar, still tabbed.
        mw.reposition_titlebar("bottom")
        self.app.processEvents()
        self.assertEqual(mw.layout.indexOf(bar), mw.layout.count() - 1)
        self.assertTrue(mw.shell_library_button.isVisible())
        mw.shell_library_button.click()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(mw.shell_library_button.isChecked())
        mw.reposition_titlebar("top")
        self.app.processEvents()
        self.assertEqual(mw.layout.indexOf(bar), 0)

    # -- titlebar star drift ------------------------------------------------------

    def test_titlebar_star_drift_moves_and_stays_visibility_bounded(self):
        from unittest.mock import patch

        mw = self.make_window()
        bar = mw.bottom_titlebar
        self.assertTrue(bar._star_timer.isActive())
        self.assertEqual(bar._star_timer.interval(), 60)
        before = bar._star_elapsed
        bar._tick_stars()
        self.assertAlmostEqual(bar._star_elapsed - before, 0.06, places=3)
        # The painted sky changes as elapsed time advances.
        first = bar.grab().toImage()
        bar._star_elapsed += 5.0
        self.assertNotEqual(first, bar.grab().toImage())

        bar.hide()
        self.app.processEvents()
        self.assertFalse(bar._star_timer.isActive())
        bar.show()
        self.app.processEvents()
        self.assertTrue(bar._star_timer.isActive())
        with patch("ui.bottom_titlebar.prefers_reduced_motion", return_value=True):
            bar._sync_star_timer()
        self.assertFalse(bar._star_timer.isActive())

    # -- default window size / compact resize retained -----------------------------------

    def test_default_window_size_800x486_both_paths_and_compact_retained(self):
        from unittest.mock import patch

        from PyQt6.QtCore import QRect
        from PyQt6.QtWidgets import QApplication

        mw = self.make_window()

        class _Screen:
            def availableGeometry(self):  # noqa: N802 - Qt naming
                return QRect(0, 0, 1920, 1080)

        with patch.object(QApplication, "primaryScreen", return_value=_Screen()):
            mw._setup_window_properties()
        self.assertEqual((mw.width(), mw.height()), (800, 486))

        with patch.object(QApplication, "primaryScreen", return_value=None):
            mw._setup_window_properties()
        self.assertEqual((mw.width(), mw.height()), (800, 486))

        # Compact stays reachable: nothing forces the 486 default back.
        self.assertLess(mw.minimumHeight(), 486)
        mw.resize(800, 410)
        self.app.processEvents()
        self.assertEqual((mw.width(), mw.height()), (800, 410))

    # -- navigation sky photo (bundled / custom override / fallback) ---------------------

    def test_navigation_sky_bundled_custom_override_and_fallback(self):
        import tempfile
        from unittest.mock import patch

        from PyQt6.QtGui import QColor, QPixmap

        mw = self.make_window()
        bar = mw.bottom_titlebar

        # Bundled photograph, loaded once at startup and cached.
        self.assertFalse(bar._sky_pixmap.isNull())
        self.assertFalse(bar._sky_is_custom)
        self.assertEqual(bar._sky_pixmap.width(), 2000)
        image = bar.grab().toImage()
        top_colours = {
            image.pixelColor(x, 2).name() for x in range(0, bar.width(), 7)
        }
        self.assertGreater(
            len(top_colours), 8, "bundled sky must paint photographic variation"
        )
        # No file IO per frame: repainting never re-resolves the override.
        with patch("ui.bottom_titlebar.get_data_file_path") as resolve:
            bar.update()
            bar.grab()
            bar.grab()
            resolve.assert_not_called()

        with tempfile.TemporaryDirectory(prefix="nav-sky-") as tmp:
            root = Path(tmp)
            # PNG content in the .jpg-named override file loads by content.
            override = root / "navigation-background.jpg"
            solid = QPixmap(400, 100)
            solid.fill(QColor("#ff00ff"))
            self.assertTrue(solid.save(str(override), "PNG"))
            with patch(
                "ui.bottom_titlebar.get_data_file_path", return_value=override
            ):
                loaded, is_custom = bar._load_navigation_sky()
            self.assertTrue(is_custom)
            self.assertFalse(loaded.isNull())

            # Custom image: painted (theme-washed), with NO synthetic
            # grey fleck overlay on top of it.
            bar._sky_pixmap, bar._sky_is_custom = loaded, True
            fleck_calls = []
            bar._star_field.draw = lambda *a, **k: fleck_calls.append(1)
            self.app.processEvents()
            custom_image = bar.grab().toImage()
            self.assertEqual(fleck_calls, [])
            sample = custom_image.pixelColor(bar.width() // 2, 2)
            self.assertGreater(sample.red(), 45, sample.name())
            self.assertGreater(sample.blue(), 45, sample.name())
            self.assertLess(sample.green(), 60, sample.name())

            # Light theme: the wash follows the surface colour, so the
            # same photo sits behind dark ink instead of the dark wash.
            mw.background_color = "#f5f7fa"
            bar._apply_style()
            self.assertEqual(bar._sky_overlay.alpha(), 212)
            self.assertGreater(bar._sky_overlay.lightness(), 128)
            light_sample = bar.grab().toImage().pixelColor(bar.width() // 2, 2)
            self.assertGreater(light_sample.green(), 150, light_sample.name())
            mw.background_color = DARK_BG
            bar._apply_style()
            del bar._star_field.draw

            # Corrupt override falls back to the bundled sky...
            corrupt = root / "navigation-background.jpg"
            corrupt.write_bytes(b"not an image")
            with patch(
                "ui.bottom_titlebar.get_data_file_path", return_value=corrupt
            ):
                loaded, is_custom = bar._load_navigation_sky()
            self.assertFalse(is_custom)
            self.assertEqual(loaded.width(), 2000)

            # ...and with no image at all the synthetic flecks take over.
            bar._sky_pixmap = QPixmap()
            fleck_calls = []
            bar._star_field.draw = lambda *a, **k: fleck_calls.append(1)
            bar.grab()
            self.assertEqual(len(fleck_calls), 1)

    # -- strip click handlers must be void ---------------------------------------------

    def test_strip_clickable_labels_tolerate_non_none_handler_returns(self):
        # Regression: mousePress lambdas returning the open_settings/
        # open_health dialog crashed QTest.mouseClick with
        # "TypeError: invalid argument to sipBadCatcherResult()".
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        mw = self.make_window()
        sentinel = object()
        calls = []
        mw.open_settings = lambda initial_tab=None: (
            calls.append(("settings", initial_tab)),
            sentinel,
        )[1]
        mw.open_health = lambda: (calls.append(("health",)), sentinel)[1]
        clickable = [
            mw.shell_health_name,
            mw.shell_stealth_name,
            mw.shell_status_labels["api"],
            mw.shell_status_labels["sls"],
            mw.shell_status_labels["provider"],
        ]
        for lbl in clickable:
            QTest.mouseClick(
                lbl, Qt.MouseButton.LeftButton, pos=lbl.rect().center()
            )
            self.app.processEvents()
        self.assertEqual(
            calls,
            [
                ("health",),
                ("settings", "stealth"),
                ("settings", "Providers"),
                ("health",),
                ("settings", "Providers"),
            ],
        )

    # -- status dot rings -----------------------------------------------------------

    def test_status_dot_paints_hollow_ring_all_statuses(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QColor
        from ui.main_window_mixins.system_status import _StatusDot

        for color in ("#ff0000", "#00ff00", "#888888"):
            with self.subTest(color=color):
                dot = _StatusDot()
                dot.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
                dot.set_color(color)
                dot.show()
                self.app.processEvents()
                pixmap = dot.grab()
                image = pixmap.toImage()
                self.assertFalse(image.isNull())
                # Ring edge carries the colour; the centre stays hollow.
                edge = image.pixelColor(3, 0)
                self.assertGreater(edge.alpha(), 160)
                self.assertEqual(edge.name(), QColor(color).name())
                centre = image.pixelColor(3, 3)
                self.assertEqual(centre.alpha(), 0, (color, centre.name()))
                # Still decorative only: never clickable/focusable.
                self.assertTrue(
                    dot.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                )
                self.assertEqual(dot.focusPolicy(), Qt.FocusPolicy.NoFocus)
                dot.deleteLater()
        self.app.processEvents()

    # -- settings persistence ------------------------------------------------------

    def test_settings_persistence_on_leave_and_reopen(self):
        mw = self.make_window()
        mw.open_settings()
        self.app.processEvents()
        dialog = mw._settings_dialog
        checkbox = dialog.check_updates_on_boot_checkbox
        self.assertIsNotNone(checkbox)
        self.assertFalse(checkbox.isChecked())
        checkbox.setChecked(True)

        mw.show_home()
        self.app.processEvents()
        self.assertTrue(
            self._real_settings.value("check_updates_on_boot", False, type=bool)
        )
        self.assertFalse(dialog.isVisible())

        mw.open_settings()
        self.app.processEvents()
        self.assertIs(mw._settings_dialog, dialog)
        self.assertTrue(dialog.check_updates_on_boot_checkbox.isChecked())
        mw.show_home()
        self.app.processEvents()

    # -- health top-level page / settings restoration -------------------------------------------

    def test_health_top_level_tab_restores_previous_settings_page(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        from ui.dialogs.settings import SettingsDialog

        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_settings(initial_tab="Downloads")
        self.app.processEvents()
        dialog = mw._settings_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(self._current_settings_tab(dialog), "Downloads")
        self.assertFalse(dialog._nav_list.isHidden())
        # Health stays registered but is hidden from the embedded sidebar.
        self.assertIsNotNone(dialog._health_tab_index)
        self.assertTrue(
            dialog._nav_list.item(dialog._health_tab_index).isHidden()
        )

        # Top-level Health: same single lazy dialog, sidebar gone, and
        # the compact window is not resized for it.
        mw.open_health()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "health")
        self.assertIs(mw._settings_dialog, dialog)
        self.assertEqual(self._embedded_dialogs(mw, SettingsDialog), [dialog])
        self.assertEqual(self._current_settings_tab(dialog), "Health")
        self.assertTrue(dialog._nav_list.isHidden())
        self.assertTrue(mw.shell_health_button.isChecked())
        self.assertFalse(mw.shell_settings_button.isChecked())
        self.assertEqual((mw.width(), mw.height()), (800, 410))

        # Selecting Settings returns the previous non-health page.
        mw.open_settings()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "settings")
        self.assertEqual(self._current_settings_tab(dialog), "Downloads")
        self.assertFalse(dialog._nav_list.isHidden())
        self.assertTrue(mw.shell_settings_button.isChecked())

        # Downloads opened from Health returns to Health (sidebar hidden).
        mw.open_health()
        self.app.processEvents()
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual(mw._shell_previous_page, "health")
        self.assertFalse(dialog.isVisible())
        self._press_escape(mw.downloads_surface)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "health")
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog._nav_list.isHidden())
        self.assertEqual(self._current_settings_tab(dialog), "Health")

        # Escape from Health goes Home and saves (worker cleanup ran);
        # the shell Health tab then resumes the same dialog live.
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertFalse(dialog.isVisible())
        self.assertTrue(getattr(dialog, "_closing_saved", False))
        mw.shell_health_button.click()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "health")
        self.assertIs(mw._settings_dialog, dialog)
        self.assertFalse(getattr(dialog, "_embedded_paused", True))
        mw.shell_settings_button.click()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "settings")
        self.assertEqual(self._current_settings_tab(dialog), "Downloads")

        # Deep link by name also lands on the top-level page, and the
        # standalone dialog keeps its own (visible) sidebar entry.
        mw.open_settings(initial_tab="Health")
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "health")
        self.assertTrue(dialog._nav_list.isHidden())
        standalone = SettingsDialog(mw, initial_tab="Health")
        self._windows.append(standalone)
        standalone.show()
        self.app.processEvents()
        self.assertFalse(standalone._nav_list.item(standalone._health_tab_index).isHidden())
        self.assertFalse(standalone._nav_list.isHidden())
        self.assertEqual(self._current_settings_tab(standalone), "Health")
        standalone.hide()

    # -- PySocks health warning ---------------------------------------------------------------------

    def test_health_pysocks_warning_missing_and_present(self):
        import importlib.util
        from unittest import mock

        from PyQt6.QtWidgets import QLabel

        from ui.dialogs.settings import SettingsDialog

        mw = self.make_window()
        real_find_spec = importlib.util.find_spec
        warning_text = (
            "PySocks missing — Stealth-routed updates will fail. "
            "Install PySocks in the Python environment running ASSella."
        )

        def build(spec):
            def _find_spec(name, package=None):
                if name == "socks":
                    return spec
                return real_find_spec(name, package)

            with mock.patch("importlib.util.find_spec", side_effect=_find_spec):
                dialog = SettingsDialog(mw, initial_tab="Health")
                self._windows.append(dialog)
                dialog.show()
                self.app.processEvents()
            return dialog

        missing = build(None)
        missing_lbl = getattr(missing, "health_pysocks_warning_lbl", None)
        self.assertIsNotNone(missing_lbl)
        self.assertEqual(missing_lbl.text(), warning_text)
        self.assertTrue(missing_lbl.wordWrap())
        self.assertEqual(missing_lbl.accessibleName(), "PySocks missing warning")
        self.assertEqual(missing_lbl.accessibleDescription(), warning_text)
        missing.hide()

        present = build(object())
        self.assertIsNone(getattr(present, "health_pysocks_warning_lbl", None))
        self.assertFalse(
            any(
                lbl.text() == warning_text
                for lbl in present.health_tab.findChildren(QLabel)
            )
        )
        present.hide()

    # -- embedded sizing regression -----------------------------------------------------------------

    def test_embedded_settings_pages_do_not_force_shell_size(self):
        from PyQt6.QtWidgets import QScrollArea, QVBoxLayout, QWidget

        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_settings()
        self.app.processEvents()
        dialog = mw._settings_dialog
        labels = [
            dialog.tab_widget.tabText(i)
            for i in range(dialog.tab_widget.count())
        ]
        # Every real lazy page (Advanced/Providers/Theme were the ones
        # whose minimum size used to force the window open) leaves the
        # user's 800x410 window untouched, visible or hidden afterwards.
        for index, label in enumerate(labels):
            dialog.tab_widget.setCurrentIndex(index)
            self.app.processEvents()
            self.assertEqual(
                (mw.width(), mw.height()), (800, 410), label
            )
        self.assertLessEqual(dialog.minimumSizeHint().width(), 800)
        self.assertLessEqual(dialog.minimumSizeHint().height(), 410)

        # Synthetic oversized lazy content (the reproduced 1260x850
        # child): the embedded boundary scrolls it instead of growing
        # the shell, and it stays reachable.
        def _build_oversized():
            big = QWidget()
            big.setMinimumSize(1260, 850)
            big.setLayout(QVBoxLayout())
            dialog.tab_widget.addTab(big, "Oversized")

        big_idx = dialog.tab_widget.addLazyTab("Oversized", _build_oversized)
        dialog.tab_widget.setCurrentIndex(big_idx)
        self.app.processEvents()
        self.assertEqual((mw.width(), mw.height()), (800, 410))
        holder = dialog.tab_widget.widget(big_idx)
        scrolls = holder.findChildren(QScrollArea)
        self.assertTrue(scrolls, "oversized page is behind a boundary scroll")
        self.assertGreater(scrolls[0].verticalScrollBar().maximum(), 0)
        big = scrolls[0].widget()
        self.assertEqual((big.minimumWidth(), big.minimumHeight()), (1260, 850))
        dialog.tab_widget.removeTab(big_idx)
        self.app.processEvents()
        self.assertEqual((mw.width(), mw.height()), (800, 410))

        # And the window does not stay grown after returning Home.
        mw.show_home()
        self.app.processEvents()
        self.assertEqual((mw.width(), mw.height()), (800, 410))

    # -- downloads return / escape -----------------------------------------------------------------

    def test_downloads_return_restores_previous_page_and_escape_goes_home(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        mw = self.make_window()
        mw.open_settings()
        self.app.processEvents()
        settings = mw._settings_dialog

        # Downloads opened from Settings; Back returns to Settings.
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual(mw._shell_previous_page, "settings")
        self.assertTrue(mw.downloads_surface.isVisible())
        self.assertFalse(settings.isVisible())
        self.assertFalse(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise

        self._press_escape(mw.downloads_surface)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "settings")
        self.assertIs(mw._settings_dialog, settings)
        self.assertTrue(settings.isVisible())
        self.assertFalse(mw.downloads_surface.isVisible())
        self.assertFalse(mw.main_container.isVisible())

        # Escape from Settings goes Home.
        QTest.keyClick(settings, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertFalse(settings.isVisible())

        # Downloads opened from Home returns Home (existing seam behaviour).
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual(mw._shell_previous_page, "home")
        mw.close_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertTrue(mw.shell_downloads_button.hasFocus())

        # Same excursion from Library, then Escape-to-Home from Library.
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual(mw._shell_previous_page, "library")
        self.assertFalse(library.isVisible())
        self._press_escape(mw.downloads_surface)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(library.isVisible())
        QTest.keyClick(library, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(mw.main_container.isVisible())
        self.assertFalse(library.isVisible())

    # -- library deep link ---------------------------------------------------------------------------

    def test_library_deep_link_preserved(self):
        from ui.dialogs.gamelibrary import GameLibraryDialog

        mw = self.make_window()
        captured = []
        original = GameLibraryDialog._show_details_for_appid
        GameLibraryDialog._show_details_for_appid = (
            lambda self, appid: captured.append(str(appid))
        )
        try:
            mw.open_game_library(show_details_for_appid="480")
            self.app.processEvents()
            self.assertEqual(mw._shell_page, "library")
            self.assertEqual(captured, ["480"])

            # Re-opening the live page forwards the new deep link too.
            mw.open_game_library(show_details_for_appid="570")
            self.app.processEvents()
            self.assertEqual(captured, ["480", "570"])
            self.assertIsNotNone(mw._library_dialog)
        finally:
            GameLibraryDialog._show_details_for_appid = original

    # -- shutdown --------------------------------------------------------------------------------------

    def test_shutdown_saves_settings_and_pauses_library(self):
        mw = self.make_window()
        mw.open_settings()
        self.app.processEvents()
        dialog = mw._settings_dialog
        dialog.check_updates_on_boot_checkbox.setChecked(True)
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        self.assertTrue(
            self._real_settings.value("check_updates_on_boot", False, type=bool)
        )

        # Back on Settings with a fresh unsaved change, then shut the
        # window down: closeEvent must save it and pause the library.
        mw.open_settings()
        self.app.processEvents()
        dialog.check_updates_on_boot_checkbox.setChecked(False)

        # Keep the harness offline/harmless on a developer machine.
        stopped = []
        try:
            from core.steamdb_scraper import ByparrManager
            from utils.isp_bypass import TorManager

            orig_byparr_stop = ByparrManager.stop
            orig_tor_stop = TorManager.stop_tor
            ByparrManager.stop = classmethod(lambda cls: stopped.append("byparr"))
            TorManager.stop_tor = classmethod(lambda cls: stopped.append("tor"))
        except Exception:
            orig_byparr_stop = orig_tor_stop = None
        try:
            mw.close()
            self.app.processEvents()
        finally:
            if orig_byparr_stop is not None:
                ByparrManager.stop = orig_byparr_stop
                TorManager.stop_tor = orig_tor_stop

        self.assertFalse(
            self._real_settings.value("check_updates_on_boot", True, type=bool)
        )
        self.assertTrue(getattr(dialog, "_closing_saved", False))
        self.assertTrue(getattr(library, "_closing", False))
        self.assertFalse(mw.isVisible())
        if mw in self._windows:
            self._windows.remove(mw)

    # -- real app.exec() returns on main-window close ------------------------------------------------

    def test_exit_with_secondary_window(self):
        """Closing the main window ends the real loop, even with another window.

        Regression target: ``closeEvent`` must call ``QApplication.exit(0)``
        so a visible secondary QWidget does not keep ``app.exec()`` alive
        (the app would appear to close but the process would hang).

        ``app.exec()`` must not run in the shared suite process: its
        exit/teardown poisons later Qt tests (deleted windows in
        ``tearDown``).  The parent therefore re-runs only this test in a
        child process (sentinel env var) and returns; ``check=True``
        surfaces any child failure here.
        """
        if os.environ.get(_EXIT_WITH_SECONDARY_CHILD) != "1":
            import subprocess

            subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "ShellNavigationTests.test_exit_with_secondary_window",
                ],
                env={**os.environ, _EXIT_WITH_SECONDARY_CHILD: "1"},
                timeout=15,
                check=True,
            )
            return

        from unittest import mock

        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QWidget

        from ui.main_window import MainWindow

        self._windows = []
        mw = self.make_window()
        mw.game_manager = mock.Mock()
        secondary = QWidget()
        secondary.resize(120, 80)
        secondary.show()
        self.app.processEvents()
        self.assertTrue(secondary.isVisible())

        # Offline/harmless teardown: real stubs so nothing touches the net.
        import core.steamdb_scraper as scraper
        import utils.isp_bypass as isp
        import utils.slssteam_integration as sls

        stopped = []
        QTimer.singleShot(50, mw.close)
        watchdog = QTimer()
        watchdog.timeout.connect(lambda: self.app.exit(91))
        watchdog.start(5000)
        with mock.patch.object(
            MainWindow, "_cleanup_logging", staticmethod(lambda: None)
        ), mock.patch.object(
            isp.TorManager, "stop_tor", classmethod(lambda cls: stopped.append("tor"))
        ), mock.patch.object(
            scraper.ByparrManager,
            "stop",
            classmethod(lambda cls: stopped.append("byparr")),
        ), mock.patch.object(
            sls, "register_shutdown", lambda: None
        ), mock.patch(
            "utils.kuroko.stop_stealth_tunnels",
            lambda: stopped.append("stealth"),
        ):
            code = self.app.exec()
            watchdog.stop()

        # Exit stops the loop, not widget visibility: assert only the
        # exit code (0, not the watchdog's 91) and the teardown ran.
        self.assertEqual(code, 0, "loop must end promptly, not hit the watchdog")
        self.assertEqual(stopped.count("stealth"), 1)
        # exec() may have torn mw down; keep tearDown off deleted objects.
        self._windows = []

    # -- embedded accept() must route through the shell ---------------------------------------------------
    #
    # Regression (blank centred titlebar after a game update): the
    # embedded Settings/Library pages are plain widgets, so the inherited
    # QDialog.accept() merely hid the page while the shell still claimed
    # that page was active -- Home sections stayed hidden and only the
    # titlebar remained, stretched down the window.  Accept (the path
    # library/actions.py takes after queueing/configuring) must navigate
    # like Esc/reject does: Downloads for a queued job, Home otherwise.

    def _assert_home_visible_at_compact_size(self, mw):
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertEqual((mw.width(), mw.height()), (800, 410))
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertEqual(mw.bottom_titlebar.y(), 0)
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertTrue(mw.simplified_terminal.isVisible())
        self.assertTrue(mw.simplified_terminal.panel_mid.isVisible())
        self.assertTrue(mw.simplified_terminal.refresh_updates_btn.isVisible())

    def test_embedded_settings_accept_returns_home(self):
        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_settings()
        self.app.processEvents()
        dialog = mw._settings_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(mw._shell_page, "settings")
        self.assertTrue(dialog.isVisible())
        self.assertFalse(mw.main_container.isVisible())

        dialog.accept()
        self._assert_home_visible_at_compact_size(mw)
        self.assertFalse(dialog.isVisible())
        self.assertTrue(getattr(dialog, "_embedded_paused", False))

        # A second (stale) accept on the paused page stays a no-op.
        dialog.accept()
        self._assert_home_visible_at_compact_size(mw)

    def test_embedded_library_accept_without_job_returns_home(self):
        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        self.assertIsNotNone(library)
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(library.isVisible())
        self.assertEqual(mw.job_queue.job_queue, [])
        self.assertFalse(mw.task_manager.is_processing)

        library.accept()
        self._assert_home_visible_at_compact_size(mw)
        self.assertFalse(library.isVisible())
        self.assertTrue(getattr(library, "_embedded_paused", False))

    def test_embedded_library_accept_with_queued_job_opens_downloads(self):
        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        self.assertIsNotNone(library)

        # The actions.py queued path: add_job() has just run (job waiting
        # in the queue) and the accept is marked for Downloads.
        mw.job_queue.job_queue.append(
            {
                "path": "/tmp/game.zip",
                "metadata": {"game_name": "Game Alpha", "appid": "480"},
            }
        )
        library._embedded_accept_target = "downloads"
        library.accept()
        self.app.processEvents()

        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual((mw.width(), mw.height()), (800, 410))
        self.assertIsNotNone(mw.downloads_surface)
        self.assertTrue(mw.downloads_surface.isVisible())
        self.assertTrue(mw.bottom_titlebar.isVisible())
        self.assertEqual(mw.bottom_titlebar.y(), 0)
        self.assertFalse(library.isVisible())
        self.assertTrue(getattr(library, "_embedded_paused", False))
        self.assertFalse(mw.main_container.isVisible())

    def test_paused_embedded_library_accept_does_not_navigate(self):
        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertTrue(getattr(library, "_embedded_paused", False))

        # A stale background completion accepting the hidden page must
        # not yank the user away from Downloads.
        library.accept()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertTrue(mw.downloads_surface.isVisible())
        self.assertFalse(library.isVisible())

    def test_standalone_library_accept_still_closes_as_dialog(self):
        from PyQt6.QtWidgets import QDialog

        from ui.dialogs.gamelibrary import GameLibraryDialog

        mw = self.make_window()
        original_scan = GameLibraryDialog._trigger_steam_scan
        GameLibraryDialog._trigger_steam_scan = lambda self: None
        try:
            library = GameLibraryDialog(mw)
        finally:
            GameLibraryDialog._trigger_steam_scan = original_scan
        self._windows.append(library)
        library.show()
        self.app.processEvents()
        self.assertFalse(getattr(library, "_embedded", True))
        self.assertEqual(mw._shell_page, "home")

        library.accept()
        self.app.processEvents()
        self.assertEqual(library.result(), QDialog.DialogCode.Accepted)
        self.assertFalse(library.isVisible())
        self.assertEqual(mw._shell_page, "home")
        self.assertIsNone(mw._library_dialog)

    # -- "Check again" real click: visible feedback + correct completion ----------------------------------

    def _fake_update_gm(self, parent, games, early_exit=False):
        from PyQt6.QtCore import QObject, pyqtSignal

        class FakeGM(QObject):
            library_updated = pyqtSignal()
            game_update_status_changed = pyqtSignal(str, str)
            scan_complete = pyqtSignal(int)
            update_check_started = pyqtSignal()
            all_updates_checked = pyqtSignal()
            update_checks_finished = pyqtSignal()

            def __init__(self):
                super().__init__(parent)
                self.games = games
                self.is_scanning = False
                self.manifest_check_task = None
                self.manifest_check_runner = None
                self.check_calls = []
                self._early_exit = early_exit

            def check_game_updates_async(self, is_periodic=False, force_refresh=False):
                self.check_calls.append((is_periodic, force_refresh))
                if self._early_exit:
                    # Real GameManager early exit: no manifest games, so
                    # no started signal -- all_updates_checked fires and
                    # the AT0-M tail follows behind update_checks_finished.
                    self.all_updates_checked.emit()
                else:
                    self.manifest_check_task = object()
                    self.manifest_check_runner = object()
                    self.update_check_started.emit()

            def finish_manifest_stage(self):
                self.manifest_check_task = None
                self.manifest_check_runner = None
                self.all_updates_checked.emit()

        return FakeGM()

    def _pump(self, rounds=6):
        for _ in range(rounds):
            self.app.processEvents()

    def test_check_again_real_click_feedback_and_completion(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        games = [
            {"appid": "480", "game_name": "Spacewar", "update_status": "update_available"},
            {"appid": "570", "game_name": "Dota 2", "update_status": "up_to_date"},
            {"appid": "730", "game_name": "Standalone", "update_status": "standalone"},
        ]
        gm = self._fake_update_gm(None, games)
        mw = self.make_window(game_manager=gm)
        mw.resize(800, 410)
        self._pump()
        btn = mw.simplified_terminal.refresh_updates_btn
        self.assertTrue(btn.isVisible())
        self.assertTrue(btn.isEnabled())
        self.assertEqual(btn.text(), "Check again")

        # A genuine mouse click (not .click()): press+release at centre.
        QTest.mouseClick(btn, Qt.MouseButton.LeftButton, pos=btn.rect().center())
        self._pump()

        # The click reached force_check_all_updates exactly once, forced.
        self.assertEqual(gm.check_calls, [(False, True)])
        # Cache/display policy unchanged: pending + standalone kept,
        # the up-to-date game reset for re-verification.
        self.assertEqual(games[0]["update_status"], "update_available")
        self.assertEqual(games[1]["update_status"], "checking")
        self.assertEqual(games[2]["update_status"], "standalone")
        # Visible feedback while the check runs.
        self.assertTrue(getattr(btn, "_is_loading", False))
        self.assertFalse(btn.isEnabled())
        self.assertEqual(btn.text(), "")

        # Manifest stage done (all_updates_checked) but the AT0-M tail
        # is still running: completion is NOT yet due.
        gm.finish_manifest_stage()
        self._pump()
        self.assertTrue(
            getattr(btn, "_is_loading", False),
            "spinner must survive until update_checks_finished",
        )
        self.assertFalse(btn.isEnabled())
        self.assertEqual(btn.text(), "")

        gm.update_checks_finished.emit()
        self._pump()
        self.assertFalse(getattr(btn, "_is_loading", True))
        self.assertTrue(btn.isEnabled())
        self.assertEqual(btn.text(), "Check again")

    def test_check_again_early_exit_path_shows_feedback_until_final_stage(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        games = [
            {"appid": "480", "game_name": "Spacewar", "update_status": "up_to_date"},
        ]
        gm = self._fake_update_gm(None, games, early_exit=True)
        mw = self.make_window(game_manager=gm)
        mw.resize(800, 410)
        self._pump()
        btn = mw.simplified_terminal.refresh_updates_btn
        self.assertTrue(btn.isVisible())
        self.assertTrue(btn.isEnabled())

        QTest.mouseClick(btn, Qt.MouseButton.LeftButton, pos=btn.rect().center())
        self._pump()

        self.assertEqual(gm.check_calls, [(False, True)])
        # Silent-refresh regression: the early-exit all_updates_checked
        # must not instantly clear the feedback -- the AT0-M tail is
        # still running behind update_checks_finished.
        self.assertTrue(
            getattr(btn, "_is_loading", False),
            "manual check must show loading on the early-exit path",
        )
        self.assertFalse(btn.isEnabled())
        self.assertEqual(btn.text(), "")

        gm.update_checks_finished.emit()
        self._pump()
        self.assertFalse(getattr(btn, "_is_loading", True))
        self.assertTrue(btn.isEnabled())
        self.assertEqual(btn.text(), "Check again")

    # -- modal callers keep standalone Settings -------------------------------------------------------------

    def test_modal_caller_uses_standalone_settings(self):
        from PyQt6.QtWidgets import QApplication, QDialog

        from ui.dialogs.settings import SettingsDialog

        mw = self.make_window()
        hooks = []
        mw._check_network_connections_async = lambda *a, **k: hooks.append("net")
        mw.refresh_hubcap_stats = lambda *a, **k: hooks.append("stats")
        modal = QDialog(mw)
        modal.setModal(True)
        modal.open()
        self.app.processEvents()
        exec_calls = []

        def fake_exec(self):
            exec_calls.append(self)
            return 0

        SettingsDialog.exec = fake_exec
        try:
            self.assertIs(QApplication.activeModalWidget(), modal)
            result = mw.open_settings(initial_tab="Downloads")
        finally:
            if "exec" in SettingsDialog.__dict__:
                delattr(SettingsDialog, "exec")
            modal.close()
            self.app.processEvents()
        self.assertEqual(len(exec_calls), 1)
        dialog = exec_calls[0]
        self._windows.append(dialog)
        self.assertIs(result, dialog)
        self.assertFalse(getattr(dialog, "_embedded", True))
        self.assertTrue(dialog.isWindow())
        self.assertIs(dialog.main_window, mw)
        # Old post-close hooks ran after exec; no inline page was created.
        self.assertEqual(hooks, ["net", "stats"])
        self.assertIsNone(mw._settings_dialog)
        self.assertEqual(mw._shell_page, "home")
        self.assertEqual(self._current_settings_tab(dialog), "Downloads")

    # -- steam scan retention while paused ---------------------------------------------------------------------

    def test_steam_scan_retained_while_paused_and_fresh_open_resets_to_accela(self):
        import core.steam_helpers as steam_helpers

        mw = self.make_window()
        mw.open_game_library()
        self.app.processEvents()
        library = mw._library_dialog
        # Offline: no real scan / image fetches from the fixture rows.
        library._trigger_steam_scan = lambda *a, **k: None
        library._start_pending_image_fetches = lambda *a, **k: None
        library.tab_bar.set_current_tab("steam")
        self.app.processEvents()
        self.assertEqual(library._active_tab, "steam")

        fake_games = [
            {"appid": "480", "game_name": "Spacewar", "size_on_disk": 1024},
            {"appid": "570", "game_name": "Dota 2", "size_on_disk": 2048},
        ]
        original_owned = steam_helpers.get_owned_steam_appids
        steam_helpers.get_owned_steam_appids = lambda *a, **k: {"480", "570"}
        try:
            # Downloads excursion pauses the library; the scan lands hidden.
            mw.open_downloads_surface()
            self.app.processEvents()
            self.assertTrue(library._embedded_paused)
            count_before = library.games_list.count()
            text_before = library.tab_bar.btn_steam.text()
            refresh_calls = []
            library._refresh_game_list = lambda *a, **k: refresh_calls.append(1)
            library._on_steam_scan_complete(list(fake_games))
            self.assertEqual(refresh_calls, [])
            self.assertEqual(
                [g["appid"] for g in library._steam_tab_games], ["480", "570"]
            )
            self.assertEqual(library._steam_tab_count, 2)
            self.assertTrue(library._steam_scanned_this_session)
            self.assertFalse(library._steam_scan_in_progress)
            self.assertEqual(library.games_list.count(), count_before)
            self.assertEqual(library.tab_bar.btn_steam.text(), text_before)
            del library.__dict__["_refresh_game_list"]

            # Back from Downloads retains the Steam source and paints it.
            self._press_escape(mw.downloads_surface)
            self.app.processEvents()
            self.assertEqual(mw._shell_page, "library")
            self.assertEqual(library._active_tab, "steam")
            self.assertEqual(library.tab_bar.current_tab(), "steam")
            self.assertEqual(library.games_list.count(), 2)

            # A normal fresh opening from Home defaults back to ASSella.
            mw.show_home()
            self.app.processEvents()
            mw.open_game_library()
            self.app.processEvents()
            self.assertEqual(mw._shell_page, "library")
            self.assertEqual(library._active_tab, "accela")
            self.assertEqual(library.tab_bar.current_tab(), "accela")
            self.assertTrue(library.tab_bar.btn_accela.isChecked())
            self.assertEqual(
                [g["appid"] for g in library._steam_tab_games], ["480", "570"]
            )
        finally:
            steam_helpers.get_owned_steam_appids = original_owned

    # -- standalone dialogs preserved --------------------------------------------------------------------

    def test_standalone_dialogs_preserved(self):
        mw = self.make_window()
        from ui.dialogs.settings import SettingsDialog

        dialog = SettingsDialog(mw)
        self._windows.append(dialog)
        self.assertFalse(getattr(dialog, "_embedded", True))
        self.assertTrue(dialog.isWindow())
        # Standalone keeps its own titlebar in its layout.
        self.assertGreaterEqual(dialog.main_layout.indexOf(dialog.title_bar), 0)
        dialog.hide()

        from ui.dialogs.gamelibrary import GameLibraryDialog

        original_scan = GameLibraryDialog._trigger_steam_scan
        GameLibraryDialog._trigger_steam_scan = lambda self: None
        try:
            library = GameLibraryDialog(mw)
        finally:
            GameLibraryDialog._trigger_steam_scan = original_scan
        self._windows.append(library)
        self.assertFalse(getattr(library, "_embedded", True))
        self.assertTrue(library.isWindow())
        self.assertGreaterEqual(library.layout().indexOf(library.title_bar), 0)
        library.hide()
        self.app.processEvents()

    # -- active job keeps the unified Home shell -------------------------------------------------

    def test_active_job_keeps_home_shell_visible(self):
        """A running job must not evict the unified Home shell.

        Regression for the reproduced footer screenshot: TaskManager start
        called ``SimplifiedTerminalWidget.show_active_job`` and
        ``UIStateManager.update_queue_visibility(True, False)``, which
        replaced the browsing dashboard with the legacy Active Download
        card plus an empty queue and hid the Home heading pills.  With the
        unified shell (``downloads_bar`` present) Home keeps its columns,
        its actions and its tabs, no empty legacy queue appears, nothing
        floats outside the 800x410 shell, and Library / Downloads are never
        forced back Home.
        """
        from types import SimpleNamespace
        from unittest import mock

        from core.download_status import RUNNING, DownloadStatusState
        from PyQt6.QtCore import QPoint, QRect
        from PyQt6.QtWidgets import QWidget

        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()

        # Populate Home with pending updates (offline, no artwork fetch).
        terminal = mw.simplified_terminal
        missing_art = Path("/tmp") / "assella-shell-nav-missing-art.jpg"
        with mock.patch.multiple(
            "utils.image_fetcher.ImageFetcher",
            get_cache_path=mock.DEFAULT,
            start=mock.DEFAULT,
        ) as patched:
            patched["get_cache_path"].return_value = missing_art
            patched["start"].side_effect = lambda *a, **k: None
            with mock.patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False):
                mw.game_manager = SimpleNamespace(
                    games=[
                        {
                            "appid": str(480 + i),
                            "game_name": name,
                            "update_status": "update_available",
                            "size_on_disk": 1024 * (i + 1),
                        }
                        for i, name in enumerate(
                            ("Spacewar", "Dota 2", "Counter-Strike 2")
                        )
                    ],
                    is_scanning=False,
                )
                mw.refresh_system_status = lambda: None
                terminal._do_update_stats()
                self.app.processEvents()
        # Restore the bare harness manager: the fixture namespace has no
        # scan_complete/library_updated signals the Library page connects to.
        mw.game_manager = None

        # Home truth before the job starts.
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(terminal.panel_mid.isVisible())
        self.assertTrue(terminal.panel_right.isVisible())
        self.assertTrue(mw.dashboard_widget.isVisible())
        self.assertTrue(mw.main_container.isVisible())
        self.assertTrue(mw.bottom_widget.isVisible())
        self.assertTrue(terminal.refresh_updates_btn.isVisible())
        self.assertTrue(terminal.update_all_btn.isVisible())
        self.assertEqual(terminal.layout.currentIndex(), 0)

        # The production start sequence, in the same order TaskManager makes
        # it: stage signal -> hero switch attempt -> queue refresh -> render.
        terminal.set_stage_status("download", "in_progress")
        terminal.show_active_job("Game Alpha", appid="987654321")
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertEqual(terminal.layout.currentIndex(), 0)
        mw.ui_state.update_queue_visibility(True, False)
        self.app.processEvents()
        self.assertFalse(mw.ui_state.queue_widget.isVisible())
        self.assertEqual(mw.ui_state.queue_list_widget.count(), 0)
        mw.ui_state.render_download_status(
            DownloadStatusState(
                phase=RUNNING,
                progress=55,
                speed_text="Speed: 10.6 MB/s | ETA: 15s remaining | Auto",
                status_text="Downloading: Game Alpha",
                controls_visible=True,
                progress_visible=True,
                speed_visible=True,
                pause_label="Pause",
            )
        )
        self.app.processEvents()

        # Home stays: columns, heading pills, tabs (compact 800x410).
        self.assertEqual(mw._shell_page, "home")
        self.assertEqual(terminal.layout.currentIndex(), 0)
        for widget in (
            terminal.idle_widget,
            terminal.panel_mid,
            terminal.panel_right,
            mw.dashboard_widget,
            mw.main_container,
            mw.bottom_widget,
        ):
            self.assertTrue(widget.isVisible(), widget)
        self.assertTrue(terminal.refresh_updates_btn.isVisible())
        self.assertTrue(terminal.update_all_btn.isVisible())
        for btn in mw.bottom_titlebar.shell_tab_buttons:
            self.assertTrue(btn.isVisible(), btn.text())
        self.assertTrue(mw.shell_home_button.isChecked())
        # The legacy hero card and its empty queue stay out of the way.
        self.assertFalse(terminal.active_widget.isVisible())
        self.assertFalse(terminal.active_game_card.isVisible())
        self.assertFalse(mw.ui_state.queue_widget.isVisible())
        # Stage plumbing still reaches the (hidden) legacy card.
        self.assertEqual(
            terminal.active_game_card.sub_lbl.text(), "Downloading game files..."
        )
        # The pill carries the live job; the long speed line is
        # tooltip/accessible-only now (no visible detail label), with
        # the % painted on the pill itself. It must reach the user somewhere.
        self.assertTrue(mw.downloads_bar.isVisible())
        self.assertIn("Game Alpha", mw.downloads_bar_name.text())
        self.assertIsNone(mw.downloads_bar_detail)
        self.assertTrue(mw.downloads_bar_percent.text().endswith("%"))
        bar_text = " ".join(
            (
                mw.downloads_bar_percent.text(),
                mw.downloads_bar.toolTip(),
                mw.downloads_bar.accessibleDescription(),
            )
        )
        self.assertIn("Speed: 10.6 MB/s | ETA: 15s remaining | Auto", bar_text)

        # Nothing floats outside the compact shell.
        mw.layout.activate()
        self.app.processEvents()
        bounds = mw.rect()
        for widget in mw.findChildren(QWidget):
            if not widget.isVisible():
                continue
            rect = QRect(widget.mapTo(mw, QPoint(0, 0)), widget.size())
            self.assertTrue(
                bounds.adjusted(-1, -1, 1, 1).contains(rect),
                f"{widget.objectName() or type(widget).__name__} at {rect} "
                f"outside the {bounds.width()}x{bounds.height()} shell",
            )

        # Navigation keeps working and is never forced back Home.
        mw.open_game_library()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(mw._library_dialog.isVisible())
        self.assertEqual(mw._shell_previous_page, "home")
        mw.open_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "downloads")
        self.assertEqual(mw._shell_previous_page, "library")
        mw.close_downloads_surface()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "library")
        self.assertTrue(mw._library_dialog.isVisible())
        mw.show_home()
        self.app.processEvents()
        self.assertEqual(mw._shell_page, "home")
        self.assertTrue(terminal.panel_mid.isVisible())
        self.assertTrue(terminal.refresh_updates_btn.isVisible())

        # Queue management stays functional: the legacy queue appears again
        # as soon as jobs are waiting in it.
        mw.ui_state.update_queue_visibility(True, True)
        self.app.processEvents()
        self.assertTrue(mw.ui_state.queue_widget.isVisible())
        mw.ui_state.update_queue_visibility(False, False)
        self.app.processEvents()
        self.assertFalse(mw.ui_state.queue_widget.isVisible())
        self.assertTrue(mw.dashboard_widget.isVisible())

    def test_active_job_legacy_host_still_switches_hero_card(self):
        """Old hosts (no unified bar) keep the hero-card switch untouched."""
        mw = self.make_window()
        terminal = mw.simplified_terminal
        mw.downloads_bar = None
        mw.task_manager = None
        terminal.show_active_job("Game Alpha")
        self.app.processEvents()
        self.assertEqual(terminal.layout.currentIndex(), 1)
        self.assertTrue(terminal.active_widget.isVisible())
        self.assertTrue(terminal.active_game_card.isVisible())
        self.assertFalse(terminal.refresh_updates_btn.isVisible())
        self.assertEqual(terminal.active_game_card.title_lbl.text(), "Game Alpha")
        terminal.show_idle()
        self.app.processEvents()
        self.assertEqual(terminal.layout.currentIndex(), 0)
        self.assertFalse(terminal.active_widget.isVisible())

    # -- opt-in screenshots (dark, compact 800x410) --------------------------------------------------------------

    def test_screenshots_when_enabled(self):
        out_dir = os.environ.get("SHELL_SCREEN_DIR")
        if not out_dir:
            self.skipTest("SHELL_SCREEN_DIR not set")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        def grab(widget, name):
            pixmap = widget.grab()
            self.assertFalse(pixmap.isNull(), name)
            self.assertTrue(pixmap.save(str(out / name)), name)

        from types import SimpleNamespace
        from unittest import mock

        import time as _time

        from core.download_status import RUNNING, DownloadStatusState
        from ui.theme import apply_palette
        from utils.image_fetcher import ImageFetcher

        class _FakeHistory:
            def __init__(self):
                now = _time.time()
                self.rows = []
                for index, (appid, name) in enumerate(
                    (("480", "Spacewar"), ("570", "Dota 2"), ("730", "Counter-Strike 2"))
                ):
                    self.rows.append(
                        {
                            "appid": appid,
                            "game_name": name,
                            "timestamp": now - 300 * (index + 1),
                            "success": True,
                            "download_size": 1000,
                            "total_size": 1000,
                            "download_duration": 10,
                            "avg_speed": 100.0,
                            "ach_status": "Skipped",
                            "steamless_status": "Skipped",
                        }
                    )

            def get_history(self):
                return list(self.rows)

        fake_history = _FakeHistory()

        # Block artwork/network exactly like test_incremental_screens: a
        # missing cache path plus a no-op fetcher start, and a fake history.
        missing_art = Path(self.tmp if hasattr(self, "tmp") else "/tmp") / "missing-art.jpg"
        patches = [
            mock.patch.object(ImageFetcher, "get_cache_path", return_value=missing_art),
            mock.patch.object(ImageFetcher, "start", lambda self: None),
            mock.patch("utils.history_cache.get_history_cache", return_value=fake_history),
            mock.patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False),
        ]
        for patch in patches:
            patch.start()
        try:
            apply_palette(self.app, DARK_ACCENT, DARK_BG)
            self.app.processEvents()
            mw = self.make_window(background=DARK_BG)
            mw.resize(800, 410)
            mw.show()
            self.app.processEvents()
            self.assertEqual((mw.width(), mw.height()), (800, 410))

            # The opt-in captures must show the starry navigation sky:
            # the top strip (y=2, above every tab/icon) is photographic
            # variation, never the flat bar surface colour.
            bar_image = mw.bottom_titlebar.grab().toImage()
            top_colours = {
                bar_image.pixelColor(x, 2).name()
                for x in range(0, mw.bottom_titlebar.width(), 7)
            }
            self.assertGreater(len(top_colours), 4, "navigation sky not visible")

            # Populated Home lists (fixture rows, still offline).
            mw.game_manager = SimpleNamespace(
                games=[
                    {
                        "appid": str(480 + i),
                        "game_name": name,
                        "update_status": "update_available",
                        "size_on_disk": 1024 * (i + 1),
                    }
                    for i, name in enumerate(("Spacewar", "Dota 2", "Counter-Strike 2"))
                ],
                is_scanning=False,
            )
            mw.refresh_system_status = lambda: None
            terminal = mw.simplified_terminal
            terminal._do_update_stats()
            terminal.update_history_display()
            self.app.processEvents()
            self.assertGreaterEqual(terminal.height(), 100)
            grab(mw, "shell_home.png")

            # Populated Home with a realistic, medium-length user-visible
            # log, captured before restoring the idle (short) history.
            idle_rows = list(fake_history.rows)
            now = _time.time()
            fake_history.rows = [
                {
                    "appid": "1245620",
                    "game_name": "ELDEN RING",
                    "timestamp": now - 90,
                    "success": True,
                    "download_size": 48_500_000_000,
                    "total_size": 49_000_000_000,
                    "download_duration": 1260,
                    "avg_speed": 38_500_000,
                    "ach_status": "Generated",
                    "steamless_status": "Applied",
                },
                {
                    "appid": "1091500",
                    "game_name": "Cyberpunk 2077",
                    "timestamp": now - 900,
                    "success": True,
                    "download_size": 12_400_000_000,
                    "total_size": 68_000_000_000,
                    "uncompressed_download_size": 11_000_000_000,
                    "download_duration": 420,
                    "avg_speed": 29_500_000,
                    "ach_status": "Skipped",
                    "steamless_status": "Applied",
                },
                {
                    "appid": "292030",
                    "game_name": "The Witcher 3: Wild Hunt",
                    "timestamp": now - 5400,
                    "success": True,
                    "download_size": 0,
                    "total_size": 50_000_000_000,
                    "download_duration": 240,
                    "avg_speed": 0,
                    "ach_status": "Skipped",
                    "steamless_status": "Skipped",
                },
                {
                    "appid": "2358720",
                    "game_name": "Black Myth: Wukong",
                    "timestamp": now - 90000,
                    "success": False,
                    "ach_status": "Skipped",
                    "steamless_status": "Skipped",
                },
            ] + idle_rows
            terminal.update_history_display()
            self.app.processEvents()

            # Realistic long pager ticker (the history insert alone never
            # populated it), elided to the row width with the full text
            # in the tooltip. Restored to the idle count after capture.
            long_status = (
                "Downloading ELDEN RING — depot 12 of 48, 45.17 GB done "
                "at 36.72 MB/s (21m 0s elapsed)"
            )
            mw.status_pager.set_status(long_status)
            self.app.processEvents()

            # Pump until the scroll layout settles: QScrollArea resizes
            # its content widget to the layout minimum (and shows the
            # scrollbar) only on a later layout activation than the
            # reconcile pass, so one processEvents() can still grab the
            # squeezed intermediate geometry.
            for _ in range(5):
                terminal.history_scroll.updateGeometry()
                terminal.history_scroll_widget.updateGeometry()
                terminal.history_scroll_widget.layout().activate()
                self.app.processEvents()
            self.assertEqual(
                getattr(mw.status_pager.label, "full_text", ""), long_status
            )
            self.assertEqual(mw.status_pager.label.toolTip(), long_status)
            history_rows = list(terminal._history_rows.values())
            self.assertEqual(len(history_rows), 7)
            rects = [row.geometry() for row in history_rows]
            for index, rect in enumerate(rects):
                for other in rects[index + 1 :]:
                    self.assertFalse(
                        rect.intersects(other),
                        f"history rows overlap: {rect} vs {other}",
                    )
            self.assertGreater(
                terminal.history_scroll.verticalScrollBar().maximum(),
                0,
                "overflowing history must scroll, not squeeze rows",
            )
            grab(mw, "shell_log.png")

            # Restore the idle headline (latest count) and idle history.
            mw.status_pager.set_status("")
            self.app.processEvents()
            self.assertEqual(
                getattr(mw.status_pager.label, "full_text", ""), "3 updates ready"
            )
            fake_history.rows = idle_rows
            terminal.update_history_display()
            self.app.processEvents()

            # Active download: the production start sequence (same calls
            # TaskManager.start makes) keeps Home browsing and puts the
            # realistic long live speed line on the flat bottom bar.
            terminal.set_stage_status("download", "in_progress")
            terminal.show_active_job("Game Alpha", appid="987654321")
            mw.ui_state.update_queue_visibility(True, False)
            self.app.processEvents()
            self.assertFalse(mw.ui_state.queue_widget.isVisible())
            self.assertEqual(terminal.layout.currentIndex(), 0)
            mw.ui_state.render_download_status(
                DownloadStatusState(
                    phase=RUNNING,
                    progress=55,
                    speed_text="Speed: 10.6 MB/s | ETA: 15s remaining | Auto",
                    status_text="Downloading: Game Alpha",
                    controls_visible=True,
                    progress_visible=True,
                    speed_visible=True,
                    pause_label="Pause",
                )
            )
            self.app.processEvents()
            self.assertTrue(mw.downloads_bar.isVisible())
            # Flat-bar progress: % label + solid accent fill at 55%,
            # square corners (radius 0) at the unchanged 56px height.
            self.assertEqual(mw.downloads_bar_percent.text(), "55%")
            self.assertEqual(mw._downloads_bar_fill_percent, 55)
            self.assertNotIn("qlineargradient", mw.downloads_bar.styleSheet().lower())
            self.assertIn("border-radius: 0px", mw.downloads_bar.styleSheet())
            self.assertEqual(mw.downloads_bar.height(), 56)
            self.assertTrue(mw.dashboard_widget.isVisible())
            self.assertTrue(terminal.refresh_updates_btn.isVisible())
            grab(mw, "shell_home_active.png")

            # Restore the bare harness manager: the fixture namespace has
            # no scan_complete/library_updated signals the Library page
            # connects to (its _connect_signals tolerates None instead).
            mw.game_manager = None

            mw.open_settings()
            self.app.processEvents()
            grab(mw, "shell_settings.png")
            self.assertEqual((mw.width(), mw.height()), (800, 410))

            mw.open_health()
            self.app.processEvents()
            grab(mw, "shell_health.png")
            self.assertEqual((mw.width(), mw.height()), (800, 410))
            self.assertTrue(mw._settings_dialog._nav_list.isHidden())

            mw.open_game_library()
            self.app.processEvents()
            grab(mw, "shell_library.png")

            mw.open_downloads_surface()
            self.app.processEvents()
            grab(mw, "shell_downloads.png")
        finally:
            for patch in reversed(patches):
                patch.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
