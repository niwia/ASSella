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