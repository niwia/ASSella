#!/usr/bin/env python3
"""Hermetic regression tests for Stage 1 manifest identity & safe cache publication."""

import atexit
import hashlib
import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

_TEST_ROOT = tempfile.mkdtemp(prefix="omega-mf-id-env-")
atexit.register(lambda: shutil.rmtree(_TEST_ROOT, ignore_errors=True))
_TEST_HOME = Path(_TEST_ROOT) / "home"
(_TEST_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_TEST_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_TEST_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_TEST_HOME)
os.environ["XDG_DATA_HOME"] = str(_TEST_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_TEST_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_TEST_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | 0x80 if v else b)
        if not v:
            return bytes(out)


def _len_field(field_num: int, data: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(data)) + data


def _var_field(field_num: int, val: int) -> bytes:
    return _varint((field_num << 3) | 0) + _varint(val)


def make_v4_manifest(
    depot_id: int | None,
    manifest_id: int | None,
    *,
    filename: str = "bin/game.exe",
    include_metadata: bool = True,
) -> bytes:
    mapping = _len_field(1, filename.encode()) + _var_field(2, 0) + _var_field(3, 0x20)
    payload = _len_field(1, mapping)
    out = bytearray(b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload)
    if include_metadata:
        meta = bytearray()
        if depot_id is not None:
            meta.extend(_var_field(1, int(depot_id)))
        if manifest_id is not None:
            meta.extend(_var_field(2, int(manifest_id)))
        out.extend(b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + bytes(meta))
    out.extend(b"\x17\xb8\x81\x1b\x00\x00\x00\x00")
    out.extend(b"\xab\x15\xc4\x32")
    return bytes(out)


def make_v5_manifest(depot_id: int, manifest_id: int, *, filename: str = "bin/game.exe") -> bytes:
    mapping = _len_field(1, filename.encode()) + _var_field(2, 0) + _var_field(3, 0x20)
    payload = _len_field(1, mapping)
    meta = _var_field(1, int(depot_id)) + _var_field(2, int(manifest_id))
    return (
        b"\x17\xb8\x81\x1b" + len(payload).to_bytes(4, "little") + payload
        + b"\x0b\xb1\x4d\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x64\xf0\x4b\xd6"
    )


def wrap_single_zip(inner: bytes, member_name: str = "z") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, inner)
    return buf.getvalue()


