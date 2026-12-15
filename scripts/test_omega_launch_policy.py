#!/usr/bin/env python3
"""Targeted tests for the shared download launch policy.

Covers, hermetically (fake workers / captured argv only — no live Steam, no
real installs, no config or DB writes outside temp dirs):

* Omega: internal ``-auto-downloads`` defaults, NEVER a settings-derived
  ``-max-downloads``; explicit ``-speed-limit`` startup snapshot (including
  0) on fresh launches, startup resumes and proxy rotations; resume
  provenance (omitted flag preserves the saved spec).
* DDM: fixed ``max_downloads`` only, no autotune learning, no cap args.
* Prep opt-out: Omega prep does not even READ ``max_downloads`` /
  ``auto_max_downloads``.
* Labels: configured cap shown whenever > 0 (even below observed speed),
  requested region from the actual request (fresh argv cellid / saved spec
  / worker ``requested_cell_id`` telemetry), phase/heartbeat/pause labels
  keep cap+region; DDM labels carry region only.
* Capped-fallback guard: Omega selected + cap > 0 + no worker fails
  actionable everywhere instead of silently falling back to unlimited DDM;
  cap 0 and explicit DDM keep the historical fallback.
* Workshop + selective routes: same policy, proxy fail-closed on timeout
  for Omega, no LAN-cache discovery behind a proxy, old-worker speed-cap
  capability failures are actionable.
"""

import atexit
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_ROOT = tempfile.mkdtemp(prefix="omega-launch-policy-env-")
atexit.register(lambda: shutil.rmtree(_ROOT, ignore_errors=True))
_HOME = Path(_ROOT) / "home"
(_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_HOME / ".config").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_HOME)
os.environ["XDG_DATA_HOME"] = str(_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_HOME / ".config")
os.environ["XDG_RUNTIME_DIR"] = tempfile.gettempdir()
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import download_engine as de  # noqa: E402
import core.tasks.omega_download_task as omega_mod  # noqa: E402
from core.tasks.omega_download_task import OmegaDownloadTask  # noqa: E402
from core.tasks.prepared_download import PreparedDepot, PreparedDownload  # noqa: E402


class FakeSettings:
    """Minimal QSettings-shaped double recording every read key."""

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.reads = []

    def value(self, key, default=None, type=None):
        self.reads.append(key)
        val = self.values.get(key, default)
        if type is bool:
            if isinstance(val, str):
                return val.strip().lower() in ("true", "1", "yes")
            return bool(val)
        if type is int:
            try:
                return int(val)
            except (TypeError, ValueError):
                return default
        if type is str:
            return "" if val is None else str(val)
        return val

    def setValue(self, key, val):
        self.values[key] = val


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class TestPolicyHelpers(unittest.TestCase):
    def test_speed_limit_helper_decimal_zero_and_clamp(self):
        self.assertEqual(de.get_download_speed_limit_bps(FakeSettings()), 0)
        self.assertEqual(
            de.get_download_speed_limit_bps(
                FakeSettings({"download_speed_limit_mbps": 0})
            ),
            0,
        )
        self.assertEqual(
            de.get_download_speed_limit_bps(
                FakeSettings({"download_speed_limit_mbps": 5})
            ),
            5_000_000,
        )
        self.assertEqual(
            de.get_download_speed_limit_bps(
                FakeSettings({"download_speed_limit_mbps": 1000})
            ),
            1_000_000_000,
        )
        self.assertEqual(
            de.get_download_speed_limit_bps(
                FakeSettings({"download_speed_limit_mbps": 5000})
            ),
            1_000_000_000,
        )

    def test_speed_limit_fallback_sanitises_and_retains_fractional(self):
        # Primary helper unavailable/raising/unusable: the direct fallback
        # parse retains a valid fractional cap (never raises, never drops
        # to uncapped for a valid stored value)...
        for stored, expected in [
            (12.9, 12_900_000),
            ("2.5", 2_500_000),
            (0.015, 15_000),
            (5000, 1_000_000_000),
            (-3, 0),
        ]:
            with self.subTest(stored=stored):
                fs = FakeSettings({"download_speed_limit_mbps": stored})
                with patch(
                    "utils.settings.get_download_speed_limit_bps",
                    side_effect=RuntimeError("helper boom"),
                ):
                    self.assertEqual(de.get_download_speed_limit_bps(fs), expected)
        # ...and rejects nan/inf/bool/invalid stored values as unlimited,
        # exactly like the primary utils.settings path (no 1000 clamp).
        for stored in [float("nan"), float("inf"), "1e999", "nan", "inf",
                       True, "garbage", "", None]:
            with self.subTest(stored=stored):
                fs = FakeSettings({"download_speed_limit_mbps": stored})
                with patch(
                    "utils.settings.get_download_speed_limit_bps",
                    side_effect=RuntimeError("helper boom"),
                ):
                    self.assertEqual(de.get_download_speed_limit_bps(fs), 0)
        # A delegated helper returning nan/inf/bool falls back to the
        # stored fractional cap instead of raising or going uncapped.
        fs = FakeSettings({"download_speed_limit_mbps": 12.9})
        for bad in [float("nan"), float("inf"), True]:
            with self.subTest(delegated=bad):
                with patch(
                    "utils.settings.get_download_speed_limit_bps",
                    return_value=bad,
                ):
                    self.assertEqual(de.get_download_speed_limit_bps(fs), 12_900_000)
        # Cap formatters/policy reject non-finite safely (OverflowError
        # from int(inf) must not escape).
        self.assertEqual(de.format_speed_limit_mbps(float("inf")), "0")
        self.assertEqual(de.format_speed_limit_mbps(float("nan")), "0")
        self.assertEqual(de.speed_cap_suffix(float("inf")), "")
        self.assertEqual(de.OmegaLaunchPolicy(speed_limit_bps=float("inf")).speed_limit_bps, 0)
        self.assertEqual(de.OmegaLaunchPolicy(cell_id=float("inf")).cell_id, 0)

    def test_fixed_max_downloads_reads_no_autotune_state(self):
        fs = FakeSettings({"max_downloads": 13, "auto_max_downloads": True})
        self.assertEqual(de.get_fixed_max_downloads(fs), 13)
        self.assertNotIn("auto_max_downloads", fs.reads)
        self.assertEqual(
            de.get_fixed_max_downloads(FakeSettings({"max_downloads": 99})), 30
        )
        self.assertEqual(de.get_fixed_max_downloads(FakeSettings()), 8)

    def test_suffix_formatting(self):
        self.assertEqual(de.speed_cap_suffix(0), "")
        self.assertEqual(de.speed_cap_suffix(5_000_000), " (cap: 5 MB/s)")
        self.assertEqual(de.speed_cap_suffix(2_500_000), " (cap: 2.5 MB/s)")
        self.assertEqual(de.region_tag(141), "maa2")
        self.assertEqual(de.region_suffix(141), " | maa2")
        # Region is ALWAYS visible: Directory cell 0 reads Auto (the
        # request asked for no specific region — never a lock claim).
        self.assertEqual(de.region_suffix(0), " | Auto")
        self.assertEqual(de.region_tag(0), "Auto")
        self.assertEqual(de.region_tag(77), "cell 77")
        self.assertEqual(de.region_suffix(77), " | cell 77")
        self.assertEqual(de.region_tag(None), "N/A")
        self.assertEqual(de.region_tag("not-a-cell"), "N/A")
        # Non-Directory routes (explicit/LAN cache) win over any cell id.
        self.assertEqual(
            de.region_suffix(141, region_not_applicable=True), " | N/A"
        )

    def test_policy_snapshot_and_args(self):
        fs = FakeSettings(
            {"download_speed_limit_mbps": 3, "download_cell_id": 31}
        )
        policy = de.OmegaLaunchPolicy.snapshot(fs)
        self.assertEqual(policy.speed_limit_bps, 3_000_000)
        self.assertEqual(policy.cell_id, 31)
        self.assertEqual(policy.speed_limit_args(), ["-speed-limit", "3000000"])
        self.assertEqual(policy.auto_downloads_args(), ["-auto-downloads"])
        self.assertEqual(policy.cellid_args(), ["-cellid", "31"])
        self.assertEqual(policy.label_suffix(), " (cap: 3 MB/s) | sea1")
        # Explicit cell (saved-spec region) wins over the current setting.
        saved = de.OmegaLaunchPolicy.snapshot(fs, cell_id=141)
        self.assertEqual(saved.cell_id, 141)
        self.assertEqual(saved.region_suffix(), " | maa2")

    def test_proxy_redaction_masks_credentials_everywhere(self):
        url = "socks5h://alice:s3cret@127.0.0.1:1080"
        redacted = de.redact_proxy_url(url)
        self.assertNotIn("s3cret", redacted)
        self.assertIn("127.0.0.1", redacted)
        text = de.redact_proxy_text(f"Running omega -proxy {url} failed")
        self.assertNotIn("s3cret", text)
        self.assertNotIn("alice", text)
        self.assertEqual(de.redact_proxy_url(""), "")
        self.assertIsNone(de.redact_proxy_text(None))


