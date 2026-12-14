#!/usr/bin/env python3
"""Hermetic tests for the visor health evaluator."""

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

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

    def test_unverifiable_version_is_attention_not_outdated_or_good(self):
        # Cached error/offline (or no_local for a now-detected binary) must
        # surface as a terminal unverifiable finding, never as the builtin
        # outdated issue and never as Good.
        issue = HealthIssue(
            "sls_version", "SLSsteam version could not be verified"
        )
        health = evaluate(version_ok=True, extra_issues=(issue,))

        self.assertEqual(health.state, "attention")
        self.assertIn("could not be verified", health.tooltip)
        self.assertNotIn("outdated", health.tooltip)
        self.assertNotIn("update available", health.tooltip)

    def test_unverifiable_version_keeps_other_findings(self):
        issue = HealthIssue(
            "sls_version", "SLSsteam version could not be verified"
        )
        health = evaluate(
            version_ok=True,
            config_ok=False,
            extra_issues=(issue,),
        )

        self.assertEqual(health.state, "attention")
        self.assertIn("could not be verified", health.tooltip)
        self.assertIn("SLS config needs repair/resync", health.tooltip)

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


class CachedOnlyVersionCheckTests(unittest.TestCase):
    """The GUI strip polls cached_only=True; an expired cache must retain
    the last known answer instead of reporting "checking" forever (the
    boot thread fills the cache exactly once, so nothing refilled it)."""

    def setUp(self):
        import utils.slssteam_integration as sls

        self._sls = sls
        self._saved_cache = sls._binary_version_cache

    def tearDown(self):
        self._sls._binary_version_cache = self._saved_cache

    def test_expired_cache_retains_last_known_snapshot(self):
        import time

        snapshot = {
            "status": "up_to_date",
            "release_tag": "20260101000000",
            "release_time": 1.0,
            "local_mtime": 2.0,
            "local_hash": None,
            "remote_hash": None,
            "error": None,
        }
        self._sls._binary_version_cache = {
            "timestamp": time.time() - 3600.0,
            "data": dict(snapshot),
        }

        res = self._sls.check_slssteam_binary_is_latest(cached_only=True)

        self.assertEqual(res["status"], "up_to_date")
        self.assertEqual(res["release_tag"], "20260101000000")

    def test_expired_no_local_snapshot_retained_for_cached_only(self):
        # Terminal no_local must be cached and retained past TTL so the
        # strip can report it (binary-not-found / unverifiable when a
        # binary is detected now) instead of checking forever.
        import time

        self._sls._binary_version_cache = {
            "timestamp": time.time() - 3600.0,
            "data": {"status": "no_local", "release_tag": None},
        }

        res = self._sls.check_slssteam_binary_is_latest(cached_only=True)

        self.assertEqual(res["status"], "no_local")

    def test_empty_cache_reports_checking(self):
        self._sls._binary_version_cache = {}

        res = self._sls.check_slssteam_binary_is_latest(cached_only=True)

        self.assertEqual(res["status"], "checking")

    def test_fresh_cache_returned_unchanged(self):
        import time

        self._sls._binary_version_cache = {
            "timestamp": time.time(),
            "data": {"status": "outdated", "release_tag": "v2"},
        }

        res = self._sls.check_slssteam_binary_is_latest(cached_only=True)

        self.assertEqual(res["status"], "outdated")


