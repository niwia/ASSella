#!/usr/bin/env python3
"""Wiring tests for the Rust-first workshop-info attempt in fetch_workshop_manifest.

The Rust `omega_factor workshop-info` subcommand (via core.omega_query) is
tried before the WebAPI GetPublishedFileDetails POST; a modern-manifest hit
with a resolvable depot key generates directly, everything else falls
through to the existing WebAPI -> providers flow. All transports mocked.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_workshop_wiring.py
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core import manifest_provider as mp  # noqa: E402
from core.omega_query import OmegaQueryResult  # noqa: E402

KEY = "a" * 64


def omega_ok(item):
    return OmegaQueryResult(ok=True, data={"items": [item]}, returncode=0)


def modern_item(**overrides):
    item = {
        "publishedfileid": "12345",
        "result": 1,
        "consumer_appid": 4000,
        "creator_appid": 4000,
        "title": "PAC3",
        "filename": "pac3.zip",
        "file_size": 999,
        "file_url": "",
        "hcontent_file": "12345",
        "hcontent_preview": "0",
        "time_updated": 1700000000,
        "kind": "modern_manifest",
    }
    item.update(overrides)
    return item


def webapi_resp(details):
    fake = MagicMock()
    fake.status_code = 200
    fake.json.return_value = {"response": {"publishedfiledetails": [details]}}
    return fake


class _MissDKM:
    def get_depot_key(self, _app):
        return None

    def get_depot_keys(self, _app):
        return {}


class WorkshopWiringTests(unittest.TestCase):
    def _setup_keys(self, base: Path, contents=None):
        keys = base / "db" / "workshop_keys.txt"
        keys.parent.mkdir(parents=True, exist_ok=True)
        if contents is not None:
            keys.write_text(contents, encoding="utf-8")
        return keys

    def _patches(self, base, keys, save_path):
        return (
            patch("utils.network_status.is_hard_offline", return_value=False),
            patch("utils.paths.Paths.workshop_keys", return_value=keys),
            patch(
                "utils.steam_manifest.save_manifest_with_sidecar",
                return_value=(save_path, save_path.with_suffix(".sha")),
            ),
            patch.object(mp, "providers_with", return_value=[]),
        )

    def test_modern_hit_with_known_key_skips_webapi(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            keys = self._setup_keys(base, f"4000;{KEY}\n")
            saved = base / "out" / "4000_12345.manifest"
            p_offline, p_keys, p_save, p_prov = self._patches(base, keys, saved)
            with p_offline, p_keys, p_save, p_prov, patch.object(
                mp, "omega_workshop_info", return_value=omega_ok(modern_item())
            ) as mock_omega, patch.object(
                mp, "generate_single_manifest", return_value=(b"bytes", None)
            ) as mock_gen, patch("requests.post") as mock_post:
                res, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=base / "out"
                )
            self.assertIsNone(err)
            self.assertEqual(res["appid"], "4000")
            self.assertEqual(res["manifest_id"], "12345")
            self.assertEqual(res["title"], "PAC3")
            self.assertEqual(res["depot_key"], KEY)
            mock_gen.assert_called_once()
            args, kwargs = mock_gen.call_args
            self.assertEqual(args, ("4000", "12345"))
            self.assertEqual(kwargs["depot_key"], KEY)
            mock_post.assert_not_called()
            mock_omega.assert_called_once()
            self.assertEqual(mock_omega.call_args.args[0], [12345])

    def test_modern_hit_without_key_falls_through_to_webapi(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            keys = self._setup_keys(base, "")
            saved = base / "out" / "4000_12345.manifest"
            p_offline, p_keys, p_save, p_prov = self._patches(base, keys, saved)
            fake_dkm_cls = MagicMock(return_value=_MissDKM())
            fake_dkm_cls.get_instance.return_value = _MissDKM()
            details = {
                "consumer_app_id": "4000",
                "hcontent_file": "12345",
                "title": "PAC3",
            }
            with p_offline, p_keys, p_save, p_prov, patch.object(
                mp, "omega_workshop_info", return_value=omega_ok(modern_item())
            ), patch.object(
                mp, "generate_single_manifest"
            ) as mock_gen, patch(
                "requests.post", return_value=webapi_resp(details)
            ) as mock_post, patch(
                "managers.depot_key_manager.DepotKeyManager", fake_dkm_cls
            ):
                res, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=base / "out"
                )
            self.assertIsNone(res)
            self.assertIsInstance(err, str)
            mock_post.assert_called_once()
            mock_gen.assert_not_called()

    def _fallthrough_via_webapi(self, item):
        """Non-modern kinds fall through; WebAPI has no hcontent -> no generate."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            keys = self._setup_keys(base, f"4000;{KEY}\n")
            saved = base / "out" / "4000_12345.manifest"
            p_offline, p_keys, p_save, p_prov = self._patches(base, keys, saved)
            details = {
                "consumer_app_id": "4000",
                "hcontent_file": "",
                "title": "PAC3",
            }
            with p_offline, p_keys, p_save, p_prov, patch.object(
                mp, "omega_workshop_info", return_value=omega_ok(item)
            ), patch.object(mp, "generate_single_manifest") as mock_gen, patch(
                "requests.post", return_value=webapi_resp(details)
            ) as mock_post:
                res, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=base / "out"
                )
            self.assertIsNone(res)
            self.assertIsInstance(err, str)
            mock_post.assert_called_once()
            mock_gen.assert_not_called()

    def test_direct_url_kind_falls_through(self):
        self._fallthrough_via_webapi(
            modern_item(
                kind="direct_url",
                file_url="https://x/y",
                hcontent_file="0",
            )
        )

    def test_legacy_kind_falls_through(self):
        self._fallthrough_via_webapi(
            modern_item(kind="legacy_ugc_requires_account", hcontent_file="0")
        )

    def test_error_kind_falls_through(self):
        self._fallthrough_via_webapi(modern_item(kind="error", result=9))

    def test_binary_missing_uses_webapi_success_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            keys = self._setup_keys(base, f"4000;{KEY}\n")
            saved = base / "out" / "4000_12345.manifest"
            p_offline, p_keys, p_save, p_prov = self._patches(base, keys, saved)
            miss = OmegaQueryResult(
                ok=False,
                error_kind="binary_missing",
                detail="omega_factor binary not found",
            )
            details = {
                "consumer_app_id": "4000",
                "hcontent_file": "12345",
                "title": "PAC3",
            }
            with p_offline, p_keys, p_save, p_prov, patch.object(
                mp, "omega_workshop_info", return_value=miss
            ), patch.object(
                mp, "generate_single_manifest", return_value=(b"bytes", None)
            ) as mock_gen, patch(
                "requests.post", return_value=webapi_resp(details)
            ) as mock_post:
                res, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=base / "out"
                )
            self.assertIsNone(err)
            self.assertEqual(res["appid"], "4000")
            self.assertEqual(res["manifest_id"], "12345")
            self.assertEqual(res["title"], "PAC3")
            mock_post.assert_called_once()
            mock_gen.assert_called_once()
            self.assertEqual(mock_gen.call_args.args, ("4000", "12345"))

    def test_require_proxy_without_proxy_never_reaches_omega(self):
        # _normalize_route runs first in this facade entry point and raises
        # under require_proxy-without-proxy, before known_keys/Rust — so the
        # helper is never invoked and no request is attempted.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            keys = self._setup_keys(base, "")
            p_offline, p_keys, _p_save, p_prov = self._patches(
                base, keys, base / "unused.manifest"
            )
            with p_offline, p_keys, p_prov, patch.object(
                mp, "omega_workshop_info"
            ) as mock_omega, patch("requests.post") as mock_post:
                res, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=base / "out", require_proxy=True
                )
            self.assertIsNone(res)
            self.assertIsInstance(err, str)
            self.assertIn("require_proxy", err)
            mock_omega.assert_not_called()
            mock_post.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