class TestOmegaBuildersAndLabels(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-launch-test-")
        self.out_dir = os.path.join(self.tmp, "game")
        os.makedirs(self.out_dir)

    def _cmds(self, extra=None):
        # Structured prepared record (was fabricated DDM argv). The
        # record still carries max_downloads=13 to prove the Omega
        # builder never forwards it; extra=["-use-lancache"] maps to
        # the record's effective lancache flag.
        return PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_id="999",
                    manifest_file_path="481_999.manifest",
                    depot_keys_path="k.txt",
                    download_dir=self.out_dir,
                    cell_id=141,
                    max_downloads=13,
                    use_lancache="-use-lancache" in list(extra or []),
                ),
            ),
            app_id="480",
            download_dir=self.out_dir,
        )

    def test_fresh_argv_exact_policy_and_no_settings_reads(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        fs = FakeSettings({"max_downloads": 13, "auto_max_downloads": True})
        argv = task._build_argv(
            "/bin/omega", {"appid": "480"}, self._cmds(), None, fs,
            speed_limit_bps=5_000_000,
        )
        self.assertEqual(argv.count("-auto-downloads"), 1)
        self.assertNotIn("-max-downloads", argv)
        self.assertEqual(argv[argv.index("-speed-limit") + 1], "5000000")
        self.assertEqual(argv[argv.index("-cellid") + 1], "141")
        self.assertEqual(task._speed_limit_bps, 5_000_000)
        self.assertEqual(task._launch_cell_id, 141)
        # Explicit snapshot: the builder must not consult legacy settings.
        self.assertNotIn("max_downloads", fs.reads)
        self.assertNotIn("auto_max_downloads", fs.reads)

    def test_build_argv_unions_distinct_per_depot_filelists(self):
        fl1 = Path(self.tmp) / "fl1.txt"
        fl1.write_text("a.dll\nshared.dll\n", encoding="utf-8")
        fl2 = Path(self.tmp) / "fl2.txt"
        fl2.write_text("b.dll\nshared.dll\n", encoding="utf-8")

        def depot(did, gid, fl):
            return PreparedDepot(
                depot_id=did,
                manifest_id=gid,
                manifest_file_path=f"{did}_{gid}.manifest",
                depot_keys_path="k.txt",
                download_dir=self.out_dir,
                filelist_path=str(fl),
            )

        prepared = PreparedDownload(
            depots=(depot("481", "999", fl1), depot("229006", "888", fl2)),
            app_id="480",
            download_dir=self.out_dir,
        )
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        argv = task._build_argv(
            "/bin/omega", {"appid": "480"}, prepared, None, None,
            speed_limit_bps=0,
        )
        try:
            self.assertEqual(argv.count("-filelist"), 1)
            union_path = argv[argv.index("-filelist") + 1]
            self.assertEqual(
                Path(union_path).read_text(encoding="utf-8").splitlines(),
                ["a.dll", "shared.dll", "b.dll"],
            )
            self.assertEqual(task._union_filelist_path, union_path)
        finally:
            union_path = getattr(task, "_union_filelist_path", None)
            if union_path and os.path.exists(union_path):
                os.unlink(union_path)

        # Identical per-depot path passes through untouched (no union file).
        prepared_shared = PreparedDownload(
            depots=(depot("481", "999", fl1), depot("229006", "888", fl1)),
            app_id="480",
            download_dir=self.out_dir,
        )
        argv = task._build_argv(
            "/bin/omega", {"appid": "480"}, prepared_shared, None, None,
            speed_limit_bps=0,
        )
        self.assertEqual(argv.count("-filelist"), 1)
        self.assertEqual(argv[argv.index("-filelist") + 1], str(fl1))

    def test_fresh_argv_explicit_zero_and_settings_fallback(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        argv0 = task._build_argv(
            "/bin/omega", {"appid": "480"}, self._cmds(), None, None,
            speed_limit_bps=0,
        )
        self.assertEqual(argv0[argv0.index("-speed-limit") + 1], "0")
        fs = FakeSettings({"download_speed_limit_mbps": 4})
        argv4 = task._build_argv(
            "/bin/omega", {"appid": "480"}, self._cmds(), None, fs,
        )
        self.assertEqual(argv4[argv4.index("-speed-limit") + 1], "4000000")
        argv_none = task._build_argv(
            "/bin/omega", {"appid": "480"}, self._cmds(), None, None,
        )
        self.assertEqual(argv_none[argv_none.index("-speed-limit") + 1], "0")

    def test_resume_argv_provenance_omit_preserves_explicit_overrides(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        plain = task._build_resume_argv("/bin/omega", "k.txt", None)
        self.assertNotIn("-speed-limit", plain)
        zero = task._build_resume_argv("/bin/omega", "k.txt", None, speed_limit_bps=0)
        self.assertEqual(zero[zero.index("-speed-limit") + 1], "0")
        capped = task._build_resume_argv(
            "/bin/omega", "k.txt", "socks5h://127.0.0.1:1080", speed_limit_bps=5_000_000
        )
        self.assertEqual(capped[capped.index("-speed-limit") + 1], "5000000")
        self.assertNotIn("-max-downloads", capped)
        self.assertNotIn("-auto-downloads", capped)

    def test_label_formatting_exact(self):
        self.assertEqual(
            omega_mod._format_heartbeat(
                3 * 1024 * 1024, "downloading depot 481",
                speed_limit_bps=5_000_000, cell_id=141,
            ),
            "Speed: 3.0 MB/s (cap: 5 MB/s) | Downloading depot 481... | maa2",
        )
        # Cap is the CONFIGURED limit: shown even when speed is below it.
        below = omega_mod._format_heartbeat(
            1 * 1024 * 1024, "downloading depot 481",
            speed_limit_bps=5_000_000, cell_id=141,
        )
        self.assertIn("(cap: 5 MB/s)", below)
        self.assertEqual(
            omega_mod._format_heartbeat(
                0.0, "hashing big.pck", speed_limit_bps=5_000_000, cell_id=141
            ),
            "Hashing big.pck... (cap: 5 MB/s) | maa2",
        )
        self.assertEqual(
            omega_mod._format_heartbeat(0.0, "hashing big.pck"),
            "Hashing big.pck... | Auto",
        )
        # Region appended AFTER the ETA text, always present.
        self.assertTrue(
            de.format_speed_label(
                "3.0 MB/s", eta_text="1m 30s remaining", cell_id=0
            ).endswith("| ETA: 1m 30s remaining | Auto")
        )
        self.assertTrue(
            de.format_speed_label(
                "3.0 MB/s", eta_text="1m 30s remaining", cell_id=141
            ).endswith("| ETA: 1m 30s remaining | maa2")
        )
        self.assertTrue(
            de.format_speed_label(
                "3.0 MB/s", eta_text="1m 30s remaining", cell_id=77
            ).endswith("| ETA: 1m 30s remaining | cell 77")
        )
        task = OmegaDownloadTask()
        task._set_launch_snapshot(5_000_000, 141)
        self.assertEqual(
            task._paused_label(),
            "Paused | waiting to resume... (cap: 5 MB/s) | maa2",
        )

    def test_worker_telemetry_fields_are_authoritative(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        task._set_launch_snapshot(5_000_000, 141)
        task.process = MagicMock()
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1,
             "speed_limit_bps": 9_000_000, "current_concurrency": 4,
             "requested_cell_id": 0},
            {"type": "depot_started", "depot_id": 481, "total_bytes": 1000,
             "total_compressed_bytes": 500},
            {"type": "progress", "depot_id": 481, "completed_bytes": 10,
             "total_bytes": 1000, "wire_bytes_total": 5,
             "speed_limit_bps": 2_000_000, "current_concurrency": 6},
            {"type": "job_finished", "job_id": "j1", "success": True,
             "wire_bytes": 5},
        ]
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        self.assertTrue(task._read_events())
        # Latest progress cap wins; job_started cell 0 with no route field
        # clears the preset cell (never names the lost cellid) but the
        # segment stays visible as Auto.
        self.assertEqual(task._speed_limit_bps, 2_000_000)
        self.assertEqual(task._launch_cell_id, 0)
        self.assertEqual(task._label_suffix(), " (cap: 2 MB/s) | Auto")

    def test_worker_telemetry_absent_fields_preserve_snapshot(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        task._set_launch_snapshot(5_000_000, 141)
        task.process = MagicMock()
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1},
            {"type": "progress", "depot_id": 481, "completed_bytes": 10,
             "total_bytes": 1000, "wire_bytes_total": 5},
            {"type": "job_finished", "job_id": "j1", "success": True,
             "wire_bytes": 5},
        ]
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        self.assertTrue(task._read_events())
        self.assertEqual(task._speed_limit_bps, 5_000_000)
        self.assertEqual(task._launch_cell_id, 141)

    def test_saved_spec_cell_id_forms(self):
        game = Path(self.tmp) / "game"
        omega_dir = game / ".omega"
        omega_dir.mkdir(parents=True)

        def write(servers):
            spec = {
                "schema_version": 1,
                "status": "running",
                "saved_unix": 1700000000,
                "job_id": "j1",
                "request": {"app_id": 480, "depots": [], "servers": servers},
                "key_fingerprints": {},
            }
            (omega_dir / "job.json").write_text(json.dumps(spec))

        write({"Directory": {"cell_id": 141}})
        self.assertEqual(OmegaDownloadTask._saved_spec_cell_id(str(game)), 141)
        write({"kind": "directory", "cell_id": 31})
        self.assertEqual(OmegaDownloadTask._saved_spec_cell_id(str(game)), 31)
        write({"Lancache": None})
        self.assertEqual(OmegaDownloadTask._saved_spec_cell_id(str(game)), 0)
        self.assertEqual(
            OmegaDownloadTask._saved_spec_cell_id(str(Path(self.tmp) / "missing")), 0
        )

    def test_saved_spec_region_routes(self):
        game = Path(self.tmp) / "game"
        omega_dir = game / ".omega"
        omega_dir.mkdir(parents=True, exist_ok=True)

        def write(servers):
            spec = {
                "schema_version": 1,
                "status": "running",
                "saved_unix": 1700000000,
                "job_id": "j1",
                "request": {"app_id": 480, "depots": [], "servers": servers},
                "key_fingerprints": {},
            }
            (omega_dir / "job.json").write_text(json.dumps(spec))

        write({"Directory": {"cell_id": 0}})
        self.assertEqual(
            OmegaDownloadTask._saved_spec_region(str(game)), (0, False)
        )
        write({"Explicit": [{"host": "127.0.0.1"}]})
        self.assertEqual(
            OmegaDownloadTask._saved_spec_region(str(game)), (0, True)
        )
        write({"Lancache": None})
        self.assertEqual(
            OmegaDownloadTask._saved_spec_region(str(game)), (0, True)
        )
        self.assertEqual(
            OmegaDownloadTask._saved_spec_region(str(Path(self.tmp) / "missing")),
            (0, True),
        )

    def test_worker_server_source_routes(self):
        # Directory 0 -> Auto; Directory 141 -> maa2; explicit/LAN-cache
        # -> N/A even when a preset cell was snapshotted (never pretend
        # the selected cell was used on those routes).
        cases = [
            ("directory", 0, " | Auto"),
            ("directory", 141, " | maa2"),
            ("explicit", 0, " | N/A"),
            ("lancache", 0, " | N/A"),
        ]
        for route, cell, suffix in cases:
            with self.subTest(route=route, cell=cell):
                task = OmegaDownloadTask()
                task.download_dir = self.out_dir
                task._set_launch_snapshot(0, 141)
                task.process = MagicMock()
                lines = [
                    {"type": "job_started", "job_id": "j1", "depots": 1,
                     "speed_limit_bps": 0, "current_concurrency": 4,
                     "requested_cell_id": cell, "server_source": route},
                    {"type": "job_finished", "job_id": "j1", "success": True,
                     "wire_bytes": 0},
                ]
                task.process.stdout = io.BytesIO(
                    ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
                )
                self.assertTrue(task._read_events())
                self.assertEqual(task._label_suffix(), suffix)

    def test_build_argv_route_not_applicable(self):
        # Explicit CDN servers: N/A even though prep carried -cellid 141.
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        argv = task._build_argv(
            "/bin/omega", {"appid": "480", "cdn_servers": ["http://127.0.0.1:8080"]},
            self._cmds(), None, None, speed_limit_bps=0,
        )
        self.assertIn("-cdn-server", argv)
        self.assertEqual(task._label_suffix(), " | N/A")
        # LAN-cache without proxy: N/A.
        task2 = OmegaDownloadTask()
        task2.download_dir = self.out_dir
        argv2 = task2._build_argv(
            "/bin/omega", {"appid": "480"}, self._cmds(extra=["-use-lancache"]),
            None, None, speed_limit_bps=0,
        )
        self.assertIn("-use-lancache", argv2)
        self.assertEqual(task2._label_suffix(), " | N/A")
        # Plain Directory auto (no -cellid): Auto stays visible.
        task3 = OmegaDownloadTask()
        task3.download_dir = self.out_dir
        auto_cmd = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_id="999",
                    manifest_file_path="481_999.manifest",
                    depot_keys_path="k.txt",
                    download_dir=self.out_dir,
                ),
            ),
            app_id="480",
            download_dir=self.out_dir,
        )
        argv3 = task3._build_argv(
            "/bin/omega", {"appid": "480"}, auto_cmd, None, None,
            speed_limit_bps=0,
        )
        self.assertNotIn("-cellid", argv3)
        self.assertEqual(task3._label_suffix(), " | Auto")

    def test_actual_speed_label_widget_shows_region(self):
        # The real widget class TaskManager wires speed_update into
        # (main_window.speed_label is an ElidedLabel): resize it to a
        # realistic width, feed it through the task signal exactly as
        # TaskManager does, and assert the VISIBLE text carries the
        # region after the ETA — not just full_text.
        from ui.widgets.elided_label import ElidedLabel

        task = OmegaDownloadTask()
        task._set_launch_snapshot(0, 0)
        label = ElidedLabel("", enable_tooltip=False)
        label.resize(900, 40)
        label.setVisible(True)
        label.show()
        task.speed_update.connect(label.setText)
        text = de.format_speed_label(
            "12.3 MB/s", eta_text="1m 0s remaining",
            speed_limit_bps=task._speed_limit_bps, cell_id=task._launch_cell_id,
        )
        task._emit_speed(text)
        self.app.processEvents()
        self.assertTrue(label.isVisible())
        self.assertIn("Auto", label.text())
        self.assertTrue(label.full_text.endswith("| Auto"))
        self.assertLess(
            label.text().index("ETA:"), label.text().index("Auto")
        )
        # Explicit preset also survives on the real widget.
        task._set_launch_snapshot(5_000_000, 141)
        task._emit_speed(
            de.format_speed_label(
                "12.3 MB/s", eta_text="1m 0s remaining",
                speed_limit_bps=task._speed_limit_bps,
                cell_id=task._launch_cell_id,
            )
        )
        self.app.processEvents()
        self.assertIn("maa2", label.text())
        label.close()

    def test_actual_speed_label_widget_480px_preserves_suffix(self):
        # Reviewer regression: at a constrained 480px the opt-in speed
        # label must elide the variable phase/path head FIRST and keep
        # the fixed cap+region suffix visible in the RENDERED text
        # (label.text(), not the stored full_text). Default labels keep
        # plain right-elision (suffix clipped) — opt-in only.
        from ui.widgets.elided_label import ElidedLabel

        long_phase = (
            "Hashing /run/media/aiwin/SDCARD/SteamLibrary/steamapps/common/"
            "Monsters are Coming Rock & Road/Content/Paks/"
            "pakchunk0-Windows.ucas"
        )
        for cell_id, region in [(0, "Auto"), (141, "maa2")]:
            with self.subTest(region=region):
                label = ElidedLabel(
                    "", enable_tooltip=False, preserve_suffix=True
                )
                label.resize(480, 40)
                label.show()
                text = de.format_speed_label(
                    phase_text=f"{long_phase}...",
                    speed_limit_bps=5_000_000,
                    cell_id=cell_id,
                )
                label.setText(text)
                self.app.processEvents()
                visible = label.text()
                self.assertTrue(label.isVisible())
                self.assertIn("(cap: 5 MB/s)", visible)
                self.assertTrue(visible.endswith(f"| {region}"))
                self.assertLess(
                    visible.index("Hashing"), visible.index("(cap:")
                )
                # The long head really was elided, not just stored.
                self.assertNotEqual(visible, label.full_text)
                self.assertIn("Hashing", visible)
                label.close()
        # ETA form at 480px: cap + region still visible after the ETA.
        label = ElidedLabel("", enable_tooltip=False, preserve_suffix=True)
        label.resize(480, 40)
        label.show()
        label.setText(
            de.format_speed_label(
                "12.3 MB/s", eta_text="1m 0s remaining",
                speed_limit_bps=5_000_000, cell_id=141,
            )
        )
        self.app.processEvents()
        self.assertIn("(cap: 5 MB/s)", label.text())
        self.assertTrue(label.text().endswith("| maa2"))
        label.close()
        # Speed+cap+LONG phase form (cap sits BEFORE the phase in the
        # shared format): region+cap are parsed independently and
        # reassembled after the elided head — the old suffix-split made
        # the whole phase part of the "suffix" and lost Auto at 480px.
        for cell_id, region in [(0, "Auto"), (141, "maa2")]:
            with self.subTest(form="speed_cap_phase", region=region):
                label = ElidedLabel(
                    "", enable_tooltip=False, preserve_suffix=True
                )
                label.resize(480, 40)
                label.show()
                text = de.format_speed_label(
                    "12.3 MB/s",
                    phase_text=f"Downloading {long_phase}...",
                    speed_limit_bps=5_000_000,
                    cell_id=cell_id,
                )
                self.assertTrue(text.startswith("Speed: 12.3 MB/s (cap:"))
                label.setText(text)
                self.app.processEvents()
                visible = label.text()
                self.assertIn("(cap: 5 MB/s)", visible)
                self.assertTrue(visible.endswith(f"| {region}"))
                self.assertIn("Speed: 12.3 MB/s", visible)
                self.assertIn("Downloading", visible)
                self.assertNotEqual(visible, label.full_text)
                label.close()
        # Physically tiny width: region priority over cap (cap dropped,
        # region still rendered instead of right-elision losing both).
        tiny = ElidedLabel("", enable_tooltip=False, preserve_suffix=True)
        tiny.resize(100, 40)
        tiny.show()
        tiny.setText(
            de.format_speed_label(
                "12.3 MB/s",
                phase_text=f"Downloading {long_phase}...",
                speed_limit_bps=5_000_000,
                cell_id=0,
            )
        )
        self.app.processEvents()
        self.assertTrue(tiny.text().endswith("| Auto"))
        self.assertNotIn("(cap:", tiny.text())
        tiny.close()
        # Default (non-opt-in) labels are unchanged: right-elision clips
        # the tail at 480px.
        plain = ElidedLabel("", enable_tooltip=False)
        plain.resize(480, 40)
        plain.show()
        plain.setText(
            de.format_speed_label(
                phase_text=f"{long_phase}...",
                speed_limit_bps=5_000_000, cell_id=0,
            )
        )
        self.app.processEvents()
        self.assertIn("| Auto", plain.full_text)
        self.assertNotIn("Auto", plain.text())
        plain.close()

    # -- passive speed-range observation ---------------------------------

    def _note_at(self, task, t, ema, wire, mock_time):
        mock_time.return_value = float(t)
        task._note_passive_observation(ema, wire)

    def test_passive_observation_sustained_uncapped(self):
        # Candidate = THIS window's fresh-wire delta / elapsed:
        # (79M-10M) / 6s = 11.5 MB/s sustained, not any single EMA peak.
        task = OmegaDownloadTask()
        task._set_launch_snapshot(0, 0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 10_000_000, 10_000_000, mock_time)
            self._note_at(task, 102.0, 12_000_000, 34_000_000, mock_time)
            self._note_at(task, 104.0, 11_000_000, 56_000_000, mock_time)
            self._note_at(task, 106.0, 11_500_000, 79_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 4)
        self.assertGreaterEqual(task._passive_obs_active_s, 5.0)
        self.assertTrue(task._passive_observation_valid())
        self.assertEqual(task._passive_obs_candidate_bps, 11_500_000)
        self.assertEqual(task._passive_obs_best_bps, 11_500_000)
        # FakeSettings only: the real helper validates/writes the learned
        # scalar on this isolated double — never the real user config.
        fs = FakeSettings({"download_speed_limit_mbps": 5})
        self.assertTrue(task._persist_passive_speed_observation(fs))
        self.assertEqual(fs.values.get("download_speed_observed_max_mbps"), 12)
        # Manual/configured cap untouched by the observation.
        self.assertEqual(fs.values.get("download_speed_limit_mbps"), 5)
        self.assertEqual(task._configured_speed_limit_bps, 0)

    def test_passive_observation_spike_then_slow_averages_window(self):
        # Reviewer regression: a brief EMA spike followed by 6s of slow
        # transfer must persist the WINDOW average (1 MB/s here), never
        # the 100 MB/s spike sample.
        task = OmegaDownloadTask()
        task._set_launch_snapshot(0, 0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 100_000_000, 10_000_000, mock_time)
            self._note_at(task, 102.0, 1_000_000, 12_000_000, mock_time)
            self._note_at(task, 104.0, 1_000_000, 14_000_000, mock_time)
            self._note_at(task, 106.0, 1_000_000, 16_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 4)
        self.assertTrue(task._passive_observation_valid())
        self.assertEqual(task._passive_obs_candidate_bps, 1_000_000)
        self.assertEqual(task._passive_obs_best_bps, 1_000_000)
        fs = FakeSettings()
        self.assertTrue(task._persist_passive_speed_observation(fs))
        self.assertEqual(fs.values.get("download_speed_observed_max_mbps"), 1)

    def test_passive_observation_excludes_capped_paused_stalled(self):
        # Capped (any positive effective cap): excluded + window reset.
        task = OmegaDownloadTask()
        task._set_launch_snapshot(5_000_000, 0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 12_000_000, 1_000_000, mock_time)
            self._note_at(task, 102.0, 12_000_000, 2_000_000, mock_time)
            self._note_at(task, 104.0, 12_000_000, 3_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 0)
        self.assertEqual(task._passive_obs_candidate_bps, 0.0)
        self.assertFalse(task._passive_observation_valid())
        # Cap lifted by telemetry: fresh window accumulates (2s elapsed
        # so far — below the 5s bar, hence still invalid).
        task._set_effective_telemetry(speed_limit_bps=0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 200.0, 9_000_000, 4_000_000, mock_time)
            self._note_at(task, 201.0, 9_000_000, 5_000_000, mock_time)
            self._note_at(task, 202.0, 9_000_000, 6_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 3)
        self.assertEqual(task._passive_obs_active_s, 2.0)
        self.assertFalse(task._passive_observation_valid())
        # Pausing resets the window outright (toggle path, not just
        # samples that happen to arrive while paused).
        task.process = MagicMock()
        task.process.poll.return_value = None
        task.process.stdin = io.BytesIO()
        task.toggle_pause(True)
        self.assertEqual(task._passive_obs_samples, 0)
        self.assertEqual(task._passive_obs_candidate_bps, 0.0)
        task.toggle_pause(False)
        # First post-resume sample starts a NEW window; pre-pause
        # samples are never averaged across the pause.
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 210.0, 9_000_000, 7_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 1)
        self.assertEqual(task._passive_obs_active_s, 0.0)
        # No fresh wire bytes (verifying/preparing/stall): window reset.
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 211.0, 9_000_000, 7_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 0)
        # A long untracked gap restarts rather than averaging across it.
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 212.0, 9_000_000, 8_000_000, mock_time)
            self._note_at(task, 230.0, 9_000_000, 20_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 1)
        self.assertEqual(task._passive_obs_active_s, 0.0)
        self.assertFalse(task._passive_observation_valid())

    def test_passive_best_qualified_retained_through_stall_pause(self):
        # A qualified window's average survives active-window reset on
        # stall (unchanged wire) and pause, but ANY positive-cap sample
        # clears it (capped learning must never persist).
        task = OmegaDownloadTask()
        task._set_launch_snapshot(0, 0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 12_000_000, 10_000_000, mock_time)
            self._note_at(task, 102.0, 12_000_000, 34_000_000, mock_time)
            self._note_at(task, 104.0, 12_000_000, 58_000_000, mock_time)
            self._note_at(task, 106.0, 12_000_000, 82_000_000, mock_time)
        self.assertEqual(task._passive_obs_best_bps, 12_000_000)
        self.assertTrue(task._passive_observation_valid())
        # Stall / final unchanged-wire progress: active resets, best kept.
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 107.0, 12_000_000, 82_000_000, mock_time)
        self.assertEqual(task._passive_obs_samples, 0)
        self.assertEqual(task._passive_obs_candidate_bps, 0.0)
        self.assertEqual(task._passive_obs_best_bps, 12_000_000)
        self.assertTrue(task._passive_observation_valid())
        # Pause likewise keeps the qualified best.
        task._is_paused = True
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 108.0, 12_000_000, 82_000_000, mock_time)
        task._is_paused = False
        self.assertEqual(task._passive_obs_best_bps, 12_000_000)
        # A positive effective cap clears best outright.
        task._set_effective_telemetry(speed_limit_bps=1_000)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 109.0, 12_000_000, 90_000_000, mock_time)
        self.assertEqual(task._passive_obs_best_bps, 0.0)
        self.assertFalse(task._passive_observation_valid())

    def test_passive_launch_capped_never_persists(self):
        # Launch-configured cap > 0 blocks persistence even if effective
        # telemetry later drops to 0 and a window qualifies.
        task = OmegaDownloadTask()
        task._set_launch_snapshot(5_000_000, 0)
        task._set_effective_telemetry(speed_limit_bps=0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 12_000_000, 10_000_000, mock_time)
            self._note_at(task, 102.0, 12_000_000, 34_000_000, mock_time)
            self._note_at(task, 104.0, 12_000_000, 58_000_000, mock_time)
            self._note_at(task, 106.0, 12_000_000, 82_000_000, mock_time)
        self.assertEqual(task._passive_best_bps(), 0.0)
        self.assertFalse(task._passive_observation_valid())
        fs = FakeSettings()
        with patch(
            "utils.settings.record_download_speed_observation_bps"
        ) as helper:
            self.assertFalse(task._persist_passive_speed_observation(fs))
            helper.assert_not_called()

    def _eventpath_task(self, success=True, final_unchanged=True):
        """Drive the REAL NDJSON event path (_read_events/sample_speed).

        A fake clock advances 0.5s per time.time() call: between
        consecutive progress-event observer samples there are exactly 3
        calls (loop stamp, sample stamp, observer stamp), so samples
        land 1.5s apart — 6 progress events span a 7.5s window with
        15 MB fresh wire per event = a sustained 10 MB/s average.
        """
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        task._set_launch_snapshot(0, 0)
        task.process = MagicMock()
        lines = [
            {"type": "job_started", "job_id": "j1", "depots": 1,
             "speed_limit_bps": 0, "current_concurrency": 4,
             "requested_cell_id": 0, "server_source": "directory"},
            {"type": "depot_started", "depot_id": 481,
             "total_bytes": 600_000_000, "total_compressed_bytes": 600_000_000},
        ]
        for i in range(1, 7):
            lines.append(
                {"type": "progress", "depot_id": 481,
                 "completed_bytes": i * 100_000_000,
                 "total_bytes": 600_000_000,
                 "wire_bytes_total": 25_000_000 + (i - 1) * 15_000_000,
                 "verified_bytes": 0, "speed_limit_bps": 0}
            )
        if final_unchanged:
            # Rust's final progress: wire total unchanged from the last
            # transfer sample (local verify/finalize tail).
            lines.append(
                {"type": "progress", "depot_id": 481,
                 "completed_bytes": 600_000_000,
                 "total_bytes": 600_000_000,
                 "wire_bytes_total": 100_000_000,
                 "verified_bytes": 600_000_000, "speed_limit_bps": 0}
            )
        lines.append(
            {"type": "job_finished", "job_id": "j1", "success": success,
             "wire_bytes": 100_000_000}
        )
        task.process.stdout = io.BytesIO(
            ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
        )
        clock = {"t": 1000.0}

        def fake_time():
            value = clock["t"]
            clock["t"] += 0.5
            return value

        return task, fake_time

    def test_passive_eventpath_final_progress_keeps_best_persists_once(self):
        task, fake_time = self._eventpath_task(success=True)
        with patch(
            "core.tasks.omega_download_task.time.time", side_effect=fake_time
        ):
            self.assertTrue(task._read_events())
        # Final unchanged-wire progress reset the ACTIVE window, but the
        # qualified best (10 MB/s sustained over the window) survived.
        self.assertEqual(task._passive_obs_samples, 0)
        self.assertEqual(task._passive_obs_best_bps, 10_000_000)
        self.assertGreaterEqual(task._passive_obs_best_samples, 3)
        self.assertGreaterEqual(task._passive_obs_best_active_s, 5.0)
        self.assertTrue(task._passive_observation_valid())
        # Verified-success persist (run()'s success gate): exactly once,
        # with the retained sustained rate.
        fs = FakeSettings()
        with patch(
            "utils.settings.record_download_speed_observation_bps"
        ) as helper:
            self.assertTrue(task._persist_passive_speed_observation(fs))
            helper.assert_called_once_with(fs, 10_000_000)

    def test_passive_eventpath_failure_writes_nothing(self):
        task, fake_time = self._eventpath_task(success=False)
        with patch(
            "core.tasks.omega_download_task.time.time", side_effect=fake_time
        ):
            ok = task._read_events()
        self.assertFalse(ok)
        # run() persists only behind its finished_ok gate; mirroring
        # that gate here, a failed job performs zero recorder writes
        # even though a qualified window was observed mid-flight.
        fs = FakeSettings()
        with patch(
            "utils.settings.record_download_speed_observation_bps"
        ) as helper:
            if ok:
                task._persist_passive_speed_observation(fs)
            helper.assert_not_called()

    def test_passive_persist_requires_sustained_bar(self):
        task = OmegaDownloadTask()
        task._set_launch_snapshot(0, 0)
        with patch("core.tasks.omega_download_task.time.time") as mock_time:
            self._note_at(task, 100.0, 12_000_000, 1_000_000, mock_time)
            self._note_at(task, 101.0, 12_000_000, 2_000_000, mock_time)
        fs = FakeSettings()
        with patch(
            "utils.settings.record_download_speed_observation_bps"
        ) as helper:
            self.assertFalse(task._persist_passive_speed_observation(fs))
            helper.assert_not_called()


