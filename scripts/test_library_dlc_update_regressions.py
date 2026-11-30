#!/usr/bin/env python3
"""Regression tests for update context, DLC routing, and locked storage."""
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt6.QtCore import Qt
from ui.dialogs.library.actions import LibraryActionsMixin
from ui.dialogs.storage_lock import resolve_locked_target


class TestLibraryRegressions(unittest.TestCase):
    def test_smart_update_preserves_context_and_queues_download(self):
        host = MagicMock()
        host._smart_runners = {}
        host._smart_key_retry_apps = set()
        original = {"appid": "42", "update_status": "update_available",
                    "install_path": "/library/steamapps/common/game", "game_name": "Old"}
        assembled = {"appid": "42", "game_name": "Live", "zip_path": "/manifest.zip",
                     "_smart_update": True}
        with patch("core.tasks.smart_update_task.SmartUpdateTask") as task_cls, \
             patch("utils.main_thread.post_to_main_thread", side_effect=lambda f, *a: f(*a)):
            task = task_cls.return_value
            LibraryActionsMixin._handle_smart_update(host, "42", "Game", original, None, branch="public")
            callback = task.finished.connect.call_args.args[0]
            callback(assembled)
        path, merged, dialog = host._submit_job.call_args.args
        self.assertEqual(merged["install_path"], original["install_path"])
        self.assertEqual(merged["game_name"], "Live")
        host._active_fetches = set()
        host.main_window = MagicMock()
        LibraryActionsMixin._on_zip_parse_complete(host, merged, path, merged, dialog)
        metadata = host.main_window.job_queue.add_job.call_args.args[1]
        self.assertEqual(metadata["job_type"], "download")
        self.assertEqual(metadata["install_path"], original["install_path"])

    def test_manifest_only_verify_uses_installed_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "depots").mkdir()
            (root / "depots" / "42.depot").write_text("10: 100\n", encoding="utf-8")
            install = root / "steamapps" / "common" / "Test Game"
            install.mkdir(parents=True)
            bundle = root / "accela_fetch_42.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")

            host = MagicMock()
            host._active_fetches = set()
            host.main_window = MagicMock()
            game = {
                "appid": "42",
                "game_name": "Test Game",
                "install_path": str(install),
                "_is_verify": True,
                "_operation": "verify",
                "_verify_target_gids": {"10": "100"},
                "update_status": "update_available",
            }
            parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
            with patch("utils.helpers.get_base_path", return_value=root), \
                 patch("utils.paths.is_valid_download_directory", return_value=True), \
                 patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

            warning.assert_not_called()
            host.main_window.job_queue.add_job.assert_called_once()
            metadata = host.main_window.job_queue.add_job.call_args.args[1]
            self.assertEqual(metadata["selected_depots_list"], ["10"])
            self.assertEqual(metadata["manifest_overrides"], {"10": "100"})
            self.assertEqual(metadata["job_type"], "verify")
            self.assertEqual(metadata["library_path"], os.path.realpath(root))

    def test_manifest_only_verify_fails_without_installed_location(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = root / "accela_fetch_42.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")

            host = MagicMock()
            host._active_fetches = set()
            host.main_window = MagicMock()
            game = {
                "appid": "42",
                "game_name": "Test Game",
                "_is_verify": True,
                "_operation": "verify",
                "_verify_target_gids": {"10": "100"},
            }
            parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "Verify Failed")
            self.assertIn("installed game location", warning.call_args.args[2])
            host._cancel_verify_fetch.assert_called_once()
            host.main_window.job_queue.add_job.assert_not_called()

    def test_verify_without_targets_fails_closed(self):
        host = MagicMock()
        host._active_fetches = set()
        host.main_window = MagicMock()
        game = {"appid": "42", "game_name": "Test Game", "_operation": "verify"}
        parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / "bundle.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "Verify Failed")
        host._cancel_verify_fetch.assert_called_once()
        host.main_window.job_queue.add_job.assert_not_called()

    def test_pending_download_routes_only_recorded_dlc_games(self):
        for dlc in (False, True):
            with self.subTest(dlc=dlc), \
                 patch("ui.dialogs.assella_pending_dialog.AssellaPendingDialog") as cls, \
                 patch("utils.dlc_helpers.is_dlc_only_mode", return_value=dlc):
                host = MagicMock()
                dlg = cls.return_value
                dlg.removed = False
                dlg.download_requested = True
                game = {"appid": "42"}
                LibraryActionsMixin._show_pending_assella_dialog(host, game)
                (host._handle_steam_tab_game_clicked if dlc else host._fetch_game_manifest).assert_called_once_with(game)
                (host._fetch_game_manifest if dlc else host._handle_steam_tab_game_clicked).assert_not_called()

    def test_installed_dlc_click_keeps_game_details_access(self):
        host = MagicMock()
        host._refreshing = host._select_mode = host._dialog_open = False
        host._active_tab = "library"
        game = {"appid": "42"}
        item = MagicMock()
        item.data.return_value = game
        with patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True), \
             patch("ui.dialogs.library.actions.QTimer.singleShot"):
            LibraryActionsMixin._on_item_selected(host, item)
        item.data.assert_called_once_with(Qt.ItemDataRole.UserRole)
        host._show_game_details_dialog.assert_called_once_with(game)
        host._handle_steam_tab_game_clicked.assert_not_called()

    def test_pinned_verify_does_not_fall_back_to_branch_bundle(self):
        host = MagicMock()
        host._active_fetches = set()
        host.settings.value.return_value = True
        with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
            LibraryActionsMixin._fetch_game_manifest(host, {"appid": "42"}, branch="public", is_verify=True)
        warning.assert_called_once()
        host._submit_job.assert_not_called()
        host._start_verify_session.assert_not_called()
        self.assertNotIn("42", host._active_fetches)

    def test_locked_dialogs_reject_missing_install_location(self):
        from ui.dialogs.modern_depot_selection import ModernDepotSelectionDialog

        host = MagicMock()
        host.show_storage = host.lock_storage = True
        host.selected_storage_path = None
        with patch("ui.dialogs.modern_depot_selection.ThemedMessageBox.warning") as warning:
            ModernDepotSelectionDialog.accept(host)
        self.assertEqual(warning.call_args.args[1], "Install Location Unavailable")

    def test_locked_target_uses_install_path_and_never_guesses(self):
        with tempfile.TemporaryDirectory() as root:
            install = Path(root) / "steamapps" / "common" / "Game"
            install.mkdir(parents=True)
            with patch("utils.paths.is_valid_download_directory", return_value=True):
                self.assertEqual(resolve_locked_target(None, "42", str(install), ["/wrong"], True), os.path.realpath(root))
            parent = MagicMock()
            parent.game_manager.get_game.return_value = {"install_path": str(install)}
            with patch("utils.paths.is_valid_download_directory", return_value=True):
                self.assertEqual(resolve_locked_target(parent, "42", None, ["/wrong"], True), os.path.realpath(root))
            self.assertIsNone(resolve_locked_target(None, "42", None, ["/wrong"], True))
            self.assertIsNone(resolve_locked_target(None, "42", str(install), [], False))

    def test_locked_target_rejects_conflicting_or_unavailable_manager_path(self):
        parent = MagicMock()
        parent.game_manager.get_game.return_value = {"library_path": "/managed"}
        with patch("utils.paths.is_valid_download_directory", return_value=True):
            self.assertIsNone(resolve_locked_target(parent, "42", "/other", [], True))
        with patch("utils.paths.is_valid_download_directory", side_effect=lambda path: path != "/managed"):
            self.assertIsNone(resolve_locked_target(parent, "42", "/other", [], True))


if __name__ == "__main__":
    unittest.main()
