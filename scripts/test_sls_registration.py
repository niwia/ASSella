#!/usr/bin/env python3
"""Regression tests for headless SLSsteam registration helpers."""

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from core.native_steam.sls_registration import (
    patch_sls_config,
    poll_license_unlocked,
)


class TestPatchSlsConfig(unittest.TestCase):
    def test_reports_backup_and_unkeyed_depots(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text(
                "Plugins: yes\nAdditionalApps:\nAdditionalDepots:\nDecryptionKeys:\n",
                encoding="utf-8",
            )
            result = patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100", "200"],
                game_data={
                    "appid": "42",
                    "game_name": "Test Game",
                    "depots": {
                        "100": {"desc": "Base content"},
                        "200": {"desc": "Missing content"},
                    },
                },
            )

            self.assertTrue(result.ok)
            self.assertEqual(result.unkeyed_depots, ("200",))
            self.assertIsNotNone(result.backup_path)
            self.assertTrue(result.backup_path.exists())

            second = patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100"],
                game_data={"appid": "42", "game_name": "Test Game"},
            )
            self.assertTrue(second.ok)
            self.assertIsNone(second.backup_path)


class TestPinnedManifestsSinglePass(unittest.TestCase):
    """Pins must land in the same atomic write as the depot keys, and stale
    pins for depots the game no longer uses must not survive the switch."""

    def _config(self, tmp):
        config = Path(tmp) / "config.yaml"
        config.write_text(
            "Plugins: yes\nAdditionalApps:\nAdditionalDepots:\nDecryptionKeys:\n",
            encoding="utf-8",
        )
        return config

    def test_pins_are_written_in_the_patch_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            result = patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64, "300": "c" * 64},
                selected_depots=["100"],
                game_data={"appid": "42", "game_name": "Test Game", "depots": {"100": {}, "300": {}}},
                pinned_manifests={"100": "987654", "300": {"manifest_id": " 555 "}, "0": "1"},
            )

            text = config.read_text(encoding="utf-8")
            self.assertTrue(result.ok)
            self.assertIn("ManifestIds", text)
            self.assertIn("100: 987654", text)
            self.assertIn("300: 555", text)
            self.assertNotIn("0: 1", text)
            self.assertIn("Test Game Pinned Build", text)

    def test_stale_pins_are_cleared_before_new_ones_are_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100"],
                game_data={"appid": "42", "game_name": "Test Game", "depots": {"100": {}}},
                pinned_manifests={"100": "111111"},
            )
            config.write_text(
                config.read_text(encoding="utf-8").replace(
                    "ManifestIds:", "ManifestIds:\n  300: 222222  # Test Game Pinned Build"
                ),
                encoding="utf-8",
            )

            patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100"],
                game_data={"appid": "42", "game_name": "Test Game", "depots": {"100": {}, "300": {}}},
                pinned_manifests={"100": "999999"},
            )

            text = config.read_text(encoding="utf-8")
            self.assertIn("100: 999999", text)
            self.assertNotIn("300: 222222", text)

    def test_depot_without_a_pin_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            with self.assertLogs("core.native_steam.sls_registration", level="WARNING") as logs:
                patch_sls_config(
                    config,
                    "42",
                    "Test Game",
                    {"42": "b" * 64, "100": "a" * 64, "200": "c" * 64},
                    selected_depots=["100", "200"],
                    game_data={"appid": "42", "game_name": "Test Game", "depots": {"100": {}, "200": {}}},
                    pinned_manifests={"100": "123123"},
                )
            joined = "\n".join(logs.output)
            self.assertIn("no pinned manifest", joined)
            self.assertIn("200", joined)

    def test_latest_choice_clears_this_games_pins_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100"],
                game_data={"appid": "42", "game_name": "Test Game", "depots": {"100": {}}},
                pinned_manifests={"100": "111111"},
            )
            config.write_text(
                config.read_text(encoding="utf-8").replace(
                    "ManifestIds:", "ManifestIds:\n  900: 333333  # Other Game Pinned Build"
                ),
                encoding="utf-8",
            )

            result = patch_sls_config(
                config,
                "42",
                "Test Game",
                {"42": "b" * 64, "100": "a" * 64},
                selected_depots=["100"],
                game_data={
                    "appid": "42",
                    "game_name": "Test Game",
                    "depots": {"100": {}},
                    "_pin_mode": "latest",
                },
            )

            text = config.read_text(encoding="utf-8")
            self.assertTrue(result.ok)
            self.assertNotIn("100: 111111", text)
            self.assertIn("900: 333333", text)

    def test_latest_choice_beats_pins_passed_by_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            with self.assertLogs("core.native_steam.sls_registration", level="WARNING") as logs:
                patch_sls_config(
                    config,
                    "42",
                    "Test Game",
                    {"42": "b" * 64, "100": "a" * 64},
                    selected_depots=["100"],
                    game_data={
                        "appid": "42",
                        "game_name": "Test Game",
                        "depots": {"100": {}},
                        "_pin_mode": "latest",
                    },
                    pinned_manifests={"100": "111111"},
                )

            text = config.read_text(encoding="utf-8")
            self.assertNotIn("100: 111111", text)
            self.assertIn("Latest build requested", "\n".join(logs.output))


