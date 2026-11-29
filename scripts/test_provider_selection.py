#!/usr/bin/env python3
"""Provider selection, credential eligibility and the one health TTL.

No network, no Qt and no real QSettings: fake settings, fake clock and fake
provider probes drive the facade through its public interface.

    python3 scripts/test_provider_selection.py
"""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


class FakeSettings:
    def __init__(self, **values):
        self.values = dict(values)
        self.writes = []

    def value(self, key, default=None, type=None):  # noqa: A002 - QSettings shape
        value = self.values.get(key, default)
        if value is None:
            return default
        if type is str:
            return str(value)
        if type is bool:
            return bool(value)
        if type is int:
            return int(value)
        return value

    def setValue(self, key, value):
        self.values[key] = value
        self.writes.append((key, value))


class FakeProbe:
    def __init__(self, provider_id="fake", payload=None):
        from core.providers import Capability, ProviderMeta

        self.capabilities = frozenset({Capability.HEALTH, Capability.BUNDLE_DOWNLOAD})
        self.meta = ProviderMeta(provider_id, provider_id.title(), self.capabilities)
        self.payload = payload or {"status": "healthy"}
        self.probes = 0
        self.downloads = []

    def supports(self, capability):
        return capability in self.capabilities

    def check_health(self, force=False):
        self.probes += 1
        return dict(self.payload)

    def download_bundle(self, app_id, branch="public", dest_path=None, force_update=True):
        self.downloads.append((app_id, branch, dest_path, force_update))
        with zipfile.ZipFile(dest_path, "w") as zf:
            zf.writestr("1_2.manifest", b"manifest")
        return str(dest_path), None


