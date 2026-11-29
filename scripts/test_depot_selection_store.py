#!/usr/bin/env python3
"""Regression tests for the canonical depot-selection store."""

import sys
import tempfile
import unittest
from pathlib import Path

from PyQt6.QtCore import QSettings

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from utils.depot_selection_store import (
    clear_depot_selection,
    load_depot_selection,
    save_depot_selection,
)


class TestDepotSelectionStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = QSettings(
            str(Path(self._tmp.name) / "settings.ini"),
            QSettings.Format.IniFormat,
        )
        self.settings.clear()

    def tearDown(self):
        self.settings.clear()
        self._tmp.cleanup()

    def test_round_trips_canonical_selection(self):
        depots = {
            "100": {"desc": "Base content"},
            200: {"desc": "DLC content"},
        }
        self.assertTrue(save_depot_selection("42", ["100", 200, "100"], depots, self.settings))

        selection = load_depot_selection("42", self.settings)
        self.assertEqual(selection.selected, ("100", "200"))
        self.assertEqual(selection.all_available, ("100", "200"))
        self.assertEqual(dict(selection.descriptions), {
            "100": "Base content",
            "200": "DLC content",
        })

    def test_reads_legacy_list_payload(self):
        self.settings.setValue("depot_selection/7", '["10", "20"]')
        selection = load_depot_selection("7", self.settings)
        self.assertEqual(selection.selected, ("10", "20"))
        self.assertEqual(selection.all_available, ())

    def test_malformed_payload_is_empty(self):
        self.settings.setValue("depot_selection/bad", "{not json")
        selection = load_depot_selection("bad", self.settings)
        self.assertEqual(selection.selected, ())
        self.assertEqual(selection.all_available, ())

    def test_clear_removes_only_that_app(self):
        self.settings.setValue("depot_selection/keep", "[]")
        save_depot_selection("drop", ["1"], {"1": {"desc": "x"}}, self.settings)

        clear_depot_selection("drop", self.settings)

        self.assertEqual(load_depot_selection("drop", self.settings).selected, ())
        self.assertTrue(self.settings.contains("depot_selection/keep"))


if __name__ == "__main__":
    unittest.main(verbosity=2)