class HealthSummarySyncTests(unittest.TestCase):
    """_sync_health_summary must list EVERY independent non-ok tile, not
    just the first evaluated one, while pending stays pending and a
    healthy trio stays healthy (cached tiles only -- no I/O here)."""

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        from ui.dialogs.settings_tabs.health_tab import _sync_health_summary

        cls._sync = staticmethod(_sync_health_summary)

    def _tile(self, state, text):
        from PyQt6.QtWidgets import QLabel

        class _Tile:
            pass

        tile = _Tile()
        tile._tile_state = state
        tile.status_lbl = QLabel(text)
        return tile

    def _dialog(self, binary, version, process, extra=None):
        from types import SimpleNamespace

        from PyQt6.QtWidgets import QFrame, QLabel

        class _Settings:
            def value(self, key, default=None, type=None):  # noqa: A002
                return "#111318"

        frame = QFrame()
        frame.setObjectName("health_summary_frame")
        dialog = SimpleNamespace(
            health_summary_title_lbl=QLabel(""),
            health_summary_detail_lbl=QLabel(""),
            health_summary_frame=frame,
            settings=_Settings(),
            health_sls_bin_btn=self._tile(*binary),
            health_sls_ver_btn=self._tile(*version),
            health_sls_proc_btn=self._tile(*process),
        )
        for key, value in (extra or {}).items():
            setattr(dialog, key, value)
        self._sync(dialog)
        return dialog

    def test_multiple_simultaneous_issues_all_visible(self):
        dialog = self._dialog(
            ("error", "Not Detected"),
            ("warn", "Update!"),
            ("warn", "Inactive"),
        )
        title = dialog.health_summary_title_lbl.text()
        detail = dialog.health_summary_detail_lbl.text()
        self.assertIn("3 health issue", title)
        self.assertIn("not detected", detail)
        self.assertIn("update available", detail)
        self.assertIn("not running", detail)
        self.assertEqual(detail.count("•"), 3)
        # Errors dominate the banner kind.
        self.assertIn("244, 67, 54", dialog.health_summary_frame.styleSheet())

    def test_update_and_not_running_reported_together(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("warn", "Update!"),
            ("warn", "Inactive"),
        )
        detail = dialog.health_summary_detail_lbl.text()
        self.assertIn("update available", detail)
        self.assertIn("not running", detail)
        self.assertIn("2 health issue", dialog.health_summary_title_lbl.text())

    def test_unconfirmed_version_and_not_running_reported_together(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("neutral", "Unverified"),
            ("warn", "Inactive"),
        )
        detail = dialog.health_summary_detail_lbl.text()
        self.assertIn("could not be confirmed", detail)
        self.assertIn("not running", detail)

    def test_pysocks_and_config_findings_join_the_summary(self):
        from PyQt6.QtWidgets import QLabel

        dialog = self._dialog(
            ("ok", "Detected"),
            ("warn", "Update!"),
            ("warn", "Inactive"),
            extra={
                "health_pysocks_warning_lbl": QLabel(
                    "PySocks missing — Stealth-routed updates will fail."
                ),
                "assfixer_status_lbl": QLabel("[!] SLS config has 2 issue(s) needing fix"),
            },
        )
        detail = dialog.health_summary_detail_lbl.text()
        self.assertIn("update available", detail)
        self.assertIn("not running", detail)
        self.assertIn("PySocks missing", detail)
        self.assertIn("SLS config needs repair/resync", detail)
        self.assertIn("4 health issue", dialog.health_summary_title_lbl.text())

    def test_pending_stays_pending_and_never_reads_healthy(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("neutral", "Checking..."),
            ("ok", "Active"),
        )
        self.assertEqual(dialog.health_summary_title_lbl.text(), "Checking SLSsteam…")
        self.assertIn("Checking the SLSsteam version", dialog.health_summary_detail_lbl.text())
        self.assertNotIn("All systems go", dialog.health_summary_title_lbl.text())

    def test_pending_alongside_a_problem_shows_both(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("neutral", "Checking..."),
            ("warn", "Inactive"),
        )
        title = dialog.health_summary_title_lbl.text()
        detail = dialog.health_summary_detail_lbl.text()
        self.assertIn("still checking", title)
        self.assertIn("Checking the SLSsteam version", detail)
        self.assertIn("not running", detail)

    def test_healthy_trio_still_reports_all_systems_go(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("ok", "Up to date!"),
            ("ok", "Active"),
        )
        self.assertEqual(dialog.health_summary_title_lbl.text(), "All systems go")
        self.assertIn("up to date and running", dialog.health_summary_detail_lbl.text())

    def test_unknown_version_is_not_healthy(self):
        dialog = self._dialog(
            ("ok", "Detected"),
            ("neutral", "Unknown"),
            ("ok", "Active"),
        )
        self.assertEqual(dialog.health_summary_title_lbl.text(), "Version not confirmed")
        self.assertNotIn("All systems go", dialog.health_summary_title_lbl.text())

    def test_missing_binary_does_not_double_report_dependents(self):
        # Version "Not Installed" + process Inactive are restatements of
        # the missing binary, not independent findings.
        dialog = self._dialog(
            ("error", "Not Detected"),
            ("neutral", "Not Installed"),
            ("neutral", "Inactive"),
        )
        self.assertEqual(dialog.health_summary_title_lbl.text(), "SLSsteam not detected")
        self.assertEqual(dialog.health_summary_detail_lbl.text().count("•"), 1)


class HealthSummaryEvalTests(unittest.TestCase):
    """Pure decisions of the Qt-free summary evaluator (no widgets)."""

    def _eval(self, binary, version, process, **extra):
        from ui.dialogs.settings_tabs.health_summary import evaluate_health_summary

        return evaluate_health_summary(binary, version, process, **extra)

    def test_healthy_trio_is_ok_with_up_to_date_wording(self):
        kind, title, detail = self._eval(
            ("ok", "Detected", True),
            ("ok", "Up to date!", True),
            ("ok", "Active", True),
        )
        self.assertEqual(kind, "ok")
        self.assertEqual(title, "All systems go")
        self.assertEqual(detail, "SLSsteam is detected, up to date and running.")

    def test_multiple_problems_are_all_listed_in_order(self):
        kind, title, detail = self._eval(
            ("error", "Not Detected", True),
            ("warn", "Update!", True),
            ("warn", "Inactive", True),
        )
        self.assertEqual(kind, "error")
        self.assertEqual(title, "3 health issue(s) need attention")
        self.assertEqual(detail.count("•"), 3)
        self.assertTrue(detail.startswith("• SLSsteam not detected"))

    def test_missing_binary_suppresses_dependent_restatements(self):
        kind, title, detail = self._eval(
            ("error", "Not Detected", True),
            ("neutral", "Not Installed", True),
            ("neutral", "Inactive", True),
        )
        self.assertEqual(kind, "error")
        self.assertEqual(title, "SLSsteam not detected")
        self.assertEqual(detail.count("•"), 1)

    def test_pending_stays_pending(self):
        kind, title, detail = self._eval(
            ("ok", "Detected", True),
            ("neutral", "Checking...", True),
            ("ok", "Active", True),
        )
        self.assertEqual(kind, "neutral")
        self.assertEqual(title, "Checking SLSsteam…")
        self.assertIn("Checking the SLSsteam version", detail)

    def test_missing_tile_counts_as_unknown(self):
        kind, title, _detail = self._eval(
            ("ok", "Detected", True),
            ("ok", "Up to date!", True),
            None,
        )
        self.assertEqual(kind, "neutral")
        self.assertEqual(title, "SLSsteam status unknown")

    def test_pysocks_and_config_join_the_problems(self):
        kind, title, detail = self._eval(
            ("ok", "Detected", True),
            ("warn", "Update!", True),
            ("warn", "Inactive", True),
            pysocks_text="PySocks missing — Stealth-routed updates will fail.",
            config_text="[!] SLS config has 2 issue(s) needing fix",
        )
        self.assertEqual(kind, "warn")
        self.assertEqual(title, "4 health issue(s) need attention")
        self.assertIn("PySocks missing", detail)
        self.assertIn("SLS config needs repair/resync", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