class SelectionTests(unittest.TestCase):
    def setUp(self):
        from core import manifest_provider

        self.mp = manifest_provider
        self.mp._HEALTH_CACHE.clear()

    def test_normalizes_saved_choice(self):
        self.assertEqual(self.mp.normalize_provider_id("  RYUU  "), "ryuu")
        self.assertEqual(self.mp.normalize_provider_id(""), "hubcap")
        self.assertEqual(self.mp.normalize_provider_id(None), "hubcap")
        settings = FakeSettings(manifest_bundle_provider="  LuATools ")
        self.assertEqual(self.mp.active_provider_id(settings), "luatools")
        self.assertEqual(self.mp.active_provider_id(FakeSettings()), "hubcap")

    def test_selection_reports_ryuu_without_key(self):
        selection = self.mp.get_provider_selection(FakeSettings())
        self.assertEqual(selection.provider_id, "hubcap")
        self.assertTrue(selection.eligible)

        ineligible_settings = FakeSettings(manifest_bundle_provider="ryuu", ryuu_auth_key="")
        no_key = self.mp.get_provider_selection(ineligible_settings)
        self.assertFalse(no_key.eligible)
        self.assertIn("Ryu auth key", no_key.reason)
        self.assertEqual(ineligible_settings.writes, [], "rendering a selection must not rewrite it")

        with_key = self.mp.get_provider_selection(
            FakeSettings(manifest_bundle_provider="ryuu", ryuu_auth_key="abc")
        )
        self.assertTrue(with_key.eligible)
        self.assertEqual(with_key.reason, "")

    def test_selection_reports_luatools_login(self):
        with patch.object(self.mp, "_luatools_authenticated", return_value=False):
            selection = self.mp.get_provider_selection(
                FakeSettings(manifest_bundle_provider="luatools")
            )
        self.assertFalse(selection.eligible)
        self.assertIn("LuaTools", selection.reason)

        with patch.object(self.mp, "_luatools_authenticated", return_value=True):
            selection = self.mp.get_provider_selection(
                FakeSettings(manifest_bundle_provider="luatools")
            )
        self.assertTrue(selection.eligible)

    def test_registered_provider_must_support_bundles(self):
        vapor = self.mp.get_provider_selection(
            FakeSettings(manifest_bundle_provider="vapor")
        )
        self.assertFalse(vapor.eligible)
        self.assertIn("cannot download bundles", vapor.reason)

        unknown = self.mp.get_provider_selection(
            FakeSettings(manifest_bundle_provider="nope")
        )
        self.assertFalse(unknown.eligible)
        self.assertIn("not registered", unknown.reason)

    def test_set_active_provider_persists_once(self):
        settings = FakeSettings(manifest_bundle_provider="hubcap")
        self.assertEqual(self.mp.set_active_provider(" RYUU ", settings), "ryuu")
        self.assertEqual(settings.values["manifest_bundle_provider"], "ryuu")
        self.assertEqual(settings.writes, [("manifest_bundle_provider", "ryuu")])

        with self.assertRaises(ValueError):
            self.mp.set_active_provider("nope", settings)
        with self.assertRaises(ValueError):
            self.mp.set_active_provider("vapor", settings)

    def test_health_has_one_ttl_and_fake_clock(self):
        probe = FakeProbe()
        clock = {"now": 1000.0}
        with patch.object(self.mp, "_now", side_effect=lambda: clock["now"]), patch.object(
            self.mp.registry, "get", return_value=probe
        ):
            first = self.mp.check_health(provider_id="fake")
            clock["now"] = 1299.0
            cached = self.mp.check_health(provider_id="fake")
            clock["now"] = 1301.0
            refreshed = self.mp.check_health(provider_id="fake")
            self.assertEqual(probe.probes, 2)

            probe.payload = {"status": "unhealthy", "error": "down"}
            clock["now"] = 2000.0
            self.mp.check_health(provider_id="fake", force=True)
            clock["now"] = 2059.0
            self.mp.check_health(provider_id="fake")
            clock["now"] = 2061.0
            self.mp.check_health(provider_id="fake")
            self.assertEqual(probe.probes, 4)

            clock["now"] = 2122.0
            self.assertIsNone(self.mp.get_cached_health("fake"))
            self.mp.check_health(provider_id="fake", force=True)
            self.assertEqual(probe.probes, 5)

        self.assertEqual(first["status"], "healthy")
        self.assertEqual(cached, first)
        self.assertEqual(refreshed["status"], "healthy")

    def test_forced_provider_acquisition_writes_provenance(self):
        probe = FakeProbe("forced")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bundle.zip"
            with patch.object(self.mp.registry, "get", return_value=probe), patch.object(
                self.mp, "get_manifest_zip_path", return_value=target
            ):
                path, error = self.mp.download_manifest(
                    123, branch="public", force_update=True, provider_id="forced"
                )

            self.assertIsNone(error)
            self.assertEqual(path, str(target))
            self.assertEqual(len(probe.downloads), 1)
            self.assertEqual(self.mp.read_bundle_provenance(target)["provider"], "forced")

    def test_acquisition_refuses_ineligible_explicit_provider(self):
        probe = FakeProbe("ryuu")
        with patch.object(self.mp.registry, "get", return_value=probe), patch.object(
            self.mp, "provider_credential_reason", return_value="Ryu auth key is not configured."
        ):
            path, error = self.mp.download_manifest(123, provider_id="ryuu")

        self.assertIsNone(path)
        self.assertIn("Ryu auth key", error)
        self.assertEqual(probe.downloads, [])

    def test_network_status_does_not_keep_its_own_health_cache(self):
        from utils import network_status

        with patch("utils.network_status.urllib.request.urlopen", side_effect=OSError("offline")), patch(
            "core.manifest_provider.check_health", return_value={"status": "healthy"}
        ) as facade_health:
            network_status.run_connection_check(provider_id="hubcap")
            network_status.run_connection_check(provider_id="hubcap")

        self.assertEqual(facade_health.call_count, 2)
        self.assertEqual(facade_health.call_args.kwargs["provider_id"], "hubcap")


if __name__ == "__main__":
    unittest.main(verbosity=2)
