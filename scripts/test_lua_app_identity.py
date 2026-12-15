#!/usr/bin/env python3
"""App identity must not depend on provider Lua statement order."""
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.tasks.process_zip_task import ProcessZipTask

KEY = "a" * 64
LUA = f'addappid(3846121,0,"{KEY}")\nsetManifestid(3846121,"2354478510974783981")\naddappid(3846120) -- Example\n'


class LuaAppIdentityTests(unittest.TestCase):
    def test_depot_first_preserves_identity_key_and_gid(self):
        data = {}
        ProcessZipTask._parse_lua(LUA, data, expected_appid="3846120")
        self.assertEqual(data["appid"], "3846120")
        self.assertEqual(data["game_name"], "Example")
        self.assertEqual(data["depots"]["3846121"]["key"], KEY)
        self.assertEqual(data["manifests"]["3846121"], "2354478510974783981")
        self.assertNotIn("3846120", data["dlcs"])
        self.assertNotIn("app_key", data)

    def test_base_first_without_hint_remains_compatible(self):
        data = {}
        ProcessZipTask._parse_lua(f'addappid(3846120,0,"{KEY}")\naddappid(3846121,0,"{KEY}")', data)
        self.assertEqual(data["appid"], "3846120")
        self.assertEqual(data["app_key"], KEY)
        self.assertIn("3846121", data["depots"])

    def test_missing_or_commented_expected_app_is_rejected(self):
        for content in (LUA, LUA + '\n-- addappid(42)'):
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, "42"):
                ProcessZipTask._parse_lua(content, {}, expected_appid="42")

    def test_zip_routes_and_merge_keep_app_identity(self):
        # Both providers feed the same ZIP task. Cover canonical Hubcap names,
        # LuaTools' numeric Lua member (including nested provider layouts),
        # explicit caller metadata, branch bundles, and cached-Lua reparsing.
        cases = [
            ("accela_fetch_3846120.zip", "script.lua", {}, False),
            ("provider.zip", "nested/3846120.lua", {}, False),
            ("provider.zip", "script.lua", {"appid": "3846120"}, False),
            ("accela_fetch_3846120_branch_public.zip", "3846120.lua", {}, True),
        ]
        for zip_name, member, metadata, merge in cases:
            with self.subTest(zip_name=zip_name, merge=merge), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                base = Path(tmp)
                bundle = base / zip_name
                with zipfile.ZipFile(bundle, "w") as archive:
                    archive.writestr(member, LUA)
                from core.providers.base import normalize_bundle
                _, error = normalize_bundle(bundle, "3846120")
                self.assertIsNone(error)
                if merge:
                    (base / "cached_luas").mkdir()
                    (base / "cached_luas/3846120.lua").write_text(LUA)
                    stack.enter_context(patch("utils.lua_parsing.smart_merge_lua", return_value=LUA + '\naddappid(99)'))
                settings = MagicMock()
                settings.value.return_value = False
                stack.enter_context(patch("core.tasks.process_zip_task.get_base_path", return_value=base))
                stack.enter_context(patch("core.tasks.process_zip_task.get_settings", return_value=settings))
                stack.enter_context(patch("core.tasks.process_zip_task.parse_depots_ini", return_value={}))
                stack.enter_context(patch("core.tasks.process_zip_task.DepotKeyManager", None))
                stack.enter_context(patch("core.tasks.process_zip_task.ProcessZipTask._extract_app_token", return_value=None))
                stack.enter_context(patch("managers.db_manager.DatabaseManager"))
                api = stack.enter_context(patch("core.steam_api.get_depot_info_from_api", return_value={}))
                stack.enter_context(patch("tempfile.gettempdir", return_value=tmp))
                data = ProcessZipTask().run(bundle, metadata)
                self.assertEqual(data["appid"], "3846120")
                self.assertEqual(data["depots"]["3846121"]["key"], KEY)
                self.assertTrue((base / "cached_luas/3846120.lua").is_file())
                self.assertFalse((base / "cached_luas/3846121.lua").exists())
                api.assert_called_once_with("3846120", None)
                if merge:
                    self.assertIn("99", data["dlcs"])

    def test_luatools_plain_script_wrap_preserves_depot_first_data(self):
        from core.providers.luatools import LuaToolsProvider
        provider = LuaToolsProvider()
        response = MagicMock(status_code=200)
        response.iter_content.return_value = [LUA.encode()]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(provider, "_get_token", return_value="test-token"),
            patch("core.providers.luatools.check_luatools_availability", return_value={}),
            patch("utils.kuroko.stealth_http_request", return_value=response),
        ):
            path, error = provider.download_bundle("3846120", dest_path=Path(tmp) / "provider.zip")
            self.assertIsNone(error)
            with zipfile.ZipFile(path) as archive:
                text = archive.read("3846120.lua").decode()
            data = {}
            ProcessZipTask._parse_lua(text, data, expected_appid="3846120")
            self.assertEqual(data["appid"], "3846120")
            self.assertEqual(data["depots"]["3846121"]["key"], KEY)

    def test_zip_app_mismatch_does_not_archive_or_extract_token(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("core.tasks.process_zip_task.get_base_path", return_value=Path(tmp)),
            patch("core.tasks.process_zip_task.get_settings", return_value=MagicMock()),
            patch("core.tasks.process_zip_task.parse_depots_ini", return_value={}),
            patch.object(ProcessZipTask, "_extract_app_token") as token,
        ):
            bundle = Path(tmp) / "accela_fetch_42.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("3846120.lua", LUA)
            with self.assertRaisesRegex(ValueError, "42"):
                ProcessZipTask().run(bundle)
            token.assert_not_called()
            self.assertFalse((Path(tmp) / "cached_luas").exists())

    def test_numeric_lua_import_uses_filename_identity(self):
        from managers.import_manager import ImportManager
        with tempfile.TemporaryDirectory() as tmp:
            lua = Path(tmp) / "3846120.lua"
            lua.write_text(LUA)
            data = ImportManager.parse_lua_file(lua)
            self.assertEqual(data["appid"], "3846120")
            self.assertEqual(data["depot_keys"]["3846121"], KEY)

    def test_invalid_expected_app_is_rejected(self):
        with self.assertRaises(ValueError):
            ProcessZipTask._parse_lua(LUA, {}, expected_appid="../3846120")

    def test_zero_api_size_falls_back_to_lua_size_and_bundle_gid(self):
        # Brotato 1942280 / depot 2868390: base PICS reports size "0" with an
        # empty-placeholder GID; the LUA/bundle carries the real size+GID.
        lua = (
            f'addappid(1942280,0,"{KEY}") -- Brotato\n'
            f'addappid(2868390,0,"{KEY}") -- Abyssal Terrors\n'
            'setManifestid(2868390,"4935086301375852784",57980096)\n'
        )
        api = {
            "name": "Brotato",
            "buildid": "123",
            "depots": {
                "2868390": {
                    "size": "0",
                    "manifest_id": "6019094460507247896",
                    "manifests": {
                        "public": {
                            "gid": "6019094460507247896",
                            "size": "0",
                            "download": "0",
                        }
                    },
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bundle = base / "accela_fetch_1942280.zip"
            with zipfile.ZipFile(bundle, "w") as archive:
                archive.writestr("1942280.lua", lua)
            settings = MagicMock()
            settings.value.return_value = False
            fake_db = MagicMock()
            fake_db.get_depot_enrichments.return_value = {}
            with (
                patch("core.tasks.process_zip_task.get_base_path", return_value=base),
                patch("core.tasks.process_zip_task.get_settings", return_value=settings),
                patch("core.tasks.process_zip_task.parse_depots_ini", return_value={}),
                patch("core.tasks.process_zip_task.DepotKeyManager", None),
                patch("core.tasks.process_zip_task.ProcessZipTask._extract_app_token", return_value=None),
                patch("managers.db_manager.DatabaseManager", return_value=fake_db),
                patch("core.steam_api.get_depot_info_from_api", return_value=api),
                patch("tempfile.gettempdir", return_value=tmp),
            ):
                data = ProcessZipTask().run(bundle)
            depot = data["depots"]["2868390"]
            self.assertEqual(depot["size"], "57980096")
            self.assertEqual(depot["manifest_id"], "4935086301375852784")
            self.assertNotIn("manifests", depot)


if __name__ == "__main__":
    unittest.main(verbosity=2)
