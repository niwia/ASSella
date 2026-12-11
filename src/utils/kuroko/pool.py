"""High-level stealth proxy pool orchestration, rotation, failover, and UI fallback prompts."""

import inspect
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import get_or_create_warp_config as _default_get_or_create_warp_config
from .config import invalidate_warp_config as _default_invalidate_warp_config
from .probe import test_and_benchmark_endpoint as _default_test_and_benchmark_endpoint
from .profiles import WireguardProfileManager as _default_WireguardProfileManager
from .scoring import (
    _endpoint_cooldowns,
    _safe_wg_profiles,
    clear_endpoint_cooldowns as _default_clear_cooldowns,
    get_endpoint_scores as _default_get_endpoint_scores,
    is_endpoint_in_cooldown as _default_is_in_cooldown,
    mark_endpoint_cooldown as _default_mark_cooldown,
)
from .redact import normalize_proxy_route, redact_proxy_text, redact_proxy_url
from .tunnel import Kuroko as _default_Kuroko

logger = logging.getLogger(__name__)

get_or_create_warp_config = _default_get_or_create_warp_config
invalidate_warp_config = _default_invalidate_warp_config
SCORE_TTL_SECONDS = 7 * 24 * 3600  # benchmark scores older than this stop ranking endpoints
test_and_benchmark_endpoint = _default_test_and_benchmark_endpoint
WireguardProfileManager = _default_WireguardProfileManager
clear_endpoint_cooldowns = _default_clear_cooldowns
get_endpoint_scores = _default_get_endpoint_scores
is_endpoint_in_cooldown = _default_is_in_cooldown
mark_endpoint_cooldown = _default_mark_cooldown
Kuroko = _default_Kuroko


def _resolve_symbol(name: str, local_sym, default_sym):
    if local_sym is not default_sym:
        return local_sym
    pkg = sys.modules.get("utils.kuroko")
    if pkg is not None:
        pkg_sym = getattr(pkg, name, default_sym)
        if pkg_sym is not default_sym:
            return pkg_sym
    return local_sym


# Network transport and proxy error signatures for smart failover
NETWORK_ERROR_SIGNATURES = (
    "ratelimitexceeded",
    "429",
    "httprequestexception",
    "socketexception",
    "connection reset",
    "timed out",
    "timeout",
    "unable to connect to the remote server",
    "proxy error",
    "econnrefused",
    "econnreset",
    "broken pipe",
    "eof reached",
    "network is unreachable",
    "host is unreachable",
    "connection closed abruptly",
)


def is_network_or_proxy_error(error_text: str) -> bool:
    """Return True only if error_text matches transport or rate-limiting error signatures.

    Explicitly excludes non-network errors such as missing decryption keys (AccessDenied)
    or bad manifests so that valid proxies are not erroneously blacklisted.
    """
    if not error_text:
        return False
    lower = error_text.lower()
    if "accessdenied" in lower or "bad decryption key" in lower or "missing depot key" in lower:
        return False
    return any(sig in lower for sig in NETWORK_ERROR_SIGNATURES)


def _invalidate_warp_config_quietly() -> None:
    """Drop the cached WARP registration after a live-probe failure.

    A cached profile whose peer no longer answers is more likely revoked
    or rotated than temporarily unlucky; re-registering on the next start
    is cheaper than trusting it forever. Best-effort only.
    """
    try:
        fn = _resolve_symbol(
            "invalidate_warp_config", invalidate_warp_config, _default_invalidate_warp_config
        )
        fn()
    except Exception as e:
        logger.debug(f"[Kuroko] WARP config invalidation skipped: {redact_proxy_text(e)}")


def _normalize_proxy_url(url: str) -> str:
    """Force remote DNS resolution (socks5h / socks4a) to prevent local DNS leaks."""
    u = str(url or "").strip()
    if not u:
        return u
    if "://" not in u:
        return f"socks5h://{u}"
    low = u.lower()
    if low.startswith("socks5://"):
        return "socks5h://" + u[len("socks5://"):]
    if low.startswith("socks4://"):
        return "socks4a://" + u[len("socks4://"):]
    return u


class _SharedKurokoHandle:
    """Proxy handle around the shared Kuroko tunnel; per-task stop() is a no-op."""

    def __init__(self, inner: Kuroko):
        self._inner = inner
        self.endpoint_id = getattr(inner, "endpoint_id", None)

    @property
    def proxy_url(self) -> str:
        return self._inner.proxy_url

    @property
    def is_running(self) -> bool:
        return self._inner.is_running

    def stop(self) -> None:
        # Shared tunnel stays alive across queued downloads; cleaned up on app exit.
        return


