#!/usr/bin/env python3
"""
Hermetic tests for request-scoped Stealth proxy routing in content preparation.

Covers the provider transport layer only (manifest_provider facade, at0-m
engine, steam_api metadata, kuroko pool + redactor):

* an auth proxy URL's secret marker never appears in returned errors,
  statuses, exception reprs or argv renderings;
* ``require_proxy=True`` refuses before any network access when no
  ``proxy_url`` is supplied, and providers that cannot honor an explicit
  route (Hubcap ISP-bypass transport) are refused instead of attempted;
* proxy-capable paths (Vapor/at0-m MRC+CDN, SteamCMD HTTP metadata, the
  Workshop WebAPI POST) receive and use the exact per-request proxy;
* defaults (no new kwargs) preserve the legacy routes.

No live Steam/network access: every transport is a stub, and HOME is a
throwaway directory so no real config/cache is touched.
"""

import gc
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP_HOME = tempfile.mkdtemp(prefix="omega-proxy-prep-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["XDG_RUNTIME_DIR"] = _TMP_HOME
os.environ["QT_QPA_PLATFORM"] = "offscreen"

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

SECRET = "SECRET_PROXY_PASS_123"
PROXY_HTTP = f"http://proxyuser:{SECRET}@127.0.0.1:18080"
PROXY_SOCKS = f"socks5h://proxyuser:{SECRET}@127.0.0.1:1080"


class FakeResp:
    def __init__(self, status_code=200, json_data=None, text="", content=b""):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.content = content if content else text.encode("utf-8", "ignore")

    def json(self):
        return self._json

    def raise_for_status(self):
        return None


class FakeSettings:
    def __init__(self, values=None):
        self._values = dict(values or {})

    def value(self, key, default=None, type=None):  # noqa: A002 - Qt-shaped API
        return self._values.get(key, default)


def assert_secret_absent(testcase, *texts):
    for text in texts:
        testcase.assertNotIn(SECRET, str(text))


class TestRedact(unittest.TestCase):
    def test_proxy_url_strips_userinfo_and_sensitive_query(self):
        from utils.kuroko.redact import redact_proxy_url

        out = redact_proxy_url(
            f"socks5h://proxyuser:{SECRET}@proxy.example.com:1080?token={SECRET}&region=eu"
        )
        assert_secret_absent(self, out)
        # ALL query/fragment is stripped from proxy URLs (not just known
        # sensitive keys) — no preserved query parameters survive.
        self.assertEqual(out, "socks5h://proxy.example.com:1080")
        self.assertEqual(redact_proxy_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        self.assertEqual(redact_proxy_url(None), "")
        self.assertEqual(redact_proxy_url(""), "")
        self.assertEqual(
            redact_proxy_url(f"user:{SECRET}@127.0.0.1:1080"), "127.0.0.1:1080"
        )

    def test_text_redacts_embedded_and_exception_reprs(self):
        from utils.kuroko.redact import redact_proxy_text

        err = RuntimeError(
            f"ProxyError('Unable to connect to proxy', OSError({PROXY_SOCKS}))"
        )
        out = redact_proxy_text(err)
        assert_secret_absent(self, out)
        self.assertIn("127.0.0.1:1080", out)

        out2 = redact_proxy_text(
            f"failed: https://hubcapmanifest.com/api?api_key={SECRET}&x=1",
            proxy_url=PROXY_SOCKS,
        )
        assert_secret_absent(self, out2)
        self.assertIn("hubcapmanifest.com/api", out2)
        self.assertNotIn("api_key", out2)

    def test_normalize_proxy_route(self):
        from utils.kuroko.redact import normalize_proxy_route

        self.assertIsNone(normalize_proxy_route(None))
        self.assertIsNone(normalize_proxy_route(""))
        self.assertEqual(
            normalize_proxy_route(" 127.0.0.1:1080 "), "socks5h://127.0.0.1:1080"
        )
        self.assertEqual(
            normalize_proxy_route("socks5://h.example:1080"), "socks5h://h.example:1080"
        )
        with self.assertRaises(RuntimeError):
            normalize_proxy_route(None, require_proxy=True)
        with self.assertRaises(RuntimeError):
            normalize_proxy_route("   ", require_proxy=True)
        with self.assertRaises(ValueError):
            normalize_proxy_route(" ", require_proxy=False)
        with self.assertRaises(ValueError) as ctx:
            normalize_proxy_route(f"ftp://u:{SECRET}@h.example:21")
        assert_secret_absent(self, str(ctx.exception))
        with self.assertRaises(ValueError):
            normalize_proxy_route("http://127.0.0.1:99999")

    def test_malformed_credentialed_values_never_leak(self):
        import subprocess

        from utils.kuroko.redact import (
            normalize_proxy_route,
            redact_proxy_argv,
            redact_proxy_text,
        )

        marker = "SYNTHETIC_SECRET_XYZ"
        bad_values = [
            f"http://user:abc]{marker}@localhost:8123",
            f"user:{marker} word@127.0.0.1:1080",
        ]
        for bad in bad_values:
            with self.assertRaises((RuntimeError, ValueError)) as ctx:
                normalize_proxy_route(bad, require_proxy=False, what="test")
            err_text = str(ctx.exception)
            self.assertNotIn(marker, err_text)
            self.assertNotIn(marker, redact_proxy_text(ctx.exception))
            self.assertNotIn(marker, redact_proxy_text(err_text))
            self.assertNotIn(marker, redact_proxy_text(f"failed via {bad} end"))
            self.assertNotIn(
                marker, redact_proxy_text(f"failed via {bad} end", proxy_url=bad)
            )
            self.assertNotIn(marker, str(redact_proxy_argv(["curl", "-x", bad])))
            self.assertNotIn(marker, redact_proxy_text(f"curl -x {bad} failed"))
        err = subprocess.TimeoutExpired(
            cmd=["curl", "-x", bad_values[0], "https://example.com/"], timeout=3
        )
        self.assertNotIn(marker, redact_proxy_text(err))

    def test_text_and_argv_flag_forms(self):
        import subprocess

        from utils.kuroko.redact import redact_proxy_argv, redact_proxy_text

        err = subprocess.TimeoutExpired(
            cmd=["curl", "-q", "-x", PROXY_SOCKS, "https://example.com/"], timeout=3
        )
        assert_secret_absent(self, redact_proxy_text(err))
        assert_secret_absent(
            self, redact_proxy_text(f"curl -x {PROXY_SOCKS} failed")
        )
        assert_secret_absent(self, redact_proxy_text(f"--proxy={PROXY_SOCKS}"))
        assert_secret_absent(
            self, redact_proxy_text(f"via user:{SECRET}@127.0.0.1:1080 refused")
        )
        out = redact_proxy_argv(
            ["curl", "-q", "-x", PROXY_SOCKS, "--proxy", PROXY_SOCKS, f"--proxy={PROXY_SOCKS}", f"-x{PROXY_SOCKS}"]
        )
        assert_secret_absent(self, out)
        self.assertEqual(out[3], "socks5h://127.0.0.1:1080")

    def test_argv_redacted(self):
        from utils.kuroko.redact import redact_proxy_argv

        out = redact_proxy_argv(["DDM", "-proxy", PROXY_SOCKS, "-dir", "/tmp/x"])
        assert_secret_absent(self, out)
        self.assertEqual(out[3:], ["-dir", "/tmp/x"])
        self.assertNotIn(SECRET, out[2])


class TestPool(unittest.TestCase):
    def test_custom_probe_error_redacts_url(self):
        from utils.kuroko import pool

        class FakeKuroko:
            @staticmethod
            def probe_alive(url, timeout=None):
                return False

        settings = FakeSettings({
            "stealth_rotation_enabled": False,
            "stealth_proxy_mode": "custom",
            "stealth_proxy_custom_url": PROXY_SOCKS,
        })
        with patch.object(pool, "Kuroko", FakeKuroko), \
             patch.object(pool, "_probe_with_retry", return_value=False):
            with self.assertRaises(RuntimeError) as ctx:
                pool.StealthPoolManager.resolve_best_stealth_endpoint(settings=settings)
        assert_secret_absent(self, str(ctx.exception), repr(ctx.exception))
        self.assertIn("127.0.0.1:1080", str(ctx.exception))

    def test_benchmark_candidate_redacts_returned_message(self):
        from utils.kuroko import pool

        def fake_bench(mode, **kwargs):
            return (False, "", 0, 0.0, f"Custom proxy error: {PROXY_SOCKS} refused")

        with patch.object(pool, "test_and_benchmark_endpoint", fake_bench):
            _ok, _ping, _speed, msg = pool.StealthPoolManager.benchmark_candidate(
                {"type": "custom", "url": PROXY_SOCKS}
            )
        assert_secret_absent(self, msg)

    def test_stealth_status_redacts_last_error(self):
        from utils.kuroko import pool

        with patch.object(pool, "_stealth_last_error", f"boom {PROXY_SOCKS}"), \
             patch.object(pool, "get_stealth_warmup_state", return_value="idle"), \
             patch.object(pool, "_get_warm_proxy_url", return_value=None):
            status = pool.get_stealth_status()
        assert_secret_absent(self, status["last_error"])

    def test_require_proxy_without_url_raises_before_network(self):
        from utils.kuroko.pool import stealth_http_request

        with patch("requests.request") as mock_req:
            with self.assertRaises(RuntimeError) as ctx:
                stealth_http_request(
                    "GET", "https://example.com/x", require_proxy=True
                )
        mock_req.assert_not_called()
        self.assertIn("require_proxy", str(ctx.exception))

    def test_explicit_proxy_failure_sanitized_and_never_direct(self):
        from utils.kuroko.pool import stealth_http_request

        with patch(
            "requests.request",
            side_effect=RuntimeError(f"ProxyError Unable to connect to proxy {PROXY_HTTP}"),
        ) as mock_req:
            with self.assertRaises(RuntimeError) as ctx:
                stealth_http_request(
                    "GET", "https://example.com/x",
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
        assert_secret_absent(self, str(ctx.exception), repr(ctx.exception))
        self.assertEqual(mock_req.call_count, 1)
        self.assertEqual(
            mock_req.call_args.kwargs["proxies"],
            {"http": PROXY_HTTP, "https": PROXY_HTTP},
        )

    def test_explicit_proxy_success_uses_proxies(self):
        from utils.kuroko.pool import stealth_http_request

        resp = FakeResp(200, text="ok")
        with patch("requests.request", return_value=resp) as mock_req:
            out = stealth_http_request(
                "GET", "https://example.com/x", proxy_url=PROXY_HTTP
            )
        self.assertIs(out, resp)
        self.assertEqual(mock_req.call_args.kwargs["proxies"]["https"], PROXY_HTTP)

    def test_whitespace_proxy_refused_before_network(self):
        from utils.kuroko.pool import stealth_http_request

        with patch("requests.request") as mock_req:
            with self.assertRaises(RuntimeError):
                stealth_http_request(
                    "GET", "https://example.com/x",
                    proxy_url="   ", require_proxy=True,
                )
            with self.assertRaises(ValueError):
                stealth_http_request(
                    "GET", "https://example.com/x", proxy_url=" "
                )
            with self.assertRaises(ValueError) as ctx:
                stealth_http_request(
                    "GET", "https://example.com/x",
                    proxy_url=f"ftp://u:{SECRET}@127.0.0.1:21",
                )
        assert_secret_absent(self, str(ctx.exception))
        mock_req.assert_not_called()

    def test_explicit_socks_refuses_when_curl_cffi_lacks_noproxy(self):
        import types

        from utils.kuroko import pool

        calls = {"session": 0, "request": 0}

        class FakeSession:
            def __init__(self, *args, **kwargs):
                calls["session"] += 1

            def request(self, *args, **kwargs):
                calls["request"] += 1
                return FakeResp(200)

        fake_mod = types.ModuleType("curl_cffi")  # deliberately no CurlOpt
        fake_mod.requests = types.SimpleNamespace(Session=FakeSession)
        proxy = f"socks5h://proxyuser:{SECRET}@127.0.0.1:19999"
        by_url = getattr(pool._curl_sessions, "by_url", None)
        if by_url is None:
            pool._curl_sessions.by_url = by_url = {}
        try:
            with patch.dict(sys.modules, {"curl_cffi": fake_mod}):
                # Legacy caller first: plain session cached for this URL.
                sess = pool._curl_session_for(proxy)
                self.assertIsNotNone(sess)
                self.assertEqual(calls["session"], 1)
                # Explicit caller for the SAME url must not reuse it.
                with self.assertRaises(RuntimeError) as ctx:
                    pool.stealth_http_request(
                        "GET", "https://example.com/x",
                        proxy_url=proxy, require_proxy=True,
                    )
                with self.assertRaises(RuntimeError):
                    pool._curl_session_for(proxy, explicit=True)
            assert_secret_absent(self, str(ctx.exception), repr(ctx.exception))
            # No plain session constructed/called for the explicit route,
            # and the legacy bucket remains separate from the explicit one.
            self.assertEqual(calls["request"], 0)
            self.assertEqual(calls["session"], 1)
            self.assertIn((proxy, False), by_url)
            self.assertNotIn((proxy, True), by_url)
        finally:
            entry = by_url.pop((proxy, False), None)
            if entry is not None:
                pool._close_curl_session(entry[0] if isinstance(entry, tuple) else entry)

    def test_legacy_default_direct_when_stealth_disabled(self):
        from utils.kuroko.pool import stealth_http_request

        resp = FakeResp(200, text="ok")
        with patch(
            "utils.settings.get_settings", return_value=FakeSettings({})
        ), patch("requests.request", return_value=resp) as mock_req:
            out = stealth_http_request("GET", "https://example.com/x")
        self.assertIs(out, resp)
        self.assertNotIn("proxies", mock_req.call_args.kwargs)


class _FakeMeta:
    def __init__(self, pid):
        self.id = pid
        self.label = pid.title()


class _UnsupportedHubcap:
    """Hubcap-shaped provider: no proxy kwargs on any method."""

    meta = _FakeMeta("hubcap")
    rate_limit = None

    def __init__(self):
        from core.providers.base import Capability

        self._caps = frozenset({
            Capability.SINGLE_MANIFEST,
            Capability.BUNDLE_DOWNLOAD,
            Capability.WORKSHOP,
            Capability.CONTENTS,
            Capability.DEPOT_KEY_INDEX,
        })
        self.calls = []

    def supports(self, capability):
        return capability in self._caps

    def generate_manifest(self, depot_id, manifest_id, depot_key=None):
        self.calls.append(("generate_manifest", depot_id, manifest_id))
        return b"should-not-be-used", None

    def download_bundle(self, app_id, branch="public", dest_path=None, force_update=True):
        self.calls.append(("download_bundle", app_id))
        return str(dest_path), None

    def fetch_workshop_manifest(self, published_file_id, *, api_key=None, dest_dir=None):
        self.calls.append(("fetch_workshop_manifest", published_file_id))
        return {"appid": "1"}, None

    def get_contents(self, app_id, branch="public"):
        self.calls.append(("get_contents", app_id))
        return {"error": "should-not-be-used"}

    def get_depot_key_index(self, etag=None):
        self.calls.append(("get_depot_key_index", etag))
        return {"ok": True}


class _RegistryGuard(unittest.TestCase):
    def setUp(self):
        from core.providers import registry

        self._saved_providers = dict(registry._providers)
        registry._providers.clear()

    def tearDown(self):
        from core.providers import registry

        registry._providers.clear()
        registry._providers.update(self._saved_providers)


class TestManifestProvider(_RegistryGuard):
    def test_generate_force_hubcap_require_proxy_refused_before_network(self):
        from core import manifest_provider as mp
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)
        with patch.object(mp, "active_provider_id", return_value="hubcap"):
            result, err = mp.generate_single_manifest(
                "731", "999", force_hubcap=True,
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertIsNone(result)
        self.assertIn("cannot honor", err)
        assert_secret_absent(self, err)
        self.assertEqual(fake.calls, [])

    def test_generate_vapor_routes_through_at0m_with_proxy(self):
        from core import at0m, manifest_provider as mp
        from core.providers import registry
        from core.providers.base import Capability

        class FakeVapor:
            meta = _FakeMeta("vapor")

            def supports(self, capability):
                return capability is Capability.SINGLE_MANIFEST

            def generate_manifest(self, depot_id, manifest_id, depot_key=None):
                raise AssertionError("facade must route Vapor via at0m under a proxy")

        registry.register(FakeVapor())
        captured = {}

        def fake_at0m_generate(*args, **kwargs):
            captured.update(kwargs)
            captured["args"] = args
            return b"\xd0\x17\xf6\x71ok", None

        with patch.object(mp, "active_provider_id", return_value="auto"), \
             patch.object(at0m, "get_manifest_provider", return_value="auto"), \
             patch.object(at0m, "generate_single_manifest", fake_at0m_generate):
            raw, err = mp.generate_single_manifest(
                "731", "999", depot_key="k" * 64,
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(raw, b"\xd0\x17\xf6\x71ok")
        self.assertIsNone(err)
        self.assertEqual(captured["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["require_proxy"])
        self.assertFalse(captured["allow_hubcap_fallback"])

    def test_generate_provider_accepting_proxy_kwargs_receives_them(self):
        from core import manifest_provider as mp
        from core.providers.base import Capability

        captured = {}

        class FakeProvider:
            meta = _FakeMeta("customprov")

            def supports(self, capability):
                return capability is Capability.SINGLE_MANIFEST

            def generate_manifest(
                self, depot_id, manifest_id, depot_key=None,
                proxy_url=None, require_proxy=False,
            ):
                captured.update(proxy_url=proxy_url, require_proxy=require_proxy)
                return b"ok", None

        fake = FakeProvider()
        with patch.object(mp, "active_provider_id", return_value="auto"), \
             patch(
                 "core.providers.registry.get",
                 side_effect=lambda pid: fake if pid == "vapor" else None,
             ):
            raw, err = mp.generate_single_manifest(
                "731", "999", proxy_url=PROXY_HTTP, require_proxy=True
            )
        self.assertEqual(raw, b"ok")
        self.assertIsNone(err)
        self.assertEqual(captured["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["require_proxy"])

    def test_download_manifest_cached_bundle_served_without_network(self):
        from core import manifest_provider as mp
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "accela_fetch_440.zip"
            target.write_bytes(b"PKcached")
            with patch.object(mp, "active_provider_id", return_value="hubcap"), \
                 patch.object(mp, "get_manifest_zip_path", return_value=target):
                path, err = mp.download_manifest(
                    "440", force_update=False,
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
        self.assertEqual(path, str(target))
        self.assertIsNone(err)
        self.assertEqual(fake.calls, [])

    def test_download_manifest_unsupported_provider_refused(self):
        from core import manifest_provider as mp
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "accela_fetch_440.zip"
            with patch.object(mp, "active_provider_id", return_value="hubcap"), \
                 patch.object(mp, "get_manifest_zip_path", return_value=target):
                path, err = mp.download_manifest(
                    "440", force_update=True,
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
        self.assertIsNone(path)
        self.assertIn("cannot honor", err)
        assert_secret_absent(self, err)
        self.assertEqual(fake.calls, [])

    def test_generate_whitespace_proxy_refused_before_provider(self):
        from core import manifest_provider as mp
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)
        result, err = mp.generate_single_manifest(
            "731", "999", proxy_url=" ", require_proxy=False
        )
        self.assertIsNone(result)
        self.assertIn("Malformed proxy_url", err)
        self.assertEqual(fake.calls, [])

    def test_workshop_require_no_proxy_refuses_no_network(self):
        from core import manifest_provider as mp

        with patch("utils.network_status.is_hard_offline", return_value=False), \
             patch("requests.post") as mock_post:
            result, err = mp.fetch_workshop_manifest("12345", require_proxy=True)
        self.assertIsNone(result)
        self.assertIn("require_proxy", err)
        mock_post.assert_not_called()

    def test_workshop_proxied_webapi_post_and_generate(self):
        from core import manifest_provider as mp
        from core.omega_query import OmegaQueryResult

        captured = {}
        details = {
            "response": {
                "publishedfiledetails": [{
                    "title": "Mod",
                    "consumer_app_id": "480",
                    "hcontent_file": "777",
                }]
            }
        }

        def fake_stealth(method, url, **kwargs):
            captured["method"] = method
            captured["kwargs"] = kwargs
            return FakeResp(200, json_data=details)

        gen_captured = {}

        def fake_generate(*args, **kwargs):
            gen_captured.update(kwargs)
            return b"\xd0\x17\xf6\x71payload", None

        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / "workshop_keys.txt"
            keys.write_text(";".join(["480", "ab" * 32]) + "\n", encoding="utf-8")
            saved = Path(tmp) / "480_777.manifest"
            with patch("utils.network_status.is_hard_offline", return_value=False), \
                 patch("utils.paths.Paths.workshop_keys", return_value=keys), \
                 patch("utils.kuroko.stealth_http_request", fake_stealth), \
                 patch.object(mp, "omega_workshop_info", return_value=OmegaQueryResult(ok=False, error_kind="binary_missing", detail="test")), \
                 patch.object(mp, "generate_single_manifest", fake_generate), \
                 patch(
                     "utils.steam_manifest.save_manifest_with_sidecar",
                     return_value=(saved, saved.with_suffix(".sha")),
                 ):
                result, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=tmp,
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
        self.assertIsNone(err)
        self.assertEqual(result["appid"], "480")
        self.assertEqual(result["manifest_id"], "777")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["kwargs"]["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["kwargs"]["require_proxy"])
        self.assertEqual(
            captured["kwargs"]["data"]["publishedfileids[0]"], "12345"
        )
        self.assertEqual(gen_captured["proxy_url"], PROXY_HTTP)
        self.assertTrue(gen_captured["require_proxy"])
        assert_secret_absent(self, str(result))

    def test_workshop_hubcap_fallback_refused_under_require(self):
        from core import manifest_provider as mp
        from core.omega_query import OmegaQueryResult
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)

        def fake_stealth(method, url, **kwargs):
            return FakeResp(404, json_data={})

        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / "workshop_keys.txt"
            keys.write_text("", encoding="utf-8")
            with patch("utils.network_status.is_hard_offline", return_value=False), \
                 patch("utils.paths.Paths.workshop_keys", return_value=keys), \
                 patch.object(mp, "omega_workshop_info", return_value=OmegaQueryResult(ok=False, error_kind="binary_missing", detail="test")), \
                 patch("utils.kuroko.stealth_http_request", fake_stealth):
                result, err = mp.fetch_workshop_manifest(
                    "12345", dest_dir=tmp,
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
        self.assertIsNone(result)
        self.assertIn("cannot honor", err)
        assert_secret_absent(self, err)
        self.assertEqual(fake.calls, [])

    def test_contents_require_proxy_falls_back_to_local_cache(self):
        from core import manifest_provider as mp
        from core.providers import registry

        fake = _UnsupportedHubcap()
        registry.register(fake)
        with tempfile.TemporaryDirectory() as tmp:
            import zipfile

            target = Path(tmp) / "accela_fetch_440.zip"
            with zipfile.ZipFile(target, "w") as zf:
                zf.writestr("731_111.manifest", b"x")
            with patch.object(mp, "get_manifest_zip_path", return_value=target):
                contents = mp.get_manifest_contents(
                    "440", proxy_url=PROXY_HTTP, require_proxy=True
                )
        self.assertEqual(fake.calls, [])
        self.assertTrue(contents.get("zip_exists"))
        self.assertEqual(contents.get("manifest_map"), {"731": "111"})


class TestAt0m(unittest.TestCase):
    def test_generate_require_no_proxy_refuses_before_network(self):
        from core import at0m

        with patch.object(at0m, "_lookup_cached_depot_key", return_value=None), \
             patch.object(at0m._mrc_fetcher, "fetch_mrc_single") as mock_single, \
             patch.object(at0m._mrc_fetcher, "race_mrc") as mock_race, \
             patch.object(at0m._cdn_downloader, "download_manifest_raw") as mock_cdn:
            raw, err = at0m.generate_single_manifest(
                "731", "987650001", depot_key="k" * 64,
                provider="wudrm", require_proxy=True,
            )
        self.assertIsNone(raw)
        self.assertIn("require_proxy", err)
        mock_single.assert_not_called()
        mock_race.assert_not_called()
        mock_cdn.assert_not_called()

    def test_generate_proxied_mrc_and_cdn_kwargs(self):
        from core import at0m

        captured = {}

        def fake_mrc(*args, **kwargs):
            captured["mrc_kwargs"] = kwargs
            return "12345678901234567890"

        def fake_cdn(*args, **kwargs):
            captured["cdn_kwargs"] = kwargs
            return b"PKzip"

        with patch.object(at0m, "_lookup_cached_depot_key", return_value=None), \
             patch.object(at0m._mrc_fetcher, "fetch_mrc_single", fake_mrc), \
             patch.object(at0m._cdn_downloader, "download_manifest_raw", fake_cdn), \
             patch.object(
                 at0m, "unpack_and_process_manifest",
                 return_value=b"\xd0\x17\xf6\x71ok",
             ):
            raw, err = at0m.generate_single_manifest(
                "731", "987650002", depot_key="k" * 64,
                provider="wudrm", proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(raw, b"\xd0\x17\xf6\x71ok")
        self.assertIsNone(err)
        self.assertEqual(captured["mrc_kwargs"]["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["mrc_kwargs"]["require_proxy"])
        self.assertEqual(captured["cdn_kwargs"]["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["cdn_kwargs"]["require_proxy"])

    def test_generate_whitespace_proxy_refuses_before_network(self):
        from core import at0m

        with patch.object(at0m, "_lookup_cached_depot_key", return_value=None), \
             patch.object(at0m._mrc_fetcher, "fetch_mrc_single") as mock_single, \
             patch.object(at0m._cdn_downloader, "download_manifest_raw") as mock_cdn:
            raw, err = at0m.generate_single_manifest(
                "731", "987650003", depot_key="k" * 64,
                provider="wudrm", proxy_url="  ", require_proxy=True,
            )
            self.assertIsNone(raw)
            self.assertIn("require_proxy", err)
            raw2, err2 = at0m.generate_single_manifest(
                "731", "987650003", depot_key="k" * 64,
                provider="wudrm", proxy_url=" ",
            )
            self.assertIsNone(raw2)
            self.assertIn("Malformed proxy_url", err2)
        mock_single.assert_not_called()
        mock_cdn.assert_not_called()

    def test_race_winner_cancels_loser_before_next_tier(self):
        from core import at0m

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 3
        fetcher.max_tries = 5
        fetcher.base_url = "https://example.com/manifest/"
        calls = {"tier1": 0, "tier2": 0}
        loser_started = threading.Event()
        release = threading.Event()

        def fake_tier1(url, **kwargs):
            calls["tier1"] += 1
            loser_started.set()
            release.wait(timeout=10)
            return None

        def fake_tier2(url, **kwargs):
            calls["tier2"] += 1
            return None

        def fake_dex(mid, **kwargs):
            # Winner only lands once the loser is actually blocked in tier 1.
            loser_started.wait(timeout=5)
            return "12345678901234567890"

        fetcher._fetch_tier1 = fake_tier1
        fetcher._fetch_tier2 = fake_tier2
        fetcher.fetch_manifestdex = fake_dex
        start = time.time()
        winner, mrc = fetcher.race_mrc("987650004", timeout=4.0)
        elapsed = time.time() - start
        self.assertEqual(winner, "manifestdex")
        self.assertEqual(mrc, "12345678901234567890")
        self.assertLess(elapsed, 3.0)
        self.assertTrue(loser_started.wait(timeout=2))
        release.set()
        time.sleep(0.8)
        # Loser was cancelled while blocked in tier 1: no tier 2, no retry.
        self.assertEqual(calls["tier1"], 1)
        self.assertEqual(calls["tier2"], 0)

    def test_race_timeout_cancels_both_before_more_work(self):
        from core import at0m

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 3
        fetcher.max_tries = 5
        fetcher.base_url = "https://example.com/manifest/"
        calls = {"tier1": 0, "tier2": 0, "dex": 0}
        release = threading.Event()

        def fake_tier1(url, **kwargs):
            calls["tier1"] += 1
            release.wait(timeout=10)
            return None

        def fake_tier2(url, **kwargs):
            calls["tier2"] += 1
            return None

        def fake_dex(mid, **kwargs):
            calls["dex"] += 1
            release.wait(timeout=10)
            return None

        fetcher._fetch_tier1 = fake_tier1
        fetcher._fetch_tier2 = fake_tier2
        fetcher.fetch_manifestdex = fake_dex
        winner, mrc = fetcher.race_mrc("987650005", timeout=0.1)
        self.assertEqual((winner, mrc), (None, None))
        release.set()
        time.sleep(0.8)
        self.assertEqual(calls["tier2"], 0)
        self.assertLessEqual(calls["tier1"], 1)
        self.assertEqual(calls["dex"], 1)

    def test_tier2_cffi_disables_noproxy_bypass(self):
        from core import at0m

        captured = {}

        class FakeCffiGet:
            @staticmethod
            def get(url, **kwargs):
                captured.update(kwargs)
                return FakeResp(200, text="12345678901234567890")

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 3
        with patch.object(at0m.WudrmMRCFetcher, "_cffi_available", True), \
             patch.object(at0m, "cffi_requests", FakeCffiGet):
            mrc = fetcher._fetch_tier2(
                "https://example.com/manifest/1",
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(mrc, "12345678901234567890")
        from curl_cffi import CurlOpt

        self.assertEqual(
            captured["curl_options"], {CurlOpt.NOPROXY: ""}
        )

    def test_tier2_unsupported_curl_options_uses_system_curl_never_plain(self):
        import types

        from core import at0m

        calls = {"get": 0}

        class FakeGet:
            @staticmethod
            def get(url, **kwargs):
                calls["get"] += 1
                assert "curl_options" in kwargs
                raise TypeError(
                    "Session.request() got an unexpected keyword argument 'curl_options'"
                )

        completed = types.SimpleNamespace(
            returncode=0, stdout="12345678901234567890"
        )
        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 5
        with patch.object(at0m.WudrmMRCFetcher, "_cffi_available", True), \
             patch.object(at0m, "cffi_requests", FakeGet), \
             patch.object(at0m.subprocess, "run", return_value=completed) as mock_run:
            mrc = fetcher._fetch_tier2(
                "https://example.com/manifest/1",
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(mrc, "12345678901234567890")
        self.assertEqual(calls["get"], 1)  # no plain retry
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[1], "-q")
        self.assertIn("--noproxy", cmd)
        self.assertIn("-x", cmd)

    def test_tier2_missing_curlopt_skips_cffi_to_system_curl(self):
        import types

        from core import at0m

        calls = {"get": 0}

        class FakeGet:
            @staticmethod
            def get(url, **kwargs):
                calls["get"] += 1
                return FakeResp(200, text="12345678901234567890")

        fake_mod = types.ModuleType("curl_cffi")  # no CurlOpt
        completed = types.SimpleNamespace(
            returncode=0, stdout="12345678901234567890"
        )
        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 5
        with patch.dict(sys.modules, {"curl_cffi": fake_mod}), \
             patch.object(at0m.WudrmMRCFetcher, "_cffi_available", True), \
             patch.object(at0m, "cffi_requests", FakeGet), \
             patch.object(at0m.subprocess, "run", return_value=completed) as mock_run:
            mrc = fetcher._fetch_tier2(
                "https://example.com/manifest/1",
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(mrc, "12345678901234567890")
        self.assertEqual(calls["get"], 0)  # cffi tier skipped, never plain
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[1], "-q")

    def test_tier1_passes_proxies(self):
        from core import at0m

        captured = {}

        class FakeSession:
            def get(self, url, **kwargs):
                captured.update(kwargs)
                return FakeResp(200, text="12345678901234567890")

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 3
        fetcher._thread_local = threading.local()
        fetcher._thread_local.session = FakeSession()
        mrc = fetcher._fetch_tier1(
            "https://example.com/manifest/1",
            proxy_url=PROXY_HTTP, require_proxy=True,
        )
        self.assertEqual(mrc, "12345678901234567890")
        self.assertEqual(
            captured["proxies"], {"http": PROXY_HTTP, "https": PROXY_HTTP}
        )

    def test_cdn_download_proxied_and_require_refusal(self):
        from core import at0m

        calls = []

        class FakeSession:
            def get(self, url, **kwargs):
                calls.append(kwargs)
                return FakeResp(200, content=b"zipbytes")

        dl = object.__new__(at0m.SteamCDNDownloader)
        dl._thread_local = threading.local()
        dl._thread_local.session = FakeSession()
        dl._servers = [{
            "host": "cdn.example.com",
            "vhost": "cdn.example.com",
            "https_support": "mandatory",
        }]
        dl._servers_expire = time.time() + 3600
        dl._cache_ttl = 3600

        out = dl.download_manifest_raw(
            "731", "999", "1234", proxy_url=PROXY_HTTP, require_proxy=True
        )
        self.assertEqual(out, b"zipbytes")
        self.assertEqual(
            calls[-1]["proxies"], {"http": PROXY_HTTP, "https": PROXY_HTTP}
        )

        calls.clear()
        out2 = dl.download_manifest_raw("731", "999", "1234", require_proxy=True)
        self.assertIsNone(out2)
        self.assertEqual(calls, [])


class _FakeDB:
    def __init__(self, app_info=None):
        self._app_info = app_info
        self.upserts = []

    def get_app_info(self, app_id, **kwargs):
        return self._app_info

    def upsert_app_info(self, app_id, data):
        self.upserts.append((app_id, data))

    def clear_app_info(self, app_id):
        self._app_info = None


class TestSteamApi(unittest.TestCase):
    def setUp(self):
        from core import steam_api as sa

        sa._STEAMCMD_DOWN_UNTIL = 0.0
        sa._STEAMCMD_FAILURE_STREAK = 0

    def test_fetch_steamcmd_require_no_proxy_no_network(self):
        from core import steam_api as sa

        with patch("requests.get") as mock_get:
            out = sa.fetch_steamcmd_info(
                "730", include_header=False, require_proxy=True
            )
        self.assertEqual(out, {})
        mock_get.assert_not_called()

    def test_fetch_steamcmd_with_proxy_passes_proxies(self):
        from core import steam_api as sa

        payload = {
            "status": "success",
            "data": {
                "730": {
                    "common": {"name": "Game"},
                    "config": {},
                    "extended": {},
                    "depots": {
                        "731": {
                            "config": {},
                            "manifests": {"public": {"gid": "111", "size": "100"}},
                        },
                        "branches": {"public": {"buildid": "42"}},
                    },
                }
            },
        }
        with patch("requests.get", return_value=FakeResp(200, json_data=payload)) as mock_get:
            out = sa.fetch_steamcmd_info(
                "730", include_header=False,
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
        self.assertEqual(out["depots"]["731"]["manifest_id"], "111")
        self.assertEqual(
            mock_get.call_args.kwargs["proxies"],
            {"http": PROXY_HTTP, "https": PROXY_HTTP},
        )

    def _steamcmd_payload(self):
        return {
            "status": "success",
            "data": {
                "730": {
                    "common": {"name": "Game"},
                    "config": {},
                    "extended": {},
                    "depots": {
                        "731": {
                            "config": {},
                            "manifests": {"public": {"gid": "111", "size": "100"}},
                        },
                        "branches": {"public": {"buildid": "42"}},
                    },
                }
            },
        }

    def test_fetch_steamcmd_routed_header_skips_image_fetcher(self):
        # Routed leg: no ImageFetcher call at all (patched to raise), the
        # generic CDN header URL is returned directly, and a raw socks5
        # route reaches requests canonicalized to socks5h (remote DNS).
        from core import steam_api as sa

        raw_socks = f"socks5://user:{SECRET}@127.0.0.1:1080"
        canonical = f"socks5h://user:{SECRET}@127.0.0.1:1080"
        with patch(
            "requests.get",
            return_value=FakeResp(200, json_data=self._steamcmd_payload()),
        ) as mock_get, patch.object(
            sa.ImageFetcher,
            "get_header_image_url",
            side_effect=AssertionError("routed leg must not call ImageFetcher"),
        ) as mock_header:
            out = sa.fetch_steamcmd_info(
                "730", proxy_url=raw_socks, require_proxy=True
            )
        mock_header.assert_not_called()
        self.assertEqual(
            out["header_url"],
            "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/730/header.jpg",
        )
        self.assertEqual(
            mock_get.call_args.kwargs["proxies"],
            {"http": canonical, "https": canonical},
        )
        self.assertNotIn(SECRET, str(out))

    def test_fetch_steamcmd_direct_header_uses_image_fetcher_legacy(self):
        from core import steam_api as sa

        sentinel = "https://sentinel.example/header.jpg"
        with patch(
            "requests.get",
            return_value=FakeResp(200, json_data=self._steamcmd_payload()),
        ) as mock_get, patch.object(
            sa.ImageFetcher, "get_header_image_url", return_value=sentinel
        ) as mock_header:
            out = sa.fetch_steamcmd_info("730")
        mock_header.assert_called_once_with(730)
        self.assertEqual(out["header_url"], sentinel)
        self.assertIsNone(mock_get.call_args.kwargs["proxies"])

    def test_fetch_steamcmd_malformed_required_no_request_no_secret(self):
        from core import steam_api as sa

        bad = f"socks5://user:{SECRET}@bad host:1080"
        with patch("requests.get") as mock_get, \
             self.assertLogs(sa.logger, level="WARNING") as cm:
            out = sa.fetch_steamcmd_info(
                "730", proxy_url=bad, require_proxy=True
            )
        self.assertEqual(out, {})
        mock_get.assert_not_called()
        self.assertNotIn(SECRET, "\n".join(cm.output))

    def test_proxies_for_normalizes_canonical_and_rejects_malformed(self):
        from core import steam_api as sa

        self.assertIsNone(sa._proxies_for(None))
        self.assertIsNone(sa._proxies_for(""))
        self.assertEqual(
            sa._proxies_for(PROXY_HTTP),
            {"http": PROXY_HTTP, "https": PROXY_HTTP},
        )
        raw_socks = f"socks5://user:{SECRET}@127.0.0.1:1080"
        canonical = f"socks5h://user:{SECRET}@127.0.0.1:1080"
        expected = {"http": canonical, "https": canonical}
        self.assertEqual(sa._proxies_for(raw_socks), expected)
        # Idempotent on an already-canonical route (what every current
        # steam_api call site passes after its own entry normalization).
        self.assertEqual(sa._proxies_for(canonical), expected)
        with self.assertRaises(ValueError) as ctx:
            sa._proxies_for(f"socks5://user:{SECRET}@bad host:1080")
        self.assertNotIn(SECRET, str(ctx.exception))
        # Whitespace-only is a malformed intended route, never a silent
        # direct fallback.
        with self.assertRaises(ValueError):
            sa._proxies_for("   ")

    def test_get_depot_info_require_no_proxy_raises_no_network(self):
        from core import steam_api as sa

        fake_db = _FakeDB(None)
        with patch.object(sa, "DatabaseManager", lambda: fake_db), \
             patch("requests.get") as mock_get, \
             patch.object(sa, "_fetch_with_steam_client") as mock_cm, \
             patch.object(sa, "fetch_steamcmd_info") as mock_cmd:
            with self.assertRaises(RuntimeError) as ctx:
                sa.get_depot_info_from_api("730", require_proxy=True)
        self.assertIn("require_proxy", str(ctx.exception))
        mock_get.assert_not_called()
        mock_cm.assert_not_called()
        mock_cmd.assert_not_called()

    def test_get_depot_info_db_cache_under_require_no_network(self):
        from core import steam_api as sa

        cached = {
            "name": "Real Game",
            "depots": {"731": {"manifest_id": "111"}},
            "branches": {},
        }
        fake_db = _FakeDB(cached)
        with patch.object(sa, "DatabaseManager", lambda: fake_db), \
             patch("requests.get") as mock_get:
            out = sa.get_depot_info_from_api(
                "730", proxy_url=PROXY_HTTP, require_proxy=True
            )
        self.assertEqual(out["name"], "Real Game")
        mock_get.assert_not_called()

    def test_get_depot_info_blank_route_refuses_before_db(self):
        from core import steam_api as sa

        cached = {
            "name": "Real Game",
            "depots": {"731": {"manifest_id": "111"}},
            "branches": {},
        }
        fake_db = _FakeDB(cached)
        with patch.object(sa, "DatabaseManager", lambda: fake_db), \
             patch("requests.get") as mock_get:
            with self.assertRaises(RuntimeError):
                sa.get_depot_info_from_api("730", proxy_url="  ", require_proxy=True)
            with self.assertRaises(ValueError):
                sa.get_depot_info_from_api(
                    "730", proxy_url=f"ftp://u:{SECRET}@127.0.0.1:21"
                )
        mock_get.assert_not_called()

    def test_steamcmd_breaker_isolated_from_explicit_routes(self):
        import requests as _requests

        from core import steam_api as sa

        payload = {
            "status": "success",
            "data": {"730": {"common": {"name": "Game"}, "config": {}, "extended": {},
                             "depots": {"branches": {"public": {"buildid": "1"}}}}},
        }
        side_effects = (
            [_requests.exceptions.ConnectionError(f"boom {PROXY_HTTP}")] * 4
            + [FakeResp(200, json_data=payload)]
            + [FakeResp(200, json_data=payload)]
        )
        with patch("requests.get", side_effect=side_effects) as mock_get:
            # Two explicit-route calls x 2 retries = 4 transport failures:
            # legacy breaker threshold (3) would trip if these wrote to it.
            for _ in range(2):
                out = sa.fetch_steamcmd_info(
                    "730", include_header=False,
                    proxy_url=PROXY_HTTP, require_proxy=True,
                )
                self.assertEqual(out, {})
            self.assertEqual(sa._STEAMCMD_DOWN_UNTIL, 0.0)
            self.assertEqual(sa._STEAMCMD_FAILURE_STREAK, 0)
            # Direct legacy path still calls through (breaker never tripped).
            out_direct = sa.fetch_steamcmd_info("730", include_header=False)
            self.assertEqual(out_direct.get("name"), "Game")
            # And a healthy explicit route still works afterwards.
            out_proxy = sa.fetch_steamcmd_info(
                "730", include_header=False,
                proxy_url=PROXY_HTTP, require_proxy=True,
            )
            self.assertEqual(out_proxy.get("name"), "Game")
        self.assertEqual(mock_get.call_count, 6)

    def test_fetch_steamcmd_whitespace_proxy_no_network(self):
        from core import steam_api as sa

        with patch("requests.get") as mock_get:
            out = sa.fetch_steamcmd_info(
                "730", include_header=False, proxy_url="  ", require_proxy=True
            )
            out2 = sa.fetch_steamcmd_info(
                "730", include_header=False, proxy_url=" "
            )
        self.assertEqual(out, {})
        self.assertEqual(out2, {})
        mock_get.assert_not_called()

    def test_get_depot_info_proxy_uses_steamcmd_not_cm(self):
        from core import steam_api as sa

        fake_db = _FakeDB(None)
        captured = {}

        def fake_cmd(app_id, **kwargs):
            captured.update(kwargs)
            return {
                "appid": "730",
                "depots": {"731": {"manifest_id": "111"}},
                "name": "Game",
                "header_url": None,
                "branches": {},
                "listofdlc": None,
            }

        fake_db2 = _FakeDB(None)
        with patch.object(sa, "DatabaseManager", lambda: fake_db), \
             patch("managers.db_manager.DatabaseManager", lambda: fake_db2), \
             patch.object(sa, "fetch_steamcmd_info", fake_cmd), \
             patch.object(sa, "_fetch_with_web_api", return_value={}), \
             patch.object(sa, "_fetch_with_steam_client") as mock_cm:
            out = sa.get_depot_info_from_api(
                "730", proxy_url=PROXY_HTTP, require_proxy=True
            )
        self.assertEqual(out["name"], "Game")
        self.assertEqual(captured["proxy_url"], PROXY_HTTP)
        self.assertTrue(captured["require_proxy"])
        mock_cm.assert_not_called()

    def test_batched_product_info_refuses_under_require(self):
        from core import steam_api as sa

        with patch.object(sa, "get_steam_worker") as mock_worker:
            out = sa.batched_get_product_info(
                ["730"], proxy_url=PROXY_HTTP, require_proxy=True
            )
        self.assertEqual(out, {})
        mock_worker.assert_not_called()


class TestProbeRedaction(unittest.TestCase):
    def test_system_curl_cmd_shape(self):
        from utils.kuroko.probe import _system_curl_cmd

        cmd = _system_curl_cmd("/usr/bin/curl", PROXY_SOCKS, ["-sS"], "https://x/")
        self.assertEqual(cmd[1], "-q")
        self.assertIn("--noproxy", cmd)
        self.assertEqual(cmd[cmd.index("-x") + 1], PROXY_SOCKS)

    def test_probe_alive_subprocess_timeout_logs_redacted(self):
        import subprocess
        import types

        from utils.kuroko import probe

        fake_mod = types.ModuleType("curl_cffi")  # no .requests -> ImportError path
        timeout_err = subprocess.TimeoutExpired(
            cmd=["curl", "-q", "--noproxy", "", "-x", PROXY_SOCKS,
                 "https://cp.cloudflare.com/generate_204"],
            timeout=9,
        )
        with patch.dict(sys.modules, {"curl_cffi": fake_mod}), \
             patch.object(probe.shutil, "which", return_value="/usr/bin/curl"), \
             patch.object(probe.subprocess, "run", side_effect=timeout_err), \
             self.assertLogs("utils.kuroko.probe", level="DEBUG") as logs:
            self.assertFalse(probe.probe_alive(PROXY_SOCKS, timeout=2))
        assert_secret_absent(self, "\n".join(logs.output))

    def test_probe_alive_cffi_error_logs_redacted(self):
        import types

        from utils.kuroko import probe

        def _raise(*args, **kwargs):
            raise RuntimeError(f"timed out via {PROXY_SOCKS}")

        fake_mod = types.ModuleType("curl_cffi")
        fake_mod.CurlOpt = types.SimpleNamespace(NOPROXY=10177)
        fake_mod.requests = types.SimpleNamespace(head=_raise, get=_raise)
        with patch.dict(sys.modules, {"curl_cffi": fake_mod}), \
             self.assertLogs("utils.kuroko.probe", level="DEBUG") as logs:
            self.assertFalse(probe.probe_alive(PROXY_SOCKS, timeout=2))
        assert_secret_absent(self, "\n".join(logs.output))

    def test_probe_alive_missing_curlopt_falls_to_system_curl(self):
        import types

        from utils.kuroko import probe

        calls = {"head": 0}

        def fake_head(*args, **kwargs):
            calls["head"] += 1
            return FakeResp(204)

        fake_mod = types.ModuleType("curl_cffi")  # no CurlOpt at all
        fake_mod.requests = types.SimpleNamespace(head=fake_head, get=fake_head)
        completed = types.SimpleNamespace(returncode=0)
        with patch.dict(sys.modules, {"curl_cffi": fake_mod}), \
             patch.object(probe.shutil, "which", return_value="/usr/bin/curl"), \
             patch.object(probe.subprocess, "run", return_value=completed) as mock_run:
            self.assertTrue(probe.probe_alive(PROXY_SOCKS, timeout=2))
        self.assertEqual(calls["head"], 0)  # never plain-called
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[1], "-q")
        self.assertIn("--noproxy", cmd)

    def test_probe_alive_unsupported_curl_options_falls_to_system_curl(self):
        import types

        from utils.kuroko import probe

        calls = {"head": 0, "saw_options": False}

        def fake_head(*args, **kwargs):
            calls["head"] += 1
            calls["saw_options"] = "curl_options" in kwargs
            raise TypeError(
                "Session.request() got an unexpected keyword argument 'curl_options'"
            )

        fake_mod = types.ModuleType("curl_cffi")
        fake_mod.CurlOpt = types.SimpleNamespace(NOPROXY=10177)
        fake_mod.requests = types.SimpleNamespace(head=fake_head, get=fake_head)
        completed = types.SimpleNamespace(returncode=0)
        with patch.dict(sys.modules, {"curl_cffi": fake_mod}), \
             patch.object(probe.shutil, "which", return_value="/usr/bin/curl"), \
             patch.object(probe.subprocess, "run", return_value=completed) as mock_run:
            self.assertTrue(probe.probe_alive(PROXY_SOCKS, timeout=2))
        # Exactly one attempt (with options), no plain retry, then curl tier.
        self.assertEqual(calls["head"], 1)
        self.assertTrue(calls["saw_options"])
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[1], "-q")

    def test_measure_speed_and_benchmark_reject_bad_routes(self):
        from utils.kuroko import probe

        ok, _ping, _speed, msg = probe.measure_speed(" ", timeout=1)
        self.assertFalse(ok)
        ok2, _label, _p, _s, msg2 = probe.test_and_benchmark_endpoint(
            "custom", custom_url=f"ftp://u:{SECRET}@127.0.0.1:21"
        )
        self.assertFalse(ok2)
        assert_secret_absent(self, msg, msg2)


class TestLoopbackNoProxy(unittest.TestCase):
    """Actual loopback servers: NO_PROXY=127.0.0.1 must not bypass explicit
    proxies in requests, curl_cffi (module + Session) or system curl."""

    @classmethod
    def setUpClass(cls):
        import http.client
        import http.server
        from urllib.parse import urlsplit

        cls._hits = []
        cls._target_hits = []
        cls._server_threads = []

        class Target(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self):
                cls._target_hits.append((self.command, self.path))
                if "/manifest/" in self.path:
                    body = b"12345678901234567890"
                else:
                    body = b"TARGET-BODY"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = _reply
            do_HEAD = _reply
            do_POST = _reply

        class Proxy(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _forward(self):
                cls._hits.append((self.command, self.path))
                u = urlsplit(self.path)
                body = None
                if self.command == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    body = self.rfile.read(n)
                conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
                conn.request(self.command, u.path or "/", body=body)
                resp = conn.getresponse()
                data = resp.read()
                conn.close()
                self.send_response(resp.status)
                self.send_header("X-Via", "proxy")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = _forward
            do_HEAD = _forward
            do_POST = _forward

        cls._target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)
        try:
            cls._proxy_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        except BaseException:
            cls._target_srv.server_close()
            raise
        cls.target_url = f"http://127.0.0.1:{cls._target_srv.server_address[1]}"
        cls.proxy_url = f"http://127.0.0.1:{cls._proxy_srv.server_address[1]}"
        for srv in (cls._target_srv, cls._proxy_srv):
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            cls._server_threads.append(thread)
            thread.start()

    @classmethod
    def tearDownClass(cls):
        # Explicit lifecycle: stop serving, close the listening sockets and
        # join the threads (bounded) even on failure — no leaked ResourceWarnings.
        for srv in (getattr(cls, "_target_srv", None), getattr(cls, "_proxy_srv", None)):
            if srv is None:
                continue
            try:
                srv.shutdown()
            finally:
                srv.server_close()
        for thread in getattr(cls, "_server_threads", []):
            thread.join(timeout=5)
        for thread in getattr(cls, "_server_threads", []):
            assert not thread.is_alive(), "loopback server thread did not stop"
        gc.collect()

    def setUp(self):
        self._hits.clear()
        self._target_hits.clear()
        self._env = patch.dict(
            os.environ,
            {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"},
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_requests_explicit_proxy_not_bypassed(self):
        import requests

        with requests.get(
            f"{self.target_url}/x",
            proxies={"http": self.proxy_url, "https": self.proxy_url},
            timeout=5,
        ) as resp:
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self._hits), 1)

    def test_pool_explicit_post_not_bypassed(self):
        from utils.kuroko.pool import stealth_http_request

        resp = stealth_http_request(
            "POST", f"{self.target_url}/submit",
            data={"a": "1"}, timeout=5,
            proxy_url=self.proxy_url, require_proxy=True,
        )
        try:
            self.assertEqual(resp.status_code, 200)
        finally:
            resp.close()
        self.assertEqual(self._hits[0][0], "POST")

    def test_pool_curl_session_not_bypassed(self):
        from utils.kuroko import pool

        session = pool._curl_session_for(self.proxy_url, explicit=True)
        try:
            resp = session.get(
                f"{self.target_url}/x",
                proxies={"http": self.proxy_url, "https": self.proxy_url},
                timeout=5,
            )
            try:
                self.assertEqual(resp.status_code, 200)
            finally:
                resp.close()
        finally:
            pool._close_curl_session(session)
            by_url = getattr(pool._curl_sessions, "by_url", None)
            if by_url is not None:
                by_url.pop((self.proxy_url, True), None)
        self.assertEqual(len(self._hits), 1)

    def test_legacy_cached_session_never_reused_for_explicit_route(self):
        """Warm-cache poisoning regression (actual loopback transport):

        a legacy caller caches a plain (unprotected) session for a URL on a
        curl_cffi build without ``CurlOpt``; a later explicit request for
        the same URL under NO_PROXY must refuse — never reuse that plain
        session, never contact origin or proxy.
        """
        import types

        from curl_cffi import requests as real_cffi_requests

        from utils.kuroko import pool

        fake_mod = types.ModuleType("curl_cffi")  # real transport, no CurlOpt
        fake_mod.requests = real_cffi_requests
        socks_url = f"socks5h://127.0.0.1:{self._proxy_srv.server_address[1]}"
        by_url = getattr(pool._curl_sessions, "by_url", None)
        if by_url is None:
            pool._curl_sessions.by_url = by_url = {}
        try:
            with patch.dict(sys.modules, {"curl_cffi": fake_mod}):
                legacy = pool._curl_session_for(socks_url)  # plain, legacy bucket
                self.assertIsNotNone(legacy)
                with self.assertRaises(RuntimeError):
                    pool.stealth_http_request(
                        "POST", f"{self.target_url}/submit",
                        data={"a": "1"}, timeout=5,
                        proxy_url=socks_url, require_proxy=True,
                    )
                with self.assertRaises(RuntimeError):
                    pool._curl_session_for(socks_url, explicit=True)
            # Neither the proxy nor the origin was contacted by explicit tries.
            self.assertEqual(self._hits, [])
            self.assertEqual(self._target_hits, [])
            # Buckets stayed separate: legacy cached, explicit absent.
            self.assertIn((socks_url, False), by_url)
            self.assertNotIn((socks_url, True), by_url)
            # Supported build: explicit constructs its own protected entry.
            modern = pool._curl_session_for(socks_url, explicit=True)
            self.assertIs(by_url[(socks_url, True)][0], modern)
            self.assertTrue(by_url[(socks_url, True)][1])
        finally:
            for key in ((socks_url, False), (socks_url, True)):
                entry = by_url.pop(key, None)
                if entry is not None:
                    pool._close_curl_session(
                        entry[0] if isinstance(entry, tuple) else entry
                    )

    def test_at0m_tier2_cffi_not_bypassed(self):
        from core import at0m

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 5
        mrc = fetcher._fetch_tier2(
            f"{self.target_url}/manifest/1",
            proxy_url=self.proxy_url, require_proxy=True,
        )
        self.assertEqual(mrc, "12345678901234567890")
        self.assertEqual(len(self._hits), 1)

    def test_at0m_tier2_system_curl_not_bypassed_despite_curlrc(self):
        import shutil

        if not shutil.which("curl"):
            self.skipTest("system curl unavailable")
        from core import at0m

        fetcher = object.__new__(at0m.WudrmMRCFetcher)
        fetcher.timeout = 5
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".curlrc").write_text(
                'noproxy = "127.0.0.1"\n', encoding="utf-8"
            )
            with patch.dict(os.environ, {"HOME": home}), \
                 patch.object(at0m.WudrmMRCFetcher, "_cffi_available", False):
                mrc = fetcher._fetch_tier2(
                    f"{self.target_url}/manifest/1",
                    proxy_url=self.proxy_url, require_proxy=True,
                )
        self.assertEqual(mrc, "12345678901234567890")
        self.assertEqual(len(self._hits), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
