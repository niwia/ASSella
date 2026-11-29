#!/usr/bin/env python3
"""Hermetic tests for core.deintegration (wipe + Goldberg restore seam).

Run: QT_QPA_PLATFORM=offscreen python3 scripts/test_deintegration.py
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_HOME = tempfile.mkdtemp(prefix='assella-deint-')
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ['HOME'] = _HOME
os.environ['XDG_CONFIG_HOME'] = os.path.join(_HOME, '.config')

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'src'))

from core import deintegration
from core.deintegration import is_goldberg_applied, restore_goldberg, wipe_sls_only


class TestGoldbergRestore(unittest.TestCase):
    def test_restore_puts_back_original_and_cleans_emulator_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            (game_dir / 'steam_api.dll').write_text('goldberg-emulated', encoding='utf-8')
            (game_dir / 'steam_api.dll.valve').write_text('original', encoding='utf-8')
            (game_dir / 'steam_settings').mkdir()
            (game_dir / 'steam_settings' / 'config.txt').write_text('x', encoding='utf-8')
            (game_dir / 'steam_appid.txt').write_text('123', encoding='utf-8')

            self.assertTrue(is_goldberg_applied(game_dir))
            result = restore_goldberg(game_dir)

            self.assertTrue(result.ok)
            self.assertEqual((game_dir / 'steam_api.dll').read_text(encoding='utf-8'), 'original')
            self.assertFalse((game_dir / 'steam_api.dll.valve').exists())
            self.assertFalse((game_dir / 'steam_settings').exists())
            self.assertFalse((game_dir / 'steam_appid.txt').exists())
            self.assertFalse(is_goldberg_applied(game_dir))

    def test_failed_restore_keeps_emulator_files_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            (game_dir / 'steam_api.dll').mkdir()
            (game_dir / 'steam_api.dll' / 'keep.txt').write_text('x', encoding='utf-8')
            (game_dir / 'steam_api.dll.valve').write_text('goldberg', encoding='utf-8')
            (game_dir / 'steam_settings').mkdir()

            result = restore_goldberg(game_dir)

            self.assertFalse(result.ok)
            self.assertTrue((game_dir / 'steam_api.dll.valve').exists())
            self.assertTrue((game_dir / 'steam_settings').exists())


class TestWipeSlsOnly(unittest.TestCase):
    def _fixture(self, tmp):
        library = Path(tmp) / 'library'
        game_dir = library / 'steamapps' / 'common' / 'TestGame'
        game_dir.mkdir(parents=True)
        (game_dir / 'game.exe').write_text('game-data', encoding='utf-8')
        (game_dir / 'steam_api.dll').write_text('goldberg-emulated', encoding='utf-8')
        (game_dir / 'steam_api.dll.valve').write_text('original', encoding='utf-8')
        (game_dir / 'steam_settings').mkdir()
        (game_dir / 'steam_settings' / 'config.txt').write_text('x', encoding='utf-8')
        (game_dir / 'steam_appid.txt').write_text('424242', encoding='utf-8')
        (game_dir / '.assella').mkdir()
        acf = library / 'steamapps' / 'appmanifest_424242.acf'
        acf.write_text(
            '"AppState"\n{\n\t"appid"\t\t"424242"\n\t"buildid"\t\t"111"\n\t"StateFlags"\t\t"4"\n}\n',
            encoding='utf-8',
        )
        base = Path(tmp) / 'base'
        (base / 'depots').mkdir(parents=True)
        (base / 'depots' / '424242.depot').write_text('{}', encoding='utf-8')
        game_data = {
            'appid': '424242',
            'game_name': 'TestGame',
            'install_path': str(game_dir),
            'library_path': str(library),
            'buildid': '111',
        }
        return library, game_dir, acf, base, game_data

    def test_wipe_preserves_game_and_adopts_acf(self):
        with tempfile.TemporaryDirectory() as tmp:
            library, game_dir, acf, base, game_data = self._fixture(tmp)
            with patch('core.steam_helpers.get_steam_libraries', return_value=[str(library)]), \
                 patch('utils.helpers.get_base_path', return_value=base), \
                 patch('utils.yaml_config_manager.get_user_config_path', return_value=Path(tmp) / 'missing.yaml'), \
                 patch('utils.sls_bridge.SLSBridge.notify_reload'), \
                 patch('utils.plugin_games.unregister_plugin_game'), \
                 patch('utils.update_status_cache.get_update_status_cache', return_value=MagicMock()):
                outcome = wipe_sls_only(game_data)

            self.assertTrue(outcome.ok, outcome.error)
            self.assertIsNone(outcome.error)
            self.assertEqual(tuple(outcome), (True, None))
            self.assertEqual((game_dir / 'game.exe').read_text(encoding='utf-8'), 'game-data')
            self.assertEqual((game_dir / 'steam_api.dll').read_text(encoding='utf-8'), 'original')
            self.assertFalse((game_dir / 'steam_api.dll.valve').exists())
            self.assertFalse((game_dir / 'steam_settings').exists())
            self.assertFalse((game_dir / 'steam_appid.txt').exists())
            self.assertFalse((game_dir / '.assella').exists())
            self.assertFalse((base / 'depots' / '424242.depot').exists())

            import re

            acf_text = acf.read_text(encoding='utf-8')
            self.assertRegex(acf_text, r'"StateFlags"\s+"6"')

            summary = outcome.summary or ''
            self.assertIn('[Cleaned]', summary)
            self.assertIn('[Preserved & Adopted]', summary)
            self.assertIn('100% intact', summary)
            self.assertIn('StateFlags=6', summary)

    @patch('utils.update_status_cache.get_update_status_cache', return_value=MagicMock())
    @patch('utils.sls_bridge.SLSBridge.notify_reload')
    @patch('utils.plugin_games.unregister_plugin_game')
    @patch('utils.yaml_config_manager.get_dlc_data', return_value={})
    @patch('utils.yaml_config_manager.batch_config_edit')
    @patch('utils.yaml_config_manager.get_user_config_path')
    @patch('utils.helpers.get_base_path')
    @patch('core.steam_helpers.get_steam_libraries')
    def test_wipe_uses_one_batched_config_edit(
        self, mock_libs, mock_base, mock_cfg_path, mock_batch, mock_dlc,
        mock_unregister, mock_notify, mock_usc,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            library, game_dir, acf, base, game_data = self._fixture(tmp)
            mock_libs.return_value = [str(library)]
            mock_base.return_value = base
            config_path = Path(tmp) / 'config.yaml'
            config_path.write_text('Plugins: yes\n', encoding='utf-8')
            mock_cfg_path.return_value = config_path
            editor = mock_batch.return_value.__enter__.return_value

            outcome = wipe_sls_only(game_data)

        self.assertTrue(outcome.ok, outcome.error)
        mock_batch.assert_called_once_with(config_path)
        editor.ensure_plugins.assert_called_once_with()
        editor.remove_app.assert_any_call('424242')
        editor.remove_fake_app_id.assert_any_call('424242')
        editor.remove_app_token.assert_any_call('424242')
        editor.remove_launch_option.assert_any_call('424242')
        editor.remove_secondary_entry.assert_any_call('GameTitles', '424242')
        editor.remove_dlc.assert_called_once_with('424242')

    @patch('utils.update_status_cache.get_update_status_cache', return_value=MagicMock())
    @patch('utils.sls_bridge.SLSBridge.notify_reload')
    @patch('utils.plugin_games.unregister_plugin_game')
    @patch('utils.yaml_config_manager.get_user_config_path')
    @patch('utils.helpers.get_base_path')
    @patch('core.steam_helpers.get_steam_libraries')
    def test_wipe_batches_real_config_sections(
        self, mock_libs, mock_base, mock_cfg_path, mock_unregister, mock_notify, mock_usc,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            library, game_dir, acf, base, game_data = self._fixture(tmp)
            mock_libs.return_value = [str(library)]
            mock_base.return_value = base
            config_path = Path(tmp) / 'config.yaml'
            config_path.write_text(
                'Plugins: yes\n'
                'AdditionalApps:\n'
                '  - 424242\n'
                '  - 111111\n'
                'DlcData:\n'
                '  424242:\n'
                '    999: "key"\n'
                'GameTitles:\n'
                '  424242: "Test"\n'
                '  111111: "Other"\n'
                'ManifestIds:\n'
                '  424242: "123"\n'
                'DepotBlacklist:\n'
                '  - 424242\n'
                'CDKeys:\n'
                '  424242: "key"\n'
                'AppTokens:\n'
                '  424242: "token"\n'
                'FakeAppIds:\n'
                '  424242: 555\n'
                'LaunchOptions:\n'
                '  424242: "some option"\n',
                encoding='utf-8',
            )
            mock_cfg_path.return_value = config_path

            outcome = wipe_sls_only(game_data)

            text = config_path.read_text(encoding='utf-8')

        self.assertTrue(outcome.ok, outcome.error)
        self.assertNotIn('424242', text)
        self.assertNotIn('999', text)
        self.assertIn('111111', text)
        self.assertIn('Plugins: yes', text)


class TestDependencyDirection(unittest.TestCase):
    def test_non_ui_layers_do_not_import_the_library_mixin(self):
        offenders = []
        for layer in ('utils', 'managers', 'core'):
            for path in (REPO_ROOT / 'src' / layer).rglob('*.py'):
                if 'ui.dialogs.library.actions' in path.read_text(encoding='utf-8'):
                    offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()