class StealthPoolManager:
    """Manages multi-endpoint rotation, sequential benchmarking, and smart failover."""

    @staticmethod
    def get_pool_candidates(settings=None) -> list[dict]:
        """Return all configured and enabled candidates in the stealth pool."""
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()

        wg_mgr = _resolve_symbol(
            "WireguardProfileManager", WireguardProfileManager, _default_WireguardProfileManager
        )
        candidates = []

        # 1. Cloudflare WARP
        include_warp = settings.value("stealth_pool_warp", True, type=bool)
        if include_warp:
            candidates.append({
                "id": "warp",
                "type": "warp",
                "name": "Cloudflare WARP (Auto)",
                "config_path": "",
                "url": "",
            })

        # 2. Imported WireGuard Profiles
        raw_profiles = _safe_wg_profiles(settings)
        p_dir = wg_mgr.get_profiles_dir()
        for item in raw_profiles:
            fname = str(item).strip()
            if not fname:
                continue
            conf_file = p_dir / fname
            if conf_file.is_file():
                candidates.append({
                    "id": f"wg:{fname}",
                    "type": "wireguard",
                    "name": f"WG: {conf_file.stem}",
                    "config_path": str(conf_file.resolve()),
                    "url": "",
                })

        # 3. Custom SOCKS5/HTTP Proxy
        include_custom = settings.value("stealth_pool_custom", False, type=bool)
        if include_custom:
            custom_url = settings.value("stealth_proxy_custom_url", "").strip()
            if custom_url:
                if "://" not in custom_url:
                    custom_url = f"socks5://{custom_url}"
                candidates.append({
                    "id": "custom",
                    "type": "custom",
                    "name": "Custom Proxy",
                    "config_path": "",
                    "url": custom_url,
                })

        return candidates

    @classmethod
    def get_eligible_candidates(cls, settings=None) -> list[dict]:
        """Return candidates not in cooldown, sorted by cached benchmark score."""
        in_cooldown_fn = _resolve_symbol(
            "is_endpoint_in_cooldown", is_endpoint_in_cooldown, _default_is_in_cooldown
        )
        scores_fn = _resolve_symbol(
            "get_endpoint_scores", get_endpoint_scores, _default_get_endpoint_scores
        )

        candidates = cls.get_pool_candidates(settings)
        eligible = [c for c in candidates if not in_cooldown_fn(c["id"])]
        scores = scores_fn(settings)

        def _score_key(c: dict) -> float:
            s = scores.get(c["id"])
            if not s or not s.get("ok"):
                return -9999.0
            # Scores never expired before: a months-old benchmark happily
            # outranked current reality. Past the TTL an endpoint ranks as
            # unscored (still eligible, just not preferred on stale data).
            try:
                age = time.time() - float(s.get("timestamp") or 0)
            except (TypeError, ValueError):
                age = SCORE_TTL_SECONDS + 1
            if age > SCORE_TTL_SECONDS:
                return -9999.0
            return float(s.get("speed_mbps", 0.0)) - (float(s.get("ping_ms", 0.0)) / 50.0)

        eligible.sort(key=_score_key, reverse=True)
        return eligible

    @classmethod
    def test_and_benchmark_candidate(
        cls, candidate: dict, timeout: float = 8.0, settings=None
    ) -> Tuple[bool, str, int, float, str]:
        """Test connection and benchmark speed for a candidate in a single ephemeral tunnel session."""
        bench_fn = _resolve_symbol(
            "test_and_benchmark_endpoint",
            test_and_benchmark_endpoint,
            _default_test_and_benchmark_endpoint,
        )
        c_type = candidate.get("type", "warp")
        if c_type == "warp":
            res = bench_fn("warp", timeout=timeout, settings=settings)
        elif c_type == "wireguard":
            res = bench_fn(
                "wireguard", wg_path=candidate.get("config_path", ""), timeout=timeout, settings=settings
            )
        elif c_type == "custom":
            res = bench_fn(
                "custom", custom_url=candidate.get("url", ""), timeout=timeout, settings=settings
            )
        else:
            res = (False, "", 0, 0.0, f"Unknown candidate type: '{c_type}'")
        # Returned messages surface in statuses/UI; a transport error string
        # may echo the full custom proxy URL (credentials included).
        ok, exit_label, ping, speed, msg = res
        return (
            ok,
            exit_label,
            ping,
            speed,
            redact_proxy_text(msg, proxy_url=candidate.get("url") or None),
        )

    @classmethod
    def benchmark_candidate(
        cls, candidate: dict, timeout: float = 8.0, settings=None
    ) -> Tuple[bool, int, float, str]:
        """Benchmark a candidate endpoint in isolation and return (ok, ping_ms, speed_mbps, msg)."""
        ok, _exit_label, ping, speed, msg = cls.test_and_benchmark_candidate(
            candidate, timeout=timeout, settings=settings
        )
        return ok, ping, speed, msg

    @classmethod
    def benchmark_all_candidates(
        cls,
        settings=None,
        progress_callback: Optional[Callable[..., None]] = None,
    ) -> list[dict]:
        """
        Sequentially benchmark all pool candidates to prevent home network saturation.
        Calls progress_callback(candidate_id, success, exit_label, ping_ms, speed_mbps, message) on each step.
        Returns the candidates list sorted by highest speed_mbps (and lowest ping_ms).
        """
        candidates = cls.get_pool_candidates(settings)
        results = []
        for c in candidates:
            c_id = c["id"]
            ok, exit_label, ping, speed, msg = cls.test_and_benchmark_candidate(c, settings=settings)
            c_copy = dict(c)
            c_copy["ok"] = ok
            c_copy["exit_label"] = exit_label
            c_copy["ping_ms"] = ping
            c_copy["speed_mbps"] = speed
            c_copy["msg"] = msg
            results.append(c_copy)
            if progress_callback is not None:
                try:
                    sig = inspect.signature(progress_callback)
                    if len(sig.parameters) == 5:
                        progress_callback(c_id, ok, ping, speed, msg)
                    else:
                        progress_callback(c_id, ok, exit_label, ping, speed, msg)
                except Exception as cb_err:
                    logger.debug(
                        f"[Kuroko] Benchmark progress callback error: {redact_proxy_text(cb_err)}"
                    )

        # Sort: healthy first, then highest speed, then lowest ping
        results.sort(
            key=lambda x: (not x.get("ok", False), -x.get("speed_mbps", 0.0), x.get("ping_ms", 9999))
        )
        return results

    @classmethod
    def resolve_best_stealth_endpoint(
        cls, settings=None, previous_failed_id: Optional[str] = None
    ) -> Tuple[str, Optional[Kuroko], str]:
        """
        Select and initialize the best available stealth endpoint.
        If rotation is enabled: tests candidates, verifies live peer reachability,
        and automatically falls over to the next candidate if dead.
        Returns (proxy_url, manager_instance, endpoint_id).
        Raises RuntimeError if all candidates fail or rotation pool is empty.
        """
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()

        kuroko_cls = _resolve_symbol("Kuroko", Kuroko, _default_Kuroko)
        warp_cfg_fn = _resolve_symbol(
            "get_or_create_warp_config", get_or_create_warp_config, _default_get_or_create_warp_config
        )
        mark_cd_fn = _resolve_symbol(
            "mark_endpoint_cooldown", mark_endpoint_cooldown, _default_mark_cooldown
        )
        clear_cd_fn = _resolve_symbol(
            "clear_endpoint_cooldowns", clear_endpoint_cooldowns, _default_clear_cooldowns
        )
        wg_mgr = _resolve_symbol(
            "WireguardProfileManager", WireguardProfileManager, _default_WireguardProfileManager
        )

        if previous_failed_id:
            mark_cd_fn(previous_failed_id)
            if kuroko_cls is _default_Kuroko:
                from .tunnel import get_kuroko
                get_kuroko().stop()

        rotation_on = settings.value("stealth_rotation_enabled", False, type=bool)

        if not rotation_on:
            from .tunnel import get_kuroko

            mode = settings.value("stealth_proxy_mode", "warp")
            use_shared = kuroko_cls is _default_Kuroko and not previous_failed_id
            if mode == "warp":
                if use_shared:
                    shared = get_kuroko()
                    if (
                        shared.is_running
                        and getattr(shared, "endpoint_id", None) == "warp"
                        and shared.probe_alive(shared.proxy_url)
                    ):
                        _start_stealth_watchdog(shared, shared.proxy_url)
                        return shared.proxy_url, _SharedKurokoHandle(shared), "warp"
                    cfg = warp_cfg_fn()
                    if not shared.start(cfg, port=0):
                        raise RuntimeError("Failed to start wireproxy for Cloudflare WARP.")
                    if not _probe_with_retry(shared.probe_alive, shared.proxy_url):
                        shared.stop()
                        _invalidate_warp_config_quietly()
                        raise RuntimeError("Cloudflare WARP endpoint failed live peer connectivity probe.")
                    shared.endpoint_id = "warp"
                    _start_stealth_watchdog(shared, shared.proxy_url)
                    return shared.proxy_url, _SharedKurokoHandle(shared), "warp"
                manager = kuroko_cls()
                cfg = warp_cfg_fn()
                if not manager.start(cfg, port=0):
                    raise RuntimeError("Failed to start wireproxy for Cloudflare WARP.")
                if not _probe_with_retry(manager.probe_alive, manager.proxy_url):
                    manager.stop()
                    _invalidate_warp_config_quietly()
                    raise RuntimeError("Cloudflare WARP endpoint failed live peer connectivity probe.")
                return manager.proxy_url, manager, "warp"

            elif mode == "wireguard":
                active_profile = settings.value("stealth_active_wg_profile", "", type=str).strip()
                p_dir = wg_mgr.get_profiles_dir()
                conf_path = ""
                if active_profile and (p_dir / active_profile).is_file():
                    conf_path = str((p_dir / active_profile).resolve())
                else:
                    conf_path = settings.value("stealth_proxy_wg_path", "", type=str).strip()

                if not conf_path or not os.path.isfile(conf_path):
                    raise RuntimeError(
                        f"WireGuard config file not found: '{conf_path}'. "
                        "Please select or import a valid .conf file in Settings -> Stealth."
                    )
                wg_id = f"wg:{Path(conf_path).name}"
                if use_shared:
                    shared = get_kuroko()
                    if (
                        shared.is_running
                        and getattr(shared, "endpoint_id", None) == wg_id
                        and shared.probe_alive(shared.proxy_url)
                    ):
                        _start_stealth_watchdog(shared, shared.proxy_url)
                        return shared.proxy_url, _SharedKurokoHandle(shared), wg_id
                    if not shared.start(conf_path, port=0):
                        raise RuntimeError("Failed to start wireproxy with WireGuard config.")
                    if not _probe_with_retry(shared.probe_alive, shared.proxy_url):
                        shared.stop()
                        raise RuntimeError(
                            f"WireGuard profile '{Path(conf_path).stem}' failed live peer connectivity probe."
                        )
                    shared.endpoint_id = wg_id
                    _start_stealth_watchdog(shared, shared.proxy_url)
                    return shared.proxy_url, _SharedKurokoHandle(shared), wg_id
                manager = kuroko_cls()
                if not manager.start(conf_path, port=0):
                    raise RuntimeError("Failed to start wireproxy with WireGuard config.")
                if not _probe_with_retry(manager.probe_alive, manager.proxy_url):
                    manager.stop()
                    raise RuntimeError(
                        f"WireGuard profile '{Path(conf_path).stem}' failed live peer connectivity probe."
                    )
                return manager.proxy_url, manager, wg_id

            elif mode == "custom":
                custom_url = _normalize_proxy_url(
                    settings.value("stealth_proxy_custom_url", "socks5h://127.0.0.1:1080")
                )
                if not custom_url:
                    raise RuntimeError("Custom proxy mode is enabled, but no proxy URL was specified.")
                if not _probe_with_retry(kuroko_cls.probe_alive, custom_url):
                    raise RuntimeError(
                        f"Custom proxy at '{redact_proxy_url(custom_url)}' failed live connectivity probe."
                    )
                return custom_url, None, "custom"

            else:
                raise RuntimeError(f"Unsupported stealth proxy mode: '{mode}'.")

        # Rotation enabled: query eligible pool candidates
        candidates = cls.get_eligible_candidates(settings)
        if not candidates:
            if _endpoint_cooldowns:
                logger.info(
                    "[Kuroko] All endpoints were in cooldown; clearing cooldowns to retry pool."
                )
                clear_cd_fn()
                candidates = cls.get_pool_candidates(settings)

        if not candidates:
            raise RuntimeError(
                "Stealth Endpoint Rotation is enabled, but no pool candidates are checked. "
                "Please enable at least one candidate (WARP, WireGuard, or Custom) in Settings -> Stealth."
            )

        last_error = ""
        for cand in candidates:
            c_id = cand["id"]
            c_type = cand["type"]
            manager = kuroko_cls()
            try:
                if c_type == "warp":
                    cfg = warp_cfg_fn()
                    if not manager.start(cfg, port=0):
                        mark_cd_fn(c_id)
                        last_error = "WARP wireproxy start failed"
                        continue
                    if not _probe_with_retry(manager.probe_alive, manager.proxy_url):
                        logger.warning(f"[Kuroko] Candidate '{c_id}' failed dead peer probe; rotating.")
                        mark_cd_fn(c_id)
                        manager.stop()
                        _invalidate_warp_config_quietly()
                        last_error = "WARP peer unreachable"
                        continue
                    return manager.proxy_url, manager, c_id

                elif c_type == "wireguard":
                    cfg_path = cand.get("config_path", "")
                    if not cfg_path or not os.path.isfile(cfg_path):
                        mark_cd_fn(c_id)
                        last_error = f"Config file missing: {cfg_path}"
                        continue
                    if not manager.start(cfg_path, port=0):
                        mark_cd_fn(c_id)
                        last_error = f"WireGuard start failed for {cand['name']}"
                        continue
                    if not _probe_with_retry(manager.probe_alive, manager.proxy_url):
                        logger.warning(f"[Kuroko] Candidate '{c_id}' failed dead peer probe; rotating.")
                        mark_cd_fn(c_id)
                        manager.stop()
                        last_error = f"WireGuard peer '{cand['name']}' unreachable"
                        continue
                    return manager.proxy_url, manager, c_id

                elif c_type == "custom":
                    c_url = _normalize_proxy_url(cand.get("url", ""))
                    if not c_url or not kuroko_cls.probe_alive(c_url):
                        mark_cd_fn(c_id)
                        last_error = "Custom proxy unreachable"
                        continue
                    return c_url, None, c_id

            except Exception as e:
                logger.warning(
                    f"[Kuroko] Failed initializing candidate '{c_id}': {redact_proxy_text(e)}"
                )
                mark_cd_fn(c_id)
                manager.stop()
                last_error = redact_proxy_text(e)
                continue

        raise RuntimeError(
            "All stealth pool candidates failed live connectivity verification. "
            f"Last error: {redact_proxy_text(last_error)}"
        )


