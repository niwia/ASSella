#!/usr/bin/env python3
"""Routing tests for the omega-first PICS paths.

Covers batched_get_product_info, _fetch_with_steam_client, the package
contents lookup in edition_helpers, and the hybrid PICS leg of
ManifestCheckTask. Every transport is mocked; no network and no real worker.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_pics_routing.py
"""

import os
import sys
import tempfile
import unittest
from unittest import mock
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core import steam_api as sa  # noqa: E402
from core.omega_query import OmegaQueryResult  # noqa: E402
from utils import edition_helpers  # noqa: E402

APP_FIXTURE = {
    "common": {"name": "Probe Game", "type": "Game"},
    "config": {"installdir": "Probe"},
    "extended": {"listofdlc": "100"},
    "depots": {
        "branches": {
            "public": {"buildid": "321", "timeupdated": "999"},
            "beta": {"buildid": "320", "description": "beta branch"},
        },
        "hasdepotsindlc": "1",
        "101": {
            "name": "Content",
            "config": {
                "oslist": "windows",
                "language": "english",
                "steamdeck": "1",
            },
            "manifests": {"public": {"gid": "555", "size": "10"}},
            "dlcappid": "100",
        },
    },
}

EXPECTED_SUMMARY = {
    "depots": {
        "branches": {
            "name": None,
            "oslist": None,
            "osarch": None,
            "language": None,
            "steamdeck": False,
            "size": None,
            "manifest_id": None,
            "manifests": None,
            "dlcappid": None,
            "is_dlc": False,
        },
        "101": {
            "name": "Content",
            "oslist": "windows",
            "osarch": None,
            "language": "english",
            "steamdeck": True,
            "size": None,
            "manifest_id": "555",
            "manifests": {"public": {"gid": "555", "size": "10"}},
            "dlcappid": "100",
            "is_dlc": True,
        },
    },
    "branches": {
        "public": {"buildid": "321", "timeupdated": "999"},
        "beta": {"buildid": "320", "description": "beta branch"},
    },
    "installdir": "Probe",
    "header_url": "header:480",
    "buildid": "321",
    "timeupdated": "999",
    "name": "Probe Game",
    "listofdlc": "100",
    "hasdepotsindlc": True,
}


def pics_data(apps=None, packages=None, missing=(), unknown=()):
    return {
        "apps": apps if apps is not None else {"480": APP_FIXTURE},
        "packages": packages or {},
        "missing_tokens": list(missing),
        "unknown_apps": list(unknown),
    }


def header_stub(appid):
    return f"header:{appid}"


class SummaryEdgeTests(unittest.TestCase):
    def test_missing_app_data_yields_empty_entry(self):
        out = sa._summarize_product_info_result({"apps": {}}, [480])
        self.assertEqual(
            out,
            {
                "480": {
                    "depots": {},
                    "branches": {},
                    "installdir": None,
                    "header_url": None,
                    "buildid": None,
                    "timeupdated": None,
                    "name": None,
                    "listofdlc": "",
                    "hasdepotsindlc": False,
                }
            },
        )


