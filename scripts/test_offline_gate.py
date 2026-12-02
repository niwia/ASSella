"""Tests for the shared offline connectivity gate and fast-fail guards."""

import errno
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

from utils import network_status


class OfflineGateTests(unittest.TestCase):
    def setUp(self):
        network_status.reset_connectivity_cache()

    def tearDown(self):
        network_status.reset_connectivity_cache()

    def test_enetunreach_stops_after_first_endpoint_and_caches(self):
        err = OSError(errno.ENETUNREACH, "Network is unreachable")
        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", side_effect=err
        ) as mock_conn:
            self.assertFalse(network_status.is_internet_available())
            self.assertEqual(mock_conn.call_count, 1)

            # Subsequent callers hit the offline cache without probing again
            self.assertFalse(network_status.is_internet_available())
            self.assertFalse(network_status.is_internet_available())
            self.assertEqual(mock_conn.call_count, 1)

    def test_timeout_falls_back_to_second_endpoint(self):
        calls = []

        def _fake_conn(addr, timeout=1.2):
            calls.append(addr)
            if addr[0] == "1.1.1.1":
                raise TimeoutError("timed out")
            cm = MagicMock()
            cm.__enter__.return_value = MagicMock()
            cm.__exit__.return_value = False
            return cm

        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", side_effect=_fake_conn
        ):
            self.assertTrue(network_status.is_internet_available())
            self.assertEqual(calls, [("1.1.1.1", 443), ("8.8.8.8", 443)])

    def test_ehostunreach_still_tries_second_endpoint(self):
        calls = []

        def _fake_conn(addr, timeout=1.2):
            calls.append(addr)
            if addr[0] == "1.1.1.1":
                raise OSError(errno.EHOSTUNREACH, "No route to host")
            cm = MagicMock()
            cm.__enter__.return_value = MagicMock()
            cm.__exit__.return_value = False
            return cm

        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", side_effect=_fake_conn
        ):
            self.assertTrue(network_status.is_internet_available())
            self.assertEqual(calls, [("1.1.1.1", 443), ("8.8.8.8", 443)])

    def test_probe_timeout_is_not_hard_offline_and_allows_direct_and_doh(self):
        import requests
        from utils import isp_bypass

        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", side_effect=TimeoutError("timed out")
        ):
            self.assertFalse(network_status.is_internet_available())
            self.assertFalse(network_status.is_hard_offline())

        fake_ok = MagicMock()
        fake_ok.status_code = 200
        fake_ok.headers = {"content-type": "application/json"}
        fake_ok.content = b'{"ok": true}'
        fake_ok.text = '{"ok": true}'

        session = MagicMock()
        # Direct hits SSLError; DoH fallback must still run rather than failing as "Offline"
        session.request.side_effect = [requests.exceptions.SSLError("tls fail"), fake_ok]
        isp_bypass._direct_connection_failed = False
        isp_bypass._last_direct_check_time = 0.0
        with patch.object(isp_bypass, "get_settings", return_value=None), patch.object(
            isp_bypass, "resolve_doh", return_value="1.2.3.4"
        ) as mock_doh:
            resp = isp_bypass.execute_provider_request(
                session, "GET", "https://hubcapmanifest.com/api/v1/health"
            )
            self.assertIs(resp, fake_ok)
            mock_doh.assert_called_once()
            self.assertEqual(session.request.call_count, 2)

    def test_mark_network_offline_trips_cache(self):
        cm = MagicMock()
        cm.__enter__.return_value = MagicMock()
        cm.__exit__.return_value = False
        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", return_value=cm
        ):
            self.assertTrue(network_status.is_internet_available())

        network_status.mark_network_offline()
        with patch("utils.network_status.socket.create_connection") as mock_conn:
            self.assertFalse(network_status.is_internet_available())
            mock_conn.assert_not_called()

    def test_run_connection_check_short_circuits_offline(self):
        network_status.mark_network_offline()
        with patch("utils.network_status.urllib.request.urlopen") as mock_url:
            steam_ok, prov_ok, prov_mode = network_status.run_connection_check()
            self.assertEqual((steam_ok, prov_ok, prov_mode), (False, False, "Offline"))
            mock_url.assert_not_called()

    def test_isp_bypass_skips_fallbacks_when_offline(self):
        import requests
        from utils import isp_bypass

        network_status.mark_network_offline()
        session = MagicMock()
        with patch.object(isp_bypass.TorManager, "start_tor_if_needed") as mock_tor:
            with self.assertRaises(requests.exceptions.ConnectionError):
                isp_bypass.execute_provider_request(
                    session, "GET", "https://hubcapmanifest.com/api/v1/health"
                )
            session.request.assert_not_called()
            mock_tor.assert_not_called()
            self.assertEqual(isp_bypass.connection_status, "Offline")
            self.assertIsNone(isp_bypass.resolve_doh("hubcapmanifest.com"))

    def test_steamdb_and_byparr_skip_when_offline(self):
        from core import steamdb_scraper

        network_status.mark_network_offline()
        with patch.object(steamdb_scraper.ByparrManager, "is_custom_service", return_value=False), patch.object(
            steamdb_scraper.ByparrManager, "find_byparr_dir"
        ) as mock_dir:
            self.assertFalse(steamdb_scraper.ByparrManager.ensure_running())
            mock_dir.assert_not_called()

        with patch.object(steamdb_scraper, "SteamDBScraper") as mock_scraper:
            ok, provider = steamdb_scraper.verify_steamdb_status()
            self.assertEqual((ok, provider), (False, "Offline"))
            mock_scraper.assert_not_called()

    def test_plugin_manager_uses_local_manifest_when_offline(self):
        from utils import plugin_manager

        network_status.mark_network_offline()
        with plugin_manager._manifest_lock:
            plugin_manager._memo.update(data=None, source=None, at=0.0, base=None, unreachable_at=0.0)

        with patch("utils.plugin_manager.urllib.request.urlopen") as mock_url, patch(
            "utils.plugin_manager.subprocess.run"
        ) as mock_sub:
            manifest = plugin_manager.fetch_plugins_manifest(force_refresh=True)
            mock_url.assert_not_called()
            mock_sub.assert_not_called()
            self.assertTrue(manifest is None or isinstance(manifest, dict))

    def test_dlc_sync_allow_network_false_never_hits_steam_store(self):
        from utils import dlc_helpers

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.yaml"
            cfg.write_text("AdditionalApps:\n", encoding="utf-8")
            with patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True), patch(
                "utils.dlc_helpers.purge_and_sanitize_for_dlc_only", return_value={}
            ), patch("urllib.request.urlopen") as mock_url:
                dlc_helpers.sync_dlc_only_sls_config(
                    cfg, "2402680", "Dimraeth", game_data={}, allow_network=False
                )
                mock_url.assert_not_called()


    def test_hard_offline_vetoes_update_checks_but_not_soft_probe(self):
        from core.tasks import manifest_check_task

        # Soft probe says offline but networking is merely blocked: the update
        # check must still be attempted (HTTPS may well work).
        with patch("utils.network_status._get_configured_proxy_endpoint", return_value=None), patch(
            "utils.network_status.socket.create_connection", side_effect=TimeoutError("timed out")
        ):
            self.assertFalse(network_status.is_internet_available())
            self.assertTrue(manifest_check_task._is_network_available())

        network_status.reset_connectivity_cache()
        network_status.mark_network_offline()
        with patch("utils.network_status.socket.create_connection") as mock_conn:
            self.assertFalse(manifest_check_task._is_network_available())
            mock_conn.assert_not_called()

    def test_mark_network_offline_is_hard_offline(self):
        network_status.mark_network_offline()
        with patch("utils.network_status.socket.create_connection") as mock_conn:
            self.assertTrue(network_status.is_hard_offline())
            mock_conn.assert_not_called()

if __name__ == "__main__":
    unittest.main()