def resolve_stealth_proxy_url(
    settings=None, failover_from: Optional[str] = None
) -> Tuple[Optional[str], Optional[Kuroko]]:
    """
    Check if stealth proxy is enabled in settings and resolve the active proxy URL and manager.
    Supports single mode, multi-endpoint rotation, and smart dead-peer failover.
    Returns (proxy_url, kuroko_manager_or_none).
    """
    if settings is None:
        from utils.settings import get_settings

        settings = get_settings()

    enable_proxy = settings.value("enable_stealth_proxy", False, type=bool)
    if not enable_proxy:
        return None, None

    pool_cls = _resolve_symbol("StealthPoolManager", StealthPoolManager, StealthPoolManager)
    url, mgr, cand_id = pool_cls.resolve_best_stealth_endpoint(
        settings=settings, previous_failed_id=failover_from
    )
    if mgr is not None:
        setattr(mgr, "endpoint_id", cand_id)
    return url, mgr


class StealthChoice(str):
    """Return type for prompt_stealth_fallback.

    Preserves backward compatibility:
      - Evaluates to True only when 'direct' (bypassing stealth to download directly).
      - Evaluates to False when 'cancel' or 'retry' in legacy boolean contexts.
      - Supports string equality: choice == "retry", choice == "direct", choice == "cancel".
    """

    def __bool__(self) -> bool:
        return self == "direct"

    @property
    def is_retry(self) -> bool:
        return self == "retry"

    @property
    def is_direct(self) -> bool:
        return self == "direct"

    @property
    def is_cancel(self) -> bool:
        return self == "cancel"