class TestCappedFallbackGuard(unittest.TestCase):
    def setUp(self):
        self.app = _app()

    def test_capped_missing_worker_raises_actionable(self):
        fs = FakeSettings(
            {"download_engine": "omega_factor", "download_speed_limit_mbps": 5}
        )
        err = de.capped_omega_fallback_error(fs, omega_available=False)
        self.assertIsNotNone(err)
        self.assertIn("5 MB/s", err)
        self.assertIn("scripts/build-omega.sh", err)
        self.assertIn("explicitly choose", err)
        with self.assertRaises(RuntimeError) as ctx:
            de.select_depot_download_task(fs, binary_finder=lambda: None)
        self.assertIn("speed limit", str(ctx.exception))

    def test_cap_zero_preserves_ddm_fallback(self):
        fs = FakeSettings({"download_engine": "omega_factor"})
        self.assertIsNone(de.capped_omega_fallback_error(fs, omega_available=False))
        task = de.select_depot_download_task(fs, binary_finder=lambda: None)
        self.assertEqual(type(task).__name__, "DownloadDepotsTask")

    def test_explicit_ddm_ignores_guard(self):
        fs = FakeSettings(
            {"download_engine": "depotdownloader", "download_speed_limit_mbps": 5}
        )
        self.assertIsNone(de.capped_omega_fallback_error(fs, omega_available=False))
        task = de.select_depot_download_task(fs, binary_finder=lambda: None)
        self.assertEqual(type(task).__name__, "DownloadDepotsTask")

    def test_available_worker_selects_omega(self):
        fs = FakeSettings(
            {"download_engine": "omega_factor", "download_speed_limit_mbps": 5}
        )
        task = de.select_depot_download_task(fs, binary_finder=lambda: "/bin/omega_factor")
        self.assertEqual(type(task).__name__, "OmegaDownloadTask")


