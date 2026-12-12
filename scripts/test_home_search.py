#!/usr/bin/env python3
"""Offline checks for the Home pager row + dashboard polish.

Reuses the bare real-layout ``MainWindow`` fixture from
``test_balanced_screens.py`` (loaded by path, not duplicated) with
``open_fetch_dialog`` stubbed, then asserts the Home contract:

* the unboxed pager headline is always visible, showing the real
  actionable count ("3 updates ready") at rest, the ready line when
  idle, and reverting to the latest idle line after transient live
  ticker / warning / broadcast messages;
* the rounded "Check again" / "Update all" pills (reparented from the
  terminal) and a Home-only "+ Add game" pill sit at the right edge
  of the spacious pager row (no Home search field/button remains, and
  no buttons/icons remain in the list headings);
* click, Space, Return and Enter (while focused) each open the fetch
  dialog exactly once, with an empty query (never the ``clicked``
  checked bool);
* the button style is theme-aware (light surface: no hard-coded white
  ink, accent focus ring; dark surface flips the overlay polarity);
* terminal headings are sentence case and both dashboard lists share
  one row rhythm with left-aligned empty-state rows.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_home_search.py
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault(
    "XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="home-search-config-")
)
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")
# The status pager would otherwise spawn its broadcast fetch thread.
os.environ.setdefault("ASSELLA_BROADCAST_URL", "/nonexistent/broadcast.json")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

LIGHT_BG = "#f5f7fa"
DARK_BG = "#111318"
ACCENT = "#2858b8"


def _shown(pager) -> str:
    """Full (unelided) headline text."""
    label = pager.label
    return getattr(label, "full_text", label.text())


def _load_fixture():
    """The balanced-screens case, borrowed purely for its make_window()."""
    spec = importlib.util.spec_from_file_location(
        "test_balanced_screens", REPO_ROOT / "scripts" / "test_balanced_screens.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.BalancedScreensTests.setUpClass()
    # Any real method name works; we only use make_window/tearDown/app.
    case = module.BalancedScreensTests(
        "test_terminal_title_ink_readable_on_dark_panel"
    )
    case.app = module.BalancedScreensTests.app
    case._windows = []
    return case


class HomeSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _load_fixture()
        cls.app = cls.fixture.app

    def tearDown(self):
        self.fixture.tearDown()

    def make_window(self, background=DARK_BG):
        return self.fixture.make_window(background=background)

    # -- the pager row ---------------------------------------------------------

    def test_pager_always_visible_and_add_game_pinned_right(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QPushButton, QWidget

        mw = self.make_window()
        # Original pager restored: visible at idle with the ready line.
        self.assertTrue(mw.status_pager.isVisible())
        self.assertFalse(mw.status_pager.isHidden())
        self.assertEqual(_shown(mw.status_pager), mw.status_pager._IDLE_MSG)
        self.assertFalse(mw.downloads_bar.isVisible())

        btn = mw.add_game_button
        self.assertIsInstance(btn, QPushButton)
        self.assertEqual(btn.objectName(), "add_game_button")
        self.assertEqual(btn.text(), "+ Add game")
        self.assertEqual(btn.accessibleName(), "Add game")
        self.assertTrue(btn.toolTip())
        self.assertLessEqual(btn.height(), 40)
        self.assertGreaterEqual(btn.height(), 32)
        self.assertNotEqual(btn.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertFalse(btn.autoDefault())
        # Same row as the pager, pinned to its right edge.
        self.assertIn(btn, mw.drop_zone_container.findChildren(QPushButton))
        self.assertIsInstance(btn.parentWidget(), QWidget)
        self.assertEqual(btn.parentWidget(), mw.status_pager.parentWidget())
        self.assertGreater(btn.x(), mw.status_pager.x() + mw.status_pager.width() // 2)
        self.assertGreaterEqual(btn.geometry().right(), mw.drop_zone_container.width() - 26)
        # No Home search button/field remains anywhere in the drop zone.
        self.assertIsNone(getattr(mw, "home_search_button", None))
        texts = [
            b.text() for b in mw.drop_zone_container.findChildren(QPushButton)
        ]
        self.assertFalse(any("Search games" in t for t in texts), texts)

    def test_pager_transient_and_warning_revert_to_visible_idle(self):
        mw = self.make_window()
        pager = mw.status_pager

        pager.set_status("Downloading: Something")
        self.app.processEvents()
        self.assertTrue(pager.isVisible())
        self.assertEqual(_shown(pager), "Downloading: Something")

        # Idle prompts restore the visible ready line (never hide).
        pager.set_status(pager._IDLE_MSG)
        self.app.processEvents()
        self.assertTrue(pager.isVisible())
        self.assertEqual(_shown(pager), pager._IDLE_MSG)

        pager.show_warning("Disk almost full", duration=1)
        self.app.processEvents()
        self.assertTrue(pager.isVisible())
        self.assertIn("DISK ALMOST FULL", _shown(pager))
        pager._on_broadcast_expired()
        self.app.processEvents()
        self.assertTrue(pager.isVisible())
        self.assertEqual(_shown(pager), pager._IDLE_MSG)

    def test_compact_800x410_leaves_room_for_lists(self):
        from PyQt6.QtWidgets import QWidget

        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()
        self.assertEqual((mw.width(), mw.height()), (800, 410))
        # Aligned lists (bottom section) get the bulk of the compact window.
        self.assertGreaterEqual(mw.simplified_terminal.height(), 120)
        self.assertGreater(
            mw.simplified_terminal.height(), mw.add_game_button.height() * 3
        )
        # Pager row stays visible at compact size with all headline
        # pills accounted for; ONE flat status strip at the bottom of
        # Home (no expand toggle, no stacked details).
        self.assertTrue(mw.status_pager.isVisible())
        self.assertTrue(mw.add_game_button.isVisible())
        self.assertTrue(mw.simplified_terminal.refresh_updates_btn.isVisible())
        self.assertFalse(mw.simplified_terminal.update_all_btn.isVisible())
        self.assertTrue(mw.dashboard_widget.isVisible())
        # 36px status strip (was 28px).
        self.assertLessEqual(mw.dashboard_widget.height(), 36)
        self.assertGreaterEqual(mw.dashboard_widget.height(), 24)
        strip = mw.findChild(QWidget, "shell_status_strip")
        self.assertIsNotNone(strip)
        self.assertTrue(strip.isVisible())
        self.assertIsNone(mw.findChild(QWidget, "shell_system_status_toggle"))
        self.assertIsNone(mw.findChild(QWidget, "shell_system_status_details"))

    def test_headline_row_spacious_unboxed_with_inline_pills(self):
        from PyQt6.QtWidgets import QPushButton

        mw = self.make_window()
        mw.resize(800, 410)
        self.app.processEvents()

        margins = mw.pager_row_layout.contentsMargins()
        self.assertGreaterEqual(margins.left(), 20)
        self.assertGreaterEqual(margins.right(), 20)
        self.assertGreaterEqual(margins.top(), 12)
        self.assertGreaterEqual(margins.bottom(), 12)
        self.assertIn("transparent", mw.pager_row.styleSheet())
        self.assertIn("transparent", mw.status_pager.styleSheet())
        self.assertNotIn("rgba(18, 18, 22", mw.status_pager.styleSheet())

        terminal = mw.simplified_terminal
        refresh = terminal.refresh_updates_btn
        update_all = terminal.update_all_btn
        self.assertEqual(refresh.text(), "Check again")
        self.assertTrue(refresh.icon().isNull())
        self.assertIn("border-radius: 18px", refresh.styleSheet())
        self.assertGreaterEqual(refresh.height(), 32)
        self.assertEqual(update_all.text(), "Update all")
        self.assertTrue(update_all.icon().isNull())
        # Smooth filled pills: same-width transparent borders (no rough
        # outline, no 2px focus shift), radius-following focus ring.
        for btn in (refresh, update_all):
            sheet = btn.styleSheet()
            self.assertIn("border: 1px solid transparent", sheet)
            self.assertIn("QPushButton:focus", sheet)
            self.assertIn("outline: none", sheet)
            self.assertNotIn("2px solid", sheet)
        for btn in (refresh, update_all):
            self.assertEqual(btn.parentWidget(), mw.pager_row)
            self.assertGreaterEqual(mw.pager_row_layout.indexOf(btn), 0)
            self.assertLess(
                mw.pager_row_layout.indexOf(btn),
                mw.pager_row_layout.indexOf(mw.add_game_button),
            )
        # No buttons/icons remain in the list heading.
        self.assertEqual(terminal.panel_mid.findChildren(QPushButton), [])

    def test_headline_count_ticker_priority_and_latest_idle_revert(self):
        mw = self.make_window()
        pager = mw.status_pager

        pager.set_update_count(3)
        self.assertEqual(_shown(pager), "3 updates ready")
        # Calmer scale: count is 18px semibold in a stable-height strip.
        self.assertIn("font-size: 18px", pager.styleSheet())
        self.assertIn("font-weight: 600", pager.styleSheet())
        self.assertEqual(pager.minimumHeight(), pager.maximumHeight())
        pager.set_update_count(1)
        self.assertEqual(_shown(pager), "1 update ready")
        pager.set_update_count(0)
        self.assertEqual(_shown(pager), pager._IDLE_MSG)

        # A transient live ticker outranks count changes, then the
        # revert shows the *latest* idle count.
        pager.set_status("Downloading: Something")
        pager.set_update_count(3)
        self.assertEqual(_shown(pager), "Downloading: Something")
        pager._revert_to_idle()
        self.assertEqual(_shown(pager), "3 updates ready")

        # Broadcast/warning lock defers the count the same way.
        pager.show_warning("Disk almost full", duration=1)
        pager.set_update_count(5)
        self.assertIn("DISK ALMOST FULL", _shown(pager))
        pager._on_broadcast_expired()
        self.assertEqual(_shown(pager), "5 updates ready")

    def test_terminal_pushes_real_count_and_update_all_state(self):
        from pathlib import Path as _Path
        from unittest import mock

        from utils.image_fetcher import ImageFetcher

        mw = self.make_window()

        class _FakeGM:
            games = [
                {"appid": "111", "game_name": "Alpha", "update_status": "update_available"},
                {"appid": "222", "game_name": "Beta", "update_status": "update_available"},
                {"appid": "333", "game_name": "Gamma", "update_status": "update_available"},
            ]
            is_scanning = False
            manifest_check_task = None
            manifest_check_runner = None

        mw.game_manager = _FakeGM()
        mw.refresh_system_status = lambda: None
        missing = _Path(tempfile.gettempdir()) / "home-search-missing-art.jpg"
        with mock.patch.object(ImageFetcher, "get_cache_path", return_value=missing), \
                mock.patch.object(ImageFetcher, "start", lambda self: None):
            mw.simplified_terminal._do_update_stats()
            self.app.processEvents()
            self.assertEqual(_shown(mw.status_pager), "3 updates ready")
            btn = mw.simplified_terminal.update_all_btn
            self.assertTrue(btn.isVisible())
            self.assertEqual(btn.text(), "Update all")
            self.assertEqual(btn.toolTip(), "Queue updates for all pending games")
            self.assertTrue(btn.isEnabled())

            # Preparing/running state disables the pill (tooltip kept).
            mw._update_all_running = True
            mw.simplified_terminal._do_update_stats()
            self.assertFalse(btn.isEnabled())
            self.assertEqual(btn.toolTip(), "Queueing updates...")

    def test_long_headline_message_elides_with_tooltip(self):
        mw = self.make_window()
        mw.resize(560, 410)
        self.app.processEvents()
        long_msg = (
            "Downloading a very long game name, depot 12 of 48, "
            "progress details that must not widen the window"
        )
        mw.status_pager.set_status(long_msg)
        self.app.processEvents()
        self.assertEqual(getattr(mw.status_pager.label, "full_text", ""), long_msg)
        self.assertNotEqual(mw.status_pager.label.text(), long_msg)
        self.assertEqual(mw.status_pager.label.toolTip(), long_msg)

    def test_add_game_is_home_only(self):
        mw = self.make_window()
        self.assertTrue(mw.add_game_button.isVisible())
        mw._finish_shell_navigation("settings")
        self.app.processEvents()
        self.assertTrue(mw.add_game_button.isHidden())
        mw._finish_shell_navigation("home")
        self.app.processEvents()
        self.assertTrue(mw.add_game_button.isVisible())

    def test_click_space_return_enter_open_fetch_once_with_empty_query(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        mw = self.make_window()
        calls = []
        mw.open_fetch_dialog = lambda initial_query="": calls.append(initial_query)

        btn = mw.add_game_button
        btn.click()
        self.app.processEvents()
        self.assertEqual(calls, [""], "click opens once, empty query")

        btn.setFocus()
        self.app.processEvents()
        self.assertTrue(btn.hasFocus(), "button takes keyboard focus")

        QTest.keyClick(btn, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertEqual(calls, ["", ""], "Space opens once more, empty query")

        QTest.keyClick(btn, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(
            calls, ["", "", ""], "Return opens once more, empty query"
        )

        QTest.keyClick(btn, Qt.Key.Key_Enter)
        self.app.processEvents()
        self.assertEqual(
            calls, ["", "", "", ""], "Enter opens once more, empty query"
        )

    def test_no_overview_button_in_drop_zone(self):
        from PyQt6.QtWidgets import QPushButton

        mw = self.make_window()
        texts = [
            b.text() for b in mw.drop_zone_container.findChildren(QPushButton)
        ]
        self.assertFalse(
            any("Overview" in t for t in texts),
            f"no Overview button in drop zone (got {texts!r})",
        )

    # -- theme awareness -------------------------------------------------------

    def test_button_style_follows_theme_polarity(self):
        mw = self.make_window(background=LIGHT_BG)
        sheet = mw.add_game_button.styleSheet()
        self.assertIn(":focus", sheet)
        self.assertIn("border-radius: 18px", sheet, "rounded pill")
        self.assertIn(ACCENT, sheet, "accent border/label")
        # Smooth filled pill: no rough/2px outline; focus is a
        # same-width readable-accent ring with the jagged rect off.
        self.assertIn("border: 1px solid transparent", sheet)
        self.assertIn("outline: none", sheet)
        self.assertNotIn("2px solid", sheet)
        self.assertNotIn("#FFFFFF", sheet, "no hard-coded white ink on light")
        self.assertNotIn("255, 255, 255", sheet, "overlay polarity is dark-on-light")

        light_sheet = sheet
        mw.background_color = DARK_BG
        mw._apply_downloads_theme()  # the window theme-refresh hook
        dark_sheet = mw.add_game_button.styleSheet()
        self.assertNotEqual(light_sheet, dark_sheet)
        self.assertIn("255, 255, 255", dark_sheet, "overlay flips on dark")

    # -- terminal headings / row alignment -------------------------------------

    def test_terminal_titles_sentence_case_and_rows_aligned(self):
        from PyQt6.QtCore import Qt

        mw = self.make_window()
        terminal = mw.simplified_terminal
        self.assertEqual(terminal.updates_title.text(), "Pending updates")
        self.assertEqual(terminal.history_title.text(), "Recent activity")

        terminal.set_updates_checking_progress(2, 5)
        self.assertEqual(
            terminal.updates_title.text(), "Pending updates (checking 2/5)"
        )
        terminal.set_updates_checking_progress(-1, 0)
        self.assertEqual(terminal.updates_title.text(), "Pending updates")

        self.assertEqual(
            terminal.updates_scroll_layout.spacing(),
            terminal.history_scroll_layout.spacing(),
            "both dashboard lists share one row rhythm",
        )
        for scroll in (terminal.updates_scroll, terminal.history_scroll):
            self.assertIn("border-radius: 12px", scroll.styleSheet())
        for placeholder in (
            terminal._updates_placeholder_widget("All games up-to-date"),
            terminal._history_placeholder_widget(),
        ):
            self.assertTrue(
                placeholder.alignment() & Qt.AlignmentFlag.AlignLeft,
                "empty-state rows align with content rows",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