def prompt_stealth_fallback(
    error_message: str, timeout: float = 120.0, on_timeout: str = "direct"
) -> StealthChoice:
    """Prompt user on Qt main GUI thread when stealth proxy / VPN connection fails.

    Offers three choices:
      1. 'Retry Connection' (Retries tunnel initialization with candidate failover)
      2. 'Download Without Stealth' (Direct non-stealth download)
      3. 'Cancel Download'

    If user selects Retry:
      - Leaves settings unchanged
      - Returns StealthChoice("retry")
    If user selects Direct:
      - Proceeds direct for this download only; the stealth setting itself
        is left untouched (a transient failure must not silently disable
        stealth for future sessions)
      - Refreshes MainWindow system status visor
      - Returns StealthChoice("direct")

    If nobody answers within ``timeout`` seconds, the prompt gives up rather
    than parking the download thread at a modal dialog indefinitely. The
    legacy default (``on_timeout="direct"``) proceeds direct for this
    download; callers whose job carries a persisted proxy requirement pass
    ``on_timeout="cancel"`` so silence can never be mistaken for consent to
    drop the proxy (fail closed).
    If user selects Cancel or closes dialog:
      - Leaves settings unchanged
      - Returns StealthChoice("cancel")
    """
    from utils.main_thread import post_to_main_thread

    choice = ["cancel"]
    done_event = threading.Event()

    def _show_dialog():
        try:
            from PyQt6.QtWidgets import QApplication

            if QApplication.instance() is None:
                # Headless / test environment without Qt event loop: do not construct QWidget
                return

            from ui.dialogs.themed_message_box import ThemedMessageBox

            clean_err = redact_proxy_text((error_message or "").strip())
            if not clean_err:
                clean_err = "The stealth proxy endpoint is unavailable or disconnected."

            res = ThemedMessageBox.choices(
                None,
                "Stealth Connection Failed",
                f"Unable to connect through stealth proxy / VPN:\n\n{clean_err}\n\n"
                "Would you like to retry the connection, proceed with a direct (non-stealth) download, or cancel the download?",
                buttons=[
                    ("Retry", "retry"),
                    ("Normal Download", "direct"),
                    ("Cancel", "cancel"),
                ],
                default="retry",
                severity="warning",
            )
            if res in ("retry", "direct", "cancel"):
                choice[0] = str(res)
        except Exception as e:
            logger.error(f"[Kuroko] Error showing stealth fallback prompt: {e}")
        finally:
            done_event.set()

    if on_timeout not in ("direct", "cancel"):
        on_timeout = "direct"
    try:
        post_to_main_thread(_show_dialog)
        if not done_event.wait(timeout=timeout):
            if on_timeout == "direct":
                logger.warning(
                    "[Kuroko] Stealth fallback prompt timed out; proceeding direct for this download."
                )
            else:
                logger.warning(
                    "[Kuroko] Stealth fallback prompt timed out; cancelling (fail-closed: no consent inferred)."
                )
            choice[0] = on_timeout
    except Exception as e:
        logger.error(f"[Kuroko] Error scheduling fallback dialog on main thread: {e}")
        done_event.set()

    if choice[0] == "direct":
        logger.warning(
            "[Kuroko] Bypassing failed stealth proxy and proceeding with direct download (this download only)."
        )

        def _refresh_visor():
            try:
                from PyQt6.QtWidgets import QApplication

                app = QApplication.instance()
                if app:
                    for widget in app.topLevelWidgets():
                        if hasattr(widget, "refresh_system_status"):
                            widget.refresh_system_status()
            except Exception as e:
                logger.debug(f"[Kuroko] Error refreshing visor after direct fallback: {e}")

        post_to_main_thread(_refresh_visor)
    elif choice[0] == "retry":
        logger.info("[Kuroko] User opted to retry stealth proxy connection.")

    return StealthChoice(choice[0])


_stealth_warmup_state: str = "idle"  # "idle" | "warming" | "ready" | "offline"
_stealth_last_error: str = ""

# Holds the tunnel opened by the warm-up. Without a strong reference the manager
# is garbage-collected while its wireproxy subprocess keeps running, which
# orphans a tunnel on every start-up. Kuroko's atexit hook stops it on exit.
_warm_tunnel_holder: List[Any] = []

# Last successful live-peer verification of the warm tunnel, and whether the
# watchdog currently considers the peer dead. "Ready" used to mean only that
# a wireproxy process was alive locally; a dead WireGuard peer behind a live
# local SOCKS listener looked identical until a real request failed.
_stealth_last_verified: float = 0.0
_stealth_peer_dead: bool = False
_stealth_watchdog_thread: Optional[threading.Thread] = None
_stealth_watchdog_token: Any = None

