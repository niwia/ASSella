#!/usr/bin/env python3
"""Wiring tests for the Rust-first manifest fetch in refresh_via_provider.

The batched omega_factor `manifest` fetch runs before the provider batch;
Rust hits are filename-decrypted locally, misses fall back per-depot to
manifest_provider.generate_manifests_batch. All transports mocked.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_verify_refresh_wiring.py
"""

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import OmegaQueryResult  # noqa: E402
from core.verify_flow import refresh_via_provider  # noqa: E402


def make_bundle(root: Path, members):
    bundle = root / "accela_fetch_480.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return bundle


def read_zip(bundle):
    with zipfile.ZipFile(bundle, "r") as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def make_fake_omega(present):
    """Fake omega_manifest writing files for {(depot,gid)} in `present`."""

    def fake(appid, targets, out_dir=None, **_kw):
        entries = []
        for depot_id, gid in targets:
            if (depot_id, gid) not in present:
                continue
            path = Path(out_dir) / f"{depot_id}_{gid}.manifest"
            path.write_bytes(f"rust-{depot_id}".encode())
            entries.append(
                {"depot_id": depot_id, "manifest_id": gid, "path": str(path)}
            )
        return OmegaQueryResult(
            ok=True, data={"manifests": entries}, returncode=0
        )

    return fake


REFRESH_481 = [
    {"depot_id": "481", "current_manifest_id": "222", "cached_manifest_id": "111"}
]


