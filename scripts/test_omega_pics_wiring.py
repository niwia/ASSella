#!/usr/bin/env python3
"""Wiring tests for the Rust-first `pics` attempt in _fetch_with_steam_client.

The Rust anonymous `omega_factor pics` subcommand (via core.omega_query) is
tried first for tokenless calls; any miss falls through to the existing
Python PICS path with all proxy/SteamClient gates intact. All transports
are mocked; no network.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_pics_wiring.py
"""

import copy
import os
import sys
import unittest
from unittest import mock
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core import steam_api as sa  # noqa: E402
from core.omega_query import OmegaQueryResult  # noqa: E402

FIXTURE = {
    "appid": "480",
    "common": {"name": "Spacewar", "type": "Game"},
    "config": {"installdir": "Steamworks Shared"},
    "depots": {
        "branches": {
            "public": {"buildid": "3538192", "timeupdated": "1549489971"}
        },
        "481": {
            "name": "SteamworksExampleDepot",
            "config": {"oslist": "windows"},
            "manifests": {
                "public": {"gid": "3183503801510301321", "size": "1906055"}
            },
            "maxsize": "1906055",
        },
    },
    "_missing_token": False,
    "_change_number": 42071748,
    "_sha": "62301b0952409df9783188f566f279c52a7e0380",
    "_size": 3031,
}


def worker_fixture(name="Spacewar"):
    """Python-path shape: same fixture minus the Rust metadata keys."""
    app = copy.deepcopy(FIXTURE)
    for key in [k for k in app if k.startswith("_")]:
        del app[key]
    app["common"]["name"] = name
    return app


def ok_result(fixture=None, missing=(), unknown=()):
    return OmegaQueryResult(
        ok=True,
        data={
            "apps": {"480": copy.deepcopy(fixture or FIXTURE)},
            "packages": {},
            "missing_tokens": list(missing),
            "unknown_apps": list(unknown),
        },
        returncode=0,
    )


class WorkerPathMixin:
    """Patch the Python worker path to return a canned product-info dict."""

    def _patch_worker(self, name="Spacewar"):
        worker_sentinel = object()
        execute = mock.MagicMock(
            return_value={"apps": {"480": worker_fixture(name)}, "packages": {}}
        )
        return worker_sentinel, execute


class TestRustFirst(WorkerPathMixin, unittest.TestCase):
    def test_rust_happy_path_skips_worker_and_steamclient_gate(self):
        # SteamClient patched to None proves the Rust accept path runs
        # before (and independently of) the Python-client availability gate.
        with patch.object(sa, "SteamClient", None), \
             patch.object(sa, "omega_pics", return_value=ok_result()) as mock_omega, \
             patch.object(sa, "_execute_pics_product_info") as mock_exec:
            out = sa._fetch_with_steam_client(480)
        mock_omega.assert_called_once()
        mock_exec.assert_not_called()
        self.assertEqual(out["buildid"], "3538192")
        self.assertEqual(out["name"], "Spacewar")
        self.assertEqual(
            out["depots"]["481"]["manifest_id"], "3183503801510301321"
        )

    def test_proxied_rust_hit_lifts_refusal(self):
        proxy = "socks5h://127.0.0.1:1080"
        with patch.object(sa, "omega_pics", return_value=ok_result()) as mock_omega, \
             patch.object(sa, "_execute_pics_product_info") as mock_exec:
            out = sa._fetch_with_steam_client(
                480, proxy_url=proxy, require_proxy=True
            )
        mock_omega.assert_called_once()
        kwargs = mock_omega.call_args.kwargs
        self.assertEqual(kwargs["proxy"], proxy)
        self.assertTrue(kwargs["require_proxy"])
        mock_exec.assert_not_called()
        self.assertEqual(out["buildid"], "3538192")

    def test_denied_missing_token_falls_back_to_worker(self):
        sentinel, execute = self._patch_worker(name="Spacewar (worker)")
        with patch.object(sa, "SteamClient", object()), \
             patch.object(sa, "get_steam_worker", return_value=sentinel), \
             patch.object(sa, "_execute_pics_product_info", execute), \
             patch.object(
                 sa, "omega_pics", return_value=ok_result(missing=[480])
             ):
            out = sa._fetch_with_steam_client(480)
        execute.assert_called_once()
        self.assertEqual(out["name"], "Spacewar (worker)")
        self.assertEqual(out["buildid"], "3538192")

    def test_binary_missing_direct_falls_back_to_worker(self):
        sentinel, execute = self._patch_worker()
        miss = OmegaQueryResult(
            ok=False, error_kind="binary_missing",
            detail="omega_factor binary not found",
        )
        with patch.object(sa, "SteamClient", object()), \
             patch.object(sa, "get_steam_worker", return_value=sentinel), \
             patch.object(sa, "_execute_pics_product_info", execute), \
             patch.object(sa, "omega_pics", return_value=miss):
            out = sa._fetch_with_steam_client(480)
        execute.assert_called_once()
        self.assertEqual(out["name"], "Spacewar")

    def test_binary_missing_under_require_proxy_refuses(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="binary_missing",
            detail="omega_factor binary not found",
        )
        with patch.object(sa, "SteamClient", object()), \
             patch.object(sa, "omega_pics", return_value=miss), \
             patch.object(sa, "_execute_pics_product_info") as mock_exec:
            out = sa._fetch_with_steam_client(
                480,
                proxy_url="socks5h://127.0.0.1:1080",
                require_proxy=True,
            )
        self.assertEqual(out, {})
        mock_exec.assert_not_called()

    def test_numeric_access_token_queries_rust_first(self):
        sentinel, execute = self._patch_worker()
        with patch.object(sa, "SteamClient", object()), \
             patch.object(sa, "get_steam_worker", return_value=sentinel), \
             patch.object(sa, "_execute_pics_product_info", execute), \
             patch.object(
                 sa, "omega_pics",
                 return_value=OmegaQueryResult(ok=False, error_kind="timeout"),
             ) as mock_omega:
            out = sa._fetch_with_steam_client(480, access_token="12345")
        mock_omega.assert_called_once()
        self.assertEqual(
            mock_omega.call_args.kwargs["access_tokens"], {480: 12345}
        )
        execute.assert_called_once()
        args, _kwargs = execute.call_args
        self.assertIs(args[0], sentinel)
        self.assertEqual(args[1], [{"appid": 480, "access_token": 12345}])
        self.assertEqual(out["name"], "Spacewar")

    def test_require_proxy_without_proxy_never_reaches_omega(self):
        with patch.object(sa, "omega_pics") as mock_omega, \
             patch.object(sa, "_execute_pics_product_info") as mock_exec:
            out = sa._fetch_with_steam_client(480, require_proxy=True)
        self.assertEqual(out, {})
        mock_omega.assert_not_called()
        mock_exec.assert_not_called()

    def test_omega_exception_falls_back_to_worker(self):
        sentinel, execute = self._patch_worker()
        with patch.object(sa, "SteamClient", object()), \
             patch.object(sa, "get_steam_worker", return_value=sentinel), \
             patch.object(sa, "_execute_pics_product_info", execute), \
             patch.object(
                 sa, "omega_pics", side_effect=RuntimeError("helper boom")
             ):
            out = sa._fetch_with_steam_client(480)
        execute.assert_called_once()
        self.assertEqual(out["name"], "Spacewar")


if __name__ == "__main__":
    unittest.main(verbosity=2)