class BatchedOmegaRoutingTests(unittest.TestCase):
    def test_omega_success_summarizes_without_worker(self):
        progress = []
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa, "omega_pics", return_value=OmegaQueryResult(ok=True, data=pics_data())
        ) as mock_omega, patch.object(sa, "get_steam_worker") as mock_worker, patch.object(
            sa, "_execute_pics_product_info"
        ) as mock_exec, patch.object(
            sa.ImageFetcher, "get_header_image_url", side_effect=header_stub
        ):
            out = sa.batched_get_product_info(
                ["480"],
                access_tokens={"480": "12345"},
                total_timeout=7.5,
                on_progress=lambda done, total: progress.append((done, total)),
            )
        self.assertEqual(out["480"], EXPECTED_SUMMARY)
        mock_worker.assert_not_called()
        mock_exec.assert_not_called()
        self.assertEqual(mock_omega.call_args.args, ([480],))
        kwargs = mock_omega.call_args.kwargs
        self.assertEqual(kwargs["access_tokens"], {480: 12345})
        self.assertFalse(kwargs["follow_depotfromapp"])
        self.assertEqual(kwargs["timeout"], 7.5)
        self.assertEqual(progress, [(1, 1)])

    def test_omega_failure_falls_back_to_python_worker(self):
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa,
            "omega_pics",
            return_value=OmegaQueryResult(ok=False, error_kind="timeout"),
        ) as mock_omega, patch.object(
            sa, "get_steam_worker", return_value=object()
        ), patch.object(
            sa,
            "_execute_pics_product_info",
            return_value={"apps": {"480": APP_FIXTURE}, "packages": {}},
        ) as mock_exec, patch.object(
            sa.ImageFetcher, "get_header_image_url", side_effect=header_stub
        ):
            out = sa.batched_get_product_info(["480"], request_timeout=10)
        self.assertEqual(out["480"], EXPECTED_SUMMARY)
        mock_exec.assert_called_once()
        self.assertIsNone(mock_omega.call_args.kwargs["access_tokens"])
        self.assertEqual(mock_omega.call_args.kwargs["timeout"], 20.0)

    def test_omega_only_failure_returns_empty_without_worker(self):
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa,
            "omega_pics",
            return_value=OmegaQueryResult(ok=False, error_kind="timeout"),
        ), patch.object(sa, "get_steam_worker") as mock_worker, patch.object(
            sa, "_execute_pics_product_info"
        ) as mock_exec:
            out = sa.batched_get_product_info(["480"], omega_only=True)
        self.assertEqual(out, {})
        mock_worker.assert_not_called()
        mock_exec.assert_not_called()

    def test_non_numeric_token_skips_omega(self):
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa, "omega_pics"
        ) as mock_omega, patch.object(
            sa, "get_steam_worker", return_value=object()
        ), patch.object(
            sa, "_execute_pics_product_info", return_value={"apps": {}, "packages": {}}
        ) as mock_exec:
            sa.batched_get_product_info(["480"], access_tokens={"480": "abc"})
        mock_omega.assert_not_called()
        mock_exec.assert_called_once()

    def test_bool_and_negative_tokens_skip_omega(self):
        for bad in (True, "-5"):
            with self.subTest(token=bad), patch.object(
                sa, "SteamClient", object()
            ), patch.object(sa, "omega_pics") as mock_omega, patch.object(
                sa, "get_steam_worker", return_value=object()
            ), patch.object(
                sa,
                "_execute_pics_product_info",
                return_value={"apps": {}, "packages": {}},
            ):
                sa.batched_get_product_info(["480"], access_tokens={"480": bad})
            mock_omega.assert_not_called()


class FetchWithSteamClientTokenTests(unittest.TestCase):
    def test_numeric_token_uses_omega(self):
        with patch.object(
            sa,
            "omega_pics",
            return_value=OmegaQueryResult(ok=True, data=pics_data()),
        ) as mock_omega, patch.object(
            sa, "_execute_pics_product_info"
        ) as mock_exec:
            out = sa._fetch_with_steam_client(480, access_token="12345")
        mock_omega.assert_called_once()
        self.assertEqual(
            mock_omega.call_args.kwargs["access_tokens"], {480: 12345}
        )
        mock_exec.assert_not_called()
        self.assertEqual(out["buildid"], "321")
        self.assertEqual(out["name"], "Probe Game")

    def test_omega_miss_with_numeric_token_falls_back_to_worker(self):
        sentinel = object()
        execute = MagicMock(
            return_value={"apps": {"480": APP_FIXTURE}, "packages": {}}
        )
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa,
            "omega_pics",
            return_value=OmegaQueryResult(ok=False, error_kind="timeout"),
        ) as mock_omega, patch.object(
            sa, "get_steam_worker", return_value=sentinel
        ), patch.object(
            sa, "_execute_pics_product_info", execute
        ):
            out = sa._fetch_with_steam_client(480, access_token="12345")
        mock_omega.assert_called_once()
        execute.assert_called_once()
        args, _kwargs = execute.call_args
        self.assertIs(args[0], sentinel)
        self.assertEqual(args[1], [{"appid": 480, "access_token": 12345}])
        self.assertEqual(out["name"], "Probe Game")

    def test_non_numeric_token_skips_omega(self):
        with patch.object(sa, "SteamClient", object()), patch.object(
            sa, "omega_pics"
        ) as mock_omega, patch.object(
            sa, "get_steam_worker", return_value=object()
        ), patch.object(
            sa,
            "_execute_pics_product_info",
            return_value={"apps": {"480": APP_FIXTURE}, "packages": {}},
        ):
            out = sa._fetch_with_steam_client(480, access_token="abc")
        mock_omega.assert_not_called()
        self.assertEqual(out["name"], "Probe Game")


