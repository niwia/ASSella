#!/usr/bin/env python3
"""Offline tests for the Balanced screen rollout (Stage 6).

Covers the screen-level overrides that fought the global theme:

* Settings shell/nav/card + Downloads/Stealth/Health/ASSella tabs derive
  ink/overlay polarity from the background (no vanishing white on light,
  byte-identical alphas on dark), buttons are 8px/up-to-30px with
  hover/pressed/focus/disabled states.
* Library tabs: light-surface pill tabs keep legible inactive ink, an
  accent focus ring, and checked ink that contrasts with its solid fill.
* Game Details: checked MaterialTile text keeps the ink that contrasts
  with its accent fill under the light-surface sweep (was flipped dark).
* Dashboard/status pager + terminal titles: headline/title ink is
  canvas ink readable on the current surface (no opaque panels).

A bare ``MainWindow.__new__`` shell (same pattern as
``test_downloads_surface.py``) hosts the real ``_setup_ui``; a real
``SettingsDialog`` is opened on top of it with hermetic QSettings.
No network, no downloads, no modal dialogs (``hide()`` is used instead
of ``close()`` so the Settings save path never runs).

    QT_QPA_PLATFORM=offscreen python3 scripts/test_balanced_screens.py

Set ``BALANCED_SCREEN_DIR=/path`` to also capture representative
offscreen screenshots (main window, Settings, Library -- and Game
Details when it constructs on the bare shell) into that directory.
"""

import os
import re
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault(
    "XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="balanced-screens-config-")
)
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")
# The status pager would otherwise spawn its broadcast fetch thread.
os.environ.setdefault("ASSELLA_BROADCAST_URL", "/nonexistent/broadcast.json")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

LIGHT_BG = "#f5f7fa"
DARK_ACCENT = "#2858b8"  # navy: white ink on it, black ink illegible on it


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

    def setValue(self, key, value):  # noqa: N802 - Qt signature
        self._v[key] = value

    def sync(self):
        pass

    def remove(self, key):
        self._v.pop(key, None)


def _hex_color(stylesheet: str, prop: str = "color") -> str | None:
    match = re.search(rf"(?<![-\w]){prop}\s*:\s*(#[0-9a-fA-F]{{6}})\b", stylesheet or "")
    return match.group(1) if match else None


def _css_block(stylesheet: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", stylesheet or "")
    return match.group(1) if match else ""


def _rgba_value(block: str, prop: str) -> tuple[int, int, int, float] | None:
    match = re.search(
        rf"(?<![-\w]){re.escape(prop)}\s*:\s*"
        r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9]*\.?[0-9]+)\s*\)",
        block or "",
    )
    if not match:
        return None
    r, g, b, a = match.groups()
    return int(r), int(g), int(b), float(a)