# Custom-proxy mode has no tunnel object to hold; cache its resolved URL so
# the fast path does not re-probe the custom endpoint on every request.
_warm_custom_url: Optional[str] = None
_warm_custom_token: Any = None

# Requests that were meant to go through the proxy but went out direct instead.
# A green "Stealth active" badge must not hide them, so they are counted.
_stealth_fallbacks: Dict[str, Any] = {"count": 0, "last_error": "", "last_time": 0.0}

# Consecutive proxy failures drive an exponential backoff. A blanket 60s mute
# after a single timeout sent every request in that window out direct, which is
# exactly when a session's first calls happen.
_stealth_failures: int = 0
_stealth_backoff_until: float = 0.0

# One tunnel build at a time: concurrent callers used to each start their own
# wireproxy process and then tear down the others' while it was still converging.
_stealth_start_thread: Optional[threading.Thread] = None
_stealth_start_lock = threading.Lock()
_stealth_start_done = threading.Event()
_stealth_rearm_scheduled = False


def get_stealth_fallback_info() -> Dict[str, Any]:
    """How many requests bypassed the proxy, and why the last one did."""
    return dict(_stealth_fallbacks)


def get_stealth_status() -> Dict[str, Any]:
    """Snapshot for the status visor: state, last error and remaining backoff."""
    now = time.time()
    fallbacks = dict(_stealth_fallbacks)
    fallbacks["last_error"] = redact_proxy_text(fallbacks.get("last_error") or "")
    return {
        "state": get_stealth_warmup_state(),
        "warm_proxy": bool(_get_warm_proxy_url()),
        "last_error": redact_proxy_text(_stealth_last_error),
        "failures": _stealth_failures,
        "backoff_remaining": max(0.0, _stealth_backoff_until - now),
        "fallbacks": fallbacks,
        "last_verified_age_s": (now - _stealth_last_verified) if _stealth_last_verified else None,
        "peer_dead": _stealth_peer_dead,
    }


def _safe_url(url: str) -> str:
    """Strip query/fragment and proxy userinfo: signed download URLs and
    credentialed proxy URLs must not reach logs or status dicts."""
    raw = url.split("?", 1)[0].split("#", 1)[0]
    return redact_proxy_url(raw)


def _note_direct_fallback(url: str, reason: str, proxy_failure: bool = True) -> None:
    """Record a request that bypassed the proxy and arm a short backoff.

    ``proxy_failure`` is False for cold starts and non-network errors: those are
    reported but must not push the tunnel further into a bypass window.
    """
    global _stealth_failures, _stealth_backoff_until, _stealth_last_error
    safe = _safe_url(url)
    reason = redact_proxy_text(reason)
    now = time.time()
    _stealth_fallbacks["count"] += 1
    _stealth_fallbacks["last_time"] = now
    if proxy_failure:
        _stealth_failures += 1
        delay = min(60.0, 2.0 ** min(_stealth_failures - 1, 6))
        _stealth_backoff_until = max(_stealth_backoff_until, now + delay)
        # Only a real proxy failure replaces the "why" the visor shows.
        _stealth_fallbacks["last_error"] = f"{reason} ({safe})"
        _stealth_last_error = f"{reason} ({safe})"
        logger.warning(
            f"[Stealth] Proxy request for {safe} failed ({reason}); using a direct connection."
        )
    else:
        # Keep a real failure as the headline; a cold start only fills the gap.
        if not _stealth_fallbacks["last_error"]:
            _stealth_fallbacks["last_error"] = f"{reason} ({safe})"
        logger.debug(f"[Stealth] Request for {safe} went direct: {reason}")


def _note_proxy_success() -> None:
    """Reset the failure streak after a request actually completed through the tunnel."""
    global _stealth_failures, _stealth_backoff_until, _stealth_last_error
    if _stealth_failures or _stealth_backoff_until:
        logger.info("[Stealth] Proxy request succeeded; clearing bypass backoff.")
    _stealth_failures = 0
    _stealth_backoff_until = 0.0
    _stealth_last_error = ""


def _desired_stealth_endpoint(settings=None) -> Optional[str]:
    """Endpoint id the current settings want the warm tunnel to be.

    ``""`` means stealth is disabled (no warm URL qualifies), ``None``
    means settings could not be read or any endpoint fits (rotation), and
    anything else is the exact ``endpoint_id`` a tunnel must carry.
    """
    try:
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()
        if not settings.value("enable_stealth_proxy", False, type=bool):
            return ""
        if settings.value("stealth_rotation_enabled", False, type=bool):
            return None
        mode = str(settings.value("stealth_proxy_mode", "warp") or "warp").strip().lower()
        if mode == "warp":
            return "warp"
        if mode == "custom":
            return "custom"
        if mode == "wireguard":
            profile = str(settings.value("stealth_active_wg_profile", "", type=str) or "").strip()
            if profile:
                return f"wg:{profile}"
            conf_path = str(settings.value("stealth_proxy_wg_path", "", type=str) or "").strip()
            return f"wg:{Path(conf_path).name}" if conf_path else None
        return None
    except Exception as e:
        logger.debug(f"[Stealth] Could not resolve desired endpoint: {e}")
        return None


def _get_warm_proxy_url(settings=None) -> Optional[str]:
    """Return proxy_url from an already-running singleton or held rotation tunnel.

    The tunnel must match what settings currently ask for: switching mode
    or WireGuard profile used to leave the fast path happily returning the
    previous mode's tunnel until it failed or the app restarted.
    """
    desired = _desired_stealth_endpoint(settings)
    if desired == "":
        return None
    if desired == "custom":
        try:
            if settings is None:
                from utils.settings import get_settings

                settings = get_settings()
            want = _normalize_proxy_url(
                settings.value("stealth_proxy_custom_url", "socks5h://127.0.0.1:1080") or ""
            )
        except Exception:
            want = None
        return _warm_custom_url if (want and _warm_custom_url == want) else None

    candidates = []
    try:
        from .tunnel import get_kuroko

        candidates.append(get_kuroko())
    except Exception as e:
        logger.debug(f"[Stealth] Could not read shared tunnel state: {e}")
    candidates.extend(reversed(_warm_tunnel_holder))

    for mgr in candidates:
        try:
            if not getattr(mgr, "is_running", False) or not getattr(mgr, "proxy_url", None):
                continue
            endpoint_id = getattr(mgr, "endpoint_id", None)
            if (
                desired is None
                or endpoint_id is None
                or not isinstance(endpoint_id, str)
                or endpoint_id == desired
            ):
                return mgr.proxy_url
        except Exception as e:
            logger.debug(f"[Stealth] Could not read held tunnel state: {e}")
    return None


