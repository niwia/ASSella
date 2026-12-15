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
from core.tasks.manifest_check_task import _fetch_new_manifest_bytes  # noqa: E402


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
