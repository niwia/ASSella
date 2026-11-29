#!/usr/bin/env python3
"""Hermetic tests for the visor health evaluator."""

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from utils.visor_health import HealthIssue, evaluate_visor_health


def evaluate(**overrides):
    state = {
        "sls_detected": True,
        "version_ok": True,
        "config_ok": True,
        "sls_api_enabled": True,
        "steam_running": True,
        "sls_process_active": True,
        "watcher_dead": False,
        "version_label": "v3.0.0",
    }
    state.update(overrides)
    return evaluate_visor_health(**state)


class VisorHealthTests(unittest.TestCase):
    def test_steam_and_sls_offline_is_good_not_attention(self):
        health = evaluate(steam_running=False, sls_process_active=False)

        self.assertEqual(health.state, "good")
        self.assertEqual(health.label, "Good")
        self.assertNotIn("Attention", health.tooltip)
        self.assertIn("Steam: Offline", health.tooltip)
        self.assertIn("Enabled (Steam offline)", health.tooltip)
        self.assertNotIn("not injected into Steam", health.tooltip)

    def test_steam_running_without_sls_injection_is_attention(self):
        health = evaluate(steam_running=True, sls_process_active=False)

        self.assertEqual(health.state, "attention")
        self.assertIn("SLS process not injected into Steam", health.tooltip)

    def test_external_issue_is_attention_and_clearing_returns_good(self):
        issue = HealthIssue("cloud_redirect", "Cloud redirect unavailable", "error")
        health = evaluate(extra_issues=(issue,))

        self.assertEqual(health.state, "attention")
        self.assertIn("Cloud redirect unavailable", health.tooltip)
        self.assertEqual(health.issues[0].severity, "error")

        cleared = evaluate(extra_issues=())
        self.assertEqual(cleared.state, "good")

    def test_checking_precedes_builtin_issues(self):
        health = evaluate(
            checking=True,
            sls_detected=False,
            config_ok=False,
        )

        self.assertEqual(health.state, "checking")
        self.assertEqual(health.label, "Checking...")

    def test_disabling_native_api_is_attention_even_offline(self):
        health = evaluate(
            steam_running=False,
            sls_process_active=False,
            sls_api_enabled=False,
        )

        self.assertEqual(health.state, "attention")
        self.assertIn("SLS Native API disabled", health.tooltip)

    def test_online_healthy_state_reports_active_api(self):
        health = evaluate()

        self.assertEqual(health.state, "good")
        self.assertIn("SLS Native API: Active", health.tooltip)

    def test_binary_version_config_and_watcher_failures_are_reported(self):
        for overrides, message in (
            ({"sls_detected": False}, "SLSsteam binary not found"),
            ({"version_ok": False}, "SLSsteam update available (v3.0.0)"),
            ({"config_ok": False}, "SLS config needs repair/resync"),
            ({"watcher_dead": True}, "SLS filewatcher crashed"),
        ):
            with self.subTest(message=message):
                health = evaluate(**overrides)
                self.assertEqual(health.state, "attention")
                self.assertIn(message, health.tooltip)


if __name__ == "__main__":
    unittest.main(verbosity=2)
