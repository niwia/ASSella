"""
network_status.py
──────────────────
Consolidated network status utility and shared offline connectivity gate.
Checks connection to Steam and the active manifest provider, and provides a
fast, DNS-free TCP connectivity probe so offline launches fail in ~1s instead
of hanging on 70s glibc DNS timeouts or spawning Byparr/Tor fallbacks.
"""

import errno
import logging
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_PROBE_ENDPOINTS = (("1.1.1.1", 443), ("8.8.8.8", 443))
_ONLINE_CACHE_TTL = 15.0
_OFFLINE_CACHE_TTL = 20.0
# EHOSTUNREACH can occur on a single filtered host (e.g. 1.1.1.1 blackholed)
# while the secondary endpoint still succeeds; only interface/route-down errors
# short-circuit the remaining probe endpoints.
_IMMEDIATE_OFFLINE_ERRNOS = {
    getattr(errno, "ENETUNREACH", -1),
    getattr(errno, "EADDRNOTAVAIL", -1),
}

_probe_lock = threading.Lock()
_last_probe_result: Optional[bool] = None
_last_probe_time: float = 0.0
_last_probe_hard_offline: bool = False
_logged_offline: bool = False


def _get_configured_proxy_endpoint() -> Optional[Tuple[str, int]]:
    """Return (host, port) if an explicit HTTP/SOCKS proxy is configured, else None."""
    proxy_url = ""
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            proxy_url = val
            break

    if not proxy_url:
        try:
            from utils.settings import get_settings

            settings = get_settings()
            if settings:
                mode = str(settings.value("isp_bypass_mode", "auto", type=str) or "").strip()
                if mode in ("proxy", "custom_proxy"):
                    proxy_url = str(settings.value("custom_proxy_url", "", type=str) or "").strip()
        except Exception as e:
            logger.debug("[Network] Could not read proxy setting: %s", e)

    if not proxy_url:
        return None

    try:
        parsed = urllib.parse.urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        if parsed.hostname:
            port = parsed.port or (1080 if "socks" in (parsed.scheme or "").lower() else 8080)
            return parsed.hostname, port
    except ValueError as e:
        logger.debug("[Network] Could not parse proxy URL %r: %s", proxy_url, e)
    return None


def _tcp_probe(host: str, port: int, timeout: float) -> Tuple[bool, Optional[int]]:
    """Attempt a raw TCP handshake to (host, port). Returns (ok, errno_or_None)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except OSError as e:
        return False, getattr(e, "errno", None)


def reset_connectivity_cache() -> None:
    """Clear the cached connectivity probe result."""
    global _last_probe_result, _last_probe_time, _last_probe_hard_offline, _logged_offline
    with _probe_lock:
        _last_probe_result = None
        _last_probe_time = 0.0
        _last_probe_hard_offline = False
        _logged_offline = False


def mark_network_offline() -> None:
    """Trip the offline circuit-breaker immediately after a confirmed offline error."""
    global _last_probe_result, _last_probe_time, _last_probe_hard_offline, _logged_offline
    with _probe_lock:
        _last_probe_result = False
        _last_probe_time = time.monotonic()
        _last_probe_hard_offline = True
        if not _logged_offline:
            _logged_offline = True
            logger.info(
                "[Network] Offline state detected; pausing background network requests for %ds.",
                int(_OFFLINE_CACHE_TTL),
            )


def is_internet_available(force: bool = False, timeout: float = 1.2) -> bool:
    """Fast, DNS-free connectivity hint with a short-TTL shared cache.

    Probes public anycast IPs (1.1.1.1:443, 8.8.8.8:443) directly over TCP so
    an offline machine fails in <= ~2s (or <1ms on ENETUNREACH) instead of
    blocking for 60-75s inside glibc's socket.getaddrinfo().
    """
    global _last_probe_result, _last_probe_time, _last_probe_hard_offline, _logged_offline

    with _probe_lock:
        now = time.monotonic()
        if not force and _last_probe_result is not None:
            ttl = _ONLINE_CACHE_TTL if _last_probe_result else _OFFLINE_CACHE_TTL
            if (now - _last_probe_time) < ttl:
                return _last_probe_result

        hard_offline = False
        proxy_ep = _get_configured_proxy_endpoint()
        if proxy_ep is not None:
            ok, err_no = _tcp_probe(proxy_ep[0], proxy_ep[1], min(timeout, 1.5))
            if not ok and err_no in _IMMEDIATE_OFFLINE_ERRNOS:
                hard_offline = True
        else:
            ok = False
            for idx, (host, port) in enumerate(_PROBE_ENDPOINTS):
                ep_timeout = timeout if idx == 0 else min(1.0, timeout)
                ok, err_no = _tcp_probe(host, port, ep_timeout)
                if ok:
                    break
                if err_no in _IMMEDIATE_OFFLINE_ERRNOS:
                    hard_offline = True
                    break

        _last_probe_result = ok
        _last_probe_time = time.monotonic()
        _last_probe_hard_offline = bool(not ok and hard_offline)
        if ok:
            _logged_offline = False
        elif not _logged_offline:
            _logged_offline = True
            if _last_probe_hard_offline:
                logger.info(
                    "[Network] Offline state confirmed (hard_offline=True); "
                    "network tasks paused for %ds.",
                    int(_OFFLINE_CACHE_TTL),
                )
            else:
                logger.info(
                    "[Network] Connectivity probe failed (hard_offline=False); "
                    "speculative checks paused for %ds while direct/bypass requests remain active.",
                    int(_OFFLINE_CACHE_TTL),
                )
        return ok


def is_hard_offline(force: bool = False, timeout: float = 1.2) -> bool:
    """True only when local networking is confirmed unreachable.

    Unlike ``is_internet_available()`` (which returns False when 1.1.1.1/8.8.8.8
    are blocked by a firewall or captive portal), this returns True only when
    ``mark_network_offline()`` was tripped or the kernel returned ENETUNREACH /
    EADDRNOTAVAIL, so direct HTTPS and DoH/Tor/proxy bypass modes are not vetoed
    by blocked public DNS IPs.
    """
    if is_internet_available(force=force, timeout=timeout):
        return False
    with _probe_lock:
        return bool(_last_probe_hard_offline)


def run_connection_check(force: bool = False, provider_id: str = "hubcap") -> Tuple[bool, bool, str]:
    """
    Performs connection checks for Steam and the active manifest provider.
    Provider freshness is owned by ``core.manifest_provider``; this function
    only translates its answer into a display mode.
    Returns:
        (steam_ok: bool, prov_ok: bool, prov_mode: str)
    """
    if not is_internet_available(force=force):
        return False, False, "Offline"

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
