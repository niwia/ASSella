"""
network_status.py
──────────────────
Consolidated network status utility. Checks connection to Steam and the active manifest provider.
"""

import logging
import urllib.request
from typing import Tuple

logger = logging.getLogger(__name__)


def run_connection_check(force: bool = False, provider_id: str = "hubcap") -> Tuple[bool, bool, str]:
    """
    Performs connection checks for Steam and the active manifest provider.
    Provider freshness is owned by ``core.manifest_provider``; this function
    only translates its answer into a display mode.
    Returns:
        (steam_ok: bool, prov_ok: bool, prov_mode: str)
    """
    from core.manifest_provider import check_health, normalize_provider_id

    prov_id = normalize_provider_id(provider_id)

    # 1. Check Steam Status
    steam_ok = False
    try:
        req = urllib.request.Request("https://store.steampowered.com", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                steam_ok = True
    except Exception as e:
        logger.debug(f"Steam status check failed: {e}")

    # 2. Ask the one health owner for the selected provider.
    prov_ok = False
    prov_mode = "Offline"
    try:
        health = check_health(force=force, provider_id=prov_id)
        prov_ok = health.get("status") == "healthy"
    except Exception as e:
        logger.debug(f"Provider '{prov_id}' health check failed: {e}")

    if prov_id == "hubcap":
        import utils.isp_bypass as isp_bypass

        prov_mode = isp_bypass.connection_status
        if not prov_ok:
            prov_mode = "Offline"
        elif prov_mode in ("Connecting", "Offline"):
            settings = isp_bypass.get_settings()
            configured_mode = settings.value("isp_bypass_mode", "direct", type=str) if settings else "direct"
            prov_mode = configured_mode.capitalize() if configured_mode in ("direct", "doh", "tor", "wire") else "Online"
    else:
        prov_mode = "Direct" if prov_ok else "Offline"

    return steam_ok, prov_ok, prov_mode