class TestRegisterPluginGamePins(unittest.TestCase):
    """A migration carries its pins into the registration's single config write."""

    def _config(self, tmp):
        config = Path(tmp) / "config.yaml"
        config.write_text(
            "Plugins: yes\nAdditionalApps:\nAdditionalDepots:\nDecryptionKeys:\n",
            encoding="utf-8",
        )
        return config

    def _register(self, config, **kwargs):
        from unittest.mock import patch
        from utils.plugin_games import register_plugin_game

        with patch("utils.plugin_games.get_user_config_path", return_value=config), \
                patch("utils.plugin_games.load_plugin_library", return_value={}), \
                patch("utils.plugin_games.save_plugin_library", return_value=True), \
                patch("utils.plugin_games.SLSBridge"):
            return register_plugin_game(
                "42", "Test Game", ["100"], {"100": "a" * 64}, **kwargs
            )

    def test_pins_are_written_with_the_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            self.assertTrue(self._register(config, pinned_manifests={"100": "987654"}))

            text = config.read_text(encoding="utf-8")
            self.assertIn("100", text)
            self.assertIn("100: 987654", text)
            self.assertIn("Test Game Pinned Build", text)

    def test_unpin_removes_this_games_stale_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            # Seed the old pin through the editor so the section exists.
            from utils.yaml.core import batch_config_edit

            with batch_config_edit(config) as editor:
                editor.add_manifest_id("100", "111111", "Test Game Pinned Build")
                editor.add_manifest_id("900", "333333", "Other Game Pinned Build")

            self.assertTrue(self._register(config, unpin_manifests=True))

            text = config.read_text(encoding="utf-8")
            self.assertNotIn("100: 111111", text)
            self.assertIn("900: 333333", text)


class TestPatchSlsConfigLocking(unittest.TestCase):
    """The patch must not interleave with a BatchConfigEditor read-modify-write.

    Both write paths used to read the file unguarded: an editor commit landing
    between this patch's read and its write was silently overwritten, losing
    whichever change came second.
    """

    def test_patch_waits_for_the_config_write_lock(self):
        import threading
        import time

        from utils.yaml.core import config_write_lock

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text(
                "Plugins: yes\nAdditionalApps:\nAdditionalDepots:\nDecryptionKeys:\n",
                encoding="utf-8",
            )
            done = threading.Event()
            result = {}

            def _run():
                result["patch"] = patch_sls_config(
                    config, "42", "Test Game", {"42": "b" * 64}
                )
                done.set()

            with config_write_lock(config):
                thread = threading.Thread(target=_run, daemon=True)
                thread.start()
                self.assertFalse(
                    done.wait(0.3),
                    "patch_sls_config wrote while another writer held the lock",
                )

            thread.join(timeout=10)
            self.assertTrue(done.is_set(), "patch_sls_config never returned after the lock was released")
            self.assertTrue(result["patch"].ok)
            self.assertIn("42", config.read_text(encoding="utf-8"))


class TestPollLicenseUnlocked(unittest.TestCase):
    def test_matches_license_event_in_temp_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "SLSsteam.log"
            log.write_text("[Info] AppLicensesChanged for 42\n", encoding="utf-8")
            self.assertTrue(
                poll_license_unlocked("42", 0, timeout_sec=0.5, log_path=log)
            )

    def test_does_not_match_other_appid(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "SLSsteam.log"
            log.write_text("[Info] AppLicensesChanged for 420\n", encoding="utf-8")
            self.assertFalse(
                poll_license_unlocked("42", 0, timeout_sec=0.3, log_path=log)
            )

    def test_keep_waiting_false_stops_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "SLSsteam.log"
            log.write_text("", encoding="utf-8")
            self.assertFalse(
                poll_license_unlocked(
                    "42", 0, timeout_sec=1.0, log_path=log, keep_waiting=lambda: False
                )
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)