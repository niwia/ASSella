#!/usr/bin/env python3
"""
scripts/test_atom_dlc_and_byparr.py
===================================
Verification test suite for:
  1. AtomDlcSelectionDialog structure:
     - 3 sections: AdditionalApps, AdditionalDepots, DecryptionKeys
     - Filters out base game AppID and owned DLCs (from Steam tickets and config.yaml)
     - Missing depots (without key) are disabled with status tags
     - Bulk toggle bars visible only when >= 5 items
     - Writes to SLSsteam config (batch_config_edit) and plugin_games.json
     - Invariant: Base AppID NEVER in AdditionalApps or AdditionalDepots
  2. DLC Mode Memory Detection:
     - Detects AT0-M mode from plugin_library or config.yaml (DlcData, AdditionalApps)
     - Detects ASSella mode from .depot file or dlc_only_mode
     - Returns None for clean/unconfigured games
  3. Byparr Configuration & Custom Service:
     - ByparrManager.is_custom_service()
     - ByparrManager.get_auth_header() and build_headers()
     - ByparrManager.is_available()
  4. Plugins Manifest & Extras:
     - hubcap.lua registered in plugins_manifest.json
     - hubcap.lua present in res/plugins
     - Excluded from interceptor switches and .bak archiving
"""

import os
import sys
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure src/ is on PYTHONPATH
REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)

from utils.settings import get_settings
from utils.yaml_config_manager import (
    get_user_config_path,
    get_additional_apps,
    get_additional_depots,
    get_dlc_data,
)
from utils.dlc_helpers import DlcCandidate, DlcDiscovery
from ui.dialogs.atom_dlc_selection_dialog import AtomDlcSelectionDialog
from core.steamdb_scraper import ByparrManager