def _fake_task_runner(game_data):
    """TaskRunner double whose worker immediately finishes with game_data."""
    runner = MagicMock()

    def _run(_fn, *_args):
        worker = MagicMock()

        def _connect(slot):
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(0, lambda: slot(game_data))

        worker.finished.connect.side_effect = _connect
        return worker

    runner.run.side_effect = _run
    return runner


_CAP_MSG = (
    "omega_factor is selected and a download speed limit of 5 MB/s is "
    "configured, but the omega_factor worker binary was not found."
)


class TestSelectorCallSiteFailures(unittest.TestCase):
    """CLI/helper selector call sites fail gracefully on the cap guard.

    The real selector raises RuntimeError here (capped Omega, no worker);
    each call site must turn that into its existing failure flow (exit 1 /
    return 1) — no uncaught crash, no DDM fallback, no post-processing or
    success claim afterwards. All settings/IO seams are faked; nothing
    reads the real user config.
    """

    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-selector-callsite-")

    def test_helper_manager_exits_1_without_post_processing(self):
        import managers.helper_manager as helper_mod

        logger = MagicMock()
        fake_zip_task = MagicMock()
        fake_zip_task.run.return_value = {
            "game_name": "Fake",
            "depots": {"481": {}},
        }
        with patch.object(helper_mod, "get_selected_branch", return_value="public"), \
             patch.object(helper_mod, "download_manifest", return_value=("/tmp/fake.zip", None)), \
             patch.object(helper_mod, "ProcessZipTask", return_value=fake_zip_task), \
             patch.object(helper_mod, "get_steam_libraries", return_value=[self.tmp]), \
             patch.object(helper_mod, "get_settings", return_value=FakeSettings()), \
             patch.object(
                 helper_mod, "select_depot_download_task",
                 side_effect=RuntimeError(_CAP_MSG),
             ) as select_mock, \
             patch.object(helper_mod, "CLITaskManager") as post_mock:
            with self.assertRaises(SystemExit) as ctx:
                helper_mod.run_headless_helper(480, logger)
        self.assertEqual(ctx.exception.code, 1)
        select_mock.assert_called_once()
        post_mock.assert_not_called()
        errors = " ".join(str(c) for c in logger.error.call_args_list)
        self.assertIn("Download engine selection failed", errors)
        self.assertIn("5 MB/s", errors)

    def test_cli_download_flow_returns_1_without_post_processing(self):
        import managers.cli_manager as cli_mod

        game_data = {"game_name": "Fake", "depots": {"481": {}}}
        console = MagicMock()
        logger = MagicMock()
        with patch.object(cli_mod, "fix_greenluma_offline_mode", return_value=None), \
             patch.object(cli_mod, "get_settings", return_value=FakeSettings()), \
             patch("core.morrenus_api.download_manifest", return_value=("/tmp/fake.zip", None)), \
             patch("core.tasks.process_zip_task.ProcessZipTask", MagicMock()), \
             patch.object(cli_mod, "TaskRunner", return_value=_fake_task_runner(game_data)), \
             patch("ui.dialogs.depot_selection.selection_policy.recommended_depots",
                   return_value=["481"]), \
             patch.object(
                 cli_mod, "select_depot_download_task",
                 side_effect=RuntimeError(_CAP_MSG),
             ) as select_mock, \
             patch.object(cli_mod, "run_download_with_rich_progress") as rich_mock, \
             patch.object(cli_mod, "CLITaskManager") as post_mock:
            code = cli_mod.run_cli_download_flow(
                "480",
                branch="public",
                auto_depots=True,
                dest_path=self.tmp,
                logger=logger,
                console=console,
            )
        self.assertEqual(code, 1)
        select_mock.assert_called_once()
        rich_mock.assert_not_called()
        post_mock.assert_not_called()
        printed = " ".join(str(c) for c in console.print.call_args_list)
        self.assertIn("Download aborted", printed)
        self.assertIn("5 MB/s", printed)

    def test_cli_zip_loop_aborts_batch_with_exit_1(self):
        import managers.cli_manager as cli_mod

        game_data = {"appid": "480", "game_name": "Fake", "depots": {"481": {}}}
        logger = MagicMock()
        app = MagicMock()
        with patch.object(cli_mod, "get_settings", return_value=FakeSettings()), \
             patch.object(cli_mod, "fix_greenluma_offline_mode", return_value=None), \
             patch.object(cli_mod, "Console", MagicMock()), \
             patch.object(cli_mod, "ProcessZipTask", MagicMock()), \
             patch.object(cli_mod, "TaskRunner", return_value=_fake_task_runner(game_data)), \
             patch.object(cli_mod, "select_depots", return_value=["481"]), \
             patch.object(cli_mod, "is_slssteam_mode_enabled", return_value=False), \
             patch.object(cli_mod, "select_destination_path", return_value=self.tmp), \
             patch.object(
                 cli_mod, "select_depot_download_task",
                 side_effect=RuntimeError(_CAP_MSG),
             ) as select_mock, \
             patch.object(cli_mod, "run_download_with_rich_progress") as rich_mock, \
             patch.object(cli_mod, "CLITaskManager") as post_mock, \
             patch.object(cli_mod, "_clean_shutdown") as shutdown_mock:
            with self.assertRaises(SystemExit) as ctx:
                cli_mod.run_cli_mode(app, ["/tmp/fake.zip"], logger)
        self.assertEqual(ctx.exception.code, 1)
        select_mock.assert_called_once()
        rich_mock.assert_not_called()
        post_mock.assert_not_called()
        shutdown_mock.assert_called_once_with(app)
        errors = " ".join(str(c) for c in logger.error.call_args_list)
        self.assertIn("Download engine selection failed", errors)

    def test_cli_zip_loop_second_input_explicitly_skipped_after_failure(self):
        import managers.cli_manager as cli_mod

        game_data = {"appid": "480", "game_name": "Fake", "depots": {"481": {}}}
        logger = MagicMock()
        app = MagicMock()
        runner = _fake_task_runner(game_data)
        with patch.object(cli_mod, "get_settings", return_value=FakeSettings()), \
             patch.object(cli_mod, "fix_greenluma_offline_mode", return_value=None), \
             patch.object(cli_mod, "Console", MagicMock()), \
             patch.object(cli_mod, "ProcessZipTask", MagicMock()), \
             patch.object(cli_mod, "TaskRunner", return_value=runner), \
             patch.object(cli_mod, "select_depots", return_value=["481"]), \
             patch.object(cli_mod, "is_slssteam_mode_enabled", return_value=False), \
             patch.object(cli_mod, "select_destination_path", return_value=self.tmp), \
             patch.object(
                 cli_mod, "select_depot_download_task",
                 side_effect=RuntimeError(_CAP_MSG),
             ) as select_mock, \
             patch.object(cli_mod, "run_download_with_rich_progress") as rich_mock, \
             patch.object(cli_mod, "_clean_shutdown"):
            with self.assertRaises(SystemExit) as ctx:
                cli_mod.run_cli_mode(app, ["/tmp/one.zip", "/tmp/two.zip"], logger)
        self.assertEqual(ctx.exception.code, 1)
        # First ZIP fails selection; the second input is explicitly
        # skipped — never parsed, never downloaded, never claimed success.
        self.assertEqual(runner.run.call_count, 1)
        select_mock.assert_called_once()
        rich_mock.assert_not_called()


