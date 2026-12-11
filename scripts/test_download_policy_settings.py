#!/usr/bin/env python3
"""Tests for the download-policy Settings UI and its settings helpers.

Covers:
* ``get_download_speed_limit_bps`` -- decimal MB/s -> bytes/sec conversion,
  bounds clamping and invalid-value handling (the persisted
  ``download_speed_limit_mbps`` value is decimal megabytes/sec, not
  megabits/sec).
* ``format_download_region`` -- preset short codes, ``Auto`` and custom
  ``cell N`` display, with no invented presets.
* The Downloads tab widgets: no auto-tune UI, DDM-only fixed concurrency,
  Omega-only speed limit, engine switching from the Advanced tab while
  Settings stays open, per-engine value preservation, lazy-page safety and
  the region hint.

Hermetic: HOME/XDG point at a fresh temp dir before any src import and all
QSettings objects are Ini files inside a temp dir -- the developer's real
settings are never touched.
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TEST_ROOT = tempfile.mkdtemp(prefix="download-policy-env-")
atexit.register(lambda: shutil.rmtree(_TEST_ROOT, ignore_errors=True))
_HOME = Path(_TEST_ROOT) / "home"
(_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_HOME / ".cache").mkdir(parents=True, exist_ok=True)
(_HOME / "runtime").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_HOME)
os.environ["XDG_DATA_HOME"] = str(_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_HOME / ".cache")
os.environ["XDG_RUNTIME_DIR"] = str(_HOME / "runtime")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from utils.settings import (  # noqa: E402
    DOWNLOAD_SPEED_LIMIT_MAX_MBPS,
    DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS,
    STEAM_DOWNLOAD_REGIONS,
    clamp_download_speed_limit_mbps,
    clear_download_speed_observation,
    download_speed_limit_mbps_to_slider_tick,
    download_speed_slider_tick_to_mbps,
    format_download_region,
    format_download_speed_limit_mbps,
    get_download_speed_auto_range_max_mbps,
    get_download_speed_effective_range_max_mbps,
    get_download_speed_limit_bps,
    get_download_speed_limit_mbps,
    get_download_speed_max_mbps,
    get_download_speed_observed_max_mbps,
    get_download_speed_range_mode,
    normalize_download_speed_max_mbps,
    normalize_max_downloads,
    record_download_speed_observation_bps,
    resolve_download_region_cell,
)


class StubSettings:
    """Minimal QSettings stand-in returning raw stored values."""

    def __init__(self, values=None):
        self._values = dict(values or {})

    def value(self, key, default=None, type=None):  # noqa: A002 - QSettings API
        return self._values.get(key, default)

    def setValue(self, key, value):  # noqa: N802 - QSettings API
        self._values[key] = value

    def sync(self):  # noqa: D102 - QSettings API stand-in
        self._synced = getattr(self, "_synced", 0) + 1


class TestSpeedLimitHelper(unittest.TestCase):
    def test_conversion_decimal_mb_to_bytes(self):
        cases = [
            ({}, 0),  # unset -> unlimited
            ({"download_speed_limit_mbps": 0}, 0),
            ({"download_speed_limit_mbps": 1}, 1_000_000),
            ({"download_speed_limit_mbps": 25}, 25_000_000),
            ({"download_speed_limit_mbps": "25"}, 25_000_000),
            ({"download_speed_limit_mbps": 1000}, 1_000_000_000),
            # Fractional decimal MB/s values are preserved (12.9 MB/s is
            # 12,900,000 bps, not truncated to 12 MB/s); old integers
            # migrate losslessly.
            ({"download_speed_limit_mbps": 12.9}, 12_900_000),
            ({"download_speed_limit_mbps": "12.9"}, 12_900_000),
            ({"download_speed_limit_mbps": 0.5}, 500_000),
            ({"download_speed_limit_mbps": "0.015"}, 15_000),
            ({"download_speed_limit_mbps": 0.0004}, 400),
        ]
        for values, expected in cases:
            with self.subTest(values=values):
                self.assertEqual(get_download_speed_limit_bps(StubSettings(values)), expected)

    def test_bounds_and_invalid_values(self):
        cases = [
            ({"download_speed_limit_mbps": -3}, 0),
            ({"download_speed_limit_mbps": 1001}, 1000 * 1_000_000),
            ({"download_speed_limit_mbps": 999_999}, DOWNLOAD_SPEED_LIMIT_MAX_MBPS * 1_000_000),
            ({"download_speed_limit_mbps": "garbage"}, 0),
            ({"download_speed_limit_mbps": ""}, 0),
            ({"download_speed_limit_mbps": None}, 0),
            ({"download_speed_limit_mbps": float("nan")}, 0),
            ({"download_speed_limit_mbps": float("inf")}, 0),
            ({"download_speed_limit_mbps": float("-inf")}, 0),
            ({"download_speed_limit_mbps": "nan"}, 0),
            ({"download_speed_limit_mbps": "inf"}, 0),
            ({"download_speed_limit_mbps": "1e999"}, 0),
            ({"download_speed_limit_mbps": True}, 0),
        ]
        for values, expected in cases:
            with self.subTest(values=values):
                self.assertEqual(get_download_speed_limit_bps(StubSettings(values)), expected)

    def test_none_settings_uses_get_settings(self):
        stub = StubSettings({"download_speed_limit_mbps": 7})
        with patch("utils.settings.get_settings", return_value=stub):
            self.assertEqual(get_download_speed_limit_bps(), 7_000_000)
            self.assertEqual(get_download_speed_limit_bps(None), 7_000_000)

    def test_fractional_getters_and_clamp(self):
        self.assertEqual(clamp_download_speed_limit_mbps(12.9), 12.9)
        self.assertEqual(clamp_download_speed_limit_mbps("12.9"), 12.9)
        self.assertEqual(clamp_download_speed_limit_mbps(25), 25.0)
        self.assertEqual(clamp_download_speed_limit_mbps(0), 0.0)
        self.assertEqual(clamp_download_speed_limit_mbps(-1), 0.0)
        self.assertEqual(clamp_download_speed_limit_mbps(5000), 1000.0)
        for bad in (None, True, False, "", "garbage", "nan", "inf", "-inf", "1e999",
                    float("nan"), float("inf")):
            with self.subTest(value=repr(bad)):
                self.assertEqual(clamp_download_speed_limit_mbps(bad), 0.0)
        stub = StubSettings({"download_speed_limit_mbps": 12.25})
        self.assertEqual(get_download_speed_limit_mbps(stub), 12.25)
        self.assertEqual(get_download_speed_limit_bps(stub), 12_250_000)
        # A sub-integer cap must stay > 0 bps (old-binary fallback guard
        # treats any positive bps as capped).
        tiny = StubSettings({"download_speed_limit_mbps": 0.015})
        self.assertEqual(get_download_speed_limit_bps(tiny), 15_000)
        self.assertGreater(get_download_speed_limit_bps(tiny), 0)

    def test_format_helper(self):
        self.assertEqual(format_download_speed_limit_mbps(0), "Unlimited")
        self.assertEqual(format_download_speed_limit_mbps(25), "25.00 MB/s")
        self.assertEqual(format_download_speed_limit_mbps(12.5), "12.50 MB/s")
        self.assertEqual(format_download_speed_limit_mbps(1000), "1000.00 MB/s")
        # Half-up display: the 0.015 MB/s tick shows as 0.02, not 0.01.
        self.assertEqual(format_download_speed_limit_mbps(0.015), "0.02 MB/s")
        self.assertEqual(format_download_speed_limit_mbps("garbage"), "Unlimited")


class TestSpeedObservationHelper(unittest.TestCase):
    """record_download_speed_observation_bps: learned scalar only."""

    def test_valid_observation_persists_ceiling_peak_only(self):
        stub = StubSettings({
            "download_speed_limit_mbps": 12.5,
            "download_speed_max_mbps": 15,
            "download_speed_range_mode": "manual",
        })
        self.assertTrue(record_download_speed_observation_bps(stub, 15_000_000))
        self.assertEqual(stub._values["download_speed_observed_max_mbps"], 15)
        # Ceiling to integer MB/s: 15,000,001 bps is 16 MB/s of range.
        self.assertTrue(record_download_speed_observation_bps(stub, 15_000_001))
        self.assertEqual(stub._values["download_speed_observed_max_mbps"], 16)
        # A lower valid sample is accepted but never lowers the peak.
        self.assertTrue(record_download_speed_observation_bps(stub, 9_000_000))
        self.assertEqual(stub._values["download_speed_observed_max_mbps"], 16)
        # The configured limit, manual max and mode are never rewritten.
        self.assertEqual(stub._values["download_speed_limit_mbps"], 12.5)
        self.assertEqual(stub._values["download_speed_max_mbps"], 15)
        self.assertEqual(stub._values["download_speed_range_mode"], "manual")
        self.assertEqual(get_download_speed_observed_max_mbps(stub), 16)

    def test_invalid_observations_write_nothing(self):
        stub = StubSettings({"download_speed_observed_max_mbps": 22})
        bad = [
            0, -1, -15_000_000, float("nan"), float("inf"), float("-inf"),
            "nan", "inf", "1e999", "garbage", "", None, True, False,
            1_000_000_001, 2_000_000_000, object(),
        ]
        for value in bad:
            with self.subTest(value=repr(value)):
                self.assertFalse(record_download_speed_observation_bps(stub, value))
                self.assertEqual(stub._values["download_speed_observed_max_mbps"], 22)
        # Exactly at the 1000 MB/s bound is still acceptable.
        self.assertTrue(record_download_speed_observation_bps(stub, 1_000_000_000))
        self.assertEqual(stub._values["download_speed_observed_max_mbps"], 1000)

    def test_clear_observation_touches_only_learned_scalar(self):
        stub = StubSettings({
            "download_speed_limit_mbps": 12.5,
            "download_speed_max_mbps": 15,
            "download_speed_range_mode": "auto",
            "download_speed_observed_max_mbps": 37,
        })
        self.assertTrue(clear_download_speed_observation(stub))
        self.assertEqual(stub._values["download_speed_observed_max_mbps"], 0)
        self.assertEqual(stub._values["download_speed_limit_mbps"], 12.5)
        self.assertEqual(stub._values["download_speed_max_mbps"], 15)
        self.assertEqual(stub._values["download_speed_range_mode"], "auto")
        self.assertEqual(get_download_speed_auto_range_max_mbps(stub), 20)


class TestSpeedRangeHelpers(unittest.TestCase):
    def test_manual_max_normalization_bounds(self):
        self.assertEqual(normalize_download_speed_max_mbps(15), 15)
        self.assertEqual(normalize_download_speed_max_mbps(1), 1)
        self.assertEqual(normalize_download_speed_max_mbps(1000), 1000)
        self.assertEqual(normalize_download_speed_max_mbps(0), 1)
        self.assertEqual(normalize_download_speed_max_mbps(5000), 1000)
        self.assertEqual(normalize_download_speed_max_mbps("15.9"), 15)
        for bad in (None, True, "", "garbage", "nan", "inf", float("nan"), float("inf")):
            with self.subTest(value=repr(bad)):
                self.assertEqual(normalize_download_speed_max_mbps(bad), 20)
        self.assertEqual(get_download_speed_max_mbps(StubSettings({})), 20)
        self.assertEqual(get_download_speed_max_mbps(StubSettings({"download_speed_max_mbps": "nan"})), 20)

    def test_mode_and_effective_range_expansion(self):
        # Missing/invalid mode defaults to Auto (20 MB/s until observed).
        self.assertEqual(get_download_speed_range_mode(StubSettings({})), "auto")
        self.assertEqual(get_download_speed_range_mode(StubSettings({"download_speed_range_mode": "bogus"})), "auto")
        self.assertEqual(get_download_speed_range_mode(StubSettings({"download_speed_range_mode": "MANUAL"})), "manual")
        self.assertEqual(get_download_speed_auto_range_max_mbps(StubSettings({})), 20)
        self.assertEqual(
            get_download_speed_auto_range_max_mbps(StubSettings({"download_speed_observed_max_mbps": 37})), 37
        )
        self.assertEqual(
            get_download_speed_auto_range_max_mbps(StubSettings({"download_speed_observed_max_mbps": "garbage"})), 20
        )
        # Manual 15 with a current 25 MB/s limit: range expands to 25 --
        # the limit itself is never lowered by the smaller manual max.
        manual = StubSettings({
            "download_speed_range_mode": "manual",
            "download_speed_max_mbps": 15,
            "download_speed_limit_mbps": 25,
        })
        self.assertEqual(get_download_speed_effective_range_max_mbps(manual), 25.0)
        manual_low = StubSettings({
            "download_speed_range_mode": "manual",
            "download_speed_max_mbps": 15,
            "download_speed_limit_mbps": 7.5,
        })
        self.assertEqual(get_download_speed_effective_range_max_mbps(manual_low), 15.0)
        # Auto 37 beats a 12.5 limit; Auto default 20 expands to a 33 limit.
        auto = StubSettings({
            "download_speed_observed_max_mbps": 37,
            "download_speed_limit_mbps": 12.5,
        })
        self.assertEqual(get_download_speed_effective_range_max_mbps(auto), 37.0)
        auto_default = StubSettings({"download_speed_limit_mbps": 33})
        self.assertEqual(get_download_speed_effective_range_max_mbps(auto_default), 33.0)
        unlimited = StubSettings({"download_speed_range_mode": "manual", "download_speed_max_mbps": 15})
        self.assertEqual(get_download_speed_effective_range_max_mbps(unlimited), 15.0)

    def test_slider_tick_conversions_fine_at_15(self):
        self.assertEqual(DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS, 1000)
        # 1000 ticks over 15 MB/s -> 0.015 MB/s granularity.
        self.assertEqual(download_speed_slider_tick_to_mbps(0, 15), 0.0)
        self.assertEqual(download_speed_slider_tick_to_mbps(1, 15), 0.015)
        self.assertEqual(download_speed_slider_tick_to_mbps(500, 15), 7.5)
        self.assertEqual(download_speed_slider_tick_to_mbps(1000, 15), 15.0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0, 15), 0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(7.5, 15), 500)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(15, 15), 1000)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(12.9, 15), 860)
        self.assertEqual(download_speed_slider_tick_to_mbps(860, 15), 12.9)
        # Any positive value renders at tick >= 1 (never falsely
        # Unlimited at tick 0, where the user could not clear it);
        # exactly zero stays tick 0.
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0.015, 1000), 1)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0.0004, 1000), 1)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0.015, 20), 1)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0, 1000), 0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0.0, 15), 0)
        # At the full 1000 MB/s range ticks are 1 MB/s again.
        self.assertEqual(download_speed_slider_tick_to_mbps(1, 1000), 1.0)
        # Out-of-range/invalid inputs clamp instead of raising.
        self.assertEqual(download_speed_slider_tick_to_mbps(99999, 15), 15.0)
        self.assertEqual(download_speed_slider_tick_to_mbps("nan", 15), 0.0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick("inf", 15), 0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(5, "garbage"), 250)


class TestRegionDisplayHelper(unittest.TestCase):
    def test_preset_short_codes(self):
        self.assertEqual(format_download_region(141), "maa2")
        self.assertEqual(format_download_region(1), "ord1")
        self.assertEqual(format_download_region(5), "fra2")
        self.assertEqual(format_download_region(52), "syd1")
        for _label, cid in STEAM_DOWNLOAD_REGIONS:
            if cid:
                code = format_download_region(cid)
                self.assertNotEqual(code, f"cell {cid}")
                self.assertNotIn("(", code)

    def test_auto_and_custom(self):
        self.assertEqual(format_download_region(0), "Auto")
        self.assertEqual(format_download_region(None), "Auto")
        self.assertEqual(format_download_region("garbage"), "Auto")
        self.assertEqual(format_download_region(-1), "Auto")
        self.assertEqual(format_download_region(77), "cell 77")
        self.assertEqual(format_download_region(999999), "cell 999999")

    def test_resolve_download_region_cell_preview_save_agreement(self):
        # Single resolver for preview + save: blank/invalid custom is
        # Auto (0), never the previously stored region.
        self.assertEqual(resolve_download_region_cell("custom", ""), 0)
        self.assertEqual(resolve_download_region_cell("custom", "   "), 0)
        self.assertEqual(resolve_download_region_cell("custom", "abc"), 0)
        self.assertEqual(resolve_download_region_cell("custom", "77"), 77)
        self.assertEqual(resolve_download_region_cell("custom", " 141 "), 141)
        self.assertEqual(resolve_download_region_cell(141, ""), 141)
        self.assertEqual(resolve_download_region_cell(0, ""), 0)
        self.assertEqual(resolve_download_region_cell(-3, ""), 0)
        self.assertEqual(resolve_download_region_cell("garbage", ""), 0)
        self.assertEqual(resolve_download_region_cell(None, ""), 0)

    def test_no_invented_blr_preset(self):
        labels = " ".join(label for label, _cid in STEAM_DOWNLOAD_REGIONS).lower()
        self.assertNotIn("blr", labels)
        self.assertNotIn("bangalore", labels)
        self.assertNotIn("(blr", labels)


class TestMaxDownloadsNormalize(unittest.TestCase):
    def test_non_finite_and_invalid_fall_back_to_8(self):
        bad = [
            "inf", "-inf", "Infinity", "nan", "NaN", "1e999", "-1e999",
            float("inf"), float("-inf"), float("nan"),
            "garbage", "", "   ", None, True, False, object(),
        ]
        for value in bad:
            with self.subTest(value=repr(value)):
                self.assertEqual(normalize_max_downloads(value), 8)

    def test_finite_values_truncated_and_bounded(self):
        cases = [
            (1, 1), (8, 8), (30, 30), (31, 30), (999, 30),
            (0, 1), (-5, 1), ("0", 1), ("999", 30),
            (12.9, 12), ("12.9", 12), (" 20 ", 20), ("2e1", 20),
        ]
        for value, expected in cases:
            with self.subTest(value=repr(value)):
                self.assertEqual(normalize_max_downloads(value), expected)

    def test_default_is_normalized_too(self):
        self.assertEqual(normalize_max_downloads("garbage", default=3), 3)
        self.assertEqual(normalize_max_downloads(None, default=999), 30)
        self.assertEqual(normalize_max_downloads("inf", default="junk"), 8)


class TestDownloadPolicyWidgets(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="download-policy-test-")
        self._dialogs = []
        self._counter = 0

    def tearDown(self):
        from PyQt6.QtWidgets import QApplication

        for dlg in self._dialogs:
            try:
                dlg.close()
                dlg.deleteLater()
            except Exception:
                pass
        self._dialogs.clear()
        QApplication.instance().processEvents()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_dialog(self, values=None, initial_tab="Downloads"):
        from PyQt6.QtCore import QSettings
        from ui.dialogs.settings import SettingsDialog

        self._counter += 1
        s = QSettings(
            os.path.join(self.tmp, f"settings{self._counter}.ini"),
            QSettings.Format.IniFormat,
        )
        for key, val in (values or {}).items():
            s.setValue(key, val)
        with patch("utils.settings.get_settings", return_value=s), \
             patch("ui.dialog_titlebar.get_settings", return_value=s), \
             patch("ui.dialogs.settings.get_settings", return_value=s):
            dlg = SettingsDialog(initial_tab=initial_tab)
        self._dialogs.append(dlg)
        return dlg, s

    def _tab_index(self, dlg, label):
        for i in range(dlg.tab_widget.count()):
            if dlg.tab_widget.tabText(i) == label:
                return i
        self.fail(f"tab {label!r} not found")

    def _goto_tab(self, dlg, label):
        dlg.tab_widget.setCurrentIndex(self._tab_index(dlg, label))
        self.app.processEvents()

    def _set_engine(self, dlg, engine_key):
        idx = dlg.download_engine_combo.findData(engine_key)
        self.assertGreaterEqual(idx, 0)
        dlg.download_engine_combo.setCurrentIndex(idx)
        self.app.processEvents()

    def test_no_auto_tune_ui_and_omega_toggles(self):
        from PyQt6.QtWidgets import QLabel

        dlg, _s = self._make_dialog(
            {"download_speed_limit_mbps": 25, "max_downloads": 9}
        )
        # Default engine is omega_factor: concurrency disabled, speed enabled.
        self.assertIsNone(getattr(dlg, "auto_tune_checkbox", None))
        texts = [w.text() for w in dlg.findChildren(QLabel)]
        joined = " ".join(texts).lower()
        self.assertNotIn("auto adapting", joined)
        self.assertNotIn("learned", joined)
        self.assertNotIn("learning", joined)

        speed = dlg.download_speed_limit_slider
        # Fixed 0..1000 ticks over the effective range: no Auto sample yet
        # -> 20 MB/s default, expanded to the current 25 MB/s limit, so
        # the limit sits at the top tick (1000) of a 25 MB/s range.
        self.assertEqual(speed.minimum(), 0)
        self.assertEqual(speed.maximum(), 1000)
        self.assertEqual(speed.singleStep(), 1)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 25.0)
        self.assertEqual(speed.value(), 1000)
        self.assertTrue(speed.isEnabled())
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "25.00 MB/s")
        # Auto is the default mode; the manual spinbox is preserved but
        # disabled while Auto drives the range.
        self.assertTrue(dlg.download_speed_limit_auto_checkbox.isChecked())
        self.assertTrue(dlg.download_speed_limit_auto_checkbox.isEnabled())
        self.assertEqual(dlg.download_speed_limit_max_spinbox.value(), 20)
        self.assertFalse(dlg.download_speed_limit_max_spinbox.isEnabled())
        self.assertTrue(dlg.download_speed_limit_auto_reset_btn.isEnabled())
        range_hint = dlg.download_speed_limit_range_hint_lbl.text()
        self.assertIn("Auto range", range_hint)
        self.assertIn("20.00 MB/s", range_hint)
        self.assertIn("not your line capacity", range_hint)

        max_slider = dlg.max_downloads_slider
        self.assertEqual(max_slider.value(), 9)
        self.assertFalse(max_slider.isEnabled())
        self.assertIn("DDM only", dlg.max_downloads_label.text())
        self.assertIn("Not used by omega_factor", dlg.max_downloads_hint_lbl.text())
        self.assertIn("DepotDownloaderMod", dlg.max_downloads_slider.toolTip())
        self.assertIn("next download job", dlg.max_downloads_slider.toolTip())

        self.assertIn("omega_factor only", dlg.download_speed_limit_hint_lbl.text())
        self.assertIn("Unlimited", dlg.download_speed_limit_hint_lbl.text())
        self.assertIn("1,000,000 bytes", dlg.download_speed_limit_slider.toolTip())
        self.assertIn("next download job", dlg.download_speed_limit_slider.toolTip())

    def test_unlimited_label_at_zero(self):
        dlg, _s = self._make_dialog({"download_speed_limit_mbps": 0})
        self.assertEqual(dlg.download_speed_limit_slider.value(), 0)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "Unlimited")
        # Default Auto range is 20 MB/s: tick 500 is 10.00 MB/s, tick 1 is
        # 0.02 MB/s (visibly distinct from Unlimited's tick 0).
        self.assertEqual(dlg._download_speed_limit_range_mbps, 20.0)
        dlg.download_speed_limit_slider.setValue(500)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "10.00 MB/s")
        dlg.download_speed_limit_slider.setValue(1)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "0.02 MB/s")
        dlg.download_speed_limit_slider.setValue(0)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "Unlimited")

    def test_speed_slider_accessible_name_description_and_buddy(self):
        dlg, _s = self._make_dialog({"download_speed_limit_mbps": 25})
        slider = dlg.download_speed_limit_slider
        # Visible label is the slider's buddy.
        self.assertIs(dlg.download_speed_limit_label.buddy(), slider)
        # Accessible name carries the current value; description carries
        # decimal MB/s, 0 = Unlimited and next-job timing.
        self.assertIn("25.00 MB/s", slider.accessibleName())
        desc = slider.accessibleDescription().lower()
        self.assertIn("decimal", desc)
        self.assertIn("1,000,000", slider.accessibleDescription())
        self.assertIn("unlimited", desc)
        self.assertIn("next download job", desc)
        self.assertIn("decimal megabytes per second", dlg.download_speed_limit_val_lbl.accessibleDescription().lower())
        self.assertIn("25.00 decimal megabytes per second", dlg.download_speed_limit_val_lbl.accessibleDescription().lower())

        slider.setValue(0)
        self.assertIn("Unlimited", slider.accessibleName())
        self.assertIn("unlimited", dlg.download_speed_limit_val_lbl.accessibleDescription().lower())

        # Tick 500 of the 25 MB/s expanded range is 12.50 MB/s (2 decimals).
        slider.setValue(500)
        self.assertIn("12.50 MB/s", slider.accessibleName())
        self.assertIn("12.50 decimal megabytes per second", dlg.download_speed_limit_val_lbl.accessibleDescription().lower())

    def test_ddm_initial_state_and_save_preserves_disabled_speed(self):
        dlg, s = self._make_dialog(
            {
                "download_engine": "depotdownloader",
                "download_speed_limit_mbps": 33,
                "max_downloads": 5,
            }
        )
        self.assertTrue(dlg.max_downloads_slider.isEnabled())
        self.assertEqual(dlg.max_downloads_slider.value(), 5)
        self.assertFalse(dlg.download_speed_limit_slider.isEnabled())
        # 33 MB/s over the expanded 33 MB/s range is the top tick.
        self.assertEqual(dlg._download_speed_limit_range_mbps, 33.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "33.00 MB/s")
        self.assertIn("Omega only", dlg.download_speed_limit_label.text())
        self.assertIn("DepotDownloaderMod", dlg.download_speed_limit_hint_lbl.text())
        self.assertIn("no speed cap is applied", dlg.download_speed_limit_hint_lbl.text())
        self.assertIn("next download job", dlg.download_speed_limit_slider.toolTip())
        # Range controls are Omega-only too, but keep their values.
        self.assertFalse(dlg.download_speed_limit_auto_checkbox.isEnabled())
        self.assertFalse(dlg.download_speed_limit_max_spinbox.isEnabled())
        self.assertFalse(dlg.download_speed_limit_auto_reset_btn.isEnabled())
        self.assertIn("DepotDownloaderMod", dlg.download_speed_limit_range_hint_lbl.text())

        dlg._save_download_settings()
        self.assertEqual(s.value("max_downloads", 0, type=int), 5)
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 33.0)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 20)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "auto")
        self.assertEqual(get_download_speed_limit_bps(s), 33_000_000)

    def test_engine_switch_in_advanced_updates_downloads_controls(self):
        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA, get_selected_download_engine

        dlg, s = self._make_dialog(
            {"download_speed_limit_mbps": 42, "max_downloads": 13}
        )
        self.assertFalse(dlg.max_downloads_slider.isEnabled())
        self.assertTrue(dlg.download_speed_limit_slider.isEnabled())

        self._goto_tab(dlg, "Advanced")
        self.assertEqual(dlg.download_engine_combo.currentData(), ENGINE_OMEGA)
        # No auto-tune UI anywhere in Settings (Downloads or Advanced/workshop).
        from PyQt6.QtWidgets import QLabel

        joined = " ".join(w.text() for w in dlg.findChildren(QLabel)).lower()
        self.assertNotIn("auto adapting", joined)
        self.assertNotIn("learned", joined)
        self.assertIsNone(getattr(dlg, "workshop_auto_tune_checkbox", None))
        self._set_engine(dlg, ENGINE_DDM)
        self.assertEqual(get_selected_download_engine(s), ENGINE_DDM)
        self.assertTrue(dlg.max_downloads_slider.isEnabled())
        self.assertFalse(dlg.download_speed_limit_slider.isEnabled())
        self.assertFalse(dlg.download_speed_limit_auto_checkbox.isEnabled())
        self.assertFalse(dlg.download_speed_limit_max_spinbox.isEnabled())
        self.assertFalse(dlg.download_speed_limit_auto_reset_btn.isEnabled())
        self.assertEqual(dlg.max_downloads_slider.value(), 13)
        # Tick 1000 of the expanded 42 MB/s range = the preserved 42 MB/s.
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)
        self.assertIn("DepotDownloaderMod only", dlg.max_downloads_hint_lbl.text())
        self.assertIn("Not supported by DepotDownloaderMod", dlg.download_speed_limit_hint_lbl.text())

        self._set_engine(dlg, ENGINE_OMEGA)
        self.assertFalse(dlg.max_downloads_slider.isEnabled())
        self.assertTrue(dlg.download_speed_limit_slider.isEnabled())
        self.assertTrue(dlg.download_speed_limit_auto_checkbox.isEnabled())
        self.assertEqual(dlg.max_downloads_slider.value(), 13)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)

        dlg._save_download_settings()
        self.assertEqual(s.value("max_downloads", 0, type=int), 13)
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 42.0)

    def test_workshop_concurrency_engine_gating_live_toggle_and_preserves(self):
        from PyQt6.QtWidgets import QLabel

        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA

        dlg, s = self._make_dialog(
            {
                "download_engine": ENGINE_DDM,
                "enable_workshop_downloader": True,
                "manifest_provider": "hubcap",  # provider supports Workshop
                "workshop_max_downloads": 11,
                "workshop_steam_enabled": True,
                "download_speed_limit_mbps": 42,  # global Omega cap (Downloads tab)
                "max_downloads": 9,
            },
            initial_tab="Advanced",
        )
        # Lazy build under DDM with workshop on: fixed count is enabled.
        self.assertTrue(dlg.enable_workshop_downloader_checkbox.isChecked())
        slider = dlg.workshop_max_dl_slider
        self.assertTrue(slider.isEnabled())
        self.assertEqual(slider.value(), 11)
        self.assertIn("DepotDownloaderMod only", dlg.workshop_max_dl_hint_lbl.text())
        self.assertFalse(hasattr(dlg, "workshop_auto_tune_checkbox"))
        joined = " ".join(w.text() for w in dlg.findChildren(QLabel)).lower()
        self.assertNotIn("auto adapting", joined)
        self.assertNotIn("learned", joined)

        slider.setValue(13)
        self.assertEqual(dlg.workshop_max_dl_val_lbl.text(), "13")

        # Live selector switch to Omega: disabled/grey, value preserved,
        # explanation points at the global Omega speed limit (no
        # duplicate workshop cap).
        self._set_engine(dlg, ENGINE_OMEGA)
        self.assertFalse(slider.isEnabled())
        self.assertFalse(dlg.workshop_max_dl_val_lbl.isEnabled())
        self.assertEqual(slider.value(), 13)
        self.assertIn("DDM only", dlg.workshop_max_dl_label.text())
        hint = dlg.workshop_max_dl_hint_lbl.text()
        self.assertIn("global Omega speed limit", hint)
        self.assertIn("no separate workshop cap", hint)
        self.assertIn("global Omega", slider.toolTip())
        self.assertIn("kept unchanged", slider.toolTip())
        # Steam integration / cell id remain governed by the workshop
        # toggle alone, not by the engine.
        self.assertTrue(dlg.workshop_steam_checkbox.isEnabled())
        self.assertTrue(dlg.workshop_cell_id_input.isEnabled())

        # Back to DDM: re-enabled, value untouched.
        self._set_engine(dlg, ENGINE_DDM)
        self.assertTrue(slider.isEnabled())
        self.assertEqual(slider.value(), 13)
        self.assertIn("DepotDownloaderMod only", dlg.workshop_max_dl_hint_lbl.text())

        # Saving while Omega-selected preserves the disabled count (and
        # leaves the unbuilt Downloads prefs alone).
        self._set_engine(dlg, ENGINE_OMEGA)
        dlg._save_download_settings()
        self.assertEqual(s.value("workshop_max_downloads", 0, type=int), 13)
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 42.0)
        self.assertEqual(s.value("max_downloads", 0, type=int), 9)

    def test_workshop_concurrency_lazy_build_omega_and_workshop_off(self):
        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA

        # Advanced first built (lazily) while Omega is already selected.
        dlg, _s = self._make_dialog(
            {
                "download_engine": ENGINE_OMEGA,
                "enable_workshop_downloader": True,
                "manifest_provider": "hubcap",
                "workshop_max_downloads": 17,
            },
            initial_tab="Downloads",
        )
        self._goto_tab(dlg, "Advanced")
        self.assertFalse(dlg.workshop_max_dl_slider.isEnabled())
        self.assertEqual(dlg.workshop_max_dl_slider.value(), 17)
        self.assertIn("global Omega speed limit", dlg.workshop_max_dl_hint_lbl.text())

        # Workshop off gates the slider under either engine.
        dlg2, _s2 = self._make_dialog(
            {
                "download_engine": ENGINE_DDM,
                "enable_workshop_downloader": False,
                "manifest_provider": "hubcap",
                "workshop_max_downloads": 7,
            },
            initial_tab="Advanced",
        )
        self.assertTrue(dlg2.enable_workshop_downloader_checkbox.isEnabled())
        self.assertFalse(dlg2.enable_workshop_downloader_checkbox.isChecked())
        self.assertFalse(dlg2.workshop_max_dl_slider.isEnabled())
        self.assertEqual(dlg2.workshop_max_dl_slider.value(), 7)
        self.assertIn("Workshop downloader is off", dlg2.workshop_max_dl_hint_lbl.text())

        self._set_engine(dlg2, ENGINE_OMEGA)
        self.assertFalse(dlg2.workshop_max_dl_slider.isEnabled())
        self.assertIn("global Omega speed limit", dlg2.workshop_max_dl_hint_lbl.text())

    def test_unbuilt_downloads_page_not_forced_and_save_preserves_prefs(self):
        from core.download_engine import ENGINE_DDM
        from ui.dialogs.settings_tabs.downloads_tab import refresh_download_policy_controls

        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 44,
                "download_speed_max_mbps": 15,
                "download_speed_range_mode": "manual",
                "download_speed_observed_max_mbps": 37,
                "max_downloads": 17,
                "auto_max_downloads": True,  # legacy pref: must stay untouched
            },
            initial_tab="ASSella",
        )
        self.assertIsNone(getattr(dlg, "max_downloads_slider", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_slider", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_max_spinbox", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_auto_checkbox", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_auto_reset_btn", None))
        # Refreshing with the page unbuilt is a safe no-op...
        refresh_download_policy_controls(dlg)
        self.assertIsNone(getattr(dlg, "max_downloads_slider", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_max_spinbox", None))

        # ...and so is switching the engine from Advanced.
        self._goto_tab(dlg, "Advanced")
        self._set_engine(dlg, ENGINE_DDM)
        self.assertIsNone(getattr(dlg, "max_downloads_slider", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_slider", None))
        self.assertIsNone(getattr(dlg, "download_speed_limit_max_spinbox", None))

        dlg._save_download_settings()
        self.assertEqual(s.value("max_downloads", 0, type=int), 17)
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 44.0)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 15)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "manual")
        self.assertEqual(s.value("download_speed_observed_max_mbps", 0, type=int), 37)
        self.assertTrue(s.value("auto_max_downloads", False, type=bool))

        # Opening Downloads afterwards builds it with the DDM state applied.
        self._goto_tab(dlg, "Downloads")
        self.assertTrue(dlg.max_downloads_slider.isEnabled())
        self.assertEqual(dlg.max_downloads_slider.value(), 17)
        self.assertFalse(dlg.download_speed_limit_slider.isEnabled())
        # Manual 15 expanded to the current 44 MB/s limit -> top tick.
        self.assertEqual(dlg._download_speed_limit_range_mbps, 44.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)
        self.assertEqual(dlg.download_speed_limit_max_spinbox.value(), 15)
        self.assertFalse(dlg.download_speed_limit_auto_checkbox.isChecked())

    def test_refresh_safe_after_widget_destroyed(self):
        from PyQt6 import sip
        from PyQt6.QtCore import QCoreApplication, QEvent

        from ui.dialogs.settings_tabs.downloads_tab import refresh_download_policy_controls

        dlg, _s = self._make_dialog({"download_speed_limit_mbps": 10})
        speed = dlg.download_speed_limit_slider
        speed.deleteLater()
        # Force actual C++ destruction (plain processEvents may leave the
        # DeferredDelete event pending) and prove the widget is gone
        # BEFORE refreshing.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertTrue(sip.isdeleted(speed))
        # Destroyed widget: refresh must skip it without raising, and still
        # update the surviving controls.
        refresh_download_policy_controls(dlg)
        self.assertFalse(dlg.max_downloads_slider.isEnabled())

    def test_invalid_stored_values_clamped_on_build(self):
        dlg, _s = self._make_dialog(
            {"download_speed_limit_mbps": "garbage", "max_downloads": "garbage"}
        )
        self.assertEqual(dlg.download_speed_limit_slider.value(), 0)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "Unlimited")
        self.assertEqual(dlg.max_downloads_slider.value(), 8)

        dlg2, _s2 = self._make_dialog(
            {"download_speed_limit_mbps": 5000, "max_downloads": 999}
        )
        self.assertEqual(dlg2.download_speed_limit_slider.value(), 1000)
        self.assertEqual(dlg2.download_speed_limit_val_lbl.text(), "1000.00 MB/s")
        self.assertEqual(dlg2.max_downloads_slider.value(), 30)
        # Invalid manual-max/mode/observed values fall back safely too.
        dlg2b, _s2b = self._make_dialog(
            {
                "download_speed_limit_mbps": "nan",
                "download_speed_max_mbps": "inf",
                "download_speed_range_mode": "bogus",
                "download_speed_observed_max_mbps": "nan",
            }
        )
        self.assertEqual(dlg2b.download_speed_limit_max_spinbox.value(), 20)
        self.assertTrue(dlg2b.download_speed_limit_auto_checkbox.isChecked())
        self.assertEqual(dlg2b._download_speed_limit_range_mbps, 20.0)
        self.assertIn("default maximum", dlg2b.download_speed_limit_range_hint_lbl.text())

        # Non-finite stored values must not break the lazy page build:
        # int(float("inf")) raises OverflowError, not ValueError.
        dlg3, _s3 = self._make_dialog(
            {"download_speed_limit_mbps": "nan", "max_downloads": "inf"}
        )
        self.assertEqual(dlg3.max_downloads_slider.value(), 8)
        self.assertEqual(dlg3.max_downloads_val_lbl.text(), "8")
        self.assertEqual(dlg3.download_speed_limit_slider.value(), 0)
        self.assertEqual(dlg3.download_speed_limit_val_lbl.text(), "Unlimited")

    def test_region_custom_blank_preview_matches_save(self):
        dlg, s = self._make_dialog({"download_cell_id": 141})
        custom_idx = dlg.download_region_combo.findData("custom")
        dlg.download_region_combo.setCurrentIndex(custom_idx)
        # Blank custom previews as Auto (not the stored maa2)...
        self.assertIn("region: Auto", dlg.download_region_hint_lbl.text())
        self.assertIn("next download job", dlg.download_region_hint_lbl.text())
        dlg.download_cell_id_input.setText("77")
        self.assertIn("cell 77", dlg.download_region_hint_lbl.text())
        dlg.download_cell_id_input.setText("")
        self.assertIn("region: Auto", dlg.download_region_hint_lbl.text())
        # ...and saves exactly as previewed.
        dlg._save_download_settings()
        self.assertEqual(s.value("download_cell_id", -1, type=int), 0)

    def test_engine_note_capped_refusal_and_live_cap_flips(self):
        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA
        from ui.dialogs.settings_tabs.advanced_tab import (
            install_download_engine_note_cap_sync,
            refresh_download_engine_note,
        )

        dlg, _s = self._make_dialog(
            {"download_engine": ENGINE_OMEGA, "download_speed_limit_mbps": 25},
            initial_tab="Downloads",
        )
        with patch("core.download_engine.find_omega_binary", return_value=None):
            self._goto_tab(dlg, "Advanced")
            note = dlg.download_engine_status_note
            # Capped + missing worker: refusal, NOT an automatic fallback.
            # Threshold-only wording: no exact limit that could go stale.
            self.assertIn("download speed limit is configured", note.text())
            self.assertNotIn("25 MB/s", note.text())
            self.assertIn("refused", note.text())
            self.assertNotIn("automatically fall back", note.text())
            # Cap sync installed once; reinstalling must not stack handlers.
            self.assertIs(dlg._engine_note_cap_slider, dlg.download_speed_limit_slider)
            handler_before = dlg._engine_note_cap_handler
            install_download_engine_note_cap_sync(dlg)
            install_download_engine_note_cap_sync(dlg)
            self.assertIs(dlg._engine_note_cap_handler, handler_before)

            # Live cap flips from the Downloads page update the note.
            self._goto_tab(dlg, "Downloads")
            dlg.download_speed_limit_slider.setValue(0)
            self.assertIn("automatically", note.text())
            self.assertIn("fall back", note.text())
            self.assertIn("No speed limit is configured", note.text())
            # Tick 5 over the 25 MB/s range is a fractional 0.125 MB/s cap:
            # still capped (no integer truncation to 0/unlimited).
            dlg.download_speed_limit_slider.setValue(5)
            self.assertIn("refused", note.text())
            self.assertIn("download speed limit is configured", note.text())
            self.assertNotIn("5 MB/s", note.text())
            self.assertNotIn("0.13 MB/s", note.text())

            # Engine switches still refresh the note correctly.
            self._goto_tab(dlg, "Advanced")
            self._set_engine(dlg, ENGINE_DDM)
            self.assertIn("DepotDownloaderMod (Legacy .NET runtime)", note.text())
            self._set_engine(dlg, ENGINE_OMEGA)
            self.assertIn("refused", note.text())

        with patch("core.download_engine.find_omega_binary", return_value="/fake/omega_factor"):
            refresh_download_engine_note(dlg)
            self.assertIn("Active engine: omega_factor (/fake/omega_factor)", note.text())

    def test_engine_note_capped_value_change_no_stale_limit_both_orders(self):
        # 5 -> 20 MB/s is not a zero crossing, so no refresh runs; the
        # warning must therefore not carry an exact (now stale) limit in
        # either lazy-build order, and reinstalling the sync must not
        # stack an extra receiver/handler.
        from core.download_engine import ENGINE_OMEGA
        from ui.dialogs.settings_tabs.advanced_tab import (
            install_download_engine_note_cap_sync,
        )

        for order in ("downloads_first", "advanced_first"):
            with self.subTest(order=order):
                with patch("core.download_engine.find_omega_binary", return_value=None):
                    if order == "downloads_first":
                        dlg, _s = self._make_dialog(
                            {
                                "download_engine": ENGINE_OMEGA,
                                "download_speed_limit_mbps": 5,
                            },
                            initial_tab="Downloads",
                        )
                        self._goto_tab(dlg, "Advanced")
                    else:
                        dlg, _s = self._make_dialog(
                            {
                                "download_engine": ENGINE_OMEGA,
                                "download_speed_limit_mbps": 5,
                            },
                            initial_tab="Advanced",
                        )
                        self._goto_tab(dlg, "Downloads")

                    note = dlg.download_engine_status_note
                    slider = dlg.download_speed_limit_slider
                    # 5 MB/s over the default 20 MB/s Auto range is tick 250.
                    self.assertEqual(dlg._download_speed_limit_range_mbps, 20.0)
                    self.assertEqual(slider.value(), 250)
                    self.assertIs(dlg._engine_note_cap_slider, slider)
                    handler_before = dlg._engine_note_cap_handler
                    self.assertIn("download speed limit is configured", note.text())
                    self.assertIn("refused", note.text())
                    self.assertNotIn("5 MB/s", note.text())

                    # Tick 1000 of the 20 MB/s range = 20 MB/s (5 -> 20 is
                    # not a zero crossing, so the note is not refreshed).
                    slider.setValue(1000)
                    self.app.processEvents()
                    self.assertIn("download speed limit is configured", note.text())
                    self.assertIn("refused", note.text())
                    self.assertNotIn("5 MB/s", note.text())
                    self.assertNotIn("20 MB/s", note.text())

                    # No extra receiver stacked by reinstall attempts.
                    install_download_engine_note_cap_sync(dlg)
                    install_download_engine_note_cap_sync(dlg)
                    self.assertIs(dlg._engine_note_cap_handler, handler_before)
                    self.assertIs(dlg._engine_note_cap_slider, slider)

    def test_manual_max_15_gives_fine_fractional_slider(self):
        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 7.5,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 15,
                "download_speed_observed_max_mbps": 99,
            }
        )
        spin = dlg.download_speed_limit_max_spinbox
        self.assertEqual(spin.minimum(), 1)
        self.assertEqual(spin.maximum(), 1000)
        self.assertEqual(spin.value(), 15)
        self.assertTrue(spin.isEnabled())
        self.assertFalse(dlg.download_speed_limit_auto_checkbox.isChecked())
        # Manual 15 (not the observed 99) drives the range; 7.5 is mid-scale.
        self.assertEqual(dlg._download_speed_limit_range_mbps, 15.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 500)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "7.50 MB/s")
        hint = dlg.download_speed_limit_range_hint_lbl.text()
        self.assertIn("Manual max 15.00 MB/s", hint)
        self.assertIn("does not cap downloads", hint)
        self.assertIn("0–15.00 MB/s", hint)
        # Fine granularity: one tick is 0.015 MB/s (shown 0.02 at 2dp).
        dlg.download_speed_limit_slider.setValue(1)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "0.02 MB/s")
        dlg.download_speed_limit_slider.setValue(250)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "3.75 MB/s")

        # Passive learning updates only the learned scalar; it must not
        # erase the manual override or move the manual range.
        self.assertTrue(record_download_speed_observation_bps(s, 120_000_000))
        self.assertEqual(spin.value(), 15)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 15.0)

        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 3.75)
        self.assertEqual(get_download_speed_limit_bps(s), 3_750_000)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 15)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "manual")
        self.assertEqual(s.value("download_speed_observed_max_mbps", 0, type=int), 120)

    def test_manual_max_below_limit_expands_range_without_changing_limit(self):
        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 25,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 15,
            }
        )
        spin = dlg.download_speed_limit_max_spinbox
        # Range expanded to the current 25 MB/s limit (not silently cut
        # to the manual 15); the limit sits at the top tick.
        self.assertEqual(dlg._download_speed_limit_range_mbps, 25.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)
        hint = dlg.download_speed_limit_range_hint_lbl.text()
        self.assertIn("expanded to 25.00 MB/s", hint)
        self.assertIn("limit itself is unchanged", hint)

        spin.setValue(10)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 25.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1000)
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 25.0)

        spin.setValue(50)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 50.0)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 500)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "25.00 MB/s")
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 25.0)

        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 25.0)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 50)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "manual")

    def test_untouched_save_preserves_exact_tiny_cap_auto20(self):
        # Stored 0.015 MB/s at the default Auto 20 MB/s range has no
        # exact tick (tick 1 displays 0.02 MB/s).  Opening and saving
        # without touching the slider must not quantize it to 0.02.
        dlg, s = self._make_dialog({"download_speed_limit_mbps": 0.015})
        self.assertEqual(dlg._download_speed_limit_range_mbps, 20.0)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertEqual(dlg.download_speed_limit_slider.value(), 1)  # display only
        dlg._save_download_settings()
        self.assertEqual(get_download_speed_limit_bps(s), 15_000)
        self.assertAlmostEqual(
            s.value("download_speed_limit_mbps", 0, type=float), 0.015, places=12
        )

    def test_exact_cap_preserved_across_range_changes_until_slider_moves(self):
        # Stored 12.9 MB/s at a 1000 MB/s range displays at tick 13, but
        # the exact pending scalar (and its label) must stay 12.9 across
        # manual-max, Auto/manual and Reset-estimate changes.  Only a
        # genuine slider move may quantize/change the cap.
        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 12.9,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 1000,
            }
        )
        slider = dlg.download_speed_limit_slider
        spin = dlg.download_speed_limit_max_spinbox
        self.assertEqual(dlg._download_speed_limit_range_mbps, 1000.0)
        self.assertEqual(slider.value(), 13)  # nearest tick, display only
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "12.90 MB/s")
        self.assertIn("12.90 MB/s", slider.accessibleName())

        spin.setValue(15)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 15.0)
        self.assertEqual(slider.value(), 860)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "12.90 MB/s")
        self.assertIn("12.90 MB/s", dlg.download_speed_limit_range_hint_lbl.text())

        dlg.download_speed_limit_auto_checkbox.setChecked(True)
        self.app.processEvents()
        self.assertEqual(dlg._download_speed_limit_range_mbps, 20.0)
        self.assertEqual(slider.value(), 645)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "12.90 MB/s")

        dlg.download_speed_limit_auto_reset_btn.click()
        self.app.processEvents()
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)

        dlg.download_speed_limit_auto_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertEqual(dlg._download_speed_limit_range_mbps, 15.0)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)

        # No slider move yet: saving preserves 12.9 exactly while the
        # new mode/manual/reset state persists alongside it.
        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 12.9)
        self.assertEqual(get_download_speed_limit_bps(s), 12_900_000)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 15)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "manual")
        self.assertEqual(s.value("download_speed_observed_max_mbps", -1, type=int), 0)

        # A genuine slider move quantizes to the tick grid as chosen.
        slider.setValue(500)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 7.5)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "7.50 MB/s")
        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 7.5)
        self.assertEqual(get_download_speed_limit_bps(s), 7_500_000)

    def test_exact_cap_preserved_under_ddm_and_subtick_engine_note(self):
        from core.download_engine import ENGINE_DDM, ENGINE_OMEGA
        from ui.dialogs.settings_tabs.advanced_tab import refresh_download_engine_note

        # DDM: disabled slider still holds the exact value; an untouched
        # save must not requantize 12.9 at the 1000 MB/s range to 13.
        dlg, s = self._make_dialog(
            {
                "download_engine": ENGINE_DDM,
                "download_speed_limit_mbps": 12.9,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 1000,
            }
        )
        self.assertFalse(dlg.download_speed_limit_slider.isEnabled())
        self.assertEqual(dlg.download_speed_limit_slider.value(), 13)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 12.9)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "12.90 MB/s")
        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 12.9)
        self.assertEqual(get_download_speed_limit_bps(s), 12_900_000)

        # Sub-tick exact cap (0.015 at a 1000 MB/s range renders at the
        # minimum positive tick 1, never tick 0/Unlimited) is still
        # capped for the missing-worker engine note.
        dlg2, _s2 = self._make_dialog(
            {
                "download_engine": ENGINE_OMEGA,
                "download_speed_limit_mbps": 0.015,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 1000,
            }
        )
        slider2 = dlg2.download_speed_limit_slider
        self.assertEqual(slider2.value(), 1)
        self.assertEqual(dlg2._download_speed_limit_pending_mbps, 0.015)
        with patch("core.download_engine.find_omega_binary", return_value=None):
            self._goto_tab(dlg2, "Advanced")
            note = dlg2.download_engine_status_note
            self.assertIn("download speed limit is configured", note.text())
            self.assertIn("refused", note.text())
            self._goto_tab(dlg2, "Downloads")
            dlg2.download_speed_limit_max_spinbox.setValue(15)
            self.assertEqual(dlg2._download_speed_limit_pending_mbps, 0.015)
            self.assertEqual(slider2.value(), 1)  # display tick only
            refresh_download_engine_note(dlg2)
            self.assertIn("refused", note.text())
            # Genuine move to tick 0 chooses Unlimited exactly.
            slider2.setValue(0)
            self.app.processEvents()
            self.assertEqual(dlg2._download_speed_limit_pending_mbps, 0.0)
            self.assertIn("No speed limit is configured", note.text())

    def test_positive_subtick_cap_renders_tick1_and_zero_clears_it(self):
        # 0.015 MB/s at a 1000 MB/s range is below one tick: it must
        # render at tick 1 (not tick 0/Unlimited, where setting 0 could
        # never emit valueChanged to clear it), keep its exact pending
        # scalar across range switches, and clear exactly on setValue(0).
        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 0.015,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 1000,
            }
        )
        slider = dlg.download_speed_limit_slider
        spin = dlg.download_speed_limit_max_spinbox
        self.assertEqual(dlg._download_speed_limit_range_mbps, 1000.0)
        self.assertGreaterEqual(slider.value(), 1)
        self.assertEqual(slider.value(), 1)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "0.02 MB/s")
        self.assertNotEqual(dlg.download_speed_limit_val_lbl.text(), "Unlimited")

        # Untouched save at this range still preserves 15_000 bps.
        dlg._save_download_settings()
        self.assertEqual(get_download_speed_limit_bps(s), 15_000)

        # Range switches preserve the exact scalar (display tick follows).
        spin.setValue(15)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertEqual(slider.value(), 1)
        spin.setValue(1000)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertEqual(slider.value(), 1)
        dlg.download_speed_limit_auto_checkbox.setChecked(True)
        self.app.processEvents()
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertGreaterEqual(slider.value(), 1)
        dlg.download_speed_limit_auto_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.015)
        self.assertEqual(slider.value(), 1)

        # Explicit move to tick 0 clears the cap and saves Unlimited.
        slider.setValue(0)
        self.assertEqual(dlg._download_speed_limit_pending_mbps, 0.0)
        self.assertEqual(dlg.download_speed_limit_val_lbl.text(), "Unlimited")
        dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 0.0)
        self.assertEqual(get_download_speed_limit_bps(s), 0)

        # Zero remains tick 0 / Unlimited (positive-minimum rule is not
        # applied to an exact zero).
        self.assertEqual(slider.value(), 0)
        self.assertEqual(download_speed_limit_mbps_to_slider_tick(0, 1000), 0)

    def test_auto_observed_estimate_reset_and_no_network(self):
        import socket

        from ui.dialogs.settings import SettingsDialog

        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 0,
                "download_speed_max_mbps": 15,
                "download_speed_observed_max_mbps": 37,
            }
        )
        auto_cb = dlg.download_speed_limit_auto_checkbox
        spin = dlg.download_speed_limit_max_spinbox
        self.assertTrue(auto_cb.isChecked())
        self.assertFalse(spin.isEnabled())
        self.assertEqual(spin.value(), 15)
        self.assertEqual(dlg._download_speed_limit_range_mbps, 37.0)
        hint = dlg.download_speed_limit_range_hint_lbl.text()
        self.assertIn("37.00 MB/s", hint)
        self.assertIn("CDN/proxy", hint)
        self.assertIn("not your line capacity", hint)

        def _no_network():
            raise AssertionError("speed UI must not open network connections")

        with patch.object(socket.socket, "connect", side_effect=_no_network), \
             patch.object(socket, "create_connection", side_effect=_no_network):
            auto_cb.setChecked(False)
            self.app.processEvents()
            self.assertTrue(spin.isEnabled())
            self.assertEqual(dlg._download_speed_limit_range_mbps, 15.0)
            self.assertIn("Manual max 15.00 MB/s", dlg.download_speed_limit_range_hint_lbl.text())

            auto_cb.setChecked(True)
            self.app.processEvents()
            self.assertFalse(spin.isEnabled())
            self.assertEqual(dlg._download_speed_limit_range_mbps, 37.0)

            dlg.download_speed_limit_auto_reset_btn.click()
            self.app.processEvents()
            self.assertEqual(dlg._download_speed_limit_range_mbps, 20.0)
            self.assertIn("default maximum", dlg.download_speed_limit_range_hint_lbl.text())
            self.assertEqual(spin.value(), 15)

            dlg._save_download_settings()
        self.assertEqual(s.value("download_speed_observed_max_mbps", -1, type=int), 0)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 15)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "auto")
        self.assertEqual(s.value("download_speed_limit_mbps", -1, type=float), 0.0)

        # A later passive observation is reflected on the next Settings open.
        self.assertTrue(record_download_speed_observation_bps(s, 44_000_000))
        with patch("utils.settings.get_settings", return_value=s), \
             patch("ui.dialog_titlebar.get_settings", return_value=s), \
             patch("ui.dialogs.settings.get_settings", return_value=s):
            dlg2 = SettingsDialog(initial_tab="Downloads")
        self._dialogs.append(dlg2)
        self.assertEqual(dlg2._download_speed_limit_range_mbps, 44.0)
        self.assertIn("44.00 MB/s", dlg2.download_speed_limit_range_hint_lbl.text())

    def test_range_handlers_not_stacked_by_refresh(self):
        import ui.dialogs.settings_tabs.downloads_tab as downloads_tab
        from ui.dialogs.settings_tabs.downloads_tab import refresh_download_policy_controls

        dlg, _s = self._make_dialog({"download_speed_limit_mbps": 0})
        for _ in range(3):
            refresh_download_policy_controls(dlg)
        original = downloads_tab.refresh_download_speed_range_hint
        with patch.object(downloads_tab, "refresh_download_speed_range_hint", wraps=original) as spy:
            dlg.download_speed_limit_auto_checkbox.setChecked(False)
            self.app.processEvents()
            # One toggle recomputes (and re-hints) exactly once.
            self.assertEqual(spy.call_count, 1)
            dlg.download_speed_limit_auto_checkbox.setChecked(True)
            self.app.processEvents()
            self.assertEqual(spy.call_count, 2)

    def test_destroyed_range_widgets_refresh_and_save_safe(self):
        from PyQt6 import sip
        from PyQt6.QtCore import QCoreApplication, QEvent

        from ui.dialogs.settings_tabs.downloads_tab import refresh_download_policy_controls

        dlg, s = self._make_dialog(
            {
                "download_speed_limit_mbps": 7.5,
                "download_speed_range_mode": "manual",
                "download_speed_max_mbps": 15,
                "download_speed_observed_max_mbps": 37,
            }
        )
        for widget in (
            dlg.download_speed_limit_max_spinbox,
            dlg.download_speed_limit_auto_checkbox,
            dlg.download_speed_limit_auto_reset_btn,
            dlg.download_speed_limit_range_hint_lbl,
        ):
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertTrue(sip.isdeleted(dlg.download_speed_limit_max_spinbox))
        refresh_download_policy_controls(dlg)
        dlg._save_download_settings()
        # Destroyed range widgets are skipped; stored prefs survive.
        self.assertEqual(s.value("download_speed_limit_mbps", 0, type=float), 7.5)
        self.assertEqual(s.value("download_speed_max_mbps", 0, type=int), 15)
        self.assertEqual(s.value("download_speed_range_mode", "", type=str), "manual")
        self.assertEqual(s.value("download_speed_observed_max_mbps", 0, type=int), 37)

    def test_region_display_and_hint(self):
        dlg, s = self._make_dialog({"download_cell_id": 141})
        self.assertEqual(dlg.download_region_combo.currentData(), 141)
        self.assertTrue(dlg.download_cell_id_input.isHidden())
        hint = dlg.download_region_hint_lbl.text()
        self.assertIn("maa2", hint)
        self.assertIn("does not guarantee", hint)

        auto_idx = dlg.download_region_combo.findData(0)
        dlg.download_region_combo.setCurrentIndex(auto_idx)
        self.assertIn("region: Auto", dlg.download_region_hint_lbl.text())

        custom_idx = dlg.download_region_combo.findData("custom")
        dlg.download_region_combo.setCurrentIndex(custom_idx)
        self.assertFalse(dlg.download_cell_id_input.isHidden())
        dlg.download_cell_id_input.setText("77")
        self.assertIn("cell 77", dlg.download_region_hint_lbl.text())

        dlg._save_download_settings()
        self.assertEqual(s.value("download_cell_id", 0, type=int), 77)


if __name__ == "__main__":
    unittest.main(verbosity=2)