class EditionHelpersOmegaTests(unittest.TestCase):
    def setUp(self):
        edition_helpers._PACKAGE_CONTENTS_CACHE.clear()
        edition_helpers._pics_timeout_logged = False

    def test_omega_packages_populate_cache_without_worker(self):
        data = pics_data(
            apps={},
            packages={
                "1001": {"appids": {"0": 703080}, "depotids": {"0": 703081}}
            },
        )
        with patch(
            "core.omega_query.omega_pics",
            return_value=OmegaQueryResult(ok=True, data=data),
        ) as mock_omega, patch(
            "core.steam_api.get_steam_worker"
        ) as mock_worker, patch(
            "core.steam_api._execute_pics_product_info"
        ) as mock_exec:
            out = edition_helpers.fetch_package_contents_batch([1001], timeout=6.0)
        self.assertEqual(
            out["1001"], {"appids": {"703080"}, "depotids": {"703081"}}
        )
        mock_worker.assert_not_called()
        mock_exec.assert_not_called()
        self.assertEqual(mock_omega.call_args.args, ([],))
        kwargs = mock_omega.call_args.kwargs
        self.assertEqual(kwargs["packages"], [1001])
        self.assertFalse(kwargs["follow_depotfromapp"])
        self.assertEqual(kwargs["timeout"], 8.0)

    def test_omega_failure_falls_back_to_worker(self):
        with patch(
            "core.omega_query.omega_pics",
            return_value=OmegaQueryResult(ok=False, error_kind="timeout"),
        ), patch(
            "core.steam_api.get_steam_worker", return_value=object()
        ) as mock_worker, patch(
            "core.steam_api._execute_pics_product_info",
            return_value={
                "packages": {
                    "1001": {"appids": {"0": 703080}, "depotids": {"0": 703081}}
                }
            },
        ) as mock_exec:
            out = edition_helpers.fetch_package_contents_batch([1001], timeout=6.0)
        self.assertEqual(out["1001"]["appids"], {"703080"})
        mock_worker.assert_called_once()
        mock_exec.assert_called_once()

    def test_worker_only_runs_for_pids_omega_left_missing(self):
        data = pics_data(
            apps={}, packages={"1001": {"appids": {"0": 703080}, "depotids": {}}}
        )
        with patch(
            "core.omega_query.omega_pics",
            return_value=OmegaQueryResult(ok=True, data=data),
        ), patch(
            "core.steam_api.get_steam_worker", return_value=object()
        ), patch(
            "core.steam_api._execute_pics_product_info",
            return_value={"packages": {"1002": {"appids": {}, "depotids": {"0": 9}}}},
        ) as mock_exec:
            out = edition_helpers.fetch_package_contents_batch(
                [1001, 1002], timeout=6.0
            )
        self.assertEqual(out["1001"]["appids"], {"703080"})
        self.assertEqual(out["1002"]["depotids"], {"9"})
        self.assertEqual(mock_exec.call_args.kwargs["packages"], [1002])


class ManifestCheckOmegaRoutingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _run_with_provider(self, provider):
        from core.tasks import manifest_check_task as mct

        settings = MagicMock()
        settings.value.side_effect = lambda key, default=None, type=None: (
            provider if key == "update_check_api_provider" else default
        )
        pics = MagicMock(return_value={})
        task = mct.ManifestCheckTask([{"appid": "480"}])
        with patch.object(
            mct, "_get_batched_get_product_info", return_value=pics
        ), patch.object(
            mct, "_is_network_available", return_value=True
        ), patch.object(
            mct, "get_settings", return_value=settings
        ), patch(
            "utils.settings.get_settings", return_value=settings
        ), patch.object(
            mct, "get_base_path", return_value=self._tmp.name
        ), patch.object(
            mct.ManifestCheckTask,
            "_check_game_update_with_batched_data",
            return_value=("up_to_date", []),
        ), patch(
            "core.steam_api.batched_fetch_steamcmd_info", return_value={}
        ), patch(
            "core.steam_api.get_steam_worker"
        ) as mock_worker:
            task.run()
        return pics, mock_worker

    def test_hybrid_pics_leg_is_omega_only_with_budget(self):
        from core.tasks import manifest_check_task as mct

        pics, mock_worker = self._run_with_provider("auto")
        pics.assert_called_once()
        kwargs = pics.call_args.kwargs
        self.assertTrue(kwargs["omega_only"])
        self.assertEqual(kwargs["total_timeout"], mct._HYBRID_PICS_BUDGET_S)
        self.assertEqual(kwargs["request_timeout"], 10)
        mock_worker.assert_not_called()

    def test_pics_primary_does_not_prewarm_worker(self):
        pics, mock_worker = self._run_with_provider("steampics")
        pics.assert_called_once()
        kwargs = pics.call_args.kwargs
        self.assertNotIn("omega_only", kwargs)
        self.assertNotIn("total_timeout", kwargs)
        mock_worker.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
