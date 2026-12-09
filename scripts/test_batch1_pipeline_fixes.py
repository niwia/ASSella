"""Regression tests for Batch 1 pipeline, DLC-only, handoff, and cancel fixes."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


class TestBatch1PipelineFixes(unittest.TestCase):
    def test_install_via_sls_skips_parent_appid_in_dlc_only_mode(self):
        from utils import slssteam_integration as sls

        with patch.object(sls, "_experimental_mode_enabled", return_value=True), \
             patch("utils.dlc_helpers.is_dlc_only_context", return_value=True), \
             patch.object(sls, "_write_appid_to_config") as mock_write:
            ok = sls.install_via_sls("250900", "Isaac", game_data={"dlc_only": True})
            self.assertTrue(ok)
            mock_write.assert_not_called()

    def test_post_install_skips_accela_markers_and_conversion_for_native_steam(self):
        from core.tasks.native_steam_download_task import NativeSteamDownloadTask
        from managers.finalize.post_install import PostInstallMixin

        class _DummyHost(PostInstallMixin):
            pass

        host = _DummyHost()
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp) / "steamapps" / "common" / "TestGame"
            game_dir.mkdir(parents=True)
            host.download_task = NativeSteamDownloadTask.__new__(NativeSteamDownloadTask)
            host.current_dest_path = tmp
            host.game_data = {"appid": "12345", "game_name": "TestGame", "install_dir": "TestGame"}

            with patch("utils.plugin_games.convert_plugin_game_to_accela") as mock_conv, \
                 patch("utils.dlc_helpers.sync_dlc_only_sls_config") as mock_sync:
                host._seed_ddm_delta_cache()
                host._add_appids_to_slssteam_config()
                self.assertFalse((game_dir / ".assella").exists())
                mock_conv.assert_not_called()
                mock_sync.assert_not_called()

    def test_task_manager_cancel_during_error_calls_job_finished(self):
        from managers.task_manager import TaskManager

        tm = TaskManager.__new__(TaskManager)
        tm.is_processing = True
        tm.is_cancelling = True
        tm._job_failed = False
        tm._error_reported_for_job = False
        tm.main_window = MagicMock()
        tm.job_finished = MagicMock()

        tm._handle_task_error((RuntimeError, RuntimeError("boom"), None))
        self.assertTrue(tm._job_failed)
        tm.job_finished.assert_called_once()

    def test_task_manager_interrupted_error_tuple_suppresses_critical_dialog(self):
        from managers.task_manager import TaskManager

        tm = TaskManager.__new__(TaskManager)
        tm.is_processing = True
        tm.is_cancelling = False
        tm._job_failed = False
        tm._error_reported_for_job = False
        tm.main_window = MagicMock()
        tm.job_finished = MagicMock()

        with patch("managers.task_manager.ThemedMessageBox.critical") as mock_crit:
            tm._handle_task_error((InterruptedError, "Download cancelled due to stealth connection failure.", None))
            mock_crit.assert_not_called()
        self.assertTrue(tm.is_cancelling)
        self.assertTrue(tm._job_failed)
        tm.job_finished.assert_called_once()

    def test_measure_install_size_skips_library_root_and_broken_symlinks(self):
        from utils.steam_acf import _measure_install_size

        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp)
            (lib_root / "steamapps" / "compatdata" / "999" / "pfx").mkdir(parents=True)
            broken_link = lib_root / "steamapps" / "compatdata" / "999" / "pfx" / "broken.dll"
            broken_link.symlink_to("/nonexistent/proton/broken.dll")

            other_game = lib_root / "steamapps" / "common" / "OtherGame"
            other_game.mkdir(parents=True)
            (other_game / "big.pak").write_bytes(b"X" * 5000)

            target_game = lib_root / "steamapps" / "common" / "TargetGame"
            target_game.mkdir(parents=True)
            (target_game / "game.bin").write_bytes(b"A" * 1234)
            (target_game / "dangling.so").symlink_to("/nonexistent/lib.so")

            # Passing library root as install_path must NOT measure compatdata or OtherGame
            wrong_size = _measure_install_size({
                "appid": "42",
                "game_name": "TargetGame",
                "installdir": "TargetGame",
                "install_path": str(lib_root),
            })
            self.assertEqual(wrong_size, 0)

            # Measuring the resolved game dir counts regular files only and ignores broken symlinks
            with self.assertLogs("utils.steam_acf", level="DEBUG") as cm:
                import logging
                logging.getLogger("utils.steam_acf").debug("probe-marker")
                measured = _measure_install_size({"install_path": str(target_game)})
            self.assertEqual(measured, 1234)
            self.assertFalse(any("Could not stat a file" in m for m in cm.output))

    def test_post_install_reconciles_size_off_gui_thread_using_game_dir(self):
        from managers.finalize.post_install import PostInstallMixin

        class _DummyHost(PostInstallMixin):
            pass

        host = _DummyHost()
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = Path(tmp)
            (lib_root / "steamapps" / "compatdata" / "111" / "pfx").mkdir(parents=True)
            (lib_root / "steamapps" / "compatdata" / "111" / "pfx" / "dangling.dll").symlink_to("/missing")
            sibling = lib_root / "steamapps" / "common" / "Sibling"
            sibling.mkdir(parents=True)
            (sibling / "data.pak").write_bytes(b"Z" * 9000)
            target = lib_root / "steamapps" / "common" / "Kitchen Wars"
            target.mkdir(parents=True)
            (target / "kw.exe").write_bytes(b"K" * 432)

            host.current_dest_path = str(lib_root)
            host.game_data = {"appid": "2955840", "game_name": "Kitchen Wars", "installdir": "Kitchen Wars"}
            host.is_cancelling = False
            host._delete_files_on_cancel = False
            from types import SimpleNamespace
            host.download_task = SimpleNamespace(
                total_download_size_for_this_job=999,
                actual_download_bytes_for_this_job=0,
                actual_uncompressed_bytes_for_this_job=0,
                unkeyed_depots=None,
            )
            host._download_start_time = 0.0
            host._stop_speed_monitor = MagicMock()
            host.main_window = MagicMock()
            host.settings = MagicMock()
            host.settings.value.return_value = False
            host._finalize_cancel_event = MagicMock()

            with patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
                 patch("utils.steam_acf._measure_install_size") as mock_measure, \
                 patch("managers.finalize.post_install.threading.Thread") as mock_thread:
                host._on_download_complete()
                mock_measure.assert_not_called()
                mock_thread.assert_called_once()

            with patch("core.steam_helpers.is_path_in_steam_library", return_value=True):
                reconciled = host._reconcile_install_size(999)
            self.assertEqual(reconciled, 432)

    def test_network_status_clarifies_soft_vs_hard_offline(self):
        from utils import network_status
        import errno

        network_status.reset_connectivity_cache()
        try:
            with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), \
                 patch("utils.network_status.socket.create_connection", side_effect=TimeoutError("t/o")), \
                 self.assertLogs("utils.network_status", level="INFO") as soft_logs:
                self.assertFalse(network_status.is_internet_available())
            self.assertTrue(any("hard_offline=False" in m and "direct/bypass requests remain active" in m for m in soft_logs.output))

            network_status.reset_connectivity_cache()
            with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), \
                 patch("utils.network_status.socket.create_connection", side_effect=OSError(errno.ENETUNREACH, "down")), \
                 self.assertLogs("utils.network_status", level="INFO") as hard_logs:
                self.assertFalse(network_status.is_internet_available())
            self.assertTrue(any("hard_offline=True" in m and "network tasks paused" in m for m in hard_logs.output))
        finally:
            network_status.reset_connectivity_cache()


if __name__ == "__main__":
    unittest.main()