def _valid_v4_manifest(depot_id: int, manifest_id: int) -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)

    name = b"bin/game.exe"
    mapping = _varint((1 << 3) | 2) + _varint(len(name)) + name + _varint((2 << 3) | 0) + b"\x00"
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = _varint((1 << 3) | 0) + _varint(int(depot_id)) + _varint((2 << 3) | 0) + _varint(int(manifest_id))
    return (
        b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload
        + b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class TestPreparePolicy(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-prep-policy-")
        self.out_dir = os.path.join(self.tmp, "game")
        os.makedirs(self.out_dir)
        legacy = Path(self.tmp) / "mistwalker_manifests"
        legacy.mkdir(parents=True)
        (legacy / "481_999.manifest").write_bytes(_valid_v4_manifest(481, 999))

    def _prepare(self, settings, manifests=None, assert_ok=True, **kw):
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = DownloadDepotsTask()
        gdata = {
            "appid": "480",
            "game_name": "Spacewar",
            "manifests": {"481": "999"} if manifests is None else manifests,
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
        }
        with patch("core.tasks.download_depots_task.get_settings", return_value=settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"):
            cmds, skipped, _sizes = task._prepare_downloads(
                gdata, ["481"], self.out_dir, **kw
            )
        if assert_ok:
            self.assertEqual(skipped, [])
        return task, cmds, skipped

    def _settings(self):
        return FakeSettings(
            {
                "max_downloads": 13,
                "auto_max_downloads": True,
                "download_cell_id": 141,
                "use_lancache": False,
                "probe_cdn": False,
            }
        )

    def test_ddm_prep_uses_fixed_max_and_records_region(self):
        fs = self._settings()
        task, cmds, _skipped = self._prepare(fs)
        self.assertEqual(cmds[0][cmds[0].index("-max-downloads") + 1], "13")
        self.assertEqual(cmds[0][cmds[0].index("-cellid") + 1], "141")
        self.assertNotIn("-speed-limit", cmds[0])
        self.assertEqual(task._requested_cell_id, 141)
        self.assertIn("max_downloads", fs.reads)

    def test_omega_prep_omits_max_and_never_reads_legacy_keys(self):
        fs = self._settings()
        _task, cmds, _skipped = self._prepare(fs, require_dotnet=False, for_omega=True)
        self.assertNotIn("-max-downloads", cmds[0])
        self.assertNotIn("-speed-limit", cmds[0])  # builder adds it, not prep
        self.assertEqual(cmds[0][cmds[0].index("-cellid") + 1], "141")
        self.assertNotIn("max_downloads", fs.reads)
        self.assertNotIn("auto_max_downloads", fs.reads)

    def test_omega_prep_passes_proxy_kwargs_to_providers(self):
        # Force the generate-single-manifest network fallback (no local
        # manifest anywhere) in Omega+proxy mode: the provider must
        # receive the request-scoped proxy explicitly.
        Path(self.tmp, "mistwalker_manifests", "481_999.manifest").unlink()
        calls = []

        def fake_gen(depot_id, manifest_id, depot_key=None, proxy_url=None, require_proxy=False):
            calls.append((proxy_url, require_proxy))
            return (_valid_v4_manifest(int(depot_id), int(manifest_id)), None)

        fs = self._settings()
        with patch("core.morrenus_api.generate_single_manifest", side_effect=fake_gen):
            _task, cmds, _skipped = self._prepare(
                fs,
                require_dotnet=False,
                for_omega=True,
                proxy_url="socks5h://alice:s3cret@127.0.0.1:1080",
                require_proxy=True,
            )
        self.assertEqual(calls, [("socks5h://alice:s3cret@127.0.0.1:1080", True)])
        self.assertTrue(cmds)

    def test_omega_prep_fails_closed_when_provider_cannot_route(self):
        Path(self.tmp, "mistwalker_manifests", "481_999.manifest").unlink()
        calls = []

        def fake_gen_old(depot_id, manifest_id, depot_key=None):
            calls.append(depot_id)
            return (b"valid-manifest-bytes", None)

        fs = self._settings()
        with patch("core.morrenus_api.generate_single_manifest", side_effect=fake_gen_old):
            _task, cmds, skipped = self._prepare(
                fs,
                require_dotnet=False,
                for_omega=True,
                proxy_url="socks5h://alice:s3cret@127.0.0.1:1080",
                require_proxy=True,
                assert_ok=False,
            )
        # Unsupported provider: never invoked direct; depot fails closed.
        self.assertEqual(calls, [])
        self.assertEqual(cmds, [])
        self.assertEqual(skipped, ["481"])

    def test_omega_prep_pics_fails_closed_when_unroutable(self):
        calls = []

        def fake_pics(appid):
            calls.append(appid)
            return {"481": {"gid": "999"}}

        fs = self._settings()
        with patch("core.steam_api.get_app_depots", side_effect=fake_pics):
            _task, cmds, skipped = self._prepare(
                fs,
                manifests={},
                require_dotnet=False,
                for_omega=True,
                proxy_url="socks5h://alice:s3cret@127.0.0.1:1080",
                require_proxy=True,
                assert_ok=False,
            )
        self.assertEqual(calls, [])
        self.assertEqual(cmds, [])
        self.assertEqual(skipped, ["481"])


class TestWorkshopPolicy(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-workshop-policy-")
        self.out_dir = os.path.join(self.tmp, "dest")

    def _run(self, *, omega=True, cap=3, queued=27, engine="omega_factor",
             cellid="141", proxy_result=(None, None), prompt=None,
             lines=None, fetch_fake=None, wids=("111",)):
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        task = DownloadWorkshopTask()
        logs, errors, completed, speeds, pcts = [], [], [], [], []
        task.progress_percentage.connect(pcts.append)
        task.progress.connect(logs.append)
        task.speed_update.connect(speeds.append)
        task.error.connect(errors.append)
        task.completed.connect(lambda: completed.append(1))
        proc = MagicMock()
        proc.stdout = iter(lines if lines is not None else [
            json.dumps({"type": "progress", "depot_id": 480,
                        "completed_bytes": 50, "total_bytes": 100}) + "\n",
            json.dumps({"type": "job_finished", "job_id": "w1",
                        "success": True}) + "\n",
        ])
        proc.returncode = 0
        proc.poll.return_value = 0
        proc.stdin = MagicMock()
        fs = FakeSettings(
            {
                "download_engine": engine,
                "download_speed_limit_mbps": cap,
                "download_cell_id": 31,
            }
        )
        prompt_calls = []
        if prompt is None:
            prompt = lambda msg, **kw: prompt_calls.append(kw) or "cancel"  # noqa: E731
        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs), \
             patch("core.download_engine.resolve_active_omega_binary",
                   return_value="/bin/omega_factor" if omega else None), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("core.tasks.download_workshop_task.get_dotnet_path", return_value="/usr/bin/dotnet"), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=proxy_result), \
             patch("utils.kuroko.prompt_stealth_fallback", side_effect=prompt), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=proc) as popen, \
             patch.object(
                 task, "fetch_manifest",
                 side_effect=fetch_fake,
                 return_value={
                     "appid": "480", "manifest_id": "999", "depot_key": "ab" * 32,
                     "manifest_path": os.path.join(self.tmp, "m.manifest"),
                 } if fetch_fake is None else None,
             ), \
             patch.object(task, "key_exists", return_value=True):
            task.run({
                "wids": list(wids), "api_key": "k", "max_downloads": queued,
                "cellid": cellid, "steam_integration": False,
                "dest_path": self.out_dir,
            })
        called = popen.call_args[0][0] if popen.call_args else None
        return {
            "task": task, "cmd": called, "errors": errors,
            "logs": logs, "prompt_calls": prompt_calls, "completed": completed,
            "popens": popen.call_count, "speeds": speeds, "proc": proc,
            "pcts": pcts,
        }

    def test_workshop_omega_policy_exact(self):
        r = self._run(omega=True, cap=3, queued=27)
        cmd = r["cmd"]
        self.assertIsNotNone(cmd, r["logs"])
        self.assertEqual(cmd[0], "/bin/omega_factor")
        self.assertIn("-auto-downloads", cmd)
        self.assertNotIn("-max-downloads", cmd)
        self.assertEqual(cmd[cmd.index("-speed-limit") + 1], "3000000")
        self.assertEqual(cmd[cmd.index("-cellid") + 1], "141")

    def test_workshop_ddm_policy_exact(self):
        r = self._run(omega=False, cap=3, queued=27, engine="depotdownloader")
        cmd = r["cmd"]
        self.assertIsNotNone(cmd, r["logs"])
        self.assertEqual(cmd[cmd.index("-max-downloads") + 1], "27")
        self.assertNotIn("-speed-limit", cmd)
        self.assertNotIn("-auto-downloads", cmd)

    def test_workshop_capped_missing_worker_fails_not_ddm(self):
        r = self._run(omega=False, cap=5, queued=4, engine="omega_factor")
        self.assertIsNone(r["cmd"])
        self.assertEqual(r["popens"], 0)
        self.assertEqual(len(r["errors"]), 1)
        self.assertIn("speed limit", r["errors"][0][1])

    def test_workshop_cap_zero_missing_worker_falls_back_ddm(self):
        r = self._run(omega=False, cap=0, queued=4, engine="omega_factor")
        self.assertIsNotNone(r["cmd"])
        self.assertEqual(r["cmd"][r["cmd"].index("-max-downloads") + 1], "4")

    def test_workshop_omega_proxy_timeout_fails_closed(self):
        def raising(*_a, **_kw):
            raise RuntimeError("WireGuard file not found")

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        task = DownloadWorkshopTask()
        errors = []
        task.error.connect(errors.append)
        fs = FakeSettings(
            {"download_engine": "omega_factor", "download_speed_limit_mbps": 3}
        )
        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs), \
             patch("core.download_engine.resolve_active_omega_binary", return_value="/bin/omega_factor"), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("utils.kuroko.resolve_stealth_proxy_url", side_effect=raising), \
             patch("utils.kuroko.prompt_stealth_fallback", return_value="cancel") as prompt_mock, \
             patch("core.tasks.download_workshop_task.subprocess.Popen") as popen:
            task.run({
                "wids": ["111"], "api_key": "k", "max_downloads": 4,
                "steam_integration": False, "dest_path": self.out_dir,
            })
        popen.assert_not_called()
        self.assertEqual(prompt_mock.call_args.kwargs.get("on_timeout"), "cancel")
        self.assertEqual(len(errors), 1)

    def test_workshop_proxy_credentials_never_in_status_or_logs(self):
        url = "socks5h://alice:s3cret@127.0.0.1:1080"
        mgr = MagicMock(proxy_url=url, endpoint_id="warp")
        r = self._run(omega=True, proxy_result=(url, mgr))
        # The launched argv carries the real URL (the worker needs it)…
        self.assertIn(url, r["cmd"])
        # …but no status/log line ever echoes the credential.
        joined_logs = "\n".join(r["logs"])
        self.assertNotIn("s3cret", joined_logs)
        self.assertNotIn("alice", joined_logs)
        self.assertIn("127.0.0.1:1080", joined_logs)
        self.assertNotIn("s3cret", "\n".join(r["speeds"]))
        mgr.stop.assert_called_once()

    def test_workshop_omega_manifest_fetch_gets_proxy_kwargs(self):
        url = "socks5h://alice:s3cret@127.0.0.1:1080"
        mgr = MagicMock(proxy_url=url, endpoint_id="warp")
        fetch_calls = []

        def fetch_fake(wid, api_key, proxy_url=None, require_proxy=False):
            fetch_calls.append((proxy_url, require_proxy))
            return {
                "appid": "480", "manifest_id": "999", "depot_key": "ab" * 32,
                "manifest_path": os.path.join(self.tmp, "m.manifest"),
            }

        self._run(omega=True, proxy_result=(url, mgr), fetch_fake=fetch_fake)
        self.assertEqual(fetch_calls, [(url, True)])

    def test_workshop_reader_exception_reaps_child(self):
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        task = DownloadWorkshopTask()
        completed, errors = [], []
        task.completed.connect(lambda: completed.append(1))
        task.error.connect(errors.append)

        def _gen():
            yield json.dumps({"type": "progress", "depot_id": 480,
                              "completed_bytes": 10, "total_bytes": 100}) + "\n"
            raise RuntimeError("boom-stream")

        proc = MagicMock()
        proc.stdout = _gen()
        proc.poll.return_value = None
        proc.returncode = None
        proc.pid = 99999999  # nonexistent: psutil tree walk safely no-ops
        proc.stdin = MagicMock()
        fs = FakeSettings(
            {"download_engine": "omega_factor", "download_speed_limit_mbps": 3}
        )
        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs), \
             patch("core.download_engine.resolve_active_omega_binary", return_value="/bin/omega_factor"), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("core.tasks.download_workshop_task.subprocess.Popen", return_value=proc), \
             patch.object(task, "fetch_manifest", return_value={
                 "appid": "480", "manifest_id": "999", "depot_key": "ab" * 32,
                 "manifest_path": os.path.join(self.tmp, "m.manifest")}), \
             patch.object(task, "key_exists", return_value=True):
            task.run({
                "wids": ["111"], "api_key": "k", "max_downloads": 4,
                "steam_integration": False, "dest_path": self.out_dir,
            })
        # Reader raised mid-stream: child bounded-reaped, handle cleared,
        # and the sole item's failure is an explicit job failure (no
        # orphan, no false completed/100% success).
        proc.wait.assert_called()
        proc.stdin.close.assert_called()
        self.assertIsNone(task.process)
        self.assertEqual(completed, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("All 1 workshop item(s) failed", errors[0][1])

    def test_workshop_telemetry_drives_visible_status_labels(self):
        lines = [
            json.dumps({"type": "job_started", "job_id": "w1", "depots": 1,
                        "speed_limit_bps": 9_000_000, "current_concurrency": 4,
                        "requested_cell_id": 0}) + "\n",
            json.dumps({"type": "progress", "depot_id": 480,
                        "completed_bytes": 50, "total_bytes": 100,
                        "speed_limit_bps": 9_000_000}) + "\n",
            json.dumps({"type": "phase", "depot_id": 480,
                        "filename": "big.pck", "phase": "hashing"}) + "\n",
            json.dumps({"type": "job_finished", "job_id": "w1",
                        "success": True}) + "\n",
        ]
        r = self._run(omega=True, cap=3, lines=lines)
        speeds = r["speeds"]
        self.assertTrue(speeds, "expected speed_update status labels")
        joined = "\n".join(speeds)
        # Worker telemetry cap (9) replaces the snapshot (3) for display…
        self.assertIn("(cap: 9 MB/s)", joined)
        # …and worker requested_cell_id 0 clears the preset maa2 region.
        self.assertNotIn("maa2", joined)
        self.assertTrue(any("Hashing big.pck" in s and "(cap: 9 MB/s)" in s for s in speeds))

    def test_shutdown_process_kill_is_waited_and_streams_closed(self):
        import subprocess as _sp

        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [_sp.TimeoutExpired("omega", 3), 0]
        de.shutdown_process(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)
        proc.stdin.close.assert_called()
        proc.stdout.close.assert_called()
        proc.stderr.close.assert_called()

    def test_workshop_ddm_status_label_has_region_no_cap(self):
        lines = [
            "Downloading depot 480 (100%)\n",
            "100%\n",
        ]
        r = self._run(omega=False, engine="depotdownloader", lines=lines)
        joined = "\n".join(r["speeds"])
        self.assertIn("maa2", joined)
        self.assertNotIn("(cap:", joined)

    def test_workshop_all_failed_is_error_never_success(self):
        r = self._run(
            omega=True,
            wids=("111", "222"),
            fetch_fake=lambda *_a, **_kw: None,
        )
        self.assertEqual(r["completed"], [])
        self.assertEqual(len(r["errors"]), 1)
        self.assertIn("All 2 workshop item(s) failed", r["errors"][0][1])
        self.assertNotIn(100, r["pcts"])

    def test_workshop_partial_failure_is_explicit_job_failure(self):
        def fetch_fake(wid, api_key, proxy_url=None, require_proxy=False):
            if wid == "222":
                return None
            return {
                "appid": "480", "manifest_id": "999", "depot_key": "ab" * 32,
                "manifest_path": os.path.join(self.tmp, "m.manifest"),
            }

        r = self._run(omega=True, wids=("111", "222"), fetch_fake=fetch_fake)
        self.assertEqual(r["completed"], [])
        self.assertEqual(len(r["errors"]), 1)
        self.assertIn("incomplete: 1 of 2", r["errors"][0][1])
        self.assertNotIn(100, r["pcts"])


class TestSelectivePolicy(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="omega-selective-policy-")

    def _mock_proc(self):
        proc = MagicMock()
        proc.stdout.readline.side_effect = [""]
        proc.returncode = 0
        proc.poll.return_value = 0
        proc.stdin = MagicMock()
        return proc

    def test_thread_strips_lancache_behind_proxy_and_keeps_cap(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        mgr = MagicMock()
        proc = self._mock_proc()
        cmd_in = ["/bin/omega_factor", "--machine", "-use-lancache",
                  "-speed-limit", "5000000", "-auto-downloads"]
        with patch("utils.kuroko.resolve_stealth_proxy_url",
                   return_value=("socks5h://127.0.0.1:1080", mgr)), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("ui.dialogs.fileselection.subprocess.Popen", return_value=proc) as popen:
            thread = DirectDownloadThread(list(cmd_in))
            done = []
            thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
            thread.run()
        called = popen.call_args[0][0]
        self.assertIn("-proxy", called)
        self.assertNotIn("-use-lancache", called)
        self.assertEqual(called[called.index("-speed-limit") + 1], "5000000")
        self.assertEqual(done, [(True, "")])
        mgr.stop.assert_called_once()

    def test_thread_old_worker_fails_actionable_without_launch(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        mgr = MagicMock()
        with patch("utils.kuroko.resolve_stealth_proxy_url",
                   return_value=("socks5h://127.0.0.1:1080", mgr)), \
             patch("core.download_engine.omega_worker_missing_capabilities",
                   return_value=["-speed-limit"]), \
             patch("ui.dialogs.fileselection.subprocess.Popen") as popen:
            thread = DirectDownloadThread(
                ["/bin/omega_factor", "--machine", "-speed-limit", "5000000"]
            )
            done = []
            thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
            thread.run()
        popen.assert_not_called()
        self.assertEqual(len(done), 1)
        self.assertFalse(done[0][0])
        self.assertIn("-speed-limit", done[0][1])
        self.assertIn("build-omega.sh", done[0][1])
        mgr.stop.assert_called_once()

    def test_thread_cancel_during_probe_never_spawns_and_cleans_filelist(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        fl = Path(self.tmp) / "direct_filelist_cancel.txt"
        fl.write_text("a.bin\n")
        thread = DirectDownloadThread(
            ["/bin/omega_factor", "--machine", "-speed-limit", "5000000"],
            filelist_path=str(fl),
        )

        def probe_then_cancel(*_a, **_kw):
            thread.cancel()
            return []

        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("core.download_engine.omega_worker_missing_capabilities",
                   side_effect=probe_then_cancel), \
             patch("ui.dialogs.fileselection.subprocess.Popen") as popen:
            thread.run()
        popen.assert_not_called()
        self.assertEqual(done, [(False, "Download cancelled by user.")])
        self.assertFalse(fl.exists())

    def test_thread_cancel_during_resolve_never_spawns(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        fl = Path(self.tmp) / "direct_filelist_cancel2.txt"
        fl.write_text("a.bin\n")
        thread = DirectDownloadThread(
            ["/bin/omega_factor", "--machine", "-speed-limit", "5000000"],
            filelist_path=str(fl),
        )

        def resolve_then_cancel():
            thread.cancel()
            return (None, None)

        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", side_effect=resolve_then_cancel), \
             patch("ui.dialogs.fileselection.subprocess.Popen") as popen:
            thread.run()
        popen.assert_not_called()
        self.assertEqual(done, [(False, "Download cancelled by user.")])
        self.assertFalse(fl.exists())

    def test_thread_reader_exception_reaps_child_and_cleans_filelist(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        fl = Path(self.tmp) / "direct_filelist_boom.txt"
        fl.write_text("a.bin\n")
        proc = MagicMock()
        proc.stdout.readline.side_effect = [
            json.dumps({"type": "progress", "depot_id": 481,
                        "completed_bytes": 5, "total_bytes": 10}) + "\n",
            RuntimeError("boom-stream"),
        ]
        proc.poll.return_value = None
        proc.returncode = None
        thread = DirectDownloadThread(
            ["/bin/omega_factor", "--machine"], filelist_path=str(fl)
        )
        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("ui.dialogs.fileselection.subprocess.Popen", return_value=proc):
            thread.run()
        # Bounded reap happened despite the reader raising mid-stream.
        proc.terminate.assert_called()
        proc.wait.assert_called()
        proc.stdin.close.assert_called()
        self.assertEqual(done, [(False, "boom-stream")])
        self.assertFalse(fl.exists())
        self.assertIsNone(thread.process)

    def test_thread_telemetry_drives_progress_labels(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        proc = self._mock_proc()
        lines = [
            json.dumps({"type": "job_started", "job_id": "j",
                        "speed_limit_bps": 8_000_000, "requested_cell_id": 0}) + "\n",
            json.dumps({"type": "progress", "depot_id": 481,
                        "completed_bytes": 500, "total_bytes": 1000,
                        "wire_bytes_total": 250}) + "\n",
            json.dumps({"type": "job_finished", "job_id": "j",
                        "success": True}) + "\n",
            "",
        ]
        proc.stdout.readline.side_effect = lines
        thread = DirectDownloadThread([
            "/bin/omega_factor", "--machine", "-speed-limit", "5000000",
            "-cellid", "141",
        ])
        msgs, done = [], []
        thread.progress_signal.connect(lambda m, p: msgs.append((m, p)))
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("ui.dialogs.fileselection.subprocess.Popen", return_value=proc):
            thread.run()
        joined = "\n".join(m for m, _p in msgs)
        # Worker telemetry cap wins; requested_cell_id 0 clears preset maa2.
        self.assertIn("(cap: 8 MB/s)", joined)
        self.assertNotIn("maa2", joined)
        self.assertTrue(any(p == 50.0 for _m, p in msgs))
        self.assertEqual(done, [(True, "")])

    def _dialog(self):
        from ui.dialogs.fileselection import FileSelectionDialog

        txt = Path(self.tmp) / "manifest_481_999.txt"
        txt.write_text("Size Chunks File SHA Flags Name\n")
        manifest = Path(self.tmp) / "481_999.manifest"
        manifest.write_bytes(b"fake")
        keys = Path(self.tmp) / "keys.txt"
        keys.write_text("481;" + "ab" * 32 + "\n")
        dlg = FileSelectionDialog(
            "480", "481", str(txt),
            manifest_file=str(manifest), keys_path=str(keys), manifest_id="999",
        )
        dlg.dest_edit.setText(self.tmp)
        return dlg

    def _click(self, dlg, settings, omega_bin):
        import ui.dialogs.fileselection as fs_mod

        captured = {}
        fake_thread = MagicMock()

        def make_thread(cmd, _parent=None, filelist_path=None):
            captured["cmd"] = list(cmd)
            captured["thread"] = fake_thread
            captured["filelist_path"] = filelist_path
            return fake_thread

        with patch.object(dlg, "_collect_selected_files", return_value=["a.bin"]), \
             patch("utils.settings.get_settings", return_value=settings), \
             patch("core.download_engine.resolve_active_omega_binary", return_value=omega_bin), \
             patch.object(fs_mod, "ThemedProgressDialog", MagicMock()), \
             patch.object(fs_mod, "DirectDownloadThread", side_effect=make_thread), \
             patch.object(fs_mod, "ThemedMessageBox") as msgbox:
            dlg._on_direct_download_clicked()
        return captured, msgbox

    def test_dialog_omega_cmd_policy_exact(self):
        import ui.dialogs.fileselection as fs_mod

        dlg = self._dialog()
        captured = {}
        try:
            fs = FakeSettings({
                "download_speed_limit_mbps": 4, "download_cell_id": 141,
                "use_lancache": True, "download_engine": "omega_factor",
            })
            captured, _msg = self._click(dlg, fs, "/bin/omega_factor")
            cmd = captured["cmd"]
            self.assertNotIn("-max-downloads", cmd)
            self.assertIn("-auto-downloads", cmd)
            self.assertEqual(cmd[cmd.index("-speed-limit") + 1], "4000000")
            self.assertEqual(cmd[cmd.index("-cellid") + 1], "141")
            self.assertIn("-use-lancache", cmd)
            # Private per-attempt filelist, worker-owned from here on.
            fl = captured["filelist_path"]
            self.assertTrue(os.path.isfile(fl))
            self.assertIn("direct_filelist_481_", os.path.basename(fl))
            self.assertEqual(Path(fl).read_text().strip(), "a.bin")
        finally:
            fs_mod._LIVE_THREADS.discard(captured.get("thread"))
            if captured.get("filelist_path") and os.path.exists(captured["filelist_path"]):
                os.unlink(captured["filelist_path"])  # fake thread never ran
            dlg.close()

    def test_dialog_ddm_cmd_uses_fixed_max_downloads(self):
        import ui.dialogs.fileselection as fs_mod

        dlg = self._dialog()
        captured = {}
        try:
            fs = FakeSettings({
                "download_speed_limit_mbps": 0, "download_cell_id": 141,
                "max_downloads": 13, "download_engine": "depotdownloader",
            })
            captured, _msg = self._click(dlg, fs, None)
            cmd = captured["cmd"]
            self.assertEqual(cmd[cmd.index("-max-downloads") + 1], "13")
            self.assertNotIn("-speed-limit", cmd)
            self.assertNotIn("-auto-downloads", cmd)
        finally:
            fs_mod._LIVE_THREADS.discard(captured.get("thread"))
            if captured.get("filelist_path") and os.path.exists(captured["filelist_path"]):
                os.unlink(captured["filelist_path"])  # fake thread never ran
            dlg.close()

    def test_dialog_capped_missing_worker_blocks_ddm(self):
        import ui.dialogs.fileselection as fs_mod

        dlg = self._dialog()
        captured = {}
        try:
            fs = FakeSettings({
                "download_speed_limit_mbps": 4, "download_cell_id": 141,
                "download_engine": "omega_factor",
            })
            _before = set(Path(tempfile.gettempdir()).glob("direct_filelist_481_*"))
            captured, msgbox = self._click(dlg, fs, None)
            self.assertNotIn("cmd", captured)
            msgbox.critical.assert_called_once()
            self.assertIn("speed limit", str(msgbox.critical.call_args))
            # Rejected before launch: the private filelist must not leak.
            _after = set(Path(tempfile.gettempdir()).glob("direct_filelist_481_*"))
            self.assertEqual(_after - _before, set())
        finally:
            fs_mod._LIVE_THREADS.discard(captured.get("thread"))
            dlg.close()


class TestRealChildProcesses(unittest.TestCase):
    """Real subprocess children (no Popen mocks) for lifecycle blockers."""

    def setUp(self):
        self.app = _app()
        self.tmp = Path(tempfile.mkdtemp(prefix="omega-real-child-"))

    def _script(self, name, body):
        path = self.tmp / name
        path.write_text("#!/usr/bin/env python3\n" + body)
        path.chmod(path.stat().st_mode | 0o111)
        return str(path)

    def _assert_pid_dead(self, pid):
        # Dead = reaped/gone, or zombie adopted by init (killed grandchild
        # whose parent is also dead: init owns the reap, it is not alive).
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return
        state = stat.rsplit(")", 1)[1].split()[0]
        self.assertEqual(state, "Z", f"pid {pid} still running (state {state})")

    def test_shutdown_hooks_receive_proc_and_kill_term_ignoring_child(self):
        import subprocess as _sp
        import time as _time

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        ready = self.tmp / "ready.txt"
        script = self._script(
            "ignore_term.py",
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready)!r}, 'w').write(str(os.getpid()))\n"
            "time.sleep(60)\n",
        )
        proc = _sp.Popen(
            [sys.executable, script], stdout=_sp.PIPE, stderr=_sp.PIPE, text=True
        )
        try:
            deadline = _time.time() + 10
            while not ready.exists() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertTrue(ready.exists(), "child never became ready")
            task = DownloadWorkshopTask()
            _t0 = _time.time()
            de.shutdown_process(
                proc,
                grace_timeout=1,
                kill_timeout=2,
                terminate_tree=task._terminate_process_tree,
                kill_tree=task._kill_process_tree,
            )
            elapsed = _time.time() - _t0
            self.assertIsNotNone(proc.poll(), "TERM-ignoring child must be reaped")
            self.assertLess(elapsed, 10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_shutdown_hook_typeerror_is_loud_not_swallowed(self):
        import subprocess as _sp

        script = self._script("sleeper.py", "import time\ntime.sleep(60)\n")
        proc = _sp.Popen(
            [sys.executable, script], stdout=_sp.PIPE, stderr=_sp.PIPE, text=True
        )
        try:
            with self.assertRaises(TypeError):
                de.shutdown_process(proc, terminate_tree=lambda: None)
            # Fallback direct terminate was attempted before re-raising.
            proc.wait(timeout=5)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def _term_ignoring_proc(self, name="ignore_term2.py"):
        import subprocess as _sp

        ready = self.tmp / (name + ".ready")
        script = self._script(
            name,
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready)!r}, 'w').write(str(os.getpid()))\n"
            "time.sleep(60)\n",
        )
        proc = _sp.Popen(
            [sys.executable, script], stdout=_sp.PIPE, stderr=_sp.PIPE, text=True
        )
        deadline = __import__("time").time() + 10
        while not ready.exists() and __import__("time").time() < deadline:
            self.app.processEvents()
            __import__("time").sleep(0.05)
        self.assertTrue(ready.exists())
        return proc

    def test_failing_term_hook_reaps_before_typeerror_propagates(self):
        import time as _time

        proc = self._term_ignoring_proc()
        _t0 = _time.time()
        with self.assertRaises(TypeError):
            de.shutdown_process(
                proc,
                grace_timeout=1,
                kill_timeout=2,
                terminate_tree=lambda: None,  # wrong signature on purpose
            )
        # Cleanup completed BEFORE the TypeError propagated: reaped, pipes closed.
        self.assertIsNotNone(proc.poll())
        self.assertLess(_time.time() - _t0, 10)
        self.assertTrue(proc.stdout.closed)

    def test_failing_kill_hook_reaps_before_typeerror_propagates(self):
        proc = self._term_ignoring_proc("ignore_term3.py")
        with self.assertRaises(TypeError):
            de.shutdown_process(
                proc,
                grace_timeout=1,
                kill_timeout=2,
                terminate_tree=lambda p: p.terminate(),
                kill_tree=lambda: None,  # wrong signature on purpose
            )
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdout.closed)

    def test_shutdown_group_kills_descendant_holding_stdout(self):
        import os as _os
        import subprocess as _sp
        import time as _time

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        ready = self.tmp / "descendant.txt"
        script = self._script(
            "parent_descendant.py",
            "import os, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "\"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\"])\n"
            f"open({str(ready)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            "time.sleep(60)\n",
        )
        proc = _sp.Popen(
            [sys.executable, script],
            stdout=_sp.PIPE,
            stderr=_sp.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = _time.time() + 10
            while not ready.exists() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertTrue(ready.exists())
            parent_pid, descendant_pid = (int(x) for x in ready.read_text().split())
            task = DownloadWorkshopTask()
            _t0 = _time.time()
            de.shutdown_process(
                proc,
                grace_timeout=1,
                kill_timeout=2,
                terminate_tree=task._terminate_process_tree,
                kill_tree=task._kill_process_tree,
                owned_pgid=proc.pid,
            )
            self.assertLess(_time.time() - _t0, 10)
            self.assertIsNotNone(proc.poll())
            for _pid in (parent_pid, descendant_pid):
                self._assert_pid_dead(_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_shutdown_wait_first_preserves_delayed_exit_zero(self):
        import subprocess as _sp
        import time as _time

        script = self._script(
            "close_stdout_exit0.py",
            "import os, time\n"
            "print('ready', flush=True)\n"
            "os.close(1)\n"
            "time.sleep(1.0)\n",
        )
        proc = _sp.Popen(
            [sys.executable, script], stdout=_sp.PIPE, stderr=_sp.PIPE, text=True
        )
        _t0 = _time.time()
        de.shutdown_process(
            proc, grace_timeout=1, kill_timeout=1, wait_first_timeout=3
        )
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(_time.time() - _t0, 0.9)

    def test_selective_real_qthread_cancel_kills_term_ignoring_child(self):
        import os as _os
        import time as _time

        from ui.dialogs.fileselection import DirectDownloadThread

        ready = self.tmp / "ready.txt"
        script = self._script(
            "ignore_term_silent.py",
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready)!r}, 'w').write(str(os.getpid()))\n"
            "time.sleep(60)\n",
        )
        thread = DirectDownloadThread([sys.executable, script])
        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        fl = self.tmp / "worker_filelist.txt"
        fl.write_text("a.bin\n")
        thread._filelist_path = str(fl)
        thread.start()
        try:
            deadline = _time.time() + 10
            while not ready.exists() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertTrue(ready.exists(), "silent child never became ready")
            child_pid = int(ready.read_text())
            thread.cancel()
            deadline = _time.time() + 15
            while thread.isRunning() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertFalse(thread.isRunning(), "QThread stranded after cancel")
            self.assertTrue(thread.wait(5000))
            # finished_signal is queued to this thread: pump until delivered.
            deadline = _time.time() + 5
            while not done and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertEqual(done, [(False, "Download cancelled by user.")])
            with self.assertRaises(ProcessLookupError):
                _os.kill(child_pid, 0)
            self.assertFalse(fl.exists())
            self.assertFalse(thread._watcher_thread.is_alive())
        finally:
            if thread.isRunning():
                thread.wait(5000)

    def test_selective_real_qthread_cancel_kills_descendant_group(self):
        import os as _os
        import time as _time

        from ui.dialogs.fileselection import DirectDownloadThread

        ready = self.tmp / "descendant_ready.txt"
        script = self._script(
            "parent_descendant_qthread.py",
            "import os, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "\"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\"])\n"
            f"open({str(ready)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            "time.sleep(60)\n",
        )
        thread = DirectDownloadThread([sys.executable, script])
        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        thread.start()
        try:
            deadline = _time.time() + 10
            while not ready.exists() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertTrue(ready.exists(), "parent/descendant never became ready")
            parent_pid, descendant_pid = (int(x) for x in ready.read_text().split())
            thread.cancel()
            deadline = _time.time() + 20
            while thread.isRunning() and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertFalse(thread.isRunning(), "QThread stranded on descendant-held stdout")
            self.assertTrue(thread.wait(5000))
            deadline = _time.time() + 5
            while not done and _time.time() < deadline:
                self.app.processEvents()
                _time.sleep(0.05)
            self.assertEqual(done, [(False, "Download cancelled by user.")])
            for _pid in (parent_pid, descendant_pid):
                self._assert_pid_dead(_pid)
            self.assertFalse(thread._watcher_thread.is_alive())
        finally:
            if thread.isRunning():
                thread.wait(5000)

    def test_selective_real_descendant_natural_exit0_not_killed(self):
        from ui.dialogs.fileselection import DirectDownloadThread

        script = self._script(
            "descendant_exit0.py",
            "import json, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.8)'])\n"
            "print(json.dumps({'type':'job_finished','job_id':'j','success':True}), flush=True)\n"
            "child.wait()\n"
            "time.sleep(0.4)\n",
        )
        thread = DirectDownloadThread([sys.executable, script, "--machine"])
        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)):
            thread.run()
        self.assertEqual(done, [(True, "")])

    def _subreaper_enable(self):
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        prev = ctypes.c_int(0)
        libc.prctl(37, ctypes.byref(prev), 0, 0, 0)  # PR_GET_CHILD_SUBREAPER
        libc.prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
        return (libc, prev.value)

    def _subreaper_restore(self, state):
        libc, prev = state
        libc.prctl(36, prev, 0, 0, 0)

    def test_selective_cancel_parent_prompt_term_descendant_group(self):
        # Reviewer exact shape: parent dies promptly on SIGTERM (default
        # handler), TERM-ignoring descendant inherits stdout and holds it.
        # Cancel must finish the QThread (group cleanup), not strand it.
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux subreaper probe")
        import subprocess as _sp
        import threading as _threading
        import time as _time

        from ui.dialogs.fileselection import DirectDownloadThread

        script = self._script(
            "parent_prompt_term.py",
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "\"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)\"])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(30)\n",
        )
        real_popen = _sp.Popen
        captured = {}
        ready_ev = _threading.Event()

        def _wrapper(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            captured["proc"] = proc
            captured["descendant_pid"] = int(proc.stdout.readline().split()[0])
            ready_ev.set()
            return proc

        thread = DirectDownloadThread([sys.executable, script])
        done = []
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        _sub_state = self._subreaper_enable()
        try:
            with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
                 patch("ui.dialogs.fileselection.subprocess.Popen", side_effect=_wrapper):
                thread.start()
                deadline = _time.time() + 10
                while not ready_ev.is_set() and _time.time() < deadline:
                    self.app.processEvents()
                    _time.sleep(0.05)
                self.assertTrue(ready_ev.is_set(), "wrapper never consumed descendant pid")
                descendant_pid = captured["descendant_pid"]
                parent_proc = captured["proc"]
                thread.cancel()
                self.assertEqual(parent_proc.wait(timeout=5), -15)
                self.assertTrue(
                    thread.wait(8500),
                    "QThread stranded: descendant holds stdout after parent exit",
                )
                deadline = _time.time() + 5
                while not done and _time.time() < deadline:
                    self.app.processEvents()
                    _time.sleep(0.05)
                self.assertEqual(done, [(False, "Download cancelled by user.")])
                # Descendant dead and reaped (adopted via subreaper).
                deadline = _time.time() + 5
                reaped = None
                while _time.time() < deadline:
                    reaped = os.waitid(os.P_PID, descendant_pid, os.WEXITED | os.WNOHANG)
                    if reaped is not None:
                        break
                    _time.sleep(0.05)
                self.assertIsNotNone(reaped, "descendant still alive after cancel")
                self.assertFalse(thread._watcher_thread.is_alive())
        finally:
            # Test hygiene only: never leak the sleeper pair on failure.
            _proc = captured.get("proc")
            if _proc is not None:
                try:
                    os.killpg(_proc.pid, 9)
                except OSError:
                    pass
                try:
                    _proc.wait(timeout=3)
                except Exception:
                    pass
            _desc = captured.get("descendant_pid")
            if _desc:
                try:
                    os.waitid(os.P_PID, _desc, os.WEXITED | os.WNOHANG)
                except Exception:
                    pass
            if thread.isRunning():
                thread.wait(5000)
            self._subreaper_restore(_sub_state)

    def test_workshop_stop_after_parent_reaped_kills_descendant(self):
        # Reviewer exact shape: parent reaped (-15) BEFORE task.stop();
        # stop() must still schedule owned-group cleanup.
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux subreaper probe")
        import subprocess as _sp
        import time as _time

        from core.tasks.download_workshop_task import DownloadWorkshopTask

        script = self._script(
            "ws_parent_prompt_term.py",
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "\"import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)\"])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(30)\n",
        )
        task = DownloadWorkshopTask()
        proc = _sp.Popen(
            [sys.executable, script],
            stdout=_sp.PIPE,
            stderr=_sp.PIPE,
            text=True,
            start_new_session=True,
        )
        descendant_pid = int(proc.stdout.readline().split()[0])
        task.process = proc
        task._owned_pgid = proc.pid
        _sub_state = self._subreaper_enable()
        try:
            proc.terminate()
            self.assertEqual(proc.wait(timeout=5), -15)
            # Descendant (TERM-ignoring) still alive, adopted via subreaper.
            self.assertIsNone(
                os.waitid(os.P_PID, descendant_pid, os.WEXITED | os.WNOHANG)
            )
            task.stop()
            deadline = _time.time() + 8.5
            reaped = None
            while _time.time() < deadline:
                reaped = os.waitid(os.P_PID, descendant_pid, os.WEXITED | os.WNOHANG)
                if reaped is not None:
                    break
                _time.sleep(0.05)
            self.assertIsNotNone(
                reaped, "stop() did not kill descendant within 8.5s"
            )
        finally:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                pass
            try:
                os.waitid(os.P_PID, descendant_pid, os.WEXITED | os.WNOHANG)
            except Exception:
                pass
            self._subreaper_restore(_sub_state)

    def test_selective_real_child_secret_redacted_and_exit0_preserved(self):
        import time as _time

        from ui.dialogs.fileselection import DirectDownloadThread

        script = self._script(
            "echo_secret_exit0.py",
            "import json, os, time\n"
            "print('via socks5h://alice:s3cret@127.0.0.1:1080 failed', flush=True)\n"
            "print(json.dumps({'type':'progress','depot_id':481,"
            "'completed_bytes':500,'total_bytes':1000,'wire_bytes_total':250}), flush=True)\n"
            "print(json.dumps({'type':'job_finished','job_id':'j','success':True}), flush=True)\n"
            "os.close(1)\n"
            "time.sleep(1.0)\n",
        )
        fl = self.tmp / "worker_filelist2.txt"
        fl.write_text("a.bin\n")
        thread = DirectDownloadThread(
            [sys.executable, script], filelist_path=str(fl)
        )
        msgs, done = [], []
        thread.progress_signal.connect(lambda m, p: msgs.append(m))
        thread.finished_signal.connect(lambda ok, err: done.append((ok, err)))
        _t0 = _time.time()
        with patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)):
            thread.run()
        elapsed = _time.time() - _t0
        joined = "\n".join(msgs)
        self.assertNotIn("s3cret", joined)
        self.assertNotIn("alice", joined)
        self.assertIn("127.0.0.1:1080", joined)
        self.assertEqual(done, [(True, "")])
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertFalse(fl.exists())

    def test_workshop_real_child_close_stdout_delayed_exit0_succeeds(self):
        from core.tasks.download_workshop_task import DownloadWorkshopTask

        script = self._script(
            "ws_close_stdout.py",
            "import json, os, sys, time\n"
            "print('via socks5h://alice:s3cret@127.0.0.1:1080', flush=True)\n"
            "print(json.dumps({'type':'job_started','job_id':'w1','depots':1,"
            "'speed_limit_bps':4000000,'requested_cell_id':141}), flush=True)\n"
            "print(json.dumps({'type':'progress','depot_id':480,"
            "'completed_bytes':50,'total_bytes':100}), flush=True)\n"
            "print(json.dumps({'type':'job_finished','job_id':'w1','success':True}), flush=True)\n"
            "os.close(1)\n"
            "time.sleep(1.0)\n"
            "sys.exit(0)\n",
        )
        task = DownloadWorkshopTask()
        logs, errors, completed, speeds = [], [], [], []
        task.progress.connect(logs.append)
        task.speed_update.connect(speeds.append)
        task.error.connect(errors.append)
        task.completed.connect(lambda: completed.append(1))
        fs = FakeSettings(
            {"download_engine": "omega_factor", "download_speed_limit_mbps": 3}
        )
        with patch("core.tasks.download_workshop_task.get_settings", return_value=fs), \
             patch("core.download_engine.resolve_active_omega_binary", return_value=script), \
             patch("core.download_engine.omega_worker_missing_capabilities", return_value=[]), \
             patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
             patch.object(task, "fetch_manifest", return_value={
                 "appid": "480", "manifest_id": "999", "depot_key": "ab" * 32,
                 "manifest_path": str(self.tmp / "m.manifest")}), \
             patch.object(task, "key_exists", return_value=True):
            task.run({
                "wids": ["111"], "api_key": "k", "max_downloads": 4,
                "cellid": "141", "steam_integration": False,
                "dest_path": str(self.tmp / "dest"),
            })
        # Delayed natural exit 0 after stdout EOF: success, never SIGTERM'd.
        self.assertEqual(completed, [1])
        self.assertEqual(errors, [])
        self.assertNotIn("s3cret", "\n".join(logs))
        self.assertNotIn("s3cret", "\n".join(speeds))
        self.assertTrue(any("(cap: 4 MB/s)" in s and "maa2" in s for s in speeds))


if __name__ == "__main__":
    unittest.main(verbosity=2)
