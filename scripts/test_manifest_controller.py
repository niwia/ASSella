"""Tests for unified manifest_provider controller (Lua, batch MRC, Workshop)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core.omega_query import OmegaQueryResult  # noqa: E402

# fetch_workshop_manifest now tries the Rust workshop-info helper first;
# these tests exercise the WebAPI/provider paths, so stub it to a miss.
_OMEGA_MISS = OmegaQueryResult(
    ok=False, error_kind="binary_missing", detail="omega_factor binary not found (test)"
)


def _make_manifest_bytes(depot_id: int, manifest_id: int, marker: str = "bin/game.exe") -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)
    mapping = _varint((1 << 3) | 2) + _varint(len(marker.encode())) + marker.encode() + _varint((2 << 3) | 0) + b"\x00"
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = _varint((1 << 3) | 0) + _varint(int(depot_id)) + _varint((2 << 3) | 0) + _varint(int(manifest_id))
    return (
        b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload
        + b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class ManifestControllerTests(unittest.TestCase):
    def setUp(self):
        from core import manifest_provider as mp

        self.mp = mp
        mp.set_hubcap_fallback_prompt(None)

    def tearDown(self):
        self.mp.set_hubcap_fallback_prompt(None)

    def test_providers_advertise_lua_script_capability(self):
        from core.providers import Capability, registry

        for pid in ("hubcap", "ryuu", "luatools"):
            prov = registry.get(pid)
            self.assertIsNotNone(prov)
            self.assertTrue(prov.supports(Capability.LUA_SCRIPT), f"{pid} should support LUA_SCRIPT")
        self.assertFalse(registry.get("vapor").supports(Capability.LUA_SCRIPT))

    def test_download_lua_uses_cache_and_strict_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_prov = MagicMock()
            fake_prov.meta.id = "ryuu"
            fake_prov.supports.return_value = True
            fake_prov.download_lua.return_value = ("addappid(440)\n", None)

            with patch("utils.helpers.get_base_path", return_value=base), patch.object(
                self.mp, "active_provider_id", return_value="ryuu"
            ), patch.object(self.mp, "provider_credential_reason", return_value=""), patch.object(
                self.mp.registry, "get", return_value=fake_prov
            ):
                lua_txt, err = self.mp.download_lua("440", branch="public", use_cache=True)
                self.assertIsNone(err)
                self.assertEqual(lua_txt, "addappid(440)\n")
                fake_prov.download_lua.assert_called_once_with("440", branch="public")

                # Cached copy on disk avoids hitting provider a second time
                fake_prov.download_lua.reset_mock()
                lua_txt2, err2 = self.mp.download_lua("440", branch="public", use_cache=True)
                self.assertIsNone(err2)
                self.assertEqual(lua_txt2, "addappid(440)\n")
                fake_prov.download_lua.assert_not_called()

    def test_generate_manifests_batch_collects_success_and_failures(self):
        def _fake_single(did, mid, depot_key=None, force_hubcap=False):
            if str(did) == "20":
                return None, "missing mrc"
            return f"bytes-{did}-{mid}".encode(), None

        with patch.object(self.mp, "generate_single_manifest", side_effect=_fake_single):
            ok, failed = self.mp.generate_manifests_batch(
                [("10", "100", None), ("20", "200", None), ("30", "300", "k30")],
                max_workers=3,
            )

        self.assertEqual(ok, {"10": b"bytes-10-100", "30": b"bytes-30-300"})
        self.assertEqual(failed, [("20", "missing mrc")])

    def test_verify_refresh_uses_batch_when_generate_fn_omitted(self):
        import zipfile
        from core.verify_flow import refresh_via_provider

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "accela_fetch_123.zip"
            with zipfile.ZipFile(bundle, "w") as zf:
                zf.writestr("10_100.manifest", b"old10")
                zf.writestr("20_200.manifest", b"old20")

            with patch(
                "core.omega_query.omega_manifest", return_value=_OMEGA_MISS
            ), patch.object(
                self.mp,
                "generate_manifests_batch",
                return_value=({"10": b"new10", "20": b"new20"}, []),
            ) as mock_batch:
                updated, failed = refresh_via_provider(
                    "123",
                    "public",
                    bundle,
                    [
                        {"depot_id": "10", "cached_manifest_id": "100", "current_manifest_id": "101"},
                        {"depot_id": "20", "cached_manifest_id": "200", "current_manifest_id": "201"},
                    ],
                    key_lookup=lambda did: f"key-{did}",
                    manifest_dirs=[root / "manifests"],
                )

            mock_batch.assert_called_once()
            self.assertEqual(sorted(updated), ["10", "20"])
            self.assertEqual(failed, [])
            with zipfile.ZipFile(bundle, "r") as zf:
                self.assertEqual(sorted(zf.namelist()), ["10_101.manifest", "20_201.manifest"])

    def test_fetch_workshop_manifest_prefers_single_manifest_when_key_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_keys = base / "db" / "workshop_keys.txt"
            ws_keys.parent.mkdir(parents=True, exist_ok=True)
            ws_keys.write_text("4000;" + ("a" * 64) + "\n", encoding="utf-8")

            fake_resp = MagicMock()
            fake_resp.status_code = 200
            fake_resp.json.return_value = {
                "response": {
                    "publishedfiledetails": [
                        {
                            "consumer_app_id": "4000",
                            "hcontent_file": "999888777",
                            "title": "Cool Mod",
                        }
                    ]
                }
            }

            with patch("utils.network_status.is_internet_available", return_value=True), patch(
                "utils.paths.Paths.workshop_keys", return_value=ws_keys
            ), patch("utils.helpers.get_base_path", return_value=base), patch(
                "requests.post", return_value=fake_resp
            ), patch.object(
                self.mp, "omega_workshop_info", return_value=_OMEGA_MISS
            ), patch.object(
                self.mp, "generate_single_manifest", return_value=(_make_manifest_bytes(4000, 999888777), None)
            ) as mock_gen, patch.object(
                self.mp, "providers_with"
            ) as mock_ws_providers:
                res, err = self.mp.fetch_workshop_manifest("12345", dest_dir=base / "out")

            self.assertIsNone(err)
            self.assertEqual(res["appid"], "4000")
            self.assertEqual(res["manifest_id"], "999888777")
            self.assertEqual(res["title"], "Cool Mod")
            self.assertTrue(Path(res["manifest_path"]).is_file())
            self.assertTrue(Path(str(res["manifest_path"]) + ".sha").is_file())
            mock_gen.assert_called_once()
            mock_ws_providers.assert_not_called()

    def test_fetch_workshop_manifest_falls_back_to_workshop_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_keys = base / "db" / "workshop_keys.txt"

            fake_resp = MagicMock()
            fake_resp.status_code = 200
            fake_resp.json.return_value = {
                "response": {
                    "publishedfiledetails": [
                        {"consumer_app_id": "4000", "hcontent_file": "999888777", "title": "Cool Mod"}
                    ]
                }
            }
            fake_hubcap = MagicMock()
            fake_hubcap.meta.id = "hubcap"
            fake_hubcap.fetch_workshop_manifest.return_value = (
                {
                    "appid": "4000",
                    "manifest_id": "999888777",
                    "depot_key": "b" * 64,
                    "manifest_path": str(base / "4000_999888777.manifest"),
                },
                None,
            )

            with patch("utils.network_status.is_internet_available", return_value=True), patch(
                "utils.paths.Paths.workshop_keys", return_value=ws_keys
            ), patch("utils.helpers.get_base_path", return_value=base), patch(
                "requests.post", return_value=fake_resp
            ), patch.object(
                self.mp, "omega_workshop_info", return_value=_OMEGA_MISS
            ), patch.object(
                self.mp, "external_provider_is_primary", return_value=False
            ), patch.object(
                self.mp, "providers_with", return_value=[fake_hubcap]
            ):
                res, err = self.mp.fetch_workshop_manifest("12345", dest_dir=base)

            self.assertIsNone(err)
            self.assertEqual(res["title"], "Cool Mod")
            fake_hubcap.fetch_workshop_manifest.assert_called_once()

    def test_fetch_workshop_manifest_requires_consent_even_with_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_keys = base / "db" / "workshop_keys.txt"

            fake_resp = MagicMock()
            fake_resp.status_code = 200
            fake_resp.json.return_value = {
                "response": {
                    "publishedfiledetails": [
                        {"consumer_app_id": "4000", "hcontent_file": "999888777", "title": "Cool Mod"}
                    ]
                }
            }
            fake_hubcap = MagicMock()
            fake_hubcap.meta.id = "hubcap"
            fake_hubcap.fetch_workshop_manifest.return_value = (
                {
                    "appid": "4000",
                    "manifest_id": "999888777",
                    "depot_key": "b" * 64,
                    "manifest_path": str(base / "4000_999888777.manifest"),
                },
                None,
            )

            # Explicit api_key must NOT bypass consent when external provider is primary.
            with patch("utils.network_status.is_internet_available", return_value=True), patch(
                "utils.paths.Paths.workshop_keys", return_value=ws_keys
            ), patch("utils.helpers.get_base_path", return_value=base), patch(
                "requests.post", return_value=fake_resp
            ), patch.object(
                self.mp, "omega_workshop_info", return_value=_OMEGA_MISS
            ), patch.object(
                self.mp, "external_provider_is_primary", return_value=True
            ), patch.object(
                self.mp, "active_provider_id", return_value="ryuu"
            ), patch.object(
                self.mp, "has_hubcap_api_key", return_value=False
            ), patch.object(
                self.mp, "providers_with", return_value=[fake_hubcap]
            ):
                self.mp._HUBCAP_FALLBACK_DECISIONS.clear()
                self.mp.set_hubcap_fallback_prompt(lambda _reason: False)
                res_denied, err_denied = self.mp.fetch_workshop_manifest(
                    "12345", api_key="k", dest_dir=base
                )
                self.assertIsNone(res_denied)
                self.assertIn("declined", (err_denied or "").lower())
                fake_hubcap.fetch_workshop_manifest.assert_not_called()

                self.mp._HUBCAP_FALLBACK_DECISIONS.clear()
                self.mp.set_hubcap_fallback_prompt(lambda _reason: True)
                res_ok, err_ok = self.mp.fetch_workshop_manifest(
                    "12345", api_key="k", dest_dir=base
                )
                self.assertIsNone(err_ok)
                self.assertEqual(res_ok["title"], "Cool Mod")
                fake_hubcap.fetch_workshop_manifest.assert_called_once()

            # Without any key at all, fail cleanly without prompting.
            fake_hubcap.fetch_workshop_manifest.reset_mock()
            with patch("utils.network_status.is_internet_available", return_value=True), patch(
                "utils.paths.Paths.workshop_keys", return_value=ws_keys
            ), patch("utils.helpers.get_base_path", return_value=base), patch(
                "requests.post", return_value=fake_resp
            ), patch.object(
                self.mp, "omega_workshop_info", return_value=_OMEGA_MISS
            ), patch.object(
                self.mp, "external_provider_is_primary", return_value=True
            ), patch.object(
                self.mp, "active_provider_id", return_value="ryuu"
            ), patch.object(
                self.mp, "has_hubcap_api_key", return_value=False
            ), patch.object(
                self.mp, "providers_with", return_value=[fake_hubcap]
            ):
                self.mp._HUBCAP_FALLBACK_DECISIONS.clear()
                res_nokey, err_nokey = self.mp.fetch_workshop_manifest(
                    "12345", api_key=None, dest_dir=base
                )
                self.assertIsNone(res_nokey)
                self.assertIn("no hubcap api key", (err_nokey or "").lower())
                fake_hubcap.fetch_workshop_manifest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
