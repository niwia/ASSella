#!/usr/bin/env python3
"""Functional offline regression for Library search + source filters.

Drives a real ``GameLibraryDialog`` offscreen against a fake game manager
(ASSella / AT0-M / Steam / ASSella-DLC-only fixtures, no disk scan, no
network) and asserts the search lifecycle contract:

* idle opens ASSella-only with no Steam scan;
* the first non-empty query searches every source exactly once (deduped,
  Steam catalogue rows tagged ``is_steam_tab``), later keystrokes filter
  in place without rebuilding or rescanning;
* source buttons toggle narrowing/unfiltering while searching;
* clearing the query restores the tab the search started from;
* deferred pending games merge in (and stale generations are dropped);
* selection and bulk actions can never reach hidden, pending or
  Steam-catalogue rows; a Steam row click opens the chooser, not details.

Screenshots are opt-in: set ``LIBRARY_SCREEN_DIR`` to a directory.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_library_search.py
"""

import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault(
    "XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="library-search-config-")
)
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
# ShellNavigationTests (the real MainWindow fixture) lives in this directory.
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

OWNED = {"111", "222", "333", "444", "555"}


def _make_fake_gm_class():
    """GameManager stand-in with the real Qt signals the dialog connects to."""
    from PyQt6.QtCore import QObject, pyqtSignal

    class _FakeGM(QObject):
        scan_complete = pyqtSignal(int)
        library_updated = pyqtSignal()
        game_update_status_changed = pyqtSignal(str, str)
        all_updates_checked = pyqtSignal()

        def __init__(self, games):
            super().__init__()
            self._games = games

        def get_all_games(self):
            return [dict(g) for g in self._games]

        def get_game(self, appid):
            for g in self._games:
                if str(g.get("appid")) == str(appid):
                    return dict(g)
            return None

    return _FakeGM


class LibrarySearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls._patchers = []

        def _start(patcher):
            patcher.start()
            cls._patchers.append(patcher)
            return patcher

        cls._start = _start

        from ui.dialogs.gamelibrary import GameLibraryDialog

        cls.Dialog = GameLibraryDialog
        cls.FakeGM = _make_fake_gm_class()

        # Offline seams: no ACF/owned/config disk reads, no image or rating
        # network work, deferred enrichment captured instead of auto-applied.
        _start(patch("core.steam_helpers.get_owned_steam_appids", return_value=set(OWNED)))
        _start(patch("utils.yaml.apps.get_additional_apps", return_value=set()))
        _start(patch("utils.plugin_games.get_all_plugin_games", return_value={}))
        cls._enrichment_calls = []
        cls._steam_scan_calls = []

        def _capture_enrichment(self, gen, snapshot):
            cls._enrichment_calls.append((gen, snapshot))

        def _count_steam_scan(self):
            cls._steam_scan_calls.append(1)
            self._steam_scan_in_progress = True

        _start(patch.object(GameLibraryDialog, "_submit_deferred_enrichment", _capture_enrichment))
        _start(patch.object(GameLibraryDialog, "_trigger_steam_scan", _count_steam_scan))
        _start(patch.object(GameLibraryDialog, "_start_pending_image_fetches", lambda self: None))
        _start(patch.object(GameLibraryDialog, "_populate_ratings_badges", lambda self: None))

    @classmethod
    def tearDownClass(cls):
        for patcher in reversed(getattr(cls, "_patchers", [])):
            patcher.stop()

    def setUp(self):
        type(self)._enrichment_calls.clear()
        type(self)._steam_scan_calls.clear()
        self._tmp = tempfile.TemporaryDirectory(prefix="library-search-")
        self.addCleanup(self._tmp.cleanup)
        self._dialogs = []
        self._parents = []
        self.addCleanup(self._close_dialogs)

        from utils.settings import get_settings

        self.settings = get_settings()
        self.settings.setValue("library_sort_option", "name_asc")

        root = Path(self._tmp.name)
        self.dirs = {}
        for aid in ("111", "222", "333", "444", "555", "666", "777"):
            d = root / f"game_{aid}"
            d.mkdir(parents=True, exist_ok=True)
            self.dirs[aid] = str(d)

    def _close_dialogs(self):
        for dlg in self._dialogs:
            try:
                dlg.close()
            except Exception:
                pass
            try:
                dlg.deleteLater()
            except Exception:
                pass
        self._dialogs.clear()
        for parent in self._parents:
            try:
                parent.deleteLater()
            except Exception:
                pass
        self._parents.clear()
        self.app.processEvents()

    # -- fixtures -------------------------------------------------------------

    def manager_games(self):
        return [
            {"appid": "111", "game_name": "Alpha Accela", "is_accela_install": True,
             "is_atom": False, "is_vapor": False, "is_plugin_game": False,
             "is_dlc_only": False, "size_on_disk": 1000,
             "install_path": self.dirs["111"]},
            {"appid": "555", "game_name": "Beta Accela", "is_accela_install": True,
             "is_atom": False, "is_vapor": False, "is_plugin_game": False,
             "is_dlc_only": False, "size_on_disk": 5000,
             "install_path": self.dirs["555"]},
            {"appid": "222", "game_name": "Alpha Atom", "is_accela_install": True,
             "is_atom": True, "is_vapor": True, "is_plugin_game": False,
             "is_dlc_only": False, "size_on_disk": 2000,
             "install_path": self.dirs["222"]},
            {"appid": "444", "game_name": "Alpha Dlc Steam", "is_accela_install": True,
             "is_atom": False, "is_vapor": False, "is_plugin_game": False,
             "is_dlc_only": True, "size_on_disk": 4000,
             "install_path": self.dirs["444"]},
        ]

    def steam_cache(self):
        return [
            {"appid": "333", "game_name": "Alpha Steam", "size_on_disk": 3000,
             "install_path": self.dirs["333"]},
            {"appid": "222", "game_name": "Alpha Atom DuplicateSteam",
             "size_on_disk": 2500, "install_path": self.dirs["222"]},
        ]

    def make_dialog(self, steam_cache=None, background="#111318", accent="#a1c9fd"):
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QWidget

        if steam_cache is None:
            steam_cache = self.steam_cache()
        self.settings.setValue("background_color", background)
        self.settings.setValue("accent_color", accent)
        self.settings.setValue("library_sort_option", "name_asc")

        parent = QWidget()
        parent.game_manager = self.FakeGM(self.manager_games())
        parent.settings = self.settings
        self._parents.append(parent)

        cache_patch = patch(
            "ui.dialogs.gamelibrary.load_steam_cache",
            return_value=copy.deepcopy(steam_cache),
        )
        cache_patch.start()
        try:
            dlg = self.Dialog(parent)
        finally:
            cache_patch.stop()
        self._dialogs.append(dlg)
        QTest.qWait(60)
        return dlg

    # -- helpers ---------------------------------------------------------------

    def pump(self, ms=110):
        from PyQt6.QtTest import QTest

        QTest.qWait(ms)

    def pump_until(self, predicate, timeout_ms=4000):
        """Heavy wait/claim helper: pump the Qt loop until predicate() holds.

        Grid relayout after a resize lands on a coalesced singleShot(0), so
        fixed sleeps can observe the pre-resize geometry; poll instead.
        """
        import time

        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            if predicate():
                return True
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def type_query(self, dlg, text):
        dlg.search_input.setText(text)
        self.pump(110)

    def visible_appids(self, dlg):
        from PyQt6.QtCore import Qt

        out = []
        for i in range(dlg.games_list.count()):
            item = dlg.games_list.item(i)
            if not item or item.isHidden():
                continue
            data = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(data, dict):
                out.append(str(data.get("appid", "")).strip())
        return out

    def all_appids(self, dlg):
        from PyQt6.QtCore import Qt

        out = []
        for i in range(dlg.games_list.count()):
            item = dlg.games_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole) if item else None
            if isinstance(data, dict):
                out.append(str(data.get("appid", "")).strip())
        return out

    def find_item(self, dlg, appid):
        from PyQt6.QtCore import Qt

        for i in range(dlg.games_list.count()):
            item = dlg.games_list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole) if item else None
            if isinstance(data, dict) and str(data.get("appid", "")).strip() == appid:
                return item
        return None

    # -- pixel helpers (embedded screenshot regression) --------------------------

    @staticmethod
    def sample_rgb(pixmap, x, y):
        color = pixmap.toImage().pixelColor(int(x), int(y))
        return color.red(), color.green(), color.blue()

    def assert_same_surface(self, pixmap, point_a, point_b, msg):
        """Two points on the same visual surface must paint the same colour."""
        a = self.sample_rgb(pixmap, *point_a)
        b = self.sample_rgb(pixmap, *point_b)
        self.assertLessEqual(
            max(abs(ca - cb) for ca, cb in zip(a, b)),
            4,
            f"{msg}: {a} vs {b}",
        )

    def capture_embedded_library(self, out):
        """Grab the populated Library page embedded in the real shell.

        Reproduces the artifact report's exact setup: the real MainWindow
        fixture, the real app palette, and the shell's own background style
        call before the embedded page opens. Then asserts card text sits on
        the row surface and the search magnifier has no opaque square.
        """
        from PyQt6.QtCore import QPoint
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QLabel

        from test_shell_navigation import DARK_ACCENT, DARK_BG, ShellNavigationTests
        from ui.theme import apply_palette

        # The real app palette, restored afterwards so this opt-in capture
        # cannot leak theme state into the rest of the module's tests.
        old_style = self.app.style().objectName()
        old_palette = self.app.palette()
        old_sheet = self.app.styleSheet()
        apply_palette(self.app, DARK_ACCENT, DARK_BG)
        ShellNavigationTests.setUpClass()
        shell = ShellNavigationTests(methodName="test_screenshots_when_enabled")
        shell.setUp()
        library = None
        try:
            mw = shell.make_window(background=DARK_BG)
            mw.resize(800, 410)
            mw.show()
            self.app.processEvents()
            mw.game_manager = self.FakeGM(self.manager_games())

            # The exact real style call behind the reported dark strips: the
            # shell paints its base colour on central_widget, which the
            # embedded page's children inherit through Qt's style cascade.
            mw.ui_state._apply_background_color()
            self.app.processEvents()

            with patch(
                "ui.dialogs.gamelibrary.load_steam_cache",
                return_value=copy.deepcopy(self.steam_cache()),
            ):
                mw.open_game_library()
            QTest.qWait(250)
            library = mw._library_dialog
            self.assertIsNotNone(library)
            self.assertTrue(getattr(library, "_embedded", False))
            self.assertEqual(mw._shell_page, "library")

            self.type_query(library, "alpha")
            self.assertGreaterEqual(library.games_list.count(), 2)

            normal = mw.grab()
            self.assertFalse(normal.isNull())
            self.assertTrue(normal.save(str(out / "library_embedded_800x410.png")))
            page_normal = library.grab()

            # Hover the first card: labels must sit on the hovered card.
            item = library.games_list.item(0)
            widget = library.games_list.itemWidget(item)
            self.assertIsNotNone(widget)
            row_rect = library.games_list.visualItemRect(item)
            hover_pos = row_rect.center()
            hover_pos.setY(min(hover_pos.y(), library.games_list.viewport().height() - 5))
            QTest.mouseMove(library.games_list.viewport(), hover_pos)
            QTest.qWait(120)

            hovered = mw.grab()
            self.assertFalse(hovered.isNull())
            self.assertTrue(
                hovered.save(str(out / "library_embedded_hover_800x410.png"))
            )
            page = library.grab()
            self.assertTrue(
                page.save(str(out / "library_embedded_page_hover_800x410.png"))
            )

            # Card surface: a point inside each label (clear of glyphs) and
            # a point just below it on the card body must paint identically,
            # in both normal and hovered states (no opaque label strip).
            hover_probe = None
            for label in (widget.name_label, widget.manifest_label):
                pos = label.mapTo(library, QPoint(0, 0))
                inside = (pos.x() + 2, pos.y() + 2)
                below = (pos.x() + 2, pos.y() + label.height() + 4)
                self.assert_same_surface(
                    page, inside, below, f"card surface around {label.text()!r}"
                )
                hover_probe = below
            self.assertIsNotNone(hover_probe)
            self.assertNotEqual(
                self.sample_rgb(page_normal, *hover_probe),
                self.sample_rgb(page, *hover_probe),
                "card hover must actually apply for the surface check",
            )

            icon = library.search_island.findChild(QLabel, "LibrarySearchIcon")
            self.assertIsNotNone(icon)
            self.assertEqual(icon.text(), "")
            self.assertFalse(icon.pixmap().isNull())
            icon_pos = icon.mapTo(library, QPoint(0, 0))
            island_pos = library.search_island.mapTo(library, QPoint(0, 0))
            self.assert_same_surface(
                page,
                (icon_pos.x() + 1, icon_pos.y() + 1),
                (
                    island_pos.x() + 3,
                    island_pos.y() + library.search_island.height() // 2,
                ),
                "search icon opaque square",
            )
        finally:
            if library is not None:
                try:
                    library._pause_for_embedded_hide()
                except Exception:
                    pass
            shell.tearDown()
            self.app.setStyle(old_style)
            self.app.setPalette(old_palette)
            self.app.setStyleSheet(old_sheet)
            self.app.processEvents()

    # -- tests -------------------------------------------------------------------

    def test_idle_is_accela_only_and_starts_no_steam_scan(self):
        dlg = self.make_dialog()
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "555"})
        self.assertEqual(dlg.tab_bar.current_tab(), "accela")
        self.assertFalse(dlg._is_searching)
        self.assertEqual(type(self)._steam_scan_calls, [])

    def test_first_query_searches_all_sources_deduped(self):
        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")
        visible = self.visible_appids(dlg)
        self.assertEqual(set(visible), {"111", "222", "333", "444"})
        self.assertEqual(visible.count("222"), 1, "duplicate AppID appears once")
        self.assertEqual(visible.count("111"), 1)
        steam_row = self.find_item(dlg, "333")
        from PyQt6.QtCore import Qt

        self.assertTrue(steam_row.data(Qt.ItemDataRole.UserRole).get("is_steam_tab"))
        atom_row = self.find_item(dlg, "222")
        self.assertFalse(atom_row.data(Qt.ItemDataRole.UserRole).get("is_steam_tab"))
        self.assertTrue(dlg.tab_bar.is_search_mode())
        self.assertIsNone(dlg.tab_bar.current_source_filter())

    def test_source_buttons_toggle_narrowing_and_unfilter(self):
        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")

        dlg.tab_bar.btn_steam.click()
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"333", "444"})
        self.assertEqual(dlg.tab_bar.current_source_filter(), "steam")

        dlg.tab_bar.btn_steam.click()
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "222", "333", "444"})
        self.assertIsNone(dlg.tab_bar.current_source_filter())

        dlg.tab_bar.btn_accela.click()
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"111"})

        dlg.tab_bar.btn_atom.click()
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"222"})

    def test_clear_query_restores_prior_normal_source(self):
        dlg = self.make_dialog()
        dlg.tab_bar.btn_atom.click()
        self.pump(60)
        self.assertEqual(set(self.visible_appids(dlg)), {"222"})

        self.type_query(dlg, "alpha")
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "222", "333", "444"})

        self.type_query(dlg, "")
        self.assertEqual(set(self.visible_appids(dlg)), {"222"})
        self.assertEqual(dlg.tab_bar.current_tab(), "at0m")
        self.assertTrue(dlg.tab_bar.btn_atom.isChecked())
        self.assertFalse(dlg.tab_bar.is_search_mode())
        self.assertFalse(dlg._is_searching)
        self.assertIsNone(dlg._search_source_filter)

    def test_keystrokes_filter_in_place_without_rebuild_or_rescan(self):
        dlg = self.make_dialog(steam_cache=[])
        dlg._steam_scanned_this_session = False

        refreshes = []
        original_refresh = dlg._refresh_game_list

        def counting_refresh():
            refreshes.append(1)
            return original_refresh()

        dlg._refresh_game_list = counting_refresh

        self.type_query(dlg, "a")
        self.assertEqual(len(type(self)._steam_scan_calls), 1)
        self.assertTrue(dlg._search_steam_scan_requested)
        baseline = len(refreshes)

        self.type_query(dlg, "alpha atom")
        self.assertEqual(len(refreshes), baseline, "later keystrokes must not rebuild")
        self.assertEqual(len(type(self)._steam_scan_calls), 1, "no repeated Steam scans")
        self.assertEqual(set(self.visible_appids(dlg)), {"222"})

    def test_steam_scan_completion_delivers_into_live_search(self):
        dlg = self.make_dialog(steam_cache=[])
        dlg._steam_scanned_this_session = False
        self.type_query(dlg, "alpha")
        # 444 (ASSella DLC-only) is already a Steam-source row via the manager.
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "222", "444"})
        self.assertEqual(len(type(self)._steam_scan_calls), 1)

        dlg._on_steam_scan_complete([self.steam_cache()[0]])
        self.pump(40)
        self.assertEqual(
            set(self.visible_appids(dlg)), {"111", "222", "333", "444"}
        )

    def test_steam_scan_landing_after_clear_only_retains_data(self):
        dlg = self.make_dialog(steam_cache=[])
        dlg._steam_scanned_this_session = False
        self.type_query(dlg, "alpha")
        self.type_query(dlg, "")

        dlg._on_steam_scan_complete([self.steam_cache()[0]])
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "555"})
        self.assertEqual([g["appid"] for g in dlg._steam_tab_games], ["333"])

        self.type_query(dlg, "alpha")
        self.assertIn("333", self.visible_appids(dlg))
        self.assertEqual(len(type(self)._steam_scan_calls), 1)

    def test_pending_games_merge_into_search_and_stale_gen_is_dropped(self):
        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")
        gen = dlg._load_generation
        dlg._deferred_enrichment_gen = None
        dlg._apply_deferred_enrichment(gen, {
            "ws_keys": None,
            "manifest_mtimes": {},
            "pending_atom": [
                {"appid": "666", "game_name": "Alpha Pending Atom",
                 "atom_pending": True, "size_on_disk": 0},
            ],
            "pending_assella": [
                {"appid": "777", "game_name": "Alpha Pending Assella",
                 "assella_pending": True, "size_on_disk": 0},
            ],
        })
        self.pump(40)
        self.assertEqual(
            set(self.visible_appids(dlg)),
            {"111", "222", "333", "444", "666", "777"},
        )

        dlg.tab_bar.btn_atom.click()
        self.pump(40)
        self.assertEqual(set(self.visible_appids(dlg)), {"222", "666"})

        # A stale generation must not resurrect pending rows.
        stale_gen = dlg._load_generation
        dlg._refresh_game_list()
        self.pump(40)
        dlg._deferred_enrichment_gen = None
        dlg._apply_deferred_enrichment(stale_gen, {
            "ws_keys": None,
            "manifest_mtimes": {},
            "pending_atom": [
                {"appid": "666", "game_name": "Alpha Pending Atom",
                 "atom_pending": True, "size_on_disk": 0},
            ],
            "pending_assella": [],
        })
        self.assertNotIn("666", self.all_appids(dlg))

    def test_selection_and_bulk_actions_are_source_safe(self):
        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")
        dlg._toggle_select_mode(True)
        self.pump(40)

        dlg._on_select_all_action_clicked()
        self.assertEqual(dlg._selected_appids, {"111", "222"})

        # Clicking a Steam row in select mode never selects it.
        dlg._on_item_selected(self.find_item(dlg, "333"))
        self.assertNotIn("333", dlg._selected_appids)

        # A manually poisoned selection cannot drive bulk actions.
        dlg._selected_appids = {"333"}
        with patch("ui.dialogs.library.actions.ThemedMessageBox") as mb:
            dlg._on_uninstall_selected()
            mb.question.assert_not_called()
            dlg._on_queue_selected()
        self.assertTrue(dlg._select_mode, "queue guard returns before toggling mode")

        # Narrowing prunes selection to actionable visible rows.
        dlg._selected_appids = {"111", "222", "333"}
        dlg.tab_bar.btn_atom.click()
        self.pump(40)
        self.assertEqual(dlg._selected_appids, {"222"})

    def test_row_click_routes_by_source(self):
        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")
        details, chooser = [], []
        dlg._show_game_details_dialog = lambda gd: details.append(str(gd.get("appid")))
        dlg._show_steam_game_chooser = lambda gd: chooser.append(str(gd.get("appid")))

        dlg._on_item_selected(self.find_item(dlg, "333"))
        self.assertEqual(chooser, ["333"])
        self.assertEqual(details, [])

        dlg._dialog_open = False
        dlg._on_item_selected(self.find_item(dlg, "111"))
        self.assertEqual(details, ["111"])
        self.assertEqual(chooser, ["333"])

    def test_steam_row_predicate_tag_is_authoritative(self):
        from ui.dialogs.library.filter_sort import game_is_steam_row

        # Explicit source tag wins over the active tab and a stale flag.
        self.assertFalse(game_is_steam_row(
            {"_library_source": "accela", "is_steam_tab": True}, "steam"))
        self.assertFalse(game_is_steam_row({"_library_source": "at0m"}, "steam"))
        self.assertTrue(game_is_steam_row(
            {"_library_source": "steam", "is_steam_tab": False}, "accela"))
        self.assertTrue(game_is_steam_row({"is_steam_tab": True}, "accela"))
        self.assertFalse(game_is_steam_row({"is_steam_tab": False}, "steam"))
        # Legacy untagged rows fall back to the active tab only.
        self.assertTrue(game_is_steam_row({}, "steam"))
        self.assertFalse(game_is_steam_row({}, "accela"))
        self.assertFalse(game_is_steam_row(None, "steam"))

    def test_search_started_from_steam_tab_keeps_managed_rows_managed(self):
        dlg = self.make_dialog()
        dlg.tab_bar.btn_steam.click()
        self.pump(60)
        self.assertEqual(set(self.visible_appids(dlg)), {"333", "444"})
        self.assertEqual(dlg._active_tab, "steam")

        self.type_query(dlg, "alpha")
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "222", "333", "444"})

        # Row styling follows the row tag, not the Steam-origin active tab.
        for aid in ("111", "222"):
            widget = dlg.games_list.itemWidget(self.find_item(dlg, aid))
            self.assertFalse(widget._is_steam_tab, aid)
            self.assertFalse(widget.manifest_label.isHidden(), aid)
        for aid in ("333", "444"):
            widget = dlg.games_list.itemWidget(self.find_item(dlg, aid))
            self.assertTrue(widget._is_steam_tab, aid)
            self.assertTrue(widget.manifest_label.isHidden(), aid)

        # Clicks route by row tag: managed rows open details, Steam the chooser.
        details, chooser = [], []
        dlg._show_game_details_dialog = lambda gd: details.append(str(gd.get("appid")))
        dlg._show_steam_game_chooser = lambda gd: chooser.append(str(gd.get("appid")))

        for aid in ("111", "222"):
            dlg._dialog_open = False
            dlg._on_item_selected(self.find_item(dlg, aid))
        self.assertEqual(details, ["111", "222"])
        self.assertEqual(chooser, [])

        for aid in ("333", "444"):
            dlg._dialog_open = False
            dlg._on_item_selected(self.find_item(dlg, aid))
        self.assertEqual(chooser, ["333", "444"])
        self.assertEqual(details, ["111", "222"])

        # Double-click delegates for managed rows, stays a no-op for Steam.
        dlg._dialog_open = False
        dlg._on_item_double_clicked(self.find_item(dlg, "333"))
        self.assertEqual(details, ["111", "222"])
        dlg._dialog_open = False
        dlg._on_item_double_clicked(self.find_item(dlg, "111"))
        self.assertEqual(details, ["111", "222", "111"])

        # Clearing the query restores the Steam tab the search started from.
        self.type_query(dlg, "")
        self.assertEqual(set(self.visible_appids(dlg)), {"333", "444"})
        self.assertEqual(dlg._active_tab, "steam")
        self.assertEqual(dlg.tab_bar.current_tab(), "steam")
        self.assertTrue(dlg.tab_bar.btn_steam.isChecked())
        self.assertFalse(dlg.tab_bar.is_search_mode())
        steam_widget = dlg.games_list.itemWidget(self.find_item(dlg, "333"))
        self.assertTrue(steam_widget._is_steam_tab)

    def test_deep_link_still_opens_details(self):
        dlg = self.make_dialog()
        shown = []
        dlg._show_game_details_dialog = lambda gd: shown.append(gd)
        dlg._show_details_for_appid("111")
        self.assertEqual(len(shown), 1)
        self.assertEqual(str(shown[0].get("appid")), "111")

    def test_island_layout_at_800x410_and_theme_polarity(self):
        dlg = self.make_dialog()
        dlg.resize(800, 410)
        dlg.show()
        self.pump(80)
        self.assertEqual((dlg.width(), dlg.height()), (800, 410))
        self.assertTrue(dlg.search_island.isVisible())
        self.assertGreaterEqual(dlg.search_input.width(), 500)
        self.assertGreater(
            dlg.tab_bar.y(), dlg.search_island.y() + dlg.search_island.height() - 1
        )
        self.assertGreaterEqual(dlg.games_list.height(), 120)
        for btn in (dlg.sort_button, dlg.select_mode_button, dlg.overflow_button):
            self.assertTrue(btn.isVisible())
            self.assertLessEqual(btn.height(), 38)
        dark_sheet = dlg.search_island.styleSheet()
        self.assertIn("255, 255, 255", dark_sheet)

        light = self.make_dialog(background="#f5f7fa", accent="#2858b8")
        light.resize(800, 410)
        light.show()
        self.pump(80)
        light_sheet = light.search_island.styleSheet()
        self.assertNotIn("#FFFFFF", light_sheet)
        self.assertNotIn("255, 255, 255", light_sheet)
        # The accent ring is painted by the island itself, not an inner
        # QLineEdit border/underline.
        self.assertEqual(light.search_island._accent.name(), "#2858b8")
        self.assertNotIn("border-bottom", light.search_input.styleSheet())
        self.assertIn("#2858b8", light.tab_bar.btn_accela.styleSheet())

    def test_search_focus_ring_full_island_and_never_moves_text(self):
        """Focus paints one full-perimeter ring on the island only.

        Focus/type/clear/blur must leave island + edit geometry and both
        stylesheets untouched (no inner-edit underline, no per-keystroke
        style churn), the clear button must keep focus/caret in the edit,
        and the ~120ms tint transition must snap under reduced motion.
        """
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QColor
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QToolButton

        dlg = self.make_dialog()
        dlg.resize(800, 410)
        dlg.show()
        self.pump(80)
        island = dlg.search_island
        edit = dlg.search_input

        # Probe: record every focus transition so the typing/clearing
        # phases below can prove the edit never loses focus (a lost then
        # regained focus would restart the island fade mid-typing).
        focus_transitions = []

        def _record_focus(_old, now):
            focus_transitions.append(now)

        self.app.focusChanged.connect(_record_focus)

        def geometry():
            return (island.geometry().getRect(), edit.geometry().getRect())

        def styles():
            return (island.styleSheet(), edit.styleSheet())

        def border_samples(pixmap):
            w, h = pixmap.width(), pixmap.height()
            points = [(w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
            return [self.sample_rgb(pixmap, x, y) for x, y in points]

        def max_channel_diff(a, b):
            return max(abs(ca - cb) for ca, cb in zip(a, b))

        # Keyboard entry point intact; no partial inner underline anywhere.
        self.assertNotEqual(edit.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertNotIn("border-bottom", edit.styleSheet())
        self.assertEqual(island.focus_mix, 0.0)
        base_geometry, base_styles = geometry(), styles()
        baseline = border_samples(island.grab())

        # Reduced motion: focus/blur land instantly, with no animation wait.
        with patch("ui.dialogs.gamelibrary.prefers_reduced_motion", return_value=True):
            edit.setFocus()
            self.app.processEvents()
            self.assertIs(self.app.focusWidget(), edit)
            self.assertEqual(island.focus_mix, 1.0)
            dlg.sort_button.setFocus()
            self.app.processEvents()
            self.assertEqual(island.focus_mix, 0.0)

        # Normal motion: one bounded 120ms one-shot transition on the island.
        self.assertEqual(island._focus_anim.duration(), 120)
        self.assertEqual(island._focus_anim.loopCount(), 1)
        edit.setFocus()
        QTest.qWait(200)
        self.assertIs(self.app.focusWidget(), edit)
        self.assertEqual(island.focus_mix, 1.0)
        self.assertEqual(island._focus_anim.state(), island._focus_anim.State.Stopped)
        self.assertEqual(geometry(), base_geometry, "focus must not move the island or text")
        self.assertEqual(styles(), base_styles, "focus must not swap stylesheets")

        # The ring spans the whole island perimeter in the accent colour and
        # differs from the unfocused border on every side.
        focused = border_samples(island.grab())
        accent = QColor("#a1c9fd")
        for sample, base in zip(focused, baseline):
            self.assertLessEqual(
                max_channel_diff(sample, (accent.red(), accent.green(), accent.blue())),
                40,
                f"focused border sample {sample} is not the accent",
            )
            self.assertGreater(max_channel_diff(sample, base), 60)
        for sample in focused[1:]:
            self.assertLessEqual(max_channel_diff(sample, focused[0]), 10)

        # Typing with real keystrokes: filter applies, caret + ring stay,
        # and nothing restyles or moves per keystroke. The probe must show
        # focus never left the edit across keystrokes + the debounce pump.
        typing_start = len(focus_transitions)
        QTest.keyClicks(edit, "alpha")
        self.pump(120)
        self.assertEqual(edit.text(), "alpha")
        self.assertGreater(edit.cursorPosition(), 0)
        self.assertIn("111", self.visible_appids(dlg))
        self.assertIs(self.app.focusWidget(), edit)
        self.assertTrue(
            all(now is edit for now in focus_transitions[typing_start:]),
            f"focus left the edit while typing: {focus_transitions[typing_start:]!r}",
        )
        self.assertEqual(island.focus_mix, 1.0)
        self.assertEqual(geometry(), base_geometry)
        self.assertEqual(styles(), base_styles)

        # Clear button: clears the query while focus/caret stay in the edit.
        clear_button = edit.findChild(QToolButton)
        self.assertIsNotNone(clear_button)
        self.assertTrue(clear_button.isVisible())
        self.assertTrue(clear_button.isEnabled())
        QTest.mouseClick(
            clear_button, Qt.MouseButton.LeftButton, pos=clear_button.rect().center()
        )
        self.pump(120)
        self.assertEqual(edit.text(), "")
        self.assertEqual(edit.cursorPosition(), 0)
        self.assertIs(self.app.focusWidget(), edit)
        self.assertTrue(
            all(now is edit for now in focus_transitions[typing_start:]),
            f"focus left the edit while clearing: {focus_transitions[typing_start:]!r}",
        )
        self.app.focusChanged.disconnect(_record_focus)
        self.assertEqual(set(self.visible_appids(dlg)), {"111", "555"})
        self.assertEqual(island.focus_mix, 1.0)
        self.assertEqual(geometry(), base_geometry)
        self.assertEqual(styles(), base_styles)

        # Blur: the ring fades fully back to the unfocused border.
        dlg.sort_button.setFocus()
        QTest.qWait(200)
        self.assertIs(self.app.focusWidget(), dlg.sort_button)
        self.assertEqual(island.focus_mix, 0.0)
        self.assertEqual(island._focus_anim.state(), island._focus_anim.State.Stopped)
        for sample, base in zip(border_samples(island.grab()), baseline):
            self.assertLessEqual(max_channel_diff(sample, base), 8)
        self.assertEqual(geometry(), base_geometry)
        self.assertEqual(styles(), base_styles)

    def _card_columns(self, dlg):
        """(first-row column count, visible rects) for the icon grid."""
        rects = []
        for i in range(dlg.games_list.count()):
            item = dlg.games_list.item(i)
            if item and not item.isHidden():
                rects.append(dlg.games_list.visualItemRect(item))
        if not rects:
            return 0, rects
        top_y = min(r.y() for r in rects)
        return len({r.x() for r in rects if r.y() == top_y}), rects

    def test_card_grid_columns_and_compact_chrome(self):
        from PyQt6.QtCore import QPoint

        dlg = self.make_dialog()
        dlg.resize(800, 560)
        dlg.show()
        self.assertTrue(
            self.pump_until(lambda: self._card_columns(dlg)[0] == 2),
            "800px wide must lay out 2 cards per row",
        )

        # Idle shelf: the active source chip is the white pill. (In an
        # all-sources search no chip is checked, by design.)
        self.assertTrue(dlg.tab_bar.btn_accela.isChecked())
        chip_pos = dlg.tab_bar.btn_accela.mapTo(dlg, QPoint(5, dlg.tab_bar.btn_accela.height() // 2))
        chip_rgb = self.sample_rgb(dlg.grab(), chip_pos.x(), chip_pos.y())
        self.assertTrue(
            all(channel >= 235 for channel in chip_rgb),
            f"active source chip must be the white pill, got {chip_rgb}",
        )

        self.type_query(dlg, "alpha")
        self.assertTrue(
            self.pump_until(lambda: self._card_columns(dlg)[0] == 2),
            "800px wide must lay out 2 cards per row",
        )
        _cols, rects = self._card_columns(dlg)
        self.assertEqual(len({r.y() for r in rects}), 2, "4 cards fill 2 rows")
        self.assertLessEqual(
            max(r.bottom() for r in rects),
            dlg.games_list.viewport().height(),
            "both card rows fit fully at 800x560",
        )

        # No shelf heading any more (neither wording); the source chips
        # keep a clear extra gap above the grid and the footer is visible.
        from PyQt6.QtWidgets import QLabel as _QLabel

        self.assertFalse(hasattr(dlg, "shelf_title"))
        self.assertFalse(
            any(
                lbl.text() in ("Your shelf", "Your deck")
                for lbl in dlg.findChildren(_QLabel)
            )
        )
        chips_bottom = dlg.tab_bar.y() + dlg.tab_bar.height()
        self.assertGreaterEqual(
            dlg.games_list.y() - chips_bottom, 14,
            f"source chips -> grid gap {dlg.games_list.y() - chips_bottom}px",
        )
        self.assertTrue(dlg.info_label.isVisible())
        self.assertGreaterEqual(dlg.info_label.y(), 0)
        self.assertLessEqual(
            dlg.info_label.y() + dlg.info_label.height(), dlg.height()
        )
        # Card anatomy: full-width art on top, title+status then metadata below.
        first = dlg.games_list.itemWidget(dlg.games_list.item(0))
        first_rect = dlg.games_list.visualItemRect(dlg.games_list.item(0))
        self.assertGreaterEqual(first.image_label.width(), first_rect.width() - 8)
        self.assertLessEqual(first.image_label.y(), 2)
        self.assertGreaterEqual(
            first.name_label.y(), first.image_label.y() + first.image_label.height() - 2
        )
        self.assertGreater(first.status_label.x(), first.name_label.x())
        self.assertEqual(first.image_label.text(), "AA", "colourful initials fallback")

        # Wider dialog: 3+ cards per row.
        dlg.resize(1100, 640)
        self.assertTrue(
            self.pump_until(lambda: self._card_columns(dlg)[0] >= 3),
            "1100px wide must lay out 3+ cards per row",
        )

        # Back at the short height the chrome still fits and 2-up holds.
        dlg.resize(800, 410)
        self.assertTrue(self.pump_until(lambda: self._card_columns(dlg)[0] == 2))
        self.assertTrue(dlg.search_island.isVisible())
        self.assertTrue(dlg.tab_bar.isVisible())
        self.assertGreaterEqual(dlg.games_list.height(), 120)
        self.assertTrue(dlg.info_label.isVisible())

    def test_card_long_text_elides_with_tooltip(self):
        from ui.dialogs.library.widgets import GameItemWidget

        long_name = "A Very Long Game Name That Exceeds The Card Width And Must Elide"
        widget = GameItemWidget(
            {"appid": "999001", "game_name": long_name, "update_status": "up_to_date"},
            "123.45 MiB",
            "#a1c9fd",
            "#111318",
        )
        self.addCleanup(widget.deleteLater)
        widget.setFixedSize(280, 162)
        widget.show()
        self.assertTrue(
            self.pump_until(lambda: widget.name_label.width() <= 280)
        )
        self.assertEqual(widget.name_label.toolTip(), long_name)
        self.assertIn("\u2026", widget.name_label.text())
        self.assertLessEqual(widget.name_label.width(), 280)

        numeric = GameItemWidget(
            {"appid": "999002", "game_name": "100 Christmas Cats"},
            "1 MiB",
            "#a1c9fd",
            "#111318",
        )
        self.addCleanup(numeric.deleteLater)
        self.assertEqual(numeric.image_label.text(), "100")

    def test_screenshots_when_enabled(self):
        out_dir = os.environ.get("LIBRARY_SCREEN_DIR")
        if not out_dir:
            self.skipTest("LIBRARY_SCREEN_DIR not set")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        dlg = self.make_dialog()
        self.type_query(dlg, "alpha")
        for width, height, name in (
            (800, 410, "library_search_800x410.png"),
            (800, 560, "library_search_800x560.png"),
            (1100, 640, "library_search_wide.png"),
        ):
            dlg.resize(width, height)
            dlg.show()
            self.pump(80)
            pixmap = dlg.grab()
            self.assertFalse(pixmap.isNull(), name)
            self.assertTrue(pixmap.save(str(out / name)), name)
            self.assertGreater((out / name).stat().st_size, 0)

        # Same artifacts, but on the populated page embedded in the real
        # MainWindow shell with the real palette (not only standalone).
        # The standalone capture window would otherwise sit over the shell
        # viewport and suppress item hover.
        dlg.hide()
        self.app.processEvents()
        self.capture_embedded_library(out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
