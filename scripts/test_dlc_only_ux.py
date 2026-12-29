#!/usr/bin/env python3
"""
scripts/test_dlc_only_ux.py
===========================
Verification test suite for DLC-Only mode UX improvements:
  1. Setting `at0m_default_dlc_action` persistence and combo data.
  2. `DownloadBackendDialog` mode="dlc" configuration and remember choice.
  3. `HighDlcPromptDialog` and `DlcSelectionChecklistDialog` threshold calculation and selection.
  4. Invariant checks for depot-less DLC registration:
     - Base AppID NEVER in AdditionalApps
     - <= 63 DLCs -> AdditionalApps
     - >= 64 DLCs -> DlcData
     - System inode preservation on config.yaml
  5. Depot Selection Dialog DLC mode:
     - Unowned DLC depots auto-selected
     - Steam-owned DLCs locked / greyscaled
     - Primary button text 'Register to AT0-M' when is_atom_mode=True
  6. `utils.game_modes.resolve_game_tier` classifies managed / DLC-only /
     catalogue from the record, not from the library tab or cached status.
  7. Steam-tab single-click chooser: destinations, frameless frame, routing
     through the existing DLC/manifest-provider path, and the click gestures.
  8. Game Details tier gating: ACCELA-only actions stay hidden/disabled on
     Steam-owned installs while DLC tools remain available.
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_DLC_UX_ROOT = tempfile.mkdtemp(prefix="dlc-only-ux-env-")
atexit.register(lambda: shutil.rmtree(_DLC_UX_ROOT, ignore_errors=True))
_DLC_UX_HOME = Path(_DLC_UX_ROOT) / "home"
(_DLC_UX_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_DLC_UX_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_DLC_UX_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_DLC_UX_HOME)
os.environ["XDG_DATA_HOME"] = str(_DLC_UX_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_DLC_UX_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_DLC_UX_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

# Ensure src/ is on PYTHONPATH
REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Create QApp for Qt widget tests (headless)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)

from utils.settings import get_settings
from utils.yaml_config_manager import (
    get_user_config_path,
    get_additional_apps,
    batch_config_edit,
)
from utils.yaml.dlc import get_dlc_data
from ui.dialogs.download_backend_dialog import (
    DownloadBackendDialog,
    BACKEND_NATIVE_STEAM,
    BACKEND_ASSELLA,
)
from ui.dialogs.dlc_selection_checklist_dialog import (
    HighDlcPromptDialog,
    DlcSelectionChecklistDialog,
)


class TestDLCOnlyUX(unittest.TestCase):

    def setUp(self):
        self.settings = get_settings()
        self.cfg_path = get_user_config_path()
        self.orig_cfg_content = self.cfg_path.read_text(encoding="utf-8") if self.cfg_path.exists() else None
        self.orig_inode = self.cfg_path.stat().st_ino if self.cfg_path.exists() else None
        self.orig_dlc_setting = self.settings.value("at0m_default_dlc_action", "ask", type=str)
        self.orig_library_mode = self.settings.value("library_mode", False, type=bool)
        self.settings.setValue("library_mode", True)
        self.cfg_was_created = False

        from unittest.mock import patch
        from core.steam_helpers import SteamEnv
        ratings = patch("core.ratings._enqueue_fetch")
        ratings.start()
        self.addCleanup(ratings.stop)
        self._sls_patcher = patch.object(SteamEnv, "sls_installed", return_value=True)
        self._sls_patcher.start()

        if not self.cfg_path.exists():
            self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
            minimal_config = (
                "Plugins: yes\n"
                "DisableFamilyShareLock: yes\n"
                "UseWhitelist: no\n"
                "AppIds:\n"
                "AdditionalApps:\n"
                "AdditionalDepots:\n"
                "DecryptionKeys:\n"
                "AppTokens:\n"
            )
            self.cfg_path.write_text(minimal_config, encoding="utf-8")
            self.cfg_was_created = True

        if self.orig_inode is None and self.cfg_path.exists():
            self.orig_inode = self.cfg_path.stat().st_ino

    def tearDown(self):
        # Stop SLS mock patcher
        if hasattr(self, "_sls_patcher"):
            self._sls_patcher.stop()

        # Restore settings
        self.settings.setValue("at0m_default_dlc_action", self.orig_dlc_setting)
        self.settings.setValue("library_mode", self.orig_library_mode)
        # Restore config.yaml
        if getattr(self, "cfg_was_created", False):
            self.cfg_path.unlink(missing_ok=True)
        elif self.orig_cfg_content is not None and self.cfg_path.exists():
            from utils.yaml.core import _atomic_write
            _atomic_write(self.cfg_path, self.orig_cfg_content)

    def test_01_dlc_action_settings_persistence(self):
        """Verify at0m_default_dlc_action values can be saved and read."""
        for val in ("ask", "native", "assella"):
            self.settings.setValue("at0m_default_dlc_action", val)
            read_back = self.settings.value("at0m_default_dlc_action", type=str)
            self.assertEqual(read_back, val, f"Expected {val}, got {read_back}")
        print("  [PASS] Setting at0m_default_dlc_action persistence verified")

    def test_02_download_backend_dialog_dlc_mode(self):
        """Verify DownloadBackendDialog mode='dlc' sets window title and saves at0m_default_dlc_action."""
        dlg = DownloadBackendDialog(
            app_id="582010",
            game_name="Monster Hunter: World",
            mode="dlc",
        )
        self.assertEqual(dlg.windowTitle(), "DLC Mode Selection")
        self.assertEqual(dlg.title_bar.title_label.text(), "DLC Setup Method")

        # Simulate choosing native steam and remembering
        dlg._selected_backend = BACKEND_NATIVE_STEAM
        dlg.remember_chk.setChecked(True)
        dlg._on_proceed()

        saved = self.settings.value("at0m_default_dlc_action", type=str)
        self.assertEqual(saved, "native", "Expected 'native' saved to at0m_default_dlc_action")
        print("  [PASS] DownloadBackendDialog mode='dlc' title and remember persistence verified")

    def test_03_high_dlc_prompt_and_checklist(self):
        """Verify HighDlcPromptDialog and DlcSelectionChecklistDialog logic."""
        # Mock catalog of 70 DLCs
        mock_catalog = {str(200000 + i): f"DLC Item {i}" for i in range(70)}
        mock_catalog["582010"] = "Base Game"  # Should be excluded

        # 1. High DLC Prompt
        prompt = HighDlcPromptDialog(
            app_id="582010",
            game_name="Monster Hunter: World",
            dlc_count=70,
        )
        self.assertEqual(prompt.dlc_count, 70)
        prompt._on_dlc_data_chosen()
        self.assertEqual(prompt.get_choice(), "dlc_data")

        # 2. Checklist Dialog
        chk = DlcSelectionChecklistDialog(
            app_id="582010",
            game_name="Monster Hunter: World",
            catalog=mock_catalog,
        )
        # Verify base AppID was excluded
        self.assertEqual(chk.list_widget.count(), 70)

        # Initially all are checked -> 70 DLCs >= 64 -> High-DLC Mode
        self.assertIn("High-DLC Mode", chk.badge_lbl.text())
        selected = chk.get_selected_dlcs()
        self.assertEqual(len(selected), 70)

        # Uncheck until 30 DLCs remain -> Standard Mode
        for i in range(30, 70):
            chk.list_widget.item(i).setCheckState(Qt.CheckState.Unchecked)
        self.assertIn("Standard Mode", chk.badge_lbl.text())
        selected_30 = chk.get_selected_dlcs()
        self.assertEqual(len(selected_30), 30)

        # Filter search
        chk._on_search_text_changed("DLC Item 5")
        visible_count = sum(1 for i in range(chk.list_widget.count()) if not chk.list_widget.item(i).isHidden())
        self.assertGreater(visible_count, 0)
        self.assertLess(visible_count, 70)
        print("  [PASS] HighDlcPromptDialog and DlcSelectionChecklistDialog verified")

    def test_04_depotless_registration_invariants(self):
        """Verify depotless DLC registration enforces invariants: base AppID NEVER in AdditionalApps, inode preserved."""
        test_appid = "999888"
        test_name = "Test DLC Game"
        
        # Test Case A: <= 63 DLCs -> AdditionalApps
        catalog_small = {
            "999889": "DLC Quest 1",
            "999890": "DLC Quest 2",
        }

        from ui.dialogs.library.actions import LibraryActionsMixin
        from unittest.mock import patch
        mixin = LibraryActionsMixin()

        with patch("ui.dialogs.themed_message_box.ThemedMessageBox.information", return_value=None), \
             patch("ui.dialogs.themed_message_box.ThemedMessageBox.critical", return_value=None):
            # Call _register_depotless_dlcs_to_atom with mode="additional_apps"
            res = mixin._register_depotless_dlcs_to_atom(
                appid=test_appid,
                name=test_name,
                dlc_dict=catalog_small,
                mode="additional_apps",
            )
            self.assertTrue(res)

            apps = get_additional_apps(self.cfg_path)
            self.assertNotIn(test_appid, apps, "CRITICAL: Base game AppID was found in AdditionalApps!")
            self.assertIn("999889", apps, "DLC AppID 999889 should be in AdditionalApps")
            self.assertIn("999890", apps, "DLC AppID 999890 should be in AdditionalApps")

            # Test Case B: >= 64 DLCs -> DlcData
            catalog_large = {str(900000 + i): f"Exp Pack {i}" for i in range(65)}
            res_large = mixin._register_depotless_dlcs_to_atom(
                appid=test_appid,
                name=test_name,
                dlc_dict=catalog_large,
                mode="dlc_data",
            )
            self.assertTrue(res_large)

            dlc_data = get_dlc_data(self.cfg_path, test_appid)
            self.assertEqual(len(dlc_data), 65)
            self.assertIn("900000", dlc_data)
            self.assertNotIn(test_appid, dlc_data, "Base AppID must NEVER be a DLC in DlcData")

        # Inode preservation check
        new_inode = self.cfg_path.stat().st_ino
        self.assertEqual(self.orig_inode, new_inode, "System inode was not preserved!")
        print("  [PASS] Invariants verified: Base AppID excluded, AdditionalApps (<64) and DlcData (>=64) correct, inode preserved")

    def test_05_depot_selection_dialog_dlc_mode_properties(self):
        """Verify DepotSelectionDialog in DLC mode: is_atom_mode sets button text to 'Register to AT0-M'."""
        from ui.dialogs.depot_selection.dialog import DepotSelectionDialog

        mock_depots = {
            "582011": {"desc": "MHW Base Content", "size": 1000},
            "582012": {"desc": "MHW DLC Content", "size": 500, "dlcappid": "582015"},
        }

        dlg = DepotSelectionDialog(
            app_id="582010",
            game_name="Monster Hunter: World",
            depots=mock_depots,
            header_url="",
            dlc_only_mode=True,
            is_atom_mode=True,
        )

        self.assertTrue(dlg._is_atom_mode)
        self.assertTrue(dlg._dlc_only_mode)
        self.assertTrue(dlg.download_btn.text().startswith("Register to AT0-M"))
        self.assertFalse(dlg.move_to_atom_btn.isVisible())
        print("  [PASS] DepotSelectionDialog DLC AT0-M button styling and mode verified")

    def test_06_game_tier_classification(self):
        """Tiers come from the record, not the library tab or a cached status."""
        from types import SimpleNamespace

        from utils.game_modes import (
            TIER_CATALOG,
            TIER_DLC_ONLY,
            TIER_MANAGED,
            resolve_game_tier,
        )

        assert resolve_game_tier(
            {"appid": "990001", "game_name": "Steam Game"}
        ) == TIER_CATALOG, "Plain Steam catalogue rows must be catalog tier"

        assert resolve_game_tier(
            {"appid": "990002", "game_name": "DLC Game", "is_atom": True, "is_dlc_only": True}
        ) == TIER_DLC_ONLY, "DLC-only must win over AT0-M flags (base game is Steam's)"

        assert resolve_game_tier(
            {"appid": "990003", "game_name": "Managed", "is_accela_install": True}
        ) == TIER_MANAGED, "ACCELA/ASSella installs stay managed"

        assert resolve_game_tier(
            {"appid": "990004", "game_name": "Atom", "is_atom": True}
        ) == TIER_MANAGED, "AT0-M installs stay managed"

        # Explicit is_dlc_only=False must win over a stale dlc_only_mode QSettings entry
        # (e.g. Two Point Museum 2185060 scanned as an unowned ACCELA install).
        from utils.settings import get_settings
        _s = get_settings()
        _s.setValue("dlc_only_mode/990006", True)
        try:
            assert resolve_game_tier(
                {"appid": "990006", "game_name": "Unowned ACCELA", "is_accela_install": True, "is_dlc_only": False}
            ) == TIER_MANAGED, "Explicit is_dlc_only=False must not fall back to stale QSettings"
        finally:
            _s.remove("dlc_only_mode/990006")

        # Scoped Verify/Update is allowed for ASSella DLC-only games with an install
        # folder and selected depots, but never for AT0-M/native DLC-only games.
        from ui.dialogs.game_details.info_tab import _can_verify_dlc_only
        install_dir = Path(_DLC_UX_ROOT) / "dlc_verify_dir"
        install_dir.mkdir(exist_ok=True)
        assella_dlc = SimpleNamespace(
            appid="990007",
            game_data={
                "appid": "990007",
                "is_dlc_only": True,
                "install_path": str(install_dir),
                "selected_depots": ["990071"],
            },
            settings=_s,
        )
        assert _can_verify_dlc_only(assella_dlc) is True
        # Real scanned records carry selected_depots_list, not selected_depots.
        assella_dlc_list = SimpleNamespace(
            appid="990008",
            game_data={
                "appid": "990008",
                "is_dlc_only": True,
                "install_path": str(install_dir),
                "selected_depots_list": ["990081"],
            },
            settings=_s,
        )
        assert _can_verify_dlc_only(assella_dlc_list) is True
        # QSettings depot selection alone must satisfy the gate (no .depot file).
        from utils.depot_selection_store import save_depot_selection
        save_depot_selection("990009", ["990091"], {"990091": {"desc": "DLC"}}, _s)
        try:
            assella_stored = SimpleNamespace(
                appid="990009",
                game_data={
                    "appid": "990009",
                    "is_dlc_only": True,
                    "install_path": str(install_dir),
                },
                settings=_s,
            )
            assert _can_verify_dlc_only(assella_stored) is True
        finally:
            _s.remove("depot_selection/990009")
        _s.setValue("dlc_mode_source/990007", "native")
        try:
            assert _can_verify_dlc_only(assella_dlc) is False
        finally:
            _s.remove("dlc_mode_source/990007")

        # Game Details opened without a library row (updates panel/terminal)
        # must still land on the catalog tier and not offer install/verify.
        class _Btn:
            enabled = True

            def setEnabled(self, value):
                self.enabled = value

            def setText(self, _text):
                pass

            def setToolTip(self, _tip):
                pass

            def setStyleSheet(self, _style):
                pass

        from ui.dialogs.game_details.info_tab import update_validate_button

        fake = SimpleNamespace(
            game_data={"appid": "990005", "game_name": "Unmanaged"},
            appid="990005",
            validate_btn=_Btn(),
            branch_combo=SimpleNamespace(),
        )
        update_validate_button(fake)
        assert fake.validate_btn.enabled is False, (
            "Verify/Install must be disabled for an unmanaged Steam game"
        )
        print("  [PASS] Catalog / DLC-only / managed tiers and verify gating verified")

    def test_07_steam_chooser_destinations(self):
        """Single-click popup exposes Details, DLCs, Store and SteamDB."""
        from ui.dialogs.library.steam_game_chooser import (
            CHOICE_DLC,
            CHOICE_DETAILS,
            CHOICE_FOLDER,
            CHOICE_MOVE,
            CHOICE_STEAMDB,
            CHOICE_STORE,
            SteamGameChooserDialog,
        )

        game = {"appid": "990010", "game_name": "Chooser Test"}
        dlg = SteamGameChooserDialog(
            None, game, accent_color="#a1c9fd", install_path="", is_dlc_only=False
        )
        try:
            assert set(dlg.buttons) == {
                CHOICE_DETAILS,
                CHOICE_DLC,
                CHOICE_STORE,
                CHOICE_STEAMDB,
            }, "Unmanaged Steam rows must offer Details/DLCs/Store/SteamDB"
            assert CHOICE_FOLDER not in dlg.buttons, "No folder button without a path"
            assert dlg.buttons[CHOICE_DLC].text() == "Download DLCs"
            assert bool(dlg.windowFlags() & Qt.WindowType.FramelessWindowHint), (
                "Chooser must use the themed frameless frame"
            )
            dlg._choose(CHOICE_STORE)
            assert dlg.choice == CHOICE_STORE
        finally:
            dlg.deleteLater()

        dlg2 = SteamGameChooserDialog(
            None,
            game,
            accent_color="#a1c9fd",
            install_path=str(REPO_ROOT),
            is_dlc_only=True,
        )
        try:
            assert CHOICE_FOLDER in dlg2.buttons, "Existing install path shows folder button"
            assert dlg2.buttons[CHOICE_DLC].text() == "Manage DLCs"
            assert CHOICE_MOVE not in dlg2.buttons, "Unmanaged rows must not offer a mode move"
        finally:
            dlg2.deleteLater()

        # Managed-by replaces the redundant DLC-Only sub-label, and the move
        # button points at the other mode.
        from PyQt6.QtWidgets import QLabel

        for managed_by, move_label in (
            ("Managed by ASSella", "Move to AT0-M"),
            ("Managed by AT0-M", "Move to ASSella"),
        ):
            dlg3 = SteamGameChooserDialog(
                None,
                game,
                accent_color="#a1c9fd",
                install_path=str(REPO_ROOT),
                is_dlc_only=True,
                managed_by=managed_by,
            )
            try:
                sub_text = next(lbl.text() for lbl in dlg3.findChildren(QLabel) if "AppID:" in lbl.text())
                assert sub_text == f"AppID: 990010 • Steam Library • {managed_by}", sub_text
                assert "DLC-Only" not in sub_text
                assert CHOICE_MOVE in dlg3.buttons, "Managed rows must offer a mode move"
                assert dlg3.buttons[CHOICE_MOVE].text() == move_label
                assert CHOICE_FOLDER in dlg3.buttons, "Folder button keeps working alongside move"
            finally:
                dlg3.deleteLater()
        print("  [PASS] Steam chooser destinations and frameless styling verified")

    def test_08_steam_chooser_routing(self):
        """Every chooser choice dispatches through an existing library path."""
        from types import SimpleNamespace
        from unittest.mock import patch

        from PyQt6.QtGui import QDesktopServices

        from ui.dialogs.library import actions as actions_mod
        from ui.dialogs.library.steam_game_chooser import (
            CHOICE_DETAILS,
            CHOICE_DLC,
            CHOICE_FOLDER,
            CHOICE_MOVE,
            CHOICE_STEAMDB,
            CHOICE_STORE,
        )

        calls = []
        host = SimpleNamespace(
            _dialog_open=False,
            _closing=False,
            _active_tab="steam",
            accent_color="#a1c9fd",
            _detect_configured_dlc_mode=lambda appid, discovery=None: "assella",
            _show_game_details_dialog=lambda g: calls.append(("details", g["appid"])),
            _handle_steam_tab_game_clicked=lambda g: calls.append(("dlc", g["appid"])),
            _open_folder=lambda p: calls.append(("folder", p)),
        )
        game = {"appid": "990020", "game_name": "Route Test", "install_path": str(REPO_ROOT)}

        chooser_cls = __import__(
            "ui.dialogs.library.steam_game_chooser", fromlist=["SteamGameChooserDialog"]
        ).SteamGameChooserDialog

        for choice in (CHOICE_DETAILS, CHOICE_DLC, CHOICE_FOLDER):
            calls.clear()
            with patch.object(chooser_cls, "ask", return_value=choice):
                actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, dict(game))
            assert len(calls) == 1, f"{choice} must dispatch exactly once (got {calls})"

        assert calls[0][0] == "folder"
        assert host._dialog_open is False, "Dialog guard must be released afterwards"

        assert calls[0][1] == str(REPO_ROOT)

        calls.clear()
        with patch.object(chooser_cls, "ask", return_value=CHOICE_DETAILS):
            actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, dict(game))
        assert calls == [("details", "990020")], f"Details must open once (got {calls})"

        calls.clear()
        with patch.object(chooser_cls, "ask", return_value=CHOICE_DLC):
            actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, dict(game))
        assert calls == [("dlc", "990020")], f"DLC setup must open once (got {calls})"

        # Move: flipped recorded source, then the normal DLC flow re-detects it.
        for detected, target in (("assella", "native"), ("native", "assella")):
            calls.clear()
            host._detect_configured_dlc_mode = (
                lambda appid, discovery=None, _d=detected: _d
            )
            move_appid = "990021"
            get_settings().remove(f"dlc_mode_source/{move_appid}")
            with patch.object(chooser_cls, "ask", return_value=CHOICE_MOVE) as ask:
                actions_mod.LibraryActionsMixin._show_steam_game_chooser(
                    host, {"appid": move_appid, "game_name": "Move Test"}
                )
            assert calls == [("dlc", move_appid)], f"Move must rerun the DLC flow (got {calls})"
            assert ask.call_args.kwargs["managed_by"] == (
                "Managed by ASSella" if detected == "assella" else "Managed by AT0-M"
            ), f"managed_by must come from detection (got {ask.call_args})"
            recorded = get_settings().value(f"dlc_mode_source/{move_appid}", "", type=str)
            assert recorded == target, f"Move to {target} must record that source (got {recorded!r})"
        host._detect_configured_dlc_mode = lambda appid, discovery=None: "assella"

        opened = []
        with patch.object(QDesktopServices, "openUrl", side_effect=lambda u: opened.append(u.toString())):
            for choice, needle in ((CHOICE_STORE, "store.steampowered.com"), (CHOICE_STEAMDB, "steamdb.info")):
                opened.clear()
                with patch.object(chooser_cls, "ask", return_value=choice):
                    actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, dict(game))
                assert len(opened) == 1 and needle in opened[0] and "990020" in opened[0], (
                    f"{choice} must open {needle} for the row's AppID (got {opened})"
                )

        # No AppID / unknown rows never open a popup.
        with patch.object(chooser_cls, "ask") as ask:
            actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, {"appid": "0"})
            actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, {})
            assert not ask.called

        # The gesture itself: one click opens the chooser; double-click is a
        # no-op so a Steam row never has two different single-destination paths.
        from PyQt6.QtCore import Qt as _Qt
        from PyQt6.QtWidgets import QListWidgetItem

        item = QListWidgetItem("Route Test")
        item.setData(_Qt.ItemDataRole.UserRole, dict(game))

        host._refreshing = False
        host._select_mode = False
        host._batch_mode = False
        host._show_steam_game_chooser = (
            lambda gd: actions_mod.LibraryActionsMixin._show_steam_game_chooser(host, gd)
        )
        calls.clear()
        with patch.object(chooser_cls, "ask", return_value=None) as ask:
            actions_mod.LibraryActionsMixin._on_item_selected(host, item)
            assert ask.called, "One click on a Steam row must open the chooser"
            assert not calls, "One click must not jump straight to a destination"
            assert host._dialog_open is False

            ask.reset_mock()
            actions_mod.LibraryActionsMixin._on_item_double_clicked(host, item)
            assert not ask.called, "Double-click must not open a second, different action"
            assert not calls
        print("  [PASS] Steam chooser routing, guard release, URLs and click gestures verified")

    def test_09_game_details_tier_ui(self):
        """Game Details must not expose ACCELA-only actions on Steam-owned installs."""
        from ui.dialogs.gamelibrary_v2 import GameDetailsDialogV2

        cases = [
            (
                "catalog",
                {"appid": "991100", "game_name": "Catalog", "is_installed": True},
            ),
            (
                "dlc_only",
                {"appid": "991101", "game_name": "Dlc", "is_dlc_only": True, "is_installed": True},
            ),
            (
                "managed",
                {
                    "appid": "991102",
                    "game_name": "Managed",
                    "is_accela_install": True,
                    "accela_marker_path": str(REPO_ROOT),
                    "is_installed": True,
                },
            ),
        ]

        for expected, game in cases:
            dlg = GameDetailsDialogV2(None, dict(game))
            try:
                assert dlg._game_tier == expected, (
                    f"tier for {expected} resolved to {dlg._game_tier}"
                )
                dlg.branches_loaded.emit({"public": {"buildid": "111"}})
                assert dlg.branch_combo.isHidden(), "Single branch must stay hidden"
                dlg.branches_loaded.emit({"public": {"buildid": "111"}, "beta": {"buildid": "222"}})
                assert dlg.branch_combo.count() == 2
                if expected == "managed":
                    assert not dlg.validate_btn.isHidden(), "Verify must stay visible"
                    assert not dlg.branch_combo.isHidden(), "Branch must stay visible"
                    assert dlg.move_to_vapor_btn.isEnabled()
                else:
                    assert dlg.validate_btn.isHidden(), "Verify must be hidden"
                    assert dlg.branch_combo.isHidden(), "Branch must be hidden"
                    assert not dlg.move_to_vapor_btn.isEnabled()
                    assert not dlg.remove_from_vapor_btn.isEnabled()
                    assert not dlg.uninstall_tile.isEnabled(), "Uninstall must be disabled"
                    assert not dlg.sls_tile.isEnabled()
                    dlg._switch_tab(dict(dlg._pages_info)["Tools"])
                    assert not dlg.b_steamless_aio.isEnabled()
            finally:
                dlg.close()
                dlg.deleteLater()

        # ASSella DLC-only with selected depots exposes scoped Verify/Update;
        # the AT0-M/native source keeps them hidden behind the Steam pill.
        dlc_dir = Path(_DLC_UX_ROOT) / "dlc_details_dir"
        dlc_dir.mkdir(exist_ok=True)
        base_dlc = {
            "appid": "991110",
            "game_name": "DLC Scoped",
            "is_dlc_only": True,
            "is_installed": True,
            "install_path": str(dlc_dir),
            "selected_depots_list": ["9911101"],
        }
        dlg = GameDetailsDialogV2(None, dict(base_dlc))
        try:
            dlg.branches_loaded.emit({"public": {"buildid": "111"}})
            assert not dlg.validate_btn.isHidden(), "ASSella DLC-only Verify must be visible"
            assert not dlg.check_updates_btn.isHidden(), "ASSella DLC-only Check Updates must be visible"
            assert dlg.validate_btn.isEnabled(), "ASSella DLC-only Verify must be enabled"
            assert dlg.check_updates_btn.isEnabled(), "ASSella DLC-only Check Updates must be enabled"
        finally:
            dlg.close()
            dlg.deleteLater()

        native_dlc = dict(base_dlc, appid="991111", is_atom=True, source="at0-m")
        get_settings().setValue("dlc_mode_source/991111", "native")
        try:
            dlg = GameDetailsDialogV2(None, native_dlc)
            try:
                assert dlg.validate_btn.isHidden(), "Native DLC-only Verify must stay hidden"
                assert dlg.check_updates_btn.isHidden(), "Native DLC-only Check Updates must stay hidden"
            finally:
                dlg.close()
                dlg.deleteLater()
        finally:
            get_settings().remove("dlc_mode_source/991111")
        print("  [PASS] Game Details gating verified for catalog, DLC-only and managed")

    def test_10_dlc_only_content_dialog_locked_storage_and_atom_button_hidden(self):
        """ASSella DLC-only mode routes to ContentDepotSelectionDialog, locks storage, keeps inject, hides Move to AT0-M."""
        from unittest.mock import patch
        from ui.dialogs.depot_selection.content_dialog import ContentDepotSelectionDialog
        from ui.dialogs.depot_selection.dialog import DepotSelectionDialog
        from utils.settings import get_settings

        lib_dir = Path(_DLC_UX_ROOT) / "SteamLibrary"
        (lib_dir / "steamapps" / "common" / "Escape Simulator").mkdir(parents=True, exist_ok=True)
        get_settings().setValue("use_classic_depot_selector", False)

        mock_depots = {
            "1435791": {"desc": "Escape Simulator Base", "size": 10_000_000, "oslist": "windows"},
            "2644871": {"desc": "[DLC 2644870] Portal DLC", "dlcappid": "2644870", "size": 5_000_000},
        }
        with patch("utils.paths.is_valid_download_directory", return_value=True):
            dlg = DepotSelectionDialog(
                app_id="1435790",
                game_name="Escape Simulator",
                depots=mock_depots,
                header_url="",
                library_path=str(lib_dir),
                show_storage=True,
                lock_storage=True,
                dlc_only_mode=True,
                lock_dlc_only=True,
                dlc_catalog={"2644870": "Portal DLC", "999999": "Depotless DLC"},
            )
            try:
                self.assertIsInstance(dlg, ContentDepotSelectionDialog)
                self.assertEqual(dlg.get_selected_storage(), os.path.realpath(str(lib_dir)))
                self.assertIsNotNone(getattr(dlg, "_locked_storage_btn", None))
                self.assertFalse(dlg._locked_storage_btn.isEnabled())
                self.assertFalse(dlg.inject_btn.isHidden())
                self.assertTrue(dlg.move_to_atom_btn.isHidden())
                self.assertFalse(hasattr(dlg, "_drive_combo"))
            finally:
                if hasattr(dlg, "_refresh_timer"):
                    dlg._refresh_timer.stop()
                dlg.close()
                dlg.deleteLater()

            # When lock_dlc_only=False (not ASSella-selected chooser flow), Move to AT0-M stays visible.
            dlg_unlocked = DepotSelectionDialog(
                app_id="1435790",
                game_name="Escape Simulator",
                depots=mock_depots,
                header_url="",
                library_path=str(lib_dir),
                show_storage=True,
                lock_storage=True,
                dlc_only_mode=True,
                lock_dlc_only=False,
                dlc_catalog={"2644870": "Portal DLC"},
            )
            try:
                self.assertIsInstance(dlg_unlocked, ContentDepotSelectionDialog)
                self.assertFalse(dlg_unlocked.move_to_atom_btn.isHidden())
            finally:
                if hasattr(dlg_unlocked, "_refresh_timer"):
                    dlg_unlocked._refresh_timer.stop()
                dlg_unlocked.close()
                dlg_unlocked.deleteLater()

    def test_11_classic_dlc_only_locked_storage_sets_path(self):
        """Classic DepotSelectionDialog in locked DLC-only mode must resolve selected_storage_path and hide Move to AT0-M."""
        from unittest.mock import patch
        from ui.dialogs.depot_selection.content_dialog import ContentDepotSelectionDialog
        from ui.dialogs.depot_selection.dialog import DepotSelectionDialog
        from utils.settings import get_settings

        lib_dir = Path(_DLC_UX_ROOT) / "ClassicSteamLib"
        (lib_dir / "steamapps" / "common" / "Escape Simulator").mkdir(parents=True, exist_ok=True)
        get_settings().setValue("use_classic_depot_selector", True)
        try:
            mock_depots = {
                "1435791": {"desc": "Escape Simulator Base", "size": 10_000_000, "oslist": "windows"},
                "2644871": {"desc": "[DLC 2644870] Portal DLC", "dlcappid": "2644870", "size": 5_000_000},
            }
            with patch("utils.paths.is_valid_download_directory", return_value=True):
                dlg = DepotSelectionDialog(
                    app_id="1435790",
                    game_name="Escape Simulator",
                    depots=mock_depots,
                    header_url="",
                    library_path=str(lib_dir),
                    show_storage=True,
                    lock_storage=True,
                    dlc_only_mode=True,
                    lock_dlc_only=True,
                    dlc_catalog={"2644870": "Portal DLC"},
                )
                try:
                    self.assertNotIsInstance(dlg, ContentDepotSelectionDialog)
                    self.assertEqual(dlg.get_selected_storage(), os.path.realpath(str(lib_dir)))
                    self.assertFalse(dlg.inject_btn.isHidden())
                    self.assertTrue(dlg.move_to_atom_btn.isHidden())
                finally:
                    dlg.close()
                    dlg.deleteLater()
        finally:
            get_settings().setValue("use_classic_depot_selector", False)


    def test_12_dlc_mode_detection_order(self):
        """Recorded source + ASSella evidence outrank shared DlcData writes.

        Regression: Escape Simulator (1435790) had dlc_only_mode=True and
        DlcData (written by its own ASSella download) with no recorded
        source and no .depot, and was misdetected as native.
        """
        from unittest.mock import patch

        from ui.dialogs.library.actions import LibraryActionsMixin

        mixin = LibraryActionsMixin()

        class _Settings:
            def __init__(self, source=""):
                self._source = source

            def value(self, key, default=None, type=None):
                if key.startswith("dlc_mode_source/"):
                    return self._source
                return default

        def detect(appid, *, source="", is_dlc_only=False, plugin_lib=None, has_dlc_data=False):
            patches = [
                patch("utils.helpers.get_base_path", return_value=Path(_DLC_UX_ROOT)),
                patch("utils.settings.get_settings", return_value=_Settings(source)),
                patch("utils.dlc_helpers.is_dlc_only_mode", return_value=is_dlc_only),
                patch("utils.plugin_games.load_plugin_library", return_value=plugin_lib or {}),
                patch("utils.yaml_config_manager.get_user_config_path", return_value=self.cfg_path),
                patch(
                    "utils.yaml_config_manager.get_dlc_data",
                    return_value={appid: {"1": "DLC"}} if has_dlc_data else {},
                ),
            ]
            for p in patches:
                p.start()
            try:
                return mixin._detect_configured_dlc_mode(appid)
            finally:
                for p in patches:
                    p.stop()

        # Escape regression: DlcData + dlc_only_mode, no recorded source -> assella.
        assert detect("1435790", is_dlc_only=True, has_dlc_data=True) == "assella"

        # Recorded source wins over DlcData in both directions.
        assert detect("1435790", source="assella", has_dlc_data=True) == "assella"
        assert detect("1435790", source="native", is_dlc_only=True, has_dlc_data=True) == "native"

        # Plugin bookkeeping without explicit is_atom is not native evidence.
        plugin_lib = {"1435790": {"is_dlc_only": True, "dlc_appids": ["2644870"]}}
        assert detect("1435790", plugin_lib=plugin_lib) is None
        assert detect(
            "1435790", plugin_lib={"1435790": {"is_atom": True, **plugin_lib["1435790"]}}
        ) == "native"
        print("  [PASS] DLC mode detection order (Escape regression) verified")

    def test_13_explicit_dlc_flag_precedence(self):
        """explicit_dlc_only_flag: any-True wins, explicit False blocks settings."""
        from unittest.mock import patch

        from utils.game_modes import TIER_DLC_ONLY, explicit_dlc_only_flag, resolve_game_tier

        assert explicit_dlc_only_flag({}) is None
        assert explicit_dlc_only_flag({"is_dlc_only": False}) is False
        # Transient force-on override beats a persisted False (manual DLC enable).
        assert explicit_dlc_only_flag({"is_dlc_only": False, "_dlc_only": True}) is True
        assert explicit_dlc_only_flag({"is_dlc_only": True, "_dlc_only": False}) is True
        assert explicit_dlc_only_flag({"dlc_only": True}) is True

        with patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True):
            # Explicit False must not be resurrected by the settings fallback.
            assert resolve_game_tier({"appid": "123", "is_dlc_only": False}) != TIER_DLC_ONLY
            assert resolve_game_tier({"appid": "123", "_dlc_only": True}) == TIER_DLC_ONLY
            # No explicit flag at all: settings fallback still applies.
            assert resolve_game_tier({"appid": "123"}) == TIER_DLC_ONLY
        print("  [PASS] explicit DLC flag precedence verified")


if __name__ == "__main__":
    suite = unittest.TestLoader().loadTestsFromTestCase(TestDLCOnlyUX)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