class VerifyRefreshWiringTests(unittest.TestCase):
    def test_smart_repair_does_not_retry_identical_or_unrelated_key(self):
        from unittest.mock import MagicMock
        from ui.dialogs.library.actions import LibraryActionsMixin

        for replacement, retry in (("AB" * 32, False), ("bad", False), ("cd" * 32, True)):
            host = MagicMock()
            host._smart_key_retry_apps = {"480"}
            host.executor.submit.side_effect = lambda fn: fn()
            with (patch("utils.main_thread.post_to_main_thread", side_effect=lambda fn, *args: fn(*args)),
                  patch("core.manifest_provider.get_active_provider_label", return_value="Fixture"),
                  patch("core.morrenus_api.download_manifest", return_value=("bundle.zip", None)),
                  patch("core.tasks.process_zip_task.ProcessZipTask"),
                  patch("managers.depot_key_manager.DepotKeyManager") as manager):
                manager.return_value.get_depot_keys.side_effect = [
                    {"481": "ab" * 32}, {"481": replacement, "482": "ef" * 32},
                ]
                LibraryActionsMixin._repair_smart_keys(
                    host, "480", "Game", {}, None, "public", ["481"], require_proxy=False,
                )
            self.assertEqual(host._handle_smart_update.call_count, int(retry))
            self.assertEqual(host._smart_update_failed.call_count, int(not retry))

    def test_selector_lua_lookup_imports_only_requested_missing_keys(self):
        from ui.dialogs.depot_selection._mixins.metadata import _refresh_missing_keys

        old = "ab" * 32
        new = "cd" * 32
        lua = f'addappid(480)\naddappid(481,1,"{new}")\naddappid(482,1,"{new}")\naddappid(483,1,"{new}")'
        with (patch("managers.depot_key_manager.DepotKeyManager") as manager,
              patch("core.manifest_provider.download_lua", return_value=(lua, None)) as fetch):
            db = manager.return_value
            db.get_depot_keys.side_effect = [{"481": old}, {"481": old, "482": new}]
            self.assertEqual(_refresh_missing_keys("480", "beta", {"481": "1", "482": "2"}),
                             {"481": "1", "482": "2"})
            fetch.assert_called_once_with("480", branch="beta", use_cache=False)
            db.save_depot_keys.assert_called_once_with("480", {"482": new})

    def test_required_session_routes_metadata_and_releases_even_on_failure(self):
        from core.verify_flow import VerifySession, OFFLINE, ERROR

        proxy = "http://127.0.0.1:9999"
        session = VerifySession("480", "public", "test", {"_require_proxy": True}, "missing.zip", host=None)
        with (
            patch("core.tasks.smart_update_task.acquire_preparation_proxy", return_value=(proxy, "lease", True)) as acquire,
            patch("core.tasks.smart_update_task.release_preparation_proxy") as release,
            patch("core.verify_flow.read_installed_gids", return_value={"481": "222"}),
            patch("managers.depot_key_manager.DepotKeyManager.get_app_token", return_value=None),
            patch("core.steam_api.get_depot_info_from_api", side_effect=RuntimeError("offline")) as lookup,
        ):
            self.assertEqual(session._resolve_once().kind, OFFLINE)
            acquire.assert_called_once_with(True)
            lookup.assert_called_once_with("480", None, force_refresh=True, proxy_url=proxy, require_proxy=True)
            release.assert_called_once_with("lease")
            acquire.side_effect = RuntimeError("no route")
            self.assertEqual(session._resolve_once().kind, ERROR)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(release.call_count, 1)

    def test_full_rust_refresh_splices_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(
                root, {"481_111.manifest": b"OLD", "480.lua": b"LUA-MEMBER"}
            )
            standalone = root / "standalone"
            with patch(
                "core.omega_query.omega_manifest",
                make_fake_omega({(481, 222)}),
            ), patch(
                "core.at0m.unpack_and_process_manifest",
                return_value=b"DECRYPTED481",
            ), patch(
                "core.manifest_provider.generate_manifests_batch"
            ) as mock_batch:
                updated, failed = refresh_via_provider(
                    "480",
                    "public",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[standalone],
                )
            self.assertEqual(updated, ["481"])
            self.assertEqual(failed, [])
            self.assertEqual(
                (standalone / "481_222.manifest").read_bytes(), b"DECRYPTED481"
            )
            members = read_zip(bundle)
            self.assertEqual(members["481_222.manifest"], b"DECRYPTED481")
            self.assertEqual(members["480.lua"], b"LUA-MEMBER")
            self.assertNotIn("481_111.manifest", members)
            mock_batch.assert_not_called()

    def test_batch_fallback_forwards_proxy_kwargs(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="nonzero_exit", detail="boom"
        )
        captured = {}

        def fake_batch(items, proxy_url=None, require_proxy=False):
            captured["items"] = items
            captured["proxy_url"] = proxy_url
            captured["require_proxy"] = require_proxy
            return {"481": b"GEN481"}, []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(root, {"481_111.manifest": b"OLD"})
            with patch(
                "core.omega_query.omega_manifest", return_value=miss
            ), patch(
                "core.manifest_provider.generate_manifests_batch", fake_batch
            ):
                updated, failed = refresh_via_provider(
                    "480",
                    "public",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[root / "standalone"],
                    proxy_url="socks5://127.0.0.1:1080",
                    require_proxy=True,
                )
            self.assertEqual(updated, ["481"])
            self.assertEqual(failed, [])
            self.assertEqual(read_zip(bundle)["481_222.manifest"], b"GEN481")
            self.assertEqual(captured["items"], [("481", "222", "ab" * 32)])
            self.assertEqual(captured["proxy_url"], "socks5://127.0.0.1:1080")
            self.assertTrue(captured["require_proxy"])

    def test_proxy_rejected_short_circuits(self):
        rejected = OmegaQueryResult(
            ok=False, error_kind="proxy_rejected", detail="proxy required"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(
                root, {"481_111.manifest": b"OLD", "480.lua": b"LUA-MEMBER"}
            )
            with patch(
                "core.omega_query.omega_manifest", return_value=rejected
            ), patch(
                "core.manifest_provider.generate_manifests_batch"
            ) as mock_batch:
                updated, failed = refresh_via_provider(
                    "480",
                    "public",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[root / "standalone"],
                    require_proxy=True,
                )
            self.assertEqual(updated, [])
            self.assertEqual(
                failed, [("481", "omega manifest proxy route rejected")]
            )
            mock_batch.assert_not_called()
            members = read_zip(bundle)
            self.assertEqual(members["481_111.manifest"], b"OLD")
            self.assertEqual(members["480.lua"], b"LUA-MEMBER")

    def test_branch_forwarding(self):
        seen = {}

        def fake_omega(appid, targets, out_dir=None, branch=None, **_kw):
            seen["branch"] = branch
            return OmegaQueryResult(
                ok=False, error_kind="binary_missing", detail="no binary"
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(root, {"481_111.manifest": b"OLD"})
            with patch("core.omega_query.omega_manifest", fake_omega), patch(
                "core.manifest_provider.generate_manifests_batch",
                return_value=({"481": b"GEN481"}, []),
            ):
                refresh_via_provider(
                    "480",
                    "beta-test",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[root / "standalone"],
                )
            self.assertEqual(seen["branch"], "beta-test")

            with patch("core.omega_query.omega_manifest", fake_omega), patch(
                "core.manifest_provider.generate_manifests_batch",
                return_value=({"481": b"GEN481"}, []),
            ):
                refresh_via_provider(
                    "480",
                    "",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[root / "standalone"],
                )
            self.assertEqual(seen["branch"], "public")

    def test_generate_fn_override_skips_rust_and_batch(self):
        def fake_gen(did, mid, depot_key=None):
            return b"GF481", None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(root, {"481_111.manifest": b"OLD"})
            with patch("core.omega_query.omega_manifest") as mock_omega, patch(
                "core.manifest_provider.generate_manifests_batch"
            ) as mock_batch:
                updated, failed = refresh_via_provider(
                    "480",
                    "public",
                    bundle,
                    REFRESH_481,
                    key_lookup=lambda did: "ab" * 32,
                    generate_fn=fake_gen,
                    manifest_dirs=[root / "standalone"],
                )
            mock_omega.assert_not_called()
            mock_batch.assert_not_called()
            self.assertEqual(updated, ["481"])
            self.assertEqual(failed, [])
            self.assertEqual(read_zip(bundle)["481_222.manifest"], b"GF481")

    def test_partial_rust_hit_falls_back_per_depot(self):
        refresh_list = REFRESH_481 + [
            {
                "depot_id": "229006",
                "current_manifest_id": "555",
                "cached_manifest_id": "444",
            }
        ]
        batch_items = []

        def fake_batch(items, proxy_url=None, require_proxy=False):
            batch_items.extend(items)
            return {"229006": b"GEN229006"}, []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = make_bundle(
                root,
                {"481_111.manifest": b"OLD481", "229006_444.manifest": b"OLD229"},
            )
            with patch(
                "core.omega_query.omega_manifest",
                make_fake_omega({(481, 222)}),
            ), patch(
                "core.at0m.unpack_and_process_manifest",
                return_value=b"DECRYPTED481",
            ), patch(
                "core.manifest_provider.generate_manifests_batch", fake_batch
            ):
                updated, failed = refresh_via_provider(
                    "480",
                    "public",
                    bundle,
                    refresh_list,
                    key_lookup=lambda did: "ab" * 32,
                    manifest_dirs=[root / "standalone"],
                )
            self.assertEqual(sorted(updated), ["229006", "481"])
            self.assertEqual(failed, [])
            self.assertEqual(batch_items, [("229006", "555", "ab" * 32)])
            members = read_zip(bundle)
            self.assertEqual(members["481_222.manifest"], b"DECRYPTED481")
            self.assertEqual(members["229006_555.manifest"], b"GEN229006")
            self.assertNotIn("481_111.manifest", members)
            self.assertNotIn("229006_444.manifest", members)


if __name__ == "__main__":
    unittest.main(verbosity=2)
