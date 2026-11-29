#!/usr/bin/env python3
"""Hermetic tests for the single owner of installed build identity.

Run: python3 scripts/test_build_identity.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / 'src'))

from utils.build_identity import (
    build_key,
    clear_installed_build,
    is_valid_build_id,
    read_acf_build,
    read_installed_build,
    resolve_installed_build,
    stamp_installed_build,
)


class FakeSettings:
    '''Small QSettings stand-in: value/setValue/remove/contains/allKeys.'''

    def __init__(self, data=None):
        self.data = dict(data or {})

    def value(self, key, default=None, type=None):
        value = self.data.get(key, default)
        if type is str:
            return '' if value is None else str(value)
        if type is bool:
            return bool(value)
        return value

    def setValue(self, key, value):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def contains(self, key):
        return key in self.data

    def allKeys(self):
        return list(self.data)


class TestBuildIdentity(unittest.TestCase):
    APPID = '12345'

    def test_build_key_shapes(self):
        self.assertEqual(build_key(self.APPID), 'installed_buildid/12345')
        self.assertEqual(build_key(self.APPID, 'beta'), 'installed_buildid/12345/beta')

    def test_valid_build_ids(self):
        self.assertTrue(is_valid_build_id('123'))
        self.assertFalse(is_valid_build_id('0'))
        self.assertFalse(is_valid_build_id(''))
        self.assertFalse(is_valid_build_id('beta'))
        self.assertFalse(is_valid_build_id(None))

    def test_stamp_writes_branch_and_flat(self):
        settings = FakeSettings()
        self.assertTrue(stamp_installed_build(self.APPID, '456', branch='beta', settings=settings))
        self.assertEqual(settings.data['installed_buildid/12345/beta'], '456')
        self.assertEqual(settings.data['installed_buildid/12345'], '456')

    def test_stamp_rejects_invalid_build(self):
        settings = FakeSettings()
        self.assertFalse(stamp_installed_build(self.APPID, '0', settings=settings))
        self.assertEqual(settings.data, {})

    def test_read_prefers_branch_then_flat(self):
        settings = FakeSettings({
            'installed_buildid/12345': '111',
            'installed_buildid/12345/beta': '222',
        })
        self.assertEqual(read_installed_build(self.APPID, branch='beta', settings=settings), '222')
        self.assertEqual(read_installed_build(self.APPID, branch='public', settings=settings), '111')

    def test_read_uses_installed_branch_setting(self):
        settings = FakeSettings({
            'installed_branch/12345': 'beta',
            'installed_buildid/12345': '111',
            'installed_buildid/12345/beta': '222',
        })
        self.assertEqual(read_installed_build(self.APPID, settings=settings), '222')

    def test_read_ignores_zero_and_non_numeric(self):
        settings = FakeSettings({
            'installed_buildid/12345/beta': '0',
            'installed_buildid/12345': 'unknown',
        })
        self.assertEqual(read_installed_build(self.APPID, branch='beta', settings=settings), '')

    def test_clear_one_branch_keeps_other_branches(self):
        settings = FakeSettings({
            'installed_buildid/12345': '111',
            'installed_buildid/12345/beta': '222',
            'installed_buildid/12345/legacy': '333',
        })
        removed = clear_installed_build(self.APPID, branch='beta', settings=settings)
        self.assertEqual(removed, 2)
        self.assertEqual(settings.data, {'installed_buildid/12345/legacy': '333'})

    def test_clear_all_shapes(self):
        settings = FakeSettings({
            'installed_buildid/12345': '111',
            'installed_buildid/12345/beta': '222',
            'installed_buildid/999': 'keep',
        })
        removed = clear_installed_build(self.APPID, settings=settings)
        self.assertEqual(removed, 2)
        self.assertEqual(settings.data, {'installed_buildid/999': 'keep'})

    def test_read_acf_build_uses_appmanifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / 'appmanifest_12345.acf'
            acf.write_text('"AppState"\n{\n\t"buildid"\t\t"777"\n}\n', encoding='utf-8')
            game_data = {'appmanifest_path': str(acf)}
            self.assertEqual(read_acf_build(self.APPID, game_data), '777')

    def test_resolve_prefers_settings_or_acf(self):
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / 'appmanifest_12345.acf'
            acf.write_text('"AppState"\n{\n\t"buildid"\t\t"777"\n}\n', encoding='utf-8')
            game_data = {'appmanifest_path': str(acf)}
            settings = FakeSettings({'installed_buildid/12345': '111'})

            stamped = resolve_installed_build(self.APPID, game_data, settings=settings)
            self.assertEqual((stamped.build_id, stamped.source), ('111', 'flat'))

            on_disk = resolve_installed_build(
                self.APPID, game_data, prefer='acf', settings=settings
            )
            self.assertEqual((on_disk.build_id, on_disk.source), ('777', 'acf'))

    def test_resolve_falls_back_to_game_data(self):
        game_data = {'buildid': '999'}
        found = resolve_installed_build(self.APPID, game_data, settings=FakeSettings())
        self.assertEqual((found.build_id, found.source), ('999', 'game_data'))

    def test_resolve_unknown_is_empty(self):
        found = resolve_installed_build(self.APPID, {}, settings=FakeSettings())
        self.assertFalse(found)
        self.assertEqual(found.source, 'none')


if __name__ == '__main__':
    unittest.main()