def _composite_over(rgba: tuple[int, int, int, float], bg_hex: str) -> str:
    r, g, b, a = rgba
    bg = [int(bg_hex[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(
        f"{round(fg * a + bgc * (1 - a)):02x}" for fg, bgc in zip((r, g, b), bg)
    )


class BalancedScreensTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        # Hermetic real QSettings for the dialogs that read get_settings().
        from utils.settings import get_settings

        settings = get_settings()
        for key, value in (
            ("background_color", LIGHT_BG),
            ("accent_color", DARK_ACCENT),
            ("titlebar_position", "top"),
            ("check_updates_on_boot", False),
            ("enable_remote_web_ui", False),
            ("canary_welcome_seen", True),
            ("update_check_interval_minutes", 0),
            ("has_prompted_experimental", True),
        ):
            settings.setValue(key, value)
        settings.sync()
        cls._windows = []

    def tearDown(self):
        for window in self._windows:
            window.hide()
            window.deleteLater()
        self._windows = []
        self.app.processEvents()

    # -- bare real-layout main window -------------------------------------

    def make_window(self, background="#111318"):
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
        mw.game_manager = None
        mw.update_check_timer = QTimer(mw)
        mw.update_check_timer.setSingleShot(True)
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
        mw.sequence_timeout = QTimer(mw)
        mw.sequence_timeout.setSingleShot(True)
        mw.sequence_timeout.timeout.connect(mw.key_sequence.clear)

        mw._setup_ui()
        mw.resize(1000, 640)
        mw.show()
        self.app.processEvents()
        self._windows.append(mw)
        return mw

    # -- settings shell -----------------------------------------------------

    def test_settings_shell_uses_surface_ink_and_balanced_buttons(self):
        mw = self.make_window()
        from ui.dialogs.settings import SettingsDialog

        dlg = SettingsDialog(mw)
        self._windows.append(dlg)
        sheet = dlg.styleSheet()
        self.assertIn("border-radius: 8px", sheet)
        self.assertIn("QPushButton:focus", sheet)
        self.assertIn("QPushButton:pressed", sheet)
        self.assertIn("QPushButton:disabled", sheet)
        # Light surface: dialog ink is dark, never the old hard-coded white.
        self.assertNotIn("color: #FFFFFF !important", sheet)
        self.assertIn(LIGHT_BG, sheet)

        nav = dlg._nav_list.styleSheet()
        self.assertIn("border-radius: 8px", nav)
        # Sidebar stays reachable at compact heights: scrollable + focusable.
        from PyQt6.QtCore import Qt as _Qt

        self.assertNotEqual(
            dlg._nav_list.verticalScrollBarPolicy(),
            _Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self.assertNotEqual(
            dlg._nav_list.focusPolicy(), _Qt.FocusPolicy.NoFocus
        )
        # Selected-row ink contrasts with the (dark navy) accent fill.
        selected_block = nav.split("item:selected")[1].split("}")[0]
        selected_ink = _hex_color(selected_block)
        from utils.color_utils import get_contrast_ratio

        self.assertIsNotNone(selected_ink)
        self.assertGreaterEqual(get_contrast_ratio(selected_ink, DARK_ACCENT), 4.5)

    def test_assela_tab_labels_read_on_light_surface(self):
        mw = self.make_window()
        from PyQt6.QtWidgets import QLabel

        from ui.dialogs.settings import SettingsDialog

        dlg = SettingsDialog(mw)
        self._windows.append(dlg)
        dlg.show()  # first page (ASSella) is built on open
        self.app.processEvents()
        by_text = {
            lbl.text(): lbl.styleSheet()
            for lbl in dlg.findChildren(QLabel)
            if lbl.text()
        }
        for label in ("Update Channel:", "Update Server:", "Download Animation:"):
            self.assertIn(label, by_text, label)
            self.assertNotIn("#FFFFFF", by_text[label], label)

    # -- library tabs ---------------------------------------------------------

    def test_library_tab_inactive_and_checked_ink_contrast(self):
        from utils.color_utils import get_contrast_ratio

        from ui.dialogs.library.tab_bar import LibraryTabBar

        from PyQt6.QtWidgets import QDialog

        class FakeParent(QDialog):
            background_color = LIGHT_BG

        parent = FakeParent()
        self._windows.append(parent)
        bar = LibraryTabBar(accent_color=DARK_ACCENT, parent=parent)
        self._windows.append(bar)
        sheet = bar.btn_atom.styleSheet()

        # Light-surface pill: inactive ink stays legible where it actually
        # renders — composited over the pill's own translucent fill on the
        # light canvas. Checked by resulting contrast, not an exact alpha.
        base = _css_block(sheet, "QPushButton")
        self.assertTrue(base, "base QPushButton block")
        radius = re.search(r"border-radius\s*:\s*(\d+)px", base)
        self.assertIsNotNone(radius)
        self.assertGreaterEqual(
            int(radius.group(1)) * 2, bar.btn_atom.minimumHeight()
        )
        base_fill_rgba = _rgba_value(base, "background-color")
        base_ink_rgba = _rgba_value(base, "color")
        self.assertIsNotNone(base_fill_rgba)
        self.assertIsNotNone(base_ink_rgba)
        base_fill = _composite_over(base_fill_rgba, LIGHT_BG)
        base_ink = _composite_over(base_ink_rgba, base_fill)
        self.assertGreaterEqual(get_contrast_ratio(base_ink, base_fill), 4.5)

        # Hover/pressed swap to the solid surface ink on a stronger tint.
        for state in (":hover", ":pressed"):
            block = _css_block(sheet, f"QPushButton{state}")
            self.assertTrue(block, state)
            fill_rgba = _rgba_value(block, "background-color")
            ink = _hex_color(block)
            self.assertIsNotNone(fill_rgba, state)
            self.assertIsNotNone(ink, state)
            fill = _composite_over(fill_rgba, LIGHT_BG)
            self.assertGreaterEqual(get_contrast_ratio(ink, fill), 4.5, state)

        # Focus is the accent ring; its ink keeps the inactive-fill contrast.
        focus = _css_block(sheet, "QPushButton:focus")
        self.assertTrue(focus)
        border = re.search(
            r"border\s*:\s*(\d+)px\s+solid\s+(#[0-9a-fA-F]{6})", focus
        )
        self.assertIsNotNone(border)
        self.assertGreaterEqual(int(border.group(1)), 2)
        self.assertEqual(border.group(2).upper(), DARK_ACCENT.upper())
        focus_ink = _hex_color(focus)
        self.assertIsNotNone(focus_ink)
        self.assertGreaterEqual(get_contrast_ratio(focus_ink, base_fill), 4.5)

        # Checked: solid inverted pill — ink contrasts with its own fill,
        # and the fill itself contrasts with the light canvas behind it.
        checked = _css_block(sheet, "QPushButton:checked")
        self.assertTrue(checked)
        checked_fill = _hex_color(checked, "background-color")
        checked_ink = _hex_color(checked)
        self.assertIsNotNone(checked_fill)
        self.assertIsNotNone(checked_ink)
        self.assertGreaterEqual(
            get_contrast_ratio(checked_ink, checked_fill), 4.5
        )
        self.assertGreaterEqual(
            get_contrast_ratio(checked_fill, LIGHT_BG), 4.5
        )

    # -- game details checked tile --------------------------------------------

    def test_checked_tile_keeps_fill_contrasting_ink_on_light_surface(self):
        from PyQt6.QtWidgets import QDialog

        from ui.dialogs.game_details.widgets import MaterialTile
        from ui.dialogs.game_details.window_style import adapt_child_stylesheets
        from utils.color_utils import get_contrast_ratio

        class FakeDlg(QDialog):
            background_color = LIGHT_BG
            accent_color = DARK_ACCENT

        dlg = FakeDlg()
        self._windows.append(dlg)
        tile = MaterialTile("Update-All", "Include", dlg, is_toggle=True)
        tile.update_state(True, DARK_ACCENT, active_sub="Include", inactive_sub="Exclude")
        adapt_child_stylesheets(dlg)
        ink = _hex_color(tile.title_lbl.styleSheet())
        self.assertIsNotNone(ink)
        self.assertGreaterEqual(get_contrast_ratio(ink, DARK_ACCENT), 4.5)

        # Inactive tile text really sits on the window surface: it flips dark.
        tile.update_state(False, DARK_ACCENT, active_sub="Include", inactive_sub="Exclude")
        adapt_child_stylesheets(dlg)
        self.assertNotIn("#FFFFFF", tile.title_lbl.styleSheet())

    def test_window_style_dark_theme_unchanged_literals(self):
        from ui.dialogs.game_details.window_style import build_stylesheet

        css = build_stylesheet("#111318", "#a1c9fd")
        self.assertIn("background-color: rgba(255, 255, 255, 0.08)", css)
        self.assertIn("border-radius: 8px", css)
        self.assertIn("QPushButton:focus", css)
        self.assertIn("QPushButton:pressed", css)

    # -- dashboard / status pager ----------------------------------------------

    def test_status_pager_accent_readable_on_dark_panel(self):
        from PyQt6.QtWidgets import QWidget

        from ui.status_pager import StatusPagerWidget
        from utils.color_utils import get_contrast_ratio

        host = QWidget()
        self._windows.append(host)
        pager = StatusPagerWidget(host)
        self._windows.append(pager)
        # Unboxed headline on the (light, in this suite) canvas: primary
        # ink readable on the canvas itself, no opaque LCD panel.
        sheet = pager.styleSheet()
        self.assertIn("transparent", sheet)
        self.assertNotIn("rgba(18, 18, 22", sheet)
        ink = _hex_color(sheet)
        self.assertIsNotNone(ink)
        self.assertGreaterEqual(get_contrast_ratio(ink, LIGHT_BG), 4.5)
        # Pager is always visible: idle shows the ready line, warnings
        # replace it and expiry returns to the visible idle line.
        shown = lambda: getattr(pager.label, "full_text", pager.label.text())  # noqa: E731
        self.assertFalse(pager.isHidden())
        self.assertEqual(shown(), pager._IDLE_MSG)
        pager.show_warning("Disk almost full", duration=1)
        self.assertFalse(pager.isHidden())
        self.assertIn("DISK ALMOST FULL", shown())
        pager._on_broadcast_expired()
        self.app.processEvents()
        self.assertFalse(pager.isHidden())
        self.assertEqual(shown(), pager._IDLE_MSG)

    def test_main_window_download_bar_and_media_ink_on_light(self):
        from PyQt6.QtGui import QColor

        from utils.color_utils import get_contrast_ratio

        mw = self.make_window(background=LIGHT_BG)
        mw._update_downloads_footer_style()
        # Flat bar: square corners, unchanged 56px height.
        self.assertIn("border-radius: 0px", mw.downloads_bar.styleSheet())
        self.assertEqual(mw.downloads_bar.height(), 56)
        self.assertNotIn("#FFFFFF", mw.downloads_bar.styleSheet())
        self.assertIn(":focus", mw.downloads_bar.styleSheet())
        self.assertNotIn("#FFFFFF", mw.downloads_bar_name.styleSheet())
        # Pill redesign: the old detail/progress widgets are gone; the
        # remaining text labels (name + %) carry the pill ink, and the
        # accent-derived fill/track tokens must contrast with it.
        self.assertIsNone(mw.downloads_bar_detail)
        self.assertIsNone(mw.downloads_bar_progress)
        self.assertNotIn("#FFFFFF", mw.downloads_bar_percent.styleSheet())
        ink = _hex_color(mw.downloads_bar_name.styleSheet())
        self.assertIsNotNone(ink)
        self.assertEqual(_hex_color(mw.downloads_bar_percent.styleSheet()), ink)
        self.assertGreaterEqual(
            get_contrast_ratio(ink, mw._downloads_bar_track_hex), 2.99
        )
        self.assertGreaterEqual(
            get_contrast_ratio(ink, mw._downloads_bar_fill_hex), 2.99
        )
        # Idle pill paints the track; the fill keeps the accent hue and
        # the focus/checked border stays on the exact accent colour.
        self.assertIn(
            mw._downloads_bar_track_hex.lower(),
            mw.downloads_bar.styleSheet().lower(),
        )
        fill_hue = QColor(mw._downloads_bar_fill_hex).hue()
        accent_hue = QColor(DARK_ACCENT).hue()
        hue_gap = abs(fill_hue - accent_hue)
        self.assertLessEqual(min(hue_gap, 360 - hue_gap), 15)
        self.assertIn(DARK_ACCENT, mw.downloads_bar.styleSheet())
        self.assertFalse(mw.downloads_bar.isVisible())  # idle: no bar noise

        mw.update_media_buttons_style()
        self.assertNotIn("color: #FFFFFF", mw.media_pause_button.styleSheet())
        self.assertIn(":focus", mw.media_pause_button.styleSheet())
        self.assertIn(":disabled", mw.media_pause_button.styleSheet())
        # Icon-only controls: glyph + word in tooltip/accessible, hit-sized.
        for control, word in (
            (mw.media_pause_button, "Pause"),
            (mw.media_cancel_button, "Stop"),
        ):
            self.assertEqual(control.text(), "")
            self.assertFalse(control.icon().isNull())
            self.assertEqual(control.toolTip(), word)
            self.assertEqual(control.accessibleName(), word)
            self.assertGreaterEqual(control.width(), 24)
            self.assertGreaterEqual(control.height(), 24)

    def test_history_kind_mapping(self):
        import inspect

        from managers.task_manager import TaskManager

        kind = TaskManager._history_entry_kind
        # Failure overrides every other flag.
        self.assertEqual(
            kind(success=False, is_handoff=True, game_data={"_operation": "verify"}),
            "failed",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, game_data={"_operation": "verify"}),
            "verified",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, metadata={"job_type": "verify"}),
            "verified",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, game_data={"_is_verify": True}),
            "verified",
        )
        # No transfer flag exists at job end: handoff covers it.
        self.assertEqual(
            kind(success=True, is_handoff=True, game_data={}), "handed_off"
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, game_data={"_is_rollback": True}),
            "updated",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, metadata={"pin_build": True}),
            "updated",
        )
        self.assertEqual(
            kind(
                success=True,
                is_handoff=False,
                game_data={},
                pre_existing_install=True,
            ),
            "updated",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, game_data={"pin_build": False}),
            "installed",
        )
        self.assertEqual(
            kind(success=True, is_handoff=False, game_data={}), "installed"
        )
        # job_finished stamps the derived kind onto the history entry.
        source = inspect.getsource(TaskManager.job_finished)
        self.assertIn('"kind"', source)
        self.assertIn("_history_entry_kind", source)

    def _activity_widget(self, entry):
        from ui.widgets.recent_activity_item import RecentActivityItemWidget

        widget = RecentActivityItemWidget(entry, None, "#8AB4F8", "#111318")
        self._windows.append(widget)
        widget.resize(520, 52)
        widget.show()
        self.app.processEvents()
        return widget

    def test_recent_activity_stat_color_by_kind(self):
        from PyQt6.QtGui import QColor

        from ui.theme import _readable_on
        from utils.color_utils import get_semantic_colors

        sem = get_semantic_colors("#8AB4F8")
        bg = QColor("#111318")

        def expected(sem_key):
            return _readable_on(QColor(sem[sem_key]), bg, 4.5).name()

        base = {
            "appid": "100",
            "game_name": "Test Game",
            "success": True,
            "download_size": 1000,
            "total_size": 1000,
            "download_duration": 10,
            "avg_speed": 100.0,
            "ach_status": "Skipped",
            "steamless_status": "Skipped",
            "timestamp": 1_700_000_000,
        }
        for kind_value, sem_key in (
            ("installed", "success"),
            ("updated", "success"),
            ("verified", "info"),
            ("handed_off", "warning"),
            ("transferred", "warning"),
            ("failed", "error"),
        ):
            entry = dict(base, kind=kind_value, success=(kind_value != "failed"))
            widget = self._activity_widget(entry)
            exp = expected(sem_key)
            self.assertEqual(widget._stat_color_hex, exp, kind_value)
            self.assertIn(f"color: {exp}", widget.sub_lbl.text(), kind_value)
            # Detail span stays muted, distinct from the stat colour.
            self.assertIn(
                f"color: {widget._detail_color_hex}", widget.sub_lbl.text(), kind_value
            )
            self.assertNotEqual(widget._stat_color_hex, widget._detail_color_hex, kind_value)
            # Plain text and accessible name are unchanged by colouring.
            self.assertIn(widget.sub_lbl.full_text, widget.accessibleName(), kind_value)
            if kind_value == "failed":
                self.assertEqual(widget.sub_lbl.full_text, "Installation failed")
            else:
                self.assertTrue(
                    widget.sub_lbl.full_text.startswith("Updated · "), kind_value
                )

        # Legacy entry without kind: heuristic word, all-muted legacy colour.
        legacy = self._activity_widget(dict(base))
        self.assertEqual(legacy._stat_color_hex, legacy._detail_color_hex)
        self.assertTrue(legacy.sub_lbl.full_text.startswith("Updated · "))

    def test_terminal_title_ink_readable_on_dark_panel(self):
        # List headings are plain canvas ink now; pin that the ink the
        # terminal actually applies reads on the canvas (dark here).
        from utils.color_utils import get_contrast_ratio

        mw = self.make_window()
        sheet = mw.simplified_terminal.updates_title.styleSheet()
        ink = _hex_color(sheet)
        self.assertIsNotNone(ink)
        self.assertGreaterEqual(get_contrast_ratio(ink, "#111318"), 4.5)
        self.assertEqual(
            _hex_color(mw.simplified_terminal.history_title.styleSheet()), ink
        )

    def test_terminal_updates_list_uses_canvas_background(self):
        # The updates list sits on the canvas itself (right-edge row art
        # reads as one surface), not a translucent raised tint.
        mw = self.make_window()
        sheet = mw.simplified_terminal.updates_scroll.styleSheet()
        self.assertIn("background-color: #111318", sheet)
        self.assertIn("border: 1px solid rgba(", sheet)
        self.assertIn("border-radius: 12px", sheet)
        self.assertNotIn("0.045", sheet)

    # -- opt-in screenshots ------------------------------------------------------

    def test_screenshots_when_enabled(self):
        out_dir = os.environ.get("BALANCED_SCREEN_DIR")
        if not out_dir:
            self.skipTest("BALANCED_SCREEN_DIR not set")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        def grab(widget, name):
            pixmap = widget.grab()
            self.assertFalse(pixmap.isNull(), name)
            self.assertTrue(pixmap.save(str(out / name)), name)

        mw = self.make_window(background=LIGHT_BG)
        grab(mw, "balanced_main.png")

        from ui.dialogs.settings import SettingsDialog

        dlg = SettingsDialog(mw)
        self._windows.append(dlg)
        dlg.resize(900, 620)
        dlg.show()
        self.app.processEvents()
        grab(dlg, "balanced_settings.png")

        try:
            from ui.dialogs.gamelibrary import GameLibraryDialog

            GameLibraryDialog._trigger_steam_scan = lambda self: None
            library = GameLibraryDialog(mw)
            self._windows.append(library)
            library.show()
            self.app.processEvents()
            grab(library, "balanced_library.png")
        except Exception as err:  # screenshot-only; core asserts already ran
            self._diag(f"library screenshot skipped: {err!r}")

        try:
            from ui.dialogs.gamelibrary_v2 import GameDetailsDialogV2

            details = GameDetailsDialogV2(
                mw,
                {
                    "appid": "480",
                    "game_name": "Spacewar (Fixture)",
                    "buildid": "123456",
                    "size_on_disk": 1024 * 1024,
                },
            )
            self._windows.append(details)
            details.show()
            self.app.processEvents()
            grab(details, "balanced_details.png")
        except Exception as err:  # feasible only on a full MainWindow
            self._diag(f"details screenshot skipped: {err!r}")

    def _diag(self, message):
        print(f"[balanced-screens] {message}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
