#!/usr/bin/env python3
"""Wiring tests for the Rust-first batched manifest fetch in manifest_check_task.

_fetch_new_manifest_bytes tries one batched omega_factor `manifest` fetch,
decrypts filenames locally via at0m.unpack_and_process_manifest, and falls
back per-depot to morrenus_api.generate_single_manifest. All transports
mocked; no network.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_manifest_check_wiring.py
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import OmegaQueryResult  # noqa: E402
from core.tasks.manifest_check_task import (  # noqa: E402
    ManifestCheckTask,
    _estimate_patch_bytes,
    _fetch_new_manifest_bytes,
)


def make_fake_omega(files):
    """Fake omega_manifest writing `files` {(depot,gid): bytes} into out_dir."""

    def fake(appid, targets, out_dir=None, **_kw):
        entries = []
        for depot_id, gid in targets:
            path = Path(out_dir) / f"{depot_id}_{gid}.manifest"
            path.write_bytes(files[(depot_id, gid)])
            entries.append(
                {"depot_id": depot_id, "manifest_id": gid, "path": str(path)}
            )
        return OmegaQueryResult(
            ok=True, data={"manifests": entries}, returncode=0
        )

    return fake


def patch_dkm(keys):
    cls = MagicMock()
    cls.return_value.get_depot_keys.return_value = keys
    return patch("managers.depot_key_manager.DepotKeyManager", cls)


DIFFS = [(481, 100, 111), (229006, 200, 222)]
KEYS = {"481": "ab" * 32, "229006": "cd" * 32}
FILES = {(481, 111): b"raw481", (229006, 222): b"raw229006"}


class RustFirstManifestFetchTests(unittest.TestCase):
    def test_batched_hit_decrypts_and_skips_morrenus(self):
        def fake_unpack(data, depot_key=None):
            return b"DECRYPTED:" + data

        with patch_dkm(KEYS), patch(
            "core.omega_query.omega_manifest", make_fake_omega(FILES)
        ), patch(
            "core.at0m.unpack_and_process_manifest", fake_unpack
        ), patch(
            "core.morrenus_api.generate_single_manifest"
        ) as mock_gen:
            fetched = _fetch_new_manifest_bytes(480, DIFFS)

        self.assertEqual(
            fetched,
            {"481": b"DECRYPTED:raw481", "229006": b"DECRYPTED:raw229006"},
        )
        mock_gen.assert_not_called()

    def test_batch_failure_falls_back_per_depot_with_proxy_kwargs(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="nonzero_exit", detail="boom"
        )
        gen_calls = []

        def fake_gen(depot_id, gid, depot_key=None, **kwargs):
            gen_calls.append((depot_id, gid, depot_key, kwargs))
            return f"gen-{depot_id}".encode(), None

        with patch_dkm(KEYS), patch(
            "core.omega_query.omega_manifest", return_value=miss
        ), patch("core.at0m.unpack_and_process_manifest") as mock_unpack, patch(
            "core.morrenus_api.generate_single_manifest", fake_gen
        ):
            fetched = _fetch_new_manifest_bytes(
                480,
                DIFFS,
                proxy_url="socks5h://127.0.0.1:1080",
                require_proxy=True,
            )

        self.assertEqual(fetched, {"481": b"gen-481", "229006": b"gen-229006"})
        mock_unpack.assert_not_called()
        self.assertEqual(len(gen_calls), 2)
        for depot_id, gid, depot_key, kwargs in gen_calls:
            self.assertEqual(depot_key, KEYS[depot_id])
            self.assertEqual(kwargs["proxy_url"], "socks5h://127.0.0.1:1080")
            self.assertTrue(kwargs["require_proxy"])

    def test_proxy_rejected_short_circuits_without_morrenus(self):
        rejected = OmegaQueryResult(
            ok=False, error_kind="proxy_rejected", detail="proxy required"
        )
        with patch_dkm(KEYS), patch(
            "core.omega_query.omega_manifest", return_value=rejected
        ), patch(
            "core.morrenus_api.generate_single_manifest"
        ) as mock_gen:
            fetched = _fetch_new_manifest_bytes(
                480, DIFFS, require_proxy=True
            )
        self.assertEqual(fetched, {})
        mock_gen.assert_not_called()

    def test_binary_missing_falls_back(self):
        miss = OmegaQueryResult(
            ok=False,
            error_kind="binary_missing",
            detail="omega_factor binary not found",
        )
        with patch_dkm(KEYS), patch(
            "core.omega_query.omega_manifest", return_value=miss
        ), patch(
            "core.morrenus_api.generate_single_manifest",
            side_effect=lambda d, g, depot_key=None, **kw: (f"gen-{d}".encode(), None),
        ) as mock_gen:
            fetched = _fetch_new_manifest_bytes(480, DIFFS)
        mock_gen.assert_called()
        self.assertEqual(set(fetched), {"481", "229006"})

    def test_partial_unpack_failure_falls_back_only_that_depot(self):
        def fake_unpack(data, depot_key=None):
            if data == b"raw481":
                return None
            return b"DECRYPTED:" + data

        with patch_dkm(KEYS), patch(
            "core.omega_query.omega_manifest", make_fake_omega(FILES)
        ), patch("core.at0m.unpack_and_process_manifest", fake_unpack), patch(
            "core.morrenus_api.generate_single_manifest",
            side_effect=lambda d, g, depot_key=None, **kw: (b"gen-481", None),
        ) as mock_gen:
            fetched = _fetch_new_manifest_bytes(480, DIFFS)

        self.assertEqual(fetched["229006"], b"DECRYPTED:raw229006")
        self.assertEqual(fetched["481"], b"gen-481")
        mock_gen.assert_called_once()
        self.assertEqual(mock_gen.call_args.args, ("481", "111"))

    def test_no_depot_key_omits_rust_bytes_and_falls_back(self):
        with patch_dkm({}), patch(
            "core.omega_query.omega_manifest", make_fake_omega(FILES)
        ), patch(
            "core.at0m.unpack_and_process_manifest"
        ) as mock_unpack, patch(
            "core.morrenus_api.generate_single_manifest",
            side_effect=lambda d, g, depot_key=None, **kw: (f"gen-{d}".encode(), None),
        ) as mock_gen:
            fetched = _fetch_new_manifest_bytes(480, DIFFS)

        mock_unpack.assert_not_called()
        self.assertEqual(mock_gen.call_count, 2)
        self.assertEqual(fetched, {"481": b"gen-481", "229006": b"gen-229006"})
        for _args, kwargs in mock_gen.call_args_list:
            self.assertIsNone(kwargs["depot_key"])


def _manifest(files):
    """Real steam DepotManifest bytes (pattern from test_update_check_stage)."""
    from steam.core.manifest import DepotManifest

    man = DepotManifest()
    man.metadata.depot_id = 1
    man.metadata.gid_manifest = 1
    for name, size, sha in files:
        mapping = man.payload.mappings.add()
        mapping.filename = name + "\x00"
        mapping.size = size
        mapping.sha_content = sha
    return man.serialize()


# depot 481: changed b.txt (20->30) + new c.txt (40) => fallback total 70.
OLD_481 = _manifest([("a.txt", 10, b"a" * 20), ("b.txt", 20, b"b" * 20)])
NEW_481 = _manifest(
    [("a.txt", 10, b"a" * 20), ("b.txt", 30, b"c" * 20), ("c.txt", 40, b"d" * 20)]
)
# depot 229006: unchanged x.txt + new y.txt (25) => fallback total 25.
OLD_229006 = _manifest([("x.txt", 10, b"x" * 20)])
NEW_229006 = _manifest([("x.txt", 10, b"x" * 20), ("y.txt", 25, b"y" * 20)])

ESTIMATE_DIFFS = [(481, 100, 111), (229006, 200, 222)]
ESTIMATE_NEW = {"481": NEW_481, "229006": NEW_229006}
ESTIMATE_OLD = {"481": OLD_481, "229006": OLD_229006}


def _patch_estimate_seams(new_bytes, old_by_key):
    """Patch _fetch_new_manifest_bytes + _read_depotcache_manifest."""
    return (
        patch(
            "core.tasks.manifest_check_task._fetch_new_manifest_bytes",
            return_value=new_bytes,
        ),
        patch(
            "core.tasks.manifest_check_task._read_depotcache_manifest",
            side_effect=lambda appid, depot_id, saved_gid: old_by_key.get(
                (depot_id, saved_gid)
            ),
        ),
    )


class EstimatePatchBytesWithOmegaDiffTests(unittest.TestCase):
    def test_patch_estimate_requires_dispatch_route_or_skips(self):
        with patch("utils.kuroko.categories.cdn_requires_route", return_value=True):
            task = ManifestCheckTask([{"appid": "480"}], estimate_patch=True)
        proxy = "http://127.0.0.1:9999"
        with (
            patch("core.tasks.smart_update_task.acquire_preparation_proxy", return_value=(proxy, "lease", True)) as acquire,
            patch("core.tasks.smart_update_task.release_preparation_proxy") as release,
            patch("core.tasks.manifest_check_task._estimate_patch_bytes", return_value=100) as estimate,
        ):
            self.assertEqual(task._estimate_patch(480, ESTIMATE_DIFFS), 100)
            estimate.assert_called_once_with(480, ESTIMATE_DIFFS, proxy_url=proxy, require_proxy=True)
            release.assert_called_once_with("lease")
            acquire.side_effect = RuntimeError("unavailable")
            self.assertIsNone(task._estimate_patch(480, ESTIMATE_DIFFS))
            self.assertEqual(estimate.call_count, 1)

    def test_multi_depot_omega_hit_skips_fallback(self):
        p_fetch, p_read = _patch_estimate_seams(
            ESTIMATE_NEW, {(481, 100): OLD_481, (229006, 200): OLD_229006}
        )
        results = [
            OmegaQueryResult(
                ok=True,
                data={"download_compressed_bytes": 111, "download_uncompressed_bytes": 130},
                returncode=0,
            ),
            OmegaQueryResult(
                ok=True,
                data={"download_compressed_bytes": 222, "download_uncompressed_bytes": 260},
                returncode=0,
            ),
        ]
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", side_effect=results
        ) as mock_diff, patch.object(
            ManifestCheckTask, "estimate_patch_size"
        ) as mock_est:
            total = _estimate_patch_bytes(480, ESTIMATE_DIFFS)

        self.assertEqual(total, 111 + 222)
        mock_est.assert_not_called()
        self.assertEqual(mock_diff.call_count, 2)
        self.assertEqual(
            mock_diff.call_args_list[0].kwargs["depotkey"], KEYS["481"]
        )
        self.assertEqual(
            mock_diff.call_args_list[1].kwargs["depotkey"], KEYS["229006"]
        )

    def test_binary_missing_falls_back_to_real_estimate(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="binary_missing", detail="not found"
        )
        p_fetch, p_read = _patch_estimate_seams(
            ESTIMATE_NEW, {(481, 100): OLD_481, (229006, 200): OLD_229006}
        )
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", return_value=miss
        ):
            total = _estimate_patch_bytes(480, ESTIMATE_DIFFS)
        # 481: changed 30 + new 40 = 70; 229006: new 25.
        self.assertEqual(total, 70 + 25)

    def test_missing_baseline_skips_omega_for_that_depot(self):
        p_fetch, p_read = _patch_estimate_seams(
            ESTIMATE_NEW, {(229006, 200): OLD_229006}  # 481 baseline missing
        )
        hit = OmegaQueryResult(
            ok=True,
            data={"download_compressed_bytes": 222, "download_uncompressed_bytes": 260},
            returncode=0,
        )
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", return_value=hit
        ) as mock_diff:
            total = _estimate_patch_bytes(480, ESTIMATE_DIFFS)
        mock_diff.assert_called_once()
        # 481 fallback with no baseline = full new size 10+30+40=80; +222.
        self.assertEqual(total, 80 + 222)

    def test_chunkless_guard_falls_back(self):
        guard_data = {
            "download_compressed_bytes": 0,
            "download_uncompressed_bytes": 0,
            "files_added": 1,
            "files_modified": 0,
            "total_new_bytes": 40,
        }
        hit = OmegaQueryResult(ok=True, data=guard_data, returncode=0)
        p_fetch, p_read = _patch_estimate_seams(
            {"481": NEW_481}, {(481, 100): OLD_481}
        )
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", return_value=hit
        ):
            total = _estimate_patch_bytes(480, [(481, 100, 111)])
        self.assertEqual(total, 70)  # real fallback, not the bogus 0

    def test_fallback_none_propagates(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="nonzero_exit", detail="boom"
        )
        p_fetch, p_read = _patch_estimate_seams(
            {"481": NEW_481}, {(481, 100): b"not-a-manifest"}
        )
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", return_value=miss
        ):
            total = _estimate_patch_bytes(480, [(481, 100, 111)])
        self.assertIsNone(total)

    def test_omega_diff_exception_falls_back(self):
        p_fetch, p_read = _patch_estimate_seams(
            {"481": NEW_481}, {(481, 100): OLD_481}
        )
        with patch_dkm(KEYS), p_fetch, p_read, patch(
            "core.omega_query.omega_diff", side_effect=RuntimeError("boom")
        ):
            total = _estimate_patch_bytes(480, [(481, 100, 111)])
        self.assertEqual(total, 70)


if __name__ == "__main__":
    unittest.main(verbosity=2)
