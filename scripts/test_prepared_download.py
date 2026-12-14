#!/usr/bin/env python3
"""Offline parity tests for the structured PreparedDownload seam.

``DownloadDepotsTask._prepare_downloads`` captures per-depot inputs into
``PreparedDepot``/``PreparedDownload`` records; the DDM backend renders
its exact legacy argv from those records at its edge, and the Omega
backend consumes the records directly (worker argv, durable manifest
snapshots, keys path, install intent) without reverse-parsing DDM argv.

Hermetic: local legacy manifests only, providers patched, no network,
no worker spawn, temp dirs only.
"""

import atexit
import dataclasses
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = tempfile.mkdtemp(prefix="prepared-download-env-")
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

from core.tasks.omega_download_task import OmegaDownloadTask  # noqa: E402
from core.tasks.prepared_download import PreparedDepot, PreparedDownload  # noqa: E402


def _app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class FakeSettings:
    """Minimal QSettings-shaped double (mirrors the launch-policy tests)."""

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


class TestPreparedDownloadParity(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.tmp = tempfile.mkdtemp(prefix="prepared-download-test-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.out_dir = os.path.join(self.tmp, "game")
        os.makedirs(self.out_dir)
        # Legacy shared temp workspace is prep's read-only local input.
        legacy = Path(self.tmp) / "mistwalker_manifests"
        legacy.mkdir(parents=True)
        (legacy / "481_999.manifest").write_bytes(_valid_v4_manifest(481, 999))
        (legacy / "483_777.manifest").write_bytes(_valid_v4_manifest(483, 777))

    def _settings(self, **over):
        values = {
            "max_downloads": 13,
            "download_cell_id": 141,
            "use_lancache": True,
            "probe_cdn": True,
        }
        values.update(over)
        return FakeSettings(values)

    def _game_data(self, **over):
        gd = {
            "appid": "480",
            "game_name": "Spacewar",
            "manifests": {"481": "999", "483": "777"},
            "depots": {
                "481": {"size": "1000", "key": "ab" * 32},
                "482": {"size": "2000", "key": "cd" * 32},
                "483": {"size": "3000", "key": "ef" * 32},
            },
        }
        gd.update(over)
        return gd

    def _prepare(self, settings, game_data, selected, **kw):
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = DownloadDepotsTask()
        with patch("core.tasks.download_depots_task.get_settings", return_value=settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("utils.manifest_resolver.sanitize_manifest_file"), \
             patch("core.steam_api.get_app_depots", return_value={}), \
             patch("core.steam_api.get_manifest_id", return_value={}):
            prepared = task._prepare_downloads(game_data, selected, self.out_dir, **kw)
        return task, prepared

    # -- real prep: structured capture + exact DDM render -------------------

    def test_real_prep_captures_fields_and_renders_exact_ddm_argv(self):
        gd = self._game_data(
            branch="beta",
            job_type="verify",
            selected_files_list=["bin/game.exe"],
        )
        _task, prepared = self._prepare(self._settings(), gd, ["481"])
        self.assertIsInstance(prepared, PreparedDownload)
        self.assertEqual(prepared.skipped_depots, ())
        self.assertEqual(len(prepared.depots), 1)
        rec = prepared.depots[0]
        self.assertEqual(rec.depot_id, "481")
        self.assertEqual(rec.manifest_id, "999")
        self.assertTrue(rec.manifest_file_path.endswith("481_999.manifest"))
        self.assertEqual(rec.size, 1000)
        self.assertTrue(rec.validate)
        self.assertEqual(rec.branch, "beta")
        self.assertTrue(rec.use_lancache)
        self.assertTrue(rec.probe_cdn)
        self.assertEqual(rec.cell_id, 141)
        self.assertEqual(_task._requested_cell_id, 141)
        self.assertEqual(rec.max_downloads, 13)
        self.assertIsNotNone(rec.filelist_path)
        self.assertIsNone(rec.proxy_url)
        self.assertEqual(prepared.keys_path, rec.depot_keys_path)
        self.assertEqual(
            Path(prepared.keys_path).read_text(encoding="utf-8"),
            "481;" + "ab" * 32 + "\n",
        )

        # Legacy three-way unpack (the DDM edge) renders the exact argv.
        commands, skipped, sizes = prepared
        self.assertEqual(skipped, [])
        self.assertEqual(sizes, [1000])
        self.assertEqual(
            commands,
            [[
                "dotnet", prepared.dll_path,
                "-app", "480",
                "-depot", "481",
                "-manifest", "999",
                "-manifestfile", rec.manifest_file_path,
                "-depotkeys", rec.depot_keys_path,
                "-max-downloads", "13",
                "-dir", rec.download_dir,
                "-validate",
                "-branch", "beta",
                "-use-lancache",
                "-probe-cdn",
                "-loginid", str(rec.login_id),
                "-cellid", "141",
                "-filelist", rec.filelist_path,
            ]],
        )

    def test_omega_prep_and_builder_exact_argv_parity(self):
        gd = self._game_data(branch="beta", job_type="verify",
                              selected_files_list=["bin/game.exe"])
        _task, prepared = self._prepare(
            self._settings(), gd, ["481"],
            require_dotnet=False, for_omega=True,
        )
        rec = prepared.depots[0]
        # Omega prep captures no DDM concurrency at all.
        self.assertIsNone(rec.max_downloads)
        commands, _skipped, _sizes = prepared
        self.assertNotIn("-max-downloads", commands[0])

        task = OmegaDownloadTask()
        task.download_dir = prepared.download_dir
        builder_gd = {"appid": "480", "branch": "beta"}
        argv = task._build_argv(
            "/bin/omega", builder_gd, prepared,
            "socks5h://127.0.0.1:1080", None,
            intent_path="/tmp/staged-intent.json",
            speed_limit_bps=5_000_000,
        )
        self.assertEqual(
            argv,
            [
                "/bin/omega", "--machine", "-app", "480",
                "-depot", "481",
                "-manifest", "999",
                "-manifestfile", rec.manifest_file_path,
                "-depotkeys", rec.depot_keys_path,
                "-dir", rec.download_dir,
                "-cellid", "141",
                "-auto-downloads",
                "-speed-limit", "5000000",
                "-validate",
                "-filelist", rec.filelist_path,
                "-proxy", "socks5h://127.0.0.1:1080",
                "-intent", "/tmp/staged-intent.json",
            ],
        )
        # DDM-only fields never leak into the Omega worker argv.
        for absent in ("-max-downloads", "-branch", "-use-lancache",
                       "-probe-cdn", "-loginid"):
            self.assertNotIn(absent, argv)
        self.assertEqual(task._configured_speed_limit_bps, 5_000_000)
        self.assertEqual(task._launch_cell_id, 141)

        # Explicit per-attempt Direct consent replaces the proxy flag only.
        consented = task._build_argv(
            "/bin/omega", builder_gd, prepared, None, None,
            allow_direct_resume=True, speed_limit_bps=0,
        )
        self.assertIn("--allow-direct-resume", consented)
        self.assertNotIn("-proxy", consented)
        self.assertNotIn("-use-lancache", consented)

        # Plain lancache route (no proxy, no consent) is appended last
        # (before any intent) and relabels the region N/A.
        plain = task._build_argv(
            "/bin/omega", builder_gd, prepared, None, None,
            speed_limit_bps=0,
        )
        self.assertIn("-use-lancache", plain)
        self.assertEqual(task._label_suffix(), " | N/A")

    def test_proxy_prep_masks_route_flags_and_never_reprs_secret(self):
        secret_url = "socks5h://alice:s3cret@127.0.0.1:1080"
        _task, prepared = self._prepare(
            self._settings(), self._game_data(), ["481"],
            require_dotnet=False, for_omega=True, proxy_url=secret_url,
        )
        rec = prepared.depots[0]
        self.assertFalse(rec.use_lancache)
        self.assertFalse(rec.probe_cdn)
        self.assertEqual(rec.proxy_url, secret_url)
        # No credential persistence/logging surface on the record itself.
        self.assertNotIn("s3cret", repr(rec))
        self.assertNotIn("alice", repr(rec))
        self.assertNotIn("s3cret", repr(prepared))

        commands, _skipped, _sizes = prepared
        self.assertIn("-proxy", commands[0])
        self.assertEqual(commands[0][commands[0].index("-proxy") + 1], secret_url)
        self.assertNotIn("-use-lancache", commands[0])
        self.assertNotIn("-probe-cdn", commands[0])

        task = OmegaDownloadTask()
        task.download_dir = prepared.download_dir
        argv = task._build_argv(
            "/bin/omega", {"appid": "480"}, prepared, secret_url, None,
            speed_limit_bps=0,
        )
        self.assertIn("-proxy", argv)
        self.assertNotIn("-use-lancache", argv)

    def test_skipped_sizes_and_order_align_with_records(self):
        # 482 has no manifest anywhere (providers patched to miss):
        # it is skipped without leaving a size behind; valid depots
        # keep selection order in records, sizes, and DDM renders.
        _task, prepared = self._prepare(
            self._settings(), self._game_data(), ["483", "482", "481"],
        )
        self.assertEqual(prepared.skipped_depots, ("482",))
        self.assertEqual([d.depot_id for d in prepared.depots], ["483", "481"])
        self.assertEqual(prepared.depot_sizes, [3000, 1000])
        commands, skipped, sizes = prepared
        self.assertEqual(skipped, ["482"])
        self.assertEqual(sizes, [3000, 1000])
        self.assertEqual(
            [c[c.index("-depot") + 1] for c in commands], ["483", "481"]
        )

    # -- Omega consumers from records ----------------------------------------

    def test_snapshot_and_keys_path_from_records(self):
        _task, prepared = self._prepare(
            self._settings(), self._game_data(), ["481"],
            require_dotnet=False, for_omega=True,
        )
        rec = prepared.depots[0]
        base = Path(self.tmp) / "base"
        task = OmegaDownloadTask()
        task.download_dir = prepared.download_dir
        with patch("utils.helpers.get_base_path", return_value=base):
            task._snapshot_manifests_durable(prepared=prepared)
        dest = base / "manifests" / "481_999.manifest"
        self.assertTrue(dest.exists())
        self.assertEqual(dest.read_bytes(), Path(rec.manifest_file_path).read_bytes())
        self.assertEqual(task._extract_keys_path(prepared), rec.depot_keys_path)

    def test_intent_manifests_from_records_override_game_data_mirror(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        prepared = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_id="999",
                    manifest_file_path=os.path.join(self.tmp, "481_999.manifest"),
                    download_dir=self.out_dir,
                ),
            ),
            app_id="480",
            download_dir=self.out_dir,
        )
        gd = {
            "appid": "480",
            "game_name": "Spacewar",
            "manifests": {"481": "111", "482": "888"},
        }
        intent, staged_path = task._stage_intent_before_launch(
            gd, ["481", "482"], prepared, None, is_resume=False,
            proxy_required_sticky=True,
        )
        try:
            self.assertEqual(intent["manifests"]["481"], "999")
            self.assertEqual(intent["manifests"]["482"], "888")
            self.assertTrue(intent["proxy_required"])
        finally:
            if staged_path and os.path.exists(staged_path):
                os.unlink(staged_path)

    def test_partial_manifest_alignment_from_records(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        prepared = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_file_path="a.manifest",
                    cell_id=42,
                ),
                PreparedDepot(
                    depot_id="482",
                    manifest_id="777",
                    manifest_file_path="b.manifest",
                ),
            ),
            app_id="480",
            download_dir=self.out_dir,
        )
        argv = task._build_argv(
            "/bin/omega", {"appid": "480"}, prepared, None, None,
            speed_limit_bps=0,
        )
        manifests = [argv[i + 1] for i, v in enumerate(argv) if v == "-manifest"]
        self.assertEqual(manifests, ["0", "777"])
        self.assertEqual(argv[argv.index("-cellid") + 1], "42")

    # -- record invariants + no argv-parsing fallback -------------------------

    def test_records_are_immutable(self):
        rec = PreparedDepot(depot_id="481", size=1000)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            rec.size = 5
        prepared = PreparedDownload(depots=(rec,))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            prepared.depots = ()

    def test_omega_consumers_reject_legacy_argv(self):
        task = OmegaDownloadTask()
        task.download_dir = self.out_dir
        legacy_argv = [["dotnet", "-depot", "481", "-manifestfile", "a.manifest"]]
        with self.assertRaises(TypeError):
            task._build_argv("/bin/omega", {"appid": "480"}, legacy_argv, None, None)
        with self.assertRaises(TypeError):
            task._extract_keys_path(legacy_argv)
        with self.assertRaises(TypeError):
            task._snapshot_manifests_durable(prepared=legacy_argv)
        with self.assertRaises(TypeError):
            task._stage_intent_before_launch(
                {"appid": "480"}, ["481"], legacy_argv, None, is_resume=False
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
