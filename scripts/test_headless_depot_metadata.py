#!/usr/bin/env python3
"""Regression tests for the headless depot metadata resolver."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from core.native_steam.depot_metadata import fetch_depot_metadata


class TestFetchDepotMetadata(unittest.TestCase):
    def test_uses_fresh_cached_lua_without_provider_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache_dir = base / "cached_luas"
            cache_dir.mkdir()
            (cache_dir / "42.lua").write_text("return {}", encoding="utf-8")

            def parse_lua(_text, parsed, *, expected_appid=None):
                self.assertEqual(expected_appid, "42")
                parsed["game_name"] = "Cached Game"
                parsed["app_key"] = "a" * 64
                parsed["depots"] = {
                    "100": {"desc": "Base content", "key": "b" * 64},
                }

            dkm = MagicMock()
            dkm.get_keys_for_app.return_value = {}
            dkm.get_app_token.return_value = None

            game_data = {}
            with patch("utils.helpers.get_base_path", return_value=base), \
                 patch("core.tasks.process_zip_task.ProcessZipTask._parse_lua", side_effect=parse_lua), \
                 patch("managers.depot_key_manager.DepotKeyManager.get_instance", return_value=dkm), \
                 patch("core.morrenus_api.download_manifest", side_effect=AssertionError("provider should not be called")):
                keys, gids = fetch_depot_metadata(game_data, "42")

            self.assertEqual(keys["42"], "a" * 64)
            self.assertEqual(keys["100"], "b" * 64)
            self.assertEqual(gids, {})
            self.assertEqual(game_data["game_name"], "Cached Game")


if __name__ == "__main__":
    unittest.main(verbosity=2)