class TestAtomDlcAndByparr(unittest.TestCase):

    def setUp(self):
        self.settings = get_settings()
        self.orig_byparr_url = self.settings.value("byparr_url", "", type=str)
        self.orig_byparr_auth = self.settings.value("byparr_auth_header", "", type=str)
        self.orig_library_mode = self.settings.value("library_mode", None)
        self.settings.setValue("library_mode", True)

        self.cfg_path = get_user_config_path()
        self.created_cfg = False
        if not self.cfg_path.exists():
            self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
            self.cfg_path.write_text("Plugins: yes\nAdditionalApps: {}\nAdditionalDepots: {}\nDecryptionKeys: {}\nAppTokens: {}\n")
            self.created_cfg = True

    def tearDown(self):
        self.settings.setValue("byparr_url", self.orig_byparr_url)
        self.settings.setValue("byparr_auth_header", self.orig_byparr_auth)
        if self.orig_library_mode is None:
            self.settings.remove("library_mode")
        else:
            self.settings.setValue("library_mode", self.orig_library_mode)

        if self.created_cfg and self.cfg_path.exists():
            try:
                self.cfg_path.unlink()
            except Exception:
                pass

    def test_01_byparr_custom_configuration(self):
        """Verify Byparr custom service detection and header builder."""
        # Default state
        self.settings.setValue("byparr_url", "http://127.0.0.1:8191")
        self.assertFalse(ByparrManager.is_custom_service())

        # Custom service URL
        self.settings.setValue("byparr_url", "https://byparr.mycluster.internal:8443")
        self.assertTrue(ByparrManager.is_custom_service())
        self.assertTrue(ByparrManager.is_available())
        self.assertEqual(ByparrManager.get_service_url(), "https://byparr.mycluster.internal:8443")

        # Custom auth header - Bearer token
        self.settings.setValue("byparr_auth_header", "Bearer secret-token-123")
        self.assertEqual(ByparrManager.get_auth_header(), "Bearer secret-token-123")
        headers = ByparrManager.build_headers()
        self.assertEqual(headers.get("Authorization"), "Bearer secret-token-123")
        self.assertEqual(headers.get("Content-Type"), "application/json")

        # Custom auth header - Custom key:value header
        self.settings.setValue("byparr_auth_header", "X-Api-Key: custom-api-key-999")
        headers2 = ByparrManager.build_headers()
        self.assertEqual(headers2.get("X-Api-Key"), "custom-api-key-999")
        print("  [PASS] Byparr custom service and headers verified")

    def test_02_hubcap_retired_lettuce_registered(self):
        """hubcap.lua is retired (never deployed, archived on sight); lettuce.lua replaces bypass.lua."""
        manifest_path = SRC_DIR / "res" / "plugins" / "plugins_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertNotIn("hubcap.lua", manifest["plugins"])
        self.assertFalse((SRC_DIR / "res" / "plugins" / "hubcap.lua").exists())

        from utils.plugin_manager import BUILTIN_RETIRED_PLUGINS, FALLBACK_REQUIRED_PLUGINS, KATAMARI_FAMILY_PLUGINS
        self.assertNotIn("hubcap.lua", FALLBACK_REQUIRED_PLUGINS)
        self.assertIn("hubcap.lua", BUILTIN_RETIRED_PLUGINS)
        self.assertEqual(BUILTIN_RETIRED_PLUGINS["bypass.lua"], "lettuce.lua")
        self.assertIn("lettuce.lua", KATAMARI_FAMILY_PLUGINS)
        self.assertNotIn("bypass.lua", KATAMARI_FAMILY_PLUGINS)
        print("  [PASS] Hubcap retired, Lettuce registered")

    def test_03_atom_dlc_dialog_structure_and_filters(self):
        """Verify AtomDlcSelectionDialog sets up tables, unlocks owned items with warning, and hides bulk bars < 5."""
        base_appid = "123456"
        disc = DlcDiscovery(
            appid=base_appid,
            catalog={
                "123456": "Base Game",
                "100001": "DLC Adventure Pack",
                "100002": "DLC Character Pack",
                "100003": "DLC Expansion Pass",
            },
            depots=(
                DlcCandidate("200001", "100001", "DLC Adventure Content", 10000000, ("windows",)),
                DlcCandidate("200002", "100002", "DLC Character Content", 5000000, ("windows",)),
                DlcCandidate("200003", "100003", "DLC Expansion Content", 15000000, ("windows",)),
            ),
            sources=("steam_cmd",),
        )

        manifest_data = {
            "appid": base_appid,
            "game_name": "Test RPG Game",
            "depots": {
                "200001": {"name": "DLC Adventure Content", "dlcappid": "100001", "key": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"},
                "200002": {"name": "DLC Character Content", "dlcappid": "100002", "key": ""},
                "200003": {"name": "DLC Expansion Content", "dlcappid": "100003", "key": "aabbccddeeff00112233445566778899aabbccddeeff00112233445566778899"},
            },
            "missing_depots_from_hubcap": ["200002"],
            "missing_depots_info": {
                "200002": {"status": "key_pending", "tag": "[No Key]"}
            },
            "keys": {
                "200001": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                "200003": "aabbccddeeff00112233445566778899aabbccddeeff00112233445566778899",
            }
        }

        # Mock Steam ticket ownership to include 100001 as suspected Steam-owned
        with patch("ui.dialogs.atom_dlc_selection_dialog.get_owned_dlcs_from_steam", return_value={"100001"}):
            dlg = AtomDlcSelectionDialog(
                parent=None,
                app_id=base_appid,
                game_name="Test RPG Game",
                accent_color="#6c5ce7",
                discovery=disc,
                manifest_data=manifest_data,
            )

            # 1. Base appid (123456) MUST NOT be in apps table; owned DLC (100001) is present, tagged (Owned), and interactive
            app_ids_in_table = [dlg.apps_table.item(r, 0).text() for r in range(dlg.apps_table.rowCount())]
            self.assertNotIn("123456", app_ids_in_table)
            self.assertIn("100001", app_ids_in_table)
            self.assertIn("100002", app_ids_in_table)
            self.assertIn("100003", app_ids_in_table)
            self.assertEqual(len(app_ids_in_table), 3)

            # Owned DLC 100001 starts unchecked & interactive (not greyscaled), tagged (Owned)
            toggle_100001 = dlg.app_toggles["100001"]
            self.assertTrue(toggle_100001.isEnabled())
            self.assertFalse(toggle_100001.isGreyscaled())
            self.assertFalse(toggle_100001.isChecked())
            self.assertIn("(Owned)", dlg.apps_table.item(0, 1).text())
            self.assertTrue(dlg.apps_table.item(0, 1).font().italic())

            # Unowned DLC 100002 & 100003 must be enabled and not greyscaled
            toggle_100002 = dlg.app_toggles["100002"]
            self.assertTrue(toggle_100002.isEnabled())
            self.assertFalse(toggle_100002.isGreyscaled())

            # 2. Bulk bar should be hidden because count is < 5 (3 items)
            self.assertFalse(dlg.apps_bulk_bar.isVisible())

            # 3. Depots: 200001 belongs to owned DLC 100001 -> interactive, starts unchecked, tagged (Owned)
            # 200002 is missing key -> disabled with tag '[No Key]'
            # 200003 is valid -> enabled
            depot_ids_in_table = [dlg.depots_table.item(r, 0).text() for r in range(dlg.depots_table.rowCount())]
            self.assertIn("200001", depot_ids_in_table)
            self.assertIn("200002", depot_ids_in_table)
            self.assertIn("200003", depot_ids_in_table)

            toggle_200001 = dlg.depot_toggles["200001"]
            self.assertTrue(toggle_200001.isEnabled())
            self.assertFalse(toggle_200001.isGreyscaled())
            self.assertFalse(toggle_200001.isChecked())
            self.assertIn("(Owned)", dlg.depots_table.item(0, 1).text())
            self.assertTrue(dlg.depots_table.item(0, 1).font().italic())

            # Cancelling the warning leaves owned DLC and its depot unchecked
            with patch("ui.dialogs.atom_dlc_selection_dialog.confirm_steam_owned_override", return_value=False) as mock_cancel:
                toggle_100001.setChecked(True, animate=False)
                self.assertEqual(mock_cancel.call_count, 1)
                self.assertFalse(toggle_100001.isChecked())
                self.assertFalse(toggle_200001.isChecked())

            # Proceeding warns ONCE and cascades cleanly to owned depot 200001
            with patch("ui.dialogs.atom_dlc_selection_dialog.confirm_steam_owned_override", return_value=True) as mock_proceed:
                toggle_100001.setChecked(True, animate=False)
                self.assertEqual(mock_proceed.call_count, 1)
                self.assertTrue(toggle_100001.isChecked())
                self.assertTrue(toggle_200001.isChecked())

            # Toggling OFF never prompts
            with patch("ui.dialogs.atom_dlc_selection_dialog.confirm_steam_owned_override") as mock_off:
                toggle_100001.setChecked(False, animate=False)
                mock_off.assert_not_called()
                self.assertFalse(toggle_100001.isChecked())
                self.assertFalse(toggle_200001.isChecked())

            # 200002 toggle should be disabled (missing key)
            toggle_200002 = dlg.depot_toggles["200002"]
            self.assertFalse(toggle_200002.isEnabled())
            self.assertFalse(toggle_200002.isGreyscaled())

            # 200003 toggle should be enabled and checked
            toggle_200003 = dlg.depot_toggles["200003"]
            self.assertTrue(toggle_200003.isEnabled())
            self.assertTrue(toggle_200003.isChecked())
            self.assertFalse(toggle_200003.isGreyscaled())

            # Window dimensions match GameDetailsDialogV2
            self.assertEqual(dlg.width(), 620)
            self.assertEqual(dlg.height(), 500)

            print("  [PASS] AtomDlcSelectionDialog structure, owned DLC override warning, and cascade verified")

    def test_04_dlc_mode_memory_detection(self):
        """Verify _detect_configured_dlc_mode detects AT0-M vs ASSella vs unconfigured."""
        from ui.dialogs.library.actions import LibraryActionsMixin

        actions_obj = LibraryActionsMixin()

        # 1. Clean unconfigured game
        clean_appid = "9999999"
        mode = actions_obj._detect_configured_dlc_mode(clean_appid)
        self.assertIsNone(mode)

        # 2. AT0-M game in plugin_library
        atom_appid = "8888888"
        mock_plugin_lib = {
            atom_appid: {
                "name": "Mock AT0-M Game",
                "appid": atom_appid,
                "is_atom": True,
                "is_dlc_only": True,
                "dlc_appids": ["8888889"],
            }
        }
        with patch("utils.plugin_games.load_plugin_library", return_value=mock_plugin_lib):
            mode = actions_obj._detect_configured_dlc_mode(atom_appid)
            self.assertEqual(mode, "native")

        # 3. ACCELA game with .depot file
        accela_appid = "7777777"
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            depots_dir = Path(tmp_dir) / "depots"
            depots_dir.mkdir(parents=True, exist_ok=True)
            depot_file = depots_dir / f"{accela_appid}.depot"
            depot_file.write_text("dummy depot content")

            with patch("utils.plugin_games.load_plugin_library", return_value={}), \
                 patch("utils.yaml_config_manager.get_user_config_path", return_value=None), \
                 patch("utils.helpers.get_base_path", return_value=Path(tmp_dir)):
                mode = actions_obj._detect_configured_dlc_mode(accela_appid)
                self.assertEqual(mode, "assella")

        # 4. ACCELA game with is_dlc_only_mode setting
        setting_appid = "6666666"
        with patch("utils.plugin_games.load_plugin_library", return_value={}), \
             patch("utils.yaml_config_manager.get_user_config_path", return_value=None), \
             patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True):
            mode = actions_obj._detect_configured_dlc_mode(setting_appid)
            self.assertEqual(mode, "assella")

        # 5. ASSella config-only game. That path writes DlcData, which AT0-M
        #    also writes, so the mode recorded at configure time must decide it.
        class _RecordedAssellaSettings:
            def value(self, key, default=None, type=None):
                if key.startswith("dlc_mode_source/"):
                    return "assella"
                return default

        config_only_appid = "5555555"
        legacy_atom_appid = "4444444"
        with tempfile.TemporaryDirectory() as tmp_cfg_dir:
            cfg = Path(tmp_cfg_dir) / "config.yaml"
            cfg.write_text("DlcData:\n", encoding="utf-8")

            with patch("utils.plugin_games.load_plugin_library", return_value={}), \
                 patch("utils.helpers.get_base_path", return_value=Path(tmp_cfg_dir)), \
                 patch("utils.settings.get_settings", return_value=_RecordedAssellaSettings()), \
                 patch("utils.yaml_config_manager.get_user_config_path", return_value=cfg), \
                 patch("utils.yaml_config_manager.get_dlc_data", return_value={config_only_appid: {"1234": "DLC"}}), \
                 patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True):
                mode = actions_obj._detect_configured_dlc_mode(config_only_appid)
                self.assertEqual(mode, "assella", "recorded ASSella mode must beat DlcData")

            # 6. Legacy AT0-M DlcData with no recorded mode stays native.
            with patch("utils.plugin_games.load_plugin_library", return_value={}), \
                 patch("utils.helpers.get_base_path", return_value=Path(tmp_cfg_dir)), \
                 patch("utils.settings.get_settings", return_value=MagicMock(value=lambda *a, **k: "")), \
                 patch("utils.yaml_config_manager.get_user_config_path", return_value=cfg), \
                 patch("utils.yaml_config_manager.get_dlc_data", return_value={legacy_atom_appid: {"1234": "DLC"}}), \
                 patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False):
                mode = actions_obj._detect_configured_dlc_mode(legacy_atom_appid)
                self.assertEqual(mode, "native", "DlcData without a recorded ASSella mode stays AT0-M")

            # 7. Recorded AT0-M mode returns native even when is_dlc_only_mode is True.
            class _RecordedNativeSettings:
                def value(self, key, default=None, type=None):
                    if key.startswith("dlc_mode_source/"):
                        return "native"
                    return default

            native_appid = "3333333"
            with patch("utils.plugin_games.load_plugin_library", return_value={}), \
                 patch("utils.helpers.get_base_path", return_value=Path(tmp_cfg_dir)), \
                 patch("utils.settings.get_settings", return_value=_RecordedNativeSettings()), \
                 patch("utils.yaml_config_manager.get_user_config_path", return_value=None), \
                 patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True):
                mode = actions_obj._detect_configured_dlc_mode(native_appid)
                self.assertEqual(mode, "native", "recorded native mode must beat is_dlc_only_mode")

        print("  [PASS] DLC mode memory detection verified")

    def test_05_plugin_version_extraction_and_display(self):
        """Verify extract_plugin_version and get_plugin_version resolution."""
        from utils.plugin_manager import extract_plugin_version, get_plugin_version

        # 1. Version extraction from content
        lua_sb = """-- spacebunny.lua (1.8.2)
SpaceBunny = {
    VERSION = "1.8.2"
}
"""
        self.assertEqual(extract_plugin_version(lua_sb), "1.8.2")

        lua_lobster = """-- lobster.lua
Lobster = {
    VERSION = "1.2.0"
}
"""
        self.assertEqual(extract_plugin_version(lua_lobster), "1.2.0")

        # 2. Version resolution for standard plugins
        sb_ver = get_plugin_version("spacebunny.lua")
        self.assertIsNotNone(sb_ver)
        self.assertTrue(len(sb_ver) > 0)

        lob_ver = get_plugin_version("lobster.lua")
        self.assertIsNotNone(lob_ver)

        # 3. Redundant legacy plugin archiving (spacebunny1.5.lua -> .bak)
        import tempfile
        from utils.plugin_manager import archive_redundant_legacy_plugins
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir)
            sb15 = pdir / "spacebunny1.5.lua"
            sb15.write_text("-- legacy spacebunny 1.5")
            with patch("utils.plugin_manager.get_sls_plugins_dirs", return_value=[pdir]), \
                 patch("utils.plugin_manager.is_plugin_check_bypassed", return_value=False):
                archived = archive_redundant_legacy_plugins(auto_deploy_replacement=False)
                self.assertEqual(len(archived), 1)
                self.assertFalse(sb15.exists())
                self.assertTrue((pdir / "spacebunny1.5.lua.bak").exists())

        print(f"  [PASS] Plugin version resolution and legacy archiving verified (SpaceBunny: {sb_ver}, Lobster: {lob_ver})")

    def test_09_native_handoff_platform_check_runs_once(self):
        """The AT0-M handoff must not re-ask the platform mismatch question
        when the caller already answered it (fetchmanifest asks before handing off)."""
        import inspect
        from managers import task_manager as tm_mod

        sig = inspect.signature(tm_mod.TaskManager.start_native_steam_handoff)
        self.assertIn("platform_checked", sig.parameters)
        self.assertIs(sig.parameters["platform_checked"].default, False)

        body = inspect.getsource(tm_mod.TaskManager.start_native_steam_handoff)
        guard = body.index("if platform_checked:")
        check = body.index("check_native_steam_platform_mismatch(\n")
        self.assertLess(guard, check, "the guard must wrap the mismatch check")

        fm = (Path(__file__).resolve().parent.parent / "src/ui/dialogs/fetchmanifest.py").read_text()
        self.assertIn("platform_checked=True", fm, "fetchmanifest must declare its prompt authoritative")

    def test_06_platform_mismatch_and_dlc_badge(self):
        """Verify PlatformMismatchDialog styling/text and single DLC Only badge in GameListWidget."""
        from ui.dialogs.platform_mismatch_dialog import (
            PlatformMismatchDialog,
            ACTION_PROCEED,
        )
        from ui.dialogs.library.widgets import GameItemWidget

        # 1. PlatformMismatchDialog
        details = {
            "appid": "2686690",
            "game_name": "Suika Shapes",
            "linux_depots": ["2686693"],
            "windows_depots": ["2686691", "2686692"],
            "preferred_tool": "proton-cachyos-slr",
        }
        dlg = PlatformMismatchDialog(details=details)
        self.assertEqual(ACTION_PROCEED, 1)
        self.assertFalse(hasattr(dlg, "btn_force_proton"), "force-proton alias should be gone")
        self.assertEqual(dlg.btn_proceed.text(), "Proceed")

        # Find description label and verify text
        from PyQt6.QtWidgets import QLabel
        desc_labels = [w for w in dlg.findChildren(QLabel) if "only contains the Windows files" in w.text()]
        self.assertTrue(len(desc_labels) > 0, "Expected description text to mention the Windows-only package")
        desc_text = desc_labels[0].text()
        self.assertIn("select a compatibility tool (Proton)", desc_text)
        self.assertIn("ASSella does not change this for you.", desc_text)
        self.assertNotIn("will attempt to download", desc_text)
        self.assertNotIn("Force Proton", desc_text)

        # 2. GameItemWidget: single DLC badge
        game_data = {
            "appid": "1868140",
            "game_name": "DAVE THE DIVER",
            "size": 5760000000,
            "is_dlc_only": True,
        }
        widget = GameItemWidget(
            game_data=game_data,
            size_str="5.76 GB",
            accent_color="#E67E22",
            background_color="#111318",
        )
        # Ensure name_row does NOT have duplicate dlc_mode_badge
        self.assertIsNone(widget.dlc_mode_badge)
        # Ensure status_label on right displays [DLC Only]
        self.assertEqual(widget.status_label.text(), "[DLC Only]")

        print("  [PASS] PlatformMismatchDialog and single DLC badge verified")

    def test_07_steamdb_scraper_fast_path_and_dual_parser(self):
        """Verify SteamDBScraper fast-path race setup and dual patchnotes parser."""
        from core.steamdb_scraper import SteamDBScraper, verify_steamdb_status

        scraper = SteamDBScraper()
        self.assertTrue(hasattr(scraper, "fetch_via_fast_race"))
        self.assertTrue(hasattr(scraper, "fetch_via_byparr"))
        self.assertTrue(hasattr(scraper, "_parse_patchnotes_html"))

        # Test Parser 1: Dynamic Byparr HTML format
        mock_dynamic_html = """
        <html><body>
        <table>
            <tr><th>Date</th><th>Day</th><th>Time</th><th>Patch Title</th><th>BuildID</th></tr>
            <tr>
                <td>2026-10-25</td><td>Sun</td><td>12:00</td>
                <td>Major Update 2.0</td>
                <td><a href="/patchnotes/999888/">999888</a></td>
            </tr>
        </table>
        </body></html>
        """
        parsed_dynamic = scraper._parse_patchnotes_html(mock_dynamic_html)
        self.assertEqual(len(parsed_dynamic), 1)
        self.assertEqual(parsed_dynamic[0]["buildid"], "999888")
        self.assertEqual(parsed_dynamic[0]["title"], "Major Update 2.0")

        # Test Parser 2: Static fast-path HTML format
        mock_static_html = """
        <html><body>
        <table>
            <tr><th>Name</th><th>Description</th><th>Build ID</th><th>Time Built</th><th>Time Updated</th></tr>
            <tr>
                <td>public</td>
                <td>Public Release Branch</td>
                <td><a href="/patchnotes/888777/">888777</a></td>
                <td>2026-10-24</td>
                <td>24 October 2026 – 10:00:00 UTC</td>
            </tr>
        </table>
        </body></html>
        """
        parsed_static = scraper._parse_patchnotes_html(mock_static_html)
        self.assertEqual(len(parsed_static), 1)
        self.assertEqual(parsed_static[0]["buildid"], "888777")
        self.assertEqual(parsed_static[0]["title"], "public - Public Release Branch")

        # Test Parser 3: SteamDB XML RSS Feed
        mock_rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
            <channel>
                <title>Test Game - SteamDB RSS</title>
                <item>
                    <title>Test Game Update 1.5</title>
                    <link>https://steamdb.info/patchnotes/777666/?utm_source=RSS</link>
                    <guid isPermaLink="false">build#777666</guid>
                    <pubDate>Mon, 26 Oct 2026 15:30:00 +0000</pubDate>
                </item>
            </channel>
        </rss>
        """
        parsed_rss = scraper._parse_patchnotes_rss(mock_rss_xml)
        self.assertEqual(len(parsed_rss), 1)
        self.assertEqual(parsed_rss[0]["buildid"], "777666")
        self.assertEqual(parsed_rss[0]["title"], "Test Game Update 1.5")
        self.assertEqual(parsed_rss[0]["date"], "26 October 2026")
        self.assertEqual(parsed_rss[0]["day"], "Mon")
        self.assertEqual(parsed_rss[0]["time"], "15:30")

        # Test get_patchnotes tiered source tagging
        with patch.object(scraper, "fetch_rendered_html", return_value=mock_dynamic_html):
            results = scraper.get_patchnotes(999888, limit=10)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["_source"], "render_section")

        # Test verify_steamdb_status callable
        ok, provider = verify_steamdb_status(timeout_seconds=3)
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(provider, str)
        print(f"  [PASS] SteamDB fast-path and dual parser verified (Live status: ok={ok}, provider={provider})")

    def test_08_atom_manifest_fix_dialog_and_dlc_token_scope(self):
        """Verify AtomManifestFixDialog choices and DLC AppToken scoping."""
        from ui.dialogs.atom_manifest_fix_dialog import (
            AtomManifestFixDialog,
            ACTION_DELETE_ACF,
            ACTION_MARK_UPDATE,
            ACTION_CANCEL,
        )
        # 1. Dialog choices
        dlg = AtomManifestFixDialog(
            parent=None,
            game_name="DAVE THE DIVER",
            appid="1868140",
            acf_path="/tmp/fake/appmanifest_1868140.acf",
        )
        self.assertEqual(dlg.choice, ACTION_CANCEL)
        dlg._on_delete_acf()
        self.assertEqual(dlg.choice, ACTION_DELETE_ACF)
        dlg._on_mark_update()
        self.assertEqual(dlg.choice, ACTION_MARK_UPDATE)
        dlg.deleteLater()

        # 2. DLC AppToken scoping in register_plugin_game
        from utils.plugin_games import register_plugin_game, unregister_plugin_game
        from utils.yaml_config_manager import get_app_tokens, get_user_config_path

        test_base_aid = "9999990"
        test_dlc_aid = "9999991"
        test_dlc_depot = "9999992"
        test_unselected_dlc = "9999999"

        # Provide numeric tokens for base, selected DLC, selected DLC depot, and unselected DLC
        tokens_map = {
            test_base_aid: "999999012345678901",
            test_dlc_aid: "999999112345678902",
            test_dlc_depot: "999999212345678903",
            test_unselected_dlc: "999999912345678904",
        }

        try:
            ok = register_plugin_game(
                appid=test_base_aid,
                name="SYNTHETIC DLC TEST",
                depot_ids=[test_dlc_aid, test_dlc_depot],
                decryption_keys={
                    test_dlc_aid: "a" * 64,
                    test_dlc_depot: "b" * 64,
                },
                installdir="SyntheticGame",
                is_dlc_only=True,
                dlc_appids=[test_dlc_aid],
                app_tokens=tokens_map,
            )
            self.assertTrue(ok)

            cfg_path = get_user_config_path()
            cfg_tokens = get_app_tokens(cfg_path)
            # Base AppID token must NEVER enter AppTokens in DLC-only mode
            self.assertNotIn(test_base_aid, cfg_tokens, "CRITICAL: Base game token leaked into AppTokens in DLC-only mode!")
            # Unselected DLC token must not enter AppTokens
            self.assertNotIn(test_unselected_dlc, cfg_tokens, "Unselected DLC token found in AppTokens!")
            # Selected DLC token and selected depot token must be present
            self.assertEqual(cfg_tokens.get(test_dlc_aid), "999999112345678902")
            self.assertEqual(cfg_tokens.get(test_dlc_depot), "999999212345678903")
        finally:
            unregister_plugin_game(test_base_aid)
            # Guarantee test tokens are cleanly pruned
            from utils.yaml_config_manager import batch_config_edit
            with batch_config_edit(cfg_path) as ed:
                ed.remove_app_token(test_base_aid)
                ed.remove_app_token(test_dlc_aid)
                ed.remove_app_token(test_dlc_depot)
                ed.remove_app_token(test_unselected_dlc)

        print("  [PASS] AtomManifestFixDialog and DLC AppToken scoping verified")

    def test_11_platform_mismatch_qss_compat_check_and_add_only_guard(self):
        """Verify PlatformMismatchDialog QSS/sizing, compat_tool partial-cache merge, and add-only auto_install=False."""
        import io
        import zipfile
        from ui.dialogs.platform_mismatch_dialog import (
            PlatformMismatchDialog,
            ACTION_PROCEED,
        )
        from core.native_steam import compat_tool as ct

        details = {
            "appid": "5039370",
            "game_name": "SubSurvival: SSN-13 'Grendel'",
            "linux_depots": ["5039372"],
            "windows_depots": ["5039371"],
            "preferred_tool": "proton_experimental",
        }
        dlg = PlatformMismatchDialog(details=details)
        self.assertNotIn("{{", dlg.btn_assella.styleSheet())
        self.assertNotIn("{{", dlg.btn_cancel.styleSheet())
        self.assertTrue(hasattr(dlg, "themed_frame"))
        self.assertLessEqual(dlg.width(), 560)
        dlg.deleteLater()

        # compat_tool must tolerate config=None and resolve game_name from SteamCMD-shaped dict
        fake_info = {
            "game_name": "SubSurvival: SSN-13 'Grendel'",
            "depots": {
                "5039371": {"config": None, "oslist": "windows"},
                "5039372": {"config": {"oslist": "linux"}},
            },
        }
        with patch("sys.platform", "linux"), \
             patch.object(ct, "is_proton_forced", return_value=False), \
             patch("managers.db_manager.DatabaseManager.get_app_info", return_value=fake_info):
            mismatch, info = ct.check_native_steam_platform_mismatch("5039370", available_depots=["5039371"])
        self.assertTrue(mismatch)
        self.assertEqual(info["game_name"], "SubSurvival: SSN-13 'Grendel'")
        self.assertEqual(info["linux_depots"], ["5039372"])
        self.assertEqual(info["windows_depots"], ["5039371"])

        # Partial DepotKeyManager (only Windows key) must still check Hubcap bundle so a
        # Linux depot in the bundle suppresses a false mismatch dialog.
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_p = Path(tmpdir) / "bundle.zip"
            with zipfile.ZipFile(zip_p, "w") as zf:
                zf.writestr(
                    "5039370.lua",
                    'addappid(5039370)\n'
                    'addappid(5039371, 0, "' + ("a" * 64) + '")\n'
                    'addappid(5039372, 0, "' + ("b" * 64) + '")\n',
                )
            with patch("sys.platform", "linux"), \
                 patch.object(ct, "is_proton_forced", return_value=False), \
                 patch("managers.db_manager.DatabaseManager.get_app_info", return_value=fake_info), \
                 patch("utils.helpers.get_base_path", return_value=tmpdir), \
                 patch("managers.depot_key_manager.DepotKeyManager.get_keys_for_app", return_value={"5039371": "a" * 64}), \
                 patch("core.morrenus_api.get_selected_branch", return_value="public"), \
                 patch("core.morrenus_api.download_manifest", return_value=(str(zip_p), None)):
                mismatch_partial, _ = ct.check_native_steam_platform_mismatch("5039370")
            self.assertFalse(mismatch_partial)

        # Behavioral check: FetchManifestDialog._continue_native_steam_flow must pass auto_install=False
        # when PlatformMismatchDialog resolves to ACTION_PROCEED (even when start_mode == "immediate").
        from ui.dialogs.fetchmanifest import FetchManifestDialog
        fake_fm = MagicMock()
        fake_fm.accent_color = "#6c5ce7"
        fake_fm.settings = MagicMock()
        fake_fm.settings.value.side_effect = lambda key, default=None, **kw: {
            "at0m_start_download_action": "immediate",
        }.get(key, default)
        fake_fm.parent_window = MagicMock()
        fake_fm.parent_window.task_manager = MagicMock()
        fake_fm._loading_overlay = MagicMock()

        with patch("ui.dialogs.platform_mismatch_dialog.PlatformMismatchDialog") as mock_dlg_cls, \
             patch("managers.voices_manager.VoicesManager.get_instance") as mock_vm, \
             patch("core.steam_helpers.get_steam_libraries", return_value=["/tmp/steamlib"]), \
             patch("utils.library_choice.remembered_library", return_value="/tmp/steamlib"):
            mock_dlg_cls.return_value.get_action.return_value = ACTION_PROCEED
            mock_vm.return_value.get_recommendation.return_value = None
            FetchManifestDialog._continue_native_steam_flow(fake_fm, "5039370", "SubSurvival", True, details)

        fake_fm.parent_window.task_manager.start_native_steam_handoff.assert_called_once()
        call_kw = fake_fm.parent_window.task_manager.start_native_steam_handoff.call_args.kwargs
        self.assertIs(call_kw["auto_install"], False)
        self.assertIs(call_kw["platform_checked"], True)

        # Behavioral check: TaskManager._continue_start_download must call perform_steam_handoff(auto_install=False)
        from managers.task_manager import TaskManager
        fake_tm = MagicMock()
        fake_tm.is_processing = True
        fake_tm.is_cancelling = False
        fake_tm.main_window = MagicMock()
        fake_tm.game_data = {"appid": "5039370", "game_name": "SubSurvival"}
        fake_tm.settings = MagicMock()
        fake_tm.settings.value.return_value = True
        with patch("ui.dialogs.platform_mismatch_dialog.PlatformMismatchDialog") as mock_dlg_cls, \
             patch("core.steam_helpers.get_steam_libraries", return_value=["/tmp/steamlib"]), \
             patch("core.steam_helpers.is_path_in_steam_library", return_value=False), \
             patch("utils.paths.is_valid_download_directory", return_value=True), \
             patch("core.native_steam.native_steam_handoff.perform_steam_handoff", return_value=(True, "ok")) as mock_handoff:
            mock_dlg_cls.return_value.get_action.return_value = ACTION_PROCEED
            TaskManager._continue_start_download(
                fake_tm,
                dest_path="/tmp/steamlib",
                selected_depots=["5039371"],
                appid_str="5039370",
                game_title="SubSurvival",
                accent_c="#6c5ce7",
                use_native_steam=True,
                action_mode="immediate",
                is_mismatch=True,
                mismatch_details=details,
            )
        mock_handoff.assert_called_once()
        self.assertIs(mock_handoff.call_args.kwargs["auto_install"], False)
        print("  [PASS] PlatformMismatchDialog QSS, compat_tool partial-cache merge, and add-only guard verified")

    def test_12_async_continuations_are_guarded(self):
        """A failing continuation ends the job; a cancelled handoff installs nothing."""
        from managers.task_manager import TaskManager, _job_continuation

        class _FakeManager:
            _job_failed = False
            finished_calls = 0

            @_job_continuation
            def _continue_boom(self, **kwargs):
                raise RuntimeError("simulated continuation failure")

            @_job_continuation
            def _continue_ok(self, **kwargs):
                return kwargs.get("value")

            def job_finished(self):
                _FakeManager.finished_calls += 1

        fake = _FakeManager()
        self.assertIsNone(fake._continue_boom())
        self.assertTrue(fake._job_failed)
        self.assertEqual(_FakeManager.finished_calls, 1)
        self.assertEqual(fake._continue_ok(value=7), 7)
        self.assertEqual(_FakeManager.finished_calls, 1)

        # A cancelled job must not hand anything to Steam.
        cancelled = MagicMock()
        cancelled.is_cancelling = True
        with patch("ui.dialogs.platform_mismatch_dialog.PlatformMismatchDialog") as mock_dlg_cls, \
             patch("core.native_steam.native_steam_handoff.perform_steam_handoff") as mock_handoff:
            TaskManager._continue_native_steam_handoff(
                cancelled,
                app_id_str="5039370",
                name="SubSurvival",
                auto_install=True,
                library_path="/tmp/steamlib",
                pin_build=False,
                manifest_overrides=None,
                build_id="",
                is_mismatch=True,
                mismatch_details={},
            )
        mock_dlg_cls.assert_not_called()
        mock_handoff.assert_not_called()
        print("  [PASS] Async continuation failure/cancel guards verified")

    def test_13_duplicate_handoff_probe_is_ignored(self):
        """Double-clicking a handoff must not queue a second platform-mismatch prompt."""
        from managers.task_manager import TaskManager

        busy = MagicMock()
        busy._handoff_probe_in_flight = True
        with patch("managers.task_manager.TaskRunner") as mock_runner:
            TaskManager.start_native_steam_handoff(
                busy, app_id="5039370", game_name="SubSurvival", platform_checked=False
            )
        mock_runner.assert_not_called()
        busy._continue_native_steam_handoff.assert_not_called()

        free = MagicMock()
        free._handoff_probe_in_flight = False
        with patch("managers.task_manager.TaskRunner") as mock_runner:
            TaskManager.start_native_steam_handoff(
                free, app_id="5039370", game_name="SubSurvival", platform_checked=False
            )
        mock_runner.assert_called_once()
        self.assertTrue(free._handoff_probe_in_flight)
        free._continue_native_steam_handoff.assert_not_called()

        # platform_checked=True comes from FetchManifestDialog, which already asked;
        # it must never be blocked by a probe flag from an unrelated handoff.
        checked = MagicMock()
        checked._handoff_probe_in_flight = True
        TaskManager.start_native_steam_handoff(
            checked, app_id="5039370", game_name="SubSurvival", platform_checked=True
        )
        checked._continue_native_steam_handoff.assert_called_once()
        print("  [PASS] Duplicate handoff probe ignored, platform_checked bypass preserved")

    def test_14_cancel_during_probe_does_not_strand_the_job(self):
        """Cancelling while the platform probe runs must still close the job out."""
        from managers.task_manager import TaskManager

        tm = MagicMock()
        tm.is_processing = True
        tm.is_cancelling = True
        tm.job_finished = MagicMock()

        def _kwargs():
            return dict(
                dest_path="/tmp", selected_depots=["10"], appid_str="10",
                game_title="Game", accent_c="", use_native_steam=False,
                action_mode="immediate", is_mismatch=False, mismatch_details={},
            )

        TaskManager._continue_start_download(tm, **_kwargs())
        self.assertTrue(tm._job_failed)
        tm.job_finished.assert_called_once()

        # A job that already finished must not be closed twice (job_finished is not
        # idempotent: it would report a phantom terminal state).
        done = MagicMock()
        done.is_processing = False
        done.is_cancelling = True
        done.job_finished = MagicMock()
        TaskManager._continue_start_download(done, **_kwargs())
        done.job_finished.assert_not_called()

        # Not cancelled and still running: the normal path must be untouched.
        live = MagicMock()
        live.is_processing = True
        live.is_cancelling = False
        live.job_finished = MagicMock()
        TaskManager._continue_start_download(live, **_kwargs())
        live.job_finished.assert_not_called()
        print("  [PASS] Cancel during probe closes the job; no double/phantom finish")

    def test_15_workshop_stop_takes_down_the_whole_process_tree(self):
        """A Workshop cancel must not orphan DepotDownloader children."""
        import signal as _signal
        import subprocess as _sp
        import sys as _sys
        import time as _time

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        if DownloadWorkshopTask._process_tree is None:
            self.skipTest("psutil unavailable")

        def _alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False

        code = (
            "import subprocess,sys,time; "
            "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "print(c.pid, flush=True); time.sleep(60)"
        )
        proc = _sp.Popen([_sys.executable, "-c", code], stdout=_sp.PIPE, text=True)
        child_pid = 0
        try:
            # Wait for the child announcement without blocking forever.
            deadline = _time.time() + 20
            while _time.time() < deadline and proc.poll() is None:
                line = proc.stdout.readline()
                if line.strip().isdigit():
                    child_pid = int(line.strip())
                    break
            self.assertTrue(child_pid, "harness child process never started")

            task = DownloadWorkshopTask()
            task.process = proc
            # Pause the tree first: a SIGSTOPped downloader ignores nothing, it just
            # never runs its SIGTERM handler, which is the case that stranded children.
            os.kill(child_pid, _signal.SIGSTOP)
            os.kill(proc.pid, _signal.SIGSTOP)

            DownloadWorkshopTask.stop(task)
            try:
                proc.wait(timeout=10)
            except _sp.TimeoutExpired:
                self.fail("stop() left the downloader running")
            _time.sleep(0.7)
            self.assertFalse(_alive(child_pid), "Workshop cancel orphaned a child process")
        finally:
            if child_pid and _alive(child_pid):
                try:
                    os.kill(child_pid, _signal.SIGKILL)
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        print("  [PASS] Workshop cancel terminates the whole process tree")

if __name__ == "__main__":
    unittest.main()