# Public alias: other subsystems (ISP bypass tiers) may reuse the warm tunnel.
get_warm_stealth_proxy_url = _get_warm_proxy_url


def get_stealth_warmup_state() -> str:
    """Return the current Stealth proxy warmup state ('idle', 'warming', 'ready', 'offline')."""
    if _stealth_peer_dead:
        return "offline"
    if _get_warm_proxy_url():
        return "ready"
    return _stealth_warmup_state


def _replace_warm_tunnel(mgr) -> None:
    """Store ``mgr`` as the active warm tunnel and stop any previous held tunnel."""
    old_mgrs = [m for m in _warm_tunnel_holder if m is not mgr]
    _warm_tunnel_holder[:] = [mgr] if mgr is not None else []
    for old in old_mgrs:
        try:
            old.stop()
        except Exception as e:
            logger.debug(f"[Stealth] Could not stop replaced tunnel: {e}")


def _call_probe(probe_fn, proxy_url: str, timeout: Optional[float]) -> bool:
    """Call a probe with a timeout when it accepts one (older fakes may not)."""
    if timeout is None:
        return bool(probe_fn(proxy_url))
    try:
        return bool(probe_fn(proxy_url, timeout=timeout))
    except TypeError:
        return bool(probe_fn(proxy_url))


def _probe_with_retry(
    probe_fn,
    proxy_url: str,
    attempts: int = 2,
    delay: float = 1.5,
    timeouts: Tuple[float, ...] = (3.0, 8.0),
) -> bool:
    """Probe a freshly started tunnel, giving WARP a moment to converge.

    A cold WARP handshake can take well over ten seconds. A single short probe
    used to kill the tunnel immediately, so several wireproxy processes were
    born in a row and none of them was ever allowed to become usable. The
    first attempt uses a short timeout so a dead peer is rejected quickly;
    the retry gets the full budget for slow handshakes.
    """
    for attempt in range(1, attempts + 1):
        attempt_timeout = timeouts[min(attempt - 1, len(timeouts) - 1)] if timeouts else None
        try:
            if _call_probe(probe_fn, proxy_url, attempt_timeout):
                return True
        except Exception as e:
            logger.debug(
                f"[Stealth] Probe attempt {attempt} failed: "
                f"{redact_proxy_text(e, proxy_url=proxy_url)}"
            )
        if attempt < attempts:
            time.sleep(delay)
    return False


def _token_proxy_url(token) -> Optional[str]:
    """Current proxy URL for a watchdog token (manager object or custom tuple)."""
    try:
        if isinstance(token, tuple) and len(token) == 2 and token[0] == "custom":
            return token[1]
        if getattr(token, "is_running", False):
            return getattr(token, "proxy_url", None)
    except Exception as e:
        logger.debug(f"[Stealth] Watchdog token read failed: {e}")
    return None


def _start_stealth_watchdog(token, url: Optional[str] = None) -> None:
    """Periodically verify the warm tunnel's peer is actually passing traffic.

    ``is_running`` only proves the local wireproxy process exists; the
    WireGuard peer behind it can be long dead. Two consecutive failed
    probes mark the peer dead (visor goes Offline) and re-arm a rebuild.
    """
    global _stealth_watchdog_thread, _stealth_watchdog_token
    global _stealth_last_verified, _stealth_peer_dead
    if token is None:
        return
    # Unwrap the shared-tunnel handle so identity is stable across callers.
    token = getattr(token, "_inner", token)
    if (
        _stealth_watchdog_thread is not None
        and _stealth_watchdog_thread.is_alive()
        and _stealth_watchdog_token is token
    ):
        return
    _stealth_watchdog_token = token
    _stealth_last_verified = time.time()
    _stealth_peer_dead = False

    def _loop():
        global _stealth_last_verified, _stealth_peer_dead, _stealth_warmup_state
        failures = 0
        while _stealth_watchdog_token is token:
            try:
                from utils.settings import get_settings

                if not get_settings().value("enable_stealth_proxy", False, type=bool):
                    break
            except Exception as err:
                logger.debug(f"[Stealth] Watchdog settings check failed: {redact_proxy_text(err)}")
            time.sleep(45.0)
            if _stealth_watchdog_token is not token:
                break
            current_url = _token_proxy_url(token)
            if not current_url:
                break
            try:
                from .tunnel import Kuroko as _KurokoCls

                alive = _call_probe(_KurokoCls.probe_alive, current_url, 3.5)
            except Exception as e:
                logger.debug(
                    f"[Stealth] Watchdog probe failed: "
                    f"{redact_proxy_text(e, proxy_url=current_url)}"
                )
                alive = False
            if alive:
                failures = 0
                _stealth_last_verified = time.time()
                _stealth_peer_dead = False
            else:
                failures += 1
                if failures >= 2:
                    _stealth_peer_dead = True
                    _stealth_warmup_state = "offline"
                    logger.warning(
                        "[Stealth] Warm tunnel peer failed verification twice; "
                        "marking offline and re-arming a rebuild."
                    )
                    _schedule_stealth_rearm()
                    break

    thread = threading.Thread(target=_loop, name="kuroko-watchdog", daemon=True)
    _stealth_watchdog_thread = thread
    thread.start()
    logger.debug("[Stealth] Warm-tunnel watchdog started.")


def stop_stealth_tunnels() -> None:
    """Stop held/shared stealth tunnels and reset warmup state (settings off)."""
    global _stealth_warmup_state, _stealth_last_verified, _stealth_peer_dead
    global _stealth_watchdog_token, _warm_custom_url, _warm_custom_token
    _replace_warm_tunnel(None)
    _warm_custom_url = None
    _warm_custom_token = None
    _stealth_watchdog_token = None
    try:
        from .tunnel import get_kuroko

        get_kuroko().stop()
    except Exception as e:
        logger.debug(f"[Stealth] Could not stop shared tunnel: {e}")
    _stealth_warmup_state = "idle"
    _stealth_last_verified = 0.0
    _stealth_peer_dead = False
    logger.info("[Stealth] Stealth tunnels stopped.")


