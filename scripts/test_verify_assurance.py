#!/usr/bin/env python3
"""Regression tests for Verify's manifest assurance."""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
from core.verify_flow import (
    ERROR,
    read_bundle_gids,
    read_bundle_keys,
    refresh_via_provider,
    resolve_verify_outcome,
)
from utils.manifest_verifier import verify_extracted_zip_manifest


class VerifyAssuranceTests(unittest.TestCase):
    def test_bundle_coverage_does_not_use_standalone_gids(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = root / 'accela_fetch_123.zip'
            with zipfile.ZipFile(bundle, 'w') as z:
                z.writestr('10_100.manifest', b'old')
            (root / 'mistwalker_manifests').mkdir()
            (root / 'mistwalker_manifests' / '10_200.manifest').write_bytes(b'new')
            with patch('tempfile.gettempdir', return_value=temp), patch('utils.helpers.get_base_path', return_value=root):
                self.assertEqual(read_bundle_gids(bundle), {'10': '100'})

    def test_bundle_keys_read_from_live_lua_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = root / 'accela_fetch_123.zip'
            key = 'a' * 64
            with zipfile.ZipFile(bundle, 'w') as z:
                z.writestr(
                    '123.lua',
                    f'addappid(10, 1, "{key}")\n'
                    f'-- addappid(20, 1, "{key}")\n'
                    'addappid(30, 1, "MISSING_KEY")\n',
                )
            self.assertEqual(read_bundle_keys(bundle), {'10': key})

    def test_stage2_rejects_missing_required_depot(self):
        with tempfile.TemporaryDirectory() as temp, patch('utils.helpers.get_base_path', return_value=Path(temp)), patch('utils.manifest_verifier.get_settings', return_value=None):
            ok, reason = verify_extracted_zip_manifest('123', {'manifests': {'10': '100'}}, expected_gids={'10': '100', '20': '200'}, require_expected=True)
        self.assertFalse(ok)
        self.assertIn('20', reason)

    def test_failed_bundle_rewrite_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'bundle.zip'
            with zipfile.ZipFile(target, 'w'):
                pass
            with patch('core.verify_flow.zipfile.ZipFile', side_effect=OSError('disk full')):
                updated, failed = refresh_via_provider(
                    '123', 'public', target,
                    [{'depot_id': '10', 'current_manifest_id': '200'}],
                    key_lookup=lambda _: 'key', generate_fn=lambda *a, **kw: (b'manifest', None),
                    manifest_dirs=[Path(temp) / 'manifests'],
                )
            self.assertEqual(updated, [])
            self.assertEqual(failed[0][0], '10')
            self.assertIn('disk full', failed[0][1])

    def test_no_installed_selection_fails_before_network(self):
        with patch('core.verify_flow.read_installed_gids', return_value={}), \
             patch('core.verify_flow.get_live_depots') as live:
            outcome = resolve_verify_outcome('123', 'public', '/nonexistent/bundle.zip')
        self.assertEqual(outcome.kind, ERROR)
        self.assertIn('installed depot selection', outcome.error)
        live.assert_not_called()

    def test_installed_depot_without_live_gid_fails_closed(self):
        with patch('core.verify_flow.read_installed_gids', return_value={'10': '100', '20': '200'}), \
             patch('core.verify_flow.get_live_depots', return_value=({'10': {}}, {})), \
             patch('core.verify_flow.resolve_live_gids', return_value={'10': '100'}), \
             patch('core.verify_flow.refresh_via_provider', return_value=([], [])), \
             patch('managers.depot_key_manager.DepotKeyManager'):
            outcome = resolve_verify_outcome('123', 'public', '/nonexistent/bundle.zip')
        self.assertEqual(outcome.kind, ERROR)
        self.assertIn('20', outcome.error)


if __name__ == '__main__':
    unittest.main()
