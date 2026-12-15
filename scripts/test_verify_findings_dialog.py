#!/usr/bin/env python3
"""Offscreen tests for VerifyFindingsDialog (checklist popup).

    QT_QPA_PLATFORM=offscreen python3 scripts/test_verify_findings_dialog.py
"""

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication, QCheckBox, QLabel  # noqa: E402

from ui.dialogs.library.verify_findings_dialog import VerifyFindingsDialog  # noqa: E402

APP = QApplication.instance() or QApplication(["test-verify-findings-dialog"])

ITEMS = (
    ("gone1.txt", 1024, "missing", "101"),
    ("gone2.txt", 0, "missing", "101"),
    ("bad.bin", 2048, "modified", "102"),
    ("link.dat", 512, "symlink", ""),
)


def _make_dialog():
    return VerifyFindingsDialog(None, "Verify Found Problems", "msg", ITEMS)


def _checks(dlg):
    return dlg.findChildren(QCheckBox)


class VerifyFindingsDialogTests(unittest.TestCase):
    def test_all_checked_by_default_repair_enabled_with_count(self):
        dlg = _make_dialog()
        self.assertEqual(len(_checks(dlg)), 4)
        self.assertTrue(all(cb.isChecked() for cb in _checks(dlg)))
        self.assertTrue(dlg.repair_btn.isEnabled())
        self.assertIn("(4)", dlg.repair_btn.text())

    def test_select_none_disables_repair_select_all_restores(self):
        dlg = _make_dialog()
        dlg.select_none_btn.click()
        APP.processEvents()
        self.assertFalse(dlg.repair_btn.isEnabled())
        self.assertIn("(0)", dlg.repair_btn.text())
        dlg.select_all_btn.click()
        APP.processEvents()
        self.assertTrue(dlg.repair_btn.isEnabled())
        self.assertIn("(4)", dlg.repair_btn.text())

    def test_uncheck_one_updates_count_and_repair_result(self):
        dlg = _make_dialog()
        checks = _checks(dlg)
        checks[0].setChecked(False)
        APP.processEvents()
        self.assertIn("(3)", dlg.repair_btn.text())
        dlg.repair_btn.click()
        APP.processEvents()
        choice, checked = dlg.result
        self.assertEqual(choice, "repair")
        self.assertEqual(checked, frozenset({"gone2.txt", "bad.bin", "link.dat"}))

    def test_full_and_cancel_results(self):
        dlg = _make_dialog()
        dlg.full_btn.click()
        APP.processEvents()
        self.assertEqual(dlg.result[0], "full")

        dlg2 = _make_dialog()
        dlg2.cancel_btn.click()
        APP.processEvents()
        self.assertEqual(dlg2.result[0], "cancel")

    def test_muted_ink_is_theme_derived_not_hardcoded_white(self):
        from utils.color_utils import is_light_color, surface_overlay_rgb

        dlg = _make_dialog()
        bg = dlg.palette().color(dlg.palette().ColorRole.Window).name()
        ov = surface_overlay_rgb(bg)
        expected_muted = f"rgba({ov}, {0.68 if is_light_color(bg) else 0.66:.2f})"
        expected_faint = f"rgba({ov}, {0.62 if is_light_color(bg) else 0.60:.2f})"
        self.assertEqual(dlg._muted_css, expected_muted)
        self.assertEqual(dlg._faint_css, expected_faint)
        styles = [lbl.styleSheet() for lbl in dlg.findChildren(QLabel)]
        self.assertTrue(any(expected_muted in s for s in styles))
        self.assertTrue(any(expected_faint in s for s in styles))
        self.assertTrue(all("rgba(255, 255, 255" not in s for s in styles))

    def test_close_without_choice_is_cancel(self):
        dlg = _make_dialog()
        dlg.reject()
        self.assertEqual(dlg.result, ("cancel", frozenset()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