def _start_stealth_worker() -> None:
    """Build the tunnel once and publish the result for waiters."""
    global _stealth_warmup_state, _stealth_backoff_until, _stealth_last_error
    global _warm_custom_url, _warm_custom_token
    try:
        url, mgr = resolve_stealth_proxy_url()
        if url:
            if mgr is not None:
                _replace_warm_tunnel(mgr)
                _warm_custom_url = None
                _warm_custom_token = None
                _start_stealth_watchdog(mgr, url)
            else:
                _warm_custom_url = url
                _warm_custom_token = ("custom", url)
                _start_stealth_watchdog(_warm_custom_token, url)
            _stealth_warmup_state = "ready"
            _stealth_backoff_until = 0.0
            _stealth_last_error = ""
            logger.info(f"[Stealth] Pre-warmed stealth proxy at {redact_proxy_url(url)}")
        else:
            _stealth_warmup_state = "offline"
            _stealth_last_error = "no stealth endpoint available"
    except Exception as e:
        _stealth_warmup_state = "offline"
        _stealth_last_error = redact_proxy_text(e)
        logger.info(f"[Stealth] Pre-warm skipped or failed: {redact_proxy_text(e)}")
    finally:
        _stealth_start_done.set()


def _ensure_stealth_started(timeout=None):
    """Return a warm proxy URL, starting at most one tunnel build across threads.

    The timeout bounds how long a caller waits for an in-flight build. None waits
    for it to finish (warm-up thread); 0 only kicks it off, because requests must
    never stall on tunnel construction.
    """
    global _stealth_start_thread, _stealth_warmup_state, _stealth_peer_dead
    if _stealth_peer_dead:
        # The watchdog declared the peer dead: do not hand this tunnel out
        # as warm; fall through and rebuild.
        _stealth_peer_dead = False
    else:
        url = _get_warm_proxy_url()
        if url:
            return url
    with _stealth_start_lock:
        thread = _stealth_start_thread
        if thread is None or not thread.is_alive():
            _stealth_warmup_state = "warming"
            _stealth_start_done.clear()
            thread = threading.Thread(
                target=_start_stealth_worker, name="kuroko-start", daemon=True
            )
            _stealth_start_thread = thread
            thread.start()
    if timeout is None:
        _stealth_start_done.wait()
    elif timeout > 0:
        _stealth_start_done.wait(timeout)
    return _get_warm_proxy_url()


# Public alias for callers that want to join an in-flight warm-up with a
# bounded wait (e.g. download setup) instead of building a second tunnel.
ensure_stealth_started = _ensure_stealth_started


def _schedule_stealth_rearm(delay: float = 45.0) -> None:
    """Retry a failed warm-up once after the delay instead of staying offline."""
    global _stealth_rearm_scheduled
    with _stealth_start_lock:
        if _stealth_rearm_scheduled:
            return
        _stealth_rearm_scheduled = True

    def _rearm():
        global _stealth_rearm_scheduled
        try:
            time.sleep(delay)
            _stealth_rearm_scheduled = False
            logger.info("[Stealth] Retrying pre-warm after a failed attempt.")
            _ensure_stealth_started(timeout=None)
        except Exception as e:
            _stealth_rearm_scheduled = False
            logger.debug(f"[Stealth] Re-arm attempt failed: {e}")

    threading.Thread(target=_rearm, name="kuroko-rearm", daemon=True).start()


def warmup_stealth_proxy_async(on_state_changed=None) -> None:
    """Pre-warm the Stealth proxy (WARP / WireGuard / Custom) on startup if enabled."""
    global _stealth_warmup_state
    try:
        from utils.settings import get_settings
        if not get_settings().value("enable_stealth_proxy", False, type=bool):
            _stealth_warmup_state = "idle"
            return
    except Exception as e:
        logger.debug(f"[Stealth] Settings check failed during warmup: {e}")
        return

    _stealth_warmup_state = "warming"
    if on_state_changed:
        try:
            on_state_changed()
        except Exception as e:
            logger.debug(f"[Stealth] State callback error: {e}")

    def _notify():
        if on_state_changed:
            try:
                from utils.main_thread import post_to_main_thread
                post_to_main_thread(on_state_changed)
            except Exception as e:
                logger.debug(f"[Stealth] State callback dispatch error: {e}")

    def _warmup():
        try:
            url = _ensure_stealth_started(timeout=None)
        except Exception as e:
            url = None
            logger.debug(f"[Stealth] Pre-warm failed: {e}")
        if not url:
            # Stay offline for now, but do not stay offline forever: a transient
            # failure at launch used to disable Stealth for the whole session.
            _schedule_stealth_rearm()
        _notify()

    threading.Thread(target=_warmup, name="kuroko-warmup", daemon=True).start()


def _apply_rate_limit(url: str, rate_limit: Tuple[int, float]) -> None:
    """Pace a request to ``url`` by the provider's declared ceiling."""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        if not host:
            return
        max_requests, per_seconds = rate_limit
        from utils.isp_bypass import _enforce_rate_limit

        _enforce_rate_limit(host, max_requests=int(max_requests), per_seconds=float(per_seconds))
    except Exception as e:
        logger.debug(
            f"[Stealth] Rate limit not applied for {_safe_url(url)}: {redact_proxy_text(e)}"
        )


_curl_sessions = threading.local()


def _close_curl_session(session) -> None:
    """Bounded best-effort close of a cached curl_cffi session."""
    try:
        close = getattr(session, "close", None)
        if callable(close):
            close()
    except Exception as e:
        logger.debug(f"[Stealth] Could not close replaced curl session: {redact_proxy_text(e)}")


def _curl_session_for(proxy_url: str, explicit: bool = False):
    """Thread-local curl_cffi Session per (proxy URL, routing policy).

    The SOCKS path used to open a brand-new connection (and TLS handshake
    through the tunnel) on every request; chatty providers pay that per
    call. Sessions are keyed by proxy URL so a tunnel switch naturally
    picks a fresh session.

    Cache separation by routing policy is a security invariant: a legacy
    (warm-tunnel) caller may cache a *plain* session under a URL (only
    possible on curl_cffi builds without ``CurlOpt``), and an explicit
    caller for the same URL must never reuse it — the plain session would
    honor the environment's no_proxy and silently bypass the requested
    proxy. Entries therefore carry ``(session, protected)`` metadata keyed
    by ``(proxy_url, explicit)``; an explicit lookup only ever returns an
    entry from the explicit bucket that was constructed with
    ``CurlOpt.NOPROXY=""``, evicting (and closing) anything else. When
    this curl_cffi build cannot apply that option, an explicit route
    fails closed with a credential-safe RuntimeError. Legacy
    (non-explicit) lookups keep the plain fallback and their own bucket.
    """
    by_url = getattr(_curl_sessions, "by_url", None)
    if by_url is None:
        by_url = {}
        _curl_sessions.by_url = by_url
    key = (proxy_url, bool(explicit))
    entry = by_url.get(key)
    if entry is not None:
        session, protected = entry if isinstance(entry, tuple) else (entry, False)
        if explicit and not protected:
            by_url.pop(key, None)
            _close_curl_session(session)
        else:
            return session

    from curl_cffi import requests as _cffi_requests

    protected = False
    try:
        from curl_cffi import CurlOpt

        # Explicit-proxy sessions must never honor the environment's
        # no_proxy: libcurl would otherwise silently bypass the proxy
        # for matching hosts (e.g. loopback). Empty NOPROXY disables
        # the bypass list for every request on this session.
        session = _cffi_requests.Session(curl_options={CurlOpt.NOPROXY: ""})
        protected = True
    except Exception:
        if explicit:
            raise RuntimeError(
                "curl_cffi cannot disable NO_PROXY bypass for the explicit "
                "proxy (no CurlOpt/curl_options support); refusing plain "
                "curl_cffi session for this requested route."
            ) from None
        session = _cffi_requests.Session()
    by_url[key] = (session, protected)
    return session


