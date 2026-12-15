#!/usr/bin/env python3
"""Tests for DownloadPlanPreview / format_plan_preview_line / run_plan_preview.

run_plan_preview is exercised with a fake omega_plan patched at
core.omega_query.omega_plan (imported lazily inside the function).
No network, no Qt beyond offscreen import safety.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_plan_preview.py
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import OmegaQueryResult  # noqa: E402
from core.tasks.prepared_download import (  # noqa: E402
    DownloadPlanPreview,
    PreparedDepot,
    PreparedDownload,
    format_plan_preview_line,
    run_plan_preview,
)

MiB = 1024 * 1024


def _depot(depot_id="481", gid="222", validate=False, filelist_path=None,
           manifest_file_path="/tmp/manifests/481_222.manifest",
           download_dir="/tmp/out", depot_keys_path="k.txt"):
    return PreparedDepot(
        depot_id=depot_id,
        manifest_id=gid,
        manifest_file_path=manifest_file_path,
        depot_keys_path=depot_keys_path,
        download_dir=download_dir,
        size=1000,
        validate=validate,
        filelist_path=filelist_path,
    )


def _prepared(depots, download_dir="/tmp/out"):
    return PreparedDownload(
        depots=tuple(depots),
        app_id="480",
        download_dir=download_dir,
    )


def _ok(data):
    return OmegaQueryResult(ok=True, data=data, returncode=0)


FULL_DATA = {
    "fetch_wire_bytes": 2 * MiB,
    "total_bytes": 5 * MiB,
    "reused_bytes": 1 * MiB,
    "skipped_bytes": 512 * 1024,
    "staging_peak_bytes": 3 * MiB,
    "would_remove": ["old/a.txt", "old/b.txt"],
    "pruning_deferred": True,
    "unknown_legacy": [999],
}


class FormatPlanPreviewLineTests(unittest.TestCase):
    def test_fresh_install_shows_peak_when_no_other_clauses(self):
        preview = DownloadPlanPreview(
            fetch_wire_bytes=2 * MiB,
            total_bytes=2 * MiB,
            reused_bytes=0,
            skipped_bytes=0,
            staging_peak_bytes=2 * MiB,
        )
        self.assertEqual(
            format_plan_preview_line(preview),
            "Plan: 2.00 MiB to download (peak staging: 2.00 MiB)",
        )

    def test_delta_clauses_in_order(self):
        preview = DownloadPlanPreview(
            fetch_wire_bytes=2 * MiB,
            total_bytes=5 * MiB,
            reused_bytes=1 * MiB,
            skipped_bytes=512 * 1024,
            staging_peak_bytes=3 * MiB,
            would_remove=("old/a.txt", "old/b.txt"),
            pruning_deferred=True,
        )
        self.assertEqual(
            format_plan_preview_line(preview),
            "Plan: 2.00 MiB to download (1.00 MiB reused locally; "
            "512.00 KiB up-to-date; 2 old file(s) to remove; "
            "pruning deferred (selective); peak staging: 3.00 MiB)",
        )

    def test_zero_fetch_with_reuse(self):
        preview = DownloadPlanPreview(
            fetch_wire_bytes=0,
            total_bytes=1 * MiB,
            reused_bytes=1 * MiB,
            skipped_bytes=0,
            staging_peak_bytes=0,
        )
        self.assertEqual(
            format_plan_preview_line(preview),
            "Plan: 0.00 B to download (1.00 MiB reused locally)",
        )

    def test_peak_equal_to_fetch_hidden_when_other_clauses_exist(self):
        preview = DownloadPlanPreview(
            fetch_wire_bytes=2 * MiB,
            total_bytes=3 * MiB,
            reused_bytes=1 * MiB,
            skipped_bytes=0,
            staging_peak_bytes=2 * MiB,
        )
        self.assertEqual(
            format_plan_preview_line(preview),
            "Plan: 2.00 MiB to download (1.00 MiB reused locally)",
        )


class RunPlanPreviewTests(unittest.TestCase):
    def test_happy_path_parses_and_forwards_kwargs(self):
        captured = {}

        def fake_omega(out_dir, depots, *, manifest_files, **kw):
            captured["out_dir"] = out_dir
            captured["depots"] = list(depots)
            captured["manifest_files"] = list(manifest_files)
            captured["kw"] = kw
            return _ok(dict(FULL_DATA))

        prepared = _prepared(
            [
                _depot("481", "222"),
                _depot(
                    "229006",
                    "555",
                    manifest_file_path="/tmp/manifests/229006_555.manifest",
                ),
            ]
        )
        with patch("core.omega_query.omega_plan", fake_omega):
            result = run_plan_preview(prepared, app_id="480")

        self.assertIsNotNone(result)
        self.assertEqual(result.fetch_wire_bytes, 2 * MiB)
        self.assertEqual(result.total_bytes, 5 * MiB)
        self.assertEqual(result.reused_bytes, 1 * MiB)
        self.assertEqual(result.skipped_bytes, 512 * 1024)
        self.assertEqual(result.staging_peak_bytes, 3 * MiB)
        self.assertEqual(result.would_remove, ("old/a.txt", "old/b.txt"))
        self.assertTrue(result.pruning_deferred)
        self.assertEqual(result.unknown_legacy, ("999",))
        self.assertEqual(captured["out_dir"], "/tmp/out")
        self.assertEqual(captured["depots"], ["481", "229006"])
        self.assertEqual(
            captured["manifest_files"],
            ["/tmp/manifests/481_222.manifest", "/tmp/manifests/229006_555.manifest"],
        )
        self.assertEqual(captured["kw"]["depotkeys_file"], "k.txt")
        self.assertIs(captured["kw"]["validate"], False)
        self.assertEqual(captured["kw"]["timeout"], 15.0)
        self.assertEqual(captured["kw"]["app_id"], "480")
        self.assertIsNone(captured["kw"]["filelist"])

    def test_skips_without_calling_omega(self):
        cases = [
            _prepared([]),
            _prepared([_depot(validate=True)]),
            _prepared([_depot(manifest_file_path="")]),
            _prepared([_depot(manifest_file_path=None)], download_dir=""),
        ]
        # Last case also needs the depot's own download_dir empty.
        cases[-1] = _prepared(
            [_depot(manifest_file_path="/tmp/m.manifest", download_dir="")],
            download_dir="",
        )
        for prepared in cases:
            with patch("core.omega_query.omega_plan") as mock_omega:
                self.assertIsNone(run_plan_preview(prepared))
                mock_omega.assert_not_called()

    def test_filelist_union_and_single_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            fl1 = Path(tmp) / "fl1.txt"
            fl1.write_text("a.dll\nshared.dll\n", encoding="utf-8")
            fl2 = Path(tmp) / "fl2.txt"
            fl2.write_text("b.dll\nshared.dll\n\n", encoding="utf-8")
            captured = {}

            def fake_omega(_out, _depots, *, manifest_files, filelist=None, **_kw):
                captured["filelist"] = filelist
                if filelist:
                    captured["lines"] = Path(filelist).read_text(
                        encoding="utf-8"
                    ).splitlines()
                return _ok(dict(FULL_DATA))

            prepared = _prepared(
                [
                    _depot("481", "222", filelist_path=str(fl1)),
                    _depot(
                        "229006",
                        "555",
                        manifest_file_path="/tmp/manifests/229006_555.manifest",
                        filelist_path=str(fl2),
                    ),
                ]
            )
            with patch("core.omega_query.omega_plan", fake_omega):
                result = run_plan_preview(prepared)
            self.assertIsNotNone(result)
            self.assertEqual(captured["lines"], ["a.dll", "shared.dll", "b.dll"])
            # Union temp dir cleaned up after the call.
            self.assertFalse(Path(captured["filelist"]).exists())

            # Single distinct path passes through directly.
            prepared_single = _prepared(
                [_depot("481", "222", filelist_path=str(fl1))]
            )
            with patch("core.omega_query.omega_plan", fake_omega):
                result = run_plan_preview(prepared_single)
            self.assertIsNotNone(result)
            self.assertEqual(captured["filelist"], str(fl1))

    def test_failures_return_none_without_raising(self):
        prepared = _prepared([_depot()])
        miss = OmegaQueryResult(
            ok=False, error_kind="binary_missing", detail="not found"
        )
        with patch("core.omega_query.omega_plan", return_value=miss):
            self.assertIsNone(run_plan_preview(prepared))

        with patch(
            "core.omega_query.omega_plan",
            return_value=OmegaQueryResult(ok=True, data="nope", returncode=0),
        ):
            self.assertIsNone(run_plan_preview(prepared))

        with patch(
            "core.omega_query.omega_plan",
            side_effect=RuntimeError("boom"),
        ):
            self.assertIsNone(run_plan_preview(prepared))

    def test_wrong_typed_fields_coerced(self):
        weird = _ok(
            {
                "fetch_wire_bytes": "12",
                "total_bytes": None,
                "reused_bytes": True,
                "would_remove": "notalist",
            }
        )
        with patch("core.omega_query.omega_plan", return_value=weird):
            result = run_plan_preview(_prepared([_depot()]))
        self.assertIsNotNone(result)
        self.assertEqual(result.fetch_wire_bytes, 12)
        self.assertEqual(result.total_bytes, 0)
        self.assertEqual(result.reused_bytes, 0)
        self.assertEqual(result.would_remove, ())


if __name__ == "__main__":
    unittest.main(verbosity=2)