class TestManifestIdentityValidation(unittest.TestCase):
    def setUp(self):
        from PyQt6.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        self.tmp = tempfile.mkdtemp(prefix="omega-mf-id-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_patch_estimate_reused_by_verify_only_for_exact_identity(self):
        from unittest.mock import patch
        from core.tasks.manifest_check_task import _fetch_new_manifest_bytes
        from core.verify_flow import refresh_via_provider
        from utils.manifest_resolver import cached_target_manifest

        root = Path(self.tmp)
        bundle = root / "cached.zip"
        with zipfile.ZipFile(bundle, "w") as zf:
            zf.writestr("481_10.manifest", make_v4_manifest(481, 10))
        raw = make_v4_manifest(481, 11)
        with (patch("utils.helpers.get_base_path", return_value=root),
              patch("core.tasks.manifest_check_task.get_base_path", return_value=root),
              patch("managers.depot_key_manager.DepotKeyManager") as keys,
              patch("core.omega_query.omega_manifest") as worker,
              patch("core.morrenus_api.generate_single_manifest", return_value=(raw, None)),
              patch("core.manifest_provider.generate_manifests_batch") as provider):
            keys.return_value.get_depot_keys.return_value = {"481": "ab" * 32}
            worker.return_value.ok = False
            _fetch_new_manifest_bytes(480, [(481, 10, 11)])
            self.assertEqual(cached_target_manifest(481, 11), raw)
            worker.reset_mock()
            result = refresh_via_provider("480", "public", bundle, [
                {"depot_id": "481", "cached_manifest_id": "10", "current_manifest_id": "11"}
            ], manifest_dirs=[])
            self.assertEqual(result, (["481"], []))
            worker.assert_not_called()
            provider.assert_not_called()
            (root / "manifests/481_11.manifest").write_bytes(make_v4_manifest(481, 10))
            self.assertIsNone(cached_target_manifest(481, 11))

    def test_valid_v4_v5_and_uint64_gid_accepted(self):
        from utils.manifest_resolver import validate_manifest_identity, manifest_gid_of

        high_gid = (1 << 63) + 1234567890123  # > signed int64 max
        raw_v4 = make_v4_manifest(3302471, high_gid)
        raw_v5 = make_v5_manifest(3302471, 8208615362065820089)

        r4 = validate_manifest_identity(raw_v4, expected_depot_id=3302471, expected_manifest_id=high_gid)
        self.assertTrue(r4.valid, r4.reason)
        self.assertEqual(r4.depot_id, 3302471)
        self.assertEqual(r4.manifest_id, high_gid)
        self.assertEqual(manifest_gid_of(raw_v4), high_gid)

        r5 = validate_manifest_identity(raw_v5, expected_depot_id="3302471", expected_manifest_id="8208615362065820089")
        self.assertTrue(r5.valid, r5.reason)
        self.assertEqual(r5.depot_id, 3302471)
        self.assertEqual(r5.manifest_id, 8208615362065820089)
        self.assertEqual(manifest_gid_of(raw_v5), 8208615362065820089)

    def test_compressed_single_manifest_vs_bundle_zip(self):
        from utils.manifest_resolver import validate_manifest_identity

        raw = make_v4_manifest(481, 999888777)
        zipped_z = wrap_single_zip(raw, "z")
        zipped_named = wrap_single_zip(raw, "481_999888777.manifest")

        res_z = validate_manifest_identity(zipped_z, expected_depot_id=481, expected_manifest_id=999888777, allow_zip=True)
        self.assertTrue(res_z.valid)
        self.assertTrue(res_z.compressed)

        res_named = validate_manifest_identity(zipped_named, expected_depot_id=481, expected_manifest_id=999888777, allow_zip=True)
        self.assertTrue(res_named.valid)

        # Disallowing ZIP rejects single-manifest ZIP cleanly
        self.assertFalse(validate_manifest_identity(zipped_z, 481, 999888777, allow_zip=False).valid)

        # Multi-entry Hubcap bundle ZIP is never accepted as a manifest
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("480.lua", "addappid(480)")
            zf.writestr("481_999888777.manifest", raw)
        self.assertFalse(validate_manifest_identity(buf.getvalue(), 481, 999888777, allow_zip=True).valid)

    def test_wrong_gid_and_wrong_depot_rejected_even_with_matching_filename(self):
        from utils.manifest_resolver import validate_manifest_identity

        p = Path(self.tmp) / "3302471_8208615362065820089.manifest"
        p.write_bytes(make_v4_manifest(3302471, 7035917902856693658))

        r_gid = validate_manifest_identity(p, expected_depot_id=3302471, expected_manifest_id=8208615362065820089)
        self.assertFalse(r_gid.valid)
        self.assertTrue(r_gid.mismatch)
        self.assertIn("8208615362065820089", r_gid.reason)
        self.assertIn("7035917902856693658", r_gid.reason)

        r_depot = validate_manifest_identity(p, expected_depot_id=4310081, expected_manifest_id=7035917902856693658)
        self.assertFalse(r_depot.valid)
        self.assertTrue(r_depot.mismatch)
        self.assertIn("4310081", r_depot.reason)

    def test_malformed_truncated_and_missing_steam_dep_never_pass(self):
        from utils.manifest_resolver import validate_manifest_identity

        valid = make_v4_manifest(481, 999)
        truncated_payload = valid[:10]
        # Truncate inside metadata body specifically:
        meta_idx = valid.index(b"\xbe\x12\x48\x1f")
        truncated_meta = valid[: meta_idx + 10]

        for bad in (b"", b"short", b"<html>502</html>", truncated_payload, truncated_meta, b"\xd0\x17\xf6\x71" + b"\x00" * 32):
            res = validate_manifest_identity(bad, expected_depot_id=481, expected_manifest_id=999)
            self.assertFalse(res.valid, f"unexpected pass on {bad[:12]!r}: {res}")
            self.assertFalse(res.structurally_valid)

        # Even if steam.core.manifest is absent, validate_manifest_identity still validates strictly
        with patch.dict(sys.modules, {"steam.core.manifest": None}):
            self.assertFalse(
                validate_manifest_identity(b"\xd0\x17\xf6\x71" + b"\x00" * 32, 481, 999).valid
            )
            self.assertTrue(validate_manifest_identity(valid, 481, 999).valid)

    def test_legacy_payload_only_distinguished_from_mismatch_and_corrupt(self):
        from utils.manifest_resolver import validate_manifest_identity

        legacy = make_v4_manifest(None, None, include_metadata=False)
        res_ok = validate_manifest_identity(legacy, expected_depot_id=481, expected_manifest_id=999, require_identity=False)
        self.assertTrue(res_ok.valid, res_ok.reason)
        self.assertTrue(res_ok.structurally_valid)
        self.assertTrue(res_ok.legacy_missing_identity)
        self.assertFalse(res_ok.mismatch)

        res_strict = validate_manifest_identity(legacy, expected_depot_id=481, expected_manifest_id=999, require_identity=True)
        self.assertFalse(res_strict.valid)
        self.assertTrue(res_strict.structurally_valid)
        self.assertTrue(res_strict.legacy_missing_identity)
        self.assertFalse(res_strict.mismatch)

    def test_atomic_writer_preserves_existing_valid_cache_on_mismatch(self):
        from utils.manifest_resolver import write_validated_manifest_bytes

        dest = Path(self.tmp) / "481_200.manifest"
        good = make_v4_manifest(481, 200, filename="good.bin")
        bad = make_v4_manifest(481, 100, filename="bad.bin")

        ok1, _, _ = write_validated_manifest_bytes(dest, good, expected_depot_id=481, expected_manifest_id=200, write_sha=True)
        self.assertTrue(ok1)
        sha_path = Path(f"{dest}.sha")
        self.assertEqual(sha_path.read_bytes(), hashlib.sha1(good).digest())

        ok2, reason, _ = write_validated_manifest_bytes(dest, bad, expected_depot_id=481, expected_manifest_id=200, write_sha=True)
        self.assertFalse(ok2)
        self.assertIn("200", reason)
        self.assertEqual(dest.read_bytes(), good)
        self.assertEqual(sha_path.read_bytes(), hashlib.sha1(good).digest())

    def test_snapshot_manifests_durable_rejects_mismatched_gid(self):
        from core.tasks.omega_download_task import OmegaDownloadTask
        from core.tasks.prepared_download import PreparedDepot, PreparedDownload

        base_dir = Path(self.tmp) / "base_snap"
        src = Path(self.tmp) / "481_200.manifest"
        src.write_bytes(make_v4_manifest(481, 100))  # GID 100 under *_200.manifest

        task = OmegaDownloadTask()
        prepared = PreparedDownload(
            depots=(
                PreparedDepot(
                    depot_id="481",
                    manifest_id="200",
                    manifest_file_path=str(src),
                    download_dir=str(Path(self.tmp) / "game"),
                ),
            ),
            app_id="480",
            download_dir=str(Path(self.tmp) / "game"),
        )
        with patch("utils.helpers.get_base_path", return_value=base_dir):
            task._snapshot_manifests_durable(prepared=prepared)

        self.assertFalse((base_dir / "manifests" / "481_200.manifest").exists())

    def test_delta_cache_and_depotcache_reject_mismatch_and_pick_good_alternate(self):
        from managers.finalize.post_install import PostInstallMixin
        from managers.cli_manager import CLITaskManager
        import logging

        dest_lib = Path(self.tmp) / "lib"
        game_dir = dest_lib / "steamapps" / "common" / "Spacewar"
        depotcache = dest_lib / "depotcache"
        base_dir = Path(self.tmp) / "base_pub"
        stale_tmp = Path(self.tmp) / "stale_tmp"
        (base_dir / "manifests").mkdir(parents=True)
        depotcache.mkdir(parents=True)
        stale_tmp.mkdir(parents=True)
        game_dir.mkdir(parents=True)

        bad = make_v4_manifest(481, 100)
        good_481 = make_v4_manifest(481, 200)
        good_482 = make_v4_manifest(482, 300)

        # Dir 1 (depotcache) has poisoned 481_200, Dir 2 (base/manifests) has real 481_200
        (depotcache / "481_200.manifest").write_bytes(bad)
        (base_dir / "manifests" / "481_200.manifest").write_bytes(good_481)
        (base_dir / "manifests" / "482_300.manifest").write_bytes(good_482)

        class _Host(PostInstallMixin):
            pass

        host = _Host()
        host.current_dest_path = str(dest_lib)
        host.download_task = None
        # Complete installation intent includes sibling depot 482 even on partial resume
        host.game_data = {
            "appid": "480",
            "installdir": "Spacewar",
            "manifests": {"481": "200", "482": "300"},
        }
        with patch("managers.finalize.post_install.get_base_path", return_value=base_dir):
            host._seed_ddm_delta_cache()

        ddm = game_dir / ".DepotDownloader"
        self.assertEqual((ddm / "481_200.manifest").read_bytes(), good_481)
        self.assertEqual((ddm / "481_200.manifest.sha").read_bytes(), hashlib.sha1(good_481).digest())
        self.assertEqual((ddm / "482_300.manifest").read_bytes(), good_482)
        self.assertEqual((ddm / "482_300.manifest.sha").read_bytes(), hashlib.sha1(good_482).digest())

        # CLITaskManager._move_manifests_to_depotcache: poisoned candidate in temp dir skipped, good in .DepotDownloader copied
        (stale_tmp / "481_200.manifest").write_bytes(bad)
        depotcache2 = Path(self.tmp) / "lib2"
        game2 = depotcache2 / "steamapps" / "common" / "Spacewar"
        (game2 / ".DepotDownloader").mkdir(parents=True)
        (game2 / ".DepotDownloader" / "481_200.manifest").write_bytes(good_481)

        tm = CLITaskManager(MagicMock(), logging.getLogger("test"))
        tm.current_dest_path = str(depotcache2)
        tm.game_data = {"appid": "480", "installdir": "Spacewar", "manifests": {"481": "200"}}
        with patch("tempfile.gettempdir", return_value=str(stale_tmp)):
            tm._move_manifests_to_depotcache()
        self.assertEqual((depotcache2 / "depotcache" / "481_200.manifest").read_bytes(), good_481)

    def test_prepare_downloads_skips_bad_cache_and_bounds_failed_recovery(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        dest_lib = Path(self.tmp) / "prep_lib"
        base_dir = Path(self.tmp) / "prep_base"
        (dest_lib / "depotcache").mkdir(parents=True)
        (base_dir / "manifests").mkdir(parents=True)

        bad = make_v4_manifest(3302471, 7035917902856693658)
        good = make_v4_manifest(3302471, 8208615362065820089)
        (dest_lib / "depotcache" / "3302471_8208615362065820089.manifest").write_bytes(bad)
        (base_dir / "manifests" / "3302471_8208615362065820089.manifest").write_bytes(good)

        task = DownloadDepotsTask()
        fake_settings = MagicMock()
        fake_settings.value.side_effect = lambda k, default=None, **kw: default
        gd = {
            "appid": "457140",
            "game_name": "ONI",
            "installdir": "ONI",
            "manifests": {"3302471": "8208615362065820089"},
            "depots": {"3302471": {"key": "ab" * 32, "size": "100"}},
        }
        with patch("core.tasks.download_depots_task.get_base_path", return_value=base_dir), \
             patch("core.tasks.download_depots_task.get_settings", return_value=fake_settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("core.morrenus_api.generate_single_manifest") as mock_gen:
            prepared = task._prepare_downloads(gd, ["3302471"], str(dest_lib), for_omega=True)

        mock_gen.assert_not_called()
        self.assertEqual(prepared.skipped_depots, ())
        self.assertEqual(Path(prepared.depots[0].manifest_file_path).read_bytes(), good)

        # When both caches have bad bytes and bounded recovery also returns bad bytes:
        (base_dir / "manifests" / "3302471_8208615362065820089.manifest").write_bytes(bad)
        errors = []
        task2 = DownloadDepotsTask()
        task2.progress.connect(lambda m: errors.append(m) if "ERROR:" in m else None)
        with patch("core.tasks.download_depots_task.get_base_path", return_value=base_dir), \
             patch("core.tasks.download_depots_task.get_settings", return_value=fake_settings), \
             patch("core.tasks.download_depots_task.get_dotnet_path", return_value="dotnet"), \
             patch("tempfile.gettempdir", return_value=self.tmp), \
             patch("core.morrenus_api.generate_single_manifest", return_value=(bad, None)) as mock_gen2, \
             patch("core.morrenus_api.download_manifest", return_value=(None, "no bundle")):
            prepared2 = task2._prepare_downloads(gd, ["3302471"], str(dest_lib), for_omega=True)

        self.assertEqual(prepared2.skipped_depots, ("3302471",))
        self.assertLessEqual(mock_gen2.call_count, 2)  # prep + single bounded emergency recovery
        self.assertTrue(any("3302471" in e and "8208615362065820089" in e for e in errors), errors)

    def test_resolve_saved_manifest_overrides_skips_bad_and_uses_good_alternate(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        lib = Path(self.tmp) / "res_lib"
        base = Path(self.tmp) / "res_base"
        (base / "manifests").mkdir(parents=True)
        (lib / "depotcache").mkdir(parents=True)

        good = make_v4_manifest(481, 999)
        bad = make_v4_manifest(481, 111)
        (base / "manifests" / "481_999.manifest").write_bytes(bad)
        (lib / "depotcache" / "481_999.manifest").write_bytes(good)

        task = OmegaDownloadTask()
        task.download_dir = str(lib / "steamapps" / "common" / "Game")
        task.dest_path = str(lib)
        with patch("utils.helpers.get_base_path", return_value=base):
            overrides, missing = task._resolve_saved_manifest_overrides(
                [{"depot_id": "481", "manifest_id": "999", "manifest_path": str(Path(self.tmp) / "dead.manifest")}]
            )
        self.assertEqual(missing, [])
        self.assertEqual(overrides, {"481": str(lib / "depotcache" / "481_999.manifest")})

    def test_save_manifest_with_sidecar_validates_workshop_identity(self):
        from utils.steam_manifest import save_manifest_with_sidecar

        out_dir = Path(self.tmp) / "ws_manifests"
        good_ws = make_v4_manifest(4000, 999888777)
        bad_ws = make_v4_manifest(4000, 123456)

        mf, sha = save_manifest_with_sidecar("4000", "999888777", good_ws, out_dir)
        self.assertEqual(mf.read_bytes(), good_ws)
        self.assertEqual(sha.read_bytes(), hashlib.sha1(good_ws).digest())

        with self.assertRaises(ValueError):
            save_manifest_with_sidecar("4000", "999888777", bad_ws, out_dir)
        # Good file on disk must remain untouched.
        self.assertEqual(mf.read_bytes(), good_ws)

    def test_stage11_rejects_malformed_nested_payload_and_preserves_cache(self):
        from steam.core.manifest import DepotManifest
        from utils import manifest_resolver as mr

        dm = DepotManifest()
        dm.metadata.depot_id = 731
        dm.metadata.gid_manifest = 200
        good = dm.serialize(compress=False)

        # Genuine outer framing with malformed nested FileMapping (`0A 01 FF`).
        payload_len = int.from_bytes(good[4:8], "little")
        bad_payload = b"\x0a\x01\xff"
        bad_nested = (
            good[:4]
            + len(bad_payload).to_bytes(4, "little")
            + bad_payload
            + good[8 + payload_len :]
        )

        # Truncated 2 bytes from genuine serialized final EOF marker.
        truncated_eof = good[:-2]

        # Conflicting duplicate Metadata sections.
        meta_payload = _var_field(1, 731) + _var_field(2, 200)
        meta_other = _var_field(1, 731) + _var_field(2, 201)
        conflict_meta = (
            b"\xd0\x17\xf6\x71" + len(b"").to_bytes(4, "little")
            + b"\xbe\x12\x48\x1f" + len(meta_payload).to_bytes(4, "little") + meta_payload
            + b"\xbe\x12\x48\x1f" + len(meta_other).to_bytes(4, "little") + meta_other
            + b"\xab\x15\xc4\x32"
        )

        # Bad nested ChunkData (short 10-byte SHA instead of 20) & empty-chunk nonzero regular file.
        bad_chunk_mapping = _len_field(1, b"bin/a.bin") + _var_field(2, 100) + _len_field(6, _len_field(1, b"x" * 10))
        bad_chunk_payload = _len_field(1, bad_chunk_mapping)
        bad_chunk = (
            b"\xd0\x17\xf6\x71" + len(bad_chunk_payload).to_bytes(4, "little") + bad_chunk_payload
            + b"\xbe\x12\x48\x1f" + len(meta_payload).to_bytes(4, "little") + meta_payload
            + b"\xab\x15\xc4\x32"
        )

        zero_chunks_mapping = _len_field(1, b"bin/nonzero.bin") + _var_field(2, 128) + _var_field(3, 0)
        zero_chunks_payload = _len_field(1, zero_chunks_mapping)
        zero_chunks_mf = (
            b"\xd0\x17\xf6\x71" + len(zero_chunks_payload).to_bytes(4, "little") + zero_chunks_payload
            + b"\xbe\x12\x48\x1f" + len(meta_payload).to_bytes(4, "little") + meta_payload
            + b"\xab\x15\xc4\x32"
        )

        # Modern V5 payload magic missing EOF marker.
        v5_missing_eof = (
            b"\x17\xb8\x81\x1b" + b"\x04\x00\x00\x00" + b"junk"
            + b"\xbe\x12\x48\x1f" + len(meta_payload).to_bytes(4, "little") + meta_payload
        )

        dest = Path(self.tmp) / "cache_preserve" / "731_200.manifest"
        sha_path = Path(str(dest) + ".sha")
        ok, reason, _ = mr.write_validated_manifest_bytes(dest, good, 731, 200, write_sha=True)
        self.assertTrue(ok, reason)
        good_sha = sha_path.read_bytes()

        for label, bad_bytes in [
            ("nested_0a01ff", bad_nested),
            ("truncated_eof", truncated_eof),
            ("conflict_meta", conflict_meta),
            ("bad_chunk_sha", bad_chunk),
            ("zero_chunks_nonzero", zero_chunks_mf),
            ("v5_missing_eof", v5_missing_eof),
        ]:
            with self.subTest(label=label):
                self.assertFalse(mr.is_valid_manifest(bad_bytes))
                ok_bad, reason_bad, _ = mr.write_validated_manifest_bytes(
                    dest, bad_bytes, 731, 200, write_sha=True
                )
                self.assertFalse(ok_bad, reason_bad)
                self.assertEqual(dest.read_bytes(), good)
                self.assertEqual(sha_path.read_bytes(), good_sha)

    def test_stage11_monkeypatched_is_valid_manifest_cannot_bypass_publication(self):
        from utils import manifest_resolver as mr

        dest = Path(self.tmp) / "bypass_guard" / "731_200.manifest"
        with patch("utils.manifest_resolver.is_valid_manifest", return_value=True):
            ok, reason, _ = mr.write_validated_manifest_bytes(dest, b"not-a-manifest", 731, 200)
        self.assertFalse(ok)
        self.assertNotIn("patched", reason)
        self.assertFalse(dest.exists())

    def test_stage11_preserves_legacy_payload_only_without_eof(self):
        from utils import manifest_resolver as mr

        legacy = make_v4_manifest(None, None, include_metadata=False)
        res = mr.validate_manifest_identity(legacy)
        self.assertTrue(res.valid, res.reason)
        self.assertTrue(res.legacy_missing_identity)


if __name__ == "__main__":
    unittest.main(verbosity=2)