def stealth_http_request(
    method: str,
    url: str,
    *,
    headers: Optional[dict] = None,
    params: Optional[dict] = None,
    data: Any = None,
    json: Any = None,
    stream: bool = False,
    timeout: int = 30,
    session=None,
    rate_limit: Optional[Tuple[int, float]] = None,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
):
    """Execute an HTTP request through the active Stealth proxy when enabled.

    ``rate_limit`` is the provider's declared ``(requests, per_seconds)`` ceiling and
    is enforced per host against the shared limiter, so a provider that declares
    one is actually paced.

    Legacy behaviour (no ``proxy_url``, ``require_proxy`` unset): resolve the
    warm tunnel from settings; when the proxy is unreachable the request still
    goes out direct, but the downgrade is counted (see
    :func:`get_stealth_fallback_info`) rather than only logged.

    Request-scoped routing (new kwargs): an explicit ``proxy_url`` is a hard
    route for *this* call only — it is passed straight to the HTTP client (no
    env/global/socket state, so concurrent jobs cannot leak into each other),
    a transport failure raises a credential-redacted error and the request is
    NEVER retried direct. ``require_proxy=True`` additionally refuses to run
    at all without an explicit ``proxy_url``, failing before any network
    access. Callers on the Omega/stealth path pass both; default callers are
    unchanged.
    """
    import requests as _requests

    # Normalize+validate the explicit route FIRST (before settings, cache or
    # any network access): blank/whitespace/malformed routes refuse here —
    # a whitespace-only proxy must never silently degrade to direct.
    explicit_proxy = normalize_proxy_route(
        proxy_url, require_proxy=require_proxy, what="HTTP request"
    )

    proxy_enabled = False
    in_backoff = False
    resolved_proxy = explicit_proxy
    if explicit_proxy:
        proxy_enabled = True
    else:
        try:
            from utils.settings import get_settings
            s = get_settings()
            if s.value("enable_stealth_proxy", False, type=bool):
                proxy_enabled = True
                if time.time() < _stealth_backoff_until:
                    in_backoff = True
                else:
                    resolved_proxy = _get_warm_proxy_url()
                    if not resolved_proxy:
                        # Kick off (or join) exactly one background build and keep
                        # the request moving; a tunnel takes seconds to come up and
                        # stalling here used to time the request out anyway.
                        resolved_proxy = _ensure_stealth_started(timeout=0.0)
        except Exception as e:
            logger.debug(f"[Stealth] Could not resolve stealth proxy: {redact_proxy_text(e)}")

    if rate_limit:
        _apply_rate_limit(url, rate_limit)

    if resolved_proxy:
        proxies = {"http": resolved_proxy, "https": resolved_proxy}
        try:
            if resolved_proxy.lower().startswith("socks"):
                response = _curl_session_for(
                    resolved_proxy, explicit=explicit_proxy is not None
                ).request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    data=data,
                    json=json,
                    proxies=proxies,
                    stream=stream,
                    timeout=timeout,
                )
            else:
                req_fn = session.request if session is not None else _requests.request
                response = req_fn(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    data=data,
                    json=json,
                    proxies=proxies,
                    stream=stream,
                    timeout=timeout,
                )
            if not explicit_proxy:
                _note_proxy_success()
            return response
        except Exception as proxy_err:
            if explicit_proxy or require_proxy:
                # Hard route: never fall back direct, and never let the
                # transport's error text (which quotes the proxy URL, often
                # with credentials) escape unredacted — including via the
                # exception chain, hence ``from None``.
                safe_msg = redact_proxy_text(proxy_err, proxy_url=resolved_proxy)
                wrapped: Exception
                try:
                    wrapped = type(proxy_err)(safe_msg)  # type: ignore[call-arg]
                except Exception:
                    wrapped = RuntimeError(safe_msg)
                raise wrapped from None
            # Only transport-shaped errors mean the tunnel is unhealthy; a
            # provider-side failure must not deepen the bypass window.
            _note_direct_fallback(
                url,
                redact_proxy_text(proxy_err, proxy_url=resolved_proxy),
                proxy_failure=is_network_or_proxy_error(str(proxy_err)),
            )
    elif proxy_enabled:
        # Cold start or an armed backoff: the request goes direct, and that is
        # counted so the visor cannot claim the tunnel is carrying traffic.
        # (Unreachable on the explicit/required route: those always have a
        # resolved proxy or have already raised.)
        reason = (
            "stealth backoff after a proxy failure"
            if in_backoff
            else "stealth tunnel is still starting"
        )
        _note_direct_fallback(url, reason, proxy_failure=False)

    req_fn = session.request if session is not None else _requests.request
    return req_fn(
        method,
        url,
        headers=headers,
        params=params,
        data=data,
        json=json,
        stream=stream,
        timeout=timeout,
    )


__all__ = [
    "NETWORK_ERROR_SIGNATURES",
    "StealthChoice",
    "StealthPoolManager",
    "ensure_stealth_started",
    "get_warm_stealth_proxy_url",
    "invalidate_warp_config",
    "is_network_or_proxy_error",
    "prompt_stealth_fallback",
    "resolve_stealth_proxy_url",
    "get_stealth_warmup_state",
    "get_stealth_fallback_info",
    "get_stealth_status",
    "normalize_proxy_route",
    "redact_proxy_text",
    "redact_proxy_url",
    "stop_stealth_tunnels",
    "stealth_http_request",
    "warmup_stealth_proxy_async",
]
