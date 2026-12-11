#!/usr/bin/env python3
"""
Test suite for Steam Workshop AppKey indicators, complications, depot extractor,
and Cached Tab CPU fix.
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_WORKSHOP_TEST_ROOT = tempfile.mkdtemp(prefix="workshop-keys-env-")
atexit.register(lambda: shutil.rmtree(_WORKSHOP_TEST_ROOT, ignore_errors=True))
_WORKSHOP_HOME = Path(_WORKSHOP_TEST_ROOT) / "home"
(_WORKSHOP_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_WORKSHOP_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_WORKSHOP_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_WORKSHOP_HOME)
os.environ["XDG_DATA_HOME"] = str(_WORKSHOP_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_WORKSHOP_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_WORKSHOP_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Ensure src/ is on sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)


class TestUniversalDepotExtractor(unittest.TestCase):
    def test_extract_depot_ids(self):
        from utils.depot_utils import extract_depot_ids

        # Empty / None
        self.assertEqual(extract_depot_ids(None), set())
        self.assertEqual(extract_depot_ids({}), set())
        self.assertEqual(extract_depot_ids([]), set())
        self.assertEqual(extract_depot_ids(()), set())

        # Dict input
        d_dict = {"100": {"name": "test"}, 200: {}, "": None}
        self.assertEqual(extract_depot_ids(d_dict), {"100", "200"})

        # List input (prevents 'list' object has no attribute 'keys')
        d_list = [100, "200", 300, "", " "]
        self.assertEqual(extract_depot_ids(d_list), {"100", "200", "300"})

        # Set / tuple input
        self.assertEqual(extract_depot_ids({400, "500"}), {"400", "500"})
        self.assertEqual(extract_depot_ids((600, 700)), {"600", "700"})

    def test_safe_call_sites_with_list_depots(self):
        from utils.yaml.keys import has_game_decryption_keys
        from utils.yaml.apps import has_game_config_entries
        from utils.dlc_helpers import filter_dlc_depots_only
        from core.native_steam.steam_manifest_pinning import resolve_pinned_manifests

        # Should never raise AttributeError: 'list' object has no attribute 'keys' or 'get' or 'items'
        res1 = has_game_decryption_keys("12345", game_data={"depots": [12346, 12347]})
        self.assertIsInstance(res1, bool)

        res2 = has_game_config_entries("12345", game_data={"depots": [12346, 12347], "dlcs": [9999]})
        self.assertIsInstance(res2, bool)

        res3 = filter_dlc_depots_only(["12346", "12347"], "12345", depots_meta=[12346, 12347])
        self.assertIsInstance(res3, list)

        res4 = resolve_pinned_manifests({"depots": [12346, 12347]}, "12345")
        self.assertIsInstance(res4, dict)


class TestWorkshopHelpersAndTypo(unittest.TestCase):
    def test_workshopdepot_singular_and_workshop_visible(self):
        from utils.workshop_helpers import check_game_has_workshop

        # 1. Singular workshopdepot in depots
        gd1 = {"depots": {"workshopdepot": "12345"}}
        self.assertTrue(check_game_has_workshop("12345", game_data=gd1, allow_network=False))

        # 2. workshop_visible flag
        gd2 = {"depots": {"workshop_visible": True}}
        self.assertTrue(check_game_has_workshop("12345", game_data=gd2, allow_network=False))

        # 3. Legacy workshopdepots
        gd3 = {"depots": {"workshopdepots": "12345"}}
        self.assertTrue(check_game_has_workshop("12345", game_data=gd3, allow_network=False))

    def test_is_workshop_key_missing(self):
        from utils.workshop_helpers import is_workshop_key_missing
        from utils.settings import get_settings

        settings = get_settings()
        clean_no_ws_id = "88888801"
        settings.remove(f"has_workshop/{clean_no_ws_id}")

        # No workshop -> not missing
        gd_no_ws = {"depots": {}}
        self.assertFalse(is_workshop_key_missing(clean_no_ws_id, game_data=gd_no_ws))

        # Workshop supported, no key -> True (missing)
        gd_ws = {"depots": {"workshopdepot": clean_no_ws_id}}
        self.assertTrue(is_workshop_key_missing(clean_no_ws_id, game_data=gd_ws))

        # Workshop supported with valid 64-hex app_key in game_data -> False (not missing)
        valid_key = "a" * 64
        gd_ws_with_key = {"depots": {"workshopdepot": clean_no_ws_id}, "app_key": valid_key}
        self.assertFalse(is_workshop_key_missing(clean_no_ws_id, game_data=gd_ws_with_key))

    def test_dedicated_workshopdepot_id(self):
        from utils.workshop_helpers import is_workshop_key_missing
        from utils.paths import Paths
        import tempfile

        # Game where workshop depot ID is different from base AppID (e.g. AppID 700000, workshopdepot 700005)
        ws_depot_id = "700005"
        base_id = "700000"
        gd = {"depots": {"workshopdepot": ws_depot_id}}

        # Without key -> missing
        self.assertTrue(is_workshop_key_missing(base_id, game_data=gd))

        # With dedicated depot key in game_data["keys"] -> not missing
        valid_key = "f" * 64
        gd_with_depot_key = {"depots": {"workshopdepot": ws_depot_id}, "keys": {ws_depot_id: valid_key}}
        self.assertFalse(is_workshop_key_missing(base_id, game_data=gd_with_depot_key))


class TestPreflightComplications(unittest.TestCase):
    def test_detect_migration_complications_unkeyed_workshop(self):
        from utils.plugin_games import detect_migration_complications

        # Clean game without workshop (provide depots so Hubcap network fetch is bypassed)
        valid_k = "b" * 64
        gd_clean = {"appid": "111", "game_name": "Clean Game", "depots": {"112": {"key": valid_k}}}
        comp_clean = detect_migration_complications(gd_clean)
        self.assertFalse(comp_clean["has_complications"])
        self.assertIsNone(comp_clean["unkeyed_workshop"])

        # Game with workshop but no AppKey
        gd_ws = {"appid": "222", "game_name": "Workshop Game", "depots": {"workshopdepot": "222", "223": {"key": valid_k}}}
        comp_ws = detect_migration_complications(gd_ws)
        self.assertTrue(comp_ws["has_complications"])
        self.assertIsNotNone(comp_ws["unkeyed_workshop"])

        # Also supports calling detect_migration_complications(appid, game_data)
        comp_ws_alt = detect_migration_complications("222", gd_ws)
        self.assertTrue(comp_ws_alt["has_complications"])
        self.assertIsNotNone(comp_ws_alt["unkeyed_workshop"])

    def test_complications_dialog_workshop_card(self):
        from ui.dialogs.atom_complications_dialog import AtomMigrationComplicationsDialog

        comp = {
            "has_complications": True,
            "pinned": None,
            "dlc_only": None,
            "eos": False,
            "goldberg": False,
            "unkeyed": None,
            "unkeyed_workshop": {"appid": "222", "has_workshop": True},
        }
        dlg = AtomMigrationComplicationsDialog(None, "Workshop Game", "222", comp)
        self.assertIsNotNone(dlg)


class TestDepotsTabStateWorkshop(unittest.TestCase):
    def test_depots_state_unkeyed_workshop(self):
        from ui.dialogs.game_details.depots_tab_mixins.state import DepotsStateMixin

        class MockController(DepotsStateMixin):
            def __init__(self, appid_str, gd):
                self.appid_str = appid_str
                self.dialog = MagicMock()
                self.dialog.game_data = gd
                self.dialog.settings = MagicMock()
                self.dialog.settings.value.side_effect = lambda k, d=None, **kw: "#a1c9fd" if "accent" in k else d
                self.is_dlc_setup = False
                self.key_toggles = {}
                self.app_toggles = {}
                self.depot_toggles = {}

        gd = {
            "appid": "333333",
            "game_name": "WS Test Game",
            "depots": {"workshopdepot": "333333", "333334": {"name": "Content Depot"}},
        }
        ctrl = MockController("333333", gd)
        state = ctrl._collect_state()

        # Check keys table: AppKey must be present with is_missing: True
        app_keys = [k for k in state["keys"] if k["id"] == "333333"]
        self.assertEqual(len(app_keys), 1)
        k_item = app_keys[0]
        self.assertTrue(k_item["is_missing"])
        self.assertEqual(k_item["missing_tag"], "[No Workshop Key]")
        self.assertIn("Root AppKey is missing", k_item["missing_tooltip"])

        # Ensure root AppID is NEVER added as a content depot in depots table
        root_depots = [d for d in state["depots"] if d["id"] == "333333"]
        self.assertEqual(len(root_depots), 0)


class TestLibraryWidgetsBadges(unittest.TestCase):
    def test_widget_amber_badges(self):
        from ui.dialogs.library.widgets import GameItemWidget, GameTileWidget, GameCompactWidget

        # Case A: Normal AT0-M game, missing workshop key
        gd_normal_ws = {
            "appid": "444444",
            "game_name": "AT0M WS Game",
            "source": "at0-m",
            "update_status": "at0m",
            "depots": {"workshopdepot": "444444"},
        }
        w_item = GameItemWidget(gd_normal_ws, "10 GB", "#a1c9fd", "#121214")
        self.assertEqual(w_item.status_label.text(), "No workshop key")
        self.assertIn("#FFB74D", w_item.status_label.styleSheet())
        self.assertTrue(w_item.workshop_badge.isHidden())

        # Case B: Key pending AT0-M game, missing workshop key
        gd_pending_ws = {
            "appid": "555555",
            "game_name": "AT0M Pending Game",
            "source": "at0-m",
            "update_status": "key_pending",
            "depots": {"workshopdepot": "555555"},
        }
        w_pending = GameItemWidget(gd_pending_ws, "10 GB", "#a1c9fd", "#121214")
        self.assertEqual(w_pending.status_label.text(), "AT0-M: Awaiting Hubcap Key")
        self.assertFalse(w_pending.workshop_badge.isHidden())
        self.assertEqual(w_pending.workshop_badge.text(), "No workshop key")
        self.assertIn("#FFB74D", w_pending.workshop_badge.styleSheet())

        # Case C: Tile Widget layout structure
        tile = GameTileWidget(gd_pending_ws, "10 GB", "#a1c9fd", "#121214")
        self.assertEqual(tile.status_label.text(), "AT0-M: Awaiting Hubcap Key")
        self.assertFalse(tile.workshop_badge.isHidden())
        self.assertEqual(tile.workshop_badge.text(), "No workshop key")

        # Case D: Compact Widget layout structure
        compact = GameCompactWidget(gd_pending_ws, "10 GB", "#a1c9fd", "#121214")
        self.assertEqual(compact.status_label.text(), "AT0-M: Awaiting Hubcap Key")
        self.assertFalse(compact.workshop_badge.isHidden())
        self.assertEqual(compact.workshop_badge.text(), "No workshop key")

    def test_dlc_only_mode_preservation_in_update_status(self):
        from ui.dialogs.library.widgets import GameItemWidget
        from utils.settings import get_settings

        settings = get_settings()
        appid = "666666"
        settings.setValue(f"dlc_only_mode/{appid}", True)

        try:
            gd_dlc = {
                "appid": appid,
                "game_name": "DLC Only Game",
                "source": "at0-m",
                "update_status": "at0m",
                "is_dlc_only": True,
            }
            w_item = GameItemWidget(gd_dlc, "5 GB", "#a1c9fd", "#121214")
            self.assertEqual(w_item.status_label.text(), "[DLC Only]")

            # Call update_status with "at0m"
            w_item.update_status("at0m")
            self.assertEqual(w_item.status_label.text(), "[DLC Only]")
        finally:
            settings.remove(f"dlc_only_mode/{appid}")


class TestDatabaseManagerAndCachedTab(unittest.TestCase):
    def test_db_manager_startup_indexes(self):
        from managers.db_manager import DatabaseManager
        db = DatabaseManager()
        self.assertTrue(db.is_initialized)

        # Check indexes exist
        with db._conn_lock:
            cur = db.conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='index'")
            indexes = {r[0] for r in cur.fetchall()}
            self.assertIn("idx_apps_depots_cached", indexes)
            self.assertIn("idx_depot_enrichments_appid", indexes)

    def test_cached_tab_page_lifecycle_and_take_item(self):
        from ui.dialogs.settings_tabs.cached_tab import INITIAL_BATCH, CachedTabPage

        tab = CachedTabPage()
        self.assertFalse(tab._cancel_token.is_set())
        self.assertEqual(INITIAL_BATCH, 25)

        # Test pagination count decrement on item removal
        tab._all_rows = [("10", "Game 10"), ("20", "Game 20"), ("30", "Game 30")]
        tab._render_next_batch(2)
        self.assertEqual(tab._rendered_count, 2)
        self.assertEqual(tab.lst.count(), 2)

        # Simulate clear removing row 0
        item = tab.lst.item(0)
        row = tab.lst.row(item)
        tab.lst.takeItem(row)
        tab._rendered_count = max(0, tab._rendered_count - 1)
        tab._all_rows = [(a, n) for a, n in tab._all_rows if a != "10"]
        self.assertEqual(tab._rendered_count, 1)
        self.assertEqual(len(tab._all_rows), 2)

        # Simulate hideEvent
        tab.hideEvent(None)
        self.assertTrue(tab._cancel_token.is_set())

        # Simulate showEvent
        tab.showEvent(None)
        self.assertFalse(tab._cancel_token.is_set())


class TestDuplicateInstallDetection(unittest.TestCase):
    """Two folders, one AppID: Steam's folder is the one that answers.

    The log that motivated this showed AppID 3812600 ping-ponging between two
    AdditionalApps comment spellings on every boot. Both folders were real,
    both had an ACCELA marker, and the scan order decided which title won -
    so each boot rewrote config.yaml twice and the watcher reloaded after
    each write. These tests pin the decision to the ACF, not to scan order.
    """

    APPID = "3812600"

    def _make_library(self, td: str, installdir: str, folders) -> str:
        root = Path(td)
        (root / "steamapps").mkdir(parents=True, exist_ok=True)
        (root / "steamapps" / f"appmanifest_{self.APPID}.acf").write_text(
            f'"AppState"\n{{\n\t"appid"\t\t"{self.APPID}"\n'
            f'\t"name"\t\t"ReStory: Chill Electronics Repairs"\n'
            f'\t"installdir"\t\t"{installdir}"\n}}\n',
            encoding="utf-8",
        )
        for folder in folders:
            (root / "steamapps" / "common" / folder).mkdir(parents=True, exist_ok=True)
        return str(root)

    def test_installdir_parsing(self):
        import tempfile
        from utils.steam_acf import read_acf_installdir

        with tempfile.TemporaryDirectory() as td:
            acf = Path(td) / "a.acf"
            acf.write_text('"AppState"\n{\n\t"installdir"\t\t"Restory"\n}\n', encoding="utf-8")
            self.assertEqual(read_acf_installdir(str(acf)), "Restory")

            # A different key that ends in the same word must not answer.
            acf.write_text('"AppState"\n{\n\t"xinstalldir"\t\t"Wrong"\n}\n', encoding="utf-8")
            self.assertIsNone(read_acf_installdir(str(acf)))

            acf.write_text('"AppState"\n{\n}\n', encoding="utf-8")
            self.assertIsNone(read_acf_installdir(str(acf)))
            self.assertIsNone(read_acf_installdir(str(Path(td) / "missing.acf")))

    def test_tracked_install_is_the_acf_folder_not_the_scan_order(self):
        import tempfile
        from utils.steam_acf import is_install_tracked_by_steam

        with tempfile.TemporaryDirectory() as td:
            lib = self._make_library(td, "Restory", ["Restory", "ReStory Chill Electronics Repairs"])
            common = os.path.join(lib, "steamapps", "common")
            self.assertTrue(
                is_install_tracked_by_steam(
                    os.path.join(common, "Restory"), self.APPID, library_path=lib
                )
            )
            self.assertFalse(
                is_install_tracked_by_steam(
                    os.path.join(common, "ReStory Chill Electronics Repairs"),
                    self.APPID,
                    library_path=lib,
                )
            )
            # No ACF: the question has no answer and must not be guessed.
            self.assertIsNone(
                is_install_tracked_by_steam(os.path.join(common, "Restory"), self.APPID)
            )

    def test_prefer_tracked_install_is_order_independent(self):
        from managers.game_manager import GameManager

        tracked = {"game_name": "ReStory: Chill Electronics Repairs", "is_acf_tracked": True}
        duplicate = {"game_name": "ReStory Chill Electronics Repairs", "is_acf_tracked": False}
        self.assertIs(GameManager._prefer_tracked_install(duplicate, tracked), tracked)
        self.assertIs(GameManager._prefer_tracked_install(tracked, duplicate), tracked)
        # A duplicate always loses to a folder that has an ACF, even though
        # neither row could be confirmed as the tracked one.
        uncomparable = {}
        self.assertIs(GameManager._prefer_tracked_install(duplicate, uncomparable), uncomparable)
        self.assertIs(GameManager._prefer_tracked_install(uncomparable, duplicate), uncomparable)
        # Neither row known: the earlier row is kept rather than shuffled.
        unknown = {"game_name": "Restory", "is_acf_tracked": None}
        self.assertIs(GameManager._prefer_tracked_install(unknown, duplicate), unknown)
        # Known-duplicate first, unknown second: the unknown row wins, because
        # a duplicate is only ever outranked by a row it cannot contradict.
        self.assertIs(GameManager._prefer_tracked_install(duplicate, unknown), unknown)
        # Two rows that both claim Steam's folder: the earlier one is kept.
        self.assertIs(GameManager._prefer_tracked_install(tracked, dict(tracked)), tracked)

    def test_sync_skips_the_duplicate_install(self):
        from managers.game_manager import GameManager

        gm = GameManager()
        gm.games = [
            {
                "appid": self.APPID,
                "game_name": "ReStory: Chill Electronics Repairs",
                "is_accela_install": True,
                "install_path": "/lib/steamapps/common/Restory",
                "is_acf_tracked": True,
            },
            {
                "appid": self.APPID,
                "game_name": "ReStory Chill Electronics Repairs",
                "is_accela_install": True,
                "install_path": "/lib/steamapps/common/ReStory Chill Electronics Repairs",
                "is_acf_tracked": False,
            },
        ]

        calls = []

        def fake_sync(config_path, appid, name, game_data=None, **kwargs):
            calls.append((appid, name))
            return True

        fake_path = MagicMock()
        fake_path.exists.return_value = True
        with patch("managers.game_manager_mixins.config_sync.is_slssteam_mode_enabled", return_value=True), patch(
            "managers.game_manager_mixins.config_sync.get_user_config_path", return_value=fake_path
        ), patch("utils.dlc_helpers.sync_dlc_only_sls_config", side_effect=fake_sync):
            gm._sync_games_to_slssteam_config()

        # One AppID, one write: the comment cannot be rewritten by the copy.
        self.assertEqual(calls, [(self.APPID, "ReStory: Chill Electronics Repairs")])

    def test_duplicate_badge_and_banner(self):
        from PyQt6.QtWidgets import QLabel, QVBoxLayout, QWidget

        from ui.dialogs.library.widgets import GameItemWidget

        base = {
            "appid": self.APPID,
            "game_name": "ReStory Chill Electronics Repairs",
            "source": "ACCELA",
            "accela_marker_path": "/lib/steamapps/common/ReStory Chill Electronics Repairs/.assella",
            "install_path": "/lib/steamapps/common/ReStory Chill Electronics Repairs",
            "library_path": "/lib",
            "acf_install_dir": "Restory",
            "update_status": "up_to_date",
        }
        dup = GameItemWidget(dict(base, is_acf_tracked=False), "10 GB", "#a1c9fd", "#121214")
        self.assertFalse(dup.duplicate_badge.isHidden())
        self.assertEqual(dup.duplicate_badge.text(), "Duplicate install")
        self.assertIn("Restory", dup.duplicate_badge.toolTip())

        tracked = GameItemWidget(dict(base, is_acf_tracked=True), "10 GB", "#a1c9fd", "#121214")
        self.assertTrue(tracked.duplicate_badge.isHidden())

        # No ACF at all: nothing is claimed, so nothing is badged.
        unknown = GameItemWidget(dict(base, is_acf_tracked=None), "10 GB", "#a1c9fd", "#121214")
        self.assertTrue(unknown.duplicate_badge.isHidden())

        # The details banner names both folders and stays off for the tracked one.
        from ui.dialogs.game_details import info_tab

        class _FakeDialog:
            pass

        for is_tracked, expect_banner in ((False, True), (True, False)):
            dlg = _FakeDialog()
            dlg.game_data = dict(base, is_acf_tracked=is_tracked)
            host = QWidget()
            host_layout = QVBoxLayout(host)
            info_tab._append_duplicate_install_banner(dlg, host_layout)
            self.assertEqual(bool(host_layout.count()), expect_banner)
            if not expect_banner:
                continue
            texts = [lbl.text() for lbl in host.findChildren(QLabel)]
            joined = " ".join(texts)
            self.assertIn("Duplicate install of this game", joined)
            self.assertIn("/lib/steamapps/common/Restory", joined)
            self.assertIn("ReStory Chill Electronics Repairs", joined)

    def test_scan_marks_a_metadata_resolved_duplicate(self):
        """The production path that crashed: a copy with only metadata, no ACF.

        The duplicate folder is not named by the ACF, so its manifest cannot
        be found by folder name - the AppID arrives from ACCELA metadata
        instead. That row used to reach the duplicate fold with
        `_prefer_tracked_install` looked up as a module-level name (NameError)
        and, before the ACF installdir was read by AppID, it stayed
        unclassified and could win `_games_by_appid`.
        """
        import json
        import tempfile

        from utils.settings import get_settings

        settings = get_settings()
        old = settings.value("experimental_acf_independent", False, type=bool)
        old_sls = settings.value("enable_slssteam_mode", False, type=bool)
        settings.setValue("experimental_acf_independent", True)
        settings.setValue("enable_slssteam_mode", False)
        try:
            with tempfile.TemporaryDirectory() as td:
                lib = self._make_library(
                    td, "Restory", ["Restory", "ReStory Chill Electronics Repairs"]
                )
                common = Path(lib) / "steamapps" / "common"
                for folder in ("Restory", "ReStory Chill Electronics Repairs"):
                    # The scan ignores marker-only folders, so the copy needs
                    # real content to be discovered at all.
                    (common / folder / "game.exe").write_bytes(b"x" * 16)
                    marker = common / folder / ".assella"
                    marker.mkdir()
                    (marker / "metadata.json").write_text(
                        json.dumps({"appid": self.APPID, "game_name": folder}),
                        encoding="utf-8",
                    )

                from managers.game_manager import GameManager
                import managers.game_manager_mixins.scanning as scanning

                gm = GameManager()
                with patch.object(scanning, "get_steam_libraries", return_value=[lib]), patch.object(
                    scanning, "find_steam_install", return_value=lib
                ), patch.object(
                    GameManager, "_get_owned_steam_appids", return_value=set()
                ), patch.object(
                    GameManager, "_get_sls_additional_apps", return_value=set()
                ), patch.object(
                    GameManager, "_calculate_pending_sizes_async"
                ), patch(
                    "utils.update_status_cache.get_update_status_cache"
                ):
                    gm._perform_scan()

                by_name = {g["game_name"]: g for g in gm.games}
                self.assertFalse(by_name["ReStory Chill Electronics Repairs"]["is_acf_tracked"])
                self.assertTrue(by_name["ReStory: Chill Electronics Repairs"]["is_acf_tracked"])
                self.assertEqual(
                    gm._games_by_appid[self.APPID]["game_name"],
                    "ReStory: Chill Electronics Repairs",
                )
        finally:
            settings.setValue("experimental_acf_independent", old)
            settings.setValue("enable_slssteam_mode", old_sls)

    def test_sync_uses_the_tracked_row_even_when_the_copy_sorts_first(self):
        """Sync must take `_games_by_appid`, not whichever row it meets first.

        `self.games` is sorted by display name, and "ReStory Chill..." sorts
        before "ReStory: Chill..." because a space is below a colon. If sync
        trusted that order it would write the duplicate's spelling and the
        tracked title would be clobbered - the ping-pong from the log, just
        with a stable (and still wrong) winner.
        """
        from managers.game_manager import GameManager

        gm = GameManager()
        tracked = {
            "appid": self.APPID,
            "game_name": "ReStory: Chill Electronics Repairs",
            "is_accela_install": True,
            "install_path": "/lib/steamapps/common/Restory",
            "is_acf_tracked": True,
        }
        duplicate = {
            "appid": self.APPID,
            "game_name": "ReStory Chill Electronics Repairs",
            "is_accela_install": True,
            "install_path": "/lib/steamapps/common/ReStory Chill Electronics Repairs",
            "is_acf_tracked": False,
        }
        gm.games = [duplicate, tracked]
        gm._games_by_appid = {self.APPID: tracked}

        calls = []

        def fake_sync(config_path, appid, name, game_data=None, **kwargs):
            calls.append((appid, name, (game_data or {}).get("install_path")))
            return True

        fake_path = MagicMock()
        fake_path.exists.return_value = True
        with patch("managers.game_manager_mixins.config_sync.is_slssteam_mode_enabled", return_value=True), patch(
            "managers.game_manager_mixins.config_sync.get_user_config_path", return_value=fake_path
        ), patch("utils.dlc_helpers.sync_dlc_only_sls_config", side_effect=fake_sync):
            gm._sync_games_to_slssteam_config()

        self.assertEqual(
            calls,
            [(self.APPID, "ReStory: Chill Electronics Repairs", "/lib/steamapps/common/Restory")],
        )


class TestAt0mManifestPinningConfigFirst(unittest.TestCase):
    def test_normalize_manifest_overrides(self):
        from core.native_steam.steam_manifest_pinning import normalize_manifest_overrides

        self.assertEqual(normalize_manifest_overrides(None), {})
        self.assertEqual(normalize_manifest_overrides({"1": "0"}), {})
        self.assertEqual(normalize_manifest_overrides({"1": 0}), {})
        self.assertEqual(
            normalize_manifest_overrides(
                {
                    " 1 ": " 22 ",
                    "2": {"manifest_id": "33"},
                    "3": {"gid": 44},
                    "4": "abc",
                    "x": "1",
                }
            ),
            {"1": "22", "2": "33", "3": "44"},
        )

    def test_explicit_overrides_are_authoritative(self):
        import tempfile
        from core.native_steam import steam_manifest_pinning as mp

        with tempfile.TemporaryDirectory() as td:
            acf = Path(td) / "appmanifest_99.acf"
            acf.write_text('"AppState" {}\n', encoding="utf-8")
            with patch.object(mp, "get_settings") as gs,                  patch.object(mp, "get_manifest_ids", return_value={}),                  patch("utils.steam_acf.find_appmanifest_path", return_value=str(acf)),                  patch("utils.steam_acf.parse_acf_file", return_value={"AppState": {"InstalledDepots": {"111": {"manifest": "999"}, "222": {"manifest": "777"}}}}),                  patch("utils.plugin_games.get_plugin_game", return_value=None),                  patch("utils.helpers.get_base_path", return_value=td):
                gs.return_value.value.return_value = False
                res = mp.resolve_pinned_manifests(
                    {"pin_build": True, "manifest_overrides": {"111": "222"}}, "99"
                )
        self.assertEqual(res, {"111": "222"})

    def test_config_pins_are_detected_and_seeded(self):
        import tempfile
        from core.native_steam import steam_manifest_pinning as mp

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("Plugins: yes\n", encoding="utf-8")
            self.assertTrue(mp.set_manifest_ids(cfg, {"111": "222"}, comment="Pinned"))
            with patch.object(mp, "get_settings") as gs,                  patch("utils.yaml_config_manager.get_user_config_path", return_value=cfg),                  patch("utils.plugin_games.get_plugin_game", return_value={"depots": ["111"]}),                  patch("utils.steam_acf.find_appmanifest_path", return_value=None),                  patch("utils.helpers.get_base_path", return_value=td):
                gs.return_value.value.return_value = False
                pinned = mp.is_atom_game_pinned_in_config("42", game_data={"depots": {"111": {}}})
                res = mp.resolve_pinned_manifests({}, "42")
        self.assertTrue(pinned)
        self.assertEqual(res, {"111": "222"})
        gs.return_value.setValue.assert_not_called()


    def test_latest_choice_ignores_stored_config_pins_and_overrides(self):
        import tempfile
        from core.native_steam import steam_manifest_pinning as mp

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("Plugins: yes\n", encoding="utf-8")
            self.assertTrue(mp.set_manifest_ids(cfg, {"111": "222"}, comment="Pinned"))
            with patch.object(mp, "get_settings") as gs:
                with patch("utils.yaml_config_manager.get_user_config_path", return_value=cfg):
                    with patch("utils.plugin_games.get_plugin_game", return_value={"depots": ["111"]}):
                        with patch("utils.steam_acf.find_appmanifest_path", return_value=None):
                            # QSettings still claims the game is pinned; an explicit
                            # "latest" choice must win over every stored source.
                            gs.return_value.value.return_value = True
                            res = mp.resolve_pinned_manifests(
                                {"_pin_mode": "latest", "manifest_overrides": {"111": "999"}},
                                "42",
                            )
        self.assertEqual(res, {})


if __name__ == "__main__":
    unittest